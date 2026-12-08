"""Many connections: queries a second, latency and each backend's memory, from 8 to 256 clients.

The objection: an index that maps its data into each backend, or keeps working memory per backend,
may run a server with hundreds of connections out of memory, or slow down under them. Postgres's
own pgbench client (C, JOBS threads) holds CLIENTS connections, each sending one query after
another for SECONDS: the 10 nearest rows to one of the dataset's 1,000 queries, picked at random,
through one engine's index (the others are marked invalid for the run, as pgbench.py --clients
does). Every 2 s each backend's memory is read from /proc/<pid>/smaps_rollup: its private pages
(Private_Clean + Private_Dirty: what it alone holds) and its proportional share of shared pages
(Pss: a page shared by n processes counts 1/n to each), and the machine's MemAvailable.

Then one connection runs 1,000 queries and its private memory is read again, idle: what a backend
keeps between queries.

    python -I lab/vec/conns.py [engine ...]   (default: proven hnsw vchordrq; the scorecard cluster, table cohere_1m)
"""
import os, re, subprocess, sys, tempfile, threading, time
from pathlib import Path
import numpy as np
import psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
T = os.environ.get("TABLE", "cohere_1m")
PG = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold/18.7"))
CLIENTS = [int(x) for x in os.environ.get("CLIENTS", "8,64,256").split(",")]
SECONDS = int(os.environ.get("SECONDS", "30"))
JOBS = int(os.environ.get("JOBS", "4"))
# name -> (access method, session settings): each at about 0.95 recall on Cohere 1M (scorecard)
ENGINES = {
    "proven": ("proven", ["proven.recall=0.95"]),
    "hnsw": ("hnsw", ["hnsw.ef_search=80"]),
    "vchordrq": ("vchordrq", ["vchordrq.probes=40", "vchordrq.epsilon=1.9"]),
}
ds = Dataset("cohere-1m")


def kb(pid, field):
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text()
    except OSError:
        return None
    m = re.search(rf"^{field}:\s+(\d+) kB", text, re.M)
    return int(m.group(1)) if m else 0


def private_kb(pid):
    a, b = kb(pid, "Private_Clean"), kb(pid, "Private_Dirty")
    return None if a is None else a + b


