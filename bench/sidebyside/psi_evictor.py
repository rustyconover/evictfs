"""Userspace eviction for a file cache on tmpfs: the alternative to evictfs.

    psi_evictor.py DIR MAX_BYTES [--pressure] [--floor-mib N]

Deletes the least recently read files (tmpfs mounted with strictatime) when:
  - the cache exceeds MAX_BYTES (capacity eviction, like NGINX's cache
    manager), down to 90% of it;
  - with --pressure: a PSI trigger reports 100 ms of memory stall within a
    second, or MemAvailable falls below the floor. Each round then frees
    the larger of 5% of the cache or the shortfall below twice the floor.

The daemon locks itself in memory and opts out of the OOM killer, as a
careful production daemon would. Prints one line per eviction round.
"""
import argparse
import ctypes
import os
import select
import sys
import time

p = argparse.ArgumentParser()
p.add_argument("dir")
p.add_argument("max_bytes", type=int)
p.add_argument("--pressure", action="store_true")
p.add_argument("--floor-mib", type=int, default=512)
args = p.parse_args()

libc = ctypes.CDLL(None, use_errno=True)
MCL_CURRENT, MCL_FUTURE = 1, 2
libc.mlockall(MCL_CURRENT | MCL_FUTURE)
with open("/proc/self/oom_score_adj", "w") as f:
    f.write("-1000")

MIB = 1 << 20
floor = args.floor_mib * MIB


def mem_available():
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    return 0


def scan():
    """Return [(atime_ns, size, path)] oldest first, and the total size."""
    entries = []
    total = 0
    with os.scandir(args.dir) as it:
        for e in it:
            if not e.name.startswith("k"):
                continue  # in-flight temporaries
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            entries.append((st.st_atime_ns, st.st_size, e.path))
            total += st.st_size
    entries.sort()
    return entries, total


def evict(entries, nbytes):
    freed = files = 0
    for _, size, path in entries:
        if freed >= nbytes:
            break
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        freed += size
        files += 1
    return freed, files


poller = None
if args.pressure:
    trig = os.open("/proc/pressure/memory", os.O_RDWR | os.O_NONBLOCK)
    os.write(trig, b"some 100000 1000000\0")
    poller = select.poll()
    poller.register(trig, select.POLLPRI)

start = time.monotonic()
while True:
    fired = False
    if poller:
        for _, ev in poller.poll(250):
            if ev & select.POLLERR:
                sys.exit("PSI trigger failed")
            fired = True
    else:
        time.sleep(0.25)
    entries, total = scan()
    want, why = 0, None
    if total > args.max_bytes * 0.95:
        want, why = total - int(args.max_bytes * 0.90), "capacity"
    if args.pressure:
        avail = mem_available()
        if fired or avail < floor:
            need = max(int(total * 0.05), 2 * floor - avail)
            if need > want:
                want, why = need, "psi" if fired else "floor"
    if want > 0:
        freed, files = evict(entries, want)
        print(f"{time.monotonic() - start:.2f},{why},{files},{freed // MIB}", flush=True)
