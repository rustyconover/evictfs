"""Exercise data integrity across different write sizes and folio boundaries."""
from concurrent.futures import ThreadPoolExecutor
import mmap
import os
import random
import sys
import threading

from common import build, publish, reclaim

os.chdir(sys.argv[1])
page = mmap.PAGESIZE
fd = build()
gate = threading.Barrier(8, timeout=15)


def append_records(worker):
    # Independent file descriptions prevent a shared file offset from
    # accidentally serializing the writers for us.
    out = os.open(f"/proc/self/fd/{fd}", os.O_WRONLY | os.O_APPEND)
    try:
        gate.wait()
        for i in range(128):
            record = bytes([worker, i]) * 67
            assert os.writev(out, [record[:7], record[7:]]) == len(record)
    finally:
        os.close(out)


with ThreadPoolExecutor(max_workers=8) as pool:
    list(pool.map(append_records, range(8)))
publish(fd, "records")
data = os.pread(fd, 1024 * 134 + 1, 0)
assert sorted(data[i:i + 134] for i in range(0, len(data), 134)) == [
    bytes([w, i]) * 67 for w in range(8) for i in range(128)]
os.close(fd)
print("PASS 1,024 concurrent append records through eight independent descriptors")

# Mix existing base pages and larger writes, then shrink through a folio and
# re-extend. The zeroed suffix and sparse holes must never expose stale bytes.
rng = random.Random(873)
for trial in range(12):
    fd = build()
    model = bytearray()
    for n in range(64):
        if n == 0:
            start, length = 0, 256 * 1024
        elif n % 5 == 1:
            end = rng.randrange(1, 256 * 1024)
            os.ftruncate(fd, end)
            del model[end:]
            if end > len(model):
                model.extend(bytes(end - len(model)))
            assert os.pread(fd, end + 1, 0) == model
            continue
        else:
            start = rng.randrange(0, 128 * 1024)
            length = rng.choice([1, page - 1, page + 1, 32768, 65536, 131073])
        value = rng.randbytes(length)
        assert os.pwrite(fd, value, start) == length
        if start > len(model):
            model.extend(bytes(start - len(model)))
        model[start:start + length] = value
        assert os.pread(fd, len(model) + 1, 0) == model
    name = f"mixed-{trial}"
    publish(fd, name)
    os.close(fd)
    with open(name, "rb") as f:
        assert f.read() == model
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            assert m[:] == model
reclaim()
assert not os.listdir()
print("PASS mixed-size writes, holes, truncation and regrowth against a byte model")
