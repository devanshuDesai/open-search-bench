"""Does the lead over HNSW hold when Cohere 1M is split over more and more shards, and what does each way of asking them cost?

One Postgres in /dev/shm holds S tables, each a shard with its own index. One client asks the shards in turn and notes each
answer's time, so no shard slows another. From these times, for each search:
  work     the sum over the shards asked: what the machines spend together
  latency  the slowest shard asked (or the slowest of the first step plus the slowest of the second): what S machines would
           take, without the network and the merge
Layouts: `hash` (id % S) and `topic` (topicshards.py's plan). Ways:
  all      every shard gives its 10 nearest
  route m  only the shards that hold the nearest m cells (topic only)
  bound    first the shard of the nearest cell (hash: shard 0), then all others with `distance < the 10th found`
Medians of 200 queries for latency, means for work; each query's time on a shard is the least of two timed passes after an
untimed one. Recall is against the true 10 of all rows. halfvec(768), in the row, generic plans, no parallel workers.

    python -I lab/vec/shardscale.py BIN LAYOUT S ENGINE [PORT]     (LAYOUT hash | topic; ENGINE calipers | hnsw)
"""
import os, shutil, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset

BIN, LAYOUT, S, ENGINE = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
PORT = sys.argv[5] if len(sys.argv) > 5 else "28981"
DIR = Path(os.environ.get("DIR", "/dev/shm")) / f"ss-{LAYOUT}{S}-{ENGINE}"
NQ, K = int(os.environ.get("NQ", "200")), 10
SETTINGS = {"calipers": [f"calipers.recall = {r}" for r in (0.85, 0.9, 0.95, 0.98, 0.99, 1)], "hnsw": [f"hnsw.ef_search = {e}" for e in (10, 20, 40, 80, 160, 320)]}


def pg(*a):
    subprocess.run(["runuser", "-u", "vecbench", "--", BIN + "/" + a[0], *a[1:]], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, cwd="/tmp")


def rows(ids, x):
    """The rows as COPY's binary format."""
    d = x.shape[1]
    r = np.empty(len(ids), dtype=[("n", ">i2"), ("l1", ">i4"), ("id", ">i8"), ("l2", ">i4"), ("d", ">i2"), ("u", ">i2"), ("v", ">f2", (d,))])
    r["n"], r["l1"], r["id"], r["l2"], r["d"], r["u"], r["v"] = 2, 8, ids, 4 + 2 * d, d, 0, x
    return r.tobytes()


