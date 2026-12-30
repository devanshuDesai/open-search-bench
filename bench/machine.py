"""The rest of the machine during one run (write-path Task 10 U9): the CPU seconds other processes used, from a
`ps -A -o pid=,ppid=,time=,comm=` snapshot before the run and one after, vm_stat's counters' change, and the load, swap and
free memory at each end.

A process counts when it is in both snapshots under the same pid and name: the run's client starts after the first and is gone
by the second, and its server (the postmaster `--exclude-tree` names, and every child of it) is left out. corespotlightd,
contactsd and the like ran a core or more during timed runs: in u9x-staticp60k the two runs whose static p50 sat 6% high had
others at 0.81 and 1.57 cores, the eight others 0.22-0.73. `writepath.sh` writes this beside each record, and `pertask.sh`
runs again a run whose others used more than its quiet limit.

    python -m bench.machine --ps0 F --ps1 F --wall S [--vm0 F --vm1 F] [--exclude-tree PID]   # JSON on stdout
    python -m bench.machine --quiet CORES [--pageins RATE] [--compressions RATE] < machine.json  # exit 0 quiet, 1 disturbed
"""

from __future__ import annotations

import argparse
import json
import re
import sys

VM_KEYS = ("Pageins", "Pageouts", "Swapins", "Swapouts", "Decompressions", "Compressions")


def cpu_seconds(t: str) -> float:
    """ps's TIME column: [[dd-]hh:]mm:ss.ss."""
    s = 0.0
    for part in t.replace("-", ":").split(":"):
        s = s * 60 + float(part)
    return s


def snapshot(text: str) -> dict[tuple[int, str], tuple[int, float]]:
    """(pid, name) -> (ppid, CPU seconds), from `ps -A -o pid=,ppid=,time=,comm=`."""
    out = {}
    for line in text.splitlines():
        f = line.split(None, 3)
        if len(f) == 4:
            out[(int(f[0]), f[3].strip())] = (int(f[1]), cpu_seconds(f[2]))
    return out


def others(before: str, after: str, exclude_tree: int | None = None) -> tuple[float, list[tuple[str, float]]]:
    """The CPU seconds processes in both snapshots used between them, but the excluded tree's, and the busiest four."""
    a, b = snapshot(before), snapshot(after)
    used = []
    for key in a.keys() & b.keys():
        ppid = b[key][0]
        if exclude_tree is not None and exclude_tree in (key[0], ppid):
            continue
        d = b[key][1] - a[key][1]
        if d > 0:
            used.append((key[1].rsplit("/", 1)[-1], round(d, 2)))
    used.sort(key=lambda x: -x[1])
    return round(sum(d for _, d in used), 2), used[:4]


def vm_counters(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        m = re.match(r'"?([^":]+)"?:\s+(\d+)\.', line)
        if m:
            out[m.group(1).strip()] = int(m.group(2))
    return out


def state(vm: str) -> dict:
    """Load, swap and free memory from a vm snapshot: vm_stat's output, then `sysctl vm.loadavg vm.swapusage`."""
    out = {}
    page = re.search(r"page size of (\d+) bytes", vm)
    free = vm_counters(vm).get("Pages free")
    if page and free is not None:
        out["free_mb"] = round(free * int(page.group(1)) / 2**20)
    m = re.search(r"vm\.loadavg: \{ ([\d.]+) ([\d.]+) ([\d.]+) \}", vm)
    if m:
        out["load"] = [float(x) for x in m.groups()]
    m = re.search(r"vm\.swapusage: total = ([\d.]+)M\s+used = ([\d.]+)M", vm)
    if m:
        out["swap_used_mb"], out["swap_total_mb"] = round(float(m.group(2))), round(float(m.group(1)))
    return out


def report(before: str, after: str, wall_s: float, vm0: str | None = None, vm1: str | None = None, exclude_tree: int | None = None) -> dict:
    total, top = others(before, after, exclude_tree)
    rec = {"other_cpu_s": total, "wall_s": wall_s, "other_cores": round(total / wall_s, 3) if wall_s > 0 else None, "top": top}
    if vm0 is not None and vm1 is not None:
        a, b = vm_counters(vm0), vm_counters(vm1)
        rec["vm_pages"] = {k.lower(): b[k] - a[k] for k in VM_KEYS if k in a and k in b}
        rec["before"], rec["after"] = state(vm0), state(vm1)
    return rec


def quiet(rec: dict, cores: float, pageins_per_s: float | None = None, compressions_per_s: float | None = None) -> bool:
    """Other processes used at most `cores` on average and, each when given, pages came in from disk at most `pageins_per_s`
    a second and the memory compressor took at most `compressions_per_s` pages a second. Page-ins: across 83 runs the median
    was 228 a second, and the runs over 900 were the outliers of their sets (flush_small's p99 of 228 ms against 17, static
    fresh p50 +3%, vacuum_noop +1.5%). Compressions: across 197 runs the median was 179 a second and the 90th percentile
    1,868; static's first run of t10-final-10 began with 117 MB free, compressed 1,145 a second and read fresh p99 +3%, and
    across 43 bulk delete runs the share of slow VACUUMs went with the rate (r +0.51). A report without a counter asked
    for is not quiet."""
    if rec.get("other_cores") is None or rec["other_cores"] > cores:
        return False
    vm, wall = rec.get("vm_pages") or {}, rec.get("wall_s")
    for key, limit in (("pageins", pageins_per_s), ("compressions", compressions_per_s)):
        if limit is not None and (vm.get(key) is None or not wall or vm[key] / wall > limit):
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bench.machine")
    ap.add_argument("--ps0")
    ap.add_argument("--ps1")
    ap.add_argument("--vm0")
    ap.add_argument("--vm1")
    ap.add_argument("--wall", type=float)
    ap.add_argument("--exclude-tree", type=int)
    ap.add_argument("--quiet", type=float, metavar="CORES", help="read a report on stdin: exit 0 if the others used at most CORES, else 1")
    ap.add_argument("--pageins", type=float, metavar="RATE", help="with --quiet: and pages came in at most RATE a second")
    ap.add_argument("--compressions", type=float, metavar="RATE", help="with --quiet: and the compressor took at most RATE pages a second")
    a = ap.parse_args(argv)
    if a.quiet is not None:
        return 0 if quiet(json.load(sys.stdin), a.quiet, a.pageins, a.compressions) else 1
    read = lambda p: open(p).read() if p else None  # noqa: E731
    print(json.dumps(report(read(a.ps0), read(a.ps1), a.wall, read(a.vm0), read(a.vm1), a.exclude_tree)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
