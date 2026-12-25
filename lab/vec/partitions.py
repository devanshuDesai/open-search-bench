"""One partition per tenant: a vector index on a table in 100 partitions (round 11, objection C).

Many applications keep each tenant in a partition of its own (`PARTITION BY LIST (tenant)`), and Postgres gives each
partition its own index. A search in one tenant reads one partition (Postgres prunes the others, at plan time for a
value and at run time for a generic plan's parameter); a search across tenants reads all of them through a Merge
Append, which starts every partition's index scan and so pays each index's fixed cost once a partition. The objection:
an index with a high fixed cost a scan loses there to an index with a low one.

`parts` holds the 1M rows of frameworks.py's `docs` that have a vector, the tenant being the row's id mod --parts
(10,000 rows a partition at 100). One vector index at a time on the partitioned table (the partitions get their own).
Each case is compared with the same query planned with no index scans (exact), distance by distance with ties allowed.

    python partitions.py setup [--parts 100]
    python partitions.py run [--index calipers|hnsw] [--set "SET calipers.recall = 0.95"] [--nq 20]
    python partitions.py drop
"""
import argparse, re, statistics, sys, time

import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
from frameworks import DSN, text

INDEXES = {
    "calipers": ("parts_calipers", "calipers (embedding halfvec_cosine_ops)"),
    "hnsw": ("parts_hnsw", "hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"),
}

ONE = "SELECT id FROM parts WHERE tenant = {t} ORDER BY embedding <=> '$Q' LIMIT 10"
CASES = [
    # (name, mode, sql, partitions the plan should scan)
    ("one tenant", "literal", ONE.format(t=7), 1),
    ("one tenant", "bind", "SELECT id FROM parts WHERE tenant = %(t)s ORDER BY embedding <=> %(q)s LIMIT 10", 1),
    ("one tenant", "generic", "SELECT id FROM parts WHERE tenant = $2 ORDER BY embedding <=> $1 LIMIT 10", None),
    ("three tenants IN", "literal", "SELECT id FROM parts WHERE tenant IN (3, 50, 97) ORDER BY embedding <=> '$Q' LIMIT 10", 3),
    ("all tenants", "literal", "SELECT id FROM parts ORDER BY embedding <=> '$Q' LIMIT 10", "all"),
    ("all tenants LIMIT 100", "literal", "SELECT id FROM parts ORDER BY embedding <=> '$Q' LIMIT 100", "all"),
]


def connect(a, ref=False, prepare=None):
    c = psycopg.connect(a.dsn, autocommit=True, prepare_threshold=prepare)
    c.execute("SET client_encoding = 'UTF8'")  # (the database is SQL_ASCII)
    c.execute("SET statement_timeout = '120s'")
    if ref:
        c.execute("SET enable_indexscan = off")
        c.execute("SET enable_indexonlyscan = off")
        c.execute("SET enable_bitmapscan = off")
    elif a.set:
        for stmt in a.set.split(";"):
            if stmt.strip():
                c.execute(stmt)
    return c


def setup(a):
    with connect(a) as c:
        t0 = time.perf_counter()
        c.execute("DROP TABLE IF EXISTS parts")
        d = c.execute("SELECT atttypmod FROM pg_attribute WHERE attrelid = 'docs'::regclass AND attname = 'embedding'").fetchone()[0]
        c.execute(f"CREATE TABLE parts (id int8, tenant int, embedding halfvec({d})) PARTITION BY LIST (tenant)")
        for p in range(a.parts):
            c.execute(f"CREATE TABLE parts_{p} PARTITION OF parts FOR VALUES IN ({p})")
        c.execute(f"INSERT INTO parts SELECT id, (id % {a.parts})::int, embedding FROM docs WHERE embedding IS NOT NULL")
        c.execute("VACUUM (ANALYZE) parts")
        size = c.execute("SELECT sum(pg_total_relation_size(inhrelid)) FROM pg_inherits WHERE inhparent = 'parts'::regclass").fetchone()[0]
        rows = c.execute("SELECT count(*) FROM parts").fetchone()[0]
        log("parts_load", "cohere-1m/halfvec", parts=a.parts, rows=rows, seconds=f"{time.perf_counter() - t0:.1f}", table_mb=int(size) >> 20)


