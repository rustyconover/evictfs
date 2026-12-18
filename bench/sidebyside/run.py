"""Run one side-by-side configuration in a test guest (as root).

    run.py CONFIG OUT_DIR

CONFIG is evictfs, tmpfs-psi (tmpfs with the PSI evictor) or tmpfs-static
(tmpfs with capacity eviction only, like NGINX's cache manager). Writes
summary.json and timeline.csv to OUT_DIR.

Timeline: clients warm the cache for WARMUP seconds, then an anonymous
memory hog ramps to HOG_MIB, holds and frees, CYCLES times. The cache is
capped at CACHE_MIB. The hog plus a full cache do not fit in the guest.
"""
import array
import json
import os
import statistics
import subprocess
import sys
import threading
import time

CACHE_MIB = 4096
HOG_MIB = 5120
WARMUP, CYCLES, RAMP, HOLD, GAP = 90, 3, 20, 30, 30
if os.environ.get("SBS_QUICK"):
    WARMUP, CYCLES, RAMP, HOLD, GAP = 45, 1, 10, 10, 10
CLIENTS = 4
MNT = "/mnt/bench"
here = os.path.dirname(os.path.abspath(__file__))
config, out_dir = sys.argv[1:3]
buffer_mode = os.environ.get("SBS_BUFFER", "")
if buffer_mode not in ("", "fresh", "reuse"):
    raise ValueError("SBS_BUFFER must be empty, fresh or reuse")
os.makedirs(out_dir, exist_ok=True)
duration = WARMUP + CYCLES * (RAMP + HOLD + GAP) + 10


