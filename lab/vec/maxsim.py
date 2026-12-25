"""MaxSim (late interaction, ColBERT-style) search on the synthetic corpus of maxsim_data.py: pg_calipers's `<<=>>`,
VectorChord's `@#` and Qdrant's multivectors (comparator max_sim), on the same documents and queries.

Each document is a set of token vectors (halfvec(128)[] in Postgres, a float16 multivector in Qdrant). A query is
a set of 32 token vectors; the score of a document is the sum, over the query's vectors, of the largest similarity
to one of its vectors. pg_calipers and Qdrant score by cosine; VectorChord by dot product (its only MaxSim), so its
recall is counted against the truth by dot products (gt_dot), the others against the truth by cosines (gt). On these
vectors (unit length before rounding to half precision) the two truths share 99% or more of their top 10.

  python -I lab/vec/maxsim.py load-pg maxsim-25k [--lists N] [--vchord-lists N]
  python -I lab/vec/maxsim.py run-pg maxsim-25k --engine calipers|vchord [--settings "a=1,b=2;a=3"] [--nq 500] [--clients 4]
  python -I lab/vec/maxsim.py load-qdrant maxsim-25k [--m 16 --ef-construct 100]
  python -I lab/vec/maxsim.py run-qdrant maxsim-25k [--efs 16,32,...] [--nq 500] [--clients 4]

load-pg: database maxsim on pg-fold (port 28900): table docs (id int, emb halfvec(128)[]), loaded by binary COPY;
then a calipers index (halfvec_set_cosine_ops) and a VectorChord index (vchordrq, halfvec_maxsim_ops), each built
alone and timed, with its size logged.
run-pg: for each setting (GUCs, comma-separated; settings separated by ';'), the queries once untimed and three
timed passes from one connection (a prepared statement; the query's vectors sent as binary halfvec[]); the row
logged is the middle pass by median, with the backend's CPU per query. With --clients C, each setting runs again
from C connections at once (queries a second, server CPU per query).
load-qdrant / run-qdrant: the same for a Qdrant collection (lab/vec/qdrant.sh starts the server on loopback),
over gRPC with each request built before the clock starts; `exact` is Qdrant's scan of every point (20 queries).
"""
import argparse, json, multiprocessing, os, struct, sys, time

import numpy as np
import psycopg
from psycopg.adapt import Dumper

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import ROOT, log, recall

DSN = "host=localhost port=28900 user=bench dbname=maxsim"
HOST, GRPC = "127.0.0.1", 6334
SQL = {"calipers": "SELECT id FROM docs ORDER BY emb <<=>> %s LIMIT 10", "vchord": "SELECT id FROM docs ORDER BY emb @# %s LIMIT 10"}


class Data:
    def __init__(self, name):
        p = ROOT / name
        self.name, self.meta = name, json.loads((p / "meta.json").read_text())
        m = self.meta
        self.d, self.nq, self.qlen, k = m["d"], m["queries"], m["qlen"], m["gt_k"]
        self.tokens = np.fromfile(p / "tokens.f16", dtype=np.float16).reshape(-1, self.d)
        self.offsets = np.fromfile(p / "offsets.i64", dtype=np.int64)
        self.queries = np.fromfile(p / "queries.f32", dtype=np.float32).reshape(self.nq, self.qlen, self.d)
        self.gt = np.fromfile(p / "gt.i32", dtype=np.int32).reshape(self.nq, k)
        self.gt_dot = np.fromfile(p / "gt_dot.i32", dtype=np.int32).reshape(self.nq, k)

    def doc(self, i):
        return self.tokens[self.offsets[i]:self.offsets[i + 1]]


class Half:
    """A set of vectors as a binary halfvec[] (array_send of halfvec_send)."""
    __slots__ = ("b",)

    def __init__(self, b):
        self.b = b


