"""Approximate mode only (score with --probes): the baseline with a calibrated tail.

The proof assumes a row's unread coordinates point exactly along the query's: |A_rest| * rho.
Here that term is LAM * |A_rest| * rho. Not a bound: a row is lost if its tail is more aligned
with the query's than LAM *and* it was close enough to the threshold for that to matter.
LAM is fixed here; calibrating it at build time is the next experiment.
"""
import numpy as np

import baseline

LAM = 0.5
prepare = baseline.prepare


def stages(env, s, q, lam=None):
    lam = LAM if lam is None else lam
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    an, known, out = (A**2).sum(), 0.0, []
    for i, (a, b) in enumerate(zip(s["starts"], s["ends"])):
        known = known + s["D"][:, a:b] @ A[a:b].astype(np.float32) + np.linalg.norm(A[a:b]) * s["err"][:, i]
        out.append(("i8", (b - a) + 16, an + s["bn"] - 2 * (known + lam * np.linalg.norm(A[b:]) * s["rho"][:, i]) - 1e-6))
    return out
