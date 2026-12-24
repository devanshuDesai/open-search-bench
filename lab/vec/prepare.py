"""Fixed data preparation for the vector lab (the part experiments never edit).

Turns a raw benchmark download into flat files every experiment and engine reads:
  base.f32     n x d float32, row id = position (unit-normalized when the metric is cosine)
  queries.f32  nq x d float32
  gt.i32       nq x 100 exact nearest ids, best first, ties to the lower id
  gt.f64       nq x 100 their exact distances (squared L2; for unit vectors 2 - 2cos)
  meta.json    n, d, nq, metric

Usage: python -I lab/vec/prepare.py cohere_medium_1m [--n 100000] [--out cohere-100k]
"""
import argparse, json, sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2] / "data" / "vec"
GT_K = 100


def read_raw(name, n):
    """Yields (base, queries, metric). base may be a prefix (the raw files are pre-shuffled)."""
    raw = ROOT / "raw" / name
    if name == "sift1m":
        import h5py
        f = h5py.File(raw / "sift-128-euclidean.hdf5", "r")
        return np.asarray(f["train"][:n], dtype=np.float32), np.asarray(f["test"][:1000], dtype=np.float32), "l2"
    import pyarrow.parquet as pq  # VectorDBBench layout: (shuffle_)train.parquet / test.parquet, columns id, emb
    pf = pq.ParquetFile(raw / "shuffle_train.parquet" if (raw / "shuffle_train.parquet").exists() else raw / "train.parquet")
    n = min(n, pf.metadata.num_rows)
    base, at = None, 0
    for batch in pf.iter_batches(batch_size=20_000, columns=["emb"]):
        col = batch.column(0)
        d = len(col[0])
        if base is None:
            base = np.empty((n, d), dtype=np.float32)
        rows = col.flatten().to_numpy(zero_copy_only=False).reshape(-1, d)[: n - at]
        base[at : at + len(rows)] = rows
        at += len(rows)
        if at >= n:
            break
    q = pq.read_table(raw / "test.parquet", columns=["emb"]).column(0).combine_chunks()
    queries = q.flatten().to_numpy(zero_copy_only=False).reshape(len(q), -1).astype(np.float32)
    return base, queries, "l2" if name.startswith(("sift", "gist")) else "cos"  # (VectorDBBench's metrics)


def exact_gt(base, queries, k=GT_K):
    """Exact k nearest by squared L2, ties to the lower id: every distance in float64, as |q|^2 + |x|^2 - 2 q.x, a
    shortlist of 2k by it, and those measured again as the sum of squared differences. (Until 2026-12-24 the
    shortlist, of 4k, came from float32 distances: rows nearer to each other than float32 tells apart could push a true
    neighbour out of it. `python -I lab/vec/prepare.py --verify DS ...` measures saved truth again.)"""
    nq, short = len(queries), 2 * k
    q64 = queries.astype(np.float64)
    qn = (q64 ** 2).sum(1)[:, None]
    cand, cand_d = np.empty((nq, 0), dtype=np.int64), np.empty((nq, 0))
    for s in range(0, len(base), 20_000):
        b = np.asarray(base[s : s + 20_000], dtype=np.float64)
        d = qn + (b ** 2).sum(1)[None, :] - 2.0 * (q64 @ b.T)
        ids = np.argpartition(d, min(short, d.shape[1]) - 1, axis=1)[:, :short]
        cand = np.concatenate([cand, ids + s], axis=1)
        cand_d = np.concatenate([cand_d, np.take_along_axis(d, ids, 1)], axis=1)
        if cand.shape[1] > short:
            keep = np.argpartition(cand_d, short - 1, axis=1)[:, :short]
            cand, cand_d = np.take_along_axis(cand, keep, 1), np.take_along_axis(cand_d, keep, 1)
    gt = np.empty((nq, k), dtype=np.int32)
    gd = np.empty((nq, k), dtype=np.float64)
    for i in range(nq):
        ids = np.sort(cand[i])
        d = ((base[ids].astype(np.float64) - q64[i]) ** 2).sum(1)
        order = np.lexsort((ids, d))[:k]
        gt[i], gd[i] = ids[order], d[order]
    return gt, gd


def verify(names):
    """Measures the saved truth of prepared sets again with `exact_gt`, and prints how it differs."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import Dataset
    for name in names:
        ds = Dataset(name)
        gt, gd = exact_gt(ds.base, np.asarray(ds.queries))
        old = np.asarray(ds.gt)[:, : gt.shape[1]]
        d_old = np.array([((ds.base[np.sort(o)].astype(np.float64) - q.astype(np.float64)) ** 2).sum(1) for o, q in zip(old, np.asarray(ds.queries))])
        for k in (10, gt.shape[1]):
            rows = sum(len(set(g[:k].tolist()) - set(o[:k].tolist())) for g, o in zip(gt, old))
            print(f"{name}: true {k} of {len(gt)} queries, {rows} rows of {k * len(gt)} differ; "
                  f"largest true distance missed by {max(0.0, float((np.sort(d_old, 1)[:, k - 1] - gd[:, k - 1]).max())):.3g}", flush=True)


def main():
    if sys.argv[1:2] == ["--verify"]:
        return verify(sys.argv[2:])
    ap = argparse.ArgumentParser()
    ap.add_argument("raw")
    ap.add_argument("--n", type=int, default=10**9)
    ap.add_argument("--out")
    a = ap.parse_args()
    base, queries, metric = read_raw(a.raw, a.n)
    if metric == "cos":
        base /= np.maximum(np.linalg.norm(base, axis=1, keepdims=True), np.finfo(np.float32).tiny)
        queries /= np.maximum(np.linalg.norm(queries, axis=1, keepdims=True), np.finfo(np.float32).tiny)
    out = ROOT / (a.out or a.raw)
    out.mkdir(parents=True, exist_ok=True)
    base.tofile(out / "base.f32")
    queries.tofile(out / "queries.f32")
    gt, gd = exact_gt(base, queries)
    gt.tofile(out / "gt.i32")
    gd.tofile(out / "gt.f64")
    meta = {"n": len(base), "d": base.shape[1], "nq": len(queries), "metric": metric, "gt_k": GT_K}
    (out / "meta.json").write_text(json.dumps(meta))
    print(out, meta, "kth dist^2 median", float(np.median(gd[:, 9])), file=sys.stderr)


if __name__ == "__main__":
    main()
