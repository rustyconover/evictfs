# Writing an evictfs object

## Existing applications that publish with rename

Use `staging=rename` for clients that write a new file and rename it to
its final name. The temporary name can have any format. The creating
process publishes the file by renaming it to a different name. A plain
close leaves the file private. A subsequent rename of an already published
file moves it without reopening it for writes.

For stricter naming rules, use `staging_suffix` instead. A question mark
matches one byte and other characters are literal. Only matching names
can be created, and only a private stage can be renamed. The two options
are mutually exclusive. Without either, use `O_TMPFILE` and `linkat()`.

These examples assume an existing mountpoint, the module already loaded
and a trusted cache worker with write access to the mounted directory.
The root of each new mount starts with mode 0700. Set its owner to the
account running the client after mounting.

### Lock files

For clients that coordinate writers with lock files, add `lockfiles` to
`staging=rename`. For example, to use ccache's local backend, keep compiler
scratch files on a regular filesystem and point `CCACHE_DIR` at evictfs.

```sh
mount -t evictfs -o nodev,nosuid,noexec,size=256M,max_files=4096,max_dirs=1024,staging=rename,lockfiles none /mnt/build-cache
export CCACHE_DIR=/mnt/build-cache
export CCACHE_TEMPDIR="$(mktemp -d)"
```

Names ending in `.lock` or `.alive` and the exact name `CACHEDIR.TAG` are
reserved in every directory. These control files are visible immediately,
mutable, and excluded from eviction. Applications can use `flock()` or claim
a `.lock` name by creating a symlink with a single owner token as its target.
No other symlinks are supported. Control files cannot be renamed or used as
publication targets. They count against the page and file limits. The client
must remove stale locks after a crash. Only use this mode with trusted
workers that agree on the locking protocol.

### DuckDB cache_httpfs

```sh
mount -t evictfs -o nodev,nosuid,noexec,size=128M,max_files=128,staging_suffix=.httpfs_local_cache none /mnt/duck-cache
```

```sql
LOAD httpfs;
LOAD cache_httpfs;
SET cache_httpfs_cache_directory = '/mnt/duck-cache';
```

This is for the extension's disposable remote read cache. Keep DuckDB's
database, WAL and temporary spill directory on reliable storage.
The extension can also cache blocks in userspace. To avoid that extra
copy, set `cache_httpfs_disk_cache_reader_enable_memory_cache = false`.

### NGINX proxy cache

```sh
mount -t evictfs -o 'nodev,nosuid,noexec,size=128M,max_files=128,staging_suffix=.??????????' none /mnt/nginx-cache
```

```nginx
# In the http block
proxy_cache_path /mnt/nginx-cache levels=1:2 keys_zone=demo:1m use_temp_path=off;
# In the proxied location
proxy_cache demo;
```

NGINX creates two levels of hash directories with this configuration.
Omit `levels` for a flat cache. Both layouts work. The directories survive
eviction. Setting `use_temp_path=off` keeps temporary files on the cache
mount so publication is atomic. See the
[NGINX proxy cache documentation](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_cache_path).
The suffix matches the dot and ten digits appended by the tested NGINX
version. Quote it to prevent shell expansion.

### What the application can rely on

- Create a fresh temporary file with `O_CREAT`. Until publication, use
  the original descriptor or a duplicate for data access. Directory listings omit
  staged names, and attempts to reopen them for data return `ENOENT`.
  A known path still supports metadata operations, including `stat` and
  `O_PATH`. This is a visibility rule for trusted clients.
- The creating process may close the file, attach `user.*` attributes
  and rename it to a final name, or rename with its descriptor open.
  The same checks for failed writes and live writable maps apply as for
  `linkat()`. The rename seals the contents. A replacement leaves existing
  readers on the original version. Both versions count against quota
  until the old references drain.
- Both staging modes allow `unlink()`, explicit atime and mtime updates and
  `O_DIRECT` access to the same RAM pages. There is no underlying
  device. Extended attributes are limited to 16 KiB per file including
  bookkeeping, outside the logical data quota, and freeze at publication.
- Only the creating process can publish a named temporary file. Use
  `unlink()` to cancel a fill. A live process that closes a temporary
  file without renaming or unlinking it retains the reservation.
  After the process exits and references drain, a later create or memory
  reclaim can collect the abandoned file. Cleanup is lazy.
