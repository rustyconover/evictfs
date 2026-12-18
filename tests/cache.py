"""Integration tests. Only run in the dedicated Linux VM."""
from concurrent.futures import ThreadPoolExecutor
import errno
import mmap
import os
import re
import sys
import threading

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])

payload = bytes(range(256)) * 4096
assert not any(stats().values())
fd = build()
os.ftruncate(fd, len(payload))
with mmap.mmap(fd, len(payload)) as writer:
    writer[:] = payload
    expect(errno.EBUSY, publish, fd, "object")
    assert not os.listdir()
publish(fd, "object")
assert os.listdir() == ["object"]
assert stats()["pinned_bytes"] == len(payload)
expect(errno.EPERM, os.write, fd, b"x")
expect(errno.EPERM, os.ftruncate, fd, 1)
expect(errno.EPERM, os.open, "object", os.O_WRONLY)
expect(errno.EPERM, mmap.mmap, fd, len(payload))
print("PASS private construction, atomic publication and immutability")

reader = os.open("object", os.O_RDONLY)
os.close(fd)
reclaim()
assert os.listdir() == ["object"]
assert os.read(reader, len(payload)) == payload
# Avoid Python mmap's internal dup by using trackfd=False on Python 3.13+.
view = mmap.mmap(reader, len(payload), prot=mmap.PROT_READ, trackfd=False)
# With both views faulted in, Linux should charge the two mappings just
# one payload in total proportional set size (PSS).
with mmap.mmap(reader, len(payload), prot=mmap.PROT_READ, trackfd=False) as second:
    assert view[:] == second[:] == payload
    with open("/proc/self/smaps") as info:
        mappings = re.split(r"(?m)^(?=[0-9a-f]+-[0-9a-f]+ )", info.read())
    matching = [m for m in mappings if m and m.splitlines()[0].endswith(os.path.abspath("object"))]
    assert len(matching) == 2
    for field, expected_kib in (("Rss", len(payload) // 1024), ("Pss", len(payload) // 2048)):
        for mapping in matching:
            actual = int(re.search(rf"(?m)^{field}:\s+(\d+)", mapping).group(1))
            assert actual == expected_kib, (field, actual, expected_kib)
print("PASS two 1 MiB mappings share 1 MiB total PSS")
os.close(reader)
other = build()
os.write(other, payload)
publish(other, "idle")
os.close(other)
reclaim()
assert os.listdir() == ["object"], os.listdir()
assert view[:] == payload
expect(errno.ENOENT, os.open, "idle", os.O_RDONLY)
print("PASS open file and mapping survive reclaim, idle file disappears")
view.close()
reclaim()
assert not os.listdir(), os.listdir()
expect(errno.ENOENT, os.open, "object", os.O_RDONLY)
snapshot = stats()
assert snapshot["files"] == snapshot["bytes"] == 0, snapshot
assert snapshot["evictions"] == 2 and snapshot["evicted_bytes"] == 2 * len(payload)
assert snapshot["hits"] == 1 and snapshot["misses"] == 2, snapshot
print("PASS per-mount counters and byte accounting")
print("PASS final munmap allows whole-file eviction")

# A writer that dies before publish must leave nothing visible.
pid = os.fork()
if not pid:
    fd = build()
    os.write(fd, b"abandoned")
    os._exit(0)
assert os.waitpid(pid, 0)[1] == 0
assert not os.listdir()
assert stats()["bytes"] == 0

for length in (0, 1, mmap.PAGESIZE - 1, mmap.PAGESIZE, mmap.PAGESIZE + 1):
    fd = build()
    if length:
        assert os.pwrite(fd, b"z", length - 1) == 1
    publish(fd, "edge")
    expected = bytes(max(length - 1, 0)) + (b"z" if length else b"")
    expect(errno.EPERM, os.pwrite, fd, b"x", 0)
    expect(errno.EPERM, os.truncate, "edge", 0)
    expect(errno.EMLINK, os.link, "edge", "another")
    copy = os.dup(fd)
    os.close(fd)
    reclaim()
    assert os.pread(copy, length + 1, 0) == expected
    os.close(copy)
    assert stats()["idle_bytes"] == length
    path = os.open("edge", os.O_PATH)
    reclaim()
    assert os.stat("edge").st_size == length
    os.close(path)
    reclaim()
    assert not os.listdir()
print("PASS aborted construction, sparse and boundary sizes, dup and O_PATH")

# Each publisher owns its own tmpfile. Only the winning name may become visible.
def contend(n):
    fd = build()
    try:
        assert os.write(fd, bytes([n]) * 8193) == 8193
        ready.wait(timeout=10)
        try:
            publish(fd, "same")
            return n
        except FileExistsError:
            return None
    finally:
        os.close(fd)


ready = threading.Barrier(8)
with ThreadPoolExecutor(max_workers=8) as pool:
    winners = [n for n in pool.map(contend, range(8)) if n is not None]
assert len(winners) == 1
expected = bytes(winners) * 8193
with open("same", "rb") as f:
    assert f.read() == expected
    with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY) as private:
        private[0] ^= 1
        assert os.pread(f.fileno(), len(expected), 0) == expected
    with open("/dev/null", "wb") as sink:
        assert os.sendfile(sink.fileno(), f.fileno(), 0, len(expected)) == len(expected)
print("PASS competing publishers, private copy-on-write and sendfile")

# Keep only a child process's mapping. Use pipes so the parent's reclaim
# happens strictly after the child has closed its descriptor.
reader = os.open("same", os.O_RDONLY)
view = mmap.mmap(reader, 0, prot=mmap.PROT_READ, trackfd=False)
os.close(reader)
r, w = os.pipe()
pid = os.fork()
if not pid:
    os.close(w)
    ok = os.read(r, 1) == b"x" and view[:] == expected
    os._exit(0 if ok else 1)
os.close(r)
view.close()
try:
    reclaim()
    assert os.listdir() == ["same"]
finally:
    os.write(w, b"x")
    os.close(w)
    _, status = os.waitpid(pid, 0)
assert status == 0
reclaim()
assert not os.listdir()
print("PASS inherited mapping stays pinned until child exit")

# Publication must serialize with an already-open writer and with new VMAs.
# Keep a successful mapping alive until both racing operations have completed.
def attempt_map(fd, barrier):
    barrier.wait(timeout=10)
    try:
        return mmap.mmap(fd, mmap.PAGESIZE)
    except PermissionError as exc:
        assert exc.errno == errno.EPERM
        return None


def attempt_write(fd, barrier):
    barrier.wait(timeout=10)
    try:
        assert os.pwrite(fd, b"z" * mmap.PAGESIZE, 0) == mmap.PAGESIZE
        return True
    except PermissionError as exc:
        assert exc.errno == errno.EPERM
        return False


with ThreadPoolExecutor(max_workers=2) as pool:
    for n in range(256):
        fd = build()
        os.ftruncate(fd, mmap.PAGESIZE)
        gate = threading.Barrier(3)
        mapping = pool.submit(attempt_map, fd, gate)
        write = pool.submit(attempt_write, fd, gate)
        gate.wait(timeout=10)
        name = f"publish-{n}"
        try:
            publish(fd, name)
            published = True
        except OSError as exc:
            assert exc.errno == errno.EBUSY
            published = False
        writable = mapping.result()
        assert published == (writable is None)
        expected = (b"z" if write.result() else b"\0") * mmap.PAGESIZE
        if writable is not None:
            assert not os.path.exists(name)
            writable.close()
            publish(fd, name)
        assert os.pread(fd, mmap.PAGESIZE, 0) == expected
        expect(errno.EPERM, os.pwrite, fd, b"x", 0)
        os.close(fd)
reclaim()
assert not os.listdir()
print("PASS 256 races between writable mmap, pwrite and publication")


# Race path lookup and pin acquisition against repeated scans. Readers that
# have already opened a file must always see a complete payload.
def race(start, offset):
    hits = misses = 0
    start.wait()
    for n in range(512):
        try:
            fd = os.open(f"race-{(n + offset) % 64}", os.O_RDONLY)
        except FileNotFoundError:
            misses += 1
            continue
        try:
            assert os.pread(fd, 4096, 0) == payload[:4096]
            hits += 1
        finally:
            os.close(fd)
    return hits, misses


for i in range(64):
    fd = build()
    assert os.write(fd, payload[:4096]) == 4096
    publish(fd, f"race-{i}")
    os.close(fd)
start = threading.Barrier(5)
with ThreadPoolExecutor(max_workers=4) as pool:
    pending = [pool.submit(race, start, i * 13) for i in range(4)]
    start.wait()
    for _ in range(3):
        reclaim()
    results = [job.result() for job in pending]
reclaim()
assert not os.listdir()
print("PASS concurrent open/reclaim", sum(h for h, m in results), "hits,",
      sum(m for h, m in results), "misses")


# Exercise normal VM reclaim separately from forced shrinker scans. Bound the
# anonymous working set and leave the rest of the space to reclaimable objects.
if os.environ.get("PRESSURE") == "1":
    with open("/proc/meminfo") as info:
        total_kib = int(info.readline().split()[1])
    assert 2 * 1024**2 < total_kib < 4 * 1024**2, "expected the 3 GiB guest"
    # Start from a cold disk cache. Extracted kernel packages can otherwise
    # trigger reclaim during setup, before the oldest file can be reopened.
    os.sync()
    with open("/proc/sys/vm/drop_caches", "w") as drop:
        drop.write("1\n")
    # Interleave cache ages across subtrees to check the mount-wide LRU.
    buckets = ["left/objects", "right/objects"]
    for bucket in buckets:
        os.makedirs(bucket)
    pinned = build()
    os.write(pinned, payload)
    publish(pinned, "left/objects/pinned")
    for i in range(768):
        fd = build()
        assert os.write(fd, payload * 2) == 2 * len(payload)
        publish(fd, f"{buckets[i % 2]}/idle-{i}")
        os.close(fd)
    # Touch the oldest name and move it behind all the other idle files.
    if not os.path.exists("left/objects/idle-0"):
        info = {line.split(":")[0]: int(line.split()[1]) // 1024
                for line in open("/proc/meminfo")}
        print("FILL EVICTED idle-0; meminfo MiB:", {k: info[k] for k in (
            "MemTotal", "MemFree", "MemAvailable", "Cached", "Unevictable",
            "AnonPages", "Slab", "SUnreclaim", "KReclaimable", "Percpu",
            "VmallocUsed", "PageTables")}, "stats:", stats(), flush=True)
    os.close(os.open("left/objects/idle-0", os.O_RDONLY))
    before = stats()
    assert before["idle_files"] == 768 and before["pinned_files"] == 1
    chunks = []
    for i in range(total_kib * 3 // (5 * 16384)):
        chunks.append(bytearray(16 * 1024**2))
        if stats()["files"] < 769:
            break
    chunks.clear()
    after = stats()
    assert after["evictions"] > before["evictions"] and after["scans"] > before["scans"]
    assert after["pinned_bytes"] == len(payload)
    assert after["dirs"] == 4
    names = {name for bucket in buckets for name in os.listdir(bucket)}
    assert "pinned" in names and len(names) < 769, len(names)
    if len(names) > 1:
        assert "idle-0" in names and "idle-1" not in names
    assert os.pread(pinned, len(payload), 0) == payload
    os.close(pinned)
    print(f"PASS memory pressure evicted {769 - len(names)} / 768 idle objects")
    # Reclaim deliberately leaves the hierarchy for the application.
    reclaim()
    for bucket in buckets:
        os.removedirs(bucket)
    assert stats()["dirs"] == 0 and not os.listdir()
