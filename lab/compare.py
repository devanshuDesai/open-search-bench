"""Runs bitbm25's lab and native Tantivy on the same index pair and query file; prints one Markdown table.

    uv run python lab/compare.py <bitbm25 index> <tantivy index dir> <queries.tsv> [reps]

Both tools time each query (best of `reps` passes) and count instructions per query; this script
pairs them per workload and per query. Ratios are Tantivy over bitbm25 (above 1: bitbm25 is faster):
of the totals, and the geometric mean of the per-query ratios, which a few heavy queries can't sway.
The binaries default to ../bitbm25 and baselines/tantivy-native release builds; LAB and TANTIVY
override them, and K sets the top-k size for both.
"""

import math
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAB = os.environ.get("LAB", str(ROOT.parent / "bitbm25/target/release/examples/lab"))
TANTIVY = os.environ.get("TANTIVY", str(ROOT / "baselines/tantivy-native/target/release/tantivy-lab"))


def bench(binary, index, queries, reps):
    """(per-workload rows {(kind, mode): {...}}, per-query times {(kind, mode, i): ms})"""
    with tempfile.NamedTemporaryFile(suffix=".tsv") as dump:
        out = subprocess.run([binary, "bench", index, queries, str(reps)], env={**os.environ, "DUMP": dump.name},
                             check=True, capture_output=True, text=True).stdout
        times = {}
        for line in open(dump.name):
            kind, mode, i, ms = line.split("\t")
            times[(kind, mode, int(i))] = float(ms)
    rows = {}
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 10 and f[1] in ("top", "count"):
            rows[(f[0], f[1])] = {"n": int(f[2]), "mean": float(f[4]), "p50": float(f[5]), "p99": float(f[7]), "kinstr": float(f[8])}
    return rows, times


def main():
    index, tantivy_index, queries = sys.argv[1:4]
    reps = sys.argv[4] if len(sys.argv) > 4 else "5"
    ours, our_times = bench(LAB, index, queries, reps)
    theirs, their_times = bench(TANTIVY, tantivy_index, queries, reps)
    print(f"| workload | queries | bitbm25 ms total | Tantivy ms total | ratio of totals | geomean ratio | median us (b / T) | p99 ms (b / T) | k-instr (b / T) | bitbm25 faster on |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for key in ours:
        if key not in theirs:
            continue
        o, t = ours[key], theirs[key]
        pairs = [(our_times[q], their_times[q]) for q in our_times if q[:2] == key and q in their_times]
        wins = sum(a < b for a, b in pairs)
        total_o, total_t = sum(a for a, _ in pairs), sum(b for _, b in pairs)
        geo = math.exp(sum(math.log(max(b, 1e-6) / max(a, 1e-6)) for a, b in pairs) / len(pairs))
        print(f"| {key[0]} {key[1]} | {o['n']} | {total_o:.1f} | {total_t:.1f} | {total_t / total_o:.2f} | {geo:.2f} | "
              f"{o['p50'] * 1e3:.0f} / {t['p50'] * 1e3:.0f} | {o['p99']:.2f} / {t['p99']:.2f} | "
              f"{o['kinstr']:.0f} / {t['kinstr']:.0f} | {wins}/{len(pairs)} |")


if __name__ == "__main__":
    main()
