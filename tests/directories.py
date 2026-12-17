"""Nested cache objects and a mount-wide limit of four non-root directories."""
from concurrent.futures import ThreadPoolExecutor
import errno
import mmap
import os
import sys
import threading

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])
page = mmap.PAGESIZE
os.makedirs("a/b/c")
os.mkdir("x")
assert os.stat(".").st_nlink == 4
assert os.stat("a/b").st_nlink == 3
assert stats()["dirs"] == 4
expect(errno.ENOSPC, os.mkdir, "x/extra")
expect(errno.ENOTEMPTY, os.rmdir, "a")
expect(errno.EEXIST, os.mkdir, "x")

# A builder can live in one directory and be linked in another.
first = os.open("a/b", os.O_TMPFILE | os.O_RDWR, 0o600)
assert os.write(first, b"a" * page) == page
publish(first, "a/b/c/data")
expect(errno.EMLINK, os.link, "a/b/c/data", "x/link")
expect(errno.ENOTEMPTY, os.rmdir, "a/b/c")
reader = os.open("a/b/c/data", os.O_RDONLY)
os.close(first)
view = mmap.mmap(reader, page, access=mmap.ACCESS_READ, trackfd=False)
os.close(reader)
other = build()
assert os.write(other, b"x" * (3 * page)) == 3 * page
publish(other, "x/data")
os.close(other)
assert os.statvfs("a/b/c").f_bfree == os.statvfs("x").f_bfree == 0
assert stats()["files"] == 2 and stats()["pinned_files"] == 1
reclaim()
assert os.listdir("x") == [] and os.listdir("a/b/c") == ["data"]
assert view[:] == b"a" * page
assert stats()["dirs"] == 4 and stats()["evictions"] >= 1
view.close()
reclaim()
assert not os.listdir("a/b/c")
assert os.statvfs("x").f_bfree == 4 and stats()["files"] == 0
assert stats()["dirs"] == 4

# Even a removed directory consumes its metadata quota until the last close.
handle = os.open("x", os.O_DIRECTORY)
os.rmdir("x")
expect(errno.ENOSPC, os.mkdir, "other")
os.close(handle)
assert stats()["dirs"] == 3
os.mkdir("other")
os.rmdir("other")
os.removedirs("a/b/c")
assert os.stat(".").st_nlink == 2
assert stats()["dirs"] == 0
print("PASS nested publication, shared quota, directory lifetime and mapped pins")

# Different parents have different inode locks. The mount must still enforce
# exactly two more reservations, even when both sibling trees grow at once.
os.mkdir("left")
os.mkdir("right")
gate = threading.Barrier(8, timeout=10)


def compete(i):
    path = ("left" if i % 2 else "right") + f"/{i}"
    gate.wait()
    try:
        os.mkdir(path)
    except OSError as exc:
        assert exc.errno == errno.ENOSPC
        return None
    return path


with ThreadPoolExecutor(max_workers=8) as pool:
    for _ in range(32):
        created = [p for p in pool.map(compete, range(8)) if p]
        assert len(created) == 2 and stats()["dirs"] == 4
        for child in created:
            os.rmdir(child)
os.rmdir("left")
os.rmdir("right")
assert stats()["dirs"] == 0
print("PASS 32 concurrent mkdir quota races across sibling directories")


# Directory rename must retain descendant dentries on the global LRU.
os.makedirs("source/leaf")
os.mkdir("dest")
os.mkdir("dest/empty")
fd = build()
assert os.write(fd, b"held") == 4
publish(fd, "source/leaf/held")
idle = build()
publish(idle, "source/leaf/idle")
os.close(idle)
expect(errno.EINVAL, os.rename, "source", "source/leaf/cycle")
expect(errno.ENOTEMPTY, os.rename, "dest/empty", "source/leaf")
os.rename("source/leaf", "dest/empty")
assert stats()["dirs"] == 3
assert os.stat("source").st_nlink == 2 and os.stat("dest").st_nlink == 3
os.rename("dest", "source/moved")
assert os.stat(".").st_nlink == 3 and os.stat("source").st_nlink == 3
reclaim()
assert os.listdir("source/moved/empty") == ["held"]
assert os.stat("source/moved/empty/held").st_ino == os.fstat(fd).st_ino
os.close(fd)
reclaim()
os.removedirs("source/moved/empty")
assert stats()["dirs"] == 0
print("PASS subtree rename, cycle rejection, empty directory replacement and eviction")
