"""Exercise reuse of the same names across concurrent eviction and publication."""
from concurrent.futures import ThreadPoolExecutor
import errno
import mmap
import os
import random
import sys
import threading
import time

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])
seconds = int(sys.argv[2])
assert seconds > 0
start = threading.Barrier(8, timeout=30)
stop = threading.Event()
keys = [str(k) for k in range(32)]
# Keep the name-stability checks on half the keys. The other half can
# change while an old descriptor or mapping still holds the prior inode.
refresh = set(keys[::2])
incoming = ["next-0", "next-1"]
size = 16384
blocks = os.statvfs(".").f_blocks
pages = (size + mmap.PAGESIZE - 1) // mmap.PAGESIZE


def writer(worker):
    rng = random.Random(worker)
    published = failures = 0
    start.wait()
    while not stop.is_set():
        name = rng.choice(keys)
        tag = bytes([int(name), worker]) + rng.randbytes(14)
        data = tag * (size // len(tag))
        fd = build()
        try:
            if rng.randrange(2):
                os.ftruncate(fd, size)
                with mmap.mmap(fd, size) as writable:
                    writable[:] = data
            else:
                assert os.write(fd, data) == size
            if name in refresh:
                publish(fd, incoming[worker])
                os.replace(incoming[worker], name)
            else:
                try:
                    publish(fd, name)
                except FileExistsError:
                    continue
            published += 1
            assert os.pread(fd, size, 0) == data
        except OSError as exc:
            # A concurrent directory listing can temporarily block all victims.
            if not blocks or exc.errno != errno.ENOSPC:
                raise
            expect(errno.ENOSPC, os.close, fd)
            fd = None
            failures += 1
        finally:
            if fd is not None:
                os.close(fd)
    return published, failures


def reader(worker):
    rng = random.Random(worker)
    hits = misses = 0
    start.wait()
    while not stop.is_set():
        name = rng.choice(keys)
        try:
            fd = os.open(name, os.O_RDONLY)
        except FileNotFoundError:
            misses += 1
            continue
        try:
            hits += 1
            ino = os.fstat(fd).st_ino
            data = os.pread(fd, size + 1, 0)
            assert len(data) == size and data[0] == int(name)
            assert data[:16] * (size // 16) == data
            if rng.randrange(4):
                if name in refresh:
                    assert os.pread(fd, size, 0) == data
                else:
                    assert os.stat(name).st_ino == ino
            else:
                with mmap.mmap(fd, 0, prot=mmap.PROT_READ, trackfd=False) as view:
                    os.close(fd)
                    fd = None
                    time.sleep(0.0005)
                    assert view[:] == data
                    if name not in refresh:
                        assert os.stat(name).st_ino == ino
        finally:
            if fd is not None:
                os.close(fd)
    return hits, misses


def monitor():
    start.wait()
    while not stop.is_set():
        assert set(os.listdir()) <= set(keys + incoming)
        st = stats()
        assert st["bytes"] == size * st["files"]
        assert st["pinned_bytes"] == size * st["pinned_files"]
        assert st["idle_resident_pages"] == pages * st["idle_files"], st
        assert st["files"] <= len(keys) + len(incoming)
        if blocks:
            assert st["bytes"] <= 256 * 1024 and os.statvfs(".").f_bfree <= blocks
        stop.wait(0.002)


def shrink():
    start.wait()
    while not stop.is_set():
        reclaim()
        stop.wait(0.005)


with ThreadPoolExecutor(max_workers=8) as pool:
    writers = [pool.submit(writer, n) for n in range(2)]
    readers = [pool.submit(reader, n + 2) for n in range(4)]
    jobs = writers + readers + [pool.submit(monitor), pool.submit(shrink)]
    try:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for job in jobs:
                if job.done():
                    job.result()
            time.sleep(0.1)
    finally:
        stop.set()
    for job in jobs:
        job.result()

reclaim()
assert not os.listdir()
st = stats()
published, failures = map(sum, zip(*(w.result() for w in writers)))
if blocks:
    assert st["quota_evictions"] > 0 and st["quota_failures"] == failures, st
    fs = os.statvfs(".")
    assert fs.f_bfree == fs.f_blocks
hits, misses = map(sum, zip(*(r.result() for r in readers)))
assert st["files"] == st["bytes"] == 0, st
assert st["evictions"] > 0 and st["replacements"] > 0, st
assert st["evictions"] + st["replacements"] == published, (st, published)
assert st["evicted_bytes"] == st["evictions"] * size
assert st["evicted_pages"] == st["evictions"] * pages
assert st["reserved_pages"] == st["idle_resident_pages"] == 0
assert st["hits"] == hits > 0 and st["misses"] == misses > 0, (st, hits, misses)
print(f"PASS {seconds}s concurrent publication, open, mmap, readdir and reclaim", st)
