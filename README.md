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
make pressure  # include a real memory pressure test
make stress    # 30 seconds by default, or STRESS_SECONDS=300 make stress
make benchmark # run paired tmpfs comparisons and the shared-pressure test
make diagnostic # build and boot a separate kernel with KASAN and lockdep
make stop      # release guest RAM
```

Build and test targets restart a stopped VM. Run tests only in this disposable
guest. They use guest root, load unsigned kernel code and request guest-wide
slab reclaim with drop_caches=2. The pressure case separately creates 768
idle 2 MiB files and grows an anonymous working set until Linux starts evicting
objects. The exact number reclaimed varies. Only the diagnostic target builds a kernel.
Run one target at a time. The regular targets use the same module and guest.

## Capacity limits

The limits are optional and default to unlimited. In the test guest, a mount
can use `mount -t evictfs -o size=1G,max_files=131072 none /mnt/cache` after
loading the module and creating the mountpoint.

- `size` accepts bytes or binary K, M and G suffixes. The ceiling rounds down
  to whole pages. Each object's length rounds up to pages, including sparse
  holes, so writes via existing shared mappings cannot bypass the reservation.
  Metadata and pages held by external references fall outside this budget.
- `max_files` counts both unnamed builders and published files. Both limits
  apply independently per mount. Check remaining capacity with statvfs.
- Requests exceeding either limit return ENOSPC. Hitting the ceiling does
  not trigger synchronous eviction. Existing readers keep their pins.
  Truncating a builder or destroying an inode releases its reservation.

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
- `scans` counts shrinker passes that obtained the directory lock.
  `evictions` and `evicted_bytes` count removals by the shrinker.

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
A second mount cycles independently, followed by repeated module reloads.

The diagnostic target downloads Debian Linux 6.12 sources in the guest and
builds a minimal ARM64 kernel with generic KASAN, lockdep and DEBUG_VM. It
boots a diskless QEMU machine using a small C test as PID 1. This exercises
module lifetime, publication, mappings and concurrent reclaim independently of
the Python suite. It does not change the normal guest kernel or bootloader.
The guest retains build artifacts and the log in `~/evictfs-debug/console.log`.

## Verification on ARM64

On Debian Linux 6.12.115 the integration suite passed ten consecutive runs.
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

1. Open the mount directory with O_TMPFILE | O_RDWR. Write the object or
   ftruncate and populate a shared writable mapping. Close writable mappings.
2. Publish with linkat using AT_EMPTY_PATH as in tests/cache.py. The caller
   decides when the bytes are complete. Sparse holes have normal zero semantics.
   The kernel rejects publication while a shared writable mapping exists.
3. Readers open the published name read-only. The original writer also loses
   write and truncate access. Duplicated descriptors and mappings delay the
   final file release.
4. Final release puts the object on an idle list. A per-mount shrinker tries
   to lock the directory, skips busy names, removes an idle name from lookup
   and drops its reference. Linux frees the inode's page cache when references
   drain. File data lives in ram_aops folios with no second backing allocation.

## Scope and open questions

This is a single directory for trusted VM experiments. There is no ordinary
named creation, overwrite, manual unlink, or per-cgroup policy. Without
limits, writers can exhaust RAM. The shrinker counts objects regardless of size. Pinned pages
can outlive removal, so an eviction count does not measure physical memory freed.
Publication still needs a review of long-lived external page pins and DMA.
The tests are bounded. Further work includes fault injection, KCSAN, longer
soaks, more kernel versions, cgroup pressure, filesystem freeze and lazy
unmount, and testing maximum object sizes before considering deployment.

## Related work

- [Linux ramfs](https://github.com/torvalds/linux/tree/v6.12/fs/ramfs) provides
  the model for storing data directly in the page cache.
- [Android ashmem](https://lists.openwall.net/linux-kernel/2012/09/29/38)
  used explicit pinning of purgeable memory ranges.
- [Google CASFS](https://github.com/google/abfs-casfs) fetches missing
  content-addressed objects from a userspace daemon.
- [Alibaba CacheFS](https://github.com/aliyun/cachefs) caches blocks from a
  backing POSIX directory across cluster nodes.
