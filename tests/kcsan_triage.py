"""Classify KCSAN reports in a diagnostic console log.

Usage: python3 kcsan_triage.py CONSOLE_LOG

Each report has two racing accesses. The first stack frame of each access
is the code that touched the memory. A report fails the run when either of
those frames belongs to the evictfs module. Reports whose racing frames are
both in the core kernel are listed. They are marked "via evictfs" when an
evictfs frame appears deeper in either stack, and do not fail the run.

Exit status: 0 when no report implicates evictfs code, 1 otherwise.
"""
from collections import Counter
import re
import sys

ACCESS = re.compile(r"^(read|write|read-write)( \(marked\))?( \(reordered\))? to ")
UNKNOWN = re.compile(r"^race at unknown origin, with ")
FRAME = re.compile(r"^ ([^\s+]+)\+0x[0-9a-f]+/0x[0-9a-f]+( \[(\S+)\])?")
SEP = "=" * 66


def reports(lines):
    block = None
    for line in lines:
        line = line.rstrip()
        if line.startswith("BUG: KCSAN:"):
            block = [line]
        elif block is not None:
            if line == SEP:
                yield block
                block = None
            else:
                block.append(line)
    if block is not None:
        yield block


def parse(block):
    title = block[0].removeprefix("BUG: KCSAN: ")
    accesses = []
    for line in block[1:]:
        if ACCESS.match(line) or UNKNOWN.match(line):
            accesses.append({"kind": line.split(" to ")[0], "frames": []})
        elif accesses and (m := FRAME.match(line)):
            accesses[-1]["frames"].append((m.group(1), m.group(3)))
    return title, accesses


def classify(accesses):
    tops = [a["frames"][0] for a in accesses if a["frames"]]
    if any(module == "evictfs" for _, module in tops):
        return "evictfs"
    if any(module == "evictfs" for a in accesses for _, module in a["frames"]):
        return "via-evictfs"
    return "vfs"


def main(path):
    with open(path, errors="replace") as f:
        found = [parse(b) for b in reports(f)]
    counts = Counter()
    failed = False
    for title, accesses in found:
        kind = classify(accesses)
        counts[(kind, title)] += 1
        if kind == "evictfs":
            failed = True
            print(f"FAIL KCSAN race in evictfs code: {title}")
            for a in accesses:
                top = ", ".join(f"{fn} [{m}]" if m else fn for fn, m in a["frames"][:4])
                print(f"    {a['kind']}: {top}")
    print(f"KCSAN reports: {len(found)}")
    for (kind, title), n in sorted(counts.items()):
        print(f"  {n:3d}  {kind:11s}  {title}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
