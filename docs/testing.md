# Building and testing evictfs

[Getting started](../README.md) · [Mount reference](reference.md) · [Benchmarks](../bench/README.md)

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
make compat    # exercise pip, Apache mod_cache_disk, ccache and sccache
make stress    # 30 seconds by default, or STRESS_SECONDS=300 make stress
make saturation # concurrent stress at the page and file limits
make benchmark # run paired tmpfs comparisons and the shared-pressure test
make profile   # compare ordinary and pinned opens, then trace lock contention
make duplicate # time creation and copying of a writable version
make al2023    # boot packaged Amazon Linux 6.12 and 6.18 kernels under QEMU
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
slab reclaim with `drop_caches=2`. The pressure test first syncs and drops
clean page-cache data with `drop_caches=1` so prior builds and RPM extraction
do not trigger eviction during setup. It then creates 768
idle 2 MiB files and grows an anonymous working set until Linux starts evicting
objects. The exact number reclaimed varies. The sanitizer targets build their own kernels.
Run one target at a time. The regular targets use the same module and guest.

The [userspace eviction benchmark](../bench/sidebyside/README.md) needs an
8 GiB guest. The default 3 GiB VM is too small.

## Amazon Linux 2023

Each cell records a successful module build and boot of the corresponding
Amazon kernel under QEMU. The guest runs a small test program as PID 1.
These runs cover the kernel and module only. The EC2 AMI, DNF installation
and module signing policy still need a trial on a live instance.

| Kernel release | ARM64 | x86-64 |
|---|---|---|
| `6.12.120-145.219.amzn2023` | Pass | Pass |
| `6.18.65-133.195.amzn2023` | Pass | Pass |

Each boot loads and unloads evictfs three times. Tests cover mount and
remount options, quotas, directory operations, staging, replacement with
open readers, lock files, mappings, pipes and forced reclaim. A separate
writer publishes 96 MiB in a cgroup with `memory.high=16 MiB` and
`memory.max=64 MiB`. The oldest idle file must disappear while an open
file stays readable. Fault injection and KASAN run separately on the
Debian diagnostic kernel.

On Apple Silicon, run `make setup` once and then `make al2023` for ARM64.
On a native ARM64 or x86-64 Linux build host, run `bash tests/al2023.sh`.
The [CI workflow](../.github/workflows/kernel.yml) lists Ubuntu dependencies
for each architecture. The [test script](../tests/al2023.sh) downloads the
kernel and matching development RPMs, verifies [pinned SHA-256 hashes](../tests/al2023.sha256)
and extracts them in a temporary directory. It never installs a kernel or
loads the module on the build host. To test another matching pair directly,
run `bash tests/boot-kernel.sh /path/to/kernel-build /path/to/vmlinuz`.

