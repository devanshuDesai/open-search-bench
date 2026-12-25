"""Many connections: queries a second, latency and each backend's memory, from 8 to 256 clients.

The objection: an index that maps its data into each backend, or keeps working memory per backend,
may run a server with hundreds of connections out of memory, or slow down under them. Postgres's
own pgbench client (C, JOBS threads) holds CLIENTS connections, each sending one query after
another for SECONDS: the 10 nearest rows to one of the dataset's 1,000 queries, picked at random,
through one engine's index (the others are marked invalid for the run, as pgbench.py --clients
does). Each engine starts warm: the table read into the page cache, the index into shared_buffers
(calipers's cache file into the page cache), then 10 s of 8 clients, untimed. Every 2 s each
backend's memory is read from /proc/<pid>/smaps_rollup: Anonymous (its own heap and working
memory: what each further connection costs) and its proportional shares (Pss: a page shared by n
processes counts 1/n to each) of shared memory (shared_buffers) and of mapped files (calipers's
cache file), its page tables (VmPTE in /proc/<pid>/status: a backend that touches a large mapped
file needs page-table entries for each page it touched, which smaps does not count), and the
machine's MemAvailable. Private_Clean and Private_Dirty are not used: they also count shared pages
that only one backend has touched yet.

Then one connection runs the 1,000 queries and its anonymous memory is read again, idle: what a
backend keeps between queries. Their recall of the true 10 is logged with it, so that each engine's
queries a second can be read beside what its setting finds on this table.

    python -I lab/vec/conns.py [engine ...]   (default: calipers hnsw vchordrq; the scorecard cluster, table cohere_1m)
    TABLE=cohere_1m_s python -I lab/vec/conns.py   (skewfilters.py's table, halfvec, which has all three indexes)
"""
import os, re, subprocess, sys, tempfile, threading, time
from pathlib import Path
import numpy as np
import psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log, recall

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
T = os.environ.get("TABLE", "cohere_1m")
PG = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold")).expanduser().resolve() / "18.7"  # as writes.BIN
CLIENTS = [int(x) for x in os.environ.get("CLIENTS", "8,64,256").split(",")]
SECONDS = int(os.environ.get("SECONDS", "30"))
JOBS = int(os.environ.get("JOBS", "4"))
# name -> (access method, session settings): each at about 0.95 recall on Cohere 1M (scorecard)
ENGINES = {
    "calipers": ("calipers", ["calipers.recall=0.95"]),
    "hnsw": ("hnsw", ["hnsw.ef_search=80"]),
    "vchordrq": ("vchordrq", ["vchordrq.probes=40", "vchordrq.epsilon=1.9"]),
    # near 0.99, and calipers's default (exact), for round 21's objections 1 and 4 ("no numbers on the build you would
    # ship"; "exact does not scale"): named on the command line, as `calipers_exact hnsw_99`
    "calipers_exact": ("calipers", ["calipers.recall=1"]),
    "calipers_99": ("calipers", ["calipers.recall=0.99"]),
    "hnsw_99": ("hnsw", ["hnsw.ef_search=300"]),
    "vchordrq_99": ("vchordrq", ["vchordrq.probes=120", "vchordrq.epsilon=1.9"]),
}
ds = Dataset("cohere-1m")


def mem_kb(pid):
    """A backend's memory from smaps_rollup, in kB: Anonymous (its own heap: what it alone costs;
    Private_* would also count shared_buffers and cache-file pages that only it has touched),
    and its proportional shares of shared memory (shared_buffers) and of mapped files (calipers's
    cache). None if the file cannot be read."""
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text()
    except OSError:
        return None
    get = lambda f, t=text: int(m.group(1)) if (m := re.search(rf"^{f}:\s+(\d+) kB", t, re.M)) else 0
    try:
        pte = get("VmPTE", Path(f"/proc/{pid}/status").read_text())
    except OSError:
        pte = 0
    return dict(anon=get("Anonymous"), pss=get("Pss"), shmem=get("Pss_Shmem"), file=get("Pss_File"), pte=pte)


