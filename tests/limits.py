"""Check a four-page, eight-object mount. Run via tests/run.sh."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import mmap
import os
import resource
import signal
import sys
import threading

from common import build, expect, libc, publish, reclaim, stats

os.chdir(sys.argv[1])
page = mmap.PAGESIZE


def capacity(pages, files):
    fs = os.statvfs(".")
    assert (fs.f_blocks, fs.f_files, fs.f_bsize) == (4, 8, page)
    assert (fs.f_bavail, fs.f_bfree, fs.f_ffree) == (pages, pages, files), fs


def failed_close(fd, error=errno.ENOSPC):
    expect(error, os.close, fd)
    # A close error still consumes the descriptor. Never retry close.
    expect(errno.EBADF, os.fstat, fd)


def reject(fd, error=errno.ENOSPC):
    expect(error, os.fsync, fd)
    expect(error, os.fdatasync, fd)
    expect(error, os.write, fd, b"retry")
    expect(error, os.ftruncate, fd, 0)
    expect(error, publish, fd, "incomplete")
    expect(errno.ENOENT, os.open, "incomplete", os.O_RDONLY)
    assert "incomplete" not in os.listdir()


# Fork before opening the builder. The supervisor never has a descriptor
# it could mistakenly publish after the worker dies.
def fill_in_worker(interrupt):
    pid = os.fork()
    if not pid:
        fd = build()
        os.ftruncate(fd, 2 * page)
        with mmap.mmap(fd, 2 * page, trackfd=False) as view:
            view[:page] = b"a" * page
            capacity(2, 7)
            if interrupt:
                os.kill(os.getpid(), signal.SIGKILL)
            view[page:] = b"b" * page
            view.flush()
        os.fsync(fd)
        publish(fd, "worker")
        os.close(fd)
        os._exit(0)

    _, status = os.waitpid(pid, 0)
    if interrupt:
        assert os.waitstatus_to_exitcode(status) == -signal.SIGKILL
        expect(errno.ENOENT, os.open, "worker", os.O_RDONLY)
        assert not os.listdir()
    else:
        assert status == 0, status
        with open("worker", "rb") as reader:
            assert reader.read() == b"a" * page + b"b" * page
        reclaim()
    capacity(4, 8)


capacity(4, 8)
fill_in_worker(interrupt=True)
fill_in_worker(interrupt=False)
print("PASS killed sole writer leaves no name or quota charge, fresh worker publishes")

capacity(4, 8)
fd = build()
capacity(4, 7)
assert libc.write(fd, ctypes.c_void_p(), page) == -1 and ctypes.get_errno() == errno.EFAULT
capacity(4, 7)
# A rejected user buffer with no progress is not a storage failure.
os.fsync(fd)
assert os.write(fd, b"ok") == 2
os.close(fd)
capacity(4, 8)

fd = build()
expect(errno.ENOSPC, os.pwrite, fd, b"x", page * 4)
capacity(4, 7)
reject(fd)
failed_close(fd)
fd = build()
expect(errno.ENOSPC, os.ftruncate, fd, page * 4 + 1)
reject(fd)
failed_close(fd)
assert stats()["files"] == 0
capacity(4, 8)

fd = build()
assert os.pwrite(fd, b"x", page) == 1
capacity(2, 7)
os.ftruncate(fd, 1)
capacity(3, 7)
os.ftruncate(fd, page * 4)
with mmap.mmap(fd, page * 4) as view:
    view[:] = b"y" * (page * 4)
capacity(0, 7)
publish(fd, "held")
other = build()
expect(errno.ENOSPC, os.write, other, b"z")
reclaim()
assert os.pread(fd, page * 4, 0) == b"y" * (page * 4)
capacity(0, 6)
os.close(fd)
reclaim()
capacity(4, 7)
# Capacity returned, but no retry can repair this object.
reject(other)
failed_close(other)
other = build()
assert os.write(other, b"z") == 1
publish(other, "incomplete")
os.close(other)
reclaim()
capacity(4, 8)
print("PASS sparse reservations, fault rollback, shrink, pinned data and reuse")

for _ in range(32):
    gate = threading.Barrier(16, timeout=10)

    def compete(_):
        gate.wait()
        try:
            f = build()
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
            return None
        try:
            assert os.write(f, b"x") == 1
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
        return f

    with ThreadPoolExecutor(max_workers=16) as pool:
        fds = [f for f in pool.map(compete, range(16)) if f is not None]
    assert len(fds) == 8 and sum(os.fstat(f).st_size for f in fds) == 4
    capacity(0, 0)
    for f in fds:
        if os.fstat(f).st_size:
            os.close(f)
        else:
            failed_close(f)
    capacity(4, 8)
print("PASS 32 concurrent file and byte limit races")

# Append must reserve against EOF even when the caller has sought elsewhere.
fd = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_APPEND, 0o600)
assert os.write(fd, b"a" * (4 * page - 1)) == 4 * page - 1
os.lseek(fd, 0, os.SEEK_SET)
duplicate = os.dup(fd)
independent = os.open(f"/proc/self/fd/{fd}", os.O_RDWR | os.O_APPEND)
expect(errno.ENOSPC, os.writev, fd, [b"b", b"c"])
assert os.lseek(fd, 0, os.SEEK_CUR) == 0
assert os.fstat(fd).st_size == 4 * page - 1
# Try to publish via another open description before checking any errors.
expect(errno.ENOSPC, publish, independent, "incomplete")
failed_close(fd)
reject(duplicate)
failed_close(duplicate)
reject(independent)
capacity(0, 7)
failed_close(independent)
capacity(4, 8)
print("PASS sticky ENOSPC across duplicates, independent opens and final close")

fd = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_APPEND, 0o600)
assert os.write(fd, b"a" * (4 * page - 1)) == 4 * page - 1
os.lseek(fd, 0, os.SEEK_SET)
assert os.write(fd, b"b") == 1
assert os.pread(fd, 4 * page, 0) == b"a" * (4 * page - 1) + b"b"
os.ftruncate(fd, 2)
assert os.write(fd, b"c") == 1
assert os.pread(fd, 4, 0) == b"aac"
publish(fd, "appended")
expect(errno.EPERM, os.write, fd, b"d")
expect(errno.EPERM, os.open, "appended", os.O_WRONLY | os.O_APPEND)
os.fsync(fd)
os.fdatasync(fd)
os.close(fd)
reclaim()
capacity(4, 8)
print("PASS append after seek and truncate, ENOSPC without partial writes, immutable publish")

# A user-copy fault after some bytes succeeded should release unused pages.
class Iovec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("length", ctypes.c_size_t)]


fd = build()
buf = ctypes.create_string_buffer(b"h" * page)
iov = (Iovec * 2)(Iovec(ctypes.addressof(buf), page), Iovec(None, page * 2))
assert libc.writev(fd, iov, 2) == page
assert os.fstat(fd).st_size == page
capacity(3, 7)
assert os.pread(fd, page, 0) == b"h" * page
reject(fd, errno.EIO)
failed_close(fd, errno.EIO)
capacity(4, 8)
print("PASS partial writev preserves byte count, reports EIO and releases quota")

# Force a terminal fault on a whole page beyond EOF. Use a child so the
# parent can inspect the same builder after the child receives SIGBUS.
def fault_after_shrink(flags, store, prior_error=None):
    fd = build()
    os.ftruncate(fd, 2 * page)
    with mmap.mmap(fd, 2 * page, flags=flags, trackfd=False) as view:
        os.ftruncate(fd, page)
        if prior_error:
            expect(prior_error, os.pwrite, fd, b"x", 4 * page)
        pid = os.fork()
        if pid == 0:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            signal.signal(signal.SIGBUS, signal.SIG_DFL)
            if store:
                view[page] = 1
            else:
                _ = view[page]
            os._exit(1)
        _, status = os.waitpid(pid, 0)
        assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGBUS, status
        if flags == mmap.MAP_SHARED and store:
            expect(prior_error or errno.EIO, view.flush)
        else:
            view.flush()
    if flags == mmap.MAP_SHARED and store:
        reject(fd, prior_error or errno.EIO)
        failed_close(fd, prior_error or errno.EIO)
    else:
        assert os.write(fd, b"ok") == 2
        os.fsync(fd)
        publish(fd, "healthy")
        os.close(fd)
        reclaim()
    capacity(4, 8)


fault_after_shrink(mmap.MAP_SHARED, True)
fault_after_shrink(mmap.MAP_SHARED, True, errno.ENOSPC)
fault_after_shrink(mmap.MAP_SHARED, False)
fault_after_shrink(mmap.MAP_PRIVATE, True)
print("PASS shared write SIGBUS, first error preserved, reads and private faults isolated")

# A live mapping keeps the failed builder's pages charged after close.
fd = build()
os.ftruncate(fd, page)
with mmap.mmap(fd, page, trackfd=False) as view:
    view[:2] = b"ok"
    expect(errno.ENOSPC, os.pwrite, fd, b"x", page * 4)
    expect(errno.ENOSPC, publish, fd, "incomplete")
    failed_close(fd)
    capacity(3, 7)
    assert view[:2] == b"ok"
capacity(4, 8)
print("PASS failed close with a live mapping releases quota on munmap")


def race(gate, func, *args):
    gate.wait(timeout=10)
    try:
        return func(*args)
    except OSError as exc:
        return -exc.errno


# Whichever operation gets the inode lock first determines both results.
published = 0
with ThreadPoolExecutor(max_workers=2) as pool:
    for n in range(64):
        fd = build()
        assert os.write(fd, b"ok") == 2
        gate = threading.Barrier(2)
        # Alternate the submission order to exercise both outcomes.
        if n % 2:
            writer = pool.submit(race, gate, os.pwrite, fd, b"x", 4 * page)
            linker = pool.submit(race, gate, publish, fd, "racing")
        else:
            linker = pool.submit(race, gate, publish, fd, "racing")
            writer = pool.submit(race, gate, os.pwrite, fd, b"x", 4 * page)
        write, link = writer.result(), linker.result()
        if link is None:
            assert write == -errno.EPERM
            with open("racing", "rb") as reader:
                assert reader.read() == b"ok"
            os.fsync(fd)
            os.close(fd)
            reclaim()
            published += 1
        else:
            assert link == write == -errno.ENOSPC
            expect(errno.ENOENT, os.open, "racing", os.O_RDONLY)
            assert "racing" not in os.listdir()
            failed_close(fd)
        capacity(4, 8)
print(f"PASS 64 publication races, {published} published first, {64 - published} failed first")
