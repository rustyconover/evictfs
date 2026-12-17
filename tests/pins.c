// SPDX-License-Identifier: GPL-2.0-only
/*
 * Writes and references in flight across publication. Run as root in the VM:
 *   pins MOUNT DELAYED_BLOCK_DEVICE [NFS_FILE NFS_SERVER_PATH]
 *
 * Both sources return 'B' bytes about two seconds after a read is issued.
 * The block device is dm-delay over brd: an O_DIRECT read pins the builder
 * pages. NFS_FILE is a loopback NFS mount of an ext4 file on dm-delay: an
 * O_DIRECT read holds plain page references until the reply arrives.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/aio_abi.h>
#include <linux/io_uring.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#define LEN (64 * 1024)
#define CHECK(cond) do { if (!(cond)) { \
	fprintf(stderr, "%s:%d: %s: %s\n", __FILE__, __LINE__, #cond, strerror(errno)); \
	exit(1); } } while (0)

static int failures;

static int publish(int fd, const char *name)
{
	return linkat(fd, "", AT_FDCWD, name, AT_EMPTY_PATH);
}

static int all(const char *buf, char c, size_t n)
{
	for (size_t i = 0; i < n; i++)
		if (buf[i] != c)
			return 0;
	return 1;
}

static char *builder(int *fd)
{
	char *p;

	*fd = open(".", O_TMPFILE | O_RDWR, 0600);
	CHECK(*fd >= 0);
	CHECK(!ftruncate(*fd, LEN));
	p = mmap(NULL, LEN, PROT_READ | PROT_WRITE, MAP_SHARED, *fd, 0);
	CHECK(p != MAP_FAILED);
	memset(p, 'A', LEN);
	return p;
}

/*
 * An in-flight write into a builder must not land in the published object.
 * The source is a delayed block device (the read holds FOLL_PIN pins) or a
 * delayed NFS file (the read holds plain page references). Publication must
 * succeed and snapshot the data. The late write lands outside the object.
 * A read-only mapping made before publication must see the snapshot too.
 */
static void write_across_publish(const char *src, const char *label, const char *server)
{
	aio_context_t ctx = 0;
	struct iocb cb = { 0 }, *cbs[1] = { &cb };
	struct io_event ev;
	struct timespec now = { 0 };
	char check[LEN], name[64];
	int fd, in, ret, reader, rofd;
	long got;
	char *p = builder(&fd), *ro;

	/* Map through a read-only open: a shared map of an O_RDWR fd may write. */
	snprintf(name, sizeof(name), "/proc/self/fd/%d", fd);
	rofd = open(name, O_RDONLY);
	CHECK(rofd >= 0);
	ro = mmap(NULL, LEN, PROT_READ, MAP_SHARED, rofd, 0);
	CHECK(ro != MAP_FAILED && all(ro, 'A', LEN));
	close(rofd);
	if (server) {
		/* Make the NFS server read its disk, which dm-delay slows down. */
		int s = open(server, O_RDONLY);

		CHECK(s >= 0 && !posix_fadvise(s, 0, 0, POSIX_FADV_DONTNEED));
		close(s);
	}
	in = open(src, O_RDONLY | O_DIRECT);
	CHECK(in >= 0);
	CHECK(!syscall(SYS_io_setup, 1, &ctx));
	cb.aio_fildes = in;
	cb.aio_lio_opcode = IOCB_CMD_PREAD;
	cb.aio_buf = (unsigned long)p;
	cb.aio_nbytes = LEN;
	CHECK(syscall(SYS_io_submit, ctx, 1, cbs) == 1);
	CHECK(!munmap(p, LEN));
	CHECK(!fsync(fd));
	snprintf(name, sizeof(name), "late-%s", label);
	ret = publish(fd, name) ? errno : 0;
	/* The race is only real if the write was still outstanding. */
	CHECK(syscall(SYS_io_getevents, ctx, 0, 1, &ev, &now) == 0);
	while ((got = syscall(SYS_io_getevents, ctx, 1, 1, &ev, NULL)) < 0 && errno == EINTR)
		;
	CHECK(got == 1 && ev.res == LEN);
	CHECK(!syscall(SYS_io_destroy, ctx));
	close(in);
	if (ret) {
		fprintf(stderr, "FAIL %s: publication with a write in flight: %s\n",
			label, strerror(ret));
		failures++;
		return;
	}

	reader = open(name, O_RDONLY);
	CHECK(reader >= 0 && pread(reader, check, LEN, 0) == LEN);
	close(reader);
	if (!all(check, 'A', LEN)) {
		fprintf(stderr, "FAIL %s: published object changed after publication (%s)\n",
			label, all(check, 'B', LEN) ? "late write landed" : "mixed");
		failures++;
		return;
	}
	CHECK(pread(fd, check, LEN, 0) == LEN && all(check, 'A', LEN));
	if (!all(ro, 'A', LEN)) {
		fprintf(stderr, "FAIL %s: a read-only mapping saw the late write\n", label);
		failures++;
		return;
	}
	CHECK(!munmap(ro, LEN));
	close(fd);
	printf("PASS %s: publication with a direct read in flight snapshots the builder; "
	       "the late write misses the object and its mappings\n", label);
}

