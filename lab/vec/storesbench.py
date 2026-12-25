"""OpenSearch, Milvus and calipers in one harness, on the first ROWS rows of a dataset: load time, then recall, latency for
one client, and queries a second and server CPU for several clients, with no filter and with one.

  python -I lab/vec/storesbench.py load opensearch|milvus|calipers cohere-1m --rows 250000
  python -I lab/vec/storesbench.py reindex milvus cohere-1m --rows 250000 --index IVF_RABITQ
  python -I lab/vec/storesbench.py run  opensearch|milvus|calipers cohere-1m --rows 250000 [--keep 100] [--clients 8] [--round A]

The servers run beside this script, in a network namespace with only loopback (OpenSearch on 9200, Milvus on 19530),
or as a Postgres server on 28900 (PGDSN overrides it). SERVER_PID is the store's process, for its CPU.

Each store holds the vectors as float32, one shard or segment, and its HNSW graph has m 16 and ef_construction 200, as
the pgvector and Qdrant runs here have:
  opensearch  k-NN plugin, engine faiss, cosine; loaded with no refresh, then merged into one segment and warmed.
  milvus      standalone, HNSW, COSINE; flushed, compacted into one segment, and the index built before the first search. `--index
              IVF_RABITQ` builds that index in its place (1-bit codes, refined with the full vectors).
  calipers      Postgres, vector(768), one index with both filter columns; tables are analyzed and vacuumed.
The filter is m100 = 7 (one row in 100) or m10 = 7 (one in 10), scored against the exact nearest of the rows that pass.

Every request is built before the clock starts, and answers are read after it stops, so that a client's language adds as
little as it can: a prepared statement with binary parameters, a gRPC message, or an HTTP body on a connection kept open.
WARM untimed passes over the queries come first. A setting's row is the middle one of three timed passes, after one untimed pass. With --clients C, each
of C processes then asks for SECONDS seconds, each from another place in the list of queries.
"""
import argparse, http.client, json, multiprocessing, os, sys, time

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import Dataset, log, recall

SECONDS = 8
WARM = 10
DSN = os.environ.get("PGDSN", "host=127.0.0.1 port=28900 user=bench dbname=postgres")
COLS = ("m100", "m10")


# ---- OpenSearch
class OpenSearch:
    efs = [("ef=10", 10), ("ef=20", 20), ("ef=40", 40), ("ef=80", 80), ("default (ef=100)", 100), ("ef=200", 200), ("ef=400", 400), ("ef=800", 800)]

    def __init__(self):
        self.c = http.client.HTTPConnection("127.0.0.1", 9200, timeout=3600)
        self.c.connect()
        self.c.sock.setsockopt(6, 1, 1)  # (TCP_NODELAY)

    def http(self, method, path, body=None, kind="application/json"):
        body = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        self.c.request(method, path, body, {"Content-Type": kind} if body else {})
        r = self.c.getresponse()
        raw = r.read()
        if r.status >= 300:
            sys.exit(f"{method} {path}: {r.status} {raw[:600]}")
        return json.loads(raw)

    def load(self, ds, a):
        import orjson
        vec = {"type": "knn_vector", "dimension": ds.d, "method": {"name": "hnsw", "engine": "faiss", "space_type": "cosinesimil",
                                                                  "parameters": {"m": 16, "ef_construction": 200}}}
        self.http("PUT", "/bench", {"settings": {"index": {"knn": True, "number_of_shards": 1, "number_of_replicas": 0, "refresh_interval": "-1"}},
                                    "mappings": {"properties": {"embedding": vec, "rid": {"type": "integer"}, **{c: {"type": "integer"} for c in COLS}}}})
        for lo in range(0, ds.n, 1000):
            out = bytearray()
            for i, v in enumerate(np.ascontiguousarray(ds.base[lo:lo + 1000]), lo):
                out += b'{"index":{"_id":"%d"}}\n' % i
                out += orjson.dumps({"embedding": v, "rid": i, "m100": i % 100, "m10": i % 10}, option=orjson.OPT_SERIALIZE_NUMPY) + b"\n"
            if self.http("POST", "/bench/_bulk", bytes(out), "application/x-ndjson")["errors"]:
                sys.exit("a bulk request had errors")
        yield "sent"
        self.http("POST", "/bench/_refresh")
        self.http("POST", "/bench/_forcemerge?max_num_segments=1")
        self.http("POST", "/bench/_refresh")
        yield "ready"
        n, s = self.http("GET", "/bench/_count")["count"], self.http("GET", "/bench/_segments")["indices"]["bench"]["shards"]["0"][0]["segments"]
        assert n == ds.n and len(s) == 1, (n, len(s))

    def config(self):
        self.http("GET", "/_plugins/_knn/warmup/bench")
        size = self.http("GET", "/bench/_stats/store")["indices"]["bench"]["total"]["store"]["size_in_bytes"]
        return {"version": self.http("GET", "/")["version"]["number"], "disk_mb": size >> 20}

    def set(self, ef):
        pass

    def requests(self, Q, keep, ef):
        import orjson
        flt = {"filter": {"term": {f"m{keep}": pgbench.residue(keep)}}} if keep else {}
        body = lambda q: {"size": 10, "_source": False, "stored_fields": "_none_", "docvalue_fields": ["rid"], "query": {"knn": {"embedding": {
            "vector": q, "k": 10, "method_parameters": {"ef_search": ef}, **flt}}}}
        return [orjson.dumps(body(q), option=orjson.OPT_SERIALIZE_NUMPY) for q in Q]

    def ask(self, r):
        self.c.request("POST", "/bench/_search", r, {"Content-Type": "application/json"})
        a = self.c.getresponse()
        raw = a.read()
        assert a.status == 200, (a.status, raw[:300])  # (an error must not count as a search)
        return raw

    def ids(self, raw):
        return [h["fields"]["rid"][0] for h in json.loads(raw)["hits"]["hits"]]

    def cpu(self):
        return pgbench.proc_cpu(int(os.environ["SERVER_PID"]))


