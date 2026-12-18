// SPDX-License-Identifier: GPL-2.0-only
// Run only on a fresh, private test mount. Each invocation measures one size.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/sendfile.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <fcntl.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d: %s (%s)\n", \
        __LINE__, #x, strerror(errno)); exit(1); } } while (0)
#define MIB (1024u * 1024u)
enum job { PUBLISH, OPEN, MISS, READ, HELD, MAP, SEND };
static const char *labels[] = {"publish", "open", "miss", "read", "held", "map", "sendfile"};
static char (*names)[24], (*missing)[24];
static unsigned size, workers, objects, hot, page, seed, append_size;
static pthread_barrier_t ready;
static int tx, rx, *held;
static uint64_t received;

struct worker {
    enum job job;
    unsigned id, count, warm;
    uint64_t *latencies, start, end;
};

static uint64_t now(void)
{
    struct timespec t;
    CHECK(!clock_gettime(CLOCK_MONOTONIC_RAW, &t));
    return t.tv_sec * 1000000000ull + t.tv_nsec;
}

static void pin(unsigned cpu)
{
    cpu_set_t mask;
    CPU_ZERO(&mask);
    CPU_SET(cpu, &mask);
    CHECK(!sched_setaffinity(0, sizeof(mask), &mask));
}

static void *drain(void *unused)
{
    (void)unused;
    char buf[65536];
    ssize_t n;
    pin(1);
    while ((n = read(rx, buf, sizeof(buf))) > 0)
        received += n;
    CHECK(n == 0);
    return NULL;
}

static void connect_local(void)
{
    struct sockaddr_in addr = {
        .sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)
    };
    socklen_t len = sizeof(addr);
    int listener = socket(AF_INET, SOCK_STREAM, 0);
    CHECK(listener >= 0 && !bind(listener, (void *)&addr, len));
    CHECK(!getsockname(listener, (void *)&addr, &len) && !listen(listener, 1));
    tx = socket(AF_INET, SOCK_STREAM, 0);
    CHECK(tx >= 0 && !connect(tx, (void *)&addr, len));
    rx = accept(listener, NULL, NULL);
    CHECK(rx >= 0 && !close(listener));
}

static void operation(enum job job, unsigned key, unsigned char *buf)
{
    int fd;
    if (job == PUBLISH) {
        fd = open(".", O_TMPFILE | O_RDWR | (append_size ? O_APPEND : 0), 0600);
        CHECK(fd >= 0);
        unsigned chunk = append_size ? append_size : size;
        for (unsigned at = 0; at < size; at += chunk)
            CHECK(write(fd, buf + at, chunk) == chunk);
        CHECK(!linkat(fd, "", AT_FDCWD, names[key], AT_EMPTY_PATH));
    } else if (job == MISS) {
        CHECK(open(missing[key], O_RDONLY) == -1 && errno == ENOENT);
        return;
    } else {
        fd = job == HELD ? held[key] : open(names[key], O_RDONLY);
        CHECK(fd >= 0);
        if (job == READ || job == HELD) {
            CHECK(pread(fd, buf, size, 0) == size);
            CHECK(buf[0] == 0x5a && buf[size - 1] == 0x5a);
        } else if (job == MAP) {
            unsigned char *p = mmap(NULL, size, PROT_READ, MAP_SHARED, fd, 0);
            CHECK(p != MAP_FAILED);
            for (unsigned i = 0; i < size; i += page)
                CHECK(p[i] == 0x5a);
            CHECK(!munmap(p, size));
        } else if (job == SEND) {
            off_t pos = 0;
            while (pos < size)
                CHECK(sendfile(tx, fd, &pos, size - pos) > 0);
        }
    }
    if (job != HELD)
        CHECK(!close(fd));
}

static void *run(void *arg)
{
    struct worker *w = arg;
    pin(w->id);
    unsigned char *buf = malloc(size);
    CHECK(buf);
    memset(buf, 0x5a, size);
    memset(w->latencies, 0, w->count * sizeof(uint64_t));
    uint32_t x = seed + w->id * 100003u;
    for (unsigned i = 0; i < w->warm + w->count; i++) {
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        unsigned key = w->job == PUBLISH ? i * workers + w->id : x % hot;
        if (i == w->warm) {
            pthread_barrier_wait(&ready);
            w->start = now();
        }
        uint64_t before = now();
        operation(w->job, key, buf);
        if (i >= w->warm)
            w->latencies[i - w->warm] = now() - before;
    }
    w->end = now();
    free(buf);
    return NULL;
}