def available_kb():
    return int(re.search(r"^MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M).group(1))


def sample(stop, out):
    """Every 2 s: the private and Pss kB of each pgbench backend, and MemAvailable."""
    with psycopg.connect(DSN, autocommit=True) as c:
        while not stop.is_set():
            pids = [r[0] for r in c.execute("SELECT pid FROM pg_stat_activity WHERE application_name = 'pgbench'").fetchall()]
            priv = [p for p in (private_kb(x) for x in pids) if p is not None]
            pss = [p for p in (kb(x, "Pss") for x in pids) if p is not None]
            if priv:
                out.append((len(priv), max(priv), float(np.mean(priv)), sum(priv), sum(pss), available_kb()))
            stop.wait(2)


def index_of(c, am):
    rows = c.execute("SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid JOIN pg_am a ON a.oid = x.relam "
                     "WHERE i.indrelid = %s::regclass AND a.amname = %s ORDER BY x.relname", (T, am)).fetchall()
    if not rows:
        sys.exit(f"{T} has no {am} index")
    return rows[0][0]


def run(c, engine):
    am, settings = ENGINES[engine]
    own = index_of(c, am)
    others = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall() if r[0] != own]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    script = Path(tempfile.mkdtemp(prefix="conns-")) / "q.sql"
    script.write_text(f"\\set i random(1, {ds.nq})\nSELECT id FROM {T} ORDER BY embedding <=> (SELECT q FROM conns_q WHERE i = :i) LIMIT 10;\n")
    env = dict(os.environ, PGOPTIONS=" ".join(f"-c {s}" for s in settings + ["enable_seqscan=off"]))
    c.execute(flip, (False, others))
    try:
        for s in settings:
            c.execute(f"SET {s.replace('=', ' = ', 1)}")
        c.execute("SET enable_seqscan = off")
        plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id FROM {T} ORDER BY embedding <=> (SELECT q FROM conns_q WHERE i = 1) LIMIT 10").fetchall())
        assert own.split(".")[-1] in plan, plan
        c.execute("RESET ALL")
        for clients in CLIENTS:
            logs = script.parent / f"c{clients}"
            logs.mkdir()
            stop, mem = threading.Event(), []
            th = threading.Thread(target=sample, args=(stop, mem))
            th.start()
            p = subprocess.run([PG / "bin" / "pgbench", "-n", "-h", "localhost", "-p", str(PORT), "-U", "bench", "-c", str(clients),
                                "-j", str(min(JOBS, clients)), "-T", str(SECONDS), "-M", "prepared", "-f", script, "-l",
                                "--log-prefix", logs / "tx", "postgres"], env=env, capture_output=True, text=True, cwd=logs)
            stop.set()
            th.join()
            if p.returncode:
                sys.exit(p.stdout + p.stderr)
            lat = np.concatenate([np.loadtxt(f, usecols=2, ndmin=1) for f in logs.glob("tx*")]) / 1e3
            tps = float(re.search(r"tps = ([\d.]+)", p.stdout).group(1))
            failed = re.search(r"number of failed transactions: (\d+)", p.stdout)
            full = [m for m in mem if m[0] == clients] or mem
            log("conns", ds.name, engine=engine, index=own, settings=" ".join(settings), clients=clients, seconds=SECONDS,
                qps=f"{tps:.0f}", queries=len(lat), failed=int(failed.group(1)) if failed else 0,
                ms_p50=f"{np.median(lat):.2f}", ms_p95=f"{np.percentile(lat, 95):.2f}", ms_p99=f"{np.percentile(lat, 99):.2f}",
                backend_private_mb_max=f"{max(m[1] for m in full) / 1024:.1f}", backend_private_mb_mean=f"{np.mean([m[2] for m in full]) / 1024:.1f}",
                backends_private_mb_sum=f"{max(m[3] for m in full) / 1024:.0f}", backends_pss_mb_sum=f"{max(m[4] for m in full) / 1024:.0f}",
                mem_available_mb_min=f"{min(m[5] for m in mem) / 1024:.0f}")
            print(engine, clients, "clients:", f"{tps:.0f} q/s", f"p99 {np.percentile(lat, 99):.1f} ms",
                  f"private max {max(m[1] for m in full) / 1024:.1f} MB", flush=True)
        # one backend: its private memory before any query, and idle after 1,000
        with psycopg.connect(DSN, autocommit=True) as one:
            register_vector(one)
            for s in settings + ["enable_seqscan=off"]:
                one.execute(f"SET {s.replace('=', ' = ', 1)}")
            pid = one.execute("SELECT pg_backend_pid()").fetchone()[0]
            before = private_kb(pid)
            cur = one.cursor(binary=True)
            for q in ds.queries:
                cur.execute(f"SELECT id FROM {T} ORDER BY embedding <=> %s LIMIT 10", (q,), prepare=True).fetchall()
            after = private_kb(pid)
            log("conns", ds.name, engine=engine, index=own, settings=" ".join(settings), clients="1, idle after 1,000 queries",
                backend_private_mb_before=f"{before / 1024:.1f}", backend_private_mb_after=f"{after / 1024:.1f}",
                backend_pss_mb_after=f"{kb(pid, 'Pss') / 1024:.1f}")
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
        c.execute("DROP TABLE IF EXISTS conns_q")
        c.execute(f"CREATE TABLE conns_q (i int PRIMARY KEY, q vector({ds.d}))")
        with c.cursor(binary=True).copy("COPY conns_q (i, q) FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.set_types(["int4", "vector"])
            for i, q in enumerate(ds.queries, 1):
                cp.write_row((i, q))
        c.execute("ANALYZE conns_q")
        try:
            for engine in sys.argv[1:] or ["proven", "hnsw", "vchordrq"]:
                run(c, engine)
        finally:
            c.execute("DROP TABLE conns_q")