def half_array(vs, elem):
    n, d = vs.shape
    rec = np.empty(n, dtype=[("len", ">i4"), ("dim", ">i2"), ("unused", ">i2"), ("x", ">f2", (d,))])
    rec["len"], rec["dim"], rec["unused"], rec["x"] = 4 + 2 * d, d, 0, vs
    return struct.pack(">iiIii", 1, 0, elem, n, 1) + rec.tobytes()


def register_half(c):
    elem, arr = c.execute("SELECT oid, typarray FROM pg_type WHERE oid = 'halfvec'::regtype").fetchone()

    class D(Dumper):
        format = psycopg.pq.Format.BINARY
        oid = arr

        def dump(self, obj):
            return obj.b

    c.adapters.register_dumper(Half, D)
    return elem


def text(x):
    """A text value as str (the benchmark databases are SQL_ASCII, so psycopg returns bytes)."""
    return x.decode() if isinstance(x, bytes) else x


def versions(c):
    return {text(a): text(b) for a, b in c.execute("SELECT extname, extversion FROM pg_extension").fetchall()}


def size_mb(c, rel):
    return c.execute("SELECT pg_total_relation_size(%s::regclass) / 1048576.0", (rel,)).fetchone()[0]


def load_pg(ds, lists, vlists):
    with psycopg.connect(DSN.replace("dbname=maxsim", "dbname=postgres"), autocommit=True) as c:
        if c.execute("SELECT 1 FROM pg_database WHERE datname = 'maxsim'").fetchone():
            sys.exit("database maxsim exists; drop it first")
        c.execute("CREATE DATABASE maxsim")
    with psycopg.connect(DSN, autocommit=True) as c:
        for e in ("vector", "vchord", "pg_calipers"):
            c.execute(f"CREATE EXTENSION {e}")
        elem = register_half(c)
        c.execute(f"CREATE TABLE docs (id int PRIMARY KEY, emb halfvec({ds.d})[] NOT NULL)")
        t0 = time.time()
        n = len(ds.offsets) - 1
        with c.cursor().copy("COPY docs (id, emb) FROM STDIN (FORMAT BINARY)") as cp:
            cp.write(b"PGCOPY\n\xff\r\n\x00" + struct.pack(">ii", 0, 0))
            for lo in range(0, n, 1000):
                parts = []
                for i in range(lo, min(n, lo + 1000)):
                    a = half_array(ds.doc(i).astype(np.float32), elem)
                    parts.append(struct.pack(">hiii", 2, 4, i, len(a)) + a)
                cp.write(b"".join(parts))
            cp.write(struct.pack(">h", -1))
        c.execute("VACUUM (ANALYZE) docs")
        load_s = time.time() - t0
        log("maxsim_load", ds.name, engine="postgres", docs=n, tokens=len(ds.tokens), load_s=f"{load_s:.1f}", table_mb=f"{size_mb(c, 'docs'):.0f}")
        ver = versions(c)
        c.execute("SET maintenance_work_mem = '2GB'")
        with_lists = f" WITH (lists = {lists})" if lists else ""
        t0 = time.time()
        c.execute(f"CREATE INDEX docs_calipers ON docs USING calipers (emb halfvec_set_cosine_ops){with_lists}")
        log("maxsim_build", ds.name, engine="calipers", version=ver.get("pg_calipers"), options=with_lists.strip() or "default",
            build_s=f"{time.time() - t0:.1f}", index_mb=f"{size_mb(c, 'docs_calipers'):.0f}")
        opts = f"build.internal.lists = [{vlists}]\nbuild.internal.build_threads = 4"
        t0 = time.time()
        c.execute(f"CREATE INDEX docs_vchord ON docs USING vchordrq (emb halfvec_maxsim_ops) WITH (options = $${opts}$$)")
        log("maxsim_build", ds.name, engine="vchord", version=ver.get("vchord"), options=opts.replace("\n", "; "),
            build_s=f"{time.time() - t0:.1f}", index_mb=f"{size_mb(c, 'docs_vchord'):.0f}")


