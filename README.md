# evictfs

An experimental out-of-tree Linux filesystem for disposable, immutable objects.
A cache hit pins the complete object. A miss returns ENOENT. A file listed by
readdir can disappear before open, so callers must handle misses at open time.

## Run on Apple Silicon

Install Lima and use a dedicated instance named evictfs. The scripts use Apple's
Virtualization framework, Debian 13 ARM64, four CPUs, 3 GiB of RAM and an 8 GiB
sparse disk. They copy the sources into the guest without mounting host paths.
Tested with Lima 2.3.0 and Debian Linux 6.12.115+deb13.1-cloud-arm64.

```sh
make setup     # provision the guest and install matching Linux headers once
make build     # build evictfs.ko in the guest
make test      # build, load, mount, exercise, unmount and unload
make pressure  # guest-wide pressure and isolated cgroup v2 tests
make apps      # run stock DuckDB cache_httpfs and NGINX in the guest
make stress    # 30 seconds by default, or STRESS_SECONDS=300 make stress
make saturation # concurrent stress at the page and file limits
make benchmark # run paired tmpfs comparisons and the shared-pressure test
make diagnostic # build and boot a separate kernel with KASAN and lockdep
make kcsan     # rebuild with KCSAN and lockdep instead of KASAN
make x86       # cross-build and boot an x86-64 KASAN and lockdep kernel (no MEMCG)
make dcache-control # boot the KCSAN kernel with a tmpfs-only workload, no module
make soak      # three cgroups for 300 seconds, or SOAK_SECONDS=1800 make soak
make edges     # page pins across publication and eviction, large and sparse objects
make neighbors # beside tmpfs, ramfs and disk cache under guest and cgroup pressure
make stop      # release guest RAM
```

Build and test targets restart a stopped VM. Run tests only in this disposable
guest. They use guest root, load unsigned kernel code and request guest-wide
slab reclaim with drop_caches=2. The pressure case separately creates 768
idle 2 MiB files and grows an anonymous working set until Linux starts evicting
objects. The exact number reclaimed varies. Both sanitizer targets build a kernel.
Run one target at a time. The regular targets use the same module and guest.

## Directories and publication

Create nested directories with `mkdir` on either mount type. They stay
in place across cache misses and memory pressure. Remove empty directories
with `rmdir` or move a subtree with `rename`. All directories share the
mount's file LRU and limits. The shrinker skips busy parents and only
removes individual idle files.

The default mount publishes unnamed builders with `linkat`. Use
`staging_suffix` for applications that write a named temporary file and
publish it with `rename`. Source and destination can be in different
directories of the same mount. Existing readers keep the old bytes across
replacement. See [writing objects and configuring cache clients](WRITES.md).

## Capacity limits

The limits are optional and default to unlimited. In the test guest, a mount
can use `mount -t evictfs -o size=1G,max_files=131072,max_dirs=8192 none /mnt/cache` after
loading the module and creating the mountpoint.

- `size` accepts bytes or binary K, M and G suffixes. The ceiling rounds down
  to whole pages. Each object's length rounds up to pages, including sparse
  holes, so writes via existing shared mappings cannot bypass the reservation.
  Metadata and pages held by external references fall outside this budget.
- `max_files` counts file inodes, including unnamed builders, staged files
  and unlinked files still held open. Check remaining file and data capacity
  with `statvfs` from any directory on the mount.
- `max_dirs` limits the number of live directories below the root. Removed
  directories still held open count until the last reference is released.

When a create would exceed `max_files`, or growth would exceed `size`, the
caller tries to make room on that mount. It checks abandoned stages first,
then idle published files in eviction order (below). Page requests skip empty
files. Each pass checks at most its initial candidate count and retries
the reservation after each candidate. After directory lock contention,
a caller holding no parent lock can request one 50–100 µs sleep and one
additional pass. Named creation skips this backoff. Slow scans serialize
per mount and can add latency. Other operations may use newly released
space first.

Objects larger than the entire page budget fail without a page scan.
Open files, mappings and live stages stay protected. Busy names, O_PATH
references and contended directory locks can prevent eviction. If the
scan cannot free enough, the request returns ENOSPC. A failed fill can
still evict other objects. Directory limits never trigger file eviction.
Truncating a builder or destroying an inode releases its reservation.

### Eviction order

