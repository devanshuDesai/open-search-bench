"""The first level's width chosen per query, from the query's own unread norm.

The slack of the first level is |A_rest| * rho, and |A_rest| is known before the scan starts: a query with a long
tail leaves several times more survivors than one with a short tail (0 to 33% at 128 coordinates), so one width
for every query is wrong for most of them. Here the basis, the codes and the bound are the baseline's; the index
keeps the tail norm and the merged error norm at four cuts (96, 128, 160, 192), and each query reads up to the cut
that minimises its predicted cost.

The prediction is fitted at build on the 400 train queries the hill does not score: per cut,
    log(share of rows that survive) ~ a + b log|A_rest|^2 + c log|A|^2        (held-out R^2 about 0.6)
and the cut is the one with the least predicted (first level for every row) + (survivors' second level), summed over
the two price lists relative to a fixed 128. Nothing about the query's neighbours or distances is used: only A.

Why the bound holds: exactly the baseline's inequality with level ends (m, 256, 512, 768) instead of
(128, 256, 512, 768). The codes of [0, m) are the same int8 codes whatever m is; their error vector is the
concatenation of the stored pieces', so its norm is sqrt(sum of the pieces' squared norms) and Cauchy-Schwarz on
[0, m) gives |A[:m]| * that; the unread remainder has norm rho_m, stored per cut.

Inner loop: the baseline's (sdot over m codes, two numbers per row), with m fixed for the whole query. So that a
narrow query does not drag the unread columns through the cache, a list stores the cuts as column groups
[0,96) [96,128) [128,160) [160,192) and the first pass streams as many of them as the query asked for.
Index: 768 code bytes and 11 numbers a row (error and tail at four cuts, three later errors and tails) instead of 8.
"""
import numpy as np

import baseline
from hill import REGIMES

CUTS = (96, 128, 160, 192)


def first_two(s, A, an, m):
    """Lower bounds after reading [0, m) and after reading [m, 256)."""
    ends = list(s["ends"])
    i, j = ends.index(m), ends.index(256)
    e2 = s["err"] ** 2
    k1 = s["D"][:, :m] @ A[:m].astype(np.float32) + np.linalg.norm(A[:m]) * np.sqrt(e2[:, : i + 1].sum(1))
    k2 = k1 + s["D"][:, m:256] @ A[m:256].astype(np.float32) + np.linalg.norm(A[m:256]) * np.sqrt(e2[:, i + 1 : j + 1].sum(1))
    return (an + s["bn"] - 2 * (k1 + np.linalg.norm(A[m:]) * s["rho"][:, i]) - 1e-6,
            an + s["bn"] - 2 * (k2 + np.linalg.norm(A[256:]) * s["rho"][:, j]) - 1e-6, k2)


def features(A, an, m):
    return np.array([np.log((A[m:] ** 2).sum()), np.log(an), 1.0])


def predicted_cost(p, m, regime):
    dense, sparse, _ = REGIMES[regime]
    return (m + 16 + dense) + p * (256 - m + 16 + sparse)


def prepare(env, cuts=CUTS, fixed=None):
    """fixed: read up to this cut for every query (the like-for-like control for the rule)."""
    ends = np.array(sorted(set(cuts) | {256, 512, env.d}))
    s = baseline.prepare(env, levels=tuple(np.diff(ends, prepend=0)))
    del s["Y"]
    s["cuts"], s["fixed"] = cuts, fixed
    # Fit the survival model on the train queries the hill does not score (their true 10th distance is build-time data).
    Q = env.train_queries(500)[100:]
    F, P = np.zeros((len(Q), len(cuts), 3)), np.zeros((len(Q), len(cuts)))
    for qi, q in enumerate(Q):
        A = (q.astype(np.float64) - s["mu"]) @ s["P"]
        an, tau = (A**2).sum(), np.partition(env.true_d2(q), env.k - 1)[env.k - 1]
        for ci, m in enumerate(cuts):
            F[qi, ci], P[qi, ci] = features(A, an, m), (first_two(s, A, an, m)[0] <= tau).mean()
    s["coef"] = [np.linalg.lstsq(F[:, ci], np.log(P[:, ci] + 1e-4), rcond=None)[0] for ci in range(len(cuts))]
    s["ref"] = {r: predicted_cost(P[:, cuts.index(128)], 128, r).mean() for r in REGIMES}
    return s


def stages(env, s, q):
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    an = (A**2).sum()
    cost = [sum(predicted_cost(np.exp(features(A, an, m) @ s["coef"][ci]), m, r) / s["ref"][r] for r in REGIMES) for ci, m in enumerate(s["cuts"])]
    m = s["fixed"] or s["cuts"][int(np.argmin(cost))]
    lb1, lb2, known = first_two(s, A, an, m)
    out = [("i8", m + 16, lb1), ("i8", (256 - m) + 16, lb2)]
    for a, b in ((256, 512), (512, env.d)):
        i = list(s["ends"]).index(b)
        known = known + s["D"][:, a:b] @ A[a:b].astype(np.float32) + np.linalg.norm(A[a:b]) * s["err"][:, i]
        out.append(("i8", (b - a) + 16, an + s["bn"] - 2 * (known + np.linalg.norm(A[b:]) * s["rho"][:, i]) - 1e-6))
    return out