static int compare(const void *a, const void *b)
{
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static void measure(enum job job, unsigned count)
{
    CHECK(count % workers == 0);
    pthread_t threads[4], receiver;
    struct worker w[4];
    unsigned warm = count / 16;
    uint64_t *samples = calloc(count, sizeof(*samples));
    CHECK(samples && warm % workers == 0);
    CHECK(!pthread_barrier_init(&ready, NULL, workers));
    if (job == SEND) {
        connect_local();
        CHECK(!pthread_create(&receiver, NULL, drain, NULL));
    }
    for (unsigned i = 0; i < workers; i++) {
        w[i] = (struct worker){job, i, count / workers, warm / workers,
                              samples + i * (count / workers), 0, 0};
        CHECK(!pthread_create(&threads[i], NULL, run, &w[i]));
    }
    uint64_t first = UINT64_MAX, last = 0;
    for (unsigned i = 0; i < workers; i++) {
        CHECK(!pthread_join(threads[i], NULL));
        if (w[i].start < first) first = w[i].start;
        if (w[i].end > last) last = w[i].end;
    }
    if (job == SEND) {
        CHECK(!close(tx) && !pthread_join(receiver, NULL) && !close(rx));
        CHECK(received == (uint64_t)(count + warm) * size);
    }
    CHECK(!pthread_barrier_destroy(&ready));
    qsort(samples, count, sizeof(*samples), compare);
    printf("%s,%u,%u,%u,%" PRIu64 ",%" PRIu64 ",%" PRIu64,
           labels[job], size, workers, count, last - first,
           samples[(count - 1) / 2], samples[(count * 99u - 1) / 100]);
    // Leave the high percentiles empty unless at least ten observations
    // lie beyond them. Publication of 1 MiB objects has only 256 samples.
    putchar(',');
    if (count >= 10000)
        printf("%" PRIu64, samples[(count * 999ull - 1) / 1000]);
    putchar(',');
    if (count >= 100000)
        printf("%" PRIu64, samples[(count * 9999ull - 1) / 10000]);
    putchar('\n');
    free(samples);
}

int main(int argc, char **argv)
{
    CHECK((argc == 5 || argc == 6) && !chdir(argv[1]));
    if (argc == 6) {
        append_size = atoi(argv[5]);
        CHECK(append_size == 4096 || append_size == 65536);
    }
    size = atoi(argv[2]);
    workers = atoi(argv[3]);
    seed = atoi(argv[4]);
    page = sysconf(_SC_PAGESIZE);
    CHECK((size == 4096 || size == 65536 || size == MIB) && (workers == 1 || workers == 4));
    objects = 256 * MIB / size;
    hot = 64 * MIB / size;
    names = calloc(objects + objects / 16, sizeof(*names));
    missing = calloc(hot, sizeof(*missing));
    CHECK(names && missing);
    for (unsigned i = 0; i < objects + objects / 16; i++)
        snprintf(names[i], sizeof(*names), "item-%08x", i);
    for (unsigned i = 0; i < hot; i++)
        snprintf(missing[i], sizeof(*missing), "miss-%08x", i);

    measure(PUBLISH, objects);
    if (size == 4096) {
        measure(OPEN, 131072);
        measure(MISS, 131072);
    }
    measure(READ, 1024 * MIB / size);
    // Same offsets and random access sequence. Pin the hot set outside
    // the timer to isolate the cost of pread on an already-open object.
    struct rlimit limit;
    CHECK(!getrlimit(RLIMIT_NOFILE, &limit));
    if (limit.rlim_cur < hot + 16) {
        limit.rlim_cur = hot + 16;
        CHECK(!setrlimit(RLIMIT_NOFILE, &limit));
    }
    held = malloc(hot * sizeof(int));
    CHECK(held);
    for (unsigned i = 0; i < hot; i++) {
        held[i] = open(names[i], O_RDONLY);
        CHECK(held[i] >= 0);
    }
    // Diagnostic only. Extra descriptors keep the hot set off the idle
    // lists so the same open/close stream avoids first/last transitions.
    if (getenv("BENCH_PINNED") && size == 4096) {
        labels[OPEN] = "open_pinned";
        measure(OPEN, 131072);
    }
    measure(HELD, 1024 * MIB / size);
    for (unsigned i = 0; i < hot; i++)
        CHECK(!close(held[i]));
    free(held);

    measure(MAP, size == 4096 ? 32768 : 1024 * MIB / size);
    if (workers == 1)
        measure(SEND, 512 * MIB / size);

    // Verify every published object outside the timed windows.
    unsigned char *buf = malloc(size), *expected = malloc(size);
    CHECK(buf && expected);
    memset(expected, 0x5a, size);
    for (unsigned i = 0; i < objects + objects / 16; i++) {
        int fd = open(names[i], O_RDONLY);
        CHECK(fd >= 0 && read(fd, buf, size) == size && !memcmp(buf, expected, size));
        CHECK(read(fd, buf, 1) == 0 && !close(fd));
    }
    return 0;
}
