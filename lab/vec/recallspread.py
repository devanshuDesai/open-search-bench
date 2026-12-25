"""Per-query recall of HNSW and plain IVF, to set beside calipers's (recalldist.py) at equal mean recall.

recalldist.py measures calipers in Postgres. The benchmark cluster has no HNSW index on Cohere 1M, so
this script builds the graphs with Faiss, in memory, and measures them the same way: the same first
NQ queries, the same truth (the dataset's gt.i32, top 10), the same per-query recall@10, and the
same summary (recalldist.dist: the mean, the share of queries at or below 0.5 and 0.8, the share
below 1, the 1st, 5th and 10th percentiles, and the worst query). Nothing is timed.

Indexes (RECALLSPREAD_INDEXES picks some):
  hnsw16  IndexHNSWFlat, M 16, efConstruction 100 (Qdrant's defaults; pgvector's are 16 and 64)
  hnsw32  IndexHNSWFlat, M 32, efConstruction 200 (the stronger graph of baselines.py)
  ivf     IndexIVFFlat, 4 * sqrt(N) lists (4,000 at 1M), 10 k-means iterations, no quantization
HNSW runs at efSearch 10 to 640, IVF at nprobe 4 to 256. The vectors are unit length, so L2 ranks
as cosine does.

Run it as CPU work (/root/vecbench/work.sh): it builds on every core for about half an hour at 1M.
Usage: .venv/bin/python -I lab/vec/recallspread.py cohere-1m [--nq 1000]
Rows go to log.tsv as experiment `recalldist`, with engine faiss-hnsw16, faiss-hnsw32 or faiss-ivf.
"""
import argparse, os, sys, time

import faiss
import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
from recalldist import dist

EF = (10, 16, 24, 32, 48, 64, 100, 160, 256, 400, 640)
NPROBE = (4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 256)


def per_query(index, Q, gt):
    _, I = index.search(Q, 10)
    return [len(set(map(int, row)) & g) / 10 for row, g in zip(I, gt)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--nq", type=int, default=1000)
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    nq = min(a.nq, len(ds.queries))
    Q = np.ascontiguousarray(ds.queries[:nq])
    gt = [set(map(int, g[:10])) for g in ds.gt[:nq]]
    which = os.environ.get("RECALLSPREAD_INDEXES", "hnsw16,hnsw32,ivf").split(",")
    build = f"faiss {faiss.__version__}"
    print(f"{ds.name}: {ds.n} rows, {nq} queries, {faiss.omp_get_max_threads()} threads, {build}", flush=True)
    for name in which:
        t = time.time()
        if name.startswith("hnsw"):
            m = int(name[4:])
            index = faiss.IndexHNSWFlat(ds.d, m)
            index.hnsw.efConstruction = {16: 100, 32: 200}[m]
            for s in range(0, ds.n, 100_000):  # in slices, so the memory map is read once and not copied whole
                index.add(np.ascontiguousarray(ds.base[s:s + 100_000]))
            knob, values = "efSearch", EF
            setting = lambda v: setattr(index.hnsw, "efSearch", v)
            params = f"M={m},efConstruction={index.hnsw.efConstruction}"
        elif name == "ivf":
            nlist = int(4 * np.sqrt(ds.n))
            index = faiss.IndexIVFFlat(faiss.IndexFlatL2(ds.d), ds.d, nlist)
            index.cp.niter = 10
            rng = np.random.default_rng(0)
            train = np.ascontiguousarray(ds.base[np.sort(rng.choice(ds.n, min(ds.n, 256 * nlist), replace=False))])
            index.train(train)
            del train
            for s in range(0, ds.n, 100_000):
                index.add(np.ascontiguousarray(ds.base[s:s + 100_000]))
            knob, values = "nprobe", NPROBE
            setting = lambda v: setattr(index, "nprobe", v)
            params = f"nlist={nlist},niter=10"
        else:
            sys.exit(f"unknown index {name!r}")
        build_s = time.time() - t
        print(f"{name}: built in {build_s:.0f} s ({params})", flush=True)
        for v in values:
            setting(v)
            d = dist(per_query(index, Q, gt))
            print(f"faiss-{name:6s} {knob}={v:<4d} " + " ".join(f"{k}={x}" for k, x in d.items()), flush=True)
            log("recalldist", ds.name, engine=f"faiss-{name}", index=params, build=build, setting=f"{knob} = {v}",
                k=10, nq=nq, build_s=f"{build_s:.0f}", **d)
        del index


if __name__ == "__main__":
    main()
