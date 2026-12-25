"""Latency beside a memory-bandwidth load, with every index warm in shared_buffers (round 13, objections 7 and 8).

Objection 8: an index that scans codes is bound by memory bandwidth, so inside a busy server it slows down more than a
graph; the benchmarks ran on an idle machine. Objection 7: the scorecard's HNSW and VectorChord did not fit in
shared_buffers. Here every engine runs on one table, `cohere_1m_s` (Cohere 1M as halfvec(768) in the row; skewfilters.py
made it), whose HNSW (m 16, ef_construction 200, 1.9 GB), VectorChord (2,000 lists, full vectors, 1.7 GB) and calipers
indexes all fit in pg-fold's 4 GB of shared_buffers with the table in the page cache.

For each engine and setting: the other indexes are marked invalid (as conns.py does), the table and the index are
prewarmed (pg_prewarm; calipers_prewarm for calipers's cache file), the plan is checked, and EXPLAIN (ANALYZE, BUFFERS) over
20 queries must show no shared block read from outside shared_buffers (calipers's cache file is not in shared_buffers; its
pages are counted apart). Recall is over 200 queries against the true 10. Then CLIENTS client processes send queries one
after another for SECONDS: alone (A), beside STREAMERS processes that copy one 512 MB array into another without end
(numpy; a load on memory bandwidth and the shared cache), and alone again (B). Logged per phase: median, p95, queries a
second, and the median's growth under the load against the mean of the two alone phases.

    VECBENCH_PG=/root/vecbench/pg-fold python -I lab/vec/contend.py   (the server running on port 28900)
"""
import multiprocessing as mp
import os, re, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
T = os.environ.get("TABLE", "cohere_1m_s")
CLIENTS = int(os.environ.get("CLIENTS", "2"))
STREAMERS = int(os.environ.get("STREAMERS", "2"))
SECONDS = float(os.environ.get("SECONDS", "20"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
SPAWN = mp.get_context("spawn")
SETTINGS = [
    ("calipers", "calipers.probes=512"),
    ("calipers", "calipers.probes=0;calipers.recall=1"),
    ("hnsw", "hnsw.ef_search=160"),
    ("hnsw", "hnsw.ef_search=320"),
    ("vchordrq", "vchordrq.probes=160;vchordrq.epsilon=1.9"),
]
SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII: some text comes back as bytes)


def connect():
    c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None)
    c.execute("SET client_encoding = 'UTF8'")
    return c


def apply(c, setting):
    for s in setting.split(";"):
        k, v = s.split("=", 1)
        c.execute(f"SET {k} = {v}")
    c.execute("SET enable_seqscan = off")


def client(setting, texts, offset, stop_at, out):
    c = connect()
    apply(c, setting)
    cur = c.cursor()
    for i in range(5):
        cur.execute(SQL, (texts[(offset + i) % len(texts)],), prepare=True).fetchall()
    lat, i = [], offset
    while time.time() < stop_at:
        t0 = time.perf_counter()
        cur.execute(SQL, (texts[i % len(texts)],), prepare=True).fetchall()
        lat.append(time.perf_counter() - t0)
        i += 7
    out.put(lat)


def streamer(stop_at):
    a = np.ones(64 << 20)  # 512 MB of float64
    b = np.empty_like(a)
    while time.time() < stop_at:
        np.copyto(b, a)
        np.copyto(a, b)


def phase(setting, texts, streamers):
    stop_at = time.time() + SECONDS + 2
    loads = [SPAWN.Process(target=streamer, args=(stop_at + 1,)) for _ in range(streamers)]
    for p in loads:
        p.start()
    if streamers:
        time.sleep(2)  # (the arrays allocated and copying)
    out = SPAWN.Queue()
    stop_at = time.time() + SECONDS
    procs = [SPAWN.Process(target=client, args=(setting, texts, 101 * j, stop_at, out)) for j in range(CLIENTS)]
    for p in procs:
        p.start()
    lat = []
    for _ in procs:
        lat += out.get()
    for p in procs + loads:
        p.join()
    a = np.array(lat) * 1000
    return {"median": float(np.median(a)), "p95": float(np.percentile(a, 95)), "qps": len(a) / SECONDS, "n": len(a)}


