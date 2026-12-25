"""How often a calipers_calibrate table misses its target on queries it was not measured on.

drift.py calibrated once, on one sample of 500 queries, and checked one held-out set of 500. This
measures, for each of drift.py's three phases (side A only; side B loaded into side A's index;
rebuilt on both sides), every query's share of its true 10 nearest at each list count of the build's
table: the exact search (calipers.recall = 1) and then each count, searched as calipers_calibrate and
calipers.recall search it (calipers.probes = count, calipers.tail 0.5, calipers.hedge 0.4). With that
matrix the rest is arithmetic, done here as pg_calipers does it:

- calipers_calibrate on a sample stores, for each count, the mean share less two standard errors
  (and, since pg_calipers 71b3ea6, 1.5 |skewness| / sqrt(n) more where the shares are skewed to the
  low side; SKEW=0 gives the earlier margin), or the Wilson lower bound (z = 2) of the share of all
  the true nearest found, if lower;
- calipers.recall picks the first count whose stored share reaches the target (none: every list,
  which is exact);
- the held-out queries then find their mean share at that count.

So SPLITS random splits of the 1,000 queries cost no more searches than one.

Phase 2 studies an index that keeps its side-A lists, so calipers.reindex_growth is 0 (ALTER SYSTEM)
for it: since pg_calipers 347dfe5 the default rebuilds the index while side B loads, as side B's rows
go to lists several times as long as the build's (twice in one run: at 593k and 800k rows held).
The setting is reset afterwards. Reported, for each
phase and sample size: how often the held-out set's mean misses the target, overall and for its
side-B queries alone; the same for the plain mean (the first version) and the build's table; a
sample of side-A queries alone applied to side-B queries (a stale sample); and the phase-1 table
kept through the phase-2 load. Each miss rate is logged beside the rate a bound sitting exactly
on the target would give by sampling alone (miss_if_bound_on_target: 0.029, 0.037 and 0.079 for
samples of 100, 200 and 500 of 1,000), and every rate is for splits of this one pool of 1,000. One check runs calipers_calibrate itself on one split and sweeps
calipers.recall on the held-out queries, to see that the arithmetic matches the extension.

    VECBENCH_PG=~/vecbench/pg-F BULK_REUSE=1 WRITES_BASE=800000 python -I lab/vec/calsplits.py
        (BULK_REUSE=1 keeps writes.py's cluster; without it the cluster is made again)
"""
import math, os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grow as G
import writes as W
import drift as D
from common import log
from pgvector import HalfVector

SPLITS = int(os.environ.get("SPLITS", "1000"))
SIZES = [int(x) for x in os.environ.get("SIZES", "100,200,500").split(",")]
SKEW = os.environ.get("SKEW", "1") == "1"  # 0: the margin of pg_calipers 347dfe5 and before (two standard errors)
TARGETS = (0.9, 0.95, 0.99)
K = 10
ds = G.ds


def shares(c, counts):
    """Each query's share of its exact 10 nearest at each count: a (queries, counts) array."""
    cur = c.cursor(binary=True)
    c.execute("RESET ALL")
    c.execute("SET enable_seqscan = off")
    c.execute("SET calipers.tail = 0.5")
    c.execute("SET calipers.hedge = 0.4")
    out = np.zeros((ds.nq, len(counts)))
    for qi, v in enumerate(ds.queries):
        v = HalfVector(v)
        c.execute("SET calipers.probes = 0")
        c.execute("SET calipers.recall = 1")
        truth = {r[0] for r in cur.execute(G.SQL, (v,)).fetchall()}
        for ci, p in enumerate(counts):
            c.execute(f"SET calipers.probes = {p}")
            got = {r[0] for r in cur.execute(G.SQL, (v,)).fetchall()}
            out[qi, ci] = len(got & truth) / len(truth)
    c.execute("RESET ALL")
    return out


def bounds(s, wilson=True, margin=True):
    """What calipers_calibrate stores for a sample's shares s (queries, counts)."""
    n = len(s)
    p = np.minimum(1, s.mean(0))
    if not margin:
        return p
    se = np.sqrt(np.maximum(0, s.var(0, ddof=1)) / n) if n > 1 else np.full(s.shape[1], 0.5)
    mult = 2.0
    if SKEW:
        # (pg_calipers 71b3ea6 and after: 1.5 |skewness| / sqrt(n) more standard errors where the shares
        # are skewed to the low side, the skewness from the first three raw moments, as it computes them)
        x, x2, x3 = s.mean(0), (s * s).mean(0), (s ** 3).mean(0)
        v = x2 - x * x
        g = np.where(v > 1e-12, (x3 - 3 * x * x2 + 2 * x ** 3) / np.where(v > 1e-12, v, 1) ** 1.5, 0.0)
        mult = 2 + 1.5 * np.maximum(0, -g) / math.sqrt(n)
    b = p - mult * se
    if wilson:
        asked = n * K
        b = np.minimum(b, (p + 2 / asked - 2 * np.sqrt(p * (1 - p) / asked + 1 / asked ** 2)) / (1 + 4 / asked))
    return np.maximum(0, b)


