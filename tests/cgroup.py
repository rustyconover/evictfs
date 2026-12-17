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
    # Briefly cross memory.high, leaving headroom below memory.max.
    for n in range(23):
        fill(str(n))
    events = counters(group / "memory.events")
    assert events["high"] > 0, events
    (group / "memory.high").write_text("max")
    assert int((group / "memory.current").read_text()) >= 24 * mib
    for n in range(23, 256):
        fill(str(n))
        assert os.statvfs(".").f_bfree == 0
        assert os.path.exists("pinned") and view[:] == block
    st = stats()
    assert st["files"] == 24 and st["pinned_files"] == 1, st
    assert st["quota_evictions"] == 233 and st["quota_failures"] == 0, st
    view.close()
    reclaim()
    assert os.statvfs(".").f_bfree == 24 * mib // mmap.PAGESIZE


# Keep the supervisor outside the limit and remove only our own empty group.
group = Path(tempfile.mkdtemp(prefix="evictfs-", dir="/sys/fs/cgroup"))
try:
    (group / "memory.max").write_text(str(64 * mib))
    (group / "memory.high").write_text(str(22 * mib))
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
    assert status == 0 and not any(events[k] for k in ("max", "oom", "oom_kill")), (status, events)
    print("PASS 257 MiB through 24 MiB cache in 64 MiB cgroup, pinned mapping intact", events)
finally:
    group.rmdir()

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
