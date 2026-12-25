"""A flat spectrum from Cohere (round 15, objection: "calipers is fast only because embeddings put most of their
variance in a few directions; on vectors whose variance is spread evenly it loses to a graph").

From the first N rows of a cosine dataset (the raw rows are pre-shuffled, so a prefix is a fair sample):
  plain  OUT_PLAIN: those rows as they are, with their own exact ground truth. base.f32 and queries.f32 are
         links to the source's files (Dataset maps only the first N rows), so the copy costs no disk.
  white  OUT_WHITE: each row less the rows' mean, turned onto the rows' principal axes, each axis scaled by
         1 / sqrt(its variance) ** ALPHA (ALPHA 1: every axis the same variance), then unit length again. The
         queries take the same map, fitted on the base rows only. Exact ground truth by prepare.exact_gt.

For both, the script prints how the variance spreads (the share in the first 64, 128 and 256 principal axes
of the rows, fitted again on the output) and how far apart the rows are (the median distance to the 10th
nearest row against the median distance to a random row: near 1, every row is about as far as any other).

    python -I lab/vec/whiten.py [--src cohere-1m] [--n 500000] [--alpha 1.0]
"""
import argparse, json, os, sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, Dataset
from prepare import exact_gt


def unit(x):
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), np.finfo(np.float32).tiny)


def moments(x, chunk=50_000):
    """Mean and covariance of the rows, in float64."""
    mean = np.zeros(x.shape[1])
    for s in range(0, len(x), chunk):
        mean += x[s : s + chunk].astype(np.float64).sum(0)
    mean /= len(x)
    cov = np.zeros((x.shape[1], x.shape[1]))
    for s in range(0, len(x), chunk):
        b = x[s : s + chunk].astype(np.float64) - mean
        cov += b.T @ b
    return mean, cov / (len(x) - 1)


def spread(name, base, queries, gt_d, rng):
    _, cov = moments(base[rng.choice(len(base), min(len(base), 100_000), replace=False)])
    lam = np.sort(np.linalg.eigvalsh(cov))[::-1]
    share = {k: float(lam[:k].sum() / lam.sum()) for k in (64, 128, 256)}
    q = queries[: len(gt_d)].astype(np.float64)
    r = base[rng.integers(0, len(base), (len(q), 50))].astype(np.float64)
    rand = np.median(((r - q[:, None, :]) ** 2).sum(2))
    contrast = float(np.median(gt_d[:, 9]) / rand)
    print(f"{name}: variance in the first 64/128/256 axes {share[64]:.3f}/{share[128]:.3f}/{share[256]:.3f}; "
          f"median squared distance to the 10th nearest / to a random row {contrast:.3f}", flush=True)
    return share, contrast


def write(out, base, queries, meta, src=None):
    out.mkdir(parents=True, exist_ok=True)
    if src is None:
        np.ascontiguousarray(base, dtype=np.float32).tofile(out / "base.f32")
        np.ascontiguousarray(queries, dtype=np.float32).tofile(out / "queries.f32")
    else:
        for f in ("base.f32", "queries.f32"):
            if not (out / f).exists():
                os.symlink(Path("..") / src / f, out / f)
    gt, gd = exact_gt(base, queries)
    gt.tofile(out / "gt.i32")
    gd.tofile(out / "gt.f64")
    (out / "meta.json").write_text(json.dumps(meta))
    return gd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="cohere-1m")
    ap.add_argument("--n", type=int, default=500_000)
    ap.add_argument("--alpha", type=float, default=1.0)
    ap.add_argument("--plain-out")
    ap.add_argument("--white-out")
    ap.add_argument("--nq", type=int, default=0, help="only this many queries (a smoke test)")
    a = ap.parse_args()
    src = Dataset(a.src)
    if src.meta["metric"] != "cos":
        sys.exit("the source must be a cosine dataset")
    n, k = a.n, a.n // 1000
    plain_out = ROOT / (a.plain_out or f"{a.src.split('-')[0]}-{k}k")
    white_out = ROOT / (a.white_out or f"{a.src.split('-')[0]}-{k}k-white" + ("" if a.alpha == 1 else f"{a.alpha:g}"))
    base = np.asarray(src.base[:n], dtype=np.float32)
    queries = src.queries[: a.nq or src.nq].astype(np.float32)
    rng = np.random.default_rng(0)
    meta = {"n": n, "d": src.d, "nq": len(queries), "metric": "cos", "gt_k": 100, "derived": f"first {n} rows of {a.src}"}
    if a.nq and not (a.plain_out and a.white_out):
        sys.exit("--nq makes a smoke test: give --plain-out and --white-out under scratch names")
    if a.nq or not (plain_out / "gt.i32").exists():
        gd = write(plain_out, base, queries, meta, src=None if a.nq else a.src)
    else:
        gd = Dataset(plain_out.name).gt_d
    spread(plain_out.name, base, queries, gd, rng)
    mean, cov = moments(base)
    lam, vec = np.linalg.eigh(cov)
    print(f"source eigenvalues: largest {lam[-1]:.3e}, median {np.median(lam):.3e}, smallest {lam[0]:.3e}", flush=True)
    m = vec * (np.maximum(lam, lam[-1] * 1e-9) ** (-a.alpha / 2))  # (d x d: rotate, then scale each axis)
    white = np.empty_like(base)
    for s in range(0, n, 50_000):
        white[s : s + 50_000] = unit((base[s : s + 50_000].astype(np.float64) - mean) @ m)
    wq = unit((queries.astype(np.float64) - mean) @ m).astype(np.float32)
    del base
    meta = {**meta, "derived": f"first {n} rows of {a.src}, whitened (alpha {a.alpha:g}) and unit length: whiten.py"}
    gd = write(white_out, white, wq, meta)
    spread(white_out.name, white, wq, gd, rng)


if __name__ == "__main__":
    main()
