"""evictfs next to tmpfs, ramfs and disk page cache under memory pressure.

Usage: neighbors.py EVICTFS TMPFS RAMFS DISKDIR   (test VM only, no swap)

A hog process allocates anonymous memory in steps until it has more than
MemAvailable at the start. That is only possible if evictfs gives back
most of its idle objects. The hog samples evictfs, disk cache residency
and /proc/meminfo after every step.

Requirements: the hog is not OOM-killed, tmpfs and ramfs data is intact,
open and mapped evictfs objects survive, idle objects are evicted, and no
single 16 MiB hog step makes evictfs give back more than a fifth of its
idle data.
"""
import ctypes
import hashlib
import mmap
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, os.path.dirname(__file__))
from common import build, publish, reclaim, stats  # noqa: E402

MIB = 1 << 20
STEP = 16 * MIB
OBJ = 2 * MIB
evictfs, tmpfs, ramfs, diskdir = sys.argv[1:5]

libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                      ctypes.c_int, ctypes.c_long]
libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]


def meminfo():
    return {line.split(":")[0]: int(line.split()[1]) // 1024
            for line in Path("/proc/meminfo").read_text().splitlines()}


def evictfs_stats():
    cwd = os.getcwd()
    os.chdir(evictfs)
    try:
        return stats()
    finally:
        os.chdir(cwd)


def resident(addr, length):
    if not length:
        return 0
    pages = length // mmap.PAGESIZE
    vec = (ctypes.c_ubyte * pages)()
    assert libc.mincore(ctypes.c_void_p(addr), length, vec) == 0
    return sum(v & 1 for v in vec) * mmap.PAGESIZE // MIB


