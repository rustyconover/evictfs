"""Run in the isolated guest as root. Write only measured CSV data to stdout."""
import argparse
from contextlib import contextmanager
import itertools
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


@contextmanager
def mounted(fs):
    with TemporaryDirectory() as directory:
        options = "nosuid,nodev,noexec,noatime,size=1G"
        if fs == "tmpfs":
            options += ",noswap,nr_inodes=131072,mode=0700"
        else:
            options += ",max_files=131072"
        subprocess.run(["mount", "-t", fs, "-o", options, "none", directory], check=True)
        try:
            yield directory
        finally:
            subprocess.run(["umount", directory], check=True)


@contextmanager
def module(path):
    if path is None:
        yield
        return
    subprocess.run(["insmod", path], check=True)
    try:
        yield
    finally:
        subprocess.run(["rmmod", "evictfs"], check=True)


def run(rounds, baseline=None, append=False):
    assert rounds >= 2 and rounds % 2 == 0, "Choose an even BENCH_ROUNDS >= 2"
    variants = {"tmpfs": None, "evictfs": "./evictfs.ko"}
    if baseline:
        assert rounds % 6 == 0, "Use all six orders for a three-way comparison"
        variants["baseline"] = baseline
    orders = list(itertools.permutations(variants))
    prefix = "append_bytes," if append else ""
    print(prefix + "round,order,fs,job,bytes,workers,ops,elapsed_ns,p50_ns,p99_ns,p999_ns,p9999_ns", flush=True)
    for r in range(rounds):
        if append:
            tasks = [(1048576, 1, chunk) for chunk in (4096, 65536)]
        else:
            tasks = list(itertools.product([4096, 65536, 1048576], [1, 4], [0]))
        random.Random(1729 + r).shuffle(tasks)
        for size, workers, chunk in tasks:
            for order, name in enumerate(orders[r % len(orders)]):
                fs = "tmpfs" if name == "tmpfs" else "evictfs"
                with module(variants[name]), mounted(fs) as directory:
                    cmd = ["./bench/runner", directory, str(size), str(workers), str(1729 + r)]
                    if append:
                        cmd.append(str(chunk))
                    output = subprocess.check_output(cmd, text=True, timeout=90)
                    for line in output.splitlines():
                        prefix = f"{chunk}," if append else ""
                        print(f"{prefix}{r+1},{order+1},{name},{line}", flush=True)
        print(f"Finished round {r+1}/{rounds}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    assert os.cpu_count() >= 4 and os.geteuid() == 0
    assert not Path("/proc/swaps").read_text().splitlines()[1:]
    start = time.strftime("%Y-%m-%d %H:%M:%S")
    parser = argparse.ArgumentParser()
    parser.add_argument("rounds", type=int)
    parser.add_argument("--baseline", help="Previously built module for this guest kernel")
    parser.add_argument("--append", action="store_true")
    args = parser.parse_args()
    run(args.rounds, args.baseline, args.append)
    log = subprocess.check_output(["dmesg", "--since", start], text=True)
    for line in log.splitlines():
        if any(x in line for x in ("WARNING:", "BUG:", "Oops:", "Out of memory:", "Kernel panic")):
            raise RuntimeError(line)