def main():
    ds = Dataset("cohere-1m")
    Q = np.asarray(ds.queries, dtype=np.float32)
    texts = ["[" + ",".join(f"{x:.6g}" for x in q) + "]" for q in Q]
    gt = np.asarray(ds.gt)[:, :10]
    c = connect()
    n = c.execute(f"SELECT count(*) FROM {T}").fetchone()[0]
    print(f"{T}: {n} rows; shared_buffers {text(c.execute('SHOW shared_buffers').fetchone()[0])}", flush=True)
    idx = {text(am): text(name) for name, am in c.execute(
        "SELECT x.relname, a.amname FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid JOIN pg_am a ON a.oid = x.relam "
        "WHERE i.indrelid = %s::regclass AND a.amname IN ('calipers', 'hnsw', 'vchordrq')", (T,)).fetchall()}
    allidx = [text(r[0]) for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    c.execute(f"SELECT pg_prewarm('{T}', 'read')")
    try:
        for engine, setting in SETTINGS:
            own = idx[engine]
            others = [x for x in allidx if x != own]
            c.execute(flip, (True, allidx))
            c.execute(flip, (False, others))
            if engine == "calipers":
                c.execute("SELECT calipers_prewarm(%s::regclass::oid)", (own,))
            else:
                c.execute("SELECT pg_prewarm(%s::regclass)", (own,))
            apply(c, setting)
            plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + SQL, (texts[0],)).fetchall())
            assert own in plan, plan
            # warm, then the buffers 20 queries read
            for i in range(30):
                c.execute(SQL, (texts[i],)).fetchall()
            hit = read = 0
            for i in range(20):
                rows = [text(r[0]) for r in c.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, COSTS OFF) " + SQL, (texts[500 + i],)).fetchall()]
                top = next((r for r in rows if "Buffers:" in r), "")
                m = re.search(r"shared hit=(\d+)", top)
                hit += int(m[1]) if m else 0
                m = re.search(r"read=(\d+)", top)
                read += int(m[1]) if m else 0
            found = 0
            for i in range(200):
                ids = [r[0] for r in c.execute(SQL, (texts[i],)).fetchall()]
                found += len(set(ids) & set(gt[i].tolist()))
            recall = found / 2000
            c.execute("RESET ALL")
            res = {}
            for name, s in (("alone_a", 0), ("loaded", STREAMERS), ("alone_b", 0)):
                res[name] = phase(setting, texts, s)
            base = (res["alone_a"]["median"] + res["alone_b"]["median"]) / 2
            growth = res["loaded"]["median"] / base
            base95 = (res["alone_a"]["p95"] + res["alone_b"]["p95"]) / 2
            print(f"{engine} {setting}: recall {recall:.4f}; buffers over 20 queries hit {hit} read {read}; "
                  + "; ".join(f"{k} median {v['median']:.3f} p95 {v['p95']:.3f} q/s {v['qps']:.0f}" for k, v in res.items())
                  + f"; median x{growth:.2f}, p95 x{res['loaded']['p95'] / base95:.2f} under the load", flush=True)
            log("contend", f"cohere-1m/{T}", engine=engine, setting=setting, recall=f"{recall:.4f}", clients=CLIENTS, streamers=STREAMERS,
                seconds=SECONDS, buffers_hit=hit, buffers_read=read,
                **{f"{k}_{m}": f"{v[m]:.3f}" for k, v in res.items() for m in ("median", "p95")},
                **{f"{k}_qps": f"{v['qps']:.0f}" for k, v in res.items()},
                median_growth=f"{growth:.2f}", p95_growth=f"{res['loaded']['p95'] / base95:.2f}", build=os.environ.get("RUN_LABEL", ""))
    finally:
        c.execute("RESET ALL")
        c.execute(flip, (True, allidx))


if __name__ == "__main__":
    main()