def pg_client(sql, sets, payloads, ready, go, out):
    with psycopg.connect(DSN, autocommit=True) as c:
        register_half(c)
        for s in sets:
            c.execute(s)
        cur = c.cursor(binary=True)
        for p in payloads[:5]:
            cur.execute(sql, (Half(p),), prepare=True).fetchall()
        backend = c.info.backend_pid
        ready.release()
        go.wait()
        s0, start = pgbench.proc_cpu(backend), time.perf_counter()
        for p in payloads:
            cur.execute(sql, (Half(p),), prepare=True).fetchall()
        out.put((start, time.perf_counter(), pgbench.proc_cpu(backend) - s0))


def pg_throughput(sql, sets, payloads, clients):
    ctx = multiprocessing.get_context("spawn")
    ready, go, out = ctx.Semaphore(0), ctx.Event(), ctx.Queue()
    procs = [ctx.Process(target=pg_client, args=(sql, sets, payloads, ready, go, out)) for _ in range(clients)]
    for p in procs:
        p.start()
    for _ in procs:
        ready.acquire()
    b0 = pgbench.busy()
    go.set()
    spans = [out.get(timeout=7200) for _ in procs]
    b1 = pgbench.busy()
    for p in procs:
        p.join()
    wall = max(s[1] for s in spans) - min(s[0] for s in spans)
    q = clients * len(payloads)
    return q / wall, sum(s[2] for s in spans) / q * 1e3, (b1 - b0) / wall


def settings_list(text):
    return [[f"SET {kv.split('=', 1)[0].strip()} = '{kv.split('=', 1)[1].strip()}'" for kv in s.split(",") if kv.strip()] for s in text.split(";")]


def run_pg(ds, engine, settings, nq, clients):
    sql = SQL[engine]
    gt = ds.gt if engine == "calipers" else ds.gt_dot
    with psycopg.connect(DSN, autocommit=True) as c:
        elem = register_half(c)
        ver = versions(c)
        payloads = [half_array(ds.queries[i], elem) for i in range(nq)]
        for sets in settings_list(settings):
            c.execute("RESET ALL")
            for s in sets:
                c.execute(s)
            plan = "\n".join(text(r[0]) for r in c.execute("EXPLAIN " + sql, (Half(payloads[0]),)).fetchall())
            index = "docs_calipers" if "docs_calipers" in plan else "docs_vchord" if "docs_vchord" in plan else "none"
            if index == "none":
                print(plan)
                sys.exit("the plan uses no MaxSim index")
            cur = c.cursor(binary=True)
            backend = c.info.backend_pid
            passes = []
            for timed in (False, True, True, True):
                ids, ms = [], np.empty(nq)
                s0 = pgbench.proc_cpu(backend)
                for i, p in enumerate(payloads):
                    t = time.perf_counter()
                    rows = cur.execute(sql, (Half(p),), prepare=True).fetchall()
                    ms[i] = (time.perf_counter() - t) * 1e3
                    ids.append([r[0] for r in rows])
                cpu = (pgbench.proc_cpu(backend) - s0) / nq * 1e3
                if timed:
                    passes.append((ms, cpu, ids))
            passes.sort(key=lambda p: np.median(p[0]))
            ms, cpu, ids = passes[1]
            label = ",".join(s[4:].replace(" = ", "=").replace("'", "") for s in sets) or "default"
            log("maxsim_run", ds.name, engine=engine, version=ver.get("pg_calipers" if engine == "calipers" else "vchord"), index=index, setting=label,
                k=10, recall=f"{recall(ids, gt[:nq], 10):.4f}", recall_other=f"{recall(ids, (ds.gt_dot if engine == 'calipers' else ds.gt)[:nq], 10):.4f}",
                ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", ms_p99=f"{np.quantile(ms, .99):.3f}",
                srv_cpu_ms=f"{cpu:.3f}", pass_medians="/".join(f"{np.median(p[0]):.2f}" for p in passes), nq=nq)
            if clients > 1:
                qps, srv, cores = pg_throughput(sql, sets, payloads, clients)
                log("maxsim_clients", ds.name, engine=engine, setting=label, clients=clients, qps=f"{qps:.1f}", srv_cpu_ms=f"{srv:.3f}", busy_cores=f"{cores:.2f}")


