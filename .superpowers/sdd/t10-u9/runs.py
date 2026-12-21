"""Task 10 U9: per-run statistics of one campaign's group, in start order, to look at A/A noise.

    uv run --offline python .superpowers/sdd/t10-u9/runs.py <campaign> <group> [--dir DIR]

One line per record: start time, set, pair, role, binary, duration, and for each path of the group its statistic and
observation count; then per pair q = second / first-role statistic (base/head for A/A as pertask reads it), and the
per-repetition p50 of each split (insert's reps; a split's observations cut into `reps` equal slices otherwise).
"""

import argparse
import datetime
import sys

import numpy as np

from bench import pertask


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("campaign")
    ap.add_argument("group")
    ap.add_argument("--dir", default=pertask.LOGS)
    ap.add_argument("--slices", type=int, default=0, help="also print each split's p50 over this many equal slices of the run")
    a = ap.parse_args()
    recs = sorted(pertask.load(a.dir, a.campaign, a.group), key=lambda r: r["started"])
    paths = [p for p in pertask.PATHS if p.group == a.group]
    by = {}
    for r in recs:
        lab = r["labels"]
        t = datetime.datetime.fromtimestamp(r["started"]).strftime("%H:%M:%S")
        cells = []
        for p in paths:
            xs = pertask.observations(r, p)
            v = pertask.statistic(xs, p.stat) if xs else float("nan")
            by[(lab["set"], int(lab["pair"]), lab["role"], p.key, p.stat)] = v
            cells.append(f"{p.key}:{p.stat}={v:9.1f}")
        print(f"{t} {lab['set']:4} {lab['pair']:>2} {lab['role']:4} {r['binary']:8} {r['ended'] - r['started']:6.1f}s  " + "  ".join(cells))
        if a.slices:
            for p in paths:
                if p.stat != "p50":
                    continue
                xs = pertask.observations(r, p)
                k = len(xs) // a.slices
                print(f"      {p.key} p50 by slice: " + " ".join(f"{np.percentile(xs[i * k:(i + 1) * k], 50):7.1f}" for i in range(a.slices)))
    for s in ("aa", "head"):
        for p in paths:
            qs = []
            for k in range(1, 11):
                b, h = by.get((s, k, "base", p.key, p.stat)), by.get((s, k, "head", p.key, p.stat))
                if b is not None and h is not None:
                    qs.append(h / b)
            if qs:
                print(f"{s:4} {p.key}:{p.stat} q (head/base per pair): " + " ".join(f"{x:.4f}" for x in qs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
