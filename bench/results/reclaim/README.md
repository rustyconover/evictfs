# Resident page accounting and read latency

These measurements use Debian ARM64 6.12.122 on an Apple Silicon Mac
with four guest CPUs and guest swap disabled. The baseline is evictfs
`ac8eb3a`. The update (`acb5e3d`) uses idle resident pages to size reclaim work.
Results from this VM do not establish production latency bounds.

## What the kernel counted

In the [mixed file test](../../../tests/resident.py), 128 files each
had a logical length of 512 MiB and one populated 4 KiB page. Another
32 files each held 1 MiB of data. Together they represented 64 GiB plus
32 MiB of logical data. Both evictfs and the isolated writer cgroup
reported **32.5 MiB** of cached pages. One reader survived reclaim and
the cgroup file charge fell to zero after its release and final eviction.
The mount still reserves space for holes when a size limit is configured.

## Open, read and close

The 3 GiB VM ran [the main cases](raw.csv) and [append cases](append.csv)
in all six orders across the two module builds and tmpfs. The
[summary](summary.csv) reports median paired throughput changes. P99.9
and P99.99 are blank where fewer than ten observations would lie beyond
the percentile. These tests run without forced reclaim.

| Size | Workers | Throughput vs ac8eb3a | Throughput vs tmpfs |
|---|---:|---:|---:|
| 4 KiB | 1 | −3.24% | −9.16% |
| 4 KiB | 4 | −8.26% | −23.83% |
| 64 KiB | 1 | −5.12% | +29.46% |
| 64 KiB | 4 | +3.09% | +35.05% |
| 1 MiB | 1 | +0.66% | +29.31% |
| 1 MiB | 4 | +15.62% | +19.20% |

The four-worker 4 KiB read P99.99 was 59.63 µs on the update, 34.52 µs
on the baseline and 21.67 µs on tmpfs. With a pre-opened descriptor, the
update's throughput was 13.2% ahead of tmpfs in the same four-worker test.
For open and close alone it was 30.3% behind.

A [12-round recheck](recheck.csv) alternated the two module builds with
four workers on 4 KiB files, using the same runner and seeds 2222–2233.
Each build won six full-read rounds. The paired median was −0.69% for
the update. Individual differences ranged from −57% to +364%. The updated
P99.99 was again higher (147.38 vs 64.13 µs). This VM is too variable
to rule out a regression or attribute one to the new accounting. Repeat
on a quiet host before changing the locking design.

The [shared pressure test](pressure.csv) ran four times on the 3 GiB
guest. At the first observed reclaim, evictfs had evicted eight 2 MiB
objects each time. tmpfs kept all its objects. Both filesystems preserved
the mapped object in every run.

## Open and close contention

`make profile` repeats the same sequence of 131,072 opens and closes of
4 KiB files while an extra descriptor holds each hot file open. Each
measured open still looks up the path and allocates a descriptor. On
evictfs the extra descriptors keep those files off both eviction lists.
They also change the process's descriptor table and can warm the dentry
cache. The tmpfs control helps show how much those effects matter.

The [six rounds](profile.csv) alternate filesystem order. Ordinary opens
run before pinned opens within each case. A separate four-worker run
uses a private tracefs instance and a histogram of kernel lock contention
events by stack. The counts cover the entire benchmark process including
setup and verification. They indicate where threads contend, without
measuring how long they wait.

With four workers the pinned case increased the median paired open rate
by 17.2% on evictfs. On tmpfs the rate fell 9.8%. The separate trace
recorded 28,658 contention events with `cache_open` on the stack and
31,088 with `cache_release`. Both functions take the mount lock and
update the eviction lists on first open and last release. These are
good candidates for further profiling. Bypassing the state transitions
would risk evicting files that still have readers.

## Pressure and outliers

The [pressure runs](pressure-tails.csv) used an 8 GiB VM and the
[side-by-side workload](../../sidebyside/README.md) with `SBS_QUICK=1`.
Each run had a 45-second warmup, one 10-second ramp to 5 GiB and a
10-second hold. The pressure rows include the ramp and hold only.
The minimum cache size and fault counts are run-level diagnostics.
The first three runs logged requests over 1 ms. The rest had logging off.
Each row represents one trial. The standard hit timer includes key
selection, open, read, close and byte verification.

The host used swap during this series. Multiple clients sometimes paused
at the same time, including before pressure. In the logged evictfs run,
the 25.084 ms pressure hit spent about 24.9 ms in the Python read call
and less than 0.01 ms opening the file. The client recorded about 24.4 ms
of guest thread CPU time during that hit. This includes time the guest
accounts to the thread while the host schedules the VM. The data cannot
attribute that pause to a specific kernel operation.

| Pressure interval | Hits | Hit rate | P99 | P99.9 | P99.99 | Max |
|---|---:|---:|---:|---:|---:|---:|
| evictfs, logging off | 106,444 | 80.74% | 0.817 ms | 3.588 ms | 9.713 ms | 22.253 ms |
| tmpfs + daemon, logging off | 56,785 | 76.77% | 2.511 ms | 8.671 ms | 39.765 ms | 74.324 ms |

The logged evictfs baseline and updated runs had P99.99 of 2.818 ms
and 7.561 ms respectively. The logged tmpfs run measured 5.495 ms.
The wide variation and small number of samples past P99.99 make these
diagnostics unsuitable for ranking the filesystems. Across all seven
trials the four clients completed, the allocator took all 80 steps, and
there were no OOM kills, corrupt hits or failed fills.

In the two `readv` trials, reusing a buffer reduced the observed median
read portion from 19 to 14 µs. P99 rose from 140 to 160 µs. Whole-hit
P99 was 271 and 268 µs respectively. Both trials still had individual
hits over 15 ms. Reusing the buffer alone did not resolve the outliers.

## Copying an existing entry

`make duplicate` holds a published object open, warms a read-only mapping,
then times creating an unnamed writable file and copying the entire
mapping with a single write. A full mount starts each copy with one
evictable file of the same size. The benchmark checks the eviction count,
verifies the copy by CRC, changes one byte and confirms the source
stays intact. Verification, modification, publication and close are
outside the timer. The [samples](duplicate.csv) exclude one warmup per case.

This exercises the existing data path. A kernel clone could have different
costs. A full copy always requires room for both versions, even for a
one-byte update. A truncating replacement can start empty.

| Size | Samples per case | Space available, median | Full mount, median |
|---|---:|---:|---:|
| 4 KiB | 4,096 | 1.54 µs | 1.88 µs |
| 64 KiB | 4,096 | 4.04 µs | 3.88 µs |
| 1 MiB | 256 | 30.83 µs | 33.90 µs |
| 16 MiB | 16 | 1.20 ms | 1.25 ms |
| 256 MiB | 9 | 28.27 ms | 28.80 ms |

Small objects are cheap enough to copy for an explicit update. Copying
on every writable open would also charge callers that never write.
A 256 MiB update needed another 256 MiB while the original was pinned.
A quota that cannot accommodate both versions would reject the update
even if only a single byte changed. Keep explicit replacement for now.
The test did not implement automatic publication or exercise writer locks.
