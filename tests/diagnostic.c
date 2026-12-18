// SPDX-License-Identifier: GPL-2.0-only
// PID 1 of a diskless QEMU guest. Also usable on a dedicated test VM.
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/vfs.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include <unistd.h>

#define CHECK(cond) do { if (!(cond)) { \
	fprintf(stderr, "FAIL line %d: %s (%s)\n", __LINE__, #cond, strerror(errno)); \
	_exit(1); } } while (0)

/* Distribution kernels normally omit the debug fault-injection interface. */
#ifdef EVICTFS_DISTRO
static const int inject_faults = 0;
#else
static const int inject_faults = 1;
#endif

static void reclaim(void)
{
	int fd = open("/proc/sys/vm/drop_caches", O_WRONLY);

	CHECK(fd >= 0);
	CHECK(write(fd, "2\n", 2) == 2);
	close(fd);
}

static int publish(const char *path, unsigned char value)
{
	int fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	unsigned char *p;

	CHECK(fd >= 0);
	CHECK(!ftruncate(fd, 8192));
	p = mmap(NULL, 8192, PROT_WRITE | PROT_READ, MAP_SHARED, fd, 0);
	CHECK(p != MAP_FAILED);
	memset(p, value, 8192);
	CHECK(linkat(fd, "", AT_FDCWD, path, AT_EMPTY_PATH) == -1 && errno == EBUSY);
	CHECK(!munmap(p, 8192));
	CHECK(!linkat(fd, "", AT_FDCWD, path, AT_EMPTY_PATH));
	CHECK(write(fd, "x", 1) == -1 && errno == EPERM);
	return fd;
}

static void setting(const char *path, const char *value)
{
	int fd = open(path, O_WRONLY);

	CHECK(fd >= 0);
	CHECK(write(fd, value, strlen(value)) == (ssize_t)strlen(value));
	close(fd);
}

#define FAIL_ALLOC "/debug/fail_page_alloc/"

/* Fail allocations only from this task, only during the tested syscall. */
static ssize_t inject_write(int fd, const void *data, size_t len)
{
	int arm = open("/proc/self/make-it-fail", O_WRONLY);
	int disarm = open("/proc/self/make-it-fail", O_WRONLY);
	ssize_t rc;
	int saved;

	CHECK(arm >= 0 && disarm >= 0);
	CHECK(write(arm, "1", 1) == 1);
	rc = write(fd, data, len);
	saved = errno;
	CHECK(write(disarm, "0", 1) == 1);
	close(arm);
	close(disarm);
	errno = saved;
	return rc;
}

static void check_failed_builder(int fd)
{
	int copy = dup(fd);

	CHECK(copy >= 0);
	CHECK(fsync(fd) == -1 && errno == ENOMEM);
	CHECK(close(fd) == -1 && errno == ENOMEM);
	CHECK(fcntl(fd, F_GETFD) == -1 && errno == EBADF);
	CHECK(fdatasync(copy) == -1 && errno == ENOMEM);
	CHECK(write(copy, "y", 1) == -1 && errno == ENOMEM);
	CHECK(ftruncate(copy, 0) == -1 && errno == ENOMEM);
	CHECK(linkat(copy, "", AT_FDCWD, "/cache/failed", AT_EMPTY_PATH) == -1 &&
	      errno == ENOMEM);
	CHECK(access("/cache/failed", F_OK) == -1 && errno == ENOENT);
	CHECK(close(copy) == -1 && errno == ENOMEM);
}