def sh(*cmd, check=True):
    return subprocess.run(cmd, check=check, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def meminfo():
    with open("/proc/meminfo") as f:
        return {l.split(":")[0]: int(l.split()[1]) // 1024 for l in f}


def psi_totals():
    out = {}
    with open("/proc/pressure/memory") as f:
        for line in f:
            kind, *fields = line.split()
            out[kind] = int(dict(x.split("=") for x in fields)["total"])
    return out


def vmstat(key):
    with open("/proc/vmstat") as f:
        for line in f:
            k, v = line.split()
            if k == key:
                return int(v)
    return 0


def evictfs_stats():
    tag = f" mounted on {MNT} with fstype evictfs"
    with open("/proc/self/mountstats") as f:
        for line in f:
            if tag in line:
                fields = next(f).split()[1:]
                return {k: int(v) for k, v in (x.split("=") for x in fields)}
    return {}


def cache_mib():
    if config == "evictfs":
        return evictfs_stats().get("bytes", 0) >> 20
    st = os.statvfs(MNT)
    return (st.f_blocks - st.f_bfree) * st.f_frsize >> 20


# --- setup ---------------------------------------------------------------
sh("umount", MNT, check=False)
os.makedirs(MNT, exist_ok=True)
if config == "evictfs":
    sh("rmmod", "evictfs", check=False)
    sh("insmod", os.path.join(here, "../../evictfs.ko"))
    sh("mount", "-t", "evictfs", "-o", f"size={CACHE_MIB}M,max_files=65536", "none", MNT)
else:
    sh("mount", "-t", "tmpfs", "-o",
       f"size={CACHE_MIB}M,nr_inodes=65536,strictatime,mode=755", "none", MNT)
TRACE = "/sys/kernel/tracing"
tracing = bool(os.environ.get("SBS_TRACE"))


def tw(path, value):
    with open(os.path.join(TRACE, path), "w") as f:
        f.write(value)


if tracing:
    # Reclaim stalls of every task, and evictfs shrinker calls only.
    tw("tracing_on", "0")
    tw("trace", "")
    tw("trace_clock", "mono")
    tw("buffer_size_kb", "32768")
    events = ["vmscan/mm_vmscan_direct_reclaim_begin", "vmscan/mm_vmscan_direct_reclaim_end",
              "vmscan/mm_vmscan_kswapd_wake", "vmscan/mm_vmscan_kswapd_sleep"]
    if config == "evictfs":
        with open("/proc/kallsyms") as f:
            scan = next(l.split()[0] for l in f if l.split()[2] == "cache_scan")
        for e in ("vmscan/mm_shrink_slab_start", "vmscan/mm_shrink_slab_end"):
            tw(f"events/{e}/filter", f"shrink == 0x{scan}")
            events.append(e)
    if os.environ["SBS_TRACE"] == "oom":
        # Why the allocator gave up, and what each eviction attempt returned.
        events += ["oom/reclaim_retry_zone", "oom/mark_victim"]
        # Keep the run-up to the first kill in the ring buffer.
        tw("events/oom/mark_victim/trigger", "traceoff")
        if config == "evictfs":
            tw("kprobe_events", "r:evictfs_reclaim_one cache_reclaim_one ret=$retval:s32")
            events.append("kprobes/evictfs_reclaim_one")
    else:
        # Why a client is off the CPU: preempted (prev_state R) or blocked.
        tw("events/sched/sched_switch/filter", 'prev_comm == "python3" || next_comm == "python3"')
        tw("events/sched/sched_wakeup/filter", 'comm == "python3"')
        events += ["sched/sched_switch", "sched/sched_wakeup", "vmscan/mm_vmscan_throttled"]
        # Kernel stack for every uninterruptible sleep of a client.
        tw("events/sched/sched_switch/trigger",
           'stacktrace if prev_comm == "python3" && prev_state == 2')
    for e in events:
        tw(f"events/{e}/enable", "1")
    tw("tracing_on", "1")
hog_bin = os.path.join(out_dir, "hog")
subprocess.run(["gcc", "-O2", "-Wall", "-o", hog_bin, os.path.join(here, "hog.c")], check=True)
with open("/proc/sys/vm/drop_caches", "w") as f:
    f.write("3")
psi0, oom0 = psi_totals(), vmstat("oom_kill")
FAULT_KEYS = ("pgmajfault", "workingset_refault_file", "workingset_activate_file")
faults0 = {k: vmstat(k) for k in FAULT_KEYS}

evictor = None
if config.startswith("tmpfs"):
    cmd = [sys.executable, os.path.join(here, "psi_evictor.py"), MNT, str(CACHE_MIB << 20)]
    if config == "tmpfs-psi":
        cmd.append("--pressure")
    evictor = subprocess.Popen(cmd, stdout=open(os.path.join(out_dir, "evictor.csv"), "w"))

# --- run -----------------------------------------------------------------
start = time.monotonic()
clients = [subprocess.Popen([sys.executable, os.path.join(here, "cacheload.py"),
                             "evictfs" if config == "evictfs" else "tmpfs", MNT,
                             str(1000 + i), str(duration), os.path.join(out_dir, f"client{i}.bin")])
           for i in range(CLIENTS)]
samples = []
stop = threading.Event()


def steal_ticks():
    with open("/proc/stat") as f:
        return int(f.readline().split()[8])


steal = []
file_lru = []


def sampler():
    last = steal_ticks()
    while not stop.is_set():
        m = meminfo()
        now = steal_ticks()
        steal.append(now - last)
        last = now
        samples.append((round(time.monotonic() - start, 1), cache_mib(), m["MemAvailable"],
                        m["AnonPages"]))
        file_lru.append((round(time.monotonic() - start, 1), m["Active(file)"] + m["Inactive(file)"]))
        stop.wait(1)


threading.Thread(target=sampler, daemon=True).start()
time.sleep(max(0, WARMUP - (time.monotonic() - start)))
hog_start = time.monotonic() - start
with open(os.path.join(out_dir, "hog.csv"), "w") as hog_out:
    # As in the neighbors test, the hog is the preferred OOM victim.
    hog = subprocess.run([hog_bin, str(CYCLES), str(HOG_MIB), str(RAMP), str(HOLD), str(GAP)],
                         stdout=hog_out, preexec_fn=lambda: open(
                             "/proc/self/oom_score_adj", "w").write("1000"))
hog_end = time.monotonic() - start
for c in clients:
    c.wait()
stop.set()
if evictor:
    evictor.terminate()
    evictor.wait()
psi1, oom1 = psi_totals(), vmstat("oom_kill")
fs_stats = evictfs_stats() if config == "evictfs" else {}
if tracing:
    tw("tracing_on", "0")
    with open(os.path.join(TRACE, "trace")) as src, open(os.path.join(out_dir, "trace.txt"), "w") as dst:
        dst.write(src.read())
    if os.environ["SBS_TRACE"] == "oom":
        tw("events/oom/mark_victim/trigger", "!traceoff")
    else:
        tw("events/sched/sched_switch/trigger", '!stacktrace')
    tw("events/enable", "0")
    if os.environ["SBS_TRACE"] == "oom" and config == "evictfs":
        tw("kprobe_events", "")
sh("umount", MNT)
if config == "evictfs":
    sh("rmmod", "evictfs")

# --- analysis ------------------------------------------------------------
read_us = array.array("I")
t_ms, lat_us, kinds = array.array("I"), array.array("I"), array.array("B")
for i in range(CLIENTS):
    path = os.path.join(out_dir, f"client{i}.bin")
    if not os.path.exists(path):
        continue  # the client itself was OOM-killed
    with open(path, "rb") as f:
        n = int.from_bytes(f.read(8), "little")
        a, b, c = array.array("I"), array.array("I"), array.array("B")
        a.fromfile(f, n)
        b.fromfile(f, n)
        c.fromfile(f, n)
        t_ms.extend(a)
        lat_us.extend(b)
        kinds.extend(c)
        if buffer_mode:
            read_us.fromfile(f, n)


def phase_of(t):
    if t < WARMUP - 30:
        return None  # cache still filling
    if t < hog_start:
        return "before"
    rel = t - hog_start
    if t >= hog_end or rel % (RAMP + HOLD + GAP) >= RAMP + HOLD:
        return "between"
    return "pressure"


def pct(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p))] / 1e3


