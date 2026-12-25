"""A new tenant on every query (round 25, A2). REPORT's tenant timings ask one filter value for all their queries, so
after the first query a backend finds that value's bitmap in its cache of eight. Behind a pool, every backend serves
every tenant: each query brings a value the backend has not seen, and the bitmap is made again from the filter
column, 8 bytes a row. This script times, from one connection, exact searches (LIMIT 10) on pg-fold's
`cohere_1m_s` (Cohere 1M as halfvec(768); tenant t of 2,000 holds a share of rows proportional to t^-1.1, so
tenants 1,000 to 2,000 hold 40 to 86 rows; tags int4[] of 500):

  fixed     tenant = 1500 on every query
  nine      tenants 1001 to 1009 in turn: one more than the backend keeps
  random    a tenant drawn from 1,000 to 2,000 for each query
  random2   as random, and a tag drawn from 100 to 500 (tags @> ARRAY[t]): two columns read for each query
  btree     as random, through the b-tree on tenant and a sort (the calipers index hidden): the plan a buyer
            compares with

and, for round 25's A3, filters joined by OR, which Postgres does not hand to an index scan's conditions (but for
values of one column, which Postgres 18 makes `= ANY`), so the executor checks them on each row the scan returns:

  or_same   tenant = 1500 OR tenant = 1600
  or_cols   tenant = 1500 OR tags @> ARRAY[450] (tag 450 is on about 0.1% of rows)
  union     or_cols as a UNION ALL of one ordered search a term, LIMIT 10 each, and an outer ORDER BY ... LIMIT 10. The second
            term leaves out the rows of the first (`(tenant = 1500) IS NOT TRUE`): without that a row that meets both terms
            comes twice and pushes a true neighbour out (as it did until 2026-12-24)
  or_tree   or_cols through the b-tree and the GIN index on tags (a BitmapOr) and a sort, the calipers index hidden

The calipers index is (embedding halfvec_cosine_ops, tenant, tags). Every other vector index on the table is marked
invalid for the run (as conns.py does), and valid again after it. Each form: 200 queries to warm up, then N timed
(default 2,000); median, p95 and p99 of the client's time. Then 30 queries of each calipers form are checked against
a sequential scan's distances (exact: same distances).

    python -I lab/vec/tenantmix.py            (PORT 28900, TABLE cohere_1m_s, N 2000; the pg-fold cluster, started here)"""
import os, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
T = os.environ.get("TABLE", "cohere_1m_s")
N = int(os.environ.get("N", "2000"))
PG = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold")).expanduser().resolve()
BIN, DATA = PG / "18.7" / "bin", PG / "data-18"
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []


def text(x):
    """A name as str: pg-fold's databases are SQL_ASCII, so psycopg returns bytes."""
    return x.decode() if isinstance(x, (bytes, bytearray)) else x


def pg_ctl(*args):
    subprocess.run(AS + [str(BIN / "pg_ctl"), "-D", str(DATA), *args], check=True, stdout=subprocess.DEVNULL, pass_fds=())


def forms(rng, n):
    """Each form's (filter SQL, parameters) for n queries."""
    ten = rng.integers(1000, 2001, size=n)
    tag = rng.integers(100, 501, size=n)
    return {
        "fixed": [("tenant = %s", (1500,))] * n,
        "nine": [("tenant = %s", (1001 + i % 9,)) for i in range(n)],
        "random": [("tenant = %s", (int(t),)) for t in ten],
        "random2": [("tenant = %s AND tags @> ARRAY[%s]::int4[]", (int(t), int(g))) for t, g in zip(ten, tag)],
        "btree": [("tenant = %s", (int(t),)) for t in ten],
        "or_same": [("(tenant = %s OR tenant = %s)", (1500, 1600))] * n,
        "or_cols": [("(tenant = %s OR tags @> ARRAY[%s]::int4[])", (1500, 450))] * n,
        "union": [(UNION, (1500, 450))] * n,
        "or_tree": [("(tenant = %s OR tags @> ARRAY[%s]::int4[])", (1500, 450))] * n,
    }


# (a form whose filter is this runs the UNION ALL rewrite of or_cols: the query vector three times)
UNION = "union"


def sql_of(where):
    """The query of a form, its parameters the filter's then the query vector (three times for the UNION ALL)."""
    if where == UNION:
        one = f"(SELECT id, embedding <=> %(q)s::halfvec(768) AS d FROM {T} WHERE {{}} ORDER BY embedding <=> %(q)s::halfvec(768) LIMIT 10)"
        return (f"SELECT id FROM ({one.format('tenant = %(a)s')} UNION ALL {one.format('tags @> ARRAY[%(b)s]::int4[] AND (tenant = %(a)s) IS NOT TRUE')}) u "
                f"ORDER BY d LIMIT 10")
    return f"SELECT id FROM {T} WHERE {where} ORDER BY embedding <=> %s::halfvec(768) LIMIT 10"


def params(where, args, q):
    return {"a": args[0], "b": args[1], "q": q} if where == UNION else (*args, q)