def qconnect():
    from qdrant_client import QdrantClient
    return QdrantClient(host=HOST, grpc_port=GRPC, prefer_grpc=True, timeout=7200)


def load_qdrant(ds, name, graph_m, ef_construct):
    from qdrant_client import models as m
    q = qconnect()
    if q.collection_exists(name):
        sys.exit(f"collection {name} exists; delete it first")
    hc = m.HnswConfigDiff(**({"m": graph_m} if graph_m is not None else {}), **({"ef_construct": ef_construct} if ef_construct else {}))
    q.create_collection(name, vectors_config=m.VectorParams(size=ds.d, distance=m.Distance.COSINE, datatype=m.Datatype.FLOAT16,
                                                            multivector_config=m.MultiVectorConfig(comparator=m.MultiVectorComparator.MAX_SIM)),
                        hnsw_config=hc)
    n = len(ds.offsets) - 1
    t0 = time.time()
    for lo in range(0, n, 256):
        pts = [m.PointStruct(id=i, vector=ds.doc(i).astype(np.float32).tolist()) for i in range(lo, min(n, lo + 256))]
        q.upsert(name, points=pts, wait=False)
    loaded = time.time() - t0
    while True:
        info = q.get_collection(name)
        if str(info.status.value if hasattr(info.status, "value") else info.status) == "green" and (info.indexed_vectors_count or 0) >= n * 0.99 \
                and (info.points_count or 0) >= n:
            break
        time.sleep(1)
    import urllib.request
    with urllib.request.urlopen(f"http://{HOST}:6333/", timeout=10) as r:
        ver = json.load(r).get("version", "?")
    log("maxsim_load", ds.name, engine="qdrant", version=ver, collection=name, hnsw=f"m={graph_m if graph_m is not None else 16},ef_construct={ef_construct or 100}",
        docs=n, upload_s=f"{loaded:.1f}", ready_s=f"{time.time() - t0:.1f}", indexed=info.indexed_vectors_count, segments=info.segments_count)


def qrequest(name, qv, ef=None, exact=False):
    from qdrant_client import grpc as g
    params = g.SearchParams(exact=exact, **({"hnsw_ef": ef} if ef else {}))
    mv = g.MultiDenseVector(vectors=[g.DenseVector(data=v.tolist()) for v in qv])
    return g.QueryPoints(collection_name=name, query=g.Query(nearest=g.VectorInput(multi_dense=mv)), limit=10, params=params,
                         with_payload=g.WithPayloadSelector(enable=False))


def q_client(wire, ready, go, out):
    from qdrant_client import grpc as g
    reqs = [g.QueryPoints.FromString(b) for b in wire]
    qc = qconnect()
    stub = qc.grpc_points
    for r in reqs[:5]:
        stub.Query(r)
    ready.release()
    go.wait()
    start = time.perf_counter()
    for r in reqs:
        stub.Query(r)
    out.put((start, time.perf_counter()))


def q_server_pid():
    try:
        with open(os.environ["QDRANT_STORAGE"] + ".pid") as f:
            return int(f.read().split()[0])
    except (KeyError, OSError, ValueError, IndexError):
        return None


