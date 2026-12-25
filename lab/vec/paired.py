"""calipers and Qdrant side by side: both servers up, every setting of both in each round, about a minute a round.

A shared cloud machine changes its speed from minute to minute (JOURNAL P158: the same library on the same index cost
1.70 ms of CPU a query, and 1.27 ms eight minutes later), so blocks of one system after the other do not compare them well.
Here each round runs each setting once, in an order that turns by one each round, and the result is the ratio of the two in
the same round. Servers on cores 0 to 2, compiled clients on core 3 (srvonly.py). Each round also logs the share of CPU
time that the host took away (steal, /proc/stat) and the speed of a memory copy.

    python -I lab/vec/paired.py run served|t1000|t10000|t100 POSTMASTER_PID QDRANT_PID       (paired.sh starts the servers)
    python -I lab/vec/paired.py qdrant PART LABEL ROUND QDRANT_PID     one round of one Qdrant server (qbinaries.sh)
    python -I lab/vec/paired.py table [LOG]              the ratios, from log.tsv's rows of the last run of each part
"""
import os, sys, time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pgbench, srvonly
from common import LOG, Dataset, log
from srvonly import DIR, NQ, PGCLIENT, QCLIENT, QD_URL, recall, taskset, truth

ROUNDS = int(os.environ.get("ROUNDS", "12"))
# part -> (collection, its filter for qclient, [(filter, calipers's lists)], [(filter, hnsw_ef, oversampling)], the pairs)
# (0 lists: exact; filter 0: none; the pairs are of settings with the nearest recall)
PARTS = {
    "served": ("cohere_1m_int8_m32", "", [(0, 512), (0, 1024), (100, 4096), (100, 6144)], [(0, 64, 2.0), (0, 128, 2.0), (0, 256, 2.0), (100, 64, 2.0), (100, 128, 2.0)],
               [((0, 512), (0, 64, 2.0)), ((0, 1024), (0, 128, 2.0)), ((0, 1024), (0, 256, 2.0)), ((100, 4096), (100, 64, 2.0)), ((100, 6144), (100, 128, 2.0))]),
    "t1000": ("cohere_1m_int8_t1000", "k", [(1000, 0)], [(1000, 64, 2.0)], [((1000, 0), (1000, 64, 2.0))]),
    "t10000": ("cohere_1m_int8_t10000", "k", [(10000, 0)], [(10000, 64, 2.0)], [((10000, 0), (10000, 64, 2.0))]),
    "t100": ("cohere_1m_int8_t100", "k", [(100, 2048), (100, 3072), (100, 4096)], [(100, 128, 2.0), (100, 256, 2.0), (100, 512, 2.0)],
             [((100, 2048), (100, 128, 2.0)), ((100, 3072), (100, 256, 2.0)), ((100, 4096), (100, 512, 2.0))]),
}


def steal():
    v = [int(x) for x in open("/proc/stat").readline().split()[1:9]]
    return v[7], sum(v)


def copy_speed(a, b):
    t = time.perf_counter()
    for _ in range(4):
        np.copyto(b, a)
    return 4 * a.nbytes / (time.perf_counter() - t) / 1e9


def run(part, pg_pid, qd_pid):
    import psycopg
    coll, kw, ps, qs, _ = PARTS[part]
    ds = Dataset("cohere-1m")
    t, own = pgbench.table(ds), pgbench.index_name(ds, "calipers")
    gts = {keep: truth(ds, keep) for keep in {x[0] for x in ps}}
    a, b = np.ones(32 << 20, np.float64), np.zeros(32 << 20, np.float64)  # (256 MB each)

    def calipers(keep, lists, clients, ids="-"):
        where = f"WHERE (id % {keep}) = {pgbench.residue(keep)} " if keep else ""
        sql = f"SELECT id FROM {t} {where}ORDER BY embedding <=> $1 LIMIT 10"
        return taskset([PGCLIENT, pgbench.DSN, DIR / "q.f32", ds.d, NQ, clients, sql, ids, "SET enable_seqscan = off", f"SET calipers.probes = {lists}"], pg_pid)

    def qdrant(keep, ef, os_, clients, ids="-"):
        return taskset([QCLIENT, QD_URL, coll, DIR / "q.f32", ds.d, NQ, clients, ef, os_, f"{kw}{keep}" if keep else 0, ids], qd_pid)

    items = [("calipers", x) for x in ps] + [("qdrant", x) for x in qs]
    call = {"calipers": calipers, "qdrant": qdrant}
    with psycopg.connect(pgbench.DSN, autocommit=True) as c:
        others = [n for n in pgbench.index_names(c, ds) if n != own]
        flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
        c.execute(flip, (False, others))
        try:
            c.execute(f"SELECT calipers_prewarm('{own}'::regclass)")
            for keep, lists in ps:  # (each setting must read calipers's index)
                where = f"WHERE (id %% {keep}) = {pgbench.residue(keep)} " if keep else ""
                with c.transaction(force_rollback=True):
                    c.execute("SET LOCAL enable_seqscan = off")
                    c.execute(f"SET LOCAL calipers.probes = {lists}")
                    plan = "\n".join(srvonly.text(r[0]) for r in c.execute(f"EXPLAIN SELECT id FROM {t} {where}ORDER BY embedding <=> %s::vector LIMIT 10", (str(ds.queries[0].tolist()),)).fetchall())
                if own not in plan:
                    sys.exit(f"under 1 in {keep or 1} the plan does not read {own}")
            rec = {}
            for name, x in items:  # (untimed: the pages each reads in memory, and the recall)
                ids = DIR / "ids-paired.txt"
                call[name](*x, 1, ids)
                rec[name, x] = recall(ids, gts[x[0]])
            for r in range(ROUNDS):
                s0, n0, speed = *steal(), copy_speed(a, b)
                order = items[r % len(items):] + items[:r % len(items)]
                if r % 2:
                    order.reverse()
                rows = []
                for name, x in order:
                    one, many = call[name](*x, 1), call[name](*x, 8)
                    rows.append((name, x, one, many))
                s1, n1 = steal()
                for name, x, one, many in rows:
                    log("paired", ds.name, part=part, round=r, engine=name, setting=f"probes={x[1]}" if name == "calipers" else f"hnsw_ef={x[1]},oversampling={x[2]}",
                        keep_one_in=x[0] or 1, recall=f"{rec[name, x]:.4f}", ms_median=one["ms_median"], ms_p95=one["ms_p95"], srv_cpu_ms_1=one["srv_cpu_ms"],
                        clients=8, qps=many["qps"], srv_cpu_ms=many["srv_cpu_ms"], steal=f"{(s1 - s0) / max(n1 - n0, 1):.4f}", copy_gb_s=f"{speed:.1f}", nq=NQ)
                print(f"{part} round {r}: steal {(s1 - s0) / max(n1 - n0, 1):.3f}, copy {speed:.1f} GB/s, " +
                      ", ".join(f"{name} {x[0]}/{x[1]} {many['srv_cpu_ms']}" for name, x, one, many in rows), flush=True)
        finally:
            c.execute(flip, (True, others))


