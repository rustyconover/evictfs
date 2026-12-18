"""Summarize paired rates and per-run latency percentiles."""
import csv
import json
import os
import statistics
from collections import defaultdict
from pathlib import Path

here = Path(__file__).parent
dest = Path(os.environ.get("BENCH_RESULTS", here / "results"))


def load(file):
    groups = defaultdict(dict)
    with (dest / file).open() as stream:
        for row in csv.DictReader(stream):
            key = (row["job"], int(row["bytes"]), int(row["workers"]),
                   int(row.get("append_bytes", 0)))
            pair = groups[key].setdefault(int(row["round"]), {})
            assert row["fs"] not in pair
            rate = int(row["ops"]) * 1e9 / int(row["elapsed_ns"])
            latencies = [int(row[k]) / 1000 if row.get(k) else None
                         for k in ("p50_ns", "p99_ns", "p999_ns", "p9999_ns")]
            pair[row["fs"]] = [rate, *latencies]
    return groups


def summarize(key, pairs, variants):
    job, size, workers, chunk = key
    n = len(pairs)
    assert set(pairs) == set(range(1, n + 1))
    assert all(set(p) == variants for p in pairs.values())
    result = dict(job=job, bytes=size, workers=workers, append_bytes=chunk, pairs=n)
    for fs in sorted(variants):
        for i, field in enumerate(("ops_s", "p50_us", "p99_us", "p999_us", "p9999_us")):
            values = [p[fs][i] for p in pairs.values()]
            result[f"{fs}_{field}"] = (round(statistics.median(values), 1 if i == 0 else 4)
                                       if None not in values else None)
    for ref in sorted(variants - {"evictfs"}):
        delta = [(p["evictfs"][0] / p[ref][0] - 1) * 100 for p in pairs.values()]
        q1, mid, q3 = statistics.quantiles(delta, method="inclusive")
        prefix = "" if ref == "tmpfs" else "vs_baseline_"
        result[prefix + "paired_delta_pct"] = round(mid, 2)
        result[prefix + "delta_q1_pct"] = round(q1, 2)
        result[prefix + "delta_q3_pct"] = round(q3, 2)
        result[prefix + "evictfs_wins"] = sum(d > 0 for d in delta)
    print(f"{job:<9} {size//1024:4} KiB x{workers}  {chunk//1024:2} KiB append  "
          f"{result['tmpfs_ops_s']:9,.0f} {result['evictfs_ops_s']:9,.0f} ops/s  "
          f"{result['paired_delta_pct']:+6.1f}% vs tmpfs")
    return result


groups = load("raw.csv")
assert len(groups) == 31
append = load("append.csv")
assert len(append) == 10
groups.update(append)
variants = set(next(iter(groups.values()))[1])
assert variants in ({"tmpfs", "evictfs"}, {"tmpfs", "evictfs", "baseline"})
rows = [summarize(key, pairs, variants) for key, pairs in sorted(groups.items())]
with (dest / "summary.csv").open("w") as stream:
    writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
template = (here / "chart.html").read_text()
(dest / "comparison.html").write_text(template.replace("__MEASUREMENTS__", json.dumps(rows)))
