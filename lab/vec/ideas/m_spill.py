"""Multiple assignment, the rules: every row in its nearest list, and the rows that `gain` ranks
highest also in a second list chosen by a loss over the row's m nearest lists, until `copies` x n
rows are stored. Not an idea itself: m_route puts it on the routing scout's lists and router.
The check is lab/vec/scratch/m/check.py."""
import faiss
import numpy as np

from a_baseline import pack


def geometry(Y, cent, m=16, chunk=20_000):
    """Per row: its m nearest lists, the squared distances d2 to them, and dot = r.r' of the
    primary residual r = x - c_1 with each candidate's r' = x - c_j (so dot[:, 0] = d2[:, 0])."""
    index = faiss.IndexFlatL2(cent.shape[1])
    index.add(cent)
    n = len(Y)
    ids, d2, dot = np.empty((n, m), np.int32), np.empty((n, m), np.float32), np.empty((n, m), np.float32)
    for s in range(0, n, chunk):
        d2[s : s + chunk], i = index.search(Y[s : s + chunk], m)
        r = Y[s : s + chunk, None, :] - cent[i]
        ids[s : s + chunk] = i
        dot[s : s + chunk] = np.einsum("nd,nmd->nm", r[:, 0], r)
    return ids, d2, dot


def cached_geometry(Y, cent, dataset, tag, m=16):
    """geometry() kept on disk beside the routing scout's partitions (one n x L pass: 15 s at 16,000
    lists, 60 s at 64,000). `tag` names the partition the centroids came from."""
    from common import ROOT

    p = ROOT / dataset / "m_cache"
    p.mkdir(exist_ok=True)
    f = p / f"geom_{tag}_m{m}.npz"
    if f.exists():
        z = np.load(f)
        return z["ids"], z["d2"], z["dot"]
    ids, d2, dot = geometry(Y, cent, m, chunk=320_000 // m)  # the residuals of a chunk stay near 160 MB
    np.savez(f, ids=ids, d2=d2, dot=dot)
    return ids, d2, dot


def loss(d2, dot, rule, lam):
    """The second-assignment loss of each candidate list (lower is better); column 0 is the primary."""
    if rule == "naive":  # second-nearest centroid
        return d2
    if rule == "soar":  # |r'|^2 + lam (r.r'/|r|)^2: prefers r' orthogonal to r  (Sun et al. 2023)
        return d2 + lam * dot**2 / np.maximum(d2[:, :1], 1e-12)  # |r| = 0 (a row that is its own centroid): naive
    if rule == "air":  # |r'|^2 + lam r.r': prefers r' opposite to r  (RAIRS, Yang & Chen 2026)
        return d2 + lam * dot
    raise ValueError(rule)


def second(d2, dot, rule="soar", lam=4.0):
    """(column of the chosen second list among the candidates, its loss relative to the primary's)."""
    l = loss(d2, dot, rule, lam)
    j = 1 + np.argmin(l[:, 1:], axis=1)
    return j, np.take_along_axis(l, j[:, None], 1)[:, 0] / np.maximum(l[:, 0], 1e-12)


def spill(ids, second_list, gain, copies, lists=None):
    """`off`, `rows` for: every row in ids[:, 0], plus the (copies - 1) n rows of highest gain in second_list."""
    n, lists = len(ids), lists or int(ids.max()) + 1
    extra = np.argsort(-gain, kind="stable")[: int(round((copies - 1) * n))]
    extra = extra[np.isfinite(gain[extra])]  # gain = -inf: this row never gets a second copy
    off, rows = pack(np.concatenate([ids[:, 0], second_list[extra]]), lists)
    return off, np.concatenate([np.arange(n), extra])[rows]
