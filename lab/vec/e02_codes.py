"""E02: bits per vector needed to PROVE a non-neighbour away, for several code designs.

All designs live in the PCA basis and certify with the same inequality
    <q, y> <= <q, yhat> + |q_coded| * |y_coded - yhat_coded| + |q_rest| * |y_rest|
(yhat = what the code reconstructs; the two norms on the right are stored per vector), so
    |q - y|^2 >= |q|^2 + |y|^2 - 2 * (that upper bound).
A base vector "survives" when this lower bound is still <= the true k-th distance.

Designs, at equal bits per vector:
  float      first B/32 coordinates as float32 (what Faiss Panorama reads)
  uN         first B/N coordinates, N-bit uniform scalar quantizer scaled to each coordinate's sigma
  waterfill  bits per coordinate by reverse water-filling on the PCA spectrum (0..8 bits)

Usage: python -I lab/vec/e02_codes.py cohere-100k [nq]
"""
import sys

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
from e01_bounds import pca

BUDGETS = [128, 256, 512, 1024, 2048]
# Step of the MSE-optimal uniform quantizer for a unit Gaussian, by bits (Max 1960; 8 bits: numeric).
STEP = {1: 1.596, 2: 0.996, 3: 0.586, 4: 0.335, 5: 0.188, 6: 0.104, 7: 0.057, 8: 0.031}


def quantize(Y, sigma, bits):
    """Reconstruction of Y's columns under per-column uniform quantizers; bits[j] == 0 leaves zeros."""
    out = np.zeros_like(Y)
    for b in np.unique(bits[bits > 0]):
        cols = np.flatnonzero(bits == b)
        step = STEP[int(b)] * sigma[cols]
        half = 2 ** (int(b) - 1)
        code = np.clip(np.floor(Y[:, cols] / step), -half, half - 1)
        out[:, cols] = (code + 0.5) * step
    return out


def waterfill(lam, budget):
    """Integer bits per coordinate (0..8) minimizing Gaussian distortion for a total budget: greedy on marginal gain."""
    bits = np.zeros(len(lam), dtype=np.int64)
    # share of a coordinate's variance removed by its next bit
    gain =np.array([1 - 0.3634, 0.3634 - 0.1188, 0.1188 - 0.03744, 0.03744 - 0.01154, 0.01154 - 0.00349,
                     0.00349 - 0.00104, 0.00104 - 0.000304, 0.000304 - 0.0000874])  # Max's uniform-quantizer MSEs
    for _ in range(budget):
        g = np.where(bits < 8, lam * gain[np.minimum(bits, 7)], -1)
        j = int(np.argmax(g))
        bits[j] += 1
    return bits


def survivors(Y, Yhat, coded, Q, tau):
    yn = (Y.astype(np.float64) ** 2).sum(1)
    err = np.sqrt(((Y[:, coded] - Yhat[:, coded]).astype(np.float64) ** 2).sum(1))
    rest = np.sqrt(np.maximum(yn - (Y[:, coded].astype(np.float64) ** 2).sum(1), 0))
    qc = np.sqrt((Q[:, coded].astype(np.float64) ** 2).sum(1))
    qr = np.sqrt(np.maximum((Q.astype(np.float64) ** 2).sum(1) - qc ** 2, 0))
    ub = Yhat[:, coded] @ Q[:, coded].T + err[:, None] * qc[None, :] + rest[:, None] * qr[None, :]
    lb = (Q.astype(np.float64) ** 2).sum(1)[None, :] + yn[:, None] - 2 * ub
    return (lb <= tau[None, :]).mean(0)


def main():
    ds = Dataset(sys.argv[1])
    nq = int(sys.argv[2]) if len(sys.argv) > 2 else 100
    X, Q = np.asarray(ds.base), ds.queries[:nq]
    mu, P, lam = pca(X)
    Y, Qy = (X - mu) @ P, (Q - mu) @ P
    sigma = np.sqrt(lam).astype(np.float32)
    tau = ds.gt_d[:nq, 9] * (1 + 1e-9)
    d = ds.d
    for B in BUDGETS:
        designs = {"float": np.where(np.arange(d) < B // 32, 32, 0)}
        for n in (1, 2, 4, 8):
            designs[f"u{n}"] = np.where(np.arange(d) < B // n, n, 0)
        designs["waterfill"] = waterfill(lam, B)
        for name, bits in designs.items():
            coded = np.flatnonzero(bits > 0)
            if len(coded) == 0:
                continue
            Yhat = Y if name == "float" else quantize(Y, sigma, bits)
            s = survivors(Y, Yhat, coded, Qy, tau)
            log("e02_codes", ds.name, bits=B, design=name, coded_dims=len(coded), max_bits=int(bits.max()),
                surv_mean=f"{s.mean():.5f}", surv_p90=f"{np.quantile(s, .9):.5f}")


if __name__ == "__main__":
    main()