def main():
    data = Dataset("cohere-1m")
    n = int(os.environ.get("ROWS", data.n))
    topic = np.load(f"/dev/shm/topic/topic-{S}.npz") if LAYOUT == "topic" else None
    shard_of = topic["shard_of"][:n] if topic is not None else np.arange(n) % S
    shutil.rmtree(DIR, ignore_errors=True)
    DIR.mkdir()
    shutil.chown(DIR, "vecbench")
    pg("initdb", "-D", f"{DIR}/d", "-E", "UTF8", "--locale=C")
    with open(DIR / "d/postgresql.conf", "a") as f:
        f.write(f"port = {PORT}\nlisten_addresses = ''\nunix_socket_directories = '{DIR}'\nshared_buffers = '3GB'\nmaintenance_work_mem = '{3 if ENGINE == 'hnsw' else 1}GB'\n"
                "max_wal_size = '1GB'\nmin_wal_size = '80MB'\nwal_level = minimal\nmax_wal_senders = 0\nfsync = off\nfull_page_writes = off\nautovacuum = off\nmax_parallel_maintenance_workers = 3\n"
                "shared_preload_libraries = 'pg_calipers'\n")
    pg("pg_ctl", "-D", f"{DIR}/d", "-l", f"{DIR}/log", "-w", "start")
    try:
        c = psycopg.connect(host=str(DIR), port=PORT, user="vecbench", dbname="postgres", autocommit=True, prepare_threshold=None)
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        register_vector(c)
        t = time.time()
        for s in range(S):
            c.execute(f"CREATE TABLE s{s} (id bigint, embedding halfvec({data.d}))")
            c.execute(f"ALTER TABLE s{s} ALTER embedding SET STORAGE PLAIN")
            ids = np.flatnonzero(shard_of == s)
            with c.transaction(), c.cursor().copy(f"COPY s{s} FROM STDIN WITH (FORMAT BINARY)") as cp:
                cp.write(b"PGCOPY\n\xff\r\n\0" + b"\0" * 8)
                for i in range(0, len(ids), 20_000):
                    cp.write(rows(ids[i:i + 20_000], np.asarray(data.base[ids[i:i + 20_000]])))
                cp.write(b"\xff\xff")
        t1 = time.time()
        using = "calipers (embedding halfvec_cosine_ops)" if ENGINE == "calipers" else "hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)"
        for s in range(S):
            c.execute(f"CREATE INDEX i{s} ON s{s} USING {using}")
            c.execute(f"VACUUM ANALYZE s{s}")
        print(f"{LAYOUT} S={S} {ENGINE}: load {t1 - t:.0f} s, builds {time.time() - t1:.0f} s", flush=True)
        c.execute("SET plan_cache_mode = force_generic_plan; SET max_parallel_workers_per_gather = 0; SET enable_seqscan = off; SET jit = off")
        q = [HalfVector(x) for x in data.queries[:NQ]]
        if n == data.n:
            gt = data.gt[:NQ, :K]
        else:
            b = np.asarray(data.base[:n])
            b = b / np.linalg.norm(b, axis=1, keepdims=True)
            gt = np.argsort(-(data.queries[:NQ] @ b.T), 1)[:, :K]
        cells = np.argsort(-(data.queries[:NQ] @ topic["cells"].T), 1) if topic is not None else None
        for s in range(S):
            c.execute(f"PREPARE p{s}(halfvec) AS SELECT id, embedding <=> $1 FROM s{s} ORDER BY embedding <=> $1 LIMIT {K}")
            c.execute(f"PREPARE b{s}(halfvec, float8) AS SELECT id, embedding <=> $1 FROM s{s} WHERE embedding <=> $1 < $2 ORDER BY embedding <=> $1 LIMIT {K}")
        plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN EXECUTE p0('{q[0].to_text()}')").fetchall() + c.execute(f"EXPLAIN EXECUTE b0('{q[0].to_text()}', 0.3)").fetchall())
        assert plan.count("i0") == 2, plan[:600]
        cur = c.cursor(binary=True)

        def ask(name, *a):
            t = time.perf_counter()
            r = cur.execute(f"EXECUTE {name}('{a[0]}'{''.join(', ' + x for x in a[1:])})").fetchall()
            return (time.perf_counter() - t) * 1e3, r

        text = [x.to_text() for x in q]
        for setting in SETTINGS[ENGINE]:
            c.execute("SET " + setting)
            ms, ans = np.full((3, NQ, S), np.inf), [[None] * S for _ in range(NQ)]
            bms, first = np.zeros((3, NQ, S)), np.zeros(NQ, int)
            bans = [None] * NQ
            for p in range(3):
                for i in range(NQ):
                    for s in range(S):
                        ms[p, i, s], ans[i][s] = ask(f"p{s}", text[i])
                    if S > 1:
                        f = int(topic["of"][cells[i, 0]]) if topic is not None else 0
                        first[i] = f
                        got = list(ans[i][f])
                        far = got[-1][1] if len(got) == K else 9.0
                        for s in range(S):
                            if s != f:
                                bms[p, i, s], r = ask(f"b{s}", text[i], repr(far))
                                got += r
                        bans[i] = got
            ms, bms = ms[1:].min(0), bms[1:].min(0)

            def show(way, asked, work, lat, answers):
                hit = np.mean([len({r[0] for r in sorted(a, key=lambda r: r[1])[:K]} & set(gt[i].tolist())) / K for i, a in enumerate(answers)])
                print(f"R {LAYOUT} {S} {ENGINE} | {setting.split(' = ')[1]:>5} | {way:9} | shards asked {asked:5.2f} | recall {hit:.4f} | work {np.mean(work):7.2f} ms | latency {np.median(lat):6.2f} p95 {np.percentile(lat, 95):6.2f}", flush=True)

            show("all", S, ms.sum(1), ms.max(1), [sum(a, []) for a in ans])
            if S > 1:
                f = ms[np.arange(NQ), first]
                show("bound", S, f + bms.sum(1), f + bms.max(1), bans)
            if topic is not None:
                for m in (4, 8, 16, 32, 64):
                    asked = np.zeros((NQ, S), bool)
                    np.put_along_axis(asked, topic["of"][cells[:, :m]], True, 1)
                    show(f"route {m}", asked.sum(1).mean(), (ms * asked).sum(1), (ms * asked).max(1), [sum((a[s] for s in range(S) if asked[i, s]), []) for i, a in enumerate(ans)])
        c.close()
    finally:
        pg("pg_ctl", "-D", f"{DIR}/d", "-m", "immediate", "stop")
        shutil.rmtree(DIR, ignore_errors=True)


main()