def main():
    log_path = DATA / "server.log"
    pg_ctl("-l", str(log_path), "-w", "start")
    try:
        with psycopg.connect(DSN, autocommit=True) as c:
            idx = [(text(a), text(b), text(d)) for a, b, d in c.execute(
                "SELECT x.relname, a.amname, pg_get_indexdef(x.oid) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                "JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid = %s::regclass ORDER BY x.relname", (T,)).fetchall()]
            own = [r[0] for r in idx if r[1] == "calipers" and "tenant" in r[2]][0]
            tree = [r[0] for r in idx if r[1] == "btree" and r[2].endswith("(tenant)")][0]
            others = [r[0] for r in idx if r[0] != own and r[1] in ("calipers", "hnsw", "ivfflat", "vchordrq", "diskann")]
            c.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = ANY(%s::regclass[])", (others,))
        try:
            run(own, tree)
        finally:
            with psycopg.connect(DSN, autocommit=True) as c:
                c.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = ANY(%s::regclass[])", (others,))
    finally:
        pg_ctl("-m", "fast", "-w", "stop")


def run(own, tree):
    rng = np.random.default_rng(20261216)
    with psycopg.connect(DSN, autocommit=True) as c:
        # (rows of the table as queries, read without a sort: ORDER BY id over 1M rows of 768 dimensions spills to disk)
        qs = [text(r[0]) for r in c.execute(f"SELECT embedding::text FROM {T} WHERE id %% 400 = 7 LIMIT %s", (N + 200,)).fetchall()]
        assert len(qs) == N + 200, len(qs)
        lib = subprocess.run(["md5sum", str(PG / "18.7/lib/postgresql/pg_calipers.so")], capture_output=True, text=True).stdout[:8]
        rows = {t: c.execute(f"SELECT count(*) FROM {T} WHERE tenant = %s", (t,)).fetchone()[0] for t in (1000, 1500, 2000)}
    print(f"table {T}, index {own} (library {lib}); rows of tenants 1000, 1500, 2000: {rows}; {N} timed queries a form")
    plan_of = {}
    out = {}
    all_forms = forms(rng, N + 200)
    for name, qf in all_forms.items():
        with psycopg.connect(DSN, autocommit=True) as c:
            if name in ("btree", "or_tree"):
                c.execute("BEGIN")
                c.execute(f"DROP INDEX {own}")  # (hidden for this connection's transaction; rolled back after)
                c.execute("SET LOCAL max_parallel_workers_per_gather = 0")
            else:
                c.execute("SET enable_seqscan = off")
            times = []
            for i, (where, args) in enumerate(qf):
                sql = sql_of(where)
                if i == 0:
                    plan_of[name] = " / ".join(text(r[0]).strip() for r in c.execute("EXPLAIN " + sql, params(where, args, qs[i])).fetchall()[:4])
                t0 = time.perf_counter()
                c.execute(sql, params(where, args, qs[i])).fetchall()
                if i >= 200:
                    times.append(time.perf_counter() - t0)
            if name in ("btree", "or_tree"):
                c.execute("ROLLBACK")
        times.sort()
        q = lambda p: times[min(len(times) - 1, int(p * len(times)))] * 1e3
        out[name] = (q(0.5), q(0.95), q(0.99))
        print(f"{name:8s} median {q(0.5):.3f} ms, p95 {q(0.95):.3f}, p99 {q(0.99):.3f}   plan: {plan_of[name][:160]}", flush=True)
    # Exact: the calipers forms' distances equal the b-tree plan's, on 100 queries each.
    bad = {}
    with psycopg.connect(DSN, autocommit=True) as c:
        for name in ("fixed", "nine", "random", "random2", "or_same", "or_cols", "union"):
            bad[name] = 0
            for i, (where, args) in enumerate(all_forms[name][200:230]):
                q = qs[i + 200]
                fw = "(tenant = %s OR tags @> ARRAY[%s]::int4[])" if where == UNION else where
                truth = f"SELECT embedding <=> %s::halfvec(768) FROM {T} WHERE {fw} ORDER BY embedding <=> %s::halfvec(768) LIMIT 10"
                got = (f"SELECT x.embedding <=> %(q)s::halfvec(768) FROM ({sql_of(where)}) s JOIN {T} x USING (id) "
                       f"ORDER BY 1") if where == UNION else truth
                c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                c.execute("SET LOCAL enable_seqscan = off")
                a = [r[0] for r in c.execute(got, params(where, args, q) if where == UNION else (q, *args, q)).fetchall()]
                c.execute("SET LOCAL enable_indexscan = off")
                c.execute("SET LOCAL enable_bitmapscan = off")
                c.execute("SET LOCAL enable_seqscan = on")
                b = [r[0] for r in c.execute(truth, (q, *args, q)).fetchall()]
                c.execute("COMMIT")
                bad[name] += a != b
    print(f"exact (differing of 30 each, against a sequential scan and sort): {bad}")
    print(f"new tenant per query costs {out['random'][0] - out['fixed'][0]:+.3f} ms at the median over the fixed tenant; "
          f"b-tree {out['btree'][0]:.3f} ms; OR across columns {out['or_cols'][0]:.3f} ms, as UNION ALL {out['union'][0]:.3f} ms")


if __name__ == "__main__":
    main()
