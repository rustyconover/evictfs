# evictfs reference

[Getting started](../README.md) · [Writing objects](../WRITES.md) · [Testing](testing.md)

## Directories and publication

Create nested directories with `mkdir` in any publication mode. They stay
in place across cache misses and memory pressure. Remove empty directories
with `rmdir` or move a subtree with `rename`. All directories share the
mount's file LRU and limits. The shrinker skips busy parents and only
removes individual idle files.

On default mounts, `linkat` publishes an unnamed builder under a new name.
A published file can then be renamed over another key. All publication
modes support cross-directory replacement on the same mount.

| Mount option | Effect |
|---|---|
| `staging=rename` | New named files stay private until the creator renames them. Sealed files can also be moved. |
| `staging_suffix=PATTERN` | Restrict temporary names to a matching suffix. Renaming a sealed file is disallowed. Incompatible with `staging=rename`. |
| `lockfiles` | Requires `staging=rename`. Reserve [control names](../WRITES.md#lock-files) for mutable, non-evictable coordination files. |

Both staging modes support explicit timestamp changes on published files.
The eviction order uses opens and releases independently of those timestamps.
See [replacing a cache entry](../WRITES.md#replacing-a-cache-entry).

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

Both eviction paths consider the least recently released files first.
A reopened file gets one second chance. An open of a published file sets a
referenced bit. When eviction reaches a referenced file, it clears the bit
and moves the file to the back instead of evicting it. This is the scheme
the kernel uses for its dentry and inode caches.

In the [scan test](../tests/scan.py), all 16 frequently read files on a
64-file mount survived 20 rounds of 64 new files followed by a reread.
Plain release order evicted all 16 on every round. A burst of 128 new
files still evicts them with second chances enabled. Each selection
skips at most 64 referenced files. File size does not affect the order.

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

The shrinker estimates the pages available to each cgroup and NUMA node
from its candidate count and the mount-wide mean number of resident pages
per idle file. It samples the page cache again on each last close, because
a read can populate a sparse hole. A file with a 5 GiB logical length
and one populated page contributes only one page to the resident total.

The estimate has a floor of one page per candidate so that empty files and
abandoned stages still get scanned. Live stages can inflate the count.
Cgroups with very different file sizes can also get uneven scan budgets.
The scan measures each removed mapping in base pages. External references
can delay the return of that memory to the allocator.

Under global pressure, direct reclaim frees until a zone of the node is back
above its high watermark, so allocating tasks stall briefly. kswapd frees
up to a 32nd of the idle resident data per pass. Every reclaim pass scans the file
LRU before shrinkers, and when the rest of memory is anonymous or
unevictable, that LRU is mostly program text. Stopping kswapd at the
watermark woke it again within milliseconds, and each wake evicted more
text. Clients stalled 10–30 ms on major faults while idle files stayed
cached. The extra headroom gives the system more time between wakeups.

evictfs also registers an OOM notifier. The allocator's retry check counts
only free and LRU pages, and with MGLRU a direct reclaimer can stop after
taking 32 LRU pages from an unrelated cgroup, never reaching the shrinker.
Before the OOM killer picks a victim, evictfs evicts idle files until the
node is above its high watermark again, up to a 32nd of the idle resident data, and
the allocation retries. Memory-cgroup OOM does not use this path.

Linux 6.12 does not credit shrinker progress to memory-cgroup reclaim.
When a cgroup has nothing else reclaimable, such as tmpfs, ramfs or
anonymous memory without swap, each reclaim falls to priority zero and asks
every shrinker for all of its objects. evictfs stops once the current pass
has freed one scan batch. The charge then succeeds from the freed margin.
`memory.reclaim` cannot see evictfs progress, so proactive reclaim through
that file may report less than was freed.

## Observing a mount

Read `/proc/self/mountstats` in the Linux guest while a mount is active.
Each evictfs mount reports a separate snapshot.

- `files` and `bytes` cover published files. The `pinned_` and `idle_` fields
  partition those totals by open file lifetime. An O_PATH handle or an ongoing
  lookup may temporarily keep an idle entry off limits to the shrinker.
- `bytes`, `idle_bytes`, `pinned_bytes` and `evicted_bytes` use logical lengths,
  including sparse holes.
- `reserved_pages` tracks the mount's data quota. It includes builders,
  control files and old versions still in use. It is zero without `size=`.
- `idle_resident_pages` counts base pages in idle published mappings.
  It excludes open files, builders, locks and metadata. A name can be
  temporarily busy even when its pages count as idle.
- `evicted_pages` sums resident data pages of evicted published objects.
  This measures pages removed from the cache. A pipe or inode watch may
  still hold the underlying memory. Multiply page counts by `getconf PAGESIZE`
  for bytes.
- `xattr_bytes` is the allocator size of live extended attribute records,
  including their list entries and allocation rounding. It excludes inodes,
  dentries, page tables and other filesystem overhead.
- `hits` counts accepted reader opens of published files. `misses` counts
  ordinary failed LOOKUP_OPEN name lookups. These exclude metadata probes,
  O_PATH handles and creation requests for missing names.
- `control_files` counts live coordination inodes including lock symlinks and
  unlinked control files held open. They are excluded from published file
  totals and hit counts. Use `statvfs` to check remaining capacity.
- `dirs` counts live non-root directory inodes against the directory quota.
- `scans` counts shrinker passes. `evictions` and `evicted_bytes` count
  published files removed by either memory pressure or capacity reclaim.
- `replacements` counts file renames over an existing key. These do not
  increment `evictions`. Superseded versions disappear from `files` and
  `bytes` immediately but can still consume quota until their last release.
- `quota_evictions` is the subset removed to make room for a reservation.
  `quota_failures` counts file and page reservations that returned ENOSPC.
  `reaped` counts abandoned stages removed by any cleanup path.
- `oom_evictions` counts files evicted from the OOM notifier. Any increase
  means the OOM killer was about to run while idle files were cached.
- `second_chances` counts referenced files passed over by eviction.

## Object lifetime

1. Open any directory on the mount with O_TMPFILE | O_RDWR. Write the object or
   ftruncate and populate a shared writable mapping. Close writable mappings.
2. Publish with linkat using AT_EMPTY_PATH as in [the integration test](../tests/cache.py). The caller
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
rewritten in place. There are no additional hard links or per-cgroup
quotas. Only staging mounts allow explicit `unlink()`. With `lockfiles`,
only `.lock` symlinks with targets of 1–255 bytes are allowed. Targets
cannot contain a slash or equal `.` or `..`. Each uses one page and a file
slot. Without limits, writers can exhaust RAM. Filesystem freeze is
unsupported. Limits and publication options are fixed at mount time. Remounting with a different value fails with EINVAL.
`/proc/mounts` shows the current values.

### Trust model

Give write access only to cooperating cache workers. The following operations can affect other users of the same mount.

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

The [edge tests](../tests/edges.py) cover references that outlive open files and
exercise large objects.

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

On a mount without `size=`, two
maximum-length sparse objects bring `bytes` to 2^64-2 and a third would
wrap it. Set `size=` to bound both memory and the counters.

See [test coverage and outstanding work](testing.md#verification-on-arm64).

## Related work

- [Linux ramfs](https://github.com/torvalds/linux/tree/v6.12/fs/ramfs) provides
  the model for storing data directly in the page cache.
- [Android ashmem](https://lists.openwall.net/linux-kernel/2012/09/29/38)
  used explicit pinning of purgeable memory ranges.
- [Google CASFS](https://github.com/google/abfs-casfs) fetches missing
  content-addressed objects from a userspace daemon.
- [Alibaba CacheFS](https://github.com/aliyun/cachefs) caches blocks from a
  backing POSIX directory across cluster nodes.
