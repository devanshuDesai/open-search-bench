"""The second hill: approximate search. How much must be scanned to reach a recall?

The scan inside a list is exact (every row not calipers out is scored), so a query's recall after
its first p lists is the share of its true top 10 held by those lists. A partition and a probing
order can therefore be scored from the ground truth alone, with no noise.

An idea is a module `lab/vec/ideas/<name>.py` with

    def prepare(env):            # the partition: built from env.Y (n x 128, the leading PCA
        return state             #   coordinates), env.Yfull (all 768, on disk) and env.train_queries()
    def order(env, state, qs):   # for query numbers qs: array (len(qs), P) of list numbers, in probing order

`state` is a dict with `off` and `rows` (list i holds rows[off[i]:off[i+1]]; a row may be stored in
several lists, and every stored copy is scanned and counted) and `rank_cost`: what choosing the
lists costs per query, in rows, at RANK_F32 = 3.0 per float32 centroid of 128 coordinates compared
and RANK_I8 = 0.75 per int8 one (a row scanned costs about 5 ns, a float centroid 15). Optionally
`row_cost`: what scanning one row of this layout costs relative to the baseline's (default 1.0).

    cost(query, p lists) = rank_cost + row_cost x (rows in the p lists) + LIST x p        in rows

For each target recall the scorer takes the smallest p whose mean recall on the train queries
(even numbers) reaches it, and reports the mean recall and cost of that p on the test queries (odd).
The score is the cost at 0.98. `copies` is rows stored / rows: what multiple assignment costs in size.

Usage: python -I lab/vec/hill2.py <idea> [--dataset cohere-1m] [--note ...]
"""
import argparse, importlib, os, sys, time

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log

K, LIST, RANK_F32, RANK_I8 = 10, 2.0, 3.0, 0.75
TARGETS = (0.90, 0.95, 0.98, 0.99)


class Env:
    def __init__(self, dataset):
        self.ds = ds = Dataset(dataset)
        self.n, self.d, self.lead = ds.n, ds.d, 128
        kd = ROOT / dataset / "kernel"
        self.Yfull = np.memmap(kd / "y.f32", dtype=np.float32, mode="r", shape=(ds.n, ds.d))
        self.Y = np.concatenate([np.ascontiguousarray(self.Yfull[s : s + 100_000, : self.lead]) for s in range(0, ds.n, 100_000)])
        self.Q = np.fromfile(kd / "yq.f32", dtype=np.float32).reshape(ds.nq, ds.d)  # the queries, same rotation
        self.train, self.test = np.arange(0, ds.nq, 2), np.arange(1, ds.nq, 2)

    def train_queries(self):
        return self.Q[self.train]


def curves(env, state, order, qs):
    """Per query and per number of lists probed: rows scanned so far, and true top-10 rows found."""
    off, rows = np.asarray(state["off"]), np.asarray(state["rows"])
    size = np.diff(off)
    hit = np.flatnonzero(np.isin(rows, env.ds.gt[qs, :K]))  # the stored copies of rows that matter
    where = {}  # row -> lists holding a copy
    for r, l in zip(rows[hit], np.searchsorted(off, hit, side="right") - 1):
        where.setdefault(int(r), []).append(int(l))
    scanned = np.cumsum(size[order], axis=1)
    found = np.zeros(order.shape)
    for i, q in enumerate(qs):
        rank = {l: p for p, l in enumerate(order[i])}
        first = [min((rank.get(l, 1 << 30) for l in where.get(int(r), [])), default=1 << 30) for r in env.ds.gt[q, :K]]
        found[i] = np.cumsum(np.bincount([f for f in first if f < order.shape[1]], minlength=order.shape[1]))
    return scanned, found / K


def score(env, idea):
    state = idea.prepare(env)
    out = {"lists": len(state["off"]) - 1, "copies": len(state["rows"]) / env.n}
    tr = curves(env, state, np.asarray(idea.order(env, state, env.train)), env.train)
    te = curves(env, state, np.asarray(idea.order(env, state, env.test)), env.test)
    rank, row = state["rank_cost"], state.get("row_cost", 1.0)
    for t in TARGETS:
        ok = np.flatnonzero(tr[1].mean(0) >= t)
        if len(ok) == 0:
            out[f"cost@{t}"] = "unreached"
            continue
        p = ok[0]
        out[f"cost@{t}"] = f"{rank + row * te[0][:, p].mean() + LIST * (p + 1):.0f}"
        out[f"at@{t}"] = f"p={p + 1},recall={te[1][:, p].mean():.4f},rows={te[0][:, p].mean():.0f}"
    return out


def main():
    if not os.environ.get("VEC_LAB_JOB"):  # every run goes through the lab's limits (job.py)
        os.execv(sys.executable, [sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "job.py"), os.path.abspath(__file__), *sys.argv[1:]])
    ap = argparse.ArgumentParser()
    ap.add_argument("idea")
    ap.add_argument("--dataset", default="cohere-1m")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    sys.path.insert(0, __file__.rsplit("/", 1)[0] + "/ideas")
    start = time.perf_counter()
    r = score(Env(a.dataset), importlib.import_module(a.idea))
    log("hill2", a.dataset, idea=a.idea, **r, seconds=f"{time.perf_counter() - start:.0f}", note=a.note)


if __name__ == "__main__":
    main()
