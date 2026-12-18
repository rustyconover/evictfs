"""Cost of making a dense, writable copy of a warm published evictfs object.

Run in the isolated guest as root from the repository root. No new kernel
interface. The source remains open while a second file is built and checked.
"""
import csv
import mmap
import os
from pathlib import Path
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic_ns
import zlib

from run import module

sys.path.insert(0, "tests")
from common import build, publish, stats

MIB = 1 << 20


def fill(name, size):
    fd = build()
    try:
        block = bytes(range(256)) * (min(size, MIB) // 256)
        for _ in range(size // len(block)):
            assert os.write(fd, block) == len(block)
        publish(fd, name)
    finally:
        os.close(fd)


def trial(size, pressure, writer):
    # A full mount has exactly one evictable file. Every measured copy
    # must recover its space while keeping the source intact.
    count = max(9, min(4096, 256 * MIB // size))
    fill("source", size)
    with open("source", "rb") as f, mmap.mmap(
        f.fileno(), size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ
    ) as src:
        checksum = zlib.crc32(src)  # fault in the source before timing
        times = []
        for i in range(count + 1):
            if pressure:
                fill("victim", size)
            start = monotonic_ns()
            fd = build()
            try:
                assert os.write(fd, src) == size
                elapsed = monotonic_ns() - start
                with mmap.mmap(fd, size, prot=mmap.PROT_READ) as dst:
                    assert zlib.crc32(dst) == checksum
                    assert os.pwrite(fd, b"x", 0) == 1
                    assert src[0] == 0 and dst[0] == ord("x")
                if i:
                    times.append(elapsed)
            finally:
                os.close(fd)
        assert zlib.crc32(src) == checksum
        st = stats()
        assert st["quota_evictions"] == (count + 1 if pressure else 0), st
        assert st["evictions"] == st["quota_evictions"], st
        writer.writerow([size, "full" if pressure else "room", count,
                         statistics.median(times), max(times)])


if __name__ == "__main__":
    assert os.geteuid() == 0 and __debug__
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(["bytes", "quota", "samples", "median_ns", "max_ns"])
    root = Path.cwd()
    with module("./evictfs.ko"), TemporaryDirectory() as mount:
        for size in (4096, 65536, MIB, 16 * MIB, 256 * MIB):
            for pressure in (False, True):
                opts = f"nodev,nosuid,noexec,noatime,size={2 * size},max_files=4"
                subprocess.run(["mount", "-t", "evictfs", "-o", opts, "none", mount], check=True)
                try:
                    os.chdir(mount)
                    trial(size, pressure, out)
                finally:
                    os.chdir(root)
                    subprocess.run(["umount", mount], check=True)