phases = {}
for name in ("before", "pressure", "between"):
    phases[name] = {"hits": [], "miss": 0, "fail": 0, "corrupt": 0}
for t, l, k in zip(t_ms, lat_us, kinds):
    ph = phase_of(t / 1e3)
    if ph is None:
        continue
    d = phases[ph]
    if k == 0:
        d["hits"].append(l)
    elif k == 1:
        d["miss"] += 1
    elif k == 2:
        d["fail"] += 1
    else:
        d["corrupt"] += 1
summary = {"config": config, "buffer": buffer_mode or "read", "phases": {}}
for name, d in phases.items():
    total = len(d["hits"]) + d["miss"] + d["fail"] + d["corrupt"]
    summary["phases"][name] = {
        "requests": total,
        "hit_ratio": round(len(d["hits"]) / total, 4) if total else None,
        "hit_p50_ms": pct(d["hits"], 0.5), "hit_p99_ms": pct(d["hits"], 0.99),
        "hit_p999_ms": pct(d["hits"], 0.999), "hit_p9999_ms": pct(d["hits"], 0.9999),
        "hits": len(d["hits"]), "hit_max_ms": pct(d["hits"], 1.0),
        "failed_fills": d["fail"], "corrupt_reads": d["corrupt"],
    }
if buffer_mode:
    # Include buffer allocation in the fresh case. Exclude verification,
    # close, name lookup and the simulated origin delay in both cases.
    for name in phases:
        times = [v for t, k, v in zip(t_ms, kinds, read_us)
                 if k == 0 and phase_of(t / 1e3) == name]
        assert len(times) == len(phases[name]["hits"])
        for suffix, p in (("p50", .5), ("p99", .99), ("p999", .999),
                          ("p9999", .9999), ("max", 1.0)):
            summary["phases"][name][f"read_{suffix}_ms"] = pct(times, p)
hog_rows = []
with open(os.path.join(out_dir, "hog.csv")) as f:
    next(f, None)
    for line in f:
        cyc, step, tm, ms = line.strip().split(",")
        hog_rows.append(float(ms))
steps_expected = CYCLES * (HOG_MIB // 64)
summary["hog"] = {
    "exit": hog.returncode, "oom_killed": hog.returncode == -9,
    "steps_done": len(hog_rows), "steps_expected": steps_expected,
    "step_p50_ms": statistics.median(hog_rows) if hog_rows else None,
    "step_p99_ms": sorted(hog_rows)[int(len(hog_rows) * 0.99)] if hog_rows else None,
    "step_max_ms": max(hog_rows) if hog_rows else None,
}
summary["oom_kills"] = oom1 - oom0
summary["clients_alive"] = sum(c.returncode == 0 for c in clients)
summary["psi_some_s"] = round((psi1["some"] - psi0["some"]) / 1e6, 2)
summary["psi_full_s"] = round((psi1["full"] - psi0["full"]) / 1e6, 2)
summary["min_cache_mib"] = min((s[1] for s in samples if s[0] > hog_start), default=None)
summary["evictfs"] = fs_stats
# Faults on ordinary page cache (program text, libraries) evicted under pressure.
summary["faults"] = {k: vmstat(k) - faults0[k] for k in FAULT_KEYS}
summary["min_file_lru_mib"] = min((v for t, v in file_lru if t > hog_start), default=None)
# Steal time in USER_HZ ticks per second across all vCPUs (100 = one whole vCPU).
summary["steal_ticks_per_s"] = {"mean": round(statistics.mean(steal), 1) if steal else None,
                                "max": max(steal, default=None)}
with open(os.path.join(out_dir, "summary.json"), "w") as f:
    json.dump(summary, f, indent=1)
with open(os.path.join(out_dir, "timeline.csv"), "w") as f:
    f.write("t_s,cache_mib,memavailable_mib,anon_mib,requests,hits\n")
    per_s = {}
    for t, k in zip(t_ms, kinds):
        r = per_s.setdefault(t // 1000, [0, 0])
        r[0] += 1
        r[1] += k == 0
    for t, c, m, a in samples:
        r = per_s.get(int(t), [0, 0])
        f.write(f"{t},{c},{m},{a},{r[0]},{r[1]}\n")
for name in ("client0.bin", "client1.bin", "client2.bin", "client3.bin", "hog"):
    try:
        os.unlink(os.path.join(out_dir, name))
    except FileNotFoundError:
        pass
print(json.dumps(summary))
if summary["clients_alive"] != CLIENTS:
    raise RuntimeError("cache client failed, discard this run")