- Use this mode only with clients that create unique temporary names,
  rename within the same mount and tolerate a missing final object.
  Separate staging and destination directories work on the same mount.
  A live temporary file keeps its directory nonempty even while hidden.
  Unlink abandoned temporary names before removing their directories.
  In-place rewrites and publication by a different process are unsupported.

Run `make apps` to test stock DuckDB and NGINX in the dedicated ARM64 VM.
The first run downloads the CLI, extensions and Debian NGINX package.
The test runs the clients unprivileged against a loopback HTTP origin,
checks origin GET counts across hits and forces guest-wide reclaim to
verify a refill. It uses a separate cache mount for each application.
The NGINX test checks both layouts and verifies the hash directory inode
numbers before and after reclaim.

## Unnamed files for application code

Have the same worker create, fill, validate and publish the object. In a
process pool, open the builder **after forking**, inside the worker. Keep
the descriptor and its mappings private to that worker. If it dies before
publication, the last reference disappears and the cache entry stays
absent. A supervisor can start a fresh fill on a miss.

Create a private builder with `O_TMPFILE | O_RDWR | O_CLOEXEC`. Add `O_APPEND` for
streaming writes. A normal write or writev then starts at the current EOF
even after a seek. Independent descriptors that refer to the same builder
serialize their writes through the inode lock. A logical record spanning
multiple system calls can still interleave with another writer.

For a new key, use `linkat(fd, "", dirfd, name, AT_EMPTY_PATH)`. It returns
`EEXIST` if the key already exists. Call it only after the transfer succeeds,
the payload has been checked and any writable mappings have been removed.
If a worker exits without reporting the outcome, look up the name first.
It may have finished publication just before exiting.

If a supervisor keeps a descriptor, it can still publish an incomplete
object after the worker dies. Require explicit success from every writer
before publishing. A pre-sized file can have the expected length with half
the payload missing, and `fsync()` can succeed on that file.

## Replacing a cache entry

Build each refresh in a separate file. Use `rename()` to switch the key
atomically, even when refreshing the same key continuously. Readers and
mappings already using a previous version keep its bytes. A reader racing
the rename can get either complete version. The last successful rename wins.

- **Default mount.** Write and validate an `O_TMPFILE`. Use `linkat()` to
  give it a unique name in a worker's private directory on the same mount.
  This seals the file and makes the intermediate name visible. Keep its
  descriptor open to prevent eviction until you rename it over the key.
  If the rename fails, retry while the descriptor is open or close it and
  let eviction remove the intermediate file.
- **Staging mount.** Create a unique temporary name, write and validate the
  data, then rename it over the key. Match the suffix if configured. The
  intermediate name stays hidden from listings. Only the creator may publish
  it. Unlink the stage if abandoning the refresh.

Neither path needs to unlink the current key. A failed rename leaves the
destination unchanged. Idle files remain eligible for independent eviction,
including when a new fill needs space. If the old version must survive a
failed fill, open it before allocating the new one and hold it through the
rename. Budget pages and file slots for all pinned versions plus the new one.
Releasing the last reference to a superseded version returns its reservation.

See [the replacement tests](tests/replace.py) for both sequences.

## Failures and publication

Check every write result, including the byte count. If a write fails for
lack of space or memory, or returns a short count, discard the builder and
start again with a new `O_TMPFILE`. Retrying the suffix cannot repair it.

