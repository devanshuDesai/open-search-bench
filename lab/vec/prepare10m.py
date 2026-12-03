"""VectorDBBench's Cohere 10M (768 d, cosine) into the lab's flat files, one download at a time.

The raw set is ten parquet files of 4.7 GB (shuffle_train-0N-of-10.parquet, columns id and emb),
test.parquet (1,000 queries) and neighbors.parquet (each query's 1,000 nearest ids). The base is
31 GB as float32, so each train file is downloaded, appended to base.f32 in its own order (random
writes at the rows the ids name would be 10M scattered writes), and deleted before the next. The
row of each id is kept (pos.i32), and the shipped neighbours are mapped to rows. Peak disk is the
base plus one file, about 36 GB. Rerunning skips the files already written (a marker each).

Ground truth: the shipped neighbours, first 100, re-sorted by the exact float64 distance on the
unit vectors (ties to the lower id, as prepare.py does). A sample of queries is checked against a
brute-force scan of all 10M rows; the agreement is printed and written to meta.json.

Usage: python -I lab/vec/prepare10m.py [--check 20]
"""
import argparse, json, subprocess, sys
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parents[2]
RAW = REPO / "data" / "vec" / "raw" / "cohere_large_10m"
OUT = REPO / "data" / "vec" / "cohere-10m"
URL = "https://assets.zilliz.com/benchmark/cohere_large_10m/"
N, D, GT_K = 10_000_000, 768, 100


def fetch(name):
    out = RAW / name
    if not out.exists():
        subprocess.run(["sh", str(REPO / "lab" / "vec" / "fetch.sh"), URL + name, str(out), "8"], check=True)
    return out


def unit(x):
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", type=int, default=20, help="queries checked against a brute-force scan")
    a = ap.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "base.f32"
    if not path.exists():
        with open(path, "wb") as f:
            f.truncate(N * D * 4)
    base = np.memmap(path, dtype=np.float32, mode="r+", shape=(N, D))
    pos_path = OUT / "pos.i32"  # pos[id] = the row holding that id
    if not pos_path.exists():
        np.full(N, -1, dtype=np.int32).tofile(pos_path)
    pos = np.memmap(pos_path, dtype=np.int32, mode="r+", shape=(N,))
    seen = 0
    for i in range(10):
        name = f"shuffle_train-{i:02d}-of-10.parquet"
        mark = OUT / f".written-{i:02d}"
        if mark.exists():
            seen += int(mark.read_text())
            continue
        f = fetch(name)
        rows = 0
        for batch in pq.ParquetFile(f).iter_batches(batch_size=20_000, columns=["id", "emb"]):
            ids = batch.column(0).to_numpy()
            emb = batch.column(1)
            x = emb.flatten().to_numpy(zero_copy_only=False).reshape(len(ids), -1).astype(np.float32)
            if x.shape[1] != D or ids.min() < 0 or ids.max() >= N:
                sys.exit(f"{name}: unexpected ids or width")
            base[seen + rows : seen + rows + len(ids)] = unit(x)
            pos[ids] = np.arange(seen + rows, seen + rows + len(ids), dtype=np.int32)
            rows += len(ids)
        base.flush()
        pos.flush()
        mark.write_text(str(rows))
        f.unlink()
        seen += rows
        print(f"{name}: {rows} rows ({seen} in all)", flush=True)
    if seen != N or (pos < 0).any():
        sys.exit(f"{seen} rows written, expected {N}, or ids missing")
    q = pq.read_table(fetch("test.parquet"), columns=["emb"]).column(0).combine_chunks()
    queries = unit(q.flatten().to_numpy(zero_copy_only=False).reshape(len(q), -1).astype(np.float32))
    queries.tofile(OUT / "queries.f32")
    nb = pq.read_table(fetch("neighbors.parquet"))
    cols = nb.column_names
    near = nb.column(cols[-1]).combine_chunks()
    near = pos[near.flatten().to_numpy(zero_copy_only=False).reshape(len(near), -1)[:, :GT_K].astype(np.int64)]
    q64 = queries.astype(np.float64)
    gt = np.empty((len(queries), GT_K), dtype=np.int32)
    gd = np.empty((len(queries), GT_K), dtype=np.float64)
    for i in range(len(queries)):
        ids = np.sort(near[i])
        d = ((base[ids].astype(np.float64) - q64[i]) ** 2).sum(1)
        order = np.lexsort((ids, d))
        gt[i], gd[i] = ids[order], d[order]
    gt.tofile(OUT / "gt.i32")
    gd.tofile(OUT / "gt.f64")
    # the shipped neighbours against a brute-force scan, on a sample of queries
    sample = np.arange(a.check)
    best = np.full((len(sample), 10), np.inf)
    best_id = np.zeros((len(sample), 10), dtype=np.int64)
    for s in range(0, N, 200_000):
        b = base[s : s + 200_000]
        d = 2.0 - 2.0 * (queries[sample] @ b.T)
        part = np.argpartition(d, 10, axis=1)[:, :10]
        cd = np.concatenate([best, np.take_along_axis(d, part, 1)], 1)
        ci = np.concatenate([best_id, part + s], 1)
        keep = np.argsort(cd, axis=1)[:, :10]
        best, best_id = np.take_along_axis(cd, keep, 1), np.take_along_axis(ci, keep, 1)
    agree = float(np.mean([len(set(best_id[j]) & set(gt[j][:10])) / 10 for j in range(len(sample))]))
    meta = {"n": N, "d": D, "nq": len(queries), "metric": "cos", "gt_k": GT_K, "gt_source": "neighbors.parquet",
            "gt_top10_agreement_with_brute_force": agree, "gt_checked_queries": int(len(sample))}
    (OUT / "meta.json").write_text(json.dumps(meta))
    print(OUT, meta, file=sys.stderr)


if __name__ == "__main__":
    main()