# ---- Milvus
class Milvus:
    index = "HNSW"

    @property
    def efs(self):
        if self.index == "HNSW":
            return [(f"ef={e}", {"ef": e}) for e in (10, 20, 40, 80, 160, 320, 640)]
        return [(f"nprobe={p},refine_k={r}", {"nprobe": p, "refine_k": r}) for p, r in ((8, 2), (16, 2), (32, 2), (32, 5), (64, 5), (128, 5), (256, 10))]

    def __init__(self):
        from pymilvus import MilvusClient
        self.m = MilvusClient("http://127.0.0.1:19530", timeout=3600)
        self.h = self.m._get_connection()

    def load(self, ds, a):
        from pymilvus import DataType
        schema = self.m.create_schema(auto_id=False)
        schema.add_field("rid", DataType.INT64, is_primary=True)
        for c in COLS:
            schema.add_field(c, DataType.INT64)
        schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=ds.d)
        self.m.create_collection("bench", schema=schema)
        for lo in range(0, ds.n, 2000):
            self.m.insert("bench", [{"rid": i, "m100": i % 100, "m10": i % 10, "embedding": v} for i, v in
                                    enumerate(np.ascontiguousarray(ds.base[lo:lo + 2000]), lo)])
        yield "sent"
        self.m.flush("bench")
        while len(self.m.list_persistent_segments("bench")) > 1:  # (without a size it leaves two)
            job = self.m.compact("bench", target_size=4096)
            while self.m.get_compaction_state(job) != "Completed":
                time.sleep(1)
            for _ in range(60):  # (the list follows the job by some seconds)
                if len(self.m.list_persistent_segments("bench")) == 1:
                    break
                time.sleep(1)
        self.make_index(a.index)
        yield "ready"
        assert self.m.query("bench", "", output_fields=["count(*)"])[0]["count(*)"] == ds.n

    def make_index(self, kind):
        p = self.m.prepare_index_params()
        params = {"M": 16, "efConstruction": 200} if kind == "HNSW" else {"nlist": 1024, "refine": True, "refine_type": "FP32"}
        p.add_index("embedding", index_type=kind, metric_type="COSINE", index_name="embedding", params=params)
        for c in COLS:
            p.add_index(c, index_type="INVERTED", index_name=c)
        self.m.create_index("bench", p)
        while self.m.describe_index("bench", "embedding")["pending_index_rows"]:
            time.sleep(1)
        self.m.load_collection("bench")

    def reindex(self, kind):
        self.m.release_collection("bench")
        for name in self.m.list_indexes("bench"):
            self.m.drop_index("bench", name)
        self.make_index(kind)

    def config(self):
        self.m.load_collection("bench")  # (returns once it is loaded, after a restart too)
        d = self.m.describe_index("bench", "embedding")
        type(self).index = d["index_type"]
        return {"version": self.m.get_server_version(), "index": d["index_type"], "segments": "+".join(str(s.num_rows) for s in self.m.list_loaded_segments("bench"))}

    def set(self, p):
        pass

    def requests(self, Q, keep, p):
        from pymilvus.client.prepare import Prepare
        return [Prepare.search_requests_with_expr("bench", "embedding", {"metric_type": "COSINE", "params": p}, 10, data=[q.tolist()],
                                                  expr=f"m{keep} == {pgbench.residue(keep)}" if keep else None, output_fields=[]) for q in Q]

    def ask(self, r):
        a = self.h._stub.Search(r)
        assert a.status.code == 0, a.status  # (an error must not count as a search)
        return a

    def ids(self, r):
        assert r.status.code == 0, r.status
        return list(r.results.ids.int_id.data)

    def cpu(self):
        return pgbench.proc_cpu(int(os.environ["SERVER_PID"]))


