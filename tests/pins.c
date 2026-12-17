// SPDX-License-Identifier: GPL-2.0-only
/*
 * Page pins across publication. Run as root in the test VM:
 *   pins MOUNT DELAYED_BLOCK_DEVICE
 *
 * The block device must return 'B' bytes and delay reads by about two
 * seconds (dm-delay over brd). An O_DIRECT read pins the destination pages
 * until the device completes, independently of the VMA that supplied them.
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

/* An in-flight device write must not land in a published object. */
static void dma_across_publish(const char *dev)
{
	aio_context_t ctx = 0;
	struct iocb cb = { 0 }, *cbs[1] = { &cb };
	struct io_event ev;
	char check[LEN];
	int fd, blk, ret, err, reader;
	long ret2;
	char *p = builder(&fd);

	blk = open(dev, O_RDONLY | O_DIRECT);
	CHECK(blk >= 0);
	CHECK(!syscall(SYS_io_setup, 1, &ctx));
	cb.aio_fildes = blk;
	cb.aio_lio_opcode = IOCB_CMD_PREAD;
	cb.aio_buf = (unsigned long)p;
	cb.aio_nbytes = LEN;
	CHECK(syscall(SYS_io_submit, ctx, 1, cbs) == 1);
	/* The read is now queued in dm-delay with p's pages pinned. */
	CHECK(!munmap(p, LEN));
	CHECK(!fsync(fd));
	ret = publish(fd, "dma");
	err = errno;
	while ((ret2 = syscall(SYS_io_getevents, ctx, 1, 1, &ev, NULL)) < 0 && errno == EINTR)
		;
	CHECK(ret2 == 1);
	CHECK(ev.res == LEN);
	CHECK(!syscall(SYS_io_destroy, ctx));
	if (!ret) {
		reader = open("dma", O_RDONLY);
		CHECK(reader >= 0 && pread(reader, check, LEN, 0) == LEN);
		close(reader);
		if (!all(check, 'A', LEN)) {
			fprintf(stderr, "FAIL published object changed after publication (%s)\n",
				all(check, 'B', LEN) ? "device data" : "mixed");
			exit(1);
		}
		fprintf(stderr, "FAIL publication succeeded with a write pin outstanding\n");
		exit(1);
	}
	CHECK(err == EBUSY);
	/* The pin drops at completion, so the builder can publish its final data. */
	CHECK(!publish(fd, "dma"));
	CHECK(pread(fd, check, LEN, 0) == LEN && all(check, 'B', LEN));
	close(fd);
	close(blk);
	CHECK(!unlink("dma") || errno == EPERM);
	puts("PASS in-flight O_DIRECT read into an unmapped builder blocks publication with EBUSY, retry after completion");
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
		/* Linux allowed it. Publication must then refuse until unregister. */
		CHECK(!munmap(p, LEN));
		errno = 0;
		CHECK(publish(fd, "ring") && errno == EBUSY);
		CHECK(!syscall(__NR_io_uring_register, ring, IORING_UNREGISTER_BUFFERS, NULL, 0));
		CHECK(!publish(fd, "ring"));
		puts("PASS long-term fixed buffer on a builder blocks publication until unregistered");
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
	CHECK(argc == 3 && !chdir(argv[1]));
	fixed_buffers();
	dma_across_publish(argv[2]);
	return 0;
}