Quota and memory-pressure eviction share one order: least recently
released, with one second chance for files reopened since they were
published or last passed over. An open of a published file sets a
referenced bit. When eviction reaches a referenced file, it clears the bit
and moves the file to the back instead of evicting it. This is the scheme
the kernel uses for its dentry and inode caches.

Files written once and never read again therefore go before files still in
use. On a 64-file mount, 16 files reread after every run of 64 new files
all survive; under plain release order they were evicted every time
(`tests/scan.py`). A second chance is not a pin: a run of more than about
twice the mount's other capacity evicts reread files too. Each candidate
pick passes over at most 64 referenced files. Eviction is whole-file and
ignores size.

### Memory headroom

Keep `size` below the memory available to the cache after accounting for
the application's peak working set, directory and file metadata, xattrs
and other workloads. Bound `max_files` and `max_dirs` too. Leave space for
new allocations while old versions are pinned.

The shrinker is memcg- and NUMA-aware. Each idle file sits on a `list_lru`
keyed by the memory cgroup and node of its small bookkeeping object, which
is allocated by the process that creates the file. Its data pages are
charged to whichever cgroup writes them. The two differ if another process
writes through a passed descriptor, or if the creator moves cgroups. Reclaim
inside a cgroup evicts that cgroup's idle files first and leaves other
groups' files alone. Booting with `cgroup.memory=nokmem` disables kernel
memory accounting, so every object lands on the root list. Cgroup-limit
reclaim then cannot evict evictfs files, and a cgroup that fills with them
reaches its OOM killer. Quota-driven eviction at the mount's `size` or `max_files`
limits still uses the mount-wide LRU, regardless of cgroup.

The shrinker reports and frees memory in pages, not objects. The count uses
the mean idle size per mount, so sparse objects overstate it. Freed pages
are reported as reclaim progress.

Under global pressure, direct reclaim frees until a zone of the node is back
above its high watermark, so allocating tasks stall briefly. kswapd frees
up to a 32nd of the idle data per pass. Every reclaim pass scans the file
LRU before shrinkers, and when the rest of memory is anonymous or
unevictable, that LRU is mostly program text. Stopping kswapd at the
watermark woke it again within milliseconds, and each wake evicted more
text: clients stalled 10–30 ms on major faults while idle files stayed
cached. The extra headroom spaces wakes out.

evictfs also registers an OOM notifier. The allocator's retry check counts
only free and LRU pages, and with MGLRU a direct reclaimer can stop after
taking 32 LRU pages from an unrelated cgroup, never reaching the shrinker.
Before the OOM killer picks a victim, evictfs evicts idle files until the
node is above its high watermark again, up to a 32nd of the idle data, and
the allocation retries. Memory-cgroup OOM does not use this path.

Linux 6.12 does not credit shrinker progress to memory-cgroup reclaim.
When a cgroup has nothing else reclaimable, such as tmpfs, ramfs or
anonymous memory without swap, each reclaim falls to priority zero and asks
every shrinker for all of its objects. evictfs stops once the current pass
has freed one scan batch. The charge then succeeds from the freed margin.
`memory.reclaim` cannot see evictfs progress, so proactive reclaim through
that file may report less than was freed.

### Next to tmpfs, ramfs and disk cache

`make neighbors` fills tmpfs and ramfs with 256 MiB each, evictfs with
768 MiB of idle 2 MiB objects plus a mapped and an open object, and reads a
512 MiB ext4 file into the page cache. A process then allocates 16 MiB at a
time until it holds more than MemAvailable at the start. A second phase
repeats this inside a 768 MiB cgroup holding tmpfs, ramfs and evictfs data.
The test fails on an OOM kill, damaged tmpfs, ramfs, mapped or open data, or
if one 16 MiB step gives back more than a fifth of the idle evictfs data
while at least 128 MiB is idle.

| Measure | Counting objects | Counting pages |
|---|---:|---:|
| Guest: largest single give-back | 256 MiB (33-100%) | 28 MiB (6%) |
| Guest: steps that evicted | 3 of 114 | 61 of 116 |
| Cgroup: largest single give-back | 256 MiB (100%) | 16 MiB (11%) |
| Cgroup: objects evicted for a 193 MiB overage | 128 of 128 | 98 of 128 |

