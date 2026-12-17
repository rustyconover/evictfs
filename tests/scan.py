"""Scan resistance. Run on a fresh 64-file mount.

Sixteen files are reread after every run of new files that are written once
and never opened again. Plain least-recently-released order evicts the hot
files once more than 48 new files separate two rereads. A second chance for
reopened files keeps them up to about twice that, and no further.
"""
import os
import sys

from common import build, publish, reclaim, stats

os.chdir(sys.argv[1])
FILES, HOT = 64, 16
assert os.statvfs(".").f_ffree == FILES


def fill(name):
    fd = build()
    assert os.write(fd, name.encode()) == len(name)
    publish(fd, name)
    os.close(fd)


def reread():
    hits = 0
    for h in range(HOT):
        name = f"hot{h}"
        try:
            fd = os.open(name, os.O_RDONLY)
        except FileNotFoundError:
            fill(name)
            continue
        assert os.read(fd, 64) == name.encode()
        os.close(fd)
        hits += 1
    return hits


seq = 0


def scan(count):
    global seq
    for _ in range(count):
        seq += 1
        fill(f"once{seq}")


for h in range(HOT):
    fill(f"hot{h}")
assert reread() == HOT
start = stats()
for _ in range(20):
    scan(FILES)
    assert reread() == HOT
end = stats()
assert end["evictions"] - start["evictions"] >= 20 * FILES - FILES, (start, end)
assert end["second_chances"] > start["second_chances"], (start, end)
print(f"PASS {HOT} reread files survive 20 runs of {FILES} files written once "
      f"({end['second_chances'] - start['second_chances']} second chances)")

# A second chance is not a pin. A long enough run evicts the hot files too.
scan(2 * FILES)
assert reread() == 0
print(f"PASS a run of {2 * FILES} new files still evicts the reread ones")

# Reclaim passes over referenced objects once, then evicts them.
assert reread() == HOT
reclaim()
assert stats()["idle_files"] == 0, stats()
assert os.listdir(".") == []
print("PASS reclaim evicts reread files after one pass")
