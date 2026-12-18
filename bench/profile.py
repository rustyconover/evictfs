"""Investigate 4 KiB open/close transitions on the disposable Linux guest."""
import csv
import os
from pathlib import Path
import re
import subprocess
import sys

from run import module, mounted


def measure(fs, workers):
    with mounted(fs) as directory:
        return subprocess.check_output(
            ["./bench/runner", directory, "4096", str(workers), "1729"],
            env=dict(os.environ, BENCH_PINNED="1"), text=True, timeout=90)


def contention():
    # Scope triggers to our own instance. Tracing changes wall times, so
    # collect these counts in a separate run, excluding it from rate data.
    trace = Path("/sys/kernel/tracing/instances") / f"evictfs-{os.getpid()}"
    trace.mkdir()
    try:
        event = trace / "events/lock/contention_begin"
        trigger = event / "trigger"
        trigger.write_text("hist:keys=stacktrace")
        try:
            (trace / "tracing_on").write_text("1")
            measure("evictfs", 4)
            (trace / "tracing_on").write_text("0")
            histogram = (event / "hist").read_text()
        finally:
            trigger.write_text("!hist:keys=stacktrace")
    finally:
        trace.rmdir()
    counts = {"cache_open": 0, "cache_release": 0}
    for stack, n in re.findall(r"\{ common_stacktrace:(.*?)\} hitcount:\s*(\d+)", histogram, re.S):
        for func in counts:
            if f"{func}+" in stack:
                counts[func] += int(n)
    assert "Dropped: 0" in histogram and sum(counts.values()), histogram
    print("Contention events in traced run", counts, file=sys.stderr)


if __name__ == "__main__":
    assert os.geteuid() == 0
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["round", "fs", "workers", "job", "ops", "elapsed_ns",
                     "p50_ns", "p99_ns", "p999_ns", "p9999_ns"])
    for i in range(6):
        order = ["evictfs", "tmpfs"]
        if i % 2:
            order.reverse()
        for fs in order:
            with module("./evictfs.ko" if fs == "evictfs" else None):
                for workers in (1, 4):
                    for row in csv.reader(measure(fs, workers).splitlines()):
                        if row[0] in ("open", "open_pinned"):
                            writer.writerow([i + 1, fs, workers, row[0], *row[3:]])
    with module("./evictfs.ko"):
        contention()
