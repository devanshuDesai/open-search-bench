"""Vector indexes inside Postgres: same table, same queries, scored against exact ground truth.

  load:  python -I lab/vec/pgbench.py load cohere-100k
  run:   python -I lab/vec/pgbench.py run cohere-100k calipers hnsw vchordrq pinecone seqscan [--nq 200]

  --keep N     add a filter one row in N passes (`id % N = 7`), scored against the exact nearest of
               the rows that pass; engines then include btree and hnsw_partial
  --columns    filter on real columns of a copy of the table (pg_pinecone takes no expression)
  --k K        LIMIT K instead of 10
  --clients C  after the one-client sweep, queries a second from C connections at once
  --warm W     each of those connections first runs W queries untimed (default 10), as a pooled
               connection has: its backend has mapped the shared buffers and cache pages they read
  --only TEXT  only the settings whose label contains TEXT
  --settings 'LABEL:SET a = 1;SET b = 2'  run these settings in place of each engine's own (repeat it)
  --lists L    VectorChord's list count (default: 2,000 from 400k rows, else sqrt(rows))
  --calipers-cols 10000,1000,100,10  the filter columns (`id % N`) of the calipers index (default 100,10;
               an index already built keeps the columns it was built with)
  --type halfvec  a halfvec(d) column (table `<dataset>_h`) and the engines' halfvec operator classes
               (pgvector's HNSW indexes a vector of at most 2,000 dimensions, a halfvec of 4,000)
  --storage plain  a copy of the table (`<dataset>_p`) whose vectors are kept in the row (STORAGE
               PLAIN), not in TOAST: a vector of more than about 2 kB is otherwise stored out of line

Every engine indexes the same table (`<dataset>` with id int, embedding vector(d)). An index is
built once and kept; a run hides the other engines' indexes by dropping them inside a transaction
it rolls back. Queries are prepared and sent in binary, so parsing 768 floats of text is not timed.
For each setting the whole query set runs once untimed (so every engine's index and heap pages are
in memory), then three times timed; the row logged is the middle pass, with the three medians.
"""
import argparse, multiprocessing, sys, time

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log, recall

DSN = "host=localhost port=28900 user=bench dbname=postgres"
LISTS = 0  # --lists: vchordrq's list count, when not its default here
COLUMNS = False  # --columns: filter on real columns of a copy of the table (`<dataset>_f`: cat = id % 100, bucket = id % 10)
TYPE = "vector"  # --type: the column's type, vector or halfvec
PLAIN = False  # --storage plain: a copy of the table (`<dataset>_p`) with the vectors kept in the row
METRIC = "cos"  # the dataset's metric (meta.json): "cos" (unit vectors, <=>) or "l2" (<->)
WARM = 10  # --warm: the queries each throughput connection runs before it is timed
CALIPERS_COLS = (100, 10)  # --calipers-cols: the calipers index's filter columns, as `id % N`


def col(keep):
    """What a filter that keeps one row in `keep` compares: an expression, or a column of the `_f` copy."""
    return {100: "cat", 10: "bucket"}[keep] if COLUMNS else f"(id % {keep})"

