"""Task 10 U9: CPU seconds used by processes other than a run's own, between two `ps -A -o pid=,time=,comm=` snapshots taken
before and after the run. A run's server and client start after the first snapshot and are gone by the second, so the sum over
processes present in both is the rest of the machine's use. Usage: othercpu.py <before> <after> <wall seconds>"""
import sys


def secs(t: str) -> float:
    parts = [float(x) for x in t.replace("-", ":").split(":")]
    s = 0.0
    for p in parts:
        s = s * 60 + p
    return s


def snap(path: str) -> dict:
    out = {}
    for line in open(path):
        f = line.split(None, 2)
        if len(f) == 3:
            out[(f[0], f[2].strip())] = secs(f[1])
    return out


a, b, wall = snap(sys.argv[1]), snap(sys.argv[2]), float(sys.argv[3])
deltas = sorted(((b[k] - a[k], k[1]) for k in a.keys() & b.keys() if b[k] > a[k]), reverse=True)
total = sum(d for d, _ in deltas)
top = ", ".join(f"{c.rsplit('/', 1)[-1][:28]} {d:.1f}" for d, c in deltas[:4])
print(f"other_cpu_s={total:.1f} cores={total / wall:.2f} top: {top}")