def index(c, a):
    name, using = INDEXES[a.index]
    have = {r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relkind = 'I' AND relname LIKE 'parts\\_%'")}
    for other, _ in INDEXES.values():  # (one vector index at a time)
        if other != name and other in have:
            c.execute(f"DROP INDEX {other}")
    if name not in have:
        c.execute("SET maintenance_work_mem = '2GB'")
        c.execute("SET statement_timeout = 0")  # (an HNSW build over 100 partitions takes more than 120 s)
        t = time.perf_counter()
        c.execute(f"CREATE INDEX {name} ON parts USING {using}")
        mb = c.execute("SELECT sum(pg_relation_size(inhrelid)) FROM pg_inherits WHERE inhparent = %s::regclass", (name,)).fetchone()[0]
        log("parts_index", "cohere-1m/halfvec", index=a.index, parts=a.parts_now, seconds=f"{time.perf_counter() - t:.1f}", mb=int(mb) >> 20)


def scans(plan, name):
    """The number of index scans of the vector index in an EXPLAIN (COSTS OFF) text, and of partitions read otherwise."""
    idx = sum(1 for l in plan if re.search(rf"Index Scan using {name.replace('parts_', 'parts_[0-9]+_')}|Index Scan using parts_\d+_embedding_idx", l))
    seq = sum(1 for l in plan if "Seq Scan on parts_" in l)
    pruned = next((int(m.group(1)) for l in plan for m in [re.search(r"Subplans Removed: (\d+)", l)] if m), 0)
    return idx, seq, pruned


def run_case(a, name, mode, sql, ref, qs):
    out, ms, plan = [], [], []
    with connect(a, ref, 5 if mode == "bind" else None) as c:
        if mode == "generic":
            c.execute("SET plan_cache_mode = force_generic_plan")
            c.execute(f"PREPARE g(halfvec, int) AS {sql}")
            stmt = lambda q: f"EXECUTE g('{q}', 7)"
            plan = [r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + stmt(qs[0]))]
            run = lambda q: c.execute(stmt(q)).fetchall()
        elif mode == "bind":
            plan = [r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql, {"q": qs[0], "t": 7})]
            run = lambda q: c.execute(sql, {"q": q, "t": 7}).fetchall()
        else:
            plan = [r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql.replace("$Q", qs[0]))]
            run = lambda q: c.execute(sql.replace("$Q", q)).fetchall()
        for q in qs:
            t = time.perf_counter()
            rows = run(q)
            ms.append((time.perf_counter() - t) * 1000)
            out.append([r[0] for r in rows])
    return out, ms, plan


def recall(c, q, got, ref):
    d = dict(c.execute("SELECT id, embedding <=> %s::halfvec FROM parts WHERE id = ANY(%s)", (q, list(set(got) | set(ref)))).fetchall())
    want = [d[r] for r in ref]
    if not want:
        return 1.0
    edge = max(want) + 1e-9
    return min(1.0, sum(1 for g in set(got) if d[g] <= edge) / len(want))


def run(a):
    ds = Dataset("cohere-1m")
    qs = [text(ds.queries[i]) for i in range(a.nq)]
    with connect(a) as c:
        a.parts_now = c.execute("SELECT count(*) FROM pg_inherits WHERE inhparent = 'parts'::regclass").fetchone()[0]
        index(c, a)
        name = INDEXES[a.index][0]
        print(f"{'case':<24} {'mode':<8} {'recall':>6} {'ms':>8} {'p90 ms':>7} {'ref ms':>8}  plan")
        for cname, mode, sql, want in CASES:
            got, ms, plan = run_case(a, cname, mode, sql, False, qs)
            ref, ref_ms, _ = run_case(a, cname, mode, sql, True, qs)
            idx, seq, pruned = scans(plan, name)
            # (the plan must read the partitions it should through the vector index: all of them, the ones named, or,
            # for a generic plan, all but those pruned at run time)
            expect = a.parts_now if want == "all" else want
            ok = idx > 0 and seq == 0 and (expect is None or idx == expect)
            r = statistics.mean(recall(c, q, g, f) for q, g, f in zip(qs, got, ref))
            p90 = sorted(ms)[int(0.9 * (len(ms) - 1))]
            shape = f"{idx} index scans" + (f", {seq} seq scans" if seq else "") + (f", {pruned} pruned at run time" if pruned else "")
            print(f"{cname:<24} {mode:<8} {r:>6.3f} {statistics.median(ms):>8.2f} {p90:>7.1f} {statistics.median(ref_ms):>8.1f}  {shape}{'' if ok else '  PLAN?'}")
            log("parts", "cohere-1m/halfvec", case=cname, mode=mode, index=a.index, parts=a.parts_now, set=a.set.replace("SET ", "") or "-",
                queries=len(qs), recall=f"{r:.3f}", ms=f"{statistics.median(ms):.2f}", p90_ms=f"{p90:.1f}",
                ref_ms=f"{statistics.median(ref_ms):.1f}", plan=shape, plan_ok=ok)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["setup", "run", "drop"])
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--parts", type=int, default=100)
    ap.add_argument("--index", default="calipers", choices=list(INDEXES))
    ap.add_argument("--set", default="")
    ap.add_argument("--nq", type=int, default=20)
    a = ap.parse_args()
    if a.cmd == "setup":
        setup(a)
    elif a.cmd == "run":
        run(a)
    else:
        with connect(a) as c:
            c.execute("DROP TABLE IF EXISTS parts")


if __name__ == "__main__":
    main()
