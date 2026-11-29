"""Approximate search as built: k-means on the 128 leading PCA coordinates, sqrt(n) lists, each row
in its nearest list, lists probed nearest centroid first (float32 centroids, all compared)."""
import faiss
import numpy as np

from hill2 import RANK_F32


def kmeans(Y, lists, iters=10, per=128, seed=1):
    """Centroids of a k-means on a sample of `per` rows per list, as the engine trains them."""
    km = faiss.Kmeans(Y.shape[1], lists, niter=iters, seed=seed, max_points_per_centroid=per)
    km.train(Y[:: max(1, len(Y) // (per * lists))])
    return km.centroids


def nearest(Y, cent, k=1, chunk=100_000):
    """The k nearest centroids of every row: (ids, squared distances)."""
    index = faiss.IndexFlatL2(cent.shape[1])
    index.add(cent)
    out = [index.search(Y[s : s + chunk], k) for s in range(0, len(Y), chunk)]
    return np.concatenate([i for _, i in out]), np.concatenate([d for d, _ in out])


def pack(assign, lists):
    """`off` and `rows` from one list number per stored copy. With m assignments per row, concatenate the m arrays and take rows % n."""
    order = np.argsort(assign, kind="stable")
    return np.concatenate([[0], np.cumsum(np.bincount(assign, minlength=lists))]), order


def prepare(env, lists=None):
    lists = lists or int(np.sqrt(env.n))
    cent = kmeans(env.Y, lists)
    off, rows = pack(nearest(env.Y, cent)[0][:, 0], lists)
    return dict(cent=cent, off=off, rows=rows, rank_cost=RANK_F32 * lists)


def order(env, state, qs, most=400):
    return nearest(np.ascontiguousarray(env.Q[qs, : env.lead]), state["cent"], min(most, len(state["cent"])))[0]