# name -> (CREATE INDEX ... USING, session settings to sweep as (label, [SET statements]))
ENGINES = {
    # The calipers index carries two filter columns; the others have no way to.
    "calipers": ("calipers (embedding vector_cosine_ops, {cols})", [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (0, 32, 64, 128, 256, 512, 1024)] + [(f"recall={r}", ["SET calipers.probes = 0", f"SET calipers.recall = {r}"]) for r in (0.9, 0.95, 0.99)]),
    # The same index with no read checks (WITH (read_checks = false)): a search checks no cache unit it reads.
    "calipers_nc": ("calipers (embedding vector_cosine_ops, {cols}) WITH (read_checks = false)", [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (0, 32, 64, 128, 256, 512, 1024)] + [(f"recall={r}", ["SET calipers.probes = 0", f"SET calipers.recall = {r}"]) for r in (0.9, 0.95, 0.99)]),
    "hnsw": ("hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 200)", [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}"]) for e in (10, 20, 40, 80, 160, 320, 640, 1000)]),
    # a stronger graph (the red team's objection that m 16 under-builds HNSW): twice the links, twice the build effort
    "hnsw32": ("hnsw (embedding vector_cosine_ops) WITH (m = 32, ef_construction = 400)", [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}"]) for e in (10, 20, 40, 80, 160, 320, 640, 1000)]),
    "vchordrq": (
        "vchordrq (embedding vector_cosine_ops) WITH (options = $$\nresidual_quantization = true\n[build.internal]\nlists = [{lists}]\nspherical_centroids = true\nbuild_threads = 8\n$$)",
        [(f"probes={p},epsilon={e}", [f"SET vchordrq.probes = '{p}'", f"SET vchordrq.epsilon = {e}"]) for p in (10, 20, 40, 80, 160, 320) for e in (1.9,)],
    ),
    # the same index with the sweep taken on to every list (2,000 from 400k rows), for data on which a list
    # search needs far more lists than usual (flat.sh's whitened sets): calipers's own sweep reaches every list
    "vchordrq_deep": (
        "vchordrq (embedding vector_cosine_ops) WITH (options = $$\nresidual_quantization = true\n[build.internal]\nlists = [{lists}]\nspherical_centroids = true\nbuild_threads = 8\n$$)",
        [(f"probes={p},epsilon={e}", [f"SET vchordrq.probes = '{p}'", f"SET vchordrq.epsilon = {e}"]) for p in (10, 20, 40, 80, 160, 320, 640, 1000, 2000) for e in (1.9,)],
    ),
    # the same with `rerank_in_table` (as pg10m.py, writes.py, churn.py and drift.py ran it): the
    # rerank reads full vectors from the table, not from the index (the red team's objection to them)
    "vchordrq_rit": (
        "vchordrq (embedding vector_cosine_ops) WITH (options = $$\nresidual_quantization = true\nrerank_in_table = true\n[build.internal]\nlists = [{lists}]\nspherical_centroids = true\nbuild_threads = 8\n$$)",
        [(f"probes={p},epsilon={e}", [f"SET vchordrq.probes = '{p}'", f"SET vchordrq.epsilon = {e}"]) for p in (10, 20, 40, 80, 160, 320) for e in (1.9,)],
    ),
    # pgvector's list index: every probed list's vectors are scored in full.
    "ivfflat": ("ivfflat (embedding vector_cosine_ops) WITH (lists = {lists})", [(f"probes={p}", [f"SET ivfflat.probes = {p}"]) for p in (4, 8, 16, 32, 64, 128)]),
    # pg_pinecone's native engine. It picks its own probe count and rescore pool at build (target recall 0.95).
    "pinecone": ("pinecone (embedding vector_cosine_ops{filter}) WITH (mode = 'local')",
                 [("calibrated", [])] + [(f"scan_fraction={f},pool={m}00", [f"SET pinecone.scan_fraction = {f}", f"SET pinecone.rescore_multiplier = {m}"]) for f, m in ((0.05, 2), (0.1, 5), (0.2, 10), (0.5, 20))]),
    # pg_vectorsearch's PRISM (Tiger Data): RaBitQ-coded lists, exact rerank from the heap. nprobe 0 is its auto (~0.95).
    "prism": ("prism (embedding vec32_cosine_ops)", [(f"nprobe={p}", [f"SET prism.nprobe = {p}"]) for p in (0, 5, 10, 20, 40, 80, 160, 320, 640)]),
    # pgvectorscale's StreamingDiskANN (Timescale), default build (SBQ codes, 50 neighbours); its README tunes rescore first.
    "diskann": ("diskann (embedding vector_cosine_ops)", [(f"list={s},rescore={r}", [f"SET diskann.query_search_list_size = {s}", f"SET diskann.query_rescore = {r}"])
                                                          for s, r in ((50, 25), (100, 50), (100, 100), (100, 200), (200, 200), (200, 400), (400, 400), (800, 800))]),
    # No vector index: a b-tree finds the rows that pass the filter, then they are sorted by distance.
    "btree": ("btree ({col})", [("filter, then sort", ["SET max_parallel_workers_per_gather = 0"])]),
    # pgvector's own answer to a filter known in advance: an HNSW index over just the rows that pass it.
    "hnsw_partial": ("hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 200) WHERE {col} = {residue}", []),
    "seqscan": (None, [("exact", ["SET enable_indexscan = off", "SET enable_bitmapscan = off", "SET max_parallel_workers_per_gather = 0"])]),
}
def residue(keep):
    """The filter is `id % keep = residue(keep)`: one row in `keep` passes."""
    return 7 if keep > 7 else 3


# With a WHERE clause: what each engine offers for it.
FILTERED = {
    "calipers": [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (0, 256, 512, 1024, 2048, 4096)],
    "calipers_nc": [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (0, 256, 512, 1024, 2048, 4096)],
    "hnsw": [(f"ef_search={e},iterative,max_scan={m}", [f"SET hnsw.ef_search = {e}", "SET hnsw.iterative_scan = relaxed_order", f"SET hnsw.max_scan_tuples = {m}"]) for e in (40, 200) for m in (20000, 1000000)],
    "vchordrq": [(f"probes={p},prefilter", [f"SET vchordrq.probes = '{p}'", "SET vchordrq.epsilon = 1.9", "SET vchordrq.prefilter = on"]) for p in (20, 80, 320)],
    "pinecone": [("default", [])] + [(f"scan_fraction={f}", [f"SET pinecone.scan_fraction = {f}"]) for f in (0.75, 1.0)],
    "btree": ENGINES["btree"][1],
    "hnsw_partial": [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}"]) for e in (40, 100, 400)],
    # PRISM has no filter of its own: the executor drops the rows its scan returns that fail the filter.
    "prism": [(f"nprobe={p}", [f"SET prism.nprobe = {p}"]) for p in (0, 40, 160, 640)],
    "seqscan": ENGINES["seqscan"][1],
}


def table(ds):
    return ds.name.replace("-", "_") + ("_h" if TYPE == "halfvec" else "") + ("_f" if COLUMNS else "") + ("_p" if PLAIN else "")


def logged(ds):
    """The dataset as logged: with /halfvec and /columns where they apply."""
    return ds.name + ("/halfvec" if TYPE == "halfvec" else "") + ("/columns" if COLUMNS else "") + ("/plain" if PLAIN else "")


def half(using):
    """An engine's USING clause for the column's type and the dataset's metric."""
    if not using:
        return using
    if TYPE == "halfvec":
        using = using.replace("vector_cosine_ops", "halfvec_cosine_ops")
    if METRIC == "l2":  # (VectorChord's centres on the sphere are for cosine)
        using = using.replace("_cosine_ops", "_l2_ops").replace("spherical_centroids = true\n", "")
    return using


def op():
    return "<->" if METRIC == "l2" else "<=>"


def copy_with_columns(c, ds):
    """pg_pinecone only takes a plain column as its filter key, so the filtered comparison with it runs on a copy."""
    if c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (table(ds),)).fetchone():
        return
    c.execute(f"CREATE TABLE {table(ds)} AS SELECT id, id % 100 AS cat, id % 10 AS bucket, embedding FROM {table(ds)[:-2]}")
    c.execute(f"VACUUM (ANALYZE) {table(ds)}")


def copy_plain(c, ds):
    """A copy of the table whose vectors stay in the row (STORAGE PLAIN), in the same row order.

    The executor computes the distance of each row it returns (the ORDER BY expression), so a
    vector stored out of line costs a TOAST index lookup and a TOAST page for each of them.
    """
    if c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (table(ds),)).fetchone():
        return
    start = time.perf_counter()
    c.execute("SET synchronize_seqscans = off")  # the copy keeps the table's row order
    with c.transaction():  # created and filled in one transaction: no WAL under wal_level minimal
        c.execute(f"CREATE TABLE {table(ds)} (id int, embedding {TYPE}({ds.d}))")
        c.execute(f"ALTER TABLE {table(ds)} ALTER COLUMN embedding SET STORAGE PLAIN")
        c.execute(f"INSERT INTO {table(ds)} SELECT id, embedding FROM {table(ds)[:-2]}")
    c.execute(f"VACUUM (ANALYZE) {table(ds)}")
    size = c.execute(f"SELECT pg_total_relation_size('{table(ds)}')").fetchone()[0]
    log("pg_load", logged(ds), rows=ds.n, seconds=f"{time.perf_counter() - start:.1f}", table_mb=size >> 20, storage="plain")


