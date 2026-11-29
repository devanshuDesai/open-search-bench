"""Routing scout's shared pieces: finer partitions that still build in minutes, and cheap ways to
rank their centroids. Used by the r_* ideas and by lab/vec/scratch/r/."""
import faiss
import numpy as np

from a_baseline import kmeans, nearest
from common import ROOT


def cache_dir(dataset):
    p = ROOT / dataset / "r_cache"  # data/ is not in git; partitions are a few MB each
    p.mkdir(exist_ok=True)
    return p


def hkmeans(Y, lists, iters=10, seed=1):
    """Two-level k-means: sqrt(lists) supers, then each super's rows into its share of the lists.
    n*sqrt(L) work where flat k-means is n*L. Returns about `lists` centroids."""
    S = int(round(lists**0.5))
    a = nearest(Y, kmeans(Y, S, iters, seed=seed))[0][:, 0]
    order = np.argsort(a, kind="stable")
    off = np.concatenate([[0], np.cumsum(np.bincount(a, minlength=S))])
    share = np.maximum(1, np.rint(lists * np.diff(off) / len(Y)).astype(int))
    out = []
    for s in range(S):
        rows = Y[order[off[s] : off[s + 1]]]
        if len(rows) <= share[s]:
            out.append(rows.mean(0, keepdims=True) if len(rows) else np.empty((0, Y.shape[1]), np.float32))
            continue
        km = faiss.Kmeans(Y.shape[1], int(share[s]), niter=iters, seed=seed, max_points_per_centroid=128)
        km.train(rows)
        out.append(km.centroids)
    return np.concatenate(out)


def partition(Y, dataset, lists, build="flat", fix=0, iters=10, per=128, seed=1):
    """(centroids, list of every row), cached on disk. build: 'flat' is the baseline's k-means, 'hk' the
    two-level one; `fix` full Lloyd rounds over every row follow (each is one n*L pass)."""
    p = cache_dir(dataset) / f"{build}_{lists}_{Y.shape[1]}d_i{iters}_p{per}_s{seed}_fix{fix}.npz"
    if p.exists():
        z = np.load(p)
        return z["cent"], z["assign"]
    if fix:
        cent, _ = partition(Y, dataset, lists, build, 0, iters, per, seed)
        km = faiss.Kmeans(Y.shape[1], len(cent), niter=fix, max_points_per_centroid=1 << 30)
        km.train(Y, init_centroids=cent)
        cent = km.centroids
    else:
        cent = kmeans(Y, lists, iters, per, seed) if build == "flat" else hkmeans(Y, lists, iters, seed)
    assign = nearest(Y, cent)[0][:, 0].astype(np.int32)
    np.savez(p, cent=cent, assign=assign)
    return cent, assign


def dist(q, c):
    """Squared distances, (queries, centroids)."""
    return (q * q).sum(1)[:, None] + (c * c).sum(1)[None, :] - 2.0 * (q @ c.T)


def topk(D, k):
    """The k smallest of each row, nearest first."""
    k = min(k, D.shape[1])
    idx = np.argpartition(D, k - 1, axis=1)[:, :k]
    return np.take_along_axis(idx, np.argsort(np.take_along_axis(D, idx, 1), axis=1, kind="stable"), 1)


def to_i8(cent, q):
    """Centroids and queries on one int8 grid (held as float32 so BLAS can multiply them)."""
    s = 127.0 / np.abs(cent).max()
    return [np.clip(np.rint(x * s), -127, 127).astype(np.float32) for x in (cent, q)]


def screen(c, q, leads, shorts, width, chunk=64):
    """A cascade over coordinates: every centroid on its first leads[0]; the best shorts[0] of those on
    the first leads[1]; ... ; the last shortlist on all coordinates; the nearest `width` returned.
    Compared: len(c) at leads[0], shorts[i] at leads[i+1], shorts[-1] at full width."""
    out = np.empty((len(q), width), dtype=np.int64)
    head = np.ascontiguousarray(c[:, : leads[0]])
    for s in range(0, len(q), chunk):
        qq = q[s : s + chunk]
        keep = topk(dist(np.ascontiguousarray(qq[:, : leads[0]]), head), shorts[0])
        for lead, short in zip(list(leads[1:]) + [c.shape[1]], list(shorts[1:]) + [width]):
            d = ((qq[:, None, :lead] - c[keep][:, :, :lead]) ** 2).sum(2)
            keep = np.take_along_axis(keep, np.argsort(d, 1, kind="stable")[:, :short], 1)
        out[s : s + chunk] = keep
    return out


def fill(o, hole):
    """Slots a router could not fill (always at the end) repeat the query's last real list: the scorer
    then charges its rows again and nothing is found there."""
    last = np.take_along_axis(o, np.maximum((~hole).sum(1) - 1, 0)[:, None], 1)
    return np.where(hole, last, o)


def links(c, M=16):
    """A navigable graph over the centroids: the bottom layer of an HNSW, as an (L, 2M) table (-1 = no link)."""
    g = faiss.IndexHNSWFlat(c.shape[1], M)
    g.hnsw.efConstruction = 200
    g.add(c)
    off, nb = faiss.vector_to_array(g.hnsw.offsets).astype(np.int64), faiss.vector_to_array(g.hnsw.neighbors)
    return nb[off[:-1, None] + np.arange(2 * M)[None, :]]


def walk(q, c, nbr, pivots, beam):
    """Best-first walk for one query: compare the pivots, then keep expanding the nearest unexpanded
    centroid while it is among the `beam` nearest seen. Returns every centroid compared, nearest first:
    unlike a graph search that returns its beam, the lists beyond the beam come for free."""
    import heapq

    seen = np.zeros(len(c), bool)
    seen[pivots] = True
    d = ((c[pivots] - q) ** 2).sum(1)
    ids, ds = [pivots], [d]
    cand = list(zip(d.tolist(), pivots.tolist()))
    heapq.heapify(cand)
    top = [-x for x in heapq.nsmallest(beam, d.tolist())]
    heapq.heapify(top)
    while cand:
        dc, at = heapq.heappop(cand)
        if len(top) >= beam and dc > -top[0]:
            break
        nb = nbr[at]
        nb = nb[nb >= 0]
        nb = nb[~seen[nb]]
        if len(nb) == 0:
            continue
        seen[nb] = True
        dn = ((c[nb] - q) ** 2).sum(1)
        ids.append(nb)
        ds.append(dn)
        for x, i in zip(dn.tolist(), nb.tolist()):
            if len(top) < beam or x < -top[0]:
                heapq.heappush(cand, (x, i))
                heapq.heappush(top, -x)
                if len(top) > beam:
                    heapq.heappop(top)
    ids, ds = np.concatenate(ids), np.concatenate(ds)
    return ids[np.argsort(ds, kind="stable")]


def walks(q, c, nbr, pivots, beam, width):
    """`walk` for a batch: (order padded to `width` by repeating each query's last list, which costs
    its rows again and finds nothing; centroids compared)."""
    out, compared = np.empty((len(q), width), dtype=np.int64), np.empty(len(q))
    for i in range(len(q)):
        o = walk(q[i], c, nbr, pivots, beam)
        compared[i] = len(o)
        out[i] = o[-1]
        out[i, : min(width, len(o))] = o[:width]
    return out, compared


def screen_cost(lists, width_of, leads, shorts, each):
    """What `screen` compares, in rows: `each` per full-width centroid, pro rata for a prefix."""
    stages = zip([lists] + list(shorts), list(leads) + [width_of])
    return each * sum(count * lead / width_of for count, lead in stages)