def exact_bound_miss(n, total):
    """How often a held-out mean falls below the target when the bound sits exactly on it, by
    sampling alone: the sample and the held-out set split one pool of `total` queries, so their
    means move in opposite directions, and the gap between them has a standard error
    sqrt(1 + n / (total - n)) times the sample mean's. Phi(-2 / that). Over all queries like the
    sample's (an infinite held-out set) it would be Phi(-2), 0.023."""
    return 0.5 * (1 + math.erf(-2 / math.sqrt(1 + n / (total - n)) / math.sqrt(2)))


def pick(table, target):
    """The column calipers.recall searches for a target: the first count that reached it; -1: every list."""
    hit = np.nonzero(table >= target)[0]
    return int(hit[0]) if len(hit) else -1


def found(s, col):
    """The held-out queries' mean share at a column (-1: every list, exact)."""
    return 1.0 if col < 0 else float(s[:, col].mean())


def study(phase, s, on_b, counts, built, rng, kept=None):
    """Random splits of the queries: a sample of each size calibrates, the rest is held out."""
    nq = len(s)
    for size in SIZES:
        rows = {t: dict(miss=0, miss_b=0, miss_mean=0, miss_built=0, lists=[], found=[], found_b=[]) for t in TARGETS}
        for _ in range(SPLITS):
            perm = rng.permutation(nq)
            cal, held = perm[:size], perm[size:]
            hb = held[on_b[held]]
            stored, plain = bounds(s[cal]), bounds(s[cal], margin=False)
            for t in TARGETS:
                r = rows[t]
                col = pick(stored, t)
                f, fb = found(s[held], col), found(s[hb], col)
                r["miss"] += f < t
                r["miss_b"] += fb < t
                r["miss_mean"] += found(s[held], pick(plain, t)) < t
                r["miss_built"] += found(s[held], pick(built, t)) < t
                r["lists"].append(counts[col] if col >= 0 else 0)
                r["found"].append(f)
                r["found_b"].append(fb)
        for t in TARGETS:
            r = rows[t]
            lists = np.array(r["lists"])
            log("calsplits", W.DS, build=W.LABEL, phase=phase, sample=size, held_out=nq - size, splits=SPLITS, target=t,
                miss=f"{r['miss'] / SPLITS:.3f}", miss_if_bound_on_target=f"{exact_bound_miss(size, nq):.3f}", miss_side_b=f"{r['miss_b'] / SPLITS:.3f}",
                miss_plain_mean=f"{r['miss_mean'] / SPLITS:.3f}", miss_build_table=f"{r['miss_built'] / SPLITS:.3f}",
                found_p5=f"{np.percentile(r['found'], 5):.4f}", found_median=f"{np.median(r['found']):.4f}",
                found_b_p5=f"{np.percentile(r['found_b'], 5):.4f}", found_b_median=f"{np.median(r['found_b']):.4f}",
                lists_median=int(np.median(lists[lists > 0])) if (lists > 0).any() else 0, every_list=f"{(lists == 0).mean():.3f}",
                lists_build_table=counts[pick(built, t)] if pick(built, t) >= 0 else 0)
    # A stale sample: side-A queries only, applied to side-B queries.
    a, b = np.nonzero(~on_b)[0], np.nonzero(on_b)[0]
    stored = bounds(s[a])
    for t in TARGETS:
        col = pick(stored, t)
        log("calsplits", W.DS, build=W.LABEL, phase=phase, sample=f"side A ({len(a)})", held_out=f"side B ({len(b)})", target=t,
            found=f"{found(s[b], col):.4f}", found_on_sample=f"{found(s[a], col):.4f}", lists=counts[col] if col >= 0 else 0)
    # The phase-1 table kept through the phase-2 load (same lists: the index was not built again).
    if kept is not None:
        s1 = kept
        miss = {t: 0 for t in TARGETS}
        got = {t: [] for t in TARGETS}
        for _ in range(SPLITS):
            perm = rng.permutation(nq)
            cal, held = perm[:500], perm[500:]
            stored = bounds(s1[cal])
            for t in TARGETS:
                f = found(s[held], pick(stored, t))
                miss[t] += f < t
                got[t].append(f)
        for t in TARGETS:
            log("calsplits", W.DS, build=W.LABEL, phase=phase, sample="500 measured before the load", held_out=500, splits=SPLITS,
                target=t, miss=f"{miss[t] / SPLITS:.3f}", miss_if_bound_on_target=f"{exact_bound_miss(500, nq):.3f}", found_p5=f"{np.percentile(got[t], 5):.4f}",
                found_median=f"{np.median(got[t]):.4f}")


