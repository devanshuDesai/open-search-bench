"""Server against server, with compiled clients on a core of their own (round 16, objection 1: "take out your
Python client and Qdrant ties you").

The servers run on cores 0 to 2 (`taskset -c 0-2` on the server's start, set by srvonly.sh), each client on core
3. The clients are compiled: srvonly/pgclient.c (libpq, pgvector's binary form, binary results) and
srvonly/qclient (Rust, Qdrant's gRPC client crate). Each reads the server's CPU from /proc at the moments it
starts and stops its clock (SRV_PID), so connection setup and warm-up queries are left out.

    python -I lab/vec/srvonly.py prep               query file and truths in $SRVONLY_DIR
    python -I lab/vec/srvonly.py pgcheck            calipers's plans only (each setting reads the index), no timing
    python -I lab/vec/srvonly.py pg SERVER_PID      calipers on pg-fold (port 28900), its settings
    python -I lab/vec/srvonly.py qd SERVER_PID      Qdrant (127.0.0.1:6334), collection $QD_COLLECTION

Per setting and filter: one untimed pass of the NQ queries from 1 client (the pages and vectors each reads are then
in memory, for both servers), 1 client (latency: median and p95 over NQ queries; recall from its ids against the
exact top 10, under the filter of the rows that pass), then CLIENTS clients (queries a second, the client's
and the server's CPU a query). Logged as srv_pg and srv_qd.
"""
import os, subprocess, sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log
import pgbench

DS = os.environ.get("SRVONLY_DS", "cohere-1m")
DIR = Path(os.environ.get("SRVONLY_DIR", "/root/vecbench/srvonly"))
NQ = int(os.environ.get("SRVONLY_NQ", "500"))
CLIENTS = int(os.environ.get("SRVONLY_CLIENTS", "8"))
CLIENT_CORE = os.environ.get("SRVONLY_CLIENT_CORE", "3")
PGCLIENT = DIR / "pgclient"
QCLIENT = DIR / "qclient"
QD_URL = os.environ.get("QD_URL", "http://127.0.0.1:6334")
QD_COLLECTION = os.environ.get("QD_COLLECTION", "cohere_1m_int8_m32")
LABEL = os.environ.get("RUN_LABEL", "")
KEEPS = [int(x) for x in os.environ.get("SRVONLY_KEEPS", "0,100").split(",")]
PG_SETTINGS = {0: [256, 512, 1024, 2048], 100: [2048, 4096, 6144, 8192], 1000: [0]}  # calipers.probes (0: exact)
# (hnsw_ef, oversampling): taken on until Qdrant's recall reaches calipers's highest (0.999 at keep 0, 1.000 at keep 100)
QD_SETTINGS = {0: [(16, 0), (64, 2.0), (128, 2.0), (256, 2.0), (512, 2.0), (512, 3.0)], 100: [(16, 0), (64, 2.0), (128, 2.0), (256, 2.0), (512, 2.0)]}


def truth(ds, keep):
    f = DIR / f"truth-{DS}-{keep}-{NQ}.npy"
    if not f.exists():
        Q = ds.queries[:NQ]
        np.save(f, ds.gt[:NQ, :10] if keep == 0 else pgbench.filtered_truth(ds, Q, keep, 10))
    return np.load(f)


def recall(ids_file, gt):
    rows = [list(map(int, l.split())) for l in open(ids_file)]
    return float(np.mean([len(set(r) & set(g)) / 10 for r, g in zip(rows, gt)]))


def parse(out):
    return dict(kv.split("=") for kv in out.split())


def taskset(cmd, pid):
    env = dict(os.environ, SRV_PID=str(pid))
    for k in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        env.pop(k, None)
    r = subprocess.run(["taskset", "-c", CLIENT_CORE, *map(str, cmd)], capture_output=True, text=True, env=env, timeout=3600)
    if r.returncode:
        sys.exit(f"{cmd[0]} failed: {r.stdout}{r.stderr}")
    return parse(r.stdout.strip().splitlines()[-1])


def prep():
    DIR.mkdir(parents=True, exist_ok=True)
    ds = Dataset(DS)
    np.ascontiguousarray(ds.queries[:NQ], dtype="<f4").tofile(DIR / "q.f32")
    for k in KEEPS:
        print(k, truth(ds, k).shape)


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII: text arrives as bytes)


