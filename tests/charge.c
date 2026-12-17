// SPDX-License-Identifier: GPL-2.0-only
/* Isolate the page-cache charge. After memory.max is hit, even a new
 * userspace stack or COW page can cause a cgroup OOM kill. Bind eagerly
 * and prepare the source buffer before moving into the test group.
 */
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static char data[23 * 1024 * 1024];

int main(int argc, char **argv)
{
	int fd, procs;
	ssize_t n;

	if (argc != 3)
		return 2;
	fd = atoi(argv[1]);
	procs = open(argv[2], O_WRONLY);
	memset(data, 'z', sizeof(data));
	if (procs < 0 || write(procs, "0", 1) != 1)
		return 3;
	n = write(fd, data, sizeof(data));
	_exit(n > 0 && n < (ssize_t)sizeof(data) ? 0 : 1);
}