/*
 * Plain references from splice, vmsplice and sendfile do not write. They
 * must not block publication or change what readers of the pipe receive.
 */
static void references_in_flight(void)
{
	char check[LEN];
	int fd, p[2], size = LEN, reader;
	loff_t off = 0;
	char *map;
	struct iovec iov;

	/* Written with write(), spliced into a pipe that nobody drains yet. */
	fd = open(".", O_TMPFILE | O_RDWR, 0600);
	CHECK(fd >= 0);
	memset(check, 'S', LEN);
	CHECK(write(fd, check, LEN) == LEN);
	CHECK(!pipe(p) && fcntl(p[1], F_SETPIPE_SZ, size) >= size);
	CHECK(splice(fd, &off, p[1], NULL, LEN, 0) == LEN);
	CHECK(!publish(fd, "spliced"));
	close(fd);
	CHECK(read(p[0], check, LEN) == LEN && all(check, 'S', LEN));
	reader = open("spliced", O_RDONLY);
	CHECK(reader >= 0 && pread(reader, check, LEN, 0) == LEN && all(check, 'S', LEN));
	close(reader);

	/* Filled through a shared mapping, then gifted by address. */
	map = builder(&fd);
	iov.iov_base = map;
	iov.iov_len = LEN;
	CHECK(vmsplice(p[1], &iov, 1, 0) == LEN);
	CHECK(!munmap(map, LEN));
	CHECK(!publish(fd, "vmspliced"));
	close(fd);
	CHECK(read(p[0], check, LEN) == LEN && all(check, 'A', LEN));
	reader = open("vmspliced", O_RDONLY);
	CHECK(reader >= 0 && pread(reader, check, LEN, 0) == LEN && all(check, 'A', LEN));
	close(reader);
	close(p[0]);
	close(p[1]);
	puts("PASS splice and vmsplice references in flight do not block publication");
}

static long ring_setup(struct io_uring_params *params)
{
	memset(params, 0, sizeof(*params));
	return syscall(__NR_io_uring_setup, 1, params);
}

/* io_uring fixed buffers are long-term pins with write access. */
static void fixed_buffers(void)
{
	struct io_uring_params params;
	struct iovec iov = { .iov_len = LEN };
	int ring, fd, ro;
	long ret;
	char *p = builder(&fd), *q;

	ring = ring_setup(&params);
	CHECK(ring >= 0);
	iov.iov_base = p;
	ret = syscall(__NR_io_uring_register, ring, IORING_REGISTER_BUFFERS, &iov, 1);
	if (!ret) {
		/* Linux allowed it. Publication must snapshot past the pin. */
		CHECK(!munmap(p, LEN));
		CHECK(!publish(fd, "ring"));
		CHECK(!syscall(__NR_io_uring_register, ring, IORING_UNREGISTER_BUFFERS, NULL, 0));
		puts("PASS long-term fixed buffer on a builder does not block publication");
	} else {
		CHECK(errno == EFAULT || errno == EOPNOTSUPP);
		printf("PASS kernel refuses a long-term writable pin of a builder mapping (%s)\n",
		       strerror(errno));
		CHECK(!munmap(p, LEN));
		CHECK(!publish(fd, "ring"));
	}
	close(fd);

	/* A published object is only mappable read-only and shared. */
	ro = open("ring", O_RDONLY);
	CHECK(ro >= 0);
	q = mmap(NULL, LEN, PROT_READ, MAP_SHARED, ro, 0);
	CHECK(q != MAP_FAILED);
	iov.iov_base = q;
	errno = 0;
	CHECK(syscall(__NR_io_uring_register, ring, IORING_REGISTER_BUFFERS, &iov, 1) &&
	      (errno == EFAULT || errno == EOPNOTSUPP));
	CHECK(!munmap(q, LEN));

	/* Private writable copies are pinned as anonymous COW pages instead. */
	q = mmap(NULL, LEN, PROT_READ | PROT_WRITE, MAP_PRIVATE, ro, 0);
	CHECK(q != MAP_FAILED);
	iov.iov_base = q;
	if (!syscall(__NR_io_uring_register, ring, IORING_REGISTER_BUFFERS, &iov, 1)) {
		memset(q, 'C', LEN);
		CHECK(!syscall(__NR_io_uring_register, ring, IORING_UNREGISTER_BUFFERS, NULL, 0));
	}
	CHECK(!munmap(q, LEN));
	{
		char check[LEN];

		CHECK(pread(ro, check, LEN, 0) == LEN && all(check, 'A', LEN));
	}
	close(ro);
	close(ring);
	puts("PASS published objects reject writable fixed buffers and private pins stay private");
}

int main(int argc, char **argv)
{
	CHECK((argc == 3 || argc == 5) && !chdir(argv[1]));
	fixed_buffers();
	references_in_flight();
	write_across_publish(argv[2], "block", NULL);
	if (argc == 5)
		write_across_publish(argv[3], "nfs", argv[4]);
	return failures ? 1 : 0;
}