Under guest-wide pressure, evictfs and the disk cache shrink together.
tmpfs and ramfs data, the mapped object and the open object stay intact in
both phases. Neither phase triggers the OOM killer.

Before cgroup-aware reclaim, a Python worker in a 16 MiB cgroup writing
to a 24 MiB mount was killed on a userspace copy-on-write fault after file pages
consumed nearly the entire allowance. The isolated C test preallocates
its userspace buffer outside the cgroup. It verifies a short write,
sticky ENOMEM, rejected publication and quota recovery. That test cannot
guarantee process survival. Keep the origin available and handle failed
cache fills by bypassing the cache.

See the [benchmark method and measurements](bench/README.md) and
[interactive comparison](bench/results/comparison.html).

## Observing a mount

Read `/proc/self/mountstats` in the Linux guest while a mount is active.
Each evictfs mount reports a separate snapshot.

- `files` and `bytes` cover published files. The `pinned_` and `idle_` fields
  partition those totals by open file lifetime. An O_PATH handle or an ongoing
  lookup may temporarily keep an idle entry off limits to the shrinker.
- All byte counts use logical lengths. Sparse holes count toward those lengths.
  These metrics cannot measure physical RAM freed or the cost of metadata.
- `hits` counts accepted reader opens of published files. `misses` counts
  ordinary failed LOOKUP_OPEN name lookups. These exclude metadata probes,
  O_PATH handles and creation requests for missing names.
- `dirs` counts live non-root directory inodes against the directory quota.
- `scans` counts shrinker passes. `evictions` and `evicted_bytes` count
  published files removed by either memory pressure or capacity reclaim.
- `quota_evictions` is the subset removed to make room for a reservation.
  `quota_failures` counts file and page reservations that returned ENOSPC.
  `reaped` counts abandoned stages removed by any cleanup path.
- `oom_evictions` counts files evicted from the OOM notifier. Any increase
  means the OOM killer was about to run while idle files were cached.
- `second_chances` counts referenced files passed over by eviction.

## Test coverage

The integration suite checks private construction, abandonment, immutable
publication, duplicate names, sparse files, page boundaries, inherited
mappings, dup, O_PATH, private copy-on-write and sendfile. It also races
publication against writable mappings and pwrite. For two fully faulted
1 MiB mappings, the suite checks that each reports 1 MiB RSS and 512 KiB PSS
in `/proc/self/smaps`. This checks sharing between mappings. It cannot rule
out unrelated kernel allocations.

The stress workload runs two publishers and four readers over the same 32
names. A monitor checks directory listings and counters while another thread
requests reclaim. Readers check the payload and inode identity across open and
mmap. At the end, userspace operation counts must match filesystem statistics.
A second mount cycles independently, then races cross-directory publication
and reads against moving a subtree, removing empty directories and reclaim.
The suite finishes with repeated module reloads. `make saturation` runs the
same jobs with a 256 KiB flat cache and a 12-file staging cache. It checks
that quota evictions occur, sampled usage stays in bounds, all quota
returns at teardown and rejected requests match the counters. Both stress targets accept
`STRESS_SECONDS`.

The normal suite checks that freeze returns EOPNOTSUPP and that a mapping
survives lazy unmount and reclaim. `make pressure` also writes 257 MiB
through a 24 MiB cache inside a 64 MiB cgroup while holding one mapping.
It checks memory.high events, quota turnover and the hard-limit case above.
`make soak` runs three writers in separate 24 MiB cgroups against one
128 MiB staging mount for `SOAK_SECONDS` (default 300). Each holds a
mapping and reads its sibling's files. The test fails on any memory.max,
OOM or quota event, checks every publication against evictions, and
verifies all reservations return after the cgroups are removed.
The NGINX test cycles distinct responses through a 4 MiB mount in flat and
hashed layouts and checks the bytes and origin request count.

The diagnostic target downloads Debian Linux 6.12 sources in the guest and
builds a minimal ARM64 kernel with generic KASAN, lockdep and DEBUG_VM. It
boots a diskless QEMU machine using a small C test as PID 1. This exercises
module lifetime, publication, mappings and concurrent reclaim independently of
the Python suite. It does not change the normal guest kernel or bootloader.
The guest retains build artifacts and the log in `~/evictfs-debug/console.log`.

### Race diagnostics