def load(ds):
    t = table(ds)
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute(f"DROP TABLE IF EXISTS {t}")
        c.execute(f"CREATE TABLE {t} (id int, embedding {TYPE}({ds.d}))")
        start = time.perf_counter()
        # Binary COPY: per row a field count, then (length, value) for the int and for the vector,
        # whose value is (int16 dim, int16 0, float4[dim]) (float2 for a halfvec), all big-endian.
        width = 2 if TYPE == "halfvec" else 4
        with c.cursor().copy(f"COPY {t} (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
            row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", f">f{width}", ds.d)])
            for s in range(0, ds.n, 20_000):
                x = ds.base[s : s + 20_000]
                buf = np.empty(len(x), dtype=row)
                buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + width * ds.d, ds.d, 0, x
                copy.write(buf.tobytes())
            copy.write(b"\xff\xff")
        c.execute(f"VACUUM (ANALYZE) {t}")
        size = c.execute(f"SELECT pg_total_relation_size('{t}')").fetchone()[0]
        log("pg_load", ds.name, rows=ds.n, seconds=f"{time.perf_counter() - start:.1f}", table_mb=size >> 20, **({"type": TYPE} if TYPE != "vector" else {}))


def index_name(ds, engine, keep=0):
    # pg_pinecone takes one filter column and a b-tree indexes one expression, so those are per filter
    # (--lists names its own index: one built with another list count is not reused)
    return (f"{table(ds)}_{engine}" + (f"_{keep}" if keep and engine in ("pinecone", "btree", "hnsw_partial") else "")
            + (f"_l{LISTS}" if LISTS and "{lists}" in (ENGINES.get(engine, ("",))[0] or "") else ""))


def index_names(c, ds):
    """Every index of the dataset's table (as str: the benchmark database is SQL_ASCII, so names arrive as bytes)."""
    rows = c.execute("SELECT indexname::text FROM pg_indexes WHERE tablename = %s", (table(ds),)).fetchall()
    return [r[0].decode() if isinstance(r[0], bytes) else r[0] for r in rows]


def ensure_index(c, ds, engine, keep=0):
    using = half(ENGINES[engine][0])
    name = index_name(ds, engine, keep)
    if engine in ("btree", "hnsw_partial") and not keep:
        return
    if using is None or c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (name,)).fetchone():
        return
    for ext in ("vector", "pg_calipers", "vchord") + (("pg_pinecone",) if engine == "pinecone" else ()) + (("pg_vectorsearch",) if engine == "prism" else ()) + (("vectorscale",) if engine == "diskann" else ()):
        c.execute(f"CREATE EXTENSION IF NOT EXISTS {ext} CASCADE")
    c.execute("SET maintenance_work_mem = '6GB'")
    c.execute("SET max_parallel_maintenance_workers = 7")
    # the vector column is TOASTed, so the heap looks tiny and the planner would build serially
    c.execute(f"ALTER TABLE {table(ds)} SET (parallel_workers = 7)")
    if engine == "diskann":  # its parallel build gave a worse graph (recall 0.891 against 0.954 at the default setting, 100k)
        c.execute("SET diskann.min_vectors_for_parallel_build = 2000000000")
    start = time.perf_counter()
    lists = LISTS or (2000 if ds.n >= 400_000 else max(1, int(ds.n ** 0.5)))
    c.execute(f"CREATE INDEX {name} ON {table(ds)} USING {using.format(lists=lists, residue=residue(keep), col=col(keep) if keep else '', col100=col(100), col10=col(10), cols=', '.join(col(n) for n in CALIPERS_COLS), filter=f', {col(keep)}' if keep else '')}")
    seconds = time.perf_counter() - start
    size = c.execute("SELECT pg_relation_size(%s::regclass)", (name,)).fetchone()[0]
    log("pg_build", logged(ds), engine=engine + (f"_{keep}" if name.endswith(f"_{keep}") else ""), seconds=f"{seconds:.1f}", index_mb=size >> 20, lists=lists if "{lists}" in using else "")


