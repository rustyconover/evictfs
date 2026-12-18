"""One cache client for the side-by-side benchmark.

    cacheload.py FS DIR SEED DURATION_S OUT

FS is evictfs (publish with O_TMPFILE + linkat) or tmpfs (write a temporary
name, then rename). Requests follow a Zipf distribution over KEYS objects of
OBJ bytes. A hit opens, reads and verifies the object. A miss waits
MISS_MS for the simulated origin, then publishes the object. Writes
binary records (t_ms, latency_us, kind) to OUT. Buffer experiments also
record the read portion in microseconds. Kinds: 0 hit, 1 miss
published, 2 miss whose fill failed, 3 corrupted hit.
"""
import array
import bisect
import ctypes
import os
import random
import sys
import time

KEYS = 32768
OBJ = 256 * 1024
ZIPF_S = 0.9
MISS_MS = 2.0
slow_ms = float(os.environ.get("SBS_SLOW_MS") or 0)

fs, cache_dir, seed, duration, out = sys.argv[1:6]
duration = float(duration)
rng = random.Random(int(seed))
weights = [1 / (k + 1) ** ZIPF_S for k in range(KEYS)]
cdf, acc = [], 0.0
for w in weights:
    acc += w
    cdf.append(acc)
# Shuffle ranks so hot keys are spread over the namespace.
ranks = list(range(KEYS))
random.Random(1).shuffle(ranks)

libc = ctypes.CDLL(None, use_errno=True)
AT_FDCWD, AT_EMPTY_PATH = -100, 0x1000
os.chdir(cache_dir)
filler = bytes(range(256)) * (OBJ // 256)


def body(key):
    head = f"key={key:08d};".encode()
    return head + filler[len(head):]


def publish(key, data):
    name = f"k{key:08d}"
    if fs == "evictfs":
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600)
        try:
            if os.write(fd, data) != len(data):
                return False
            if libc.linkat(fd, b"", AT_FDCWD, name.encode(), AT_EMPTY_PATH) != 0:
                return ctypes.get_errno() == 17  # another client won
            return True
        except OSError:
            return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    tmp = f".t{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.rename(tmp, name)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


# Diagnostic control for allocations in the hit path. Use the same
# readv syscall for both buffer modes so that the only change is reuse.
mode = os.environ.get("SBS_BUFFER", "")
assert mode in ("", "fresh", "reuse")
if mode == "reuse":
    data = bytearray(OBJ + 1)
read_us = array.array("I")
ts, lat, kind = array.array("I"), array.array("I"), array.array("B")
start = time.monotonic()
while True:
    t0 = time.monotonic()
    c0 = time.thread_time()
    if t0 - start >= duration:
        break
    key = ranks[bisect.bisect_left(cdf, rng.random() * acc)]
    name = f"k{key:08d}"
    try:
        fd = os.open(name, os.O_RDONLY)
    except FileNotFoundError:
        fd = -1
    ta = tb = time.monotonic()
    if fd >= 0:
        if mode:
            if mode == "fresh":
                data = bytearray(OBJ + 1)
            n = os.readv(fd, [data])
        else:
            data = os.read(fd, OBJ + 1)
        tb = time.monotonic()
        os.close(fd)
        if mode:
            k = 0 if n == OBJ and data.startswith(body(key)) else 3
        else:
            k = 0 if data == body(key) else 3
    else:
        time.sleep(MISS_MS / 1e3)
        k = 1 if publish(key, body(key)) else 2
    t1 = time.monotonic()
    if slow_ms and (t1 - t0) * 1e3 >= slow_ms:
        # Absolute CLOCK_MONOTONIC, comparable with a "mono" ftrace clock.
        print(f"SLOW {os.getpid()} {t0:.6f} {(t1 - t0) * 1e3:.2f}ms kind={k} "
              f"open={(ta - t0) * 1e3:.2f} read={(tb - ta) * 1e3:.2f} "
              f"rest={(t1 - tb) * 1e3:.2f} cpu={(time.thread_time() - c0) * 1e3:.2f}",
              file=sys.stderr, flush=True)
    ts.append(int((t0 - start) * 1e3))
    lat.append(int((t1 - t0) * 1e6))
    kind.append(k)
    if mode:
        read_us.append(int((tb - ta) * 1e6))
with open(out, "wb") as f:
    f.write(len(ts).to_bytes(8, "little"))
    ts.tofile(f)
    lat.tofile(f)
    kind.tofile(f)
    if mode:
        read_us.tofile(f)
