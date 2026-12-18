"""Concurrent cgroup v2 pressure, cache turnover and group teardown."""
from concurrent.futures import ProcessPoolExecutor
import mmap
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import time

from common import build, publish, reclaim, stats

mount, seconds = sys.argv[1], int(sys.argv[2])
assert seconds > 0
os.chdir(mount)
mib = 1 << 20
workers = 3
ctx = multiprocessing.get_context("fork")
gate = ctx.Barrier(workers, timeout=30)


def worker(index, group):
    # Each process owns one subtree and can read a sibling's files.
    data = bytes([index + 1]) * mib
    other = (index + 1) % workers
    sibling = bytes([other + 1]) * mib
    (group / "cgroup.procs").write_text(str(os.getpid()))
    fd = build()
    assert os.write(fd, data) == mib
    publish(fd, f"{index}/pin")
    os.close(fd)
    fd = os.open(f"{index}/pin", os.O_RDONLY)
    view = mmap.mmap(fd, mib, access=mmap.ACCESS_READ, trackfd=False)
    os.close(fd)
    gate.wait()
    deadline = time.monotonic() + seconds
    fills = hits = 0
    while time.monotonic() < deadline:
        # Never replace an existing name, so the accounting independently
        # verifies all successful publications against shrinker removals.
        name = f"{index}/{fills}"
        if fills % 2:
            path = f"{index}/fill.tmp"
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            assert os.write(fd, data) == mib
            os.close(fd)
            os.rename(path, name)
        else:
            fd = build()
            assert os.write(fd, data) == mib
            publish(fd, name)
            os.close(fd)
        fills += 1
        assert view[:] == data and os.path.exists(f"{index}/pin")
        with open(f"{other}/pin", "rb") as reader:
            assert reader.read() == sibling
        try:
            fd = os.open(f"{other}/{fills - 1}", os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            assert os.read(fd, mib + 1) == sibling
            hits += 1
        finally:
            os.close(fd)
    gate.wait()
    view.close()
    return fills, hits


def events(group):
    return dict((k, int(v)) for k, v in (row.split() for row in
                (group / "memory.events").read_text().splitlines()))


groups = []
try:
    for i in range(workers):
        os.mkdir(str(i))
        group = Path(tempfile.mkdtemp(prefix="evictfs-soak-", dir="/sys/fs/cgroup"))
        groups.append(group)
        (group / "memory.max").write_text(str(24 * mib))
        (group / "memory.high").write_text(str(12 * mib))
    with ProcessPoolExecutor(workers, mp_context=ctx) as pool:
        jobs = [pool.submit(worker, i, g) for i, g in enumerate(groups)]
        while not all(j.done() for j in jobs):
            for job in jobs:
                if job.done():
                    job.result()
            st = stats()
            assert st["bytes"] == st["files"] * mib
            assert st["idle_resident_pages"] * mmap.PAGESIZE == st["idle_bytes"], st
            assert not st["quota_evictions"] and not st["quota_failures"], st
            time.sleep(0.2)
        results = [j.result() for j in jobs]
    for group in groups:
        ev = events(group)
        assert ev["high"] and not (ev["max"] or ev["oom"] or ev["oom_kill"]), ev
finally:
    for group in groups:
        group.rmdir()

st = stats()
total = sum(f for f, _ in results) + workers
assert st["evictions"] > 0 and st["evictions"] + st["files"] == total, st
assert not st["quota_evictions"] and not st["quota_failures"], st
assert not st["pinned_files"], st
# Offlining and reparenting can finish asynchronously.
for _ in range(50):
    reclaim()
    if not stats()["files"]:
        break
    time.sleep(0.1)
fs = os.statvfs(".")
assert fs.f_bfree == fs.f_blocks and fs.f_ffree == fs.f_files, fs
assert stats()["evictions"] == total
assert stats()["evicted_pages"] * mmap.PAGESIZE == total * mib
for i in range(workers):
    os.rmdir(str(i))
print(f"PASS {seconds}s three cgroups, fills and sibling hits {results}, "
      f"{st['evictions']} pressure evictions before teardown, all reservations returned")
