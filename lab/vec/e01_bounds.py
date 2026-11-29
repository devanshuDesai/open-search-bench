"""E01: how much of a vector must be read to PROVE it is not a top-k neighbour?

Rotate by PCA (after centering), then for a prefix of m coordinates use the deterministic bound
    |q - x|^2 >= |q_p - x_p|^2 + (|q_t| - |x_t|)^2        (p = first m coords, t = the rest)
and count the share of base vectors whose bound stays at or below the true k-th distance (the
"survivors" that need more coordinates). Also the energy spectrum, and the same with no rotation.

Usage: python -I lab/vec/e01_bounds.py cohere-100k [nq]
"""
import sys

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log

MS = [8, 16, 32, 48, 64, 96, 128, 192, 256, 384, 512]


def pca(x, sample=200_000):
    s = np.asarray(x[:sample], dtype=np.float64)
    mu = s.mean(0)
    w, v = np.linalg.eigh(np.cov((s - mu).T))
    order = np.argsort(w)[::-1]
    return mu.astype(np.float32), v[:, order].astype(np.float32), w[order]


def survivors(Y, Q, tau, ms):
    """Share of rows of Y whose prefix bound is <= tau[q], per (m, query)."""
    n, d = Y.shape
    cy = np.concatenate([np.zeros((n, 1)), np.cumsum(Y.astype(np.float64) ** 2, 1)], 1)  # |y[:m]|^2
    cq = np.concatenate([np.zeros((len(Q), 1)), np.cumsum(Q.astype(np.float64) ** 2, 1)], 1)
    out, dot, prev = [], np.zeros((n, len(Q))), 0
    for m in ms:
        dot += Y[:, prev:m] @ Q[:, prev:m].T
        prev = m
        pre = cy[:, m : m + 1] + cq[None, :, m] - 2 * dot
        tail = (np.sqrt(np.maximum(cy[:, -1:] - cy[:, m : m + 1], 0)) - np.sqrt(np.maximum(cq[None, :, -1] - cq[None, :, m], 0))) ** 2
        out.append(((pre + tail) <= tau[None, :]).mean(0))
    return np.array(out)  # len(ms) x nq


def main():
    ds = Dataset(sys.argv[1])
    nq = int(sys.argv[2]) if len(sys.argv) > 2 else 100
    X, Q = np.asarray(ds.base), ds.queries[:nq]
    mu, P, w = pca(X)
    energy = np.cumsum(w) / w.sum()
    mean_share = float((mu.astype(np.float64) ** 2).sum() / (X[:20000].astype(np.float64) ** 2).sum(1).mean())
    print(f"mean vector holds {mean_share:.3f} of |x|^2; k-th dist^2 median {np.median(ds.gt_d[:nq, 9]):.3f}")
    Y, Qy = (X - mu) @ P, (Q - mu) @ P
    for k in (10, 100):
        tau = ds.gt_d[:nq, k - 1] * (1 + 1e-9)
        s_pca = survivors(Y, Qy, tau, MS)
        s_raw = survivors(X, Q, tau, MS)
        for i, m in enumerate(MS):
            log("e01_bounds", ds.name, k=k, m=m, energy=round(float(energy[m - 1]), 4),
                surv_pca_mean=f"{s_pca[i].mean():.5f}", surv_pca_p90=f"{np.quantile(s_pca[i], .9):.5f}",
                surv_raw_mean=f"{s_raw[i].mean():.5f}")


if __name__ == "__main__":
    main()
