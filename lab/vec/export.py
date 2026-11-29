"""Inputs for the Rust kernel lab: the PCA-rotated dataset and a k-means partition of it.

Writes data/vec/<dataset>/kernel/: y.f32 (rotated, centred base), yq.f32 (queries, same transform),
cent.f32 (centroids), assign.i32 (list of each row), sigma.f32 (per-coordinate std), meta.json.
The kernel reads the original base.f32 / queries.f32 too, for exact distances.

Usage: python -I lab/vec/export.py cohere-100k [--lists N]
"""
import argparse, json, sys

import faiss
import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset
from e01_bounds import pca


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--lists", type=int)
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    out = ROOT / a.dataset / "kernel"
    out.mkdir(exist_ok=True)
    mu, P, lam = pca(ds.base)
    y = np.lib.format.open_memmap(out / "y.npy", mode="w+", dtype=np.float32, shape=(ds.n, ds.d))
    for s in range(0, ds.n, 100_000):
        y[s : s + 100_000] = (ds.base[s : s + 100_000] - mu) @ P
    lists = a.lists or int(np.sqrt(ds.n))
    km = faiss.Kmeans(ds.d, lists, niter=10, seed=1, max_points_per_centroid=256)
    km.train(np.ascontiguousarray(y[: min(ds.n, 256 * lists)]))
    assign = np.concatenate([km.index.search(np.ascontiguousarray(y[s : s + 100_000]), 1)[1][:, 0] for s in range(0, ds.n, 100_000)])
    np.asarray(y).tofile(out / "y.f32")
    (out / "y.npy").unlink()
    ((ds.queries - mu) @ P).astype(np.float32).tofile(out / "yq.f32")
    km.centroids.astype(np.float32).tofile(out / "cent.f32")
    assign.astype(np.int32).tofile(out / "assign.i32")
    np.sqrt(lam).astype(np.float32).tofile(out / "sigma.f32")
    (out / "meta.json").write_text(json.dumps({"n": ds.n, "d": ds.d, "nq": ds.nq, "lists": lists}))
    print(out, "lists", lists, "largest", int(np.bincount(assign).max()))


if __name__ == "__main__":
    main()
