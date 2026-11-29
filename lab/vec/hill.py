"""The hill: one fixed scorer for every idea about exact (certified) nearest-neighbour scans.

An idea is a module `lab/vec/ideas/<name>.py` with

    def prepare(env):            # the "index": built from env.X (the base vectors) alone;
        return state             #   env.train_queries() may be used too, never the test queries
    def stages(env, state, q):   # for one query vector q (float32, as given)
        return [(kind, bytes, lower), ...]

Each stage says what it reads and what that proves. `lower` is an array with one number per base
row: a lower bound on the row's squared distance to q that uses only what this and earlier stages
read. `bytes` is what the stage reads for each row still alive when it starts: a number, or an
array per row (a summary shared by a group of rows is charged to each as its share, so skipping
whole groups is expressible). `kind` prices a byte by what the scan has to do with it:

    i8 1.0     int8 codes, 16 products an instruction     meta 1.0   per-row or per-group numbers
    nibble 1.4 two 4-bit codes a byte, unpacked first     f32 1.5    floats
    bit 2.0    eight 1-bit codes a byte

A row is alive while its bound is at or below the true 10th-nearest distance (the threshold a real
scan converges to after its first lists). Rows alive after the last stage go to the host, which
fetches the vector and scores it: FETCH byte-equivalents each.

Bytes are not the whole cost of a stage. Timed in the compiled kernel (journal, C04), a stage also
costs work per row that does not depend on how much it reads, and far more when it runs only on
the rows still alive (a cache miss and a mispredicted branch each) than when it sweeps every row:

                 in cache (100k rows)   in memory (1M rows)
    DENSE        240                    60       per row, for a stage run over every row, dead or alive
    SPARSE       1000                   350      per row, for a stage run only on the rows still alive
    FETCH        200,000                75,000   per row left undecided

The two columns are the same nanoseconds measured against two prices of a byte: a table that fits
in cache streams at about 115 GB/s, one that does not at about 50. Both scores are reported
(`cost_per_row` for the first column, `cost_ram` for the second); an idea is kept when it wins on
both. A stage is charged whichever way of running it is cheaper:

    stage = min( all rows x (bytes x price + DENSE),  alive rows x (bytes x price + SPARSE) )
    cost(query) = sum of stages  +  (rows alive at the end) x FETCH

A stage that reads one summary for a group of rows gives a fourth element, `share` (1 / rows in the
group, a number or an array per row): the per-row work is charged once per group, not per row.

With `--probes P` the hill scores approximate search instead: only the rows of the P lists nearest
the query are in play, the threshold is the 10th-nearest among them, costs are per row in play, and
a bound no longer has to be a proof. What it must do is keep the answer: `kept` is the share of the
10 nearest rows in play that no stage dismissed. `valid` is still reported and no longer voids.

The score is the mean cost per row, on the train queries. Every bound is checked against the true
distance: one bound above it voids the run (without `--probes`). Test queries are scored only to confirm a change kept
on train (`--split test`), and a second dataset to confirm it is not about this one.

Usage: python -I lab/vec/hill.py <idea> [--dataset cohere-100k] [--split train|test] [--nq 100] [--k 10]
"""
import argparse, importlib, os, sys, time

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log

PRICE = {"i8": 1.0, "meta": 1.0, "nibble": 1.4, "f32": 1.5, "bit": 2.0}
REGIMES = {"cache": (240.0, 1000.0, 200_000.0), "ram": (60.0, 350.0, 75_000.0)}  # DENSE, SPARSE, FETCH
DENSE, SPARSE, FETCH = REGIMES["cache"]


class Env:
    def __init__(self, dataset, k=10):
        self.ds = Dataset(dataset)
        self.X, self.n, self.d, self.k = self.ds.base, self.ds.n, self.ds.d, k
        self._xn = None

    def queries(self, split, nq=100):
        """Query numbers of a split: train is the even ones, test the odd ones."""
        return list(range(0 if split == "train" else 1, self.ds.nq, 2))[:nq]

    def train_queries(self, nq=200):
        return self.ds.queries[self.queries("train", nq)]

    def lists(self):
        """The dataset's k-means lists: each row's list, and the lists' centres (means of their rows)."""
        assign = np.fromfile(ROOT / self.ds.name / "kernel" / "assign.i32", dtype=np.int32)
        cent = np.zeros((assign.max() + 1, self.d))
        for s in range(0, self.n, 20_000):
            np.add.at(cent, assign[s : s + 20_000], np.asarray(self.X[s : s + 20_000], dtype=np.float64))
        return assign, (cent / np.maximum(np.bincount(assign), 1)[:, None]).astype(np.float32)

    def true_d2(self, q):
        """Exact squared distance of every base row to q, in float64."""
        if self._xn is None:
            self._xn = np.concatenate([(np.asarray(self.X[s : s + 20_000], dtype=np.float64) ** 2).sum(1) for s in range(0, self.n, 20_000)])
        q64 = q.astype(np.float64)
        dot = np.concatenate([np.asarray(self.X[s : s + 20_000], dtype=np.float64) @ q64 for s in range(0, self.n, 20_000)])
        return np.maximum(self._xn + (q64**2).sum() - 2 * dot, 0)


