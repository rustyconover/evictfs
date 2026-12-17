"""Keep mappings alive across lazy unmount, then let module unload check teardown."""
import errno
import fcntl
import mmap
import os
import sys

from common import build, expect, libc, publish, reclaim

mount = sys.argv[1]
os.chdir(mount)
fd = build()
data = b"x" * mmap.PAGESIZE
assert os.write(fd, data) == len(data)
publish(fd, "mapped")
os.close(fd)
fd = os.open("mapped", os.O_RDONLY)
view = mmap.mmap(fd, len(data), access=mmap.ACCESS_READ, trackfd=False)
os.close(fd)
fd = build()
publish(fd, "idle")
os.close(fd)
root = os.open(".", os.O_DIRECTORY)
# FIFREEZE = _IOWR('X', 119, int) on arm64. No freeze callback on evictfs.
expect(errno.EOPNOTSUPP, fcntl.ioctl, root, 0xC0045877, 0)
os.chdir("/")
assert libc.umount2(os.fsencode(mount), 2) == 0  # MNT_DETACH
assert os.listdir(mount) == []
reclaim()
assert os.listdir(root) == ["mapped"]
os.close(root)
reclaim()
assert view[:] == data
view.close()
print("PASS unsupported freeze, detached mount reclaim and final mapping release")
