"""OLTP throughput beside an index rebuild (round 14, objection 7: "it shares the server with the system of record,
and its rebuilds have no cost limit").

pgbench's TPC-B-like load (scale 20, in a database of its own, `oltp`) runs with 4 clients on the 4 cores of the
server that holds the vector tables. 60 s into the run, one index is rebuilt with REINDEX INDEX CONCURRENTLY, as
pg_calipers's automatic rebuild does: calipers's index on Cohere 1M (cohere_1m_calipers, vector(768)), or pgvector's HNSW
on the same rows (cohere_1m_s, halfvec(768), m 16, ef_construction 200). The load runs on for 60 s after the
rebuild ends. A control run has no rebuild. Logged per run: the rebuild's seconds, and pgbench's transactions a
second and latency (5 s progress reports) before the rebuild (from 10 s, after the warm-up), during it, and after it.

    VECBENCH_PG=/root/vecbench/pg-fold python -I lab/vec/oltp.py   (the server running on port 28900)

max_wal_size is set to MAX_WAL (default 1GB, Postgres's default) for the run with ALTER SYSTEM, and reset after:
at the server's 16 GB, with checkpoint_timeout 30 min, pgbench's WAL beside an HNSW rebuild filled this machine's
disk (round 14's first run, and round 15's second round). Each run starts after a CHECKPOINT, so no run inherits
another's checkpoint debt.
"""
import os, re, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import log

PG = os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold")
PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
BIN = f"{PG}/18.7/bin"
LEAD, TAIL, CONTROL = 60, 60, 180
CLIENTS = int(os.environ.get("CLIENTS", "4"))
MAX_WAL = os.environ.get("MAX_WAL", "1GB")


def text(v):
    return v.decode() if isinstance(v, bytes) else v


def connect(db="postgres"):
    c = psycopg.connect(DSN.replace("dbname=postgres", f"dbname={db}"), autocommit=True)
    c.execute("SET client_encoding = 'UTF8'")
    return c


def index_of(c, table, am):
    rows = c.execute("SELECT x.relname FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid JOIN pg_am a ON a.oid = x.relam "
                     "WHERE i.indrelid = %s::regclass AND a.amname = %s AND i.indisvalid", (table, am)).fetchall()
    if len(rows) != 1:
        sys.exit(f"{table}: {len(rows)} valid {am} indexes, want 1: {rows}")
    return text(rows[0][0])


def pgbench(seconds):
    return subprocess.Popen([f"{BIN}/pgbench", "-h", "localhost", "-p", str(PORT), "-U", "bench", "-c", str(CLIENTS), "-j", "2",
                             "-T", str(seconds), "-P", "5", "--progress-timestamp", "oltp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def phases(stderr, start, t_on, t_off):
    """(tps, latency ms) means over the 5 s reports before, during and after the rebuild."""
    rep = [(float(m[1]), float(m[2]), float(m[3])) for m in re.finditer(r"progress: ([\d.]+) s, ([\d.]+) tps, lat ([\d.]+) ms", stderr)]
    out = {}
    for name, lo, hi in (("before", start + 10, t_on), ("during", t_on, t_off), ("after", t_off, t_off + TAIL)):
        sel = [(tps, lat) for ts, tps, lat in rep if lo + 5 <= ts <= hi]  # (a report covers the 5 s before its time)
        out[name] = (float(np.mean([s[0] for s in sel])) if sel else float("nan"), float(np.mean([s[1] for s in sel])) if sel else float("nan"), len(sel))
    return out


def main():
    c = connect()
    c.execute(f"ALTER SYSTEM SET max_wal_size = '{MAX_WAL}'")
    c.execute("SELECT pg_reload_conf()")
    try:
        runs_(c)
    finally:
        c.execute("ALTER SYSTEM RESET max_wal_size")
        c.execute("SELECT pg_reload_conf()")


def runs_(c):
    if not c.execute("SELECT 1 FROM pg_database WHERE datname = 'oltp'").fetchone():
        c.execute("CREATE DATABASE oltp")
        subprocess.run([f"{BIN}/pgbench", "-h", "localhost", "-p", str(PORT), "-U", "bench", "-i", "-s", "20", "-q", "oltp"], check=True)
    runs = [("none", None), ("calipers", "cohere_1m_calipers"), ("hnsw", ("cohere_1m_s", "hnsw"))]  # (cohere_1m has other calipers indexes)
    only = os.environ.get("ONLY")
    for name, target in runs:
        if only and name not in only.split(","):
            continue
        c.execute("CHECKPOINT")
        if target is None:
            start = time.time()
            p = pgbench(CONTROL)
            _, err = p.communicate()
            t_on, t_off, took = start + LEAD, start + CONTROL - TAIL, 0.0
            idx = "-"
        else:
            idx = target if isinstance(target, str) else index_of(c, *target)
            size = c.execute("SELECT pg_relation_size(%s::regclass)", (idx,)).fetchone()[0]
            start = time.time()
            p = pgbench(7200)  # (stopped TAIL seconds after the rebuild ends)
            time.sleep(LEAD)
            t_on = time.time()
            c.execute(f"REINDEX INDEX CONCURRENTLY {idx}")
            t_off = time.time()
            took = t_off - t_on
            print(f"{name}: REINDEX CONCURRENTLY {idx} ({size / 2**20:.0f} MB of pages) took {took:.1f} s", flush=True)
            time.sleep(TAIL + 6)
            p.send_signal(2)
            _, err = p.communicate()
        if "progress:" not in err:
            sys.exit(f"pgbench gave no progress: {err[-500:]}")
        ph = phases(err, start, t_on, t_off)
        print(name, {k: f"{v[0]:.0f} tps, {v[1]:.2f} ms ({v[2]} reports)" for k, v in ph.items()}, flush=True)
        log("oltp", "pgbench-s20", rebuild=name, index=idx, clients=CLIENTS, max_wal_size=MAX_WAL, rebuild_s=f"{took:.1f}",
            **{f"{k}_tps": f"{v[0]:.0f}" for k, v in ph.items()}, **{f"{k}_lat_ms": f"{v[1]:.2f}" for k, v in ph.items()},
            during_vs_before=f"{ph['during'][0] / ph['before'][0]:.2f}" if target else "-")


if __name__ == "__main__":
    main()
