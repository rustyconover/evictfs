"""Read pins that outlive eviction, and very large or sparse objects.

Usage: edges.py MOUNT   (unlimited mount, test VM only)
"""
import errno
import fcntl
import hashlib
import mmap
import os
from pathlib import Path
import sys
import tempfile
import time

from common import build, expect, publish, reclaim, stats

import ctypes
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                      ctypes.c_int, ctypes.c_long]
libc.vmsplice.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint]
libc.vmsplice.restype = ctypes.c_ssize_t


class iovec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("len", ctypes.c_size_t)]

os.chdir(sys.argv[1])
mib = 1 << 20
gib = 1 << 30
page = mmap.PAGESIZE
F_SETPIPE_SZ = 1031


def fill(name, data):
    fd = build()
    assert os.write(fd, data) == len(data)
    publish(fd, name)
    os.close(fd)


def counters(path):
    return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}


# Pipes take folio references through splice and vmsplice. Those outlive the
# file, its eviction and the quota, but the referenced data must not change.
data = os.urandom(mib)
fill("spliced", data)
pipes = []
for how in ("splice", "vmsplice"):
    r, w = os.pipe()
    fcntl.fcntl(w, F_SETPIPE_SZ, mib)
    fd = os.open("spliced", os.O_RDONLY)
    if how == "splice":
        assert os.splice(fd, w, mib) == mib
    else:
        # A read-only shared mapping, gifted to the pipe by address.
        addr = libc.mmap(None, mib, 1, 1, fd, 0)  # PROT_READ, MAP_SHARED
        assert addr not in (None, ctypes.c_void_p(-1).value), ctypes.get_errno()
        iov = iovec(addr, mib)
        assert libc.vmsplice(w, ctypes.byref(iov), 1, 0) == mib, ctypes.get_errno()
        assert libc.munmap(ctypes.c_void_p(addr), mib) == 0
    os.close(fd)
    pipes.append((how, r, w))
reclaim()
st = stats()
assert not os.path.exists("spliced") and st["files"] == 0, st
for how, r, w in pipes:
    got = b""
    while len(got) < mib:
        got += os.read(r, mib - len(got))
    assert got == data, how
    os.close(r)
    os.close(w)
print("PASS splice and vmsplice references keep evicted data intact after quota release")

# Logical sizes above 4 GiB use 64-bit offsets in reads, mappings and stats.
fd = build()
os.ftruncate(fd, 5 * gib)
marker = b"Z" * page
offset = 4 * gib + gib // 2
assert os.pwrite(fd, marker, offset) == page
publish(fd, "sparse")
os.close(fd)
fd = os.open("sparse", os.O_RDONLY)
assert os.fstat(fd).st_size == 5 * gib
assert os.pread(fd, page, offset) == marker
assert os.pread(fd, page, offset - page) == bytes(page)
view = mmap.mmap(fd, page, access=mmap.ACCESS_READ, offset=offset)
assert view[:] == marker
view.close()
os.close(fd)
st = stats()
assert st["bytes"] == 5 * gib, st
reclaim()
assert stats()["files"] == 0
print("PASS 5 GiB sparse object, 64-bit offsets, mapping beyond 4 GiB and logical accounting")

# MAX_LFS_FILESIZE is the largest logical length. Unlimited mounts accept
# it without memory. The VFS rejects I/O that would cross it.
top = (1 << 63) - 1
fd = build()
os.ftruncate(fd, top)
assert os.pread(fd, page, top - page) == bytes(page)
expect(errno.EINVAL, os.pwrite, fd, b"xy", top - 1)
publish(fd, "maximum")
os.close(fd)
assert stats()["bytes"] == top
reclaim()
assert stats()["files"] == 0
print("PASS MAX_LFS_FILESIZE sparse object publishes, reads zeros and rejects overflowing writes")

# A 1 GiB object: publish, verify through a mapping, evict and time it.
size = gib
chunk = os.urandom(8 * mib)
digest = hashlib.sha256()
fd = build()
for _ in range(size // len(chunk)):
    assert os.write(fd, chunk) == len(chunk)
    digest.update(chunk)
publish(fd, "large")
os.close(fd)
fd = os.open("large", os.O_RDONLY)
view = mmap.mmap(fd, size, access=mmap.ACCESS_READ)
check = hashlib.sha256()
for start in range(0, size, 64 * mib):
    check.update(view[start:start + 64 * mib])
assert check.digest() == digest.digest()
view.close()
os.close(fd)
began = time.monotonic()
reclaim()
elapsed = time.monotonic() - began
st = stats()
assert st["files"] == 0 and st["evicted_bytes"] >= size, st
print(f"PASS 1 GiB object verified through mmap and evicted in {elapsed:.2f}s")

# Memory-cgroup reclaim must find one large idle object, even though the
# shrinker reports object counts rather than pages.
group = Path(tempfile.mkdtemp(prefix="evictfs-edge-", dir="/sys/fs/cgroup"))
try:
    (group / "memory.max").write_text(str(640 * mib))
    pid = os.fork()
    if not pid:
        try:
            (group / "cgroup.procs").write_text(str(os.getpid()))
            # Write in small chunks so only page cache competes with the hog.
            fd = build()
            block = b"q" * (8 * mib)
            for _ in range(64):
                assert os.write(fd, block) == len(block)
            publish(fd, "big")
            os.close(fd)
            del block
            before = stats()["evictions"]
            hog = bytearray(384 * mib)
            for i in range(0, len(hog), page):
                hog[i] = 1
            assert stats()["evictions"] == before + 1 and not os.path.exists("big")
            os._exit(0)
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    ev = counters(group / "memory.events")
    assert status == 0 and not (ev["oom"] or ev["oom_kill"]), (status, ev)
finally:
    group.rmdir()
print("PASS cgroup reclaim evicts a single 512 MiB idle object for a 384 MiB allocation", ev)
reclaim()
assert stats()["files"] == 0