def available_kb():
    return int(re.search(r"^MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M).group(1))


def sample(stop, out):
    """Every 2 s: each pgbench backend's memory (mem_kb), and MemAvailable."""
    with psycopg.connect(DSN, autocommit=True) as c:
        while not stop.is_set():
            pids = [r[0] for r in c.execute("SELECT pid FROM pg_stat_activity WHERE application_name = 'pgbench'").fetchall()]
            ms = [m for m in (mem_kb(x) for x in pids) if m is not None]
            if ms:
                anon = [m["anon"] for m in ms]
                out.append((len(ms), max(anon), float(np.mean(anon)), sum(anon), sum(m["pss"] for m in ms),
                            sum(m["shmem"] for m in ms), sum(m["file"] for m in ms), available_kb(),
                            max(m["pte"] for m in ms), sum(m["pte"] for m in ms)))
            stop.wait(2)


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # the benchmark database is SQL_ASCII


def index_of(c, am):
    rows = c.execute("SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid JOIN pg_am a ON a.oid = x.relam "
                     "WHERE i.indrelid = %s::regclass AND a.amname = %s ORDER BY x.relname", (T, am)).fetchall()
    if not rows:
        sys.exit(f"{T} has no {am} index")
    return text(rows[0][0])


def run(c, engine):
    am, settings = ENGINES[engine]
    own = index_of(c, am)
    others = [text(r[0]) for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall() if text(r[0]) != own]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    script = Path(tempfile.mkdtemp(prefix="conns-")) / "q.sql"
    script.write_text(f"\\set i random(1, {ds.nq})\nSELECT id FROM {T} ORDER BY embedding <=> (SELECT q FROM conns_q WHERE i = :i) LIMIT 10;\n")
    env = dict(os.environ, PGOPTIONS=" ".join(f"-c {s}" for s in settings + ["enable_seqscan=off"]))
    c.execute(flip, (False, others))
    try:
        for s in settings:
            c.execute(f"SET {s.replace('=', ' = ', 1)}")
        c.execute("SET enable_seqscan = off")
        plan = "\n".join(text(r[0]) for r in c.execute(f"EXPLAIN SELECT id FROM {T} ORDER BY embedding <=> (SELECT q FROM conns_q WHERE i = 1) LIMIT 10").fetchall())
        assert own.split(".")[-1] in plan, plan
        c.execute("RESET ALL")
        # Every engine starts warm: the table's pages read into the page cache, the index into
        # shared_buffers (calipers's cache file into the page cache), then 10 s of 8 clients untimed.
        c.execute(f"SELECT pg_prewarm('{T}', 'read')")
        c.execute("SELECT calipers_prewarm(%s::regclass::oid)" if am == "calipers" else "SELECT pg_prewarm(%s::regclass)", (own,))
        bench = lambda clients, seconds, extra: subprocess.run(
            [PG / "bin" / "pgbench", "-n", "-h", "localhost", "-p", str(PORT), "-U", "bench", "-c", str(clients), "-j", str(min(JOBS, clients)),
             "-T", str(seconds), "-M", "prepared", "-f", script, *extra, "postgres"], env=env, capture_output=True, text=True, cwd=script.parent)
        warm = bench(8, 10, [])
        if warm.returncode:
            sys.exit(warm.stdout + warm.stderr)
        for clients in CLIENTS:
            logs = script.parent / f"c{clients}"
            logs.mkdir()
            stop, mem = threading.Event(), []
            th = threading.Thread(target=sample, args=(stop, mem))
            th.start()
            p = bench(clients, SECONDS, ["-l", "--log-prefix", logs / "tx"])
            stop.set()
            th.join()
            if p.returncode:
                sys.exit(p.stdout + p.stderr)
            lat = np.concatenate([np.loadtxt(f, usecols=2, ndmin=1) for f in logs.glob("tx*")]) / 1e3
            tps = float(re.search(r"tps = ([\d.]+)", p.stdout).group(1))
            failed = re.search(r"number of failed transactions: (\d+)", p.stdout)
            full = [m for m in mem if m[0] == clients] or mem
            if not full:
                sys.exit("no backend's smaps_rollup could be read (run as root)")
            log("conns", ds.name, engine=engine, index=own, settings=" ".join(settings), clients=clients, seconds=SECONDS,
                qps=f"{tps:.0f}", queries=len(lat), failed=int(failed.group(1)) if failed else 0,
                ms_p50=f"{np.median(lat):.2f}", ms_p95=f"{np.percentile(lat, 95):.2f}", ms_p99=f"{np.percentile(lat, 99):.2f}",
                backend_anon_mb_max=f"{max(m[1] for m in full) / 1024:.1f}", backend_anon_mb_mean=f"{np.mean([m[2] for m in full]) / 1024:.1f}",
                backends_anon_mb_sum=f"{max(m[3] for m in full) / 1024:.0f}", backends_pss_mb_sum=f"{max(m[4] for m in full) / 1024:.0f}",
                backends_pss_shmem_mb_sum=f"{max(m[5] for m in full) / 1024:.0f}", backends_pss_file_mb_sum=f"{max(m[6] for m in full) / 1024:.0f}",
                mem_available_mb_min=f"{min(m[7] for m in mem) / 1024:.0f}",
                backend_pte_mb_max=f"{max(m[8] for m in full) / 1024:.1f}", backends_pte_mb_sum=f"{max(m[9] for m in full) / 1024:.0f}")
            print(engine, clients, "clients:", f"{tps:.0f} q/s", f"p99 {np.percentile(lat, 99):.1f} ms",
                  f"anon max {max(m[1] for m in full) / 1024:.1f} MB", flush=True)
        # one backend: its own (anonymous) memory before any query, and idle after 1,000
        with psycopg.connect(DSN, autocommit=True) as one:
            register_vector(one)
            for s in settings + ["enable_seqscan=off"]:
                one.execute(f"SET {s.replace('=', ' = ', 1)}")
            pid = one.execute("SELECT pg_backend_pid()").fetchone()[0]
            before = mem_kb(pid)
            cur = one.cursor(binary=True)
            found = [[r[0] for r in cur.execute(f"SELECT id FROM {T} ORDER BY embedding <=> %s::{TYP} LIMIT 10", (q,), prepare=True).fetchall()]
                     for q in ds.queries]
            after = mem_kb(pid)
            if before is None or after is None:
                sys.exit("the backend's smaps_rollup could not be read (run as root)")
            log("conns", ds.name, engine=engine, index=own, settings=" ".join(settings), clients="1, idle after 1,000 queries",
                recall=f"{recall(found, ds.gt):.4f}", backend_anon_mb_before=f"{before['anon'] / 1024:.1f}", backend_anon_mb_after=f"{after['anon'] / 1024:.1f}",
                backend_pss_shmem_mb_after=f"{after['shmem'] / 1024:.1f}", backend_pss_file_mb_after=f"{after['file'] / 1024:.1f}")
    finally:
        c.execute("RESET ALL")
        c.execute(flip, (True, others))


if __name__ == "__main__":
    with psycopg.connect(DSN, autocommit=True) as c:
        register_vector(c)
        need = max(CLIENTS) + 10
        have = int(c.execute("SHOW max_connections").fetchone()[0])
        if have < need:
            sys.exit(f"max_connections is {have}: set it to {need} or more and restart")
        # the queries as the table's column holds its vectors (vector or halfvec)
        TYP = text(c.execute("SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = %s::regclass AND attname = 'embedding'", (T,)).fetchone()[0])
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
        c.execute("DROP TABLE IF EXISTS conns_q")
        c.execute(f"CREATE TABLE conns_q (i int PRIMARY KEY, q vector({ds.d}))")
        with c.cursor(binary=True).copy("COPY conns_q (i, q) FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.set_types(["int4", "vector"])
            for i, q in enumerate(ds.queries, 1):
                cp.write_row((i, q))
        if TYP != f"vector({ds.d})":
            c.execute(f"ALTER TABLE conns_q ALTER COLUMN q TYPE {TYP}")
        c.execute("ANALYZE conns_q")
        try:
            for engine in sys.argv[1:] or ["calipers", "hnsw", "vchordrq"]:
                run(c, engine)
        finally:
            c.execute("DROP TABLE conns_q")