def qdrant_round(part, label, rnd, pid):
    """One round of a part's Qdrant settings: qbinaries.sh starts another binary or mode of Qdrant for each."""
    coll, kw, _, qs, _ = PARTS[part]
    ds = Dataset("cohere-1m")
    for keep, ef, os_ in qs:
        def go(clients, ids="-"):
            return taskset([QCLIENT, QD_URL, coll, DIR / "q.f32", ds.d, NQ, clients, ef, os_, f"{kw}{keep}" if keep else 0, ids], pid)
        ids = DIR / "ids-paired.txt"
        go(1, ids)  # (untimed: the pages it reads in memory)
        one, many = go(1), go(8)
        log("paired_qdrant", ds.name, part=part, round=rnd, server=label, setting=f"hnsw_ef={ef},oversampling={os_}", keep_one_in=keep or 1,
            recall=f"{recall(ids, truth(ds, keep)):.4f}", ms_median=one["ms_median"], srv_cpu_ms_1=one["srv_cpu_ms"], clients=8, qps=many["qps"], srv_cpu_ms=many["srv_cpu_ms"], nq=NQ)


def table(path):
    rows = {}
    for line in open(path):
        p = line.rstrip("\n").split("\t")
        if len(p) > 1 and p[1] == "paired":
            d = dict(x.split("=", 1) for x in p[3:])
            if d["round"] == "0" and rows.get(d["part"], {}).get("round") != "0":
                rows[d["part"]] = {}
            rows[d["part"]]["round"] = d["round"]
            engine = d["engine"].replace("proven", "calipers")  # (its name in the rows logged before the rename)
            rows[d["part"]].setdefault((engine, int(d["keep_one_in"]) if d["keep_one_in"] != "1" else 0, d["setting"]), []).append(d)
    for part, (_, _, _, _, pairs) in PARTS.items():
        if part not in rows:
            continue
        for (pk, pl), (qk, ef, os_) in pairs:
            P, Q = rows[part]["calipers", pk, f"probes={pl}"], rows[part]["qdrant", qk, f"hnsw_ef={ef},oversampling={os_}"]
            out = []
            for f in ("srv_cpu_ms", "ms_median", "qps"):
                x, y = np.array([float(d[f]) for d in P]), np.array([float(d[f]) for d in Q])
                q = np.sort(x / y)
                out.append(f"{f}: calipers {np.median(x):.3g} ({x.min():.3g} to {x.max():.3g}), Qdrant {np.median(y):.3g} ({y.min():.3g} to {y.max():.3g}), "
                           f"ratio {np.median(q):.2f} (middle half {np.quantile(q, .25):.2f} to {np.quantile(q, .75):.2f})")
            print(f"{part}, 1 in {pk or 1}: calipers {pl} lists ({P[0]['recall']}), Qdrant ef {ef} ({Q[0]['recall']}), {len(P)} rounds\n   " + "\n   ".join(out))


if __name__ == "__main__":
    if sys.argv[1] == "qdrant":
        qdrant_round(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
        sys.exit()
    table(sys.argv[2] if len(sys.argv) > 2 else LOG) if sys.argv[1] == "table" else run(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