def score(env, idea, split="train", nq=100, probes=0):
    state = idea.prepare(env)
    total, per_stage, fetched, worst, ram, scanned, lost = 0.0, None, 0.0, 0.0, 0.0, 0, 0
    qs = env.queries(split, nq)
    assign, cent = env.lists() if probes else (None, None)
    for qi in qs:
        q = env.ds.queries[qi]
        true = env.true_d2(q)
        # The rows in play: all of them, or those of the `probes` lists nearest the query.
        scope = np.isin(assign, np.argsort(((cent - q) ** 2).sum(1))[:probes]) if probes else np.ones(env.n, dtype=bool)
        m = int(scope.sum())
        tau = np.partition(true[scope], env.k - 1)[env.k - 1]
        alive, rows = scope.copy(), []
        for kind, nbytes, lower, *share in idea.stages(env, state, q):
            lower = np.asarray(lower, dtype=np.float64)
            worst = max(worst, float((lower - true * (1 + 1e-9) - 1e-12).max()))
            b = np.broadcast_to(np.asarray(nbytes, dtype=np.float64) * PRICE[kind], (env.n,))
            sh = np.broadcast_to(np.asarray(share[0] if share else 1.0, dtype=np.float64), (env.n,))
            ball, balive, shall, shalive = float(b[scope].sum()), float(b[alive].sum()), float(sh[scope].sum()), float(sh[alive].sum())
            dense, sparse = ball + DENSE * shall, balive + SPARSE * shalive
            rows.append((alive.sum() / m, min(dense, sparse) / m, float(dense <= sparse), balive / m, ball / m, shall / m, shalive / m))
            total += min(dense, sparse) / m
            rd, rs, _ = REGIMES["ram"]
            ram += min(ball + rd * shall, balive + rs * shalive) / m
            alive &= lower <= tau
        lost += int((scope & (true <= tau) & ~alive).sum())
        fetched += alive.sum()
        total += alive.sum() * FETCH / m
        ram += alive.sum() * REGIMES["ram"][2] / m
        scanned += m
        per_stage = [np.add(a, b) for a, b in zip(per_stage, rows)] if per_stage else [np.array(r) for r in rows]
    nqs = len(qs)
    return {
        "valid": worst <= 0,
        "cost_per_row": total / nqs,
        "cost_ram": ram / nqs,
        "fetched": fetched / nqs,
        "kept": 1 - lost / (nqs * env.k),  # share of the answer (among the rows in play) not dismissed
        "scanned": scanned / nqs,
        # per stage: share of rows alive at its start, d(ense) or s(parse) or m(ixed across queries), cost per row in play
        "stages": " ".join(f"{a / nqs:.4f}{'d' if dn == nqs else 's' if dn == 0 else 'm'}{c / nqs:.1f}" for a, c, dn, *_ in per_stage),
        "bytes_per_row": sum(r[3] for r in per_stage) / nqs,  # byte-equivalents read from rows still alive, before the per-row work
        # enough to re-price a run: per stage, bytes over alive rows | over all rows | groups touched if dense | if sparse (each per row in play)
        "raw": " ".join("|".join(f"{v / nqs:.4g}" for v in r[3:]) for r in per_stage),
        "worst_violation": worst,
    }


def main():
    if not os.environ.get("VEC_LAB_JOB"):  # every run goes through the lab's limits (job.py)
        os.execv(sys.executable, [sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "job.py"), os.path.abspath(__file__), *sys.argv[1:]])
    ap = argparse.ArgumentParser()
    ap.add_argument("idea")
    ap.add_argument("--dataset", default="cohere-100k")
    ap.add_argument("--split", default="train")
    ap.add_argument("--nq", type=int, default=100)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--probes", type=int, default=0, help="approximate mode: score only the rows of this many nearest lists")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    sys.path.insert(0, __file__.rsplit("/", 1)[0] + "/ideas")
    env, start = Env(a.dataset, a.k), time.perf_counter()
    r = score(env, importlib.import_module(a.idea), a.split, a.nq, a.probes)
    mode = dict(probes=a.probes, kept=f"{r['kept']:.4f}", scanned=f"{r['scanned']:.0f}") if a.probes else {}
    log("hill", a.dataset, idea=a.idea, split=a.split, k=a.k, valid=r["valid"], **mode, cost_per_row=f"{r['cost_per_row']:.2f}", cost_ram=f"{r['cost_ram']:.2f}",
        bytes_per_row=f"{r['bytes_per_row']:.2f}", fetched=f"{r['fetched']:.1f}", stages=r["stages"], raw=r["raw"], seconds=f"{time.perf_counter() - start:.0f}", note=a.note)
    if not r["valid"] and not a.probes:
        sys.exit(f"VOID: a bound exceeded the true distance by {r['worst_violation']:.3e}")


if __name__ == "__main__":
    main()
