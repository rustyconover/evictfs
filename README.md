# evictfs

evictfs is a Linux filesystem for disposable files. It keeps a single copy
of file data in the page cache, with no backing device or swap. When Linux
needs RAM, it can reclaim whole files from evictfs. **Open or mapped files
stay in memory.**

Use it for data you can fetch or compute again, such as an
[NGINX proxy response](WRITES.md#nginx-proxy-cache) or a
[remote file cached by DuckDB](WRITES.md#duckdb-cache_httpfs).
Keep databases, write-ahead logs and spill files on reliable storage.

> **Experimental kernel module for Linux 6.12.** Use a disposable VM and
> trusted cache workers. Applications must handle cache misses on open.

## Why whole files?

A 4 GiB cache fits comfortably in an 8 GiB VM until another process needs
5 GiB. A fixed size limit leaves you guessing how much RAM to reserve.
With evictfs, Linux can reclaim idle files even when the cache is below
its limit. No userspace process needs to scan directories.

Whole-file eviction puts the cache miss at `open()`. A reader can fetch
the file again on `ENOENT`. If the open succeeds, the reader can finish
without waiting for missing pages to come back from disk.

| Storage | What happens when memory runs short? |
|---|---|
| Disk-backed files | Linux drops clean pages. A later read may need disk I/O. |
| [ramfs](https://docs.kernel.org/6.12/filesystems/ramfs-rootfs-initramfs.html) | Data stays in RAM, even after the last close, until the file is removed or truncated. |
| [tmpfs](https://docs.kernel.org/6.12/filesystems/tmpfs.html) | Files remain available and pages may move to swap. A size limit alone does not evict files. |
| tmpfs with a cleanup daemon | A separate process monitors memory and chooses files to delete. |
| **evictfs** | The kernel can remove idle files directly. Opening a missing name returns `ENOENT`. |

## File lifetime

![A writer publishes a file. Open handles and mappings pin it. After the last release it can be reopened or evicted.](docs/images/lifetime.svg)

**Publication.** Write an unnamed file with `O_TMPFILE` and publish it with
`linkat()`. For clients that write temporary files and rename them, use
`staging=rename`. The client can choose any temporary name. Publication
makes the complete file visible and its contents immutable. Clients such
as ccache can opt into [lock files](WRITES.md#lock-files).

**[Refreshing a key](WRITES.md#replacing-a-cache-entry).** Rename a new
version over the old one without unlinking it first. Existing readers keep
their version. New opens see the replacement until it too is replaced or evicted.

**Reads.** Use `read()`, `mmap()` or `sendfile()`. A name can disappear
between `readdir()` and `open()`. Once open, the file stays pinned until the
last descriptor and mapping are gone.

**Eviction.** Memory pressure or a full mount can trigger eviction.
evictfs starts with the least recently released files and gives reopened
files [one second chance](docs/reference.md#eviction-order). Directories
survive eviction.

## Benchmark against userspace eviction

Four clients shared a 4 GiB cache in an 8 GiB VM. Three times during each
run, another process allocated 5 GiB, held it for 30 seconds, then released
it. We compared evictfs with tmpfs managed by a Python daemon that watched
available memory and Linux pressure stall information (PSI).

![Median cache size over 340 seconds. During each of three pressure intervals evictfs retained about 2.2 GiB and tmpfs with the daemon about 1.5 GiB. Both refilled between intervals.](docs/images/pressure.svg)

| During pressure, median across runs | evictfs (9 runs) | tmpfs + daemon (3 runs) |
|---|---:|---:|
| Cache hit rate | **79.21%** | 75.13% |
| 99th percentile hit latency | **0.444 ms** | 0.541 ms |
| Slowest hit per run | 4.421 ms | **1.230 ms** |

evictfs served about **41 more hits per 1,000 requests**. The daemon
freed more memory and had shorter latency spikes. Both finished every run.
In a separate test with capacity-only cleanup on tmpfs, Linux killed the
competing process in all three runs.

These synthetic runs predate the second-chance policy. See the
[workload and per-run results](bench/sidebyside/README.md) and the separate
[read throughput comparison with tmpfs](bench/README.md).

## Try it on Linux 6.12

In a disposable VM with matching kernel headers, build tools and Python 3,
run this from the repository root. The two-file limit makes eviction visible
without putting the VM under memory pressure.

```sh
make -C "/lib/modules/$(uname -r)/build" M="$PWD" modules
sudo insmod ./evictfs.ko
cache=$(mktemp -d)
sudo mount -t evictfs -o nodev,nosuid,noexec,size=16M,max_files=2,max_dirs=8,staging=rename none "$cache"
sudo chown "$(id -u)" "$cache"

python3 - "$cache" <<'PY'
import os, sys
from pathlib import Path

os.chdir(sys.argv[1])

def publish(name):
    stage = Path(name + ".tmp")
    stage.write_text(name)
    stage.rename(name)

publish("a")
with open("a") as reader:
    publish("b")
    publish("c")  # evicts b while a is open
    print(sorted(os.listdir()), reader.read())  # ['a', 'c'] a
PY

sudo umount "$cache"
rmdir "$cache"
sudo rmmod evictfs
```

Set all three limits for real workloads. They default to unlimited.
`size` covers page-rounded file lengths, including holes. Leave room for
metadata and other processes. If all candidates are busy, a fill can fail
with `ENOSPC`. Check writes and close errors before publishing a staged file.

[Writing and error handling](WRITES.md) · [Mount options and counters](docs/reference.md) · [VM setup and tests](docs/testing.md)

## License

evictfs is licensed under the [GNU General Public License, version 2 only](LICENSE) (`GPL-2.0-only`).