def filtered_truth(ds, Q, keep, k):
    """Exact top k among the rows that pass the filter (the vectors are unit length)."""
    ids = np.arange(residue(keep), ds.n, keep)
    sims = Q.astype(np.float64) @ np.asarray(ds.base[ids], dtype=np.float64).T
    return ids[np.argsort(-sims, axis=1, kind="stable")[:, :k]]


def planned(c, sql, q, own):
    """Stops the run unless the plan of `sql` for the query vector `q` reads the index `own`.

    Sequential scans are turned off for every engine with an index: an engine whose cost estimate
    grows with its setting (PRISM at 640 lists on OpenAI 500k, a TOASTed table the planner thinks is
    small) can otherwise be planned as a parallel sequential scan, which would be timed in its place.
    """
    text = lambda v: v.decode() if isinstance(v, bytes) else v  # the benchmark database is SQL_ASCII
    plan = "\n".join(text(r[0]) for r in c.execute("EXPLAIN " + sql, (q,)).fetchall())
    if own not in plan:
        raise SystemExit(f"the plan does not read {own}:\n{plan}")


TICK = 1 / __import__("os").sysconf("SC_CLK_TCK")
LAST_CPU = {}  # the CPU time of the last throughput run (cpu_fields)


def proc_cpu(pid):
    """Seconds of CPU a process has used, every thread, user and system (/proc/PID/stat)."""
    with open(f"/proc/{pid}/stat") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) * TICK


