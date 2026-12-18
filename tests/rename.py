"""Exercise staging=rename,lockfiles on a four-page, eight-file mount."""
import errno
import fcntl
import os
from pathlib import Path
import sys

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])


def capacity(pages, files):
    fs = os.statvfs(".")
    assert (fs.f_bavail, fs.f_ffree) == (pages, files), fs


# Filenames alone cannot identify these stages. A final key may itself
# look temporary, and a live writer may close before renaming.
a = Path("download.0001.incomplete")
b = Path("tmp12345678")
a.write_bytes(b"old")
b.write_bytes(b"new")
assert not os.listdir()
expect(errno.ENOENT, a.read_bytes)
expect(errno.EBUSY, os.replace, a, b)
pid = os.fork()
if not pid:
    expect(errno.EPERM, os.rename, a, "key")
    os._exit(0)
assert os.waitpid(pid, 0)[1] == 0
reclaim()
a.rename("key.tmp")
assert os.listdir() == ["key.tmp"]
with open("key.tmp", "rb") as original:
    b.replace("key.tmp")
    os.rename("key.tmp", "key")
    assert original.read() == b"old"
    assert Path("key").read_bytes() == b"new"
expect(errno.EPERM, os.open, "key", os.O_RDWR)
expect(errno.EPERM, os.chmod, "key", 0o600)
expect(errno.EPERM, os.truncate, "key", 0)
assert stats()["replacements"] == 1
reclaim()
capacity(4, 8)
print("PASS arbitrary hidden stages, creator-only rename, immutable replacements")

# Neither a descriptor lock nor a lock acquired by creating a name can
# tolerate the filesystem silently dropping that name.
os.symlink("owner-123", "busy.lock")
expect(errno.EPERM, os.symlink, "../other", "bad.lock")
expect(errno.EPERM, os.symlink, "owner-123", "not-a-lock")
Path("busy.alive").write_bytes(b"1")
Path("CACHEDIR.TAG").write_bytes(b"tag")
with open("writer.lock", "w+b") as owner:
    fcntl.flock(owner, fcntl.LOCK_EX)
    owner.write(b"writer")
    owner.flush()
    ino = os.fstat(owner.fileno()).st_ino
    capacity(0, 4)
    expect(errno.ENOSPC, os.pwrite, owner.fileno(), b"x", os.sysconf("SC_PAGE_SIZE"))
    assert os.pwrite(owner.fileno(), b"writer", 0) == 6
    expect(errno.ENOSPC, os.symlink, "owner-2", "full.lock")
    capacity(0, 4)
    reclaim()
    assert os.readlink("busy.lock") == "owner-123"
    expect(errno.EEXIST, os.symlink, "owner-2", "busy.lock")
    assert stats()["files"] == 0 and stats()["control_files"] == 4
    assert os.stat("writer.lock").st_ino == ino
    with open("writer.lock", "r+b") as other:
        expect(errno.EAGAIN, fcntl.flock, other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert other.read() == b"writer"
        fcntl.flock(owner, fcntl.LOCK_UN)
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    expect(errno.EPERM, os.rename, "writer.lock", "key")
    fd = build()
    expect(errno.EPERM, publish, fd, "new.lock")
    os.close(fd)
    a.touch()
    expect(errno.EPERM, os.replace, a, "busy.lock")
    expect(errno.EPERM, os.replace, a, "writer.lock")
    a.unlink()

# Locks stay until explicit removal, even if there is no open descriptor.
for n in range(4):
    Path(f"{n}.lock").touch()
expect(errno.ENOSPC, os.open, "overflow", os.O_CREAT | os.O_WRONLY)
reclaim()
capacity(0, 0)
assert stats()["control_files"] == 8
assert os.stat("writer.lock").st_ino == ino
assert Path("busy.alive").read_bytes() == b"1"
for path in Path(".").iterdir():
    path.unlink()
capacity(4, 8)
assert stats()["control_files"] == 0
print("PASS flock exclusion, lock tokens and heartbeats survive quota and VM reclaim")
