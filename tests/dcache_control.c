// SPDX-License-Identifier: GPL-2.0-only
/* PID 1 in a diskless tmpfs-only reference kernel. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/wait.h>
#include <unistd.h>

#define CHECK(cond) do { if (!(cond)) { perror(#cond); _exit(1); } } while (0)

int main(void)
{
	const char *name = "/cache/key";
	int status, fd;
	pid_t pid;

	CHECK(getpid() == 1);
	CHECK(!mount("none", "/cache", "tmpfs", 0, NULL));
	puts("BEGIN tmpfs lookup and unhash control");
	fflush(stdout);
	pid = fork();
	CHECK(pid >= 0);
	if (!pid) {
		for (int i = 0; i < 16000; i++)
			CHECK(!access(name, F_OK) || errno == ENOENT);
		_exit(0);
	}
	for (int i = 0; i < 2000; i++) {
		fd = open(name, O_CREAT | O_EXCL | O_RDWR, 0600);
		CHECK(fd >= 0);
		/* Hold the file across unlink to force d_drop under d_lock. */
		CHECK(!unlink(name));
		CHECK(!close(fd));
	}
	CHECK(waitpid(pid, &status, 0) == pid && !status);
	CHECK(!umount("/cache"));
	puts("COMPLETE tmpfs lookup and unhash control");
	fflush(stdout);
	reboot(RB_POWER_OFF);
	return 1;
}