def busy():
    """Seconds of CPU the machine has used, all cores (/proc/stat: user, nice, system, irq, softirq, steal)."""
    with open("/proc/stat") as f:
        t = [int(x) for x in f.readline().split()[1:9]]
    return (t[0] + t[1] + t[2] + t[5] + t[6] + t[7]) * TICK


def cpu_fields():
    """The CPU columns of a throughput row: the server's and the clients' CPU per query, and how many of
    the machine's cores were busy. The server's CPU is what a deployment pays for; the clients run on
    the same machine and take their share of the cores."""
    d = LAST_CPU
    if not d:
        return {}
    out = {"cli_cpu_ms": f"{d['client'] / d['queries'] * 1e3:.3f}", "busy_cores": f"{d['busy'] / d['wall']:.2f}"}
    if WARM != 10:
        out["warm"] = str(WARM)
    if d.get("server") is not None:
        out["srv_cpu_ms"] = f"{d['server'] / d['queries'] * 1e3:.3f}"
    return out


def client(sql, settings, Q, ready, go, out, own=None, warm=10):
    """One connection of a throughput run, in its own process: the query set once, timed from `go`.
    Also put: this process's CPU time and its backend's over the timed queries."""
    with psycopg.connect(DSN, autocommit=True) as c:
        register_vector(c)
        for s in settings:
            c.execute(s)
        if own:
            c.execute("SET enable_seqscan = off")
            planned(c, sql, Q[0], own)
        cur = c.cursor(binary=True)
        for i in range(warm):
            cur.execute(sql, (Q[i % len(Q)],), prepare=True).fetchall()
        backend = c.info.backend_pid
        ready.release()
        go.wait()
        s0, c0 = proc_cpu(backend), time.process_time()
        start = time.perf_counter()
        for q in Q:
            cur.execute(sql, (q,), prepare=True).fetchall()
        end = time.perf_counter()
        out.put((start, end, time.process_time() - c0, proc_cpu(backend) - s0))