[GitHub Actions](https://github.com/rustyconover/evictfs/actions/runs/50368331229)
also passed all four boots using native build hosts for each architecture.
The initial local runs used Debian GCC 14 on ARM64, cross-compiling for x86-64.
Kbuild reported a compiler mismatch with Amazon GCC 11 and skipped BTF
generation because the RPMs omit `vmlinux`. The test kernels allowed
unsigned modules. If an instance requires signed modules, use a module
signed by a key the kernel trusts or run the QEMU tests instead.

## Manual setup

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

## Test coverage

The integration suite checks private construction, abandonment, immutable
publication, duplicate names, sparse files, page boundaries, inherited
mappings, dup, O_PATH, private copy-on-write and sendfile. It also races
publication against writable mappings and pwrite. For two fully faulted
1 MiB mappings, the suite checks that each reports 1 MiB RSS and 512 KiB PSS
in `/proc/self/smaps`. This checks sharing between mappings. It cannot rule
out unrelated kernel allocations.

[Replacement tests](../tests/replace.py) exercise all three publication modes. Four
mappings keep four versions of one key alive on a four-page mount. A fifth
fill fails, then succeeds after a mapping closes. A separate loop checks
that readers see complete versions across 200 replacements.
[Rename and lock tests](../tests/rename.py) check that staging files stay
hidden, a second opener cannot acquire a held lock and reclaim leaves
lock names intact even when the mount runs out of space.

The stress workload runs two publishers and four readers over the same 32
names. Half the keys allow continuous replacement, while the others use
create-only publication. A monitor checks directory listings and counters
while another thread requests reclaim. Readers verify the bytes across
open and mmap and check inode identity for create-only keys. At the end,
userspace operation counts must match filesystem statistics.
A second mount cycles independently, then races cross-directory publication
and reads against moving a subtree, removing empty directories and reclaim.
The suite finishes with repeated module reloads. `make saturation` runs the
same jobs with a 256 KiB flat cache and a 12-file staging cache mounted
with `staging=rename,lockfiles`. It checks
that quota evictions occur, sampled usage stays in bounds, all quota
returns at teardown and rejected requests match the counters. Both stress targets accept
`STRESS_SECONDS`.

[Accounting tests](../tests/accounting.py) check sparse files on both
limited and unlimited mounts. They cover hole reads, last close, revival,
attribute replacement and eviction. Under `make pressure`, a separate
[writer](../tests/resident.py) creates sparse and dense files inside a
temporary cgroup. After it exits the test compares idle pages with the
cgroup's file charges, pins one reader through reclaim and verifies that
charges fall after the final eviction.

The normal suite checks that freeze returns EOPNOTSUPP and that a mapping
survives lazy unmount and reclaim. `make pressure` also writes 257 MiB
through a 24 MiB cache while holding a mapping. It tests a 20 MiB cgroup
with `memory.high` set to 12 MiB and a 16 MiB cgroup with only a hard limit.
A separate test tries to write an object larger than the hard limit.
`make soak` runs three writers in separate 24 MiB cgroups against one
128 MiB staging mount for `SOAK_SECONDS` (default 300). Each holds a
mapping and reads its sibling's files. The test fails on any memory.max,
OOM or quota event, checks every publication against evictions, and
verifies all reservations return after the cgroups are removed.

`make apps` runs DuckDB and NGINX with both `staging_suffix` and
`staging=rename`. The NGINX test cycles distinct responses through a 4 MiB mount in flat and
hashed layouts and checks the bytes and origin request count. It also uses
`proxy_cache_bypass` to refresh a single URL eight times while a reader
keeps the first version open. Each refresh must produce a hit for the
updated response on the next request.

The diagnostic target downloads Debian Linux 6.12 sources in the guest and
builds a minimal ARM64 kernel with generic KASAN, lockdep and DEBUG_VM. It
boots a diskless QEMU machine using a small C test as PID 1. This exercises
module lifetime, publication, mappings and concurrent reclaim independently of
the Python suite. It does not change the normal guest kernel or bootloader.
The guest retains build artifacts and the log in `~/evictfs-debug/console.log`.

## Application compatibility

`make compat` runs [four client tests](../tests/compat.py) on fresh 8 MiB
mounts with `staging=rename`. Both ccache configurations also enable
[lock files](../WRITES.md#lock-files). The guest installs Debian's
`python3-pip`, `apache2-bin`, `ccache` and `sccache` if missing. The tests
use local fixtures and loopback servers.

We tested on Debian ARM64 with Linux 6.12.122.

| Client | Observed behavior |
|---|---|
| pip 25.1.1 HTTP cache | Downloaded an identical wheel after losing either metadata or body. |
| Apache 2.4.72 `mod_cache_disk` | Refilled either missing file and served the correct response. Logged AH00708 for a missing body and AH00731 on a full mount. |
| ccache 4.11.2 file and local storage | Four workers compiled 16 distinct sources per backend. All repeat builds hit. Objects matched uncached GCC output. |
| sccache 0.10.0 | The second compile hit. After forced eviction the third missed and the fourth hit. All four objects matched uncached GCC output. |

For pip and Apache, the test keeps one file open during reclaim to evict
its partner, then reverses the roles and finally evicts both. Each client
made four origin GETs for eight requests. A separate test reserves the
entire page budget and checks that pip, Apache and ccache's file backend
still deliver correct output and can cache again afterward.

### Additional manual checks

These probes used `staging=rename,lockfiles` on the same VM.

| Client | Observed behavior |
|---|---|
| Hugging Face Hub 2.8.0 | Four downloads of a synthetic model needed two loopback GETs, one cold and one after eviction. The client used its fallback for filesystems without general symlink support. |
| Django 4.2.30 `FileBasedCache` | 25 updates, eviction and refill worked. `touch()` rewrites the stored expiry and got `EPERM` opening the immutable file for writing. |
| Go 1.24.4 `GOCACHE` | Direct writes to final names never published entries. A repeat build failed to open `trim.txt` during cache cleanup. |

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
the default of 4000, matching `make dcache-control`.

```sh
KCSAN_UNFILTERED=1 KCSAN_COLLECT=1 KCSAN_SKIP_WATCH=500 make kcsan
```

On Linux 6.12.122 the strict-mode reports involved concurrent access to
dcache hash bucket heads in generic VFS code. A tmpfs-only control without the
module, on the same kernel build, logged eight reports of the same family.
See [the full analysis, traces and run log](kcsan-dcache-race.md).
Sampling means a clean run cannot rule out a race in evictfs itself.

## Next to tmpfs, ramfs and disk cache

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
| Largest step in guest | 256 MiB (33-100%) | 28 MiB (6%) |
| Guest steps with eviction | 3 of 114 | 61 of 116 |
| Largest step in cgroup | 256 MiB (100%) | 16 MiB (11%) |
| Cgroup objects evicted for a 193 MiB overage | 128 of 128 | 98 of 128 |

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

## Verification on ARM64

These are individual runs at different stages of development. They do not
establish a production support matrix. Multi-day runs, more kernel versions,
RDMA hardware and broader fault injection remain open.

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