`make kcsan` switches the same guest source tree to KCSAN with the kernel's
default report filters. Switching sanitizers takes a kernel rebuild.
`KCSAN_UNFILTERED=1 make kcsan` disables the assumptions about aligned
writes and value changes. Both modes stop and fail on the first reported
race.

`KCSAN_COLLECT=1` keeps the kernel running past reports, then runs
`tests/kcsan_triage.py` on the console. The run fails if either racing
access has an evictfs function as its top frame. Reports in core kernel
code are listed, marked `via-evictfs` when an evictfs frame appears deeper
in the stack. Any non-KCSAN BUG, WARNING, lockdep report or oops still
fails. `KCSAN_SKIP_WATCH=500` samples about eight times more often than
the default of 4000, matching `make dcache-control`:

```sh
KCSAN_UNFILTERED=1 KCSAN_COLLECT=1 KCSAN_SKIP_WATCH=500 make kcsan
```

Strict-mode runs on Linux 6.12.122 report occasional races on dcache
hash bucket heads: a plain write by the holder of a `hlist_bl` bit lock
racing a marked access from an RCU reader or another CPU spinning on that
lock. Every frame is generic VFS code. A tmpfs-only control without the
module, on the same kernel build, logged eight reports of the same family.
See [the full analysis, traces and run log](docs/kcsan-dcache-race.md).
Sampling means a clean run cannot rule out a race in evictfs itself.

## Verification on ARM64

A 30-minute `make soak` run on Linux 6.12.115 completed 15,216,283
publications across three 24 MiB cgroups sharing a 128 MiB staging mount.
Cgroup-local reclaim performed 15,216,263 evictions while each worker kept
a mapping intact. No group reached memory.max or triggered the OOM killer,
no quota eviction or failure occurred, and every reservation returned
after teardown. The kernel log was clean.

With cgroup-aware reclaim, a Python worker under a 16 MiB memory.max with
no memory.high wrote 257 MiB through a 24 MiB mount. It reached the hard
limit 19 times and reclaim resolved each one without an OOM kill. This is
the layout that previously killed the worker. A single object larger than
its cgroup still fails with ENOMEM, because a builder's pages cannot be
evicted.

A 60-second saturation run with capacity eviction on Linux 6.12.115
completed 1,170,309 flat-cache publications with 916,045 quota evictions
and 60 rejected page reservations. The staging workload completed
1,738,239 publications across directories with 959,430 quota evictions
and no rejected creates. Results vary with scheduling. A busy directory
can still cause a transient ENOSPC. Both NGINX layouts passed 33 fills
and 33 immediate hits apiece during turnover without explicit reclaim.

With directory support, the 60-second stress test on Debian Linux
6.12.115 completed 2,048,872 cross-directory publications, 2,969,429
reads, 395,250 subtree moves and 136,190 directory removal cycles.
The pressure test evicted 128 of 768 idle files across two subtrees.
Both flat NGINX and `levels=1:2` returned MISS, HIT, MISS, HIT with
reclaim between pairs. The separate diagnostic kernel passed three
iterations with KASAN and lockdep enabled. These are bounded checks.

Before directory support, the integration suite passed ten consecutive runs
on Debian Linux 6.12.115.
One 90-second run recorded 917,838 reader hits, 934,737 misses and 396,487
evictions, matching the independent userspace totals. The pressure test
evicted 128 of 768 idle objects while retaining an open file and the most
recently accessed idle object. Counts vary across runs. Linux 6.12.122
passed the separate diagnostic test with no KASAN or lockdep reports.

An earlier implementation undercounted misses because concurrent opens
could reuse a negative directory entry, including during publication.
The lookup path now returns ENOENT directly for ordinary misses and hashes a
new name only after its inode is attached. Keep the exact counter comparisons
in the stress suite to catch regressions.

## Object lifetime

1. Open any directory on the mount with O_TMPFILE | O_RDWR. Write the object or
   ftruncate and populate a shared writable mapping. Close writable mappings.
2. Publish with linkat using AT_EMPTY_PATH as in tests/cache.py. The caller
   decides when the bytes are complete. Sparse holes have normal zero semantics.
   The kernel rejects publication while a shared writable mapping exists.
3. Readers open the published name read-only. The original writer also loses
   write and truncate access. Duplicated descriptors and mappings delay the
   final file release.
