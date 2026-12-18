# Inside evictfs

[Getting started](../README.md) · [Mount options and accounting](reference.md) · [Test matrix](testing.md#amazon-linux-2023)

The unit of storage is a Linux page-cache folio. The unit of eviction is
a name and its entire file. The rule connecting them is that a published
name must never point to an object whose data reclaim has partially
discarded. A racing reader gets a complete version or a miss.

## What owns the bytes?

Each file has a VFS inode with an address space. At module initialization
`cache_init` copies `ram_aops` and supplies a custom `write_begin` for folio
allocation. Buffered reads and file-backed mappings use that address
space directly. There is no block device, swap image or second data store
that can reconstruct a dropped folio.

The common path has one resident copy. A private writable mapping can
create anonymous copies. A writer can also build a new generation while
a reader holds the old one. Both generations need memory.

## What owns a name?

The inode's `struct object` tracks its state. Published files hold a
reference to their directory entry (dentry). The per-mount spinlock
`c->lock` protects state transitions, open counts and eviction lists.

| State | Data access | How it leaves the state |
|---|---|---|
| `BUILDING` | Writable through the builder. A named stage is omitted from listings. | Seal with link or rename, discard, or reap an abandoned stage. |
| `PUBLISHED` | Immutable. The first reader removes an idle object from both lists. | Replacement, eviction or an allowed unlink removes the name. |
| `EVICTED` | Existing references may still access their version. | Final inode teardown releases the reservation. |
| `CONTROL` | Optional mutable lock or coordination entry. | Explicit removal and final release. Excluded from eviction. |

### Publication and replacement

`cache_link` and `cache_rename` call `cache_seal` on a builder. It excludes
shared writable mappings and checks for a saved write error. The caller
must still verify the payload. No filesystem can infer how many bytes a
producer intended to write.

An operation using a mapped buffer can outlive `munmap()`. For example,
a direct read from another filesystem might still be filling those pages.
`cache_snapshot` checks each resident folio. When extra references could
belong to a writer, it substitutes a copy in the mapping. A later store
then reaches the detached folio. This conservative check can also copy a
folio held by a pipe. The [page pin tests](reference.md#page-pins-and-large-objects)
exercise both cases.

On replacement, the VFS locks the parent directories. After a successful
rename, `cache_forget` retires the destination object and `cache_publish`
accounts for the new one if it was staged. Old descriptors keep their
inode. A lookup that already acquired the old dentry can finish opening
that version. Its eventual release must never put it back on the idle list.

## How eviction races an open

1. `cache_release` adds a published object to the idle lists when its last
   open file description goes away. A duplicate descriptor or a file-backed
   mapping can delay this callback beyond the last visible `close()`.
2. `cache_reclaim_one` selects a candidate under the mount lock, takes a
   dentry reference and drops the lock. It tries to lock the parent inode
   unless the caller already holds it. A busy directory can be skipped.
3. With the parent stable, reclaim takes the mount lock and dentry lock.
   It rechecks parent, name, state, hash membership and open count. Only
   two dentry references may remain, the namespace pin and reclaim's own
   reference. A lookup in progress can therefore block eviction even
   before it reaches `cache_open`.
4. If those checks pass, `__d_drop` makes the name unavailable to lookup.
   Reclaim removes the object from accounting and unlinks it. The last
   references can drain later, so eviction counts cannot measure exactly
   how much physical memory just became free.

## Two reasons to reclaim

A mount limit and system memory pressure can disagree. A 5 GiB sparse
file with one populated page uses 5 GiB of logical quota on a bounded
mount. Removing it can return just one data page.

| Trigger | Candidate list | What counts as progress |
|---|---|---|
| File or size reservation in `cache_reserve` | Mount-wide, checking abandoned stages first | Enough file slots or logical pages for the reservation |
| Linux shrinker in `cache_scan` | `list_lru` for the selected memory cgroup and NUMA node | Resident pages in removed mappings, with a minimum of one unit per object |

Both paths give a reopened file a second chance. The scan clears its
reference bit and rotates it, skipping at most 64 referenced candidates
per selection. The shrinker estimates its budget from a mount-wide mean
of idle resident pages. Workloads that segregate large and small files
into different cgroups can skew the estimate. A global OOM notifier can
try another bounded pass before the kernel chooses a victim. It cannot
help a cgroup OOM. See [memory headroom](reference.md#memory-headroom)
for the stopping rules and accounting limits.

## Reviewing a kernel port

The implementation is in [evictfs.c](../evictfs.c). [compat.h](../compat.h)
isolates VFS callback signatures and helpers that differ between the
tested kernels. Changes in behavior also matter. For example, the 6.18
list walker expects a different lock state when a callback returns
`LRU_STOP`. `cache_pick` exhausts the walk budget instead, leaving lock
release to the walker on both kernels.

Run the [distribution boot tests](../tests/al2023.sh) for real reclaim,
the [replacement tests](../tests/replace.py) for generation lifetime and
[diagnostic boots](testing.md#test-coverage) for allocation failure,
KASAN and lockdep. A successful module build alone would have missed the
6.18 reclaim hang.
