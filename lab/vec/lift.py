"""A prepared dataset placed in more dimensions, for engines' limits on wide vectors (no real 3,072-d
set, such as text-embedding-3-large's, is reachable from this lab's machine).

  python -I lab/vec/lift.py openai-500k openai3072-200k --n 200000 --d 3072 [--noise 0.3]

Each row x (and each query) becomes normalize(Q x + noise * P z): Q is a random map with orthonormal
columns (a rotation into the first d0 of d directions), z a standard normal draw of its own, and P
projects it onto the d - d0 directions Q leaves out, scaled to length 1. So the rows keep their
structure in d0 directions and have a floor of independent noise in the others: an index cannot
code a tail of zeros, as it could if the new directions were empty. The ground truth (top 100 by
cosine, `gt_k`) is computed anew in d dimensions, exactly (float64 over the float32 rows).
"""
import argparse, json, sys

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log


def lift(x, Q, rest, noise, rng):
    """normalize(Q x + noise * (unit noise in the directions `rest` spans)), as float32."""
    y = x.astype(np.float64) @ Q.T
    z = rng.standard_normal((len(x), rest.shape[1])) @ rest.T
    z /= np.linalg.norm(z, axis=1, keepdims=True)
    y += noise * np.linalg.norm(x, axis=1, keepdims=True) * z
    y /= np.linalg.norm(y, axis=1, keepdims=True)
    return y.astype(np.float32)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("name")
    ap.add_argument("--n", type=int, default=200_000)
    ap.add_argument("--d", type=int, default=3072)
    ap.add_argument("--noise", type=float, default=0.3)
    ap.add_argument("--seed", type=int, default=3072)
    a = ap.parse_args()
    src = Dataset(a.source)
    d0, d, n, nq, k = src.d, a.d, min(a.n, src.n), src.nq, 100
    rng = np.random.default_rng(a.seed)
    basis, _ = np.linalg.qr(rng.standard_normal((d, d)))  # d x d orthonormal
    Q, rest = basis[:, :d0], basis[:, d0:]
    out = ROOT / a.name
    out.mkdir(parents=True, exist_ok=True)
    base = np.memmap(out / "base.f32", mode="w+", dtype=np.float32, shape=(n, d))
    for s in range(0, n, 10_000):
        base[s : s + 10_000] = lift(np.asarray(src.base[s : s + 10_000]), Q, rest, a.noise, rng)
    queries = lift(src.queries, Q, rest, a.noise, rng)
    # exact top k by cosine (unit rows): float32 scores to shortlist 4k, then float64 to rank them
    best = np.full((nq, 0), -1, dtype=np.int64)
    best_s = np.full((nq, 0), -np.inf)
    for s in range(0, n, 20_000):
        sims = queries @ base[s : s + 20_000].T
        top = np.argpartition(-sims, 4 * k, axis=1)[:, : 4 * k] if sims.shape[1] > 4 * k else np.tile(np.arange(sims.shape[1]), (nq, 1))
        best = np.concatenate([best, top + s], axis=1)
        best_s = np.concatenate([best_s, np.take_along_axis(sims, top, axis=1)], axis=1)
        keep = np.argsort(-best_s, axis=1)[:, : 4 * k]
        best, best_s = np.take_along_axis(best, keep, axis=1), np.take_along_axis(best_s, keep, axis=1)
    best = np.sort(best, axis=1)
    exact = np.stack([np.asarray(base[best[i]], dtype=np.float64) @ queries[i].astype(np.float64) for i in range(nq)])
    order = np.argsort(-exact, axis=1, kind="stable")[:, :k]
    gt = np.take_along_axis(best, order, axis=1).astype(np.int32)
    gt_d = 1.0 - np.take_along_axis(exact, order, axis=1)
    base.flush()
    del base
    queries.tofile(out / "queries.f32")
    gt.tofile(out / "gt.i32")
    gt_d.tofile(out / "gt.f64")
    (out / "meta.json").write_text(json.dumps({"n": n, "d": d, "nq": nq, "metric": "cos", "gt_k": k, "lifted_from": a.source, "noise": a.noise, "seed": a.seed}))
    # how much the noise moved the neighbours: the share of each query's top 10 among the same n rows
    # in the source's own d0 dimensions that is still in its top 10 here
    src_sims = np.concatenate([src.queries @ np.asarray(src.base[s : s + 20_000]).T for s in range(0, n, 20_000)], axis=1)
    src_top = np.argpartition(-src_sims, 10, axis=1)[:, :10]
    kept = np.mean([len(set(src_top[i]) & set(gt[i, :10])) / 10 for i in range(nq)])
    log("lift", a.name, source=a.source, n=n, d=d, noise=a.noise, top10_kept=f"{kept:.3f}")


if __name__ == "__main__":
    main()
