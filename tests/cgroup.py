"""Exercise a bounded mount inside a dedicated cgroup v2 in the test VM."""
import errno
import mmap
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from common import build, expect, publish, reclaim, stats

os.chdir(sys.argv[1])
mib = 1 << 20
block = b"x" * mib


def fill(name):
    fd = build()
    assert os.write(fd, block) == mib
    publish(fd, name)
    os.close(fd)


def counters(path):
    return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}


def run(group):
    (group / "cgroup.procs").write_text(str(os.getpid()))
    fill("pinned")
    reader = os.open("pinned", os.O_RDONLY)
    view = mmap.mmap(reader, mib, access=mmap.ACCESS_READ, trackfd=False)
    os.close(reader)
    before = stats()
    for n in range(256):
        fill(str(n))
        assert os.path.exists("pinned") and view[:] == block
        assert os.path.exists("foreign")
    st = stats()
    assert st["pinned_files"] == 1, st
    assert st["quota_evictions"] == before["quota_evictions"], st
    assert st["evictions"] > before["evictions"] and st["quota_failures"] == 0, st
    assert st["files"] + st["evictions"] - before["evictions"] == 258, st
    print("PASS cgroup-local reclaim", st, flush=True)
    view.close()


def turnover(limit, high):
    # Keep the supervisor outside the limit and remove only our own empty group.
    fill("foreign")
    group = Path(tempfile.mkdtemp(prefix="evictfs-", dir="/sys/fs/cgroup"))
    try:
        (group / "memory.max").write_text(str(limit * mib))
        if high:
            (group / "memory.high").write_text(str(high * mib))
        pid = os.fork()
        if not pid:
            try:
                run(group)
            except BaseException:
                import traceback
                traceback.print_exc()
                os._exit(1)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        events = counters(group / "memory.events")
        assert status == 0 and not (events["oom"] or events["oom_kill"]), (status, events)
        # Without memory.high, memory.max is the only reclaim trigger.
        assert events["high"] > 0 if high else events["max"] > 0, events
        if high:
            assert not events["max"], events
        print(f"PASS 257 MiB through 24 MiB cache in {limit} MiB cgroup "
              f"(memory.high {high or 'unset'}), pinned mapping intact", events)
    finally:
        group.rmdir()

    # Cgroup teardown reparents its remaining objects. Reopen and close after
    # removal, then make sure global reclaim can find all of them.
    with open("pinned", "rb") as f:
        assert f.read() == block
    reclaim()
    assert os.statvfs(".").f_bfree == 24 * mib // mmap.PAGESIZE


turnover(20, 12)
# The tighter case: a Python worker below the mount ceiling with no soft
# limit. Before memcg-aware reclaim this layout ended in an OOM kill.
turnover(16, None)

# Deliberately set memory.max below the mount ceiling. Preallocate the
# userspace buffer outside the group so only the file charge hits that limit.
# A supervisor keeps a duplicate to verify the builder after worker exit.
group = Path(tempfile.mkdtemp(prefix="evictfs-", dir="/sys/fs/cgroup"))
try:
    (group / "memory.max").write_text(str(16 * mib))
    fd = build()
    worker = subprocess.run([sys.argv[2], str(fd), group / "cgroup.procs"], pass_fds=(fd,))
    status = worker.returncode
    events = counters(group / "memory.events")
    assert status == 0 and events["max"] > 0, (status, events)
    assert events["oom"] == events["oom_kill"] == 0, events
    copied = os.fstat(fd).st_size
    assert 0 < copied <= 16 * mib
    expect(errno.ENOMEM, os.fsync, fd)
    expect(errno.ENOMEM, publish, fd, "partial")
    expect(errno.ENOMEM, os.close, fd)
    assert not os.listdir() and os.statvfs(".").f_bfree == 24 * mib // mmap.PAGESIZE
    fill("retry")
    reclaim()
    print("PASS cgroup memory.max short write, sticky ENOMEM, no publication or OOM kill", copied)
finally:
    group.rmdir()
