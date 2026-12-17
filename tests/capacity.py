"""Run on a fresh four-page, eight-file mount, with and without staging."""
import errno
import mmap
import os
import sys

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])
page = mmap.PAGESIZE


def fill(name, pages=1):
    fd = build()
    data = b"x" * (pages * page)
    assert os.write(fd, data) == len(data)
    publish(fd, name)
    os.close(fd)


def reset():
    reclaim()
    fs = os.statvfs(".")
    assert (fs.f_bfree, fs.f_ffree) == (4, 8), fs


os.mkdir("a")
os.mkdir("b")
start = stats()
for i in range(4):
    fill(f"a/{i}")
assert stats()["idle_files"] == 4
# Refresh the oldest object and force a two-victim eviction across parents.
os.close(os.open("a/0", os.O_RDONLY))
fill("b/new", 2)
assert sorted(os.listdir("a")) == ["0", "3"]
assert os.statvfs(".").f_bfree == 0
assert stats()["evictions"] == start["evictions"] + 2
assert stats()["quota_evictions"] == start["quota_evictions"] + 2
assert stats()["scans"] == start["scans"]
reset()
print("PASS quota reclaim follows last close across directories without VM scans")

# Empty entries cost file slots, but cannot satisfy a page reservation.
fill("empty", 0)
fill("a/idle", 2)
fill("b/held", 2)
reader = os.open("b/held", os.O_RDONLY)
view = mmap.mmap(reader, 2 * page, access=mmap.ACCESS_READ, trackfd=False)
os.close(reader)
for pages in (5, 3):
    fd = build()
    expect(errno.ENOSPC, os.ftruncate, fd, pages * page)
    expect(errno.ENOSPC, os.close, fd)
    assert os.path.exists("a/idle")
fd = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_APPEND, 0o600)
os.ftruncate(fd, page)
assert os.write(fd, b"z") == 1
assert os.path.exists("empty") and not os.path.exists("a/idle")
expect(errno.ENOSPC, os.write, fd, bytes(page))
expect(errno.ENOSPC, publish, fd, "bad")
expect(errno.ENOSPC, os.close, fd)
assert view[:] == b"x" * (2 * page) and os.path.exists("b/held")
view.close()
assert stats()["quota_failures"] == start["quota_failures"] + 3
reset()
print("PASS oversized and pinned requests preserve idle data, mmap and sticky errors")

for i in range(8):
    fill(f"a/{i}", 0)
handle = os.open("a/0", os.O_PATH)
fill("b/next", 0)
assert os.path.exists("a/0") and not os.path.exists("a/1")
assert os.statvfs(".").f_ffree == 0
os.close(handle)
reset()
print("PASS max_files reuses idle slots and skips O_PATH")

if len(sys.argv) > 2:
    for i in range(8):
        fill(f"a/{i}", 0)
    for parent in ("a", "b"):
        name = f"{parent}/fill.tmp"
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        os.rename(name, f"{parent}/new")
    assert sorted(os.listdir("a")) == list("234567") + ["new"]
    reset()

    # A closed stage remains private while the writer is alive.
    def stage(name, length):
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.ftruncate(fd, length)
        os.close(fd)

    stage("a/live.tmp", page)
    pid = os.fork()
    if not pid:
        stage("b/dead.tmp", 3 * page)
        os._exit(0)
    assert os.waitpid(pid, 0)[1] == 0
    before = stats()["reaped"]
    fill("other", 3)
    assert stats()["reaped"] == before + 1
    assert not os.path.exists("b/dead.tmp")
    os.rename("a/live.tmp", "a/live")
    assert os.stat("a/live").st_size == page
    reset()
    print("PASS named creation reclaims same and other parents, protects live stages")
os.rmdir("a")
os.rmdir("b")