def check(c, s, counts, rng):
    """calipers_calibrate on one sample of 500, then calipers.recall on the other 500: the extension's own
    table and search, against this arithmetic."""
    perm = rng.permutation(ds.nq)
    cal, held = perm[:500], perm[500:]
    rows = c.execute("SELECT lists, recall FROM calipers_calibrate('g_ix', %s::halfvec[])", ([HalfVector(v) for v in ds.queries[cal]],)).fetchall()
    theirs = np.array([r for _, r in rows])
    ours = bounds(s[cal])
    assert [p for p, _ in rows] == list(counts), (rows, counts)
    cur = c.cursor(binary=True)
    out = []
    for t in TARGETS:
        c.execute("RESET ALL")
        c.execute("SET enable_seqscan = off")
        c.execute(f"SET calipers.recall = {t}")
        got = []
        for qi in held:
            v = HalfVector(ds.queries[qi])
            c.execute("SET calipers.recall = 1")
            truth = {r[0] for r in cur.execute(G.SQL, (v,)).fetchall()}
            c.execute(f"SET calipers.recall = {t}")
            got.append(len({r[0] for r in cur.execute(G.SQL, (v,)).fetchall()} & truth) / len(truth))
        out.append((t, float(np.mean(got)), found(s[held], pick(ours, t))))
    c.execute("SELECT calipers_calibrate('g_ix', '{}'::halfvec[])")
    c.execute("RESET ALL")
    log("calsplits", W.DS, build=W.LABEL, phase="check", stored_max_diff=f"{np.abs(theirs - ours).max():.2e}",
        **{f"found_{t}": f"{a:.4f}/{b:.4f}" for t, a, b in out})
    print("check: stored tables differ by at most %.2e; calipers.recall found / arithmetic:" % np.abs(theirs - ours).max(),
          " ".join(f"{t}: {a:.4f}/{b:.4f}" for t, a, b in out), flush=True)


def main():
    rank, on_b = D.sides()
    rng = np.random.default_rng(7)
    print(f"{on_b.sum()} of {ds.nq} queries on side B", flush=True)
    G.start()
    try:
        with W.connect() as c:
            c.execute("DROP TABLE IF EXISTS drift_rank")
            c.execute("CREATE TABLE drift_rank (id int PRIMARY KEY, r int)")
            with c.cursor().copy("COPY drift_rank (id, r) FROM STDIN") as cp:
                for i in range(W.BASE):
                    cp.write_row((i, int(rank[i])))
            c.execute("CREATE INDEX ON drift_rank (r)")
            c.execute("VACUUM ANALYZE drift_rank")
            c.execute("DROP TABLE IF EXISTS g")
            c.execute(f"CREATE TABLE g (id int, embedding halfvec({ds.d}))")
            c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
            c.execute("INSERT INTO g SELECT b.* FROM base b JOIN drift_rank d USING (id) WHERE d.r < %s ORDER BY id", (D.FROM,))
            c.execute("VACUUM ANALYZE g")
            c.execute(f"CREATE INDEX g_ix ON g USING {D.ENGINES['calipers'][0]}")

            def phase(name, kept=None, same_counts=None):
                built = dict(c.execute("SELECT lists, recall FROM calipers_recall('g_ix'::regclass)").fetchall())
                counts = sorted(built)
                # (a table kept through the load is only comparable if the index was not built again)
                assert same_counts is None or counts == same_counts, (same_counts, counts)
                t = time.perf_counter()
                s = shares(c, counts)
                print(f"{name}: shares of {ds.nq} queries at {len(counts)} counts in {time.perf_counter() - t:.0f} s", flush=True)
                np.save(Path(os.environ.get("OUT", str(W.DIR.parent))) / f"calsplits-{name.replace(' ', '-')}.npy", s)
                study(name, s, on_b, counts, np.array([built[p] for p in counts]), rng, kept)
                return s, counts

            s1, counts1 = phase("side A only")
            check(c, s1, counts1, rng)
            c.execute("ALTER SYSTEM SET calipers.reindex_growth = 0")
            c.execute("SELECT pg_reload_conf()")
            for lo in range(D.FROM, W.BASE, G.CHUNK):
                c.execute("INSERT INTO g SELECT b.* FROM base b JOIN drift_rank d USING (id) WHERE d.r >= %s AND d.r < %s ORDER BY d.r",
                          (lo, min(lo + G.CHUNK, W.BASE)))
            G.wait_for_folds(c)
            c.execute("VACUUM (PARALLEL 0) g")
            c.execute("ANALYZE g")
            G.wait_for_folds(c)
            phase("side B loaded", kept=s1, same_counts=counts1)
            c.execute("ALTER SYSTEM RESET calipers.reindex_growth")
            c.execute("SELECT pg_reload_conf()")
            c.execute("DROP INDEX g_ix")
            c.execute(f"CREATE INDEX g_ix ON g USING {D.ENGINES['calipers'][0]}")
            phase("rebuilt on both sides")
            c.execute("DROP TABLE g")
            c.execute("CHECKPOINT")
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)


if __name__ == "__main__":
    main()
