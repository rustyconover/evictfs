"""Exercise the optional named-file protocol on a four-page staging mount."""
from concurrent.futures import ThreadPoolExecutor
import errno
import mmap
import os
import signal
import sys
import threading

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])
page = mmap.PAGESIZE
key = "user.cache-key"


def capacity(pages, files):
    fs = os.statvfs(".")
    assert (fs.f_bavail, fs.f_ffree) == (pages, files), fs


def stage(name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    assert os.write(fd, data) == len(data)
    os.fsync(fd)
    os.close(fd)


expect(errno.EACCES, os.open, "final", os.O_CREAT | os.O_WRONLY)
fd = build()
expect(errno.EPERM, publish, fd, "reserved.tmp")
os.close(fd)
fd = os.open("one.tmp", os.O_CREAT | os.O_RDWR, 0o600)
assert os.write(fd, b"a" * page) == page
assert os.listdir() == []
expect(errno.ENOENT, os.open, "one.tmp", os.O_RDONLY)
expect(errno.ENOENT, os.open, "one.tmp", os.O_WRONLY)
expect(errno.ENOENT, os.open, "final", os.O_RDONLY)
expect(errno.EPERM, os.rename, "one.tmp", "two.tmp")
with mmap.mmap(fd, page, trackfd=False) as view:
    expect(errno.EBUSY, os.rename, "one.tmp", "final")
    assert not os.listdir()
os.close(fd)
reclaim()
capacity(3, 7)
os.setxattr("one.tmp", key, b"first", os.XATTR_CREATE)
expect(errno.EEXIST, os.setxattr, "one.tmp", key, b"duplicate", os.XATTR_CREATE)
os.setxattr("one.tmp", key, b"v1", os.XATTR_REPLACE)
os.setxattr("one.tmp", "user.other", b"")
assert os.getxattr("one.tmp", "user.other") == b""
os.removexattr("one.tmp", "user.other")
expect(errno.E2BIG, os.setxattr, "one.tmp", key, bytes(16384))
os.rename("one.tmp", "final")
assert os.listdir() == ["final"]
assert os.getxattr("final", key) == b"v1"
assert key in os.listxattr("final")
expect(errno.EPERM, os.setxattr, "final", key, b"bad")
expect(errno.EPERM, os.rename, "final", "elsewhere")
expect(errno.EPERM, os.open, "final", os.O_WRONLY)
os.utime("final")
old = os.open("final", os.O_RDONLY)
assert stats()["pinned_files"] == 1
print("PASS hidden construction, close before rename, metadata and immutable publication")

fd = os.open("two.tmp", os.O_CREAT | os.O_WRONLY, 0o600)
expect(errno.ENOSPC, os.write, fd, bytes(4 * page))
expect(errno.ENOSPC, os.close, fd)
expect(errno.ENOSPC, os.replace, "two.tmp", "final")
assert os.getxattr("final", key) == b"v1"
os.unlink("two.tmp")
fd = os.open("two.tmp", os.O_CREAT | os.O_WRONLY | os.O_DIRECT, 0o600)
assert os.write(fd, b"new") == 3
os.replace("two.tmp", "final")
expect(errno.EPERM, os.write, fd, b"mutable")
os.close(fd)
new = os.open("final", os.O_RDONLY | os.O_DIRECT)
assert stats()["bytes"] == 3
assert stats()["files"] == 1
capacity(2, 6)
os.unlink("final")
assert stats()["files"] == 0
reclaim()
assert not os.listdir()
assert os.read(old, page) == b"a" * page
assert os.getxattr(old, key) == b"v1"
assert os.read(new, page) == b"new"
os.close(new)
os.close(old)
capacity(4, 8)
print("PASS failed replacement, O_DIRECT, pinned old and unlinked new versions")

pid = os.fork()
if not pid:
    stage("dead.tmp", b"incomplete")
    os.kill(os.getpid(), signal.SIGKILL)
_, status = os.waitpid(pid, 0)
assert os.waitstatus_to_exitcode(status) == -signal.SIGKILL
expect(errno.EPERM, os.rename, "dead.tmp", "final")
assert not os.listdir()
reclaim()
capacity(4, 8)
print("PASS abandoned stage cannot be published by another process and is reclaimed")

# Replacement with no eviction must never present a gap or mixed object.
stage("swap.tmp", bytes(page))
os.replace("swap.tmp", "key")
gate = threading.Barrier(3, timeout=10)


def read_versions():
    gate.wait()
    for _ in range(500):
        with open("key", "rb") as reader:
            data = reader.read()
            assert len(data) == page and data == data[:1] * page
        assert os.listdir() == ["key"]


with ThreadPoolExecutor(max_workers=2) as pool:
    readers = [pool.submit(read_versions) for _ in range(2)]
    gate.wait()
    for n in range(200):
        stage("swap.tmp", bytes([n]) * page)
        os.replace("swap.tmp", "key")
    for reader in readers:
        reader.result()
reclaim()
capacity(4, 8)
print("PASS 200 atomic replacements and 1,000 concurrent reads and listings")
