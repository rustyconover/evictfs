"""Race cross-directory publication, subtree moves and rmdir against reclaim."""
from concurrent.futures import ThreadPoolExecutor
import errno
import os
import random
import sys
import threading
import time

from common import reclaim, stats

os.chdir(sys.argv[1])
seconds = int(sys.argv[2])
for path in ("a/tree", "b", "cycle/bin"):
    os.makedirs(path)
tree = os.open("a/tree", os.O_DIRECTORY)
root_dirs = [os.open(path, os.O_DIRECTORY) for path in ("a", "b")]
stop = threading.Event()
gate = threading.Barrier(7, timeout=10)
keys = [str(i) for i in range(8)]
size = 8192
limit = os.statvfs(".").f_files


def writer(i):
    src = f"fill-{i}.tmp"
    origin = root_dirs[i]
    # Exercise sibling moves in both directions, and target an open
    # directory as it moves between parents. The last target can vanish.
    targets = [(root_dirs[1 - i], ""), (tree, ""), (None, "cycle/bin/")]
    rng = random.Random(i)
    published = failures = 0
    gate.wait()
    while not stop.is_set():
        target, prefix = rng.choice(targets)
        key = rng.choice(keys)
        data = (bytes([int(key), i]) + rng.randbytes(14)) * (size // 16)
        try:
            fd = os.open(src, os.O_CREAT | os.O_RDWR | os.O_EXCL, 0o600, dir_fd=origin)
        except OSError as exc:
            if not limit or exc.errno != errno.ENOSPC:
                raise
            failures += 1
            continue
        try:
            assert os.write(fd, data) == size
            if rng.randrange(2):
                os.close(fd)
                fd = None
            try:
                os.replace(src, prefix + key, src_dir_fd=origin, dst_dir_fd=target)
            except FileNotFoundError:
                assert target is None
                os.unlink(src, dir_fd=origin)
                continue
            published += 1
            if fd is not None:
                assert os.pread(fd, size, 0) == data
        finally:
            if fd is not None:
                os.close(fd)
    return published, failures


def reader(i):
    rng = random.Random(10 + i)
    hits = 0
    gate.wait()
    while not stop.is_set():
        key = rng.choice(keys)
        try:
            fd = os.open(key, os.O_RDONLY, dir_fd=rng.choice([tree, *root_dirs]))
        except FileNotFoundError:
            continue
        try:
            data = os.read(fd, size + 1)
            assert len(data) == size and data[0] == int(key)
            assert data == data[:16] * (size // 16)
            hits += 1
        finally:
            os.close(fd)
    return hits


def move_tree():
    moves = 0
    gate.wait()
    while not stop.is_set():
        old = moves % 2
        os.rename("tree", "tree", src_dir_fd=root_dirs[old], dst_dir_fd=root_dirs[1 - old])
        moves += 1
        assert set(os.listdir(tree)) <= set(keys)
        for parent in root_dirs:
            assert set(os.listdir(parent)) <= {"tree", *keys}
    return moves


def remove_empty():
    removed = 0
    gate.wait()
    while not stop.is_set():
        try:
            os.rmdir("cycle/bin")
        except OSError as exc:
            assert exc.errno == errno.ENOTEMPTY
            stop.wait(0.001)
            continue
        os.mkdir("cycle/bin")
        removed += 1
    return removed


def shrink():
    gate.wait()
    while not stop.is_set():
        reclaim()
        snapshot = stats()
        assert snapshot["bytes"] == size * snapshot["files"]
        assert 0 <= snapshot["files"] <= 4 * len(keys)
        if limit:
            assert snapshot["files"] <= limit and os.statvfs(".").f_ffree <= limit
        stop.wait(0.005)


with ThreadPoolExecutor(max_workers=7) as pool:
    writers = [pool.submit(writer, i) for i in range(2)]
    readers = [pool.submit(reader, i) for i in range(2)]
    moves = pool.submit(move_tree)
    removals = pool.submit(remove_empty)
    jobs = writers + readers + [moves, removals, pool.submit(shrink)]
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

for fd in [tree, *root_dirs]:
    os.close(fd)
reclaim()
st = stats()
assert st["files"] == 0 and st["bytes"] == 0 and st["evictions"] > 0, st
assert st["dirs"] == 5, st
os.rmdir("b/tree" if moves.result() % 2 else "a/tree")
for path in ("a", "b", "cycle/bin", "cycle"):
    os.rmdir(path)
assert stats()["dirs"] == 0 and not os.listdir()
published, failures = map(sum, zip(*(w.result() for w in writers)))
if limit:
    assert st["quota_evictions"] > 0 and st["quota_failures"] == failures, st
    assert os.statvfs(".").f_ffree == limit
    print("PASS staged quota evictions and rejected creates", st["quota_evictions"], failures)
counts = [published, sum(j.result() for j in readers)]
counts.extend([moves.result(), removals.result()])
assert min(counts) > 0, counts
print(f"PASS {seconds}s cross-directory publications, reads, subtree moves, rmdir cycles", counts)
