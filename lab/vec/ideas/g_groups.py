"""Shared by the g_* ideas (not an idea itself): row orders and groupings built from the leading
PCA coordinates, and the reduce-per-group helpers the group bounds use.

`pair_order(P)` is a bottom-up binary tree: rows are matched into nearest pairs, the pairs' centres
into nearest pairs of pairs, and so on. The returned permutation lists the leaves left to right, so
every aligned block of 2, 4, 8, ... 2^levels rows is one group of the tree: one stored order serves
every group size. `kmeans_groups` is the unbalanced alternative.

Both are cached in the system temp directory (they take 20-60 s); delete the files to rebuild.
"""
import hashlib, os, tempfile

import faiss
import numpy as np

CACHE = os.path.join(tempfile.gettempdir(), "g_groups_cache")


def _cached(key, P, build):
    os.makedirs(CACHE, exist_ok=True)
    h = hashlib.sha1(np.ascontiguousarray(P[:: max(1, len(P) // 997)]).tobytes()).hexdigest()[:12]
    path = os.path.join(CACHE, f"{key}_{P.shape[0]}x{P.shape[1]}_{h}.npy")
    if os.path.exists(path):
        return np.load(path)
    out = build()
    np.save(path, out)
    return out


def _match(P, k=8):
    """Greedy nearest-pair matching: (a, b) index arrays covering every point once (an odd one out is paired with itself)."""
    free, pairs = np.arange(len(P)), []
    while len(free) > 1:
        Q = np.ascontiguousarray(P[free])
        index = faiss.IndexFlatL2(Q.shape[1])
        index.add(Q)
        d, nb = index.search(Q, min(k + 1, len(free)))
        src = np.repeat(np.arange(len(free)), nb.shape[1])
        dst, dd = nb.ravel(), d.ravel()
        keep = src < dst
        src, dst, dd = src[keep], dst[keep], dd[keep]
        o = np.argsort(dd, kind="stable")
        used = np.zeros(len(free), dtype=bool)
        got = 0
        for a, b in zip(src[o].tolist(), dst[o].tolist()):  # ponytail: a Python loop over ~n*k edges, 1 s per 100k rows
            if not used[a] and not used[b]:
                used[a] = used[b] = True
                pairs.append((free[a], free[b]))
                got += 1
        free = free[~used]
        if got == 0 or len(free) < 64:  # the stragglers: pair in order
            pairs += [(free[i], free[i + 1]) for i in range(0, len(free) - 1, 2)]
            free = free[len(free) - (len(free) % 2) :]
    if len(free):
        pairs.append((free[0], free[0]))
    p = np.array(pairs)
    return p[:, 0], p[:, 1]


def pair_order(P, levels=8):
    """Permutation of the rows of P whose aligned blocks of 2^j rows (j <= levels) are groups of a nearest-pair tree.
    Needs len(P) divisible by 2^levels to be exact; a remainder ends up in the last, ragged blocks."""

    def build():
        members = [[i] for i in range(len(P))]  # leaves of each current node, in order
        C = np.ascontiguousarray(P, dtype=np.float32)
        for _ in range(levels):
            a, b = _match(C)
            members = [members[i] + (members[j] if j != i else []) for i, j in zip(a.tolist(), b.tolist())]
            C = np.ascontiguousarray((C[a] + C[b]) / 2)
        # order the top nodes along their first coordinate so neighbouring blocks are at least loosely related
        top = np.argsort(C[:, 0], kind="stable")
        return np.array([r for t in top for r in members[t]], dtype=np.int64)

    return _cached(f"pair{levels}", P, build)


def kmeans_groups(P, K, iters=8, seed=1):
    """Group number of every row: nearest of K k-means centres trained on all rows."""

    def build():
        P32 = np.ascontiguousarray(P, dtype=np.float32)
        km = faiss.Kmeans(P32.shape[1], K, niter=iters, seed=seed, max_points_per_centroid=10**9, min_points_per_centroid=1)
        km.train(P32)
        return km.index.search(P32, 1)[1][:, 0].astype(np.int64)

    return _cached(f"km{K}", P, build)


def blocks(order, g):
    """Group number of every row when `order` is cut into aligned blocks of g rows."""
    gid = np.empty(len(order), dtype=np.int64)
    gid[order] = np.arange(len(order)) // g
    return gid


class Groups:
    """Rows sorted by group, so per-group reductions are reduceat calls."""

    def __init__(self, gid):
        self.gid = np.unique(gid, return_inverse=True)[1]
        self.perm = np.argsort(self.gid, kind="stable")
        self.size = np.bincount(self.gid)
        self.start = np.concatenate([[0], np.cumsum(self.size)[:-1]])
        self.G = len(self.size)

    def max(self, v):
        return np.maximum.reduceat(v[self.perm], self.start)

    def min(self, v):
        return np.minimum.reduceat(v[self.perm], self.start)

    def mean_rows(self, M):
        return np.add.reduceat(M[self.perm], self.start, axis=0) / self.size[:, None]
