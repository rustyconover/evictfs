// SPDX-License-Identifier: GPL-2.0-only
// Anonymous memory neighbour for the side-by-side benchmark.
//
//   hog CYCLES TARGET_MIB RAMP_S HOLD_S GAP_S
//
// Each cycle grows to TARGET_MIB in 64 MiB steps spread over RAMP_S seconds,
// holds for HOLD_S, frees everything and idles for GAP_S. Prints one CSV row
// per step: cycle,step,t_ms,alloc_ms. A slow step means the kernel had to
// reclaim memory for it.
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define STEP (64UL << 20)

static double now_ms(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1e3 + ts.tv_nsec / 1e6;
}

static void sleep_until(double t)
{
	double d = t - now_ms();

	if (d > 0)
		usleep((useconds_t)(d * 1e3));
}

int main(int argc, char **argv)
{
	int cycles, steps;
	double ramp, hold, gap, start;
	char **chunks;

	if (argc != 6)
		return 2;
	cycles = atoi(argv[1]);
	steps = (int)((atol(argv[2]) << 20) / STEP);
	ramp = atof(argv[3]) * 1e3;
	hold = atof(argv[4]) * 1e3;
	gap = atof(argv[5]) * 1e3;
	chunks = calloc(steps, sizeof(*chunks));
	start = now_ms();
	setvbuf(stdout, NULL, _IOLBF, 0);
	printf("cycle,step,t_ms,alloc_ms\n");
	for (int c = 0; c < cycles; c++) {
		double base = now_ms();

		for (int s = 0; s < steps; s++) {
			double t0;

			sleep_until(base + ramp * s / steps);
			t0 = now_ms();
			chunks[s] = mmap(NULL, STEP, PROT_READ | PROT_WRITE,
					 MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
			if (chunks[s] == MAP_FAILED)
				return 1;
			/* Nonzero so nothing can be deduplicated or left as the zero page. */
			memset(chunks[s], 0x5a, STEP);
			printf("%d,%d,%.0f,%.1f\n", c, s, t0 - start, now_ms() - t0);
		}
		sleep_until(now_ms() + hold);
		for (int s = 0; s < steps; s++)
			munmap(chunks[s], STEP);
		sleep_until(now_ms() + gap);
	}
	return 0;
}