def fill_plain(directory, mib, tag):
    """Fill a regular filesystem with 8 MiB files and return their digests."""
    digests = {}
    for i in range(mib // 8):
        data = hashlib.sha256(f"{tag}{i}".encode()).digest() * (8 * MIB // 32)
        path = os.path.join(directory, f"{tag}{i}")
        with open(path, "wb") as f:
            f.write(data)
        digests[path] = hashlib.sha256(data).digest()
    return digests


def check_plain(digests):
    for path, digest in digests.items():
        with open(path, "rb") as f:
            assert hashlib.sha256(f.read()).digest() == digest, path


VMSTAT_KEYS = ("allocstall_normal", "allocstall_movable", "pgscan_direct",
               "pgsteal_direct", "pgscan_kswapd", "pgsteal_kswapd",
               "compact_stall", "compact_fail", "compact_success",
               "pgalloc_normal", "drop_slab")


def vmstat():
    return {k: int(v) for k, v in
            (line.split() for line in Path("/proc/vmstat").read_text().splitlines())}


def explain_short_write(i, done, before):
    """Print what the allocator saw when a fill write came back short."""
    m = meminfo()
    after = vmstat()
    print(f"SHORT WRITE object {i}: {done} of {OBJ} bytes", flush=True)
    print("  meminfo MiB: " + ", ".join(
        f"{k} {m[k]}" for k in ("MemTotal", "MemFree", "MemAvailable", "Cached",
                                "Unevictable", "Shmem", "AnonPages", "Slab",
                                "SUnreclaim", "PageTables", "Dirty", "Writeback")))
    print("  vmstat delta during fill: " + ", ".join(
        f"{k} {after.get(k, 0) - before.get(k, 0)}" for k in VMSTAT_KEYS))
    print("  watermarks: " + " ".join(
        line.strip() for line in Path("/proc/zoneinfo").read_text().splitlines()
        if line.strip().startswith(("Node", "pages free", "min ", "low ", "high "))))
    print("  buddyinfo: " + Path("/proc/buddyinfo").read_text().replace("\n", " | "))
    print(f"  evictfs: {evictfs_stats()}", flush=True)


def fill_evictfs(count, prefix):
    os.chdir(evictfs)
    block = b"e" * OBJ
    before = vmstat()
    for i in range(count):
        fd = build()
        try:
            done = os.write(fd, block)
        except OSError as e:
            done = f"-{e.strerror}"
        if done != OBJ:
            explain_short_write(i, done, before)
            raise AssertionError(f"short write {done} of {OBJ} filling object {i}")
        publish(fd, f"{prefix}{i}")
        os.close(fd)


def hog(target, disk_addr, disk_len, out):
    """Allocate and touch STEP-sized chunks, writing one sample per step."""
    Path("/proc/self/oom_score_adj").write_text("1000")
    chunks = []
    w = os.fdopen(out, "w", buffering=1)
    w.write("hog_mib,evictfs_files,evictfs_idle_mib,disk_cached_mib,"
            "memfree_mib,memavailable_mib,unevictable_mib\n")
    while len(chunks) * STEP < target:
        chunk = bytearray(STEP)
        chunk[::mmap.PAGESIZE] = b"\1" * (STEP // mmap.PAGESIZE)
        chunks.append(chunk)
        st = evictfs_stats()
        mi = meminfo()
        w.write(f"{len(chunks) * STEP // MIB},{st['files']},{st['idle_bytes'] // MIB},"
                f"{resident(disk_addr, disk_len)},{mi['MemFree']},"
                f"{mi['MemAvailable']},{mi['Unevictable']}\n")
    w.close()
    os._exit(0)


def run_hog(target, disk_addr, disk_len, group=None):
    r, w = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(r)
        try:
            if group:
                (group / "cgroup.procs").write_text(str(os.getpid()))
            hog(target, disk_addr, disk_len, w)
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
    os.close(w)
    with os.fdopen(r) as f:
        rows = [line.strip().split(",") for line in f]
    _, status = os.waitpid(pid, 0)
    header, rows = rows[0], [list(map(int, row)) for row in rows[1:]]
    return os.waitstatus_to_exitcode(status), header, rows


def profile(rows, label):
    """Summarize how evictfs and the disk cache gave memory back."""
    drops, fractions, prev = [], [], None
    first_evict = None
    for row in rows:
        hog_mib, files, idle_mib, disk_mib = row[:4]
        if prev is not None and idle_mib < prev[2]:
            drops.append(prev[2] - idle_mib)
            # Near the end, two kswapd wakeups can land in one step and the
            # last objects are all-or-nothing.
            if prev[2] >= 128:
                fractions.append((prev[2] - idle_mib) / prev[2])
            if first_evict is None:
                first_evict = (hog_mib, prev[2], disk_mib, row[4])
        prev = row
    largest = max(drops, default=0)
    worst = max(fractions, default=0)
    print(f"  {label}: evictfs gave back memory in {len(drops)} of {len(rows)} steps, "
          f"largest single step {largest} MiB or {worst:.0%} of its idle data "
          f"(hog step {STEP // MIB} MiB)")
    if first_evict:
        print(f"  {label}: first eviction at hog {first_evict[0]} MiB with "
              f"{first_evict[1]} MiB idle evictfs, {first_evict[2]} MiB disk cache "
              f"resident, MemFree {first_evict[3]} MiB")
    return worst


# ---------------------------------------------------------------------------
# Phase 1: guest-wide pressure with all four kinds of memory present.
# ---------------------------------------------------------------------------
Path("/proc/self/oom_score_adj").write_text("1000")
plain = fill_plain(tmpfs, 256, "t")
plain.update(fill_plain(ramfs, 256, "r"))

disk = os.path.join(diskdir, "cached")
with open(disk, "wb") as f:
    for i in range(64):
        f.write(hashlib.sha256(str(i).encode()).digest() * (8 * MIB // 32))
    f.flush()
    os.fsync(f.fileno())
disk_len = 512 * MIB
disk_fd = os.open(disk, os.O_RDONLY)
while os.read(disk_fd, 8 * MIB):  # bring the file into the page cache
    pass
disk_addr = libc.mmap(None, disk_len, mmap.PROT_READ, mmap.MAP_SHARED, disk_fd, 0)

IDLE = 384
fill_evictfs(IDLE, "idle")
pin_data = os.urandom(16 * MIB)
fd = build()
assert os.write(fd, pin_data) == len(pin_data)
publish(fd, "pinned")
os.close(fd)
fd = os.open("pinned", os.O_RDONLY)
pinned = mmap.mmap(fd, len(pin_data), access=mmap.ACCESS_READ)
os.close(fd)
fd = build()
assert os.write(fd, pin_data) == len(pin_data)
publish(fd, "open")
held = fd  # keep this description open for the whole phase
# Setup alone fills most of the guest, so kswapd may already have evicted a
# few idle objects. That is correct behaviour; measure from what is left.
idle = evictfs_stats()["files"] - 2
assert idle >= IDLE * 3 // 4, f"setup already evicted {IDLE - idle} of {IDLE} idle objects"
if idle < IDLE:
    print(f"  note: kswapd evicted {IDLE - idle} idle objects during setup")

start = meminfo()
# Only reachable if evictfs returns about three quarters of its idle data.
target = (start["MemAvailable"] + idle * OBJ // MIB * 3 // 4) * MIB
print(f"phase 1: tmpfs 256 MiB, ramfs 256 MiB, evictfs {idle * OBJ // MIB} MiB idle + 32 MiB "
      f"in use, disk cache {resident(disk_addr, disk_len)} MiB; MemAvailable "
      f"{start['MemAvailable']} MiB, hog target {target // MIB} MiB")
code, header, rows = run_hog(target, disk_addr, disk_len)
end = evictfs_stats()
out = Path(diskdir) / "neighbors-global.csv"
out.write_text(",".join(header) + "\n" + "".join(",".join(map(str, r)) + "\n" for r in rows))
assert code == 0, f"hog exited {code} after {rows[-1][0] if rows else 0} MiB (OOM?)"
check_plain(plain)
assert pinned[:] == pin_data and os.pread(held, len(pin_data), 0) == pin_data
assert os.path.exists("pinned") and os.path.exists("open")
worst = profile(rows, "phase 1")
# MemAvailable is an estimate, so the hog can also be satisfied from disk
# cache. Require real participation, not a fixed share.
assert end["files"] - 2 <= idle * 3 // 4, end
# Proportional reclaim: while at least 128 MiB is idle, no single step gives
# back more than a fifth of it. kswapd typically takes about an eighth per wakeup.
assert worst <= 0.2, f"evictfs gave back {worst:.0%} of its idle data in one step"
print(f"PASS guest pressure: hog reached {rows[-1][0]} MiB without OOM, evictfs evicted "
      f"{idle + 2 - end['files']} of {idle} idle objects, tmpfs, ramfs, mapped and open "
      f"objects intact")

pinned.close()
os.close(held)
libc.munmap(ctypes.c_void_p(disk_addr), disk_len)
os.close(disk_fd)
os.unlink(disk)
for path in plain:
    os.unlink(path)
reclaim()
assert evictfs_stats()["files"] == 0

# ---------------------------------------------------------------------------
# Phase 2: one memory cgroup. tmpfs and ramfs pages are charged to it too.
# ---------------------------------------------------------------------------
group = Path(tempfile.mkdtemp(prefix="evictfs-neighbors-", dir="/sys/fs/cgroup"))
LIMIT = 768
IDLE2 = 128
try:
    (group / "memory.max").write_text(str(LIMIT * MIB))
    # Charges follow the allocating task, so fill from inside the group.
    # Page cache stays charged to the group after the filler exits.
    pid = os.fork()
    if not pid:
        try:
            (group / "cgroup.procs").write_text(str(os.getpid()))
            Path("/proc/self/oom_score_adj").write_text("1000")
            digests = fill_plain(tmpfs, 128, "ct")
            digests.update(fill_plain(ramfs, 128, "cr"))
            fill_evictfs(IDLE2, "c")
            os._exit(0)
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    plain = {}
    for tag, directory in (("ct", tmpfs), ("cr", ramfs)):
        for i in range(16):
            path = os.path.join(directory, f"{tag}{i}")
            data = hashlib.sha256(f"{tag}{i}".encode()).digest() * (8 * MIB // 32)
            plain[path] = hashlib.sha256(data).digest()
    current = int((group / "memory.current").read_text()) // MIB
    # Exceeds the limit unless evictfs gives back three quarters of its objects.
    want = (LIMIT - current + IDLE2 * OBJ // MIB * 3 // 4) * MIB
    print(f"phase 2: cgroup memory.max {LIMIT} MiB holding tmpfs 128 MiB, ramfs 128 MiB, "
          f"evictfs {IDLE2 * OBJ // MIB} MiB idle; memory.current {current} MiB, "
          f"hog target {want // MIB} MiB")
    code, header, rows = run_hog(want, 0, 0, group)
    events = {k: int(v) for k, v in (line.split() for line in
              (group / "memory.events").read_text().splitlines())}
    out = Path(diskdir) / "neighbors-cgroup.csv"
    out.write_text(",".join(header) + "\n" + "".join(",".join(map(str, r)) + "\n" for r in rows))
    end = evictfs_stats()
    assert code == 0 and not events["oom_kill"], (code, events, rows[-1] if rows else None)
    check_plain(plain)
    worst2 = profile(rows, "phase 2")
    assert end["files"] <= IDLE2 * 3 // 4, end
    assert worst2 <= 0.2, f"evictfs gave back {worst2:.0%} of its idle data in one step"
    print(f"PASS cgroup pressure: hog reached {rows[-1][0]} MiB without OOM, evictfs evicted "
          f"{IDLE2 - end['files']} of {IDLE2}, tmpfs and ramfs intact, events {events}")
finally:
    for path in list(Path(tmpfs).iterdir()) + list(Path(ramfs).iterdir()):
        path.unlink()
    reclaim()
    group.rmdir()
