"""Recompute the published comparisons from the archived measurements."""
import csv
import os
from collections import defaultdict
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
SBS = HERE / "sidebyside"


def rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def reads():
    archive = HERE / "results" / "alpha1"
    with TemporaryDirectory() as tmp:
        for filename in ("raw.csv", "append.csv"):
            shutil.copy(archive / filename, tmp)
        subprocess.run([sys.executable, HERE / "report.py"], check=True,
                       env=dict(os.environ, BENCH_RESULTS=tmp), stdout=subprocess.DEVNULL)
        summary = rows(Path(tmp) / "summary.csv")
        if summary != rows(archive / "summary.csv"):
            raise ValueError("Paired measurements disagree with the published summary")
    for row in summary:
        if row["job"] == "read" and row["append_bytes"] == "0":
            delta = float(row["paired_delta_pct"])
            print(f'{int(row["bytes"]) // 1024:4} KiB, {row["workers"]} worker(s): {delta:+.2f}% vs tmpfs')


def pressure():
    groups = defaultdict(dict)
    for row in rows(SBS / "runs.csv"):
        group = groups[row["config"]]
        if row["vm"] in group or int(row["failed_fills"]) or int(row["corrupt_reads"]):
            raise ValueError(f"Duplicate or failed trial: {row}")
        group[row["vm"]] = row

    chart = ET.parse(HERE.parent / "docs/images/pressure.svg")
    curves = chart.findall("{http://www.w3.org/2000/svg}polyline")
    samples = defaultdict(list)
    for row in rows(SBS / "occupancy.csv"):
        samples[row["config"], row["vm"]].append((float(row["second"]), int(row["cache_mib"])))

    expected = {"evictfs": 9, "tmpfs-psi": 3, "tmpfs-static": 3}
    if {k: len(v) for k, v in groups.items()} != expected:
        raise ValueError("Expected all 15 trials from the original comparison")
    # The plot draws the daemon first so the evictfs line stays visible.
    medians = {}
    for config, curve in zip(("tmpfs-psi", "evictfs"), curves, strict=True):
        group = groups[config]
        if not group or any(r["completed_steps"] != r["expected_steps"] or
                            int(r["oom_kills"]) for r in group.values()):
            raise ValueError(f"Missing or incomplete {config} trials")
        rate, p50, p99, peak, size = (
            median(float(r[key]) for r in group.values())
            for key in ("pressure_hit_ratio", "pressure_hit_p50_ms", "pressure_hit_p99_ms",
                        "pressure_hit_max_ms", "minimum_cache_mib")
        )
        medians[config] = (f"{rate:.2%}", f"{p99:.3f} ms", f"{peak:.3f} ms")
        print(f"{config}, {len(group)} trials: {rate:.2%} hits, p50 {p50:.3f} ms, "
              f"p99 {p99:.3f} ms, max {peak:.3f} ms, minimum {size:,.0f} MiB")

        # Match the nearest sample from each trial before taking the median.
        points = []
        for t in range(340):
            mib = median(min(samples[config, vm], key=lambda p: abs(p[0] - t))[1]
                         for vm in group)
            points.append(f"{68 + 776 * t / 340:.1f},{282 - 200 * mib / 4096:.1f}")
        if points != curve.attrib["points"].split():
            raise ValueError(f"Occupancy plot disagrees with {config} measurements")

    readme = (HERE.parent / "README.md").read_text().replace("**", "")
    for kernel, daemon in zip(medians["evictfs"], medians["tmpfs-psi"]):
        if f"| {kernel} | {daemon} |" not in readme:
            raise ValueError(f"README does not report {kernel} vs {daemon}")
    control = groups["tmpfs-static"]
    kills = sum(int(r["oom_kills"]) for r in control.values())
    print(f"Capacity only: {kills} OOM kills in {len(control)} trials (excluded from medians)")


if __name__ == "__main__":
    reads()
    pressure()
