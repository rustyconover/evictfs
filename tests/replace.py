"""Refresh one key on a four-page, eight-file mount with both publication modes."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import mmap
import os
import sys
import threading

from common import build, expect, libc, publish, reclaim, stats

os.chdir(sys.argv[1])
staging = len(sys.argv) > 2
mode = sys.argv[2] if staging else "O_TMPFILE"
page = mmap.PAGESIZE
os.mkdir("objects")
os.mkdir("incoming")
src = "objects/next.tmp" if staging else "incoming/next.tmp"
key = "objects/key"


def new_version():
    if staging:
        return os.open(src, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    return build()


def prepare(data):
    fd = new_version()
    try:
        assert os.write(fd, data) == len(data)
        if not staging:
            publish(fd, src)
    except BaseException:
        os.close(fd)
        raise
    return fd


def replace(data):
    fd = prepare(data)
    try:
        os.replace(src, key)
    finally:
        os.close(fd)


def capacity(versions):
    fs = os.statvfs(".")
    assert (fs.f_bfree, fs.f_ffree) == (4 - versions, 8 - versions), fs


# Keep every generation alive until a refresh cannot fit. Only the newest
# version has a name. Every earlier mapping still owns its page and slot.
capacity(0)
before = stats()
views = []
for n in range(4):
    fd = prepare(bytes([n]) * page)
    if n:
        assert libc.renameat2(-100, src.encode(), -100, key.encode(), 1) == -1
        assert ctypes.get_errno() == errno.EEXIST  # RENAME_NOREPLACE
        assert os.stat(key).st_ino != os.fstat(fd).st_ino
    reclaim()
    os.replace(src, key)
    assert os.stat(key).st_ino == os.fstat(fd).st_ino
    expect(errno.EPERM, os.write, fd, b"x")
    os.close(fd)
    with open(key, "rb") as reader:
        views.append(mmap.mmap(reader.fileno(), page, access=mmap.ACCESS_READ, trackfd=False))
    capacity(n + 1)

fd = new_version()
expect(errno.ENOSPC, os.write, fd, b"x")
if staging:
    expect(errno.ENOSPC, os.replace, src, key)
    os.unlink(src)
else:
    expect(errno.ENOSPC, publish, fd, src)
expect(errno.ENOSPC, os.close, fd)
reclaim()
with open(key, "rb") as reader:
    assert reader.read() == bytes([3]) * page
capacity(4)
views[1].close()
capacity(3)
replace(b"fresh")
with open(key, "rb") as reader:
    assert reader.read() == b"fresh"
    reclaim()
    capacity(4)
    for n in (0, 2, 3):
        assert views[n][:] == bytes([n]) * page
        views[n].close()
    capacity(1)
    snapshot = stats()
    assert snapshot["files"] == 1 and snapshot["bytes"] == 5, snapshot
    assert snapshot["replacements"] - before["replacements"] == 4, snapshot
    assert snapshot["evictions"] == before["evictions"], snapshot
reclaim()
capacity(0)
print(f"PASS {mode} mapped generations, quota failure, retry and reclaim")

# Start with an idle source and victim. Moving a sealed name must leave
# just one idle object, with the source's size and identity.
replace(b"old")
fd = prepare(bytes(page))
os.close(fd)
os.replace(src, key)
assert not os.path.exists(src)
assert stats()["idle_bytes"] == page
capacity(1)
before = stats()
gate = threading.Barrier(3, timeout=10)


def read_versions():
    gate.wait()
    for _ in range(500):
        with open(key, "rb") as reader:
            data = reader.read()
            assert len(data) == page and data == data[:1] * page
        assert os.listdir("objects") == ["key"]


with ThreadPoolExecutor(max_workers=2) as pool:
    readers = [pool.submit(read_versions) for _ in range(2)]
    gate.wait()
    for n in range(1, 201):
        replace(bytes([n]) * page)
    for reader in readers:
        reader.result()
after = stats()
assert after["replacements"] - before["replacements"] == 200, after
assert after["evictions"] == before["evictions"], after
assert after["files"] == after["idle_files"] == 1, after
capacity(1)
reclaim()
capacity(0)
os.rmdir("incoming")
os.rmdir("objects")
print(f"PASS {mode} 200 atomic replacements and 1,000 concurrent reads and listings")