/* A page table allocation can fail before the filesystem sees a fault. */
static void early_prefault_failure(long page)
{
	const size_t span = 8UL << 20;
	int fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	int arm = open("/proc/self/make-it-fail", O_WRONLY);
	int disarm = open("/proc/self/make-it-fail", O_WRONLY);
	char *area, *p;
	int rc, saved;

	/* Use resident file data and a fresh page table in the middle of
	 * our own reservation on this ARM64 kernel with 4 KiB pages.
	 */
	CHECK(fd >= 0 && write(fd, "a", 1) == 1);
	area = mmap(NULL, span, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	CHECK(area != MAP_FAILED);
	p = mmap(area + span / 2, page, PROT_READ | PROT_WRITE,
		 MAP_SHARED | MAP_FIXED, fd, 0);
	CHECK(p != MAP_FAILED);
	CHECK(arm >= 0 && disarm >= 0);
	CHECK(write(arm, "1", 1) == 1);
	rc = madvise(p, page, MADV_POPULATE_WRITE);
	saved = errno;
	CHECK(write(disarm, "0", 1) == 1);
	close(arm);
	close(disarm);

	/* The worker must discard this builder even though sync succeeds. */
	CHECK(rc == -1 && saved == ENOMEM);
	CHECK(!munmap(area, span));
	CHECK(!fsync(fd));
	CHECK(!close(fd));
	puts("PASS worker discards failed prefault even when fsync succeeds");
}

enum map_test { FAIL_STORE, FAIL_PREFAULT, PREFAULT_FIRST };

/* Restrict injection to a child while the parent holds the file. */
static void mapped_allocation(long page, enum map_test test)
{
	int fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	unsigned char *p;
	pid_t pid;
	int status;

	CHECK(fd >= 0 && !ftruncate(fd, 3 * page));
	p = mmap(NULL, 3 * page, PROT_READ, MAP_SHARED, fd, 0);
	CHECK(p != MAP_FAILED);
	/* Disable read-ahead so a single failure hits the requested page. */
	CHECK(!madvise(p, 3 * page, MADV_RANDOM));
	CHECK(pwrite(fd, "a", 1, 0) == 1);
	CHECK(pwrite(fd, "b", 1, 2 * page) == 1);
	pid = fork();
	CHECK(pid >= 0);
	if (!pid) {
		volatile unsigned char *view = p;
		int arm = open("/proc/self/make-it-fail", O_WRONLY);

		CHECK(arm >= 0);
		CHECK(!mprotect(p, 3 * page, PROT_READ | PROT_WRITE));
		/* Populate the page tables on both sides of a sparse hole
		 * before injection. Only the middle data page is missing.
		 */
		view[0] = 11;
		view[2 * page] = 22;
		if (test == PREFAULT_FIRST)
			CHECK(!madvise(p, 3 * page, MADV_POPULATE_WRITE));
		CHECK(write(arm, "1", 1) == 1);
		if (test == FAIL_PREFAULT) {
			CHECK(madvise(p + page, page, MADV_POPULATE_WRITE) == -1 &&
			      errno == ENOMEM);
			_exit(0);
		}
		view[page] = 33;
		_exit(0);
	}
	CHECK(waitpid(pid, &status, 0) == pid);
	if (test == FAIL_STORE)
		CHECK(WIFSIGNALED(status) && WTERMSIG(status) == SIGBUS);
	else
		CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
	CHECK(p[0] == 11 && p[2 * page] == 22);
	if (test == PREFAULT_FIRST) {
		CHECK(p[page] == 33);
		CHECK(!msync(p, 3 * page, MS_SYNC));
		CHECK(!munmap(p, 3 * page));
		CHECK(!linkat(fd, "", AT_FDCWD, "/cache/populated", AT_EMPTY_PATH));
		CHECK(!close(fd));
		reclaim();
		puts("PASS prefaulted store under allocation failure and successful publication");
		return;
	}
	CHECK(p[page] == 0);
	CHECK(msync(p, 3 * page, MS_SYNC) == -1 && errno == ENOMEM);
	CHECK(!munmap(p, 3 * page));
	check_failed_builder(fd);
	printf("PASS shared mmap allocation failure via %s, parent sync/close and rejected publish\n",
	       test == FAIL_PREFAULT ? "MADV_POPULATE_WRITE (ENOMEM)" : "store (SIGBUS)");
}

static void allocation_failures(void)
{
	static char data[65536], copy[65536];
	struct statfs before, after;
	int fd = open("/cache", O_TMPFILE | O_RDWR | O_APPEND, 0600);
	long page = sysconf(_SC_PAGESIZE);

	CHECK(fd >= 0 && page == 4096);
	memset(data, 'a', sizeof(data));
	CHECK(!fstatfs(fd, &before));
	setting(FAIL_ALLOC "task-filter", "Y");
	setting(FAIL_ALLOC "ignore-gfp-wait", "N");
	setting(FAIL_ALLOC "ignore-gfp-highmem", "N");
	setting(FAIL_ALLOC "min-order", "0");
	setting(FAIL_ALLOC "times", "-1");
	setting(FAIL_ALLOC "verbose", "0");
	setting(FAIL_ALLOC "probability", "100");

	CHECK(inject_write(fd, data, page) == -1 && errno == ENOMEM);
	CHECK(lseek(fd, 0, SEEK_END) == 0);
	CHECK(!fstatfs(fd, &after) && after.f_bfree == before.f_bfree);
	check_failed_builder(fd);

	fd = open("/cache", O_TMPFILE | O_RDWR | O_APPEND, 0600);
	CHECK(fd >= 0 && write(fd, data, page - 1) == page - 1);
	/* One byte fits the existing folio, the following page fails. */
	CHECK(inject_write(fd, "xy", 2) == 1);
	CHECK(lseek(fd, 0, SEEK_END) == page);
	CHECK(!fstatfs(fd, &after) && after.f_bfree == before.f_bfree - 1);
	CHECK(pread(fd, copy, 2, page - 1) == 1 && copy[0] == 'x');
	check_failed_builder(fd);

	fd = open("/cache", O_TMPFILE | O_RDWR | O_APPEND, 0600);
	CHECK(fd >= 0 && !fstatfs(fd, &after) && after.f_bfree == before.f_bfree);

	setting(FAIL_ALLOC "times", "1");
	early_prefault_failure(page);
	CHECK(!fstatfs(fd, &after) && after.f_bfree == before.f_bfree &&
	      after.f_ffree == before.f_ffree);
	/* Don't fail the kernel's subsequent allocation for signal delivery. */
	setting(FAIL_ALLOC "times", "1");
	mapped_allocation(page, FAIL_STORE);
	setting(FAIL_ALLOC "times", "1");
	mapped_allocation(page, FAIL_PREFAULT);
	setting(FAIL_ALLOC "times", "-1");
	mapped_allocation(page, PREFAULT_FIRST);
	CHECK(!fstatfs(fd, &after) && after.f_bfree == before.f_bfree);

	/* Higher-order failures should fall back to base pages. */
	setting(FAIL_ALLOC "min-order", "1");
	CHECK(inject_write(fd, data, sizeof(data)) == sizeof(data));
	setting(FAIL_ALLOC "probability", "0");
	CHECK(pread(fd, copy, sizeof(copy), 0) == sizeof(copy));
	CHECK(!memcmp(data, copy, sizeof(data)));
	CHECK(!ftruncate(fd, 0));
	CHECK(write(fd, data, sizeof(data)) == sizeof(data));
	CHECK(!ftruncate(fd, page + 1));
	CHECK(!ftruncate(fd, sizeof(data)));
	CHECK(pread(fd, copy, sizeof(copy), 0) == sizeof(copy));
	memset(data + page + 1, 0, sizeof(data) - page - 1);
	CHECK(!memcmp(data, copy, sizeof(data)));
	CHECK(!fsync(fd));
	CHECK(!linkat(fd, "", AT_FDCWD, "/cache/failed", AT_EMPTY_PATH));
	CHECK(!close(fd));
	reclaim();
	puts("PASS ENOMEM, short append, sticky sync/close, rejected publish and fresh rebuild");
}

static int inject_linkat(int fd, const char *path)
{
	int arm = open("/proc/self/make-it-fail", O_WRONLY);
	int disarm = open("/proc/self/make-it-fail", O_WRONLY);
	int rc, saved;

	CHECK(arm >= 0 && disarm >= 0);
	CHECK(write(arm, "1", 1) == 1);
	rc = linkat(fd, "", AT_FDCWD, path, AT_EMPTY_PATH);
	saved = errno;
	CHECK(write(disarm, "0", 1) == 1);
	close(arm);
	close(disarm);
	errno = saved;
	return rc;
}

static void drain(int pipefd, char c, size_t len)
{
	static char buf[65536];

	CHECK(len <= sizeof(buf) && read(pipefd, buf, len) == (ssize_t)len);
	for (size_t i = 0; i < len; i++)
		CHECK(buf[i] == c);
}

/*
 * Publication replaces folios that pipes still reference with copies.
 * Exercises large and base folios, the reference fix-up for large folios,
 * read-only mappings and the allocation failure path under the debug kernel.
 */
static void snapshot_publication(void)
{
	static char data[65536], copy[65536];
	char ro_path[64];
	int fd, ro, pipefd[2];
	struct iovec iov;
	char *p, *view;
	loff_t off = 0;

	memset(data, 'S', sizeof(data));
	CHECK(!pipe(pipefd) && fcntl(pipefd[1], F_SETPIPE_SZ, 2 * sizeof(data)) > 0);

	/* write() builds large folios. */
	fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	CHECK(fd >= 0 && write(fd, data, sizeof(data)) == sizeof(data));
	CHECK(splice(fd, &off, pipefd[1], NULL, sizeof(data), 0) == sizeof(data));
	/*
	 * Fail only the 64 KiB copy. Slab and dentry allocations stay below
	 * order 4 and would otherwise absorb a single injected failure.
	 */
	if (inject_faults) {
		setting(FAIL_ALLOC "task-filter", "Y");
		setting(FAIL_ALLOC "min-order", "4");
		setting(FAIL_ALLOC "times", "-1");
		setting(FAIL_ALLOC "probability", "100");
		CHECK(inject_linkat(fd, "/cache/spliced") == -1 && errno == ENOMEM);
		setting(FAIL_ALLOC "min-order", "0");
		setting(FAIL_ALLOC "probability", "0");
		/* A failed publication leaves a writable builder. */
		p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
		CHECK(p != MAP_FAILED && p[0] == 'S' && !munmap(p, 4096));
	}
	CHECK(!linkat(fd, "", AT_FDCWD, "/cache/spliced", AT_EMPTY_PATH));
	CHECK(!close(fd));

	/* A mapped builder makes base folios. */
	fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	CHECK(fd >= 0 && !ftruncate(fd, 16384));
	snprintf(ro_path, sizeof(ro_path), "/proc/self/fd/%d", fd);
	ro = open(ro_path, O_RDONLY);
	CHECK(ro >= 0);
	view = mmap(NULL, 16384, PROT_READ, MAP_SHARED, ro, 0);
	CHECK(view != MAP_FAILED && !close(ro));
	p = mmap(NULL, 16384, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	CHECK(p != MAP_FAILED);
	memset(p, 'M', 16384);
	CHECK(view[8192] == 'M');
	iov.iov_base = p;
	iov.iov_len = 16384;
	CHECK(vmsplice(pipefd[1], &iov, 1, 0) == 16384);
	CHECK(!munmap(p, 16384));
	CHECK(!linkat(fd, "", AT_FDCWD, "/cache/vmspliced", AT_EMPTY_PATH));
	CHECK(view[0] == 'M' && view[16383] == 'M');
	CHECK(!close(fd));

	fd = open("/cache/spliced", O_RDONLY);
	CHECK(fd >= 0 && pread(fd, copy, sizeof(copy), 0) == sizeof(copy));
	CHECK(!memcmp(data, copy, sizeof(copy)) && !close(fd));
	drain(pipefd[0], 'S', sizeof(data));
	drain(pipefd[0], 'M', 16384);
	CHECK(!close(pipefd[0]) && !close(pipefd[1]));
	fd = open("/cache/vmspliced", O_RDONLY);
	CHECK(fd >= 0 && pread(fd, copy, 16384, 0) == 16384 && !close(fd));
	for (int i = 0; i < 16384; i++)
		CHECK(copy[i] == 'M');
	CHECK(!munmap(view, 16384));
	reclaim();
	CHECK(access("/cache/spliced", F_OK) == -1 && errno == ENOENT);
	CHECK(access("/cache/vmspliced", F_OK) == -1 && errno == ENOENT);
	puts("PASS publication snapshots folios held by pipes");
}

static void named_publication(void)
{
	const char *stage = "/cache/in/build.tmp";
	const char *dest = "/cache/out/leaf/named";
	int fd, old = -1;
	char buf[4];

	CHECK(!mkdir("/cache/in", 0700));
	CHECK(!mkdir("/cache/out", 0700));
	CHECK(!mkdir("/cache/out/leaf", 0700));
	CHECK(mkdir("/cache/extra", 0700) == -1 && errno == ENOSPC);
	for (int i = 0; i < 2; i++) {
		fd = open(stage, O_CREAT | O_WRONLY | O_EXCL, 0600);
		CHECK(fd >= 0 && write(fd, i ? "new" : "old", 3) == 3);
		CHECK(!fsync(fd) && !close(fd));
		CHECK(!setxattr(stage, "user.test", "tag", 3, 0));
		CHECK(rmdir("/cache/in") == -1 && errno == ENOTEMPTY);
		reclaim();
		CHECK(!rename(stage, dest));
		if (!i) {
			old = open(dest, O_RDONLY);
			CHECK(old >= 0);
		}
	}
	CHECK(getxattr(dest, "user.test", buf, sizeof(buf)) == 3);
	CHECK(!memcmp(buf, "tag", 3));
	fd = open(dest, O_RDONLY);
	CHECK(fd >= 0 && !unlink(dest));
	CHECK(read(old, buf, 3) == 3 && !memcmp(buf, "old", 3));
	CHECK(read(fd, buf, 3) == 3 && !memcmp(buf, "new", 3));
	CHECK(!close(old) && !close(fd));
	close(publish("/cache/out/leaf/idle", 7));
	CHECK(!rename("/cache/out/leaf", "/cache/in/moved"));
	reclaim();
	CHECK(access("/cache/in/moved/idle", F_OK) == -1 && errno == ENOENT);
	CHECK(!rmdir("/cache/in/moved"));
	CHECK(!rmdir("/cache/in"));
	CHECK(!rmdir("/cache/out"));
	puts("PASS nested rename, metadata, replacement, pinned readers and reclaim");
}

static void quota_reclaim(void)
{
	int fd, pinned;
	char buf;

	CHECK(!mount("none", "/cache", "evictfs", MS_NOSUID | MS_NODEV,
		     "size=16K,max_files=2,staging_suffix=.tmp"));
	CHECK(!mkdir("/cache/a", 0700));
	CHECK(!mkdir("/cache/b", 0700));
	pinned = publish("/cache/held", 42);
	close(publish("/cache/a/idle", 1));
	/* ->create already holds a directory lock, first same then sibling. */
	for (int i = 0; i < 2; i++) {
		const char *path = i ? "/cache/b/n.tmp" : "/cache/a/n.tmp";

		fd = open(path, O_CREAT | O_EXCL | O_RDWR, 0600);
		CHECK(fd >= 0 && write(fd, "x", 1) == 1);
		CHECK(access("/cache/a/idle", F_OK) == -1 && errno == ENOENT);
		CHECK(!close(fd) && !rename(path, "/cache/a/idle"));
	}
	/* ->tmpfile has no parent lock. */
	fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	CHECK(fd >= 0 && !close(fd));
	CHECK(!close(pinned));
	/* Page charge under the builder's inode lock. */
	fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	CHECK(fd >= 0 && !ftruncate(fd, 16384));
	CHECK(access("/cache/held", F_OK) == -1 && errno == ENOENT);
	CHECK(!linkat(fd, "", AT_FDCWD, "/cache/b/full", AT_EMPTY_PATH));
	CHECK(!close(fd));
	fd = open("/cache", O_TMPFILE | O_RDWR, 0600);
	CHECK(fd >= 0 && write(fd, "y", 1) == 1);
	CHECK(pread(fd, &buf, 1, 0) == 1 && buf == 'y');
	CHECK(access("/cache/b/full", F_OK) == -1 && errno == ENOENT);
	CHECK(!close(fd) && !umount("/cache"));
	puts("PASS quota eviction during named and unnamed create, truncate and write");
}

static void coordination_files(void)
{
	const char *lock = "/cache/job.lock";
	const char *stage = "/cache/download";
	const struct timespec times[] = { { 1000, 1 }, { 2000, 2 } };
	struct dirent *entry;
	char token[16];
	DIR *dir;
	int fd;

	CHECK(!mount("none", "/cache", "evictfs", MS_NOSUID | MS_NODEV,
		     "size=16K,max_files=4,staging=rename,lockfiles"));
	CHECK(!mount(NULL, "/cache", NULL, MS_REMOUNT | MS_NOSUID | MS_NODEV,
		     "size=16K,staging=rename,lockfiles"));
	CHECK(mount(NULL, "/cache", NULL, MS_REMOUNT | MS_NOSUID | MS_NODEV,
		    "size=32K") == -1 && errno == EINVAL);
	CHECK(!symlink("worker", lock));
	fd = open(stage, O_CREAT | O_EXCL | O_RDWR, 0600);
	CHECK(fd >= 0 && write(fd, "x", 1) == 1 && !close(fd));
	dir = opendir("/cache");
	CHECK(dir);
	while ((entry = readdir(dir)))
		CHECK(strcmp(entry->d_name, "download"));
	CHECK(!closedir(dir));
	CHECK(!rename(stage, "/cache/key"));
	CHECK(!utimensat(AT_FDCWD, "/cache/key", times, 0));
	reclaim();
	CHECK(readlink(lock, token, sizeof(token)) == 6 && !memcmp(token, "worker", 6));
	CHECK(!unlink(lock));
	fd = open(lock, O_CREAT | O_RDWR, 0600);
	CHECK(fd >= 0 && !close(fd));
	/* Leave the new lock on the mount to exercise teardown. */
	CHECK(!umount("/cache"));
	puts("PASS rename staging, explicit timestamps and lock lifetime");
}

/* Test real memcg pressure separately from explicit slab reclaim. */
static void distro_pressure(void)
{
	static char block[65536];
	int status;
	pid_t pid;

	CHECK(!mkdir("/groups", 0755));
	CHECK(!mount("none", "/groups", "cgroup2", 0, NULL));
	setting("/groups/cgroup.subtree_control", "+memory");
	CHECK(!mkdir("/groups/cache", 0755));
	setting("/groups/cache/memory.high", "16777216");
	setting("/groups/cache/memory.max", "67108864");
	CHECK(!mount("none", "/cache", "evictfs", MS_NOSUID | MS_NODEV, "size=128M"));
	pid = fork();
	CHECK(pid >= 0);
	if (!pid) {
		unsigned char byte;
		int pin;

		setting("/groups/cache/cgroup.procs", "0");
		pin = publish("/cache/pin", 42);
		memset(block, 'A', sizeof(block));
		for (int i = 0; i < 96; i++) {
			char path[64];
			int fd = open("/cache", O_TMPFILE | O_RDWR, 0600);

			CHECK(fd >= 0);
			for (int j = 0; j < 16; j++)
				CHECK(write(fd, block, sizeof(block)) == sizeof(block));
			snprintf(path, sizeof(path), "/cache/%d", i);
			CHECK(!linkat(fd, "", AT_FDCWD, path, AT_EMPTY_PATH));
			CHECK(!close(fd));
		}
		CHECK(access("/cache/0", F_OK) == -1 && errno == ENOENT);
		CHECK(!access("/cache/pin", F_OK));
		CHECK(pread(pin, &byte, 1, 0) == 1 && byte == 42);
		CHECK(!close(pin));
		_exit(0);
	}
	CHECK(waitpid(pid, &status, 0) == pid && status == 0);
	CHECK(!umount("/cache"));
	CHECK(!rmdir("/groups/cache"));
	CHECK(!umount("/groups"));
	CHECK(!rmdir("/groups"));
	puts("PASS cgroup pressure, pinned reader and 96 MiB through a 64 MiB limit");
}

static void exercise(void)
{
	pid_t pid;
	int status, fd;
	unsigned char *p;

	CHECK(!mount("none", "/cache", "evictfs", MS_NOSUID | MS_NODEV, "size=1M,max_files=128,max_dirs=3,staging_suffix=.tmp"));
	named_publication();
	if (inject_faults)
		allocation_failures();
	snapshot_publication();
	close(publish("/cache/test", 42));
	fd = open("/cache/test", O_RDONLY);
	CHECK(fd >= 0);
	p = mmap(NULL, 8192, PROT_READ, MAP_SHARED, fd, 0);
	CHECK(p != MAP_FAILED);
	close(fd);
	close(publish("/cache/idle", 43));
	reclaim();
	CHECK(!access("/cache/test", F_OK) && p[4096] == 42);
	CHECK(access("/cache/idle", F_OK) == -1 && errno == ENOENT);
	CHECK(!munmap(p, 8192));
	reclaim();
	CHECK(access("/cache/test", F_OK) == -1 && errno == ENOENT);

	pid = fork();
	CHECK(pid >= 0);
	if (pid == 0) {
		for (int i = 0; i < 1000; ++i) {
			unsigned char buf[8192];

			fd = open("/cache/churn", O_RDONLY);
			if (fd < 0) {
				CHECK(errno == ENOENT);
				continue;
			}
			CHECK(read(fd, buf, sizeof(buf)) == sizeof(buf));
			CHECK(buf[0] == buf[8191]);
			CHECK(!access("/cache/churn", F_OK));
			close(fd);
		}
		_exit(0);
	}
	for (int i = 0; i < 40; ++i) {
		if (access("/cache/churn", F_OK))
			close(publish("/cache/churn", i));
		reclaim();
	}
	CHECK(waitpid(pid, &status, 0) == pid && status == 0);
	CHECK(!umount("/cache"));
}

int main(void)
{
	CHECK(getpid() == 1);
	if (inject_faults)
		CHECK(!mount("debugfs", "/debug", "debugfs", 0, NULL));
	CHECK(!mount("proc", "/proc", "proc", 0, NULL));
	for (int i = 0; i < 3; ++i) {
		int fd = open("/evictfs.ko", O_RDONLY);

		CHECK(fd >= 0);
		CHECK(!syscall(SYS_finit_module, fd, "", 0));
		close(fd);
		if (!inject_faults && i == 0)
			distro_pressure();
		quota_reclaim();
		coordination_files();
		exercise();
		CHECK(!syscall(SYS_delete_module, "evictfs", O_NONBLOCK));
	}
	puts(inject_faults ? "PASS evictfs diagnostic kernel" : "PASS evictfs distribution kernel");
	fflush(stdout);
	reboot(RB_POWER_OFF);
	return 1;
}