def pg(pid, check_only=False):
    import psycopg
    ds = Dataset(DS)
    t, own = pgbench.table(ds), pgbench.index_name(ds, "calipers")
    conninfo = pgbench.DSN
    with psycopg.connect(conninfo, autocommit=True) as c:
        others = [n for n in pgbench.index_names(c, ds) if n != own]
        print("other indexes, marked invalid for the run:", others)
        flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
        c.execute(flip, (False, others))
        try:
            if not check_only:
                c.execute(f"SELECT calipers_prewarm('{own}'::regclass)")
            for keep in KEEPS:
                where = f"WHERE (id % {keep}) = {pgbench.residue(keep)} " if keep else ""
                sql = f"SELECT id FROM {t} {where}ORDER BY embedding <=> $1 LIMIT 10"
                gt = truth(ds, keep)
                for probes in PG_SETTINGS[keep]:
                    sets = ["SET enable_seqscan = off", f"SET calipers.probes = {probes}"]
                    with c.transaction(force_rollback=True):
                        for s in sets:
                            c.execute(s.replace("SET ", "SET LOCAL ", 1))
                        # (psycopg reads % as a placeholder: the filter's `id % 100` is doubled for it, and only here)
                        plan = "\n".join(text(r[0]) for r in c.execute("EXPLAIN " + sql.replace("%", "%%").replace("$1", "%s::vector"), (str(ds.queries[0].tolist()),)).fetchall())
                    if own not in plan:
                        sys.exit(f"the plan does not read {own}:\n{plan}")
                    if check_only:
                        print(f"keep {keep} probes {probes}: the plan reads {own}")
                        continue
                    ids = DIR / f"ids-pg-{keep}-{probes}.txt"
                    taskset([PGCLIENT, conninfo, DIR / "q.f32", ds.d, NQ, 1, sql, "-", *sets], pid)  # (untimed: the pages it reads in memory)
                    one = taskset([PGCLIENT, conninfo, DIR / "q.f32", ds.d, NQ, 1, sql, ids, *sets], pid)
                    many = taskset([PGCLIENT, conninfo, DIR / "q.f32", ds.d, NQ, CLIENTS, sql, "-", *sets], pid)
                    log("srv_pg", DS, engine="calipers", setting=f"probes={probes}", keep_one_in=keep or 1, recall=f"{recall(ids, gt):.4f}",
                        ms_median=one["ms_median"], ms_p95=one["ms_p95"], srv_cpu_ms_1=one["srv_cpu_ms"], clients=CLIENTS, qps=many["qps"],
                        cli_cpu_ms=many["cli_cpu_ms"], srv_cpu_ms=many["srv_cpu_ms"], nq=NQ, client_core=CLIENT_CORE, build=LABEL)
        finally:
            c.execute(flip, (True, others))


def qd(pid):
    ds = Dataset(DS)
    for keep in KEEPS:
        gt = truth(ds, keep)
        for ef, os_ in QD_SETTINGS[keep]:
            ids = DIR / f"ids-qd-{keep}-{ef}-{os_}.txt"
            taskset([QCLIENT, QD_URL, QD_COLLECTION, DIR / "q.f32", ds.d, NQ, 1, ef, os_, keep, "-"], pid)  # (untimed, as for calipers)
            one = taskset([QCLIENT, QD_URL, QD_COLLECTION, DIR / "q.f32", ds.d, NQ, 1, ef, os_, keep, ids], pid)
            many = taskset([QCLIENT, QD_URL, QD_COLLECTION, DIR / "q.f32", ds.d, NQ, CLIENTS, ef, os_, keep, "-"], pid)
            log("srv_qd", DS, collection=QD_COLLECTION, setting=f"hnsw_ef={ef}" + (f",oversampling={os_}" if os_ else ""), keep_one_in=keep or 1,
                recall=f"{recall(ids, gt):.4f}", ms_median=one["ms_median"], ms_p95=one["ms_p95"], srv_cpu_ms_1=one["srv_cpu_ms"], clients=CLIENTS,
                qps=many["qps"], cli_cpu_ms=many["cli_cpu_ms"], srv_cpu_ms=many["srv_cpu_ms"], nq=NQ, client_core=CLIENT_CORE, build=LABEL)


if __name__ == "__main__":
    {"prep": lambda: prep(), "pgcheck": lambda: pg(0, True), "pg": lambda: pg(int(sys.argv[2])), "qd": lambda: qd(int(sys.argv[2]))}[sys.argv[1]]()
