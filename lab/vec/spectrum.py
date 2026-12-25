"""How much of each data set's variance lies in a few directions (JOURNAL, flat spectrum).

calipers reads short codes of the leading directions of the rows' covariance first, so it gains most
where a few directions hold most of the variance. flat.sh compared it with HNSW on Cohere 500k as
it is, whitened halfway, and whitened in full (every direction the same variance). This script puts
the other data sets on the same scale, so a reader can see where theirs falls:

- share64: the variance in the 64 leading directions, over the total;
- share_d12: the same for the leading twelfth of the dimensions (64 of 768), which compares sets of
  other dimensions fairly;
- eff_dims: the participation ratio (sum of the eigenvalues)^2 / (sum of their squares), the number
  of equal directions that would give the same spread (d for a flat spectrum);
- axes50, axes90: how many leading directions hold half, and nine tenths, of the variance;
- contrast: the median, over 200 queries, of the squared distance to the 10th nearest row over the
  median squared distance to 50 random rows (lower: the neighbours stand out more).

Rows are made unit length for a cosine set. A sample of 100,000 rows gives the covariance.

Usage: .venv/bin/python -I lab/vec/spectrum.py cohere-1m glove-1m sift-500k ...
One "spectrum" row per set goes to log.tsv.
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log


def unit(x):
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), np.finfo(np.float32).tiny)


def stats(name, rng):
    ds = Dataset(name)
    cos = ds.meta.get("metric") == "cos"
    pick = np.sort(rng.choice(ds.n, min(ds.n, 100_000), replace=False))
    x = np.asarray(ds.base[pick], dtype=np.float64)
    if cos:
        x = unit(x)
    x -= x.mean(0)
    lam = np.clip(np.sort(np.linalg.eigvalsh(x.T @ x / (len(x) - 1)))[::-1], 0, None)
    total = lam.sum()
    cum = np.cumsum(lam) / total
    d12 = max(1, round(ds.d / 12))
    q = np.asarray(ds.queries[:200], dtype=np.float64)
    nth = np.asarray(ds.base[ds.gt[:200, 9]], dtype=np.float64)
    r = np.asarray(ds.base[rng.integers(0, ds.n, 200 * 50)], dtype=np.float64)
    if cos:
        q, nth, r = unit(q), unit(nth), unit(r)
    r = r.reshape(200, 50, ds.d)
    d10 = ((nth - q) ** 2).sum(1)
    drand = np.median(((r - q[:, None, :]) ** 2).sum(2), axis=1)
    out = dict(d=ds.d, metric=ds.meta.get("metric"), share64=f"{cum[min(64, ds.d) - 1]:.3f}", share_d12=f"{cum[d12 - 1]:.3f}",
               d12=d12, eff_dims=f"{total ** 2 / (lam ** 2).sum():.1f}", axes50=int(np.searchsorted(cum, 0.5) + 1),
               axes90=int(np.searchsorted(cum, 0.9) + 1), contrast=f"{np.median(d10 / drand):.3f}")
    print(f"{name:20s} " + " ".join(f"{k}={v}" for k, v in out.items()), flush=True)
    log("spectrum", name, **out)


def main():
    rng = np.random.default_rng(12)
    for name in sys.argv[1:] or ["cohere-1m", "glove-1m", "sift-500k"]:
        try:
            stats(name, rng)
        except (OSError, ValueError) as e:  # (a set whose rows are not on disk)
            print(f"{name:20s} skipped: {e}", flush=True)


if __name__ == "__main__":
    main()