4. Final release puts the object on an idle list. A per-mount shrinker tries
   to lock each candidate's parent and skips busy names. It removes an idle
   name from lookup and drops its reference. Linux frees the data when references
   drain. File data lives in ram_aops folios with no second backing allocation.

## Scope and open questions

This is a cache for trusted VM experiments. Published files cannot be
rewritten in place or moved individually. There are no symbolic links,
additional hard links or per-cgroup quotas. Only staging mounts allow
explicit file removal and replacement. Without limits, writers can exhaust
RAM. Filesystem freeze is unsupported. Limits and the staging suffix are
fixed at mount time. Remounting with a different value fails with EINVAL.
`/proc/mounts` shows the current values.

### Trust model

Give write access only to cooperating cache workers. A user who can reach
the mount can still affect others:

- **Hold quota.** An `O_PATH` descriptor needs only search permission and
  keeps a name from eviction. An inotify or fanotify watch needs read
  permission. It does not stop eviction, but it keeps the evicted inode,
  and therefore its page reservation, until the watch is removed, up to
  `fs.inotify.max_user_watches` files. Either can cause ENOSPC for other
  writers.
- **Use memory outside `size=`.** Each file may carry 16 KiB of `user.`
  extended attributes on staging mounts, and directories count only
  against `max_dirs`. With `max_files=131072`, attributes alone could use
  2 GiB. Set `max_dirs` and keep `max_files` proportionate.
- **Publish another process's builder.** A process with the same uid can
  reach an unnamed builder through `/proc/PID/fd` and link it. Named stages
  can only be published by their creator.
- **Slow reclaim with live stages.** Stages sit on the reclaim list while
  their creator runs. The shrinker counts and rotates past them, and each
  `rmdir` scans every stage on the mount.

A write that `RLIMIT_FSIZE` shortens marks its builder failed. The file
cannot grow further, so publication fails with EIO rather than publishing
a truncated object.

### Page pins and large objects

`make edges` covers references that do not hold a file open:

- **Writes in flight across publication.** An `O_DIRECT` read keeps builder
  pages until the device or server completes, even after `munmap()`. Block
  devices pin the pages. NFS and Ceph hold plain references. Publication
  replaces every folio with unaccounted references by a copy, so the late
  write lands outside the published object. The test holds reads in flight
  for two seconds with dm-delay, once on a RAM disk and once under an ext4
  file exported over loopback NFS. Before copy-on-publish, the late write
  changed a published object. A pin check alone returned `EBUSY` for the
  block case and missed the NFS case.
- **Long-term pins.** Linux refuses io_uring fixed buffers on builder
  mappings and on read-only published mappings with `EFAULT`. Private
  writable mappings pin anonymous copies and leave the object unchanged.
- **Read references after eviction.** `splice()` and `vmsplice()` keep
  folio references in a pipe after the file is closed and evicted. The data
  stays intact, but evictfs has already returned the quota. Memory held this
  way is outside `size` and bounded by the pipe limits in
  `/proc/sys/fs/pipe-*`. An eviction count therefore does not measure
  physical memory freed.
- **Large objects.** A 5 GiB sparse object reads and maps correctly beyond
  4 GiB. A `MAX_LFS_FILESIZE` sparse object publishes on an unlimited mount
  and the VFS rejects writes past it. A 1 GiB object verifies through a
  mapping and is evicted. Memory-cgroup reclaim evicts a single 512 MiB
  idle object to satisfy a 384 MiB allocation without an OOM kill.

Byte counters are logical lengths. On a mount without `size=`, two
maximum-length sparse objects bring `bytes` to 2^64-2 and a third would
wrap it. Set `size=` to bound both memory and the counters.

The tests are bounded. Further work includes multi-day soaks, other kernels,
RDMA hardware and broader fault injection.

## Related work

- [Linux ramfs](https://github.com/torvalds/linux/tree/v6.12/fs/ramfs) provides
  the model for storing data directly in the page cache.
- [Android ashmem](https://lists.openwall.net/linux-kernel/2012/09/29/38)
  used explicit pinning of purgeable memory ranges.
- [Google CASFS](https://github.com/google/abfs-casfs) fetches missing
  content-addressed objects from a userspace daemon.
- [Alibaba CacheFS](https://github.com/aliyun/cachefs) caches blocks from a
  backing POSIX directory across cluster nodes.