# ---- calipers
class Calipers:
    efs = [(f"recall={r}", r) for r in (0.9, 0.95, 0.98, 0.99, 0.995)] + [("exact", 1)]

    def __init__(self):
        import psycopg
        from pgvector.psycopg import register_vector
        self.c = psycopg.connect(DSN, autocommit=True, client_encoding="utf8")
        register_vector(self.c)
        self.cur = self.c.cursor(binary=True)
        self.pid = self.c.info.backend_pid

    def load(self, ds, a):
        c = self.c
        c.execute(f"CREATE TABLE bench_{ds.n} (rid int PRIMARY KEY, m100 int, m10 int, embedding vector({ds.d}))")
        with c.cursor().copy(f"COPY bench_{ds.n} FROM STDIN (FORMAT binary)") as cp:
            cp.set_types(["int4", "int4", "int4", "vector"])
            for lo in range(0, ds.n, 5000):
                for i, v in enumerate(np.ascontiguousarray(ds.base[lo:lo + 5000]), lo):
                    cp.write_row((i, i % 100, i % 10, v))
        yield "sent"
        c.execute(f"CREATE INDEX bench_{ds.n}_ix ON bench_{ds.n} USING calipers (embedding vector_cosine_ops, m100, m10)")
        c.execute(f"VACUUM (ANALYZE) bench_{ds.n}")
        yield "ready"

    def config(self):
        c = self.c
        c.execute(f"SELECT pg_prewarm('bench_{N}'), pg_prewarm((SELECT reltoastrelid FROM pg_class WHERE oid = 'bench_{N}'::regclass)::regclass)")
        c.execute(f"SELECT calipers_prewarm('bench_{N}_ix'::regclass::oid)")
        return {"version": c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_calipers'").fetchone()[0],
                "disk_mb": c.execute(f"SELECT (pg_total_relation_size('bench_{N}') + (SELECT (pg_stat_file('pg_calipers/' || d.oid || '/' || i.cache_file)).size "
                                     f"FROM calipers_index_info('bench_{N}_ix'::regclass) i, pg_database d WHERE datname = current_database()))::bigint >> 20").fetchone()[0]}

    def set(self, r):
        self.c.execute(f"SET calipers.recall = {r}")

    @staticmethod
    def sql(keep):
        w = f"WHERE m{keep} = {pgbench.residue(keep)} " if keep else ""
        return f"SELECT rid FROM bench_{N} {w}ORDER BY embedding <=> %b LIMIT 10"

    def requests(self, Q, keep, r):
        self.q = self.sql(keep)
        plan = "\n".join(x[0] for x in self.c.execute("EXPLAIN " + self.q, (Q[0],)).fetchall())
        assert f"bench_{N}_ix" in plan, plan
        return [q for q in Q]

    def ask(self, q):
        return self.cur.execute(self.q, (q,), prepare=True).fetchall()

    def ids(self, rows):
        return [r[0] for r in rows]

    def cpu(self):
        return pgbench.proc_cpu(self.pid)


STORES = {"opensearch": OpenSearch, "milvus": Milvus, "calipers": Calipers}
N = 0


def client(store, n, index, Q, keep, setting, k, ready, go, out, bye):
    """One client of a throughput run: asks from the k-th place in the list until SECONDS have passed."""
    global N
    N = n
    if index:
        Milvus.index = index
    s = STORES[store]()
    s.set(setting)
    reqs = s.requests(Q, keep, setting)
    for r in reqs[:50]:
        s.ask(r)
    ready.release()
    go.wait()
    own = s.cpu() if store == "calipers" else 0
    c0, start, done, i = time.process_time(), time.perf_counter(), 0, k
    while time.perf_counter() - start < SECONDS:
        a = s.ask(reqs[i % len(reqs)])
        done, i = done + 1, i + 1
        if done % 100 == 0:  # (one answer in 100 is opened: every row asked for is there)
            assert len(s.ids(a)) == 10, "a search gave fewer than 10 rows"
    out.put((done, time.perf_counter() - start, time.process_time() - c0, s.cpu() - own if store == "calipers" else 0))
    bye.wait()


