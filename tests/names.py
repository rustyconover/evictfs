"""Reuse names freed by rmdir, unlink and eviction for every publication path.

Usage: names.py MOUNT [staging]

A freed name can leave a hashed negative dentry. Publishing over it must not
insert the dentry into the dcache hash table a second time. Run as root and
as an unprivileged user (run.sh does both).
"""
import ctypes
import os
import sys

from common import reclaim

libc = ctypes.CDLL(None, use_errno=True)
os.chdir(sys.argv[1])
staging = len(sys.argv) > 2
root = os.getuid() == 0
rounds = 64


def tmpfile(data):
    fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600)
    assert os.write(fd, data) == len(data)
    return fd


def link_empty(name, data):
    fd = tmpfile(data)
    try:
        if libc.linkat(fd, b"", -100, name.encode(), 0x1000):  # AT_EMPTY_PATH
            raise OSError(ctypes.get_errno(), name)
    finally:
        os.close(fd)


def link_proc(name, data):
    fd = tmpfile(data)
    try:
        # linkat(AT_FDCWD, "/proc/self/fd/N", AT_FDCWD, name, AT_SYMLINK_FOLLOW)
        if libc.linkat(-100, f"/proc/self/fd/{fd}".encode(), -100, name.encode(), 0x400):
            raise OSError(ctypes.get_errno(), name)
    finally:
        os.close(fd)


def rename_stage(name, data):
    fd = os.open(name + ".tmp", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    assert os.write(fd, data) == len(data)
    os.close(fd)
    os.rename(name + ".tmp", name)


def check(name, data):
    with open(name, "rb") as f:
        assert f.read() == data, name


publishers = [link_empty, link_proc] + ([rename_stage] if staging else [])
freers = ["rmdir", "evict"] + (["unlink"] if staging else [])
if not root:
    freers.remove("evict")  # drop_caches needs root

for free in freers:
    for publish in publishers:
        for i in range(rounds):
            name = f"{free}-{publish.__name__}-{i}"
            data = name.encode() * 16
            if free == "rmdir":
                os.mkdir(name)
                os.rmdir(name)
            else:
                link_empty(name, b"old")
                if free == "unlink":
                    os.unlink(name)
                else:
                    reclaim()
                    assert not os.path.exists(name), name
            publish(name, data)
            check(name, data)
        # Every name in this group must still resolve, and a lookup of a
        # missing neighbour must terminate. Eviction rounds also reclaim
        # earlier rounds' names, so those were checked as they were made.
        for i in range(rounds):
            name = f"{free}-{publish.__name__}-{i}"
            if free != "evict":
                check(name, (name.encode()) * 16)
            assert not os.path.exists(name + "-missing")
        if root:
            reclaim()

# Exercise same-directory replacement under the caller's real permissions.
link_empty("current", b"first")
with open("current", "rb") as old:
    if staging:
        rename_stage("current", b"second")
    else:
        link_proc("next", b"second")
        os.replace("next", "current")
    check("current", b"second")
    assert old.read() == b"first"

listed = os.listdir(".")
assert all(not n.endswith(".tmp") for n in listed), listed
who = "root" if root else "unprivileged"
print(f"PASS {who} name reuse after {', '.join(freers)} for "
      f"{', '.join(p.__name__ for p in publishers)}"
      + (" on a staging mount" if staging else ""))
