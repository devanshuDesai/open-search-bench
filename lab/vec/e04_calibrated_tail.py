"""E04: in approximate mode, how much does proving cost, and what does a calibrated tail buy?

Approximate search scans the p nearest lists. The rows there are the ones most like the query, so
they are the hardest to prove out: the worst-case tail term |A_rest| * rho assumes the unread part
of a row points exactly along the query's. A calibrated scan uses lam * |A_rest| * rho instead,
lam < 1: no longer a proof, a row is lost when its tail is more aligned with the query's than lam.

For each lam: the share of scanned rows that survive each level (what the scan pays for), and the
recall kept of what the lists hold (true top-10 rows in the scanned lists that are not dismissed).
lam is also fitted the way the index could do it at build time: the q-quantile of tail cosines
between sampled rows and their own nearest neighbours.

Usage: python -I lab/vec/e04_calibrated_tail.py cohere-100k [probes]
"""
import sys

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
sys.path.insert(0, __file__.rsplit("/", 1)[0] + "/ideas")
import baseline
from common import ROOT, log
from hill import Env


def main():
    name, probes = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 64
    env = Env(name)
    s = baseline.prepare(env)
    kd = ROOT / name / "kernel"
    assign = np.fromfile(kd / "assign.i32", dtype=np.int32)
    cent = np.fromfile(kd / "cent.f32", dtype=np.float32).reshape(-1, env.d)
    Y, ends = s["Y"], s["ends"]
    lams = (1.0, 0.8, 0.6, 0.5, 0.4, 0.3, 0.2)
    alive = np.zeros((len(lams), len(ends)))  # rows entering level i + 1... share of scanned rows alive after level i
    kept = np.zeros(len(lams))
    scanned = held = 0
    qs = env.queries("train", 200)
    for qi in qs:
        q = env.ds.queries[qi]
        A = (q.astype(np.float64) - s["mu"]) @ s["P"]
        near = np.argsort(((cent - A.astype(np.float32)) ** 2).sum(1))[:probes]
        rows = np.flatnonzero(np.isin(assign, near))
        true = env.true_d2(q)[rows]
        tau = np.partition(true, env.k - 1)[env.k - 1]
        top = np.argsort(true)[: env.k]
        an, known = (A**2).sum(), 0.0
        ok = np.ones((len(lams), len(rows)), dtype=bool)
        for i, (a, b) in enumerate(zip(s["starts"], ends)):
            known = known + s["D"][rows, a:b] @ A[a:b].astype(np.float32) + np.linalg.norm(A[a:b]) * s["err"][rows, i]
            for j, lam in enumerate(lams):
                ok[j] &= an + s["bn"][rows] - 2 * (known + lam * np.linalg.norm(A[b:]) * s["rho"][rows, i]) <= tau
                alive[j, i] += ok[j].sum()
        kept += ok[:, top].sum(1)
        scanned += len(rows)
        held += env.k
    # What the index could measure at build time: tail cosines between rows and their own neighbours.
    rng = np.random.default_rng(0)
    sample = rng.choice(env.n, 300, replace=False)
    cos = []
    for r in sample:
        d2 = ((Y - Y[r]) ** 2).sum(1)
        nb = np.argsort(d2)[1 : env.k + 1]
        b = ends[0]
        cos += list((Y[nb, b:] @ Y[r, b:]) / (np.linalg.norm(Y[nb, b:], axis=1) * np.linalg.norm(Y[r, b:]) + 1e-30))
    cos = np.array(cos)
    log("e04_calibrated_tail", name, probes=probes, rows_scanned=f"{scanned / len(qs):.0f}",
        neighbour_tail_cos=" ".join(f"q{int(p * 1000)}={np.quantile(cos, p):.3f}" for p in (0.5, 0.9, 0.99, 0.999, 1.0)))
    for j, lam in enumerate(lams):
        log("e04_calibrated_tail", name, probes=probes, lam=lam, kept=f"{kept[j] / held:.4f}",
            alive_after=" ".join(f"{v / scanned:.4f}" for v in alive[j]))


if __name__ == "__main__":
    main()
