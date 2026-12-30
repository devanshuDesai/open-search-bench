"""What the read checks cost inside Postgres: three indexes on one table (read checks; read checks without the int16 basis; no read checks), each
query asked of each in turn, best of the passes after the first.   python -I lab/vec/readchecks.py BIN hash 1 calipers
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
        KINDS = {"checks": "", "checks, no int16": " WITH (int16_basis = false)", "no checks": " WITH (read_checks = false)"}
        for j, w in enumerate(KINDS.values()):
            c.execute(f"CREATE INDEX k{j} ON s0 USING calipers (embedding halfvec_cosine_ops){w}")
        c.execute("VACUUM ANALYZE s0")
        print(f"load {t1 - t:.0f} s, builds {time.time() - t1:.0f} s", flush=True)
        c.close()
        text, gt = [HalfVector(x).to_text() for x in data.queries[:NQ]], data.gt[:NQ, :K]
        cs = []
        for j in range(len(KINDS)):
            c = psycopg.connect(host=str(DIR), port=PORT, user="vecbench", dbname="postgres", autocommit=True, prepare_threshold=None)
            c.execute("SET plan_cache_mode = force_generic_plan; SET max_parallel_workers_per_gather = 0; SET enable_seqscan = off; SET jit = off")
            c.execute("SELECT set_config('calipers.hide_indexes', %s, false)", (",".join(f"k{i}" for i in range(len(KINDS)) if i != j),))
            c.execute(f"PREPARE p(halfvec) AS SELECT id FROM s0 ORDER BY embedding <=> $1 LIMIT {K}")
            plan = str(c.execute(f"EXPLAIN EXECUTE p('{text[0]}')").fetchall())
            assert f"using k{j} " in plan, plan[:300]
            cs.append(c)
        for r in ("0.9", "0.98", "0.99", "1"):
            passes = 7 if r != "1" else 3
            ms, hit = np.zeros((len(cs), passes, NQ)), np.zeros(len(cs))
            for c in cs:
                c.execute(f"SET calipers.recall = {r}")
            for p in range(passes):
                for i in range(NQ):
                    for x in range(len(cs)):
                        j = (x + i + p) % len(cs)
                        t = time.perf_counter(); got = cs[j].execute(f"EXECUTE p('{text[i]}')").fetchall(); ms[j, p, i] = (time.perf_counter() - t) * 1e3
                        hit[j] += len({g[0] for g in got} & set(gt[i].tolist()))
            best = ms[:, 1:].min(1)
            for j, k in enumerate(KINDS):
                print(f"R recall {r:>4} | {k:16} | {hit[j] / passes / NQ / K:.4f} | median {np.median(best[j]):7.3f} ms, mean {best[j].mean():7.3f}, against checks {np.median(best[j]) / np.median(best[0]) - 1:+.1%} (each query: {np.median(best[j] / best[0]) - 1:+.1%})", flush=True)
    finally:
        pg("pg_ctl", "-D", f"{DIR}/d", "-m", "immediate", "stop")
        shutil.rmtree(DIR, ignore_errors=True)


main()