def throughput(c, ds, own, sql, settings, Q, clients):
    """Queries a second from `clients` connections, each in its own process, running the query set at once.

    Several connections cannot each hide the other indexes in a transaction (DROP INDEX locks the
    table), so for the length of the run the others are marked invalid in the catalog, which makes
    the planner ignore them, and marked valid again afterwards. A throwaway benchmark database only.
    """
    others = [n for n in index_names(c, ds) if n != own]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    c.execute(flip, (False, others))
    try:
        ctx = multiprocessing.get_context("spawn")
        ready, go, out = ctx.Semaphore(0), ctx.Event(), ctx.Queue()
        procs = [ctx.Process(target=client, args=(sql, settings, Q, ready, go, out, own, WARM)) for _ in range(clients)]
        for p in procs:
            p.start()
        for _ in procs:
            ready.acquire()
        b0 = busy()
        go.set()
        spans = [out.get() for _ in procs]
        b1 = busy()
        for p in procs:
            p.join()
    finally:
        c.execute(flip, (True, others))
    wall = max(s[1] for s in spans) - min(s[0] for s in spans)
    LAST_CPU.clear()
    LAST_CPU.update(queries=clients * len(Q), wall=wall, busy=b1 - b0, client=sum(s[2] for s in spans), server=sum(s[3] for s in spans))
    return clients * len(Q) / wall


