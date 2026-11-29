"""E03: how many lists does each query really need?

The scan inside a list is exact, so a query's recall after its p nearest lists is the share of its
true top 10 that live in those lists, and the k-th distance found so far is known exactly. That
makes every stopping rule cheap to replay from the ground truth and the partition alone.

Rules compared, at equal mean recall, by rows scanned:
  fixed     the same number of lists for every query
  ratio     stop when the next centroid is (1 + e) times farther than the nearest (SPANN's rule)
  kth       stop when the next centroid's squared distance exceeds e times the k-th found
  plane     stop when the next list's bisector distance exceeds e times the k-th distance found:
            every row of list j is at least h_j = max_i (d(q,c_j)^2 - d(q,c_i)^2) / (2 |c_j - c_i|)
            away (it is on j's side of every bisector), a certified bound; e = 1 skips with proof
  gain      stop when the recall the next list is expected to add, per row it would cost, falls
            below a common level: the expectation is a table over (how many lists so far, the
            plane ratio), filled from the calibration queries. Equal marginal gain across queries
            is what minimizes rows for a mean recall.

Each rule's threshold is set on half the queries to reach a target mean recall and scored on the
other half. Also: how many rows the certified bound alone (plane, e = 1) lets an exact search skip.

Usage: python -I lab/vec/e03_stopping.py cohere-1m
"""
import sys

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log

K = 10


def main():
    ds = Dataset(sys.argv[1])
    kd = ROOT / ds.name / "kernel"
    assign = np.fromfile(kd / "assign.i32", dtype=np.int32)
    cent = np.fromfile(kd / "cent.f32", dtype=np.float32).reshape(-1, ds.d).astype(np.float64)
    Q = np.fromfile(kd / "yq.f32", dtype=np.float32).reshape(-1, ds.d).astype(np.float64)
    L, nq = len(cent), len(Q)
    size = np.bincount(assign, minlength=L)

    dc2 = ((Q**2).sum(1)[:, None] + (cent**2).sum(1)[None, :] - 2 * Q @ cent.T).clip(0)  # nq x L
    order = np.argsort(dc2, axis=1)
    rank = np.empty_like(order)
    np.put_along_axis(rank, order, np.arange(L)[None, :], axis=1)  # rank[q, list] = position in q's probe order
    sorted_dc2 = np.take_along_axis(dc2, order, 1)
    rows_after = np.cumsum(size[order], axis=1)  # rows scanned after p lists

    # Bisector bound of every list, for every query: the best over the 32 centroids nearest the query.
    cn = (cent**2).sum(1)
    cc = np.sqrt((cn[:, None] + cn[None, :] - 2 * cent @ cent.T).clip(0))  # centroid to centroid
    h = np.zeros((nq, L))
    for i in range(32):
        ci = order[:, i]  # nq
        gap = dc2 - dc2[np.arange(nq), ci][:, None]
        h = np.maximum(h, gap / (2 * cc[ci] + 1e-30))
    h_sorted = np.take_along_axis(h, order, 1)

    # The k-th distance found after p lists, from the true top 100 (exact once 10 of them are in).
    gt_rank = rank[np.arange(nq)[:, None], assign[ds.gt]]  # nq x 100: when each true neighbour's list is probed
    kth = np.full((nq, L), np.inf)
    hits = np.zeros((nq, L))  # of the true top 10 found after p lists
    for q in range(nq):
        d, r = ds.gt_d[q], gt_rank[q]
        hits[q] = np.cumsum(np.bincount(r[:K], minlength=L))
        by_arrival = np.argsort(r, kind="stable")
        # k-th smallest among the arrived: walk arrivals, keep a sorted top-K
        top, at = [], 0
        for p in range(L):
            while at < 100 and r[by_arrival[at]] <= p:
                top.append(d[by_arrival[at]])
                at += 1
            if len(top) >= K:
                top = sorted(top)[:K]
                kth[q, p] = top[K - 1]
            if at == 100 and len(top) >= K:
                kth[q, p:] = top[K - 1]
                break
    recall_after = hits / K  # nq x L: recall if we stop after p + 1 lists

    # Exact search by proof alone: a list is skipped when its certified bound is past the final k-th.
    final = ds.gt_d[:, K - 1]
    skippable = (h**2 > final[:, None] * (1 + 1e-9))
    log("e03_stopping", ds.name, rule="certified skip (exact)", lists_skipped=f"{skippable.mean():.4f}",
        rows_skipped=f"{(skippable * size[None, :]).sum() / (nq * ds.n):.4f}")

    def stops(score, theta, least=1):
        """First p >= least - 1 at which score[q, p] >= theta (score judged after p + 1 lists); L - 1 if never."""
        ok = score >= theta
        ok[:, : least - 1] = False
        ok[:, -1] = True
        return ok.argmax(1)

    nxt = np.concatenate([sorted_dc2[:, 1:], np.full((nq, 1), np.inf)], 1)  # the next list's centroid distance^2
    hn = np.concatenate([h_sorted[:, 1:], np.full((nq, 1), np.inf)], 1)
    rules = {
        "fixed": np.tile(np.arange(L, dtype=float)[None, :], (nq, 1)),
        "ratio": np.sqrt(nxt / sorted_dc2[:, :1].clip(1e-30)),
        "kth": nxt / kth,
        "plane": hn / np.sqrt(kth),
    }
    cal, test = np.arange(nq) % 2 == 0, np.arange(nq) % 2 == 1
    # gain: expected new share of the top 10 in the next list, per row of it, by (lists so far, plane ratio)
    new = np.concatenate([np.diff(hits, axis=1), np.zeros((nq, 1))], 1) / K  # what list p + 1 adds
    cost = np.concatenate([size[order][:, 1:], np.ones((nq, 1))], 1)
    pbin = np.minimum(np.log2(np.arange(L) + 1).astype(int), 9)[None, :].repeat(nq, 0)
    ratio = np.where(np.isfinite(kth), hn / np.sqrt(kth), 0.0)
    edges = np.quantile(ratio[cal][np.isfinite(ratio[cal])], np.linspace(0, 1, 13)[1:-1])
    rbin = np.searchsorted(edges, ratio)
    table = np.zeros((10, 12))
    for a in range(10):
        for b in range(12):
            m = (pbin[cal] == a) & (rbin[cal] == b)
            table[a, b] = new[cal][m].sum() / max(cost[cal][m].sum(), 1)
    rules["gain"] = -table[pbin, rbin]  # stop when the expected gain per row drops to the level
    for target in (0.90, 0.95, 0.98, 0.99, 0.995):
        base_rows = None
        for name, score in rules.items():
            finite = score[cal][np.isfinite(score[cal])]
            grid = np.unique(np.quantile(finite, np.linspace(0, 1, 400)))
            theta = next((t for t in grid if recall_after[cal][np.arange(cal.sum()), stops(score[cal], t)].mean() >= target), grid[-1])
            p = stops(score[test], theta)
            r = recall_after[test][np.arange(test.sum()), p]
            rows = rows_after[test][np.arange(test.sum()), p]
            base_rows = base_rows or rows.mean()
            log("e03_stopping", ds.name, target=target, rule=name, recall=f"{r.mean():.4f}", lists=f"{(p + 1).mean():.1f}", rows=f"{rows.mean():.0f}",
                vs_fixed=f"{rows.mean() / base_rows:.2f}", worst_decile_recall=f"{np.sort(r)[: len(r) // 10].mean():.3f}")


if __name__ == "__main__":
    main()