- evictfs checks the requested extension against the mount's logical page
  budget after Linux resolves the append offset. A full mount attempts
  [whole-file eviction](docs/reference.md#capacity-limits). If the reservation
  still fails, the write returns `ENOSPC` before copying bytes. Growing a file with
  `ftruncate()` can also fail with `ENOSPC`. The file count limit applies
  at creation, before there is a builder to close.
- A physical page allocation failure can return `ENOMEM` directly or leave
  a positive short count if Linux already copied a prefix. evictfs saves
  the allocation error in both cases and releases unused reservations.
  A short write with no saved storage error records `EIO`. An invalid buffer
  that returns `EFAULT` without copying any bytes leaves the builder usable.
- The first saved error belongs to the inode. Further buffered writes,
  size changes, `fsync()`, `fdatasync()`, publication with `linkat()` or `rename()` and
  ordinary `close()` calls report it, including through duplicates and
  independent opens. Checking the error does not clear it. No name becomes
  visible. Space is returned when the last reference, including any
  mapping, is dropped.

**Check close once and never retry it.** Linux releases the descriptor
even when evictfs reports an error. Another thread may already be using
that descriptor number.

Finish all writers, check the expected length and contents, and unmap
shared writable mappings before calling `linkat()`. A live writable mapping
can cause `EBUSY` on a healthy builder. Unmap it and retry publication.
Published files reject further writes with `EPERM`.

Publication is a snapshot. I/O into the builder's pages can outlive
`munmap()`: an `O_DIRECT` read or asynchronous I/O into a mapping keeps a
pin or a plain page reference until the device or server completes. Block
direct I/O, io_uring and RDMA use pins. NFS and Ceph direct I/O in Linux
6.12 use plain references. At publication, evictfs replaces every builder
folio that has references it cannot account for with a private copy. A late
write then lands in the old page, which is no longer part of the file. A
write still in flight when `linkat()` or `rename()` runs may or may not
appear in the published object, but nothing changes the object after
publication. Wait for all I/O into the builder to finish before publishing
if the payload must include it.

Pipes from `splice()`, `vmsplice()` and `sendfile()`, concurrent readers
and per-CPU LRU batches also hold references. Their folios are copied too.
Publication never fails because of them, and a pipe keeps the bytes it
already referenced. Each copy briefly needs an extra page. If that
allocation fails, publication fails with `ENOMEM` and the builder stays
writable. Linux already refuses long-term writable pins on builder mappings,
such as io_uring fixed buffers and RDMA registrations, with `EFAULT`.

## Writing through a shared mapping

For a cache server that wants to handle allocation failure as a syscall
error, request writable pages before copying the payload.

1. Set the final length with `ftruncate()`. This reserves logical space.
2. For a nonempty object, map the range with `MAP_SHARED` and
   `PROT_READ | PROT_WRITE`. Check for `MAP_FAILED`.
3. Call `madvise(addr, length, MADV_POPULATE_WRITE)` and check for zero.
   If it fails, unmap and discard the builder even if `fsync()` succeeds.
   Linux can fail to allocate a page table before evictfs sees the fault,
   leaving only part of the range populated.
   [Linux madvise(2)](https://man7.org/linux/man-pages/man2/madvise.2.html)
   describes this operation. `MAP_POPULATE` can hide allocation errors.
4. Fill the mapping, finish all writers and check `msync(addr, length, MS_SYNC)`
   or `fsync(fd)`. Unmap all shared mappings capable of writing, including
   inherited ones. Only publish if every step succeeded.

A failed evictfs data page allocation during a shared write records
`ENOMEM`. During population, the caller can receive that error directly.
During a CPU store, the faulting process receives **SIGBUS**, which can
terminate it. Another process holding the builder can still detect the
failure. Other terminal shared write faults observed by evictfs, including
a store into a whole page beyond EOF, record `EIO`. Faults on reads or
private copies leave the builder's status unchanged.

The first error prevents publication even if another process later fills
the hole. Existing writable pages can still be modified. Keep a descriptor
open until all writers finish, since an earlier close cannot report a
future failure. Check worker exit status as well. Linux can reject a
request or fail to allocate page tables outside the filesystem, and
prefaulting cannot prevent later truncation or process death. Sync calls
report builder status only. evictfs has no durable backing store.

## Read performance

Large buffered writes can fill page-cache folios of up to 64 KiB on the
tested kernel. Subsequent generic reads can cover more data per reference.
The kernel can choose smaller folios for alignment, existing pages, kernel
configuration or memory pressure. Published objects keep the normal read,
mmap and sendfile paths. It does not merge small writes after publication.

See the [benchmark results](bench/README.md) for the measured impact of
append size. The limits are optional. Data page allocations use limited
retries to reduce pressure on the rest of the system. There is no guarantee
against system-wide OOM, especially with unlimited builders or pinned files.

## Verification

`make test` kills a worker halfway through a mapped fill and checks that
its name stays absent, its quota returns and a fresh worker can publish.
It also covers concurrent appenders, quota rejection racing with
publication, duplicate descriptors, live mappings at close, a short
`writev()` from a faulting buffer, mixed-size writes and truncation.
`make diagnostic` injects page allocation failures in a diskless QEMU
kernel. It checks immediate `ENOMEM`, a one-byte short append, error
reporting through sync and close, rejected publication, quota recovery,
a fresh rebuild and base-page fallback. It also fails a shared write in a
child process, checks the parent's copy of the builder, and exercises both
failure and success with `MADV_POPULATE_WRITE`, including an early
allocation failure that leaves `fsync()` successful.
