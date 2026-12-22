"""The exact k nearest of a prepared dataset's queries, for k above the 100 that prepare.py keeps.

    python lab/vec/widetruth.py glove-1m 1000 [--nq 500]

Writes data/vec/<dataset>/gt<k>.i32 and gt<k>.f64 (nq x k, nearest first, ties to the lower id),
by the same method as prepare.py. pgbench.py reads them when its --k is above the dataset's gt_k.
"""
import argparse, sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, Dataset
from prepare import exact_gt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("k", type=int)
    ap.add_argument("--nq", type=int, default=500)
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    if ds.meta.get("metric", "cos") not in ("cos", "l2"):
        sys.exit("only cos (unit vectors) and l2 datasets")
    nq = min(a.nq, ds.nq)
    gt, gd = exact_gt(np.asarray(ds.base), ds.queries[:nq], k=a.k)
    if not np.array_equal(gt[:, :10], ds.gt[:nq, :10]):
        # (a tie at the 10th place can order two rows either way; more than a few is a fault)
        print(f"top 10 differs from gt.i32 for {int((gt[:, :10] != ds.gt[:nq, :10]).any(1).sum())} of {nq} queries")
    p = ROOT / a.dataset
    gt.tofile(p / f"gt{a.k}.i32")
    gd.tofile(p / f"gt{a.k}.f64")
    print(f"wrote {p}/gt{a.k}.i32: {nq} x {a.k}")


if __name__ == "__main__":
    main()