def run_qdrant(ds, name, efs, nq, clients):
    q = qconnect()
    stub = q.grpc_points
    pid = q_server_pid()
    import urllib.request
    with urllib.request.urlopen(f"http://{HOST}:6333/", timeout=10) as r:
        ver = json.load(r).get("version", "?")
    for label, kw in [(f"hnsw_ef={ef}", dict(ef=ef)) for ef in efs] + [("exact", dict(exact=True))]:
        slow = kw.get("exact")
        n = min(nq, 20) if slow else nq
        reqs = [qrequest(name, ds.queries[i], **kw) for i in range(n)]
        passes = []
        for timed in ([False, True] if slow else [False, True, True, True]):
            ids, ms, srv = [], np.empty(n), np.empty(n)
            s0 = pgbench.proc_cpu(pid) if pid else 0
            for i, r in enumerate(reqs):
                t = time.perf_counter()
                resp = stub.Query(r)
                ms[i] = (time.perf_counter() - t) * 1e3
                srv[i] = resp.time * 1e3
                ids.append([p.id.num for p in resp.result])
            cpu = ((pgbench.proc_cpu(pid) - s0) / n * 1e3) if pid else float("nan")
            if timed:
                passes.append((ms, srv, cpu, ids))
        passes.sort(key=lambda p: np.median(p[0]))
        ms, srv, cpu, ids = passes[len(passes) // 2]
        log("maxsim_run", ds.name, engine="qdrant", version=ver, collection=name, setting=label, k=10, recall=f"{recall(ids, ds.gt[:n], 10):.4f}",
            recall_other=f"{recall(ids, ds.gt_dot[:n], 10):.4f}", ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}",
            ms_p95=f"{np.quantile(ms, .95):.3f}", ms_p99=f"{np.quantile(ms, .99):.3f}", srv_ms_median=f"{np.median(srv):.3f}",
            srv_cpu_ms=f"{cpu:.3f}", pass_medians="/".join(f"{np.median(p[0]):.2f}" for p in passes), nq=n)
        if clients > 1 and not slow:
            ctx = multiprocessing.get_context("spawn")
            ready, go, out = ctx.Semaphore(0), ctx.Event(), ctx.Queue()
            wire = [r.SerializeToString() for r in reqs]
            procs = [ctx.Process(target=q_client, args=(wire, ready, go, out)) for _ in range(clients)]
            for p in procs:
                p.start()
            for _ in procs:
                ready.acquire()
            b0, s0 = pgbench.busy(), pgbench.proc_cpu(pid) if pid else 0
            go.set()
            spans = [out.get(timeout=7200) for _ in procs]
            b1, s1 = pgbench.busy(), pgbench.proc_cpu(pid) if pid else 0
            for p in procs:
                p.join()
            wall = max(s[1] for s in spans) - min(s[0] for s in spans)
            log("maxsim_clients", ds.name, engine="qdrant", setting=label, clients=clients, qps=f"{clients * n / wall:.1f}",
                srv_cpu_ms=f"{(s1 - s0) / (clients * n) * 1e3:.3f}" if pid else "nan", busy_cores=f"{(b1 - b0) / wall:.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load-pg", "run-pg", "load-qdrant", "run-qdrant"])
    ap.add_argument("dataset")
    ap.add_argument("--engine", choices=["calipers", "vchord"])
    ap.add_argument("--settings", default="")
    ap.add_argument("--nq", type=int, default=500)
    ap.add_argument("--clients", type=int, default=0)
    ap.add_argument("--lists", type=int, default=0)
    ap.add_argument("--vchord-lists", type=int, default=1000)
    ap.add_argument("--collection", default="maxsim")
    ap.add_argument("--m", type=int)
    ap.add_argument("--ef-construct", type=int, default=0)
    ap.add_argument("--efs", default="16,32,64,128,256,512")
    a = ap.parse_args()
    ds = Data(a.dataset)
    nq = min(a.nq, ds.nq)
    if a.what == "load-pg":
        load_pg(ds, a.lists, a.vchord_lists)
    elif a.what == "run-pg":
        run_pg(ds, a.engine, a.settings, nq, a.clients)
    elif a.what == "load-qdrant":
        load_qdrant(ds, a.collection, a.m, a.ef_construct)
    else:
        run_qdrant(ds, a.collection, [int(x) for x in a.efs.split(",")], nq, a.clients)


if __name__ == "__main__":
    main()
