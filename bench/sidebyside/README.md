# Kernel and userspace eviction under memory pressure

How much useful data can a cache keep while another process needs the RAM?
We ran four clients against a 4 GiB cache in an 8 GiB ARM64 Linux VM. A
second workload repeatedly allocated 5 GiB. Both pressure-aware caches
let it finish. The capacity-only cache exhausted memory on the first ramp.

[Per-run measurements](runs.csv) · [Client](cacheload.py) · [Daemon](psi_evictor.py) · [Memory workload](hog.c) · [Runner](run.py)

## Results

Each timing, hit rate and cache size below is the median of the per-run
values. Hit rates and latencies cover the pressure intervals only.

![Median occupancy for evictfs and tmpfs with userspace eviction during three pressure cycles](../../docs/images/pressure.svg)

| Measurement | evictfs | tmpfs + pressure daemon |
|---|---:|---:|
| Runs completed | 9 of 9 | 3 of 3 |
| Hit rate during pressure | 79.21% | 75.13% |
| Median hit latency | 0.141 ms | 0.169 ms |
| 99th percentile hit latency | 0.444 ms | 0.541 ms |
| Maximum hit latency | 4.421 ms | 1.230 ms |
| Minimum cache size after warmup | 2,170 MiB | 1,279 MiB |

The difference in median hit rate was 4.08 percentage points, or about 41 fewer
refills per 1,000 requests. The median minimum cache size differed by
891 MiB. The daemon freed more space and had shorter latency spikes.
The slowest individual pressure hit across all runs took 8.616 ms on
evictfs and 2.442 ms on tmpfs with the daemon. Neither configuration
recorded a failed fill or a corrupt read during pressure.

With **capacity-only cleanup**, Linux killed the allocating process in
all three runs after 55 or 56 of 240 planned allocation steps. These runs
ended the pressure phase early, so their hit rates and timings are excluded
from the comparison. The allocator was the preferred OOM victim in all
three configurations.

## What the clients did

The [clients](cacheload.py) made independent, seeded requests for 32,768
objects of 256 KiB each, an 8 GiB working set. A Zipf distribution with
exponent 0.9 favored popular objects. A hit includes opening, reading,
closing and verifying the entire object. A miss incurs a simulated 2 ms
fetch before publication. There was no network service in the timing loop.

After 90 seconds of warmup, the [competing process](hog.c) grew in 64 MiB
steps for 20 seconds, held 5 GiB for 30 seconds, freed it, then waited
30 seconds. It repeated this cycle three times. Clients kept running for
another 10 seconds. The shaded intervals cover the three ramps and holds.

## How the policies differ

- **evictfs** used `O_TMPFILE` and `linkat()`. The mount could fill to
  4 GiB. Linux requested whole-file eviction during reclaim.
- **tmpfs with capacity cleanup** used temporary files and `rename()`.
  A Python process scanned the directory every 250 ms plus scan time,
  sorted files by access time on a `strictatime` mount, and trimmed the
  cache from above 95% of capacity to 90%.
- **tmpfs with pressure cleanup** used the same capacity rule and also
  watched [Linux PSI](https://docs.kernel.org/6.12/accounting/psi.html)
  and `MemAvailable`. It acted when stalls totaled 100 ms within a second
  or available memory fell below 512 MiB. It aimed to free at least 5%
  of the cache and restore 1 GiB of available memory. Low available memory
  triggered all 245 pressure cleanups across the three runs. The logs
  recorded no cleanups triggered by a PSI notification.

These are different policies with different amounts of reserved headroom.
The comparison measures the complete implementations, including publication
and cleanup costs. A different daemon threshold would change the tradeoff.

## Reading the data

The [CSV](runs.csv) summarizes the saved runs from the reclaim changes in
`b17c564`, before second-chance eviction in `ffb8717`. The evictfs and tmpfs
runs were collected in separate batches. Matching VM names in the CSV
identify guests only. The trials were unpaired.

Hit rate is verified hits divided by all requests during the 150 seconds
of pressure. Each run contributes one value to each median, regardless
of request count.

Run `python3 bench/verify.py` from the repository root to recompute the
medians and check the plotted lines against [occupancy.csv](occupancy.csv).
The file contains the timestamp and cache size in MiB for each sample in
the 12 completed runs. For each second, the chart takes the nearest sample from each run and
plots the median across runs. It measures published logical bytes on
evictfs and allocated filesystem blocks on tmpfs. Neither measures total
process and kernel memory.

## Running the workload

Use a dedicated 8 GiB guest with the KVM setup in
[`scripts/vm`](../../scripts/vm) and [`scripts/kvm`](../../scripts/kvm).
The runner assumes the Debian guest account and uses `/mnt/bench`.
The default 3 GiB Lima guest is too small. This workload deliberately
exceeds available RAM and can trigger the guest OOM killer.

Run one configuration at a time from the repository root. Use a fresh
guest name for each repetition or save a copy of the output directory
before rerunning the same configuration.

```sh
export EVICTFS_HOST=user@kvm-host EVICTFS_VM=cache01 EVICTFS_VM_MEMORY=8
make setup
SBS_CONFIG=evictfs make sidebyside
SBS_CONFIG=tmpfs-psi make sidebyside
SBS_CONFIG=tmpfs-static make sidebyside
make stop
```

The runner writes the summary and time series under
`bench/results/sidebyside/<vm>/<configuration>/`. Set `SBS_QUICK=1` for a
single shorter cycle. Keep those runs separate from the full results.


### Latency diagnostics

`summary.json` includes the verified hit count and P99, P99.9, P99.99 and
maximum latencies for each phase. Check the count before interpreting
P99.99. With 100,000 hits, about ten observations sit beyond it. Set
`SBS_SLOW_MS=1` for per-request wall and thread CPU timings in the run
log. Logging also records simulated misses and can affect throughput.

To isolate the cost of allocating the read buffer, run the same workload
twice with `SBS_BUFFER=fresh` and `SBS_BUFFER=reuse`. Both use `readv` into
a buffer one byte larger than the object and verify exact length and
content. The former allocates and zeroes a buffer for each hit. The latter
reuses one per client. Compare the `read_*` fields between these two runs.
They exclude open, close and verification. The ordinary benchmark still
uses `read`. These controls do not eliminate allocation in the verification
code or isolate scheduling delays on the host.
