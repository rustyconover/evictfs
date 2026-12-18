"""Cross-check idle data against Linux's independent cgroup file charges."""
import mmap
import os
from pathlib import Path
import sys
import tempfile
import time
import traceback

from common import build, publish, reclaim, stats

os.chdir(sys.argv[1])
mib = 1 << 20
page = mmap.PAGESIZE
block = b"d" * mib
sparse = 128
dense = 32
total = sparse * page + dense * mib


def populate():
    for i in range(sparse + dense):
        fd = build()
        if i < sparse:
            os.ftruncate(fd, 512 * mib)
            assert os.write(fd, block[:page]) == page
        else:
            assert os.write(fd, block) == mib
        publish(fd, str(i))
        os.close(fd)


def charged(expected):
    # memory.stat is batched and can include a little executable text.
    for _ in range(50):
        fields = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
        actual = int(fields["file"])
        if abs(actual - expected) <= mib:
            return actual
        time.sleep(0.05)
    raise AssertionError((expected, actual, stats()))


group = Path(tempfile.mkdtemp(prefix="evictfs-resident-", dir="/sys/fs/cgroup"))
try:
    pid = os.fork()
    if not pid:
        try:
            (group / "cgroup.procs").write_text(str(os.getpid()))
            populate()
            os._exit(0)
        except BaseException:
            traceback.print_exc()
            os._exit(1)
    assert os.waitpid(pid, 0)[1] == 0
    st = stats()
    assert st["idle_bytes"] == (512 * sparse + dense) * mib, st
    assert st["idle_resident_pages"] * page == total, st
    before = charged(total)
    with open(str(sparse), "rb") as pin:
        assert stats()["idle_resident_pages"] * page == total - mib
        reclaim()
        st = stats()
        assert st["files"] == 1 and st["idle_resident_pages"] == 0, st
        assert st["evicted_pages"] * page == total - mib, st
        assert pin.read() == block
    reclaim()
    after = charged(0)
    assert stats()["evicted_pages"] * page == total
    print(f"PASS mixed sparse and dense files, cgroup file charge {before} -> {after} bytes")
finally:
    group.rmdir()
