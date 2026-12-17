"""Both mounts face the same guest-wide memory pressure, with no forced reclaim."""
from contextlib import ExitStack
import csv
import mmap
import os
from pathlib import Path
import subprocess
import sys
import time

from run import mounted

sys.path.insert(0, "tests")
from common import publish

MIB = 1024**2
N = 256
BLOCK = b"E" * (2 * MIB)


def memory():
    return {line.split(":")[0]: int(line.split()[1]) // 1024
            for line in Path("/proc/meminfo").read_text().splitlines()}


def populate(path, name):
    fd = os.open(path, os.O_TMPFILE | os.O_RDWR, 0o600)
    try:
        assert os.write(fd, BLOCK) == len(BLOCK)
        publish(fd, os.path.join(path, name))
    finally:
        os.close(fd)


def trial(number, writer):
    with ExitStack() as stack:
        order = ["evictfs", "tmpfs"]
        if number % 2 == 0:
            order.reverse()
        dirs = {fs: stack.enter_context(mounted(fs)) for fs in order}
        views = {}
        for fs, path in dirs.items():
            populate(path, "pin")
            with open(os.path.join(path, "pin"), "rb") as f:
                views[fs] = stack.enter_context(
                    mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ, trackfd=False))
        for i in range(N):
            for path in dirs.values():
                populate(path, str(i))
        for path in dirs.values():
            assert len(os.listdir(path)) == N + 1
        # Touch memory in small increments. Stop at the first visible eviction.
        chunks = []
        try:
            for _ in range(240):
                chunks.append(bytearray(8 * MIB))
                time.sleep(0.002)
                if len(os.listdir(dirs["evictfs"])) < N + 1:
                    break
                if memory()["MemFree"] < 32:
                    time.sleep(0.1)
                    if memory()["MemFree"] < 32:
                        break
            time.sleep(0.05)
            names = {fs: set(os.listdir(path)) for fs, path in dirs.items()}
            allocated = 8 * len(chunks)
        finally:
            chunks.clear()
        for fs, files in names.items():
            assert "pin" in files and views[fs][:] == BLOCK
            evicted = N + 1 - len(files)
            assert (evicted > 0 if fs == "evictfs" else evicted == 0), (fs, allocated, evicted)
            writer.writerow([number, fs, allocated, N, evicted, 2 * evicted, "intact"])


if __name__ == "__main__":
    assert 2700 < memory()["MemTotal"] < 3200 and memory()["SwapTotal"] == 0
    assert memory()["MemAvailable"] > 2300
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["round", "fs", "anonymous_mib", "idle_objects", "evicted",
                     "evicted_mib", "mapped_object"])
    subprocess.run(["insmod", "./evictfs.ko"], check=True)
    try:
        for r in range(1, 5):
            trial(r, writer)
    finally:
        subprocess.run(["rmmod", "evictfs"], check=True)
