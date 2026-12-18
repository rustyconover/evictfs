"""Sparse page residency, quota reservations and metadata on a fresh mount."""
import os
import sys

from common import build, publish, reclaim, stats

os.chdir(sys.argv[1])
page = os.sysconf("SC_PAGE_SIZE")
limited = sys.argv[2] == "limited"
length = 1024 * page
fd = build()
os.ftruncate(fd, length)
os.setxattr(fd, "user.test", b"x" * 1024)
first = stats()["xattr_bytes"]
assert first >= 1024
os.setxattr(fd, "user.test", b"x")
assert 0 < stats()["xattr_bytes"] < first
os.removexattr(fd, "user.test")
assert stats()["xattr_bytes"] == 0
os.setxattr(fd, "user.test", b"payload")
publish(fd, "sparse")
os.close(fd)
s = stats()
assert s["idle_bytes"] == length and s["idle_resident_pages"] == 0, s
assert s["reserved_pages"] == (1024 if limited else 0), s
with open("sparse", "rb", buffering=0) as reader:
    assert reader.read(1) == b"\0"
    assert stats()["idle_resident_pages"] == 0
s = stats()
resident = s["idle_resident_pages"]
assert 0 < resident < 1024, s
with open("sparse", "rb") as pin:
    reclaim()
    assert stats()["idle_resident_pages"] == 0
    assert stats()["xattr_bytes"] > 0
assert stats()["idle_resident_pages"] == resident
reclaim()
s = stats()
assert s["evicted_pages"] == resident and s["evicted_bytes"] == length, s
assert not any(s[k] for k in ("reserved_pages", "idle_resident_pages", "xattr_bytes")), s
print("PASS", sys.argv[2], "sparse reservation, resident pages, xattrs and eviction", resident)
