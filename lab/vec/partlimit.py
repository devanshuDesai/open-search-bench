"""A partitioned table under a LIMIT and a filter the calipers index does not hold (the review of red team round 25's
A3 price). Under a MergeAppend each partition gives only its share of the LIMIT's rows; a price that charges each
partition for the whole LIMIT makes a sequential scan of the whole table win. Which plan does the planner pick, and
which is faster, at 768 dimensions?

On pg-fold: `pl768` = Cohere 1M as halfvec(768) (pg-fold's `cohere_1m_s` rows), 16 hash partitions of about 62,500
rows, g = id % 60 (1.7% of rows a value) with statistics but no index, one calipers index on the parent (embedding
halfvec_cosine_ops). For LIMIT 10 and 100, `WHERE g = 3 ORDER BY embedding <=> q LIMIT k`: the planner's plan (auto),
the calipers scans forced (enable_seqscan, enable_bitmapscan and enable_sort off), and the rest (enable_indexscan off:
a parallel sequential scan and a sort), and that with no parallel workers. Each: one query to warm up, then the
median of NQ queries' client time, and the plan's estimated cost. The auto plan's distances are checked against the
sequential scan's.

    python -I lab/vec/partlimit.py setup      (makes pl768 and its index; about 1.6 GB of table and 0.6 GB of cache)
    python -I lab/vec/partlimit.py run [--nq 8] [--explain]
    python -I lab/vec/partlimit.py drop
Each starts and stops the pg-fold cluster (PORT 28900)."""
import argparse, json, statistics, subprocess, sys, time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tenantmix as tm

T = "pl768"
FORCE = {"auto": [], "calipers": ["enable_seqscan", "enable_bitmapscan", "enable_sort"], "other": ["enable_indexscan"],
         "other, serial": ["enable_indexscan", "max_parallel_workers_per_gather"]}


def plan_kind(c, sql, q):
    j = c.execute("EXPLAIN (FORMAT JSON) " + sql, {"q": q}).fetchone()[0]
    j = json.loads(tm.text(j)) if isinstance(j, (str, bytes)) else j
    top, names = j[0]["Plan"], []

    def walk(n):
        names.append(str(n.get("Index Name", "")))
        names.append(n["Node Type"])
        for s in n.get("Plans", []):
            walk(s)
    walk(top)
    if "Index Scan" in names:
        kind = "merge of calipers" if "Merge Append" in names else "calipers"
    else:
        kind = "parallel seq" if "Gather" in names or "Gather Merge" in names else "seq" if "Seq Scan" in names else "other"
    return kind, top["Total Cost"]


def setup(c):
    c.execute(f"CREATE TABLE {T} (id int, g int, embedding halfvec(768)) PARTITION BY HASH (id)")
    for i in range(16):
        c.execute(f"CREATE TABLE {T}_{i} PARTITION OF {T} FOR VALUES WITH (MODULUS 16, REMAINDER {i})")
    t0 = time.time()
    c.execute(f"INSERT INTO {T} SELECT id, id % 60, embedding FROM {tm.T}")
    print(f"loaded in {time.time() - t0:.0f} s", flush=True)
    c.execute(f"VACUUM ANALYZE {T}")
    t0 = time.time()
    c.execute(f"CREATE INDEX {T}_ix ON {T} USING calipers (embedding halfvec_cosine_ops)")
    print(f"indexed in {time.time() - t0:.0f} s", flush=True)


def run(c, a):
    lib = subprocess.run(["md5sum", str(tm.PG / "18.7/lib/postgresql/pg_calipers.so")], capture_output=True, text=True).stdout[:8]
    qs = [tm.text(r[0]) for r in c.execute(f"SELECT embedding::text FROM {tm.T} WHERE id %% 400 = 9 LIMIT %s", (a.nq + 1,)).fetchall()]
    pages = c.execute(f"SELECT sum(relpages) FROM pg_class WHERE relname ~ '^{T}_[0-9]+$'").fetchone()[0]
    print(f"{T}: 16 partitions, {pages} pages; library {lib}; {a.nq} timed queries a plan; "
          f"{'plans only' if a.explain else 'timed'}", flush=True)
    for k in (10, 100):
        sql = f"SELECT id, embedding <=> %(q)s::halfvec(768) AS d FROM {T} WHERE g = 3 ORDER BY embedding <=> %(q)s::halfvec(768) LIMIT {k}"
        out, dists = {}, {}
        for how, sets in FORCE.items():
            for s in sets:
                c.execute(f"SET {s} = {'0' if s.startswith('max_') else 'off'}")
            kind, cost = plan_kind(c, sql, qs[0])
            ms = None
            if not a.explain:
                c.execute(sql, {"q": qs[0]}).fetchall()
                ts, ds = [], []
                for q in qs[1:]:
                    t0 = time.perf_counter()
                    r = c.execute(sql, {"q": q}).fetchall()
                    ts.append((time.perf_counter() - t0) * 1e3)
                    ds.append([round(float(v[1]), 6) for v in r])
                ms, dists[how] = statistics.median(ts), ds
            out[how] = (kind, cost, ms)
            for s in sets:
                c.execute(f"RESET {s}")
        differ = "-" if a.explain else sum(x != y for x, y in zip(dists["auto"], dists["other"]))
        print(f"LIMIT {k}: " + "; ".join(f"{h}: {v[0]}, cost {v[1]:.0f}" + ("" if v[2] is None else f", {v[2]:.1f} ms")
                                      for h, v in out.items()) + f"; auto differs from the sequential scan in {differ}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("setup", "run", "drop"))
    ap.add_argument("--nq", type=int, default=8)
    ap.add_argument("--explain", action="store_true")
    a = ap.parse_args()
    tm.pg_ctl("-l", str(tm.DATA / "server.log"), "-w", "start")
    try:
        with psycopg.connect(tm.DSN, autocommit=True) as c:
            if a.what == "setup":
                setup(c)
            elif a.what == "run":
                run(c, a)
            else:
                c.execute(f"DROP TABLE IF EXISTS {T}")
                print("dropped")
    finally:
        tm.pg_ctl("-m", "fast", "-w", "stop")


if __name__ == "__main__":
    main()
