"""Which query feature tells how many lists a query needs? An offline model of calipers's recall table.

calipers.recall picks one list count for a target: the first that reached it when the build used
up to 200 of its own rows as queries. Queries unlike the rows need more (drift.py: with the index on
side A of Cohere 1M, side B's queries found 0.833 for a target of 0.9). This models the lists only:
k-means lists over side A's rows (n/64 of them, as calipers makes), each query's lists ranked by centre
distance, and the share of its true 10 nearest (among side A's rows) in its nearest c lists, for c =
1, 2, 4, ... (calipers also drops rows inside the lists it reads; that is left out here).

Three sets of queries: CAL rows of side A as the build would use them (each one's own row set
aside), and the dataset's queries on side A and on side B. For each: features known before or
after a first search, and the share found at each count. It prints, for each target, the recall
each set gets with (a) the one count from the calibration rows, as calipers does now, and (b) a count
for each feature bucket: the calibration rows split into BUCKETS by the feature, each bucket's own
count, and a query given the count of the bucket its feature falls in (past the last bucket: the
last bucket's count, doubled for each doubling of a distance feature past the bucket's top).

    OMP_NUM_THREADS=1 nice -n 19 python -I lab/vec/recall_features.py
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import drift as D

CAL = int(os.environ.get("CAL", "400"))
BUCKETS = int(os.environ.get("BUCKETS", "4"))
NQ = D.NQ
ds = D.ds
rng = np.random.default_rng(3)


def kmeans(x, lists, iters=6, sample=96_000):
    s = x[rng.choice(len(x), min(sample, len(x)), replace=False)]
    c = s[rng.choice(len(s), lists, replace=False)].copy()
    for it in range(iters):
        a = assign(s, c)
        for l in range(lists):
            m = a == l
            if m.any():
                c[l] = s[m].mean(0)
        print(f"k-means pass {it + 1}", flush=True)
    return c


def assign(x, c):
    out = np.empty(len(x), dtype=np.int32)
    c2 = (c * c).sum(1)
    for a in range(0, len(x), 20_000):
        out[a:a + 20_000] = np.argmin(c2[None, :] - 2 * x[a:a + 20_000] @ c.T, axis=1)
    return out


def main():
    t = time.time()
    rank, on_b = D.sides()
    side_a = np.flatnonzero(rank < D.FROM)
    x = np.concatenate([D.unit(ds.base[a:min(a + 100_000, D.W.BASE)]) for a in range(0, D.W.BASE, 100_000)])[side_a]
    lists = len(x) // 64
    print(f"{len(x)} rows, {lists} lists ({time.time() - t:.0f} s)", flush=True)
    cent = kmeans(x, lists)
    of = assign(x, cent)
    c2 = (cent * cent).sum(1)
    ladder = [1 << i for i in range(16) if 1 << i < lists]

    def measure(q, self_rows=None):
        """Per query: [features], [share of the true 10 in the nearest c lists, for c in ladder]."""
        feats, shares = [], []
        for i, v in enumerate(q):
            d2 = 2.0 - 2.0 * (x @ v)
            if self_rows is not None:
                d2[self_rows[i]] = np.inf
            top = np.argpartition(d2, 10)[:10]
            dk2 = d2[top].max()
            cd = c2 - 2 * (cent @ v) + 1.0
            order = np.argsort(cd)
            pos = np.empty(lists, dtype=np.int64)
            pos[order] = np.arange(lists)
            need = pos[of[top]]
            shares.append([(need < c).mean() for c in ladder])
            # features: nearest centre's squared distance; the 10th nearest row's; contrast of the
            # nearest centre against the 16th; the 10th row against the nearest centre
            feats.append([cd[order[0]], dk2, cd[order[0]] / cd[order[15]], dk2 / max(cd[order[0]], 1e-9)])
        return np.array(feats), np.array(shares)

    cal_rows = rng.choice(len(x), CAL, replace=False)
    sets = {"calibration rows": measure(x[cal_rows], cal_rows)}
    qa = D.unit(ds.queries[:NQ])
    sets["queries, side A"] = measure(qa[~on_b[:NQ]])
    sets["queries, side B"] = measure(qa[on_b[:NQ]])
    names = ["centre d2", "10th d2", "contrast 1/16", "10th/centre"]
    for name, (f, _) in sets.items():
        print(name, " ".join(f"{n}: median {np.median(f[:, j]):.3f} p90 {np.percentile(f[:, j], 90):.3f}" for j, n in enumerate(names)), flush=True)
    cf, cs = sets["calibration rows"]
    for target in (0.9, 0.95, 0.99):
        first = lambda share: next((c for c, r in zip(ladder, share) if r >= target), lists)
        one = first(cs.mean(0))
        print(f"\ntarget {target}: one count {one}")
        for name, (f, s) in sets.items():
            at = lambda counts: np.mean([si[ladder.index(c)] if c in ladder else 1.0 for si, c in zip(s, counts)])
            line = f"  {name:18s} one count: {at([one] * len(s)):.4f}"
            for j, n in enumerate(names):
                edges = np.quantile(cf[:, j], np.linspace(0, 1, BUCKETS + 1))
                bucket = np.clip(np.searchsorted(edges, cf[:, j], side="right") - 1, 0, BUCKETS - 1)
                per = [first(cs[bucket == b].mean(0)) if (bucket == b).any() else lists for b in range(BUCKETS)]
                per = np.maximum.accumulate(per) if j in (0, 1, 2) else per  # a farther or less clear query never gets fewer lists
                qb = np.clip(np.searchsorted(edges, f[:, j], side="right") - 1, 0, BUCKETS - 1)
                counts = []
                for v, b in zip(f[:, j], qb):
                    c = per[b]
                    if v > edges[-1] and j in (0, 1):
                        c = int(min(lists, c * 2 ** np.ceil(np.log2(v / edges[-1]))))
                    counts.append(next((p for p in ladder if p >= c), lists))
                line += f" | {n}: {at(counts):.4f} ({np.mean(counts):.0f} lists)"
            print(line, flush=True)


if __name__ == "__main__":
    main()
