"""In-process baselines on one thread, one query at a time (as a database backend would run them).

  exact:  Faiss flat scan; Faiss Panorama (PCA levels + Cauchy-Schwarz tail bound, exact), flat and IVF-ordered
  approx: Faiss HNSW; Faiss IVF + RaBitQ FastScan with refinement

Usage: python -I lab/vec/baselines.py cohere-100k [exact|hnsw|ivfrabitq ...] [--nq 200] [--passes 1]

--passes N times each query N times and keeps its best (as the kernel's caliperslab --passes does, so the
two can be compared in the same hour by the same rule).
"""
import argparse, sys, time

import faiss
import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log, recall
from e01_bounds import pca


PASSES = 1


def run(index, Q, k=10):
    """Per-query latencies (ms; each query's best of PASSES) and found ids, after one untimed pass over a few queries."""
    index.search(Q[:8], k)
    ids, ms = np.empty((len(Q), k), dtype=np.int64), np.full(len(Q), np.inf)
    for _ in range(PASSES):
        for i in range(len(Q)):
            t = time.perf_counter()
            _, ids[i] = index.search(Q[i : i + 1], k)
            ms[i] = min(ms[i], (time.perf_counter() - t) * 1e3)
    return ids, ms


def report(name, ds, ids, ms, **extra):
    log("baseline", ds.name, engine=name, recall10=f"{recall(ids, ds.gt):.4f}", ms_median=f"{np.median(ms):.3f}",
        ms_mean=f"{ms.mean():.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", passes=PASSES, **extra)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("what", nargs="*", default=["exact", "hnsw", "ivfrabitq"])
    ap.add_argument("--nq", type=int, default=200)
    ap.add_argument("--passes", type=int, default=1)
    ap.add_argument("--ef", default="16,32,64,128,256,512")
    a = ap.parse_args()
    global PASSES
    PASSES = a.passes
    faiss.omp_set_num_threads(1)
    ds = Dataset(a.dataset)
    X, Q, d = ds.base, ds.queries[: a.nq], ds.d  # the memory map: Faiss copies what it adds
    nlist = int(4 * np.sqrt(ds.n))

    if "exact" in a.what:
        flat = faiss.IndexFlatL2(d)
        flat.add(X)
        report("faiss-flat", ds, *run(flat, Q))
        del flat
        mu, P, _ = pca(X)
        Xp, Qp = np.ascontiguousarray((np.asarray(X) - mu) @ P), np.ascontiguousarray((Q - mu) @ P)
        for levels in (8, 16, 32) if ds.n <= 200_000 else (16,):  # each holds its own copy of the data
            pano = faiss.IndexFlatL2Panorama(d, levels, 512)
            pano.add(Xp)
            report(f"faiss-panorama-flat-L{levels}", ds, *run(pano, Qp))
            del pano
        ivf = faiss.index_factory(d, f"IVF{nlist},FlatPanorama16")
        t = time.perf_counter()
        ivf.train(Xp[: min(len(Xp), 256 * nlist)])
        ivf.add(Xp)
        build = time.perf_counter() - t
        for nprobe in (nlist, nlist // 4, nlist // 16, nlist // 64):
            ivf.nprobe = nprobe
            report("faiss-ivf-panorama-L16", ds, *run(ivf, Qp), nlist=nlist, nprobe=nprobe, build_s=f"{build:.1f}")

    if "hnsw" in a.what:
        faiss.omp_set_num_threads(8)
        h = faiss.IndexHNSWFlat(d, 32)
        h.hnsw.efConstruction = 200
        t = time.perf_counter()
        h.add(X)
        build = time.perf_counter() - t
        faiss.omp_set_num_threads(1)
        for ef in [int(x) for x in a.ef.split(",")]:
            h.hnsw.efSearch = ef
            report("faiss-hnsw-M32", ds, *run(h, Q), ef=ef, build_s=f"{build:.1f}")

    if "ivfrabitq" in a.what:
        faiss.omp_set_num_threads(8)
        r = faiss.index_factory(d, f"IVF{nlist},RaBitQfs,RFlat" if hasattr(faiss, "IndexIVFRaBitQFastScan") else f"IVF{nlist},RaBitQ,RFlat")
        t = time.perf_counter()
        r.train(X[: min(len(X), 256 * nlist)])
        r.add(X)
        build = time.perf_counter() - t
        faiss.omp_set_num_threads(1)
        base = faiss.downcast_index(r.base_index)
        for nprobe in (4, 8, 16, 32, 64, 128):
            for kf in (4, 10):
                base.nprobe, r.k_factor = nprobe, kf
                report("faiss-ivf-rabitq-fs+refine", ds, *run(r, Q), nlist=nlist, nprobe=nprobe, k_factor=kf, build_s=f"{build:.1f}")


if __name__ == "__main__":
    main()