def throughput(store, s, Q, keep, setting, clients):
    ctx = multiprocessing.get_context("spawn")
    ready, go, out, bye = ctx.Semaphore(0), ctx.Event(), ctx.Queue(), ctx.Event()
    procs = [ctx.Process(target=client, args=(store, N, getattr(s, "index", None), Q, keep, setting, k * len(Q) // clients, ready, go, out, bye)) for k in range(clients)]
    [p.start() for p in procs]
    [ready.acquire() for _ in procs]
    b0, c0 = pgbench.busy(), 0 if store == "calipers" else s.cpu()
    go.set()
    got = [out.get(timeout=600) for _ in procs]
    b1, c1 = pgbench.busy(), 0 if store == "calipers" else s.cpu()
    bye.set()
    [p.join() for p in procs]
    n = sum(g[0] for g in got)
    server = sum(g[3] for g in got) if store == "calipers" else c1 - c0
    return dict(qps=f"{sum(g[0] / g[1] for g in got):.0f}", srv_cpu_ms=f"{server / n * 1e3:.3f}", cli_cpu_ms=f"{sum(g[2] for g in got) / n * 1e3:.3f}",
                busy_cores=f"{(b1 - b0) / max(g[1] for g in got):.2f}")


def main():
    global N
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load", "reindex", "run"])
    ap.add_argument("store", choices=STORES)
    ap.add_argument("dataset")
    ap.add_argument("--rows", type=int, required=True)
    ap.add_argument("--nq", type=int, default=500)
    ap.add_argument("--keep", type=int, default=0, choices=[0, 10, 100])
    ap.add_argument("--clients", type=int, default=0)
    ap.add_argument("--index", default="HNSW", choices=["HNSW", "IVF_RABITQ"], help="milvus: the index")
    ap.add_argument("--round", default="1")
    ap.add_argument("--only", default="", help="only the settings whose label contains one of these, separated by '|'")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    N = ds.n = min(a.rows, ds.n)
    s = STORES[a.store]()
    if a.what == "load":
        t, took = time.perf_counter(), {}
        for step in s.load(ds, a):
            took[step + "_s"] = f"{time.perf_counter() - t:.0f}"
        log("stores_load", ds.name, store=a.store, rows=N, **took, **s.config())
        return
    if a.what == "reindex":  # (milvus: another index over the rows already loaded)
        t = time.perf_counter()
        s.reindex(a.index)
        log("stores_load", ds.name, store=a.store, rows=N, reindex_s=f"{time.perf_counter() - t:.0f}", **s.config())
        return
    conf = s.config()
    Q = ds.queries[:a.nq]
    truth = ds.gt[:a.nq] if N == ds.meta["n"] and not a.keep else pgbench.filtered_truth(ds, Q, a.keep, 10) if a.keep else \
        np.argsort(-(Q.astype(np.float64) @ np.asarray(ds.base[:N], dtype=np.float64).T), axis=1, kind="stable")[:, :10]
    s.set(s.efs[2][1])
    for r in s.requests(Q, a.keep, s.efs[2][1]) * WARM:  # (a Java server compiles its code as it runs)
        s.ask(r)
    for label, setting in s.efs:
        if a.only and not any(o in label for o in a.only.split("|")):
            continue
        s.set(setting)
        reqs, passes = s.requests(Q, a.keep, setting), []
        for timed in (False, True, True, True):
            ms, got = np.empty(a.nq), []
            for i, r in enumerate(reqs):
                t = time.perf_counter()
                got.append(s.ask(r))
                ms[i] = (time.perf_counter() - t) * 1e3
            if timed:
                passes.append((ms, got))
        passes.sort(key=lambda p: np.median(p[0]))
        ms, got = passes[1]
        ids = [s.ids(g) for g in got]
        more = throughput(a.store, s, Q, a.keep, setting, a.clients) if a.clients else {}
        log("stores_run", ds.name, store=a.store, rows=N, **{k: v for k, v in conf.items() if k != "disk_mb"}, setting=label.replace(" ", "_"), keep_one_in=a.keep or 1,
            recall=f"{recall(ids, truth, 10):.4f}", ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}",
            clients=a.clients or 1, **more, round=a.round, nq=a.nq)


if __name__ == "__main__":
    main()
