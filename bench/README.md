# evictfs and tmpfs microbenchmarks

For the cache hit rate and latency comparison under memory pressure, see
[evictfs and the userspace eviction daemon](sidebyside/README.md).

Run `make benchmark` from the project root after `make setup`. Use the dedicated
Lima guest, with no other tests running. The target replaces the files under
[results](results/). Set `BENCH_ROUNDS` to an even number of at least two to
change the number of pairs. Use `BENCH_RESULTS=/tmp/evictfs-run` to save
a run separately. To regenerate its summary and chart, pass the same
environment variable to `python3 bench/report.py` on the host. The
microbenchmarks include P99.9 for at least 10,000 operations and P99.99 for
at least 100,000.

To compare an earlier build, save its evictfs.ko inside the dedicated Linux
guest before rebuilding. Pass its absolute guest path in `BENCH_BASELINE`
and use a multiple of six rounds, for example
`BENCH_ROUNDS=6 BENCH_BASELINE=/path/to/previous.ko make benchmark`.
Only use a trusted module built for the running guest kernel. The default
run compares the current module with tmpfs.

## First alpha

The [source used for this run](https://github.com/rustyconover/evictfs/tree/ecf127b865955c921053c6163464508d810c3385)
ran on Apple Silicon in a 3 GiB Debian ARM64 VM with Linux
`6.12.122+deb13-cloud-arm64`, GCC 14.2, four vCPUs and no guest swap.
The table reports the median paired change in open, read and close
operations per second over six rounds. Each filesystem ran first three
times. Positive values favor evictfs.

| File size | 1 worker | 4 workers |
|---|---:|---:|
| 4 KiB | −4.72% | −14.45% |
| 64 KiB | +16.08% | +22.81% |
| 1 MiB | +28.18% | −13.91% |

With four workers reading 1 MiB files, tmpfs won all six rounds. In the
[earlier run](results/reclaim/README.md), evictfs led in this case. We
cannot separate changes in the host workload from changes in the module
by comparing runs taken at different times.

[Raw pairs](results/alpha1/raw.csv) · [Append cases](results/alpha1/append.csv) · [All 41 cases](results/alpha1/summary.csv) · [Pressure results](results/alpha1/pressure.csv)

### Reproduce the results

From the repository root, `python3 bench/verify.py` (Python 3.10 or newer)
rebuilds the summary in a temporary directory, prints both comparisons
and checks the occupancy plot against its recorded samples. No VM is needed.

To repeat the workload from this revision on Apple Silicon with Lima
installed, use a dedicated 3 GiB guest. This writes results outside the
checkout and leaves the historical CSVs intact.

```sh
make setup
export BENCH_RESULTS="$(mktemp -d)"
BENCH_ROUNDS=6 make benchmark
make stop
echo "$BENCH_RESULTS"
```

Open `comparison.html` in that directory to explore the new measurements.
The [userspace comparison](sidebyside/README.md#running-the-workload)
uses a separate 8 GiB guest and a longer workload.

## Previous measurements

The [resident page accounting run](results/reclaim/README.md) compares
evictfs with `ac8eb3a` and tmpfs. It also covers open and close contention,
extreme latency under memory pressure and the cost of making a writable copy.

## Original recorded run

The [interactive chart](results/comparison.html) and [summary](results/summary.csv)
cover the original evictfs module, the updated module and tmpfs on the same
guest. Each of the six possible orders ran once per case. The [main run](results/raw.csv)
has 558 measurements across 31 cases. The [append run](results/append.csv)
adds 180 measurements across ten cases.

The following results measure open, full read and close. Percentages show
the median change in operations per second within each round.

| Object | Workers | Updated vs original | Updated vs tmpfs |
|---|---:|---:|---:|
| 4 KiB | 1 | −1.0% | −1.8% |
| 4 KiB | 4 | −1.5% | −11.2% |
| 64 KiB | 1 | +33.5% | +52.3% |
| 64 KiB | 4 | +37.0% | +44.5% |
| 1 MiB | 1 | +60.2% | +78.5% |
| 1 MiB | 4 | +20.6% | +40.7% |

Large writes now request folios of up to 64 KiB. The updated module beat
the original on all six runs of each 64 KiB and 1 MiB full-read case.
For single-worker 1 MiB reads with a pre-opened descriptor, the gain was
61.5%. The four-worker 4 KiB case remains slower than tmpfs. The earlier
module's performance relative to tmpfs changed substantially between sessions,
so use within-round comparisons instead of comparing absolute rates with
historical results. The experiment measures the combined code changes.

For the additional append cases, a single worker built each 1 MiB file
using O_APPEND. With 64 KiB appends, full reads gained 41.8% over the original
module. With 4 KiB appends the change was −0.5%. See [write semantics](../WRITES.md).

## Method

- Apple Silicon host, Lima VZ, Debian ARM64 Linux 6.12.115+deb13.1-cloud-arm64,
  four virtual CPUs, 3 GiB guest RAM, no swap. GCC with -O2 and pthreads.
  Workers have guest CPU affinity. The host schedules the virtual CPUs.
- Every size and worker combination starts with a fresh private mount for each
  filesystem. Both use noatime, nodev, nosuid, noexec and size=1G. tmpfs uses
  noswap and nr_inodes=131072. evictfs uses max_files=131072. These limits
  leave headroom above the largest test set. tmpfs permits mutable files,
  but both workloads publish each name once and then only read it.
- Each round uses the same seeded uniform access sequence. Within a round,
  case order is shuffled. The order rotates through all permutations.
  The test warms each operation with an extra 1/16 of its measured count.
  Threads synchronize after warmup. Throughput uses total completed operations
  divided by wall time from the earliest start to the last finish. Per-operation
  clocks use CLOCK_MONOTONIC_RAW, so short operations include clock overhead.
- Publish measures O_TMPFILE, one full write, linkat, and close. Each run writes
  256 MiB plus warmup. Input buffers are prefilled. Every published file is
  checked for exact size and content outside the timer. Unmount and deletion
  costs are excluded. The benchmark never forces reclamation during timing.
- Readers use a 64 MiB subset. Successful opens include close. Misses probe
  absent names. Full reads use one pread into a reusable buffer. The held
  variant opens the entire hot set before timing. Mapping includes open, mmap,
  reading one byte on each page, munmap and close. It measures page access,
  not full-payload copy bandwidth.
- TCP uses one sender and a concurrent receiver on a second guest CPU.
  Timing includes open, sendfile and close per object over a persistent
  loopback connection. The receiver's total byte count is checked after the
  timed sends. Timing ends at sender completion. There is no HTTP, TLS, NIC,
  or remote client, and no claim about end-to-end web request latency.
- The summary reports separate medians of each filesystem's absolute rates
  and per-run p50/p99 latencies. The percentage column uses the median of
  100 × (updated rate / reference rate − 1) calculated within each round. Dividing
  the two median rates can give a different value. Quartiles describe observed
  variation. Six rounds on one virtual machine cannot establish small effects
  reliably. Individual large-object publication runs have only 256 samples.

## Memory pressure

These results predate page-based shrinker accounting. The shrinker then
counted objects, so reclaim freed 128 objects at a time. See the
[neighbors test](../docs/testing.md#next-to-tmpfs-ramfs-and-disk-cache)
for current behavior.

The [separate pressure test](results/pressure.csv) mounted both filesystems in
the same guest and alternated population order across four trials. Each had
256 idle 2 MiB files and one mapped 2 MiB file with its descriptor closed.
Anonymous allocations grew in 8 MiB increments until evictions appeared.
No drop_caches call was made. After the first observed reclaim event evictfs
had dropped 128 idle files in three trials and all 256 in one trial. tmpfs
retained every name. Both mapped objects passed a full content check. The
number of objects in this batch is specific to the test. Logical lengths do
not measure physical memory returned.