def run(ds, engines, nq, keep=0, k=10, clients=1):
    Q = ds.queries[:nq]
    gt = filtered_truth(ds, Q, keep, k) if keep else ds.gt
    if not keep and k > gt.shape[1]:  # the exact k nearest from lab/vec/widetruth.py
        wide = ROOT / ds.name / f"gt{k}.i32"
        if not wide.exists():
            sys.exit(f"{wide} is missing: run lab/vec/widetruth.py {ds.name} {k}")
        gt = np.fromfile(wide, dtype=np.int32).reshape(-1, k)
        if len(gt) < len(Q):
            sys.exit(f"{wide} has {len(gt)} queries, fewer than --nq")
    with psycopg.connect(DSN, autocommit=True) as c:
        register_vector(c)
        if COLUMNS:
            copy_with_columns(c, ds)
        if PLAIN:
            copy_plain(c, ds)
        for e in engines:
            ensure_index(c, ds, e, keep)
        where = f"WHERE {col(keep).replace('%', '%%')} = {residue(keep)} " if keep else ""
        sql = f"SELECT id FROM {table(ds)} {where}ORDER BY embedding {op()} %s{'::halfvec' if TYPE == 'halfvec' else ''} LIMIT {k}"
        for e in engines:
            many = []
            with c.transaction(force_rollback=True):
                # hide every other index of the table (rolled back at the end)
                for other in index_names(c, ds):
                    if other != index_name(ds, e, keep):
                        c.execute(f"DROP INDEX {other}")
                if ENGINES[e][0] and (keep or e != "btree"):  # every engine starts with its index in memory
                    c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
                    c.execute(f"SELECT {'calipers_prewarm' if e.startswith('calipers') else 'pg_prewarm'}('{index_name(ds, e, keep)}'::regclass)")
                indexed = bool(ENGINES[e][0]) and (keep or e not in ("btree", "hnsw_partial"))
                if indexed:
                    c.execute("SET LOCAL enable_seqscan = off")
                for label, settings in (FILTERED if keep else {n: v[1] for n, v in ENGINES.items()})[e]:
                    # a savepoint: this label's SET LOCALs end with it, so none carries into the next label
                    with c.transaction(force_rollback=True):
                        for s in settings:
                            c.execute(s.replace("SET ", "SET LOCAL ", 1))
                        if indexed:
                            planned(c, sql, Q[0], index_name(ds, e, keep))
                        cur = c.cursor(binary=True)
                        slow = e == "seqscan"  # (btree too until 2026-12-24: 20 queries, one pass, none untimed)
                        n = min(nq, 20) if slow else nq
                        passes = []
                        for timed in ([True] if slow else [False, True, True, True]):
                            ids, ms = [], np.empty(n)
                            for i in range(n):
                                t = time.perf_counter()
                                rows = cur.execute(sql, (Q[i],), prepare=True).fetchall()
                                ms[i] = (time.perf_counter() - t) * 1e3
                                ids.append([r[0] for r in rows])
                            if timed:
                                passes.append(ms)
                        passes.sort(key=np.median)
                        ms = passes[len(passes) // 2]
                        log("pg_run", logged(ds), engine=e, setting=label, keep_one_in=keep or 1, k=k, recall=f"{recall(ids, gt[:n], k):.4f}", ms_median=f"{np.median(ms):.3f}",
                            ms_mean=f"{ms.mean():.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", qps=f"{1e3 / ms.mean():.0f}",
                            pass_medians="/".join(f"{np.median(p):.2f}" for p in passes), nq=n)
                        many.append((label, settings))
            for label, settings in many if clients > 1 and e != "seqscan" else []:
                qps = throughput(c, ds, index_name(ds, e, keep), sql, settings, Q, clients)
                log("pg_clients", logged(ds), engine=e, setting=label, keep_one_in=keep or 1, k=k, clients=clients, qps=f"{qps:.0f}", **cpu_fields())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load", "run"])
    ap.add_argument("dataset")
    ap.add_argument("engines", nargs="*", default=["calipers", "hnsw", "vchordrq", "seqscan"])
    ap.add_argument("--nq", type=int, default=200)
    ap.add_argument("--keep", type=int, default=0)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--clients", type=int, default=1)
    ap.add_argument("--warm", type=int, default=10)
    ap.add_argument("--only", help="run only the settings whose label contains this")
    ap.add_argument("--lists", type=int, default=0)
    ap.add_argument("--columns", action="store_true")
    ap.add_argument("--type", choices=["vector", "halfvec"], default="vector")
    ap.add_argument("--storage", choices=["default", "plain"], default="default")
    ap.add_argument("--calipers-cols", default="100,10")
    ap.add_argument("--settings", action="append", default=[], help="LABEL:SQL[;SQL], in place of the engines' own settings (repeat)")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    global LISTS, COLUMNS, TYPE, CALIPERS_COLS, METRIC, WARM, PLAIN
    WARM = a.warm
    LISTS, COLUMNS, TYPE, METRIC = a.lists, a.columns, a.type, ds.meta.get("metric", "cos")
    PLAIN = a.storage == "plain"
    if PLAIN and (COLUMNS or a.what == "load"):
        sys.exit("--storage plain copies the loaded table, and not with --columns")
    if METRIC == "l2" and a.keep:
        sys.exit("--keep scores filtered truth by cosine (filtered_truth): not for an l2 dataset")
    CALIPERS_COLS = tuple(int(x) for x in a.calipers_cols.split(","))
    if a.settings:
        given = [(label, [x.strip() for x in sql.split(";") if x.strip()]) for label, sql in (x.split(":", 1) for x in a.settings)]
        for name in a.engines:
            ENGINES[name] = (ENGINES[name][0], given)
            FILTERED[name] = given
    if a.only:
        for table_ in (ENGINES, FILTERED):
            for name in list(table_):
                kept = [x for x in (table_[name][1] if table_ is ENGINES else table_[name]) if a.only in x[0]]
                table_[name] = (table_[name][0], kept) if table_ is ENGINES else kept
    load(ds) if a.what == "load" else run(ds, a.engines, a.nq, a.keep, a.k, a.clients)


if __name__ == "__main__":
    main()
