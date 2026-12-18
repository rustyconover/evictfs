# <img src="docs/images/evictfs.svg" width="42" height="42" align="middle" alt=""> evictfs

[![Kernel compatibility](https://github.com/rustyconover/evictfs/actions/workflows/kernel.yml/badge.svg?branch=main)](https://github.com/rustyconover/evictfs/actions/workflows/kernel.yml)
[![Docs and benchmarks](https://github.com/rustyconover/evictfs/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/rustyconover/evictfs/actions/workflows/docs.yml)

evictfs is a Linux filesystem for files you can fetch or compute again.
It stores file data directly in the page cache, with no backing device or
swap. When Linux needs RAM, it can evict whole idle files. **An open file
or mapping keeps its version alive.** A later `open()` can return `ENOENT`,
which tells the application to refill the cache.

[Releases](https://github.com/rustyconover/evictfs/releases) · [Release notes](CHANGELOG.md) · [Why whole files?](docs/why-evictfs.md) · [Kernel design](docs/design.md) · [Mount reference](docs/reference.md)

> **Experimental.** Use a disposable VM and trusted cache workers.
> Keep databases, write-ahead logs and spill files on reliable storage.

## Try it in a VM

On a fresh Amazon Linux 2023 instance, check `uname -r` for **6.12** or
**6.18**. [Choose a matching AMI](https://docs.aws.amazon.com/linux/al2023/ug/kernel-update.html)
for x86-64 or Graviton. As `ec2-user`, run

```sh
sudo dnf install -y git
git clone --depth 1 https://github.com/rustyconover/evictfs.git
cd evictfs
./scripts/try-evictfs
```

The [demo](scripts/try-evictfs) installs build dependencies, builds the
module locally and loads it with `sudo`. It holds `a` open in a two-file
cache and adds `b` and `c`. Only `b` should disappear. The script unmounts
the cache and unloads the module. Installed packages remain on the VM.

| Tested system | ARM64 | x86-64 |
|---|---|---|
| Amazon Linux 2023 kernel 6.12.120 | QEMU boot tests | QEMU boot tests |
| Amazon Linux 2023 kernel 6.18.65 | QEMU boot tests | QEMU boot tests |
| Debian 13 kernel 6.12.122 | Integration, apps and pressure tests | Untested on this distro build |

The Amazon tests use the packaged kernels with a minimal guest. The full
EC2 installation still needs verification. Linux 6.1 is unsupported.
See [exact builds and manual setup](docs/testing.md#amazon-linux-2023).
On Apple Silicon with Lima, run `make setup`, `make test`, then `make stop`.

## Will it work with my application?

![A writer publishes a file. Open handles and mappings pin it. After the last release it can be reopened or evicted.](docs/images/lifetime.svg)

- **Write a temporary file and rename it.** Use `staging=rename` for
  [NGINX](WRITES.md#nginx-proxy-cache), [DuckDB cache_httpfs](WRITES.md#duckdb-cache_httpfs)
  and similar clients. Temporary files stay hidden from directory listings.
  Closing a file alone never publishes it.
- **Write an unnamed file.** The default mount accepts `O_TMPFILE` followed
  by [publication with `linkat()`](WRITES.md#unnamed-files-for-application-code).
- **Refresh a key.** Published content is immutable. [Rename a new version](WRITES.md#replacing-a-cache-entry)
  over the old one. Existing readers keep their bytes. Applications that
  update published files in place need a different filesystem.

Set [`size`, `max_files` and `max_dirs`](docs/reference.md#capacity-limits).
All default to unlimited. Leave room for metadata and pinned versions.
If every candidate is busy, a fill can fail with `ENOSPC`.
[Check writes and close errors](WRITES.md#failures-and-publication) before
publishing. See the [application test results](docs/testing.md#application-compatibility)
for lock files, compiler caches and known incompatibilities.

## Why use it instead of tmpfs?

A disk-backed file can be read again after Linux drops its cached pages.
ramfs keeps the data in memory. tmpfs preserves the file and can use swap.
With evictfs, Linux can reclaim an entire idle object even below the
mount limit. No cleanup daemon needs to scan the directory.

Four clients shared a 4 GiB cache in an 8 GiB VM while another process
repeatedly allocated 5 GiB. The tmpfs daemon watched available memory
and Linux pressure stall information. Both let the allocator finish.

![Median cache size over three pressure intervals. evictfs retained about 2.2 GiB and tmpfs with the daemon about 1.5 GiB. Both refilled between intervals.](docs/images/pressure.svg)

| During pressure, median across runs | evictfs (9 runs) | tmpfs + daemon (3 runs) |
|---|---:|---:|
| Cache hit rate | **79.21%** | 75.13% |
| 99th percentile hit latency | **0.444 ms** | 0.541 ms |
| Slowest hit per run | 4.421 ms | **1.230 ms** |

evictfs served about **41 more hits per 1,000 requests**. The daemon
freed more memory and had shorter latency spikes. This [synthetic workload](bench/sidebyside/README.md)
predates the current second-chance policy.

In the [first alpha's read benchmark](bench/README.md#first-alpha),
four workers reading 64 KiB files saw 22.81% higher throughput than tmpfs.
With 4 KiB files, throughput was 14.45% lower. Run `python3 bench/verify.py`
to reproduce both comparisons from the archived measurements.

## License

[GNU General Public License, version 2 only](LICENSE) (`GPL-2.0-only`).
