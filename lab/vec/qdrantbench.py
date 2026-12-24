"""Qdrant on the same rows and queries as pgbench.py: load time, latency and recall, throughput, filters.

Qdrant runs as its own server (lab/vec/qdrant.sh starts the release binary on loopback, with
telemetry off). This script reaches it over gRPC through the official client's stub (qdrant-client):
each request message is built before the clock starts, and only the call is timed, so the client
adds as little as it can. pgbench.py times each query through psycopg in the same way (a prepared
statement, binary results); both include the round trip on loopback. Qdrant also reports the time
it spent on each query (`time` in its reply), logged as srv_ms_median.

  python -I lab/vec/qdrantbench.py load cohere-1m [--collection C] [--quant int8] [--segments N] [--fields m100,m10] [--tenant] [--m 32 --ef-construct 256]
  python -I lab/vec/qdrantbench.py run cohere-1m [--collection C] [--nq 500] [--clients 8] [--keep 100]

load: a collection with cosine distance and Qdrant's defaults for the graph (m 16, ef_construct 100; --m and
--ef-construct set others)
and for the optimizer; with --quant int8, scalar quantization (quantile 0.99, kept in memory), the
setting Qdrant's documentation gives for speed. Each point has the payload m10000, m1000, m100 and
m10 (id % 10000 and so on, as pgbench.py's filter columns), each indexed as an integer before any
point is loaded, so the graph is built with them (Qdrant's filterable HNSW); --fields loads and indexes only
those (P87 used m100 and m10). Logged: the seconds to load every point, and to the collection's
status green with every vector indexed. By default Qdrant chooses the number of segments from the
cores (4 here), its setting for low latency; --segments 2 sets default_segment_number 2 and
max_segment_size 5,000,000 KB, the setting its documentation gives for throughput. --tenant, with one field
(--fields m100), sets up the collection as Qdrant's guide to multitenancy does: the field is a keyword index with
`is_tenant` (Qdrant keeps each tenant's points together), and the graph is built per tenant (`payload_m` 16) with no
graph over all points (`m` 0). Searches under that field then match its value as a keyword; searches without a filter
are not run on such a collection.

settle, same (with QDRANT_STORAGE set): for a server that restarts between the load and the runs. settle waits until its
files hold only the segments it has; same stops with an error if a restart brought back others.

run: for each setting, the query set once untimed and three timed passes; the row logged is the
middle pass, as pgbench.py logs. Settings: hnsw_ef 16 to 1024; with quantization, rescoring at
oversampling 1 and 2; and exact (Qdrant's scan of every vector: 20 queries, one pass, as
pgbench.py times its sequential scan). With --keep N, the filter m{N} = 7 (or 3: pgbench.residue),
scored against the exact nearest of the rows that pass (pgbench.filtered_truth), also with ACORN.
With --clients C, each approximate setting runs again from C processes at once, each with its own
channel (queries a second; pgbench.throughput's rule). The row also gives the CPU per query of the
Qdrant process (srv_cpu_ms, all its threads) and of the clients (cli_cpu_ms), and the busy cores, as
pgbench.py gives for each Postgres backend: a cost that does not depend on the client library.
"""
import argparse, multiprocessing, os, sys, time

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import Dataset, log, recall

HOST, GRPC = "127.0.0.1", 6334
EFS = [16, 32, 64, 128, 256, 512, 1024]


def connect():
    from qdrant_client import QdrantClient
    return QdrantClient(host=HOST, grpc_port=GRPC, prefer_grpc=True, timeout=3600)


def version():
    import urllib.request, json
    with urllib.request.urlopen(f"http://{HOST}:6333/", timeout=10) as r:
        return json.load(r).get("version", "?")


def load(ds, name, quant, segments=0, fields=None, tenant=False, bulk=False, graph_m=0, ef_construct=0):
    from qdrant_client import models as m
    q = connect()
    if q.collection_exists(name):
        sys.exit(f"collection {name} exists; delete it first")
    qc = m.ScalarQuantization(scalar=m.ScalarQuantizationConfig(type=m.ScalarType.INT8, quantile=0.99, always_ram=True)) if quant else None
    oc = m.OptimizersConfigDiff(default_segment_number=segments, max_segment_size=5_000_000) if segments else None
    if bulk:  # Qdrant's advice for a bulk load: no indexing during the upload, then index once
        oc = m.OptimizersConfigDiff(**(oc.model_dump(exclude_none=True) if oc else {}), indexing_threshold=0)
    hc = m.HnswConfigDiff(m=0, payload_m=16) if tenant else None
    if graph_m or ef_construct:  # (a graph over all points, tuned: --m, --ef-construct)
        if tenant:
            sys.exit("--m and --ef-construct are for a graph over all points, not --tenant")
        hc = m.HnswConfigDiff(**({"m": graph_m} if graph_m else {}), **({"ef_construct": ef_construct} if ef_construct else {}))
    q.create_collection(name, vectors_config=m.VectorParams(size=ds.d, distance=m.Distance.COSINE), quantization_config=qc,
                        optimizers_config=oc, hnsw_config=hc)
    fields = fields or FIELDS
    for f in fields:
        schema = m.KeywordIndexParams(type=m.KeywordIndexType.KEYWORD, is_tenant=True) if tenant else m.PayloadSchemaType.INTEGER
        q.create_payload_index(name, f, field_schema=schema, wait=True)
    start = time.perf_counter()
    batch = 1000
    for lo in range(0, ds.n, batch):
        hi = min(lo + batch, ds.n)
        ids = list(range(lo, hi))
        q.upload_collection(name, vectors=np.asarray(ds.base[lo:hi]), ids=ids,
                            payload=[{f: str(i % int(f[1:])) if tenant else i % int(f[1:]) for f in fields} for i in ids],
                            batch_size=batch, wait=False)
    if bulk:  # (back to the server's default, config.yaml indexing_threshold_kb)
        q.update_collection(name, optimizers_config=m.OptimizersConfigDiff(indexing_threshold=10000))
    loaded = time.perf_counter() - start
    quiet = None
    while True:
        info = q.get_collection(name)
        done = (info.indexed_vectors_count or 0) >= ds.n and info.points_count == ds.n
        if done and info.status == m.CollectionStatus.GREEN:
            break
        # Qdrant keeps an optimization's error in the collection's status (red) after a retry has
        # succeeded: then ready means every point indexed and no optimization running for 60 s.
        # (Qdrant may not count every vector as indexed: with no graph over all points (tenant mode), or
        # with a last small segment under indexing_threshold, which it searches without a graph. Then
        # ready means every point loaded, status green, and no optimization running for 60 s. Before
        # this, the second case waited for ever: srvonly's second run, cohere_1m_int8_m32_lowlat.)
        settled = info.points_count == ds.n and (done or info.status == m.CollectionStatus.GREEN)
        if settled and info.status in (m.CollectionStatus.RED, m.CollectionStatus.GREEN) and not optimizing(name):
            quiet = quiet or time.perf_counter()
            if time.perf_counter() - quiet >= 60:
                break
        else:
            quiet = None
        time.sleep(2)
    indexed = (quiet or time.perf_counter()) - start
    info = q.get_collection(name)
    log("qdrant_load", ds.name, collection=name, version=version(), quant=quant or "none", segments_asked=segments or "auto", fields="+".join(fields),
        **({"tenant": "is_tenant,m=0,payload_m=16"} if tenant else {}), **({"bulk": "indexing_off_during_upload"} if bulk else {}),
        hnsw=f"m={info.config.hnsw_config.m},ef_construct={info.config.hnsw_config.ef_construct}", points=info.points_count,
        indexed_vectors=info.indexed_vectors_count, segments=info.segments_count, load_s=f"{loaded:.1f}", ready_s=f"{indexed:.1f}",
        status=str(info.status.value), optimizer=str(info.optimizer_status).replace("\t", " ")[:200])


def optimizing(name):
    """Whether an optimization of the collection is running, from Qdrant's own telemetry endpoint (local;
    the server runs with --disable-telemetry, which stops only the reports it would send out)."""
    import urllib.request, json
    with urllib.request.urlopen(f"http://{HOST}:6333/telemetry?details_level=4", timeout=30) as r:
        t = json.load(r)["result"]
    for c in t["collections"]["collections"]:
        if c.get("id") == name:
            for sh in c.get("shards", []):
                for e in ((sh.get("local") or {}).get("optimizations") or {}).get("log", []):
                    if e.get("status") == "optimizing":
                        return True
    return False


def segments(name):
    """The collection's segments that hold points, from Qdrant's own telemetry endpoint: {id: (type, points)}."""
    import urllib.request, json
    with urllib.request.urlopen(f"http://{HOST}:6333/telemetry?details_level=6", timeout=30) as r:
        t = json.load(r)["result"]
    return {g["info"]["uuid"]: (g["info"]["segment_type"], g["info"]["num_points"])
            for c in t["collections"]["collections"] if c.get("id") == name
            for sh in c.get("shards", []) for g in (sh.get("local") or {}).get("segments", []) if g["info"]["num_points"]}


def settle(name, storage):
    """After a load and before the server stops: wait until the files hold only the segments the server has, and note
    them. A server stopped before that loads the replaced segments again when it starts, each point twice, and then
    scans the ones with no graph (JOURNAL P158: the first run of qmode.sh, every query about 500 ms of CPU)."""
    import json, pathlib
    root, start = pathlib.Path(storage) / "collections" / name / "0" / "segments", time.perf_counter()
    while True:
        have = segments(name)
        disk = {p.name for p in root.iterdir() if p.is_dir() and (p / "segment.json").exists()}
        extra = disk - set(have)
        if set(have) <= disk and len(extra) <= 1:  # (one empty segment for new points)
            break
        if time.perf_counter() - start > 600:
            sys.exit(f"settle: after 10 minutes the files hold {sorted(disk)}, the server {have}")
        time.sleep(1)
    pathlib.Path(storage + ".segments").write_text(json.dumps(have, sort_keys=True))
    print(f"settle: {time.perf_counter() - start:.0f} s, segments {have}", flush=True)


def same(name, storage):
    """After a restart: the segments must be those settle() noted, and the collection's status green."""
    import json, pathlib
    want = json.loads(pathlib.Path(storage + ".segments").read_text())
    have, status = {k: list(v) for k, v in segments(name).items()}, str(connect().get_collection(name).status.value)
    if have != want or status != "green":
        sys.exit(f"same: the server started with other segments than the load left ({status}): {have}, not {want}")
    print(f"same: {len(have)} segment(s), {status}", flush=True)


FIELDS = ("m10000", "m1000", "m100", "m10")  # the payload: id % 10000 and so on, each indexed


def request(name, v, ef=None, exact=False, oversampling=None, keep=0, acorn=False, keyword=False):
    from qdrant_client import grpc as g
    quant = g.QuantizationSearchParams(rescore=True, oversampling=oversampling) if oversampling else None
    params = g.SearchParams(exact=exact, **({"hnsw_ef": ef} if ef else {}), **({"quantization": quant} if quant else {}),
                            **({"acorn": g.AcornSearchParams(enable=True)} if acorn else {}))
    match = g.Match(keyword=str(pgbench.residue(keep))) if keyword else g.Match(integer=pgbench.residue(keep))
    flt = g.Filter(must=[g.Condition(field=g.FieldCondition(key=f"m{keep}", match=match))]) if keep else None
    return g.QueryPoints(collection_name=name, query=g.Query(nearest=g.VectorInput(dense=g.DenseVector(data=v.tolist()))),
                         limit=10, params=params, with_payload=g.WithPayloadSelector(enable=False), **({"filter": flt} if flt else {}))


def client(wire, ready, go, out):
    """One channel of a throughput run, in its own process: the requests once, timed from `go`.
    The requests arrive serialized (protobuf classes do not pickle) and are parsed before the clock."""
    from qdrant_client import grpc as g
    reqs = [g.QueryPoints.FromString(b) for b in wire]
    qc = connect()  # held: the client closes its channel when it is collected
    stub = qc.grpc_points
    for r in reqs[:10]:
        stub.Query(r)
    ready.release()
    go.wait()
    c0 = time.process_time()
    start = time.perf_counter()
    for r in reqs:
        stub.Query(r)
    end = time.perf_counter()
    out.put((start, end, time.process_time() - c0))


def throughput(reqs, clients):
    ctx = multiprocessing.get_context("spawn")
    ready, go, out = ctx.Semaphore(0), ctx.Event(), ctx.Queue()
    wire = [r.SerializeToString() for r in reqs]
    procs = [ctx.Process(target=client, args=(wire, ready, go, out)) for _ in range(clients)]
    for p in procs:
        p.start()
    for _ in procs:
        ready.acquire()
    pid = server_pid()
    b0, s0 = pgbench.busy(), pgbench.proc_cpu(pid) if pid else None
    go.set()
    spans = [out.get(timeout=3600) for _ in procs]  # a client that failed must not hang the run
    b1, s1 = pgbench.busy(), pgbench.proc_cpu(pid) if pid else None
    for p in procs:
        p.join()
    wall = max(s[1] for s in spans) - min(s[0] for s in spans)
    pgbench.LAST_CPU.clear()
    pgbench.LAST_CPU.update(queries=clients * len(reqs), wall=wall, busy=b1 - b0, client=sum(s[2] for s in spans),
                            server=s1 - s0 if pid else None)
    return clients * len(reqs) / wall


def server_pid():
    """The Qdrant process's id, from the file lab/vec/qdrant.sh writes ($QDRANT_STORAGE.pid), or None."""
    try:
        with open(os.environ["QDRANT_STORAGE"] + ".pid") as f:
            return int(f.read().split()[0])
    except (KeyError, OSError, ValueError, IndexError):
        return None


def run(ds, name, nq, clients, keep):
    q = connect()
    info = q.get_collection(name)
    quant = info.config.quantization_config is not None
    schema = info.payload_schema.get(f"m{keep}") if keep else None
    keyword = schema is not None and str(getattr(schema.data_type, "value", schema.data_type)) == "keyword"
    if not keep and (info.config.hnsw_config.m or 0) == 0:
        sys.exit("a collection with no graph over all points (--tenant) runs only with --keep")
    stub = q.grpc_points
    Q = ds.queries[:nq]
    gt = pgbench.filtered_truth(ds, Q, keep, 10) if keep else ds.gt
    settings = [(f"hnsw_ef={ef}", dict(ef=ef)) for ef in EFS]
    if quant:
        settings += [(f"hnsw_ef={ef},oversampling={o}", dict(ef=ef, oversampling=o)) for ef in (64, 128, 256, 512) for o in (1.0, 2.0)]
    if keep:
        settings += [(f"hnsw_ef={ef},acorn", dict(ef=ef, acorn=True)) for ef in (64, 128, 256)]
    settings += [("exact", dict(exact=True))]
    ver = version()
    for label, kw in settings:
        slow = kw.get("exact") and not keep
        n = min(nq, 20) if slow else nq
        reqs = [request(name, Q[i], keep=keep, keyword=keyword, **kw) for i in range(n)]
        passes = []
        for timed in ([True] if slow else [False, True, True, True]):
            ids, ms, srv = [], np.empty(n), np.empty(n)
            for i, r in enumerate(reqs):
                t = time.perf_counter()
                resp = stub.Query(r)
                ms[i] = (time.perf_counter() - t) * 1e3
                srv[i] = resp.time * 1e3
                ids.append([p.id.num for p in resp.result])
            if timed:
                passes.append((ms, srv))
        passes.sort(key=lambda p: np.median(p[0]))
        ms, srv = passes[len(passes) // 2]
        log("qdrant_run", ds.name, collection=name, version=ver, setting=label, keep_one_in=keep or 1, k=10,
            recall=f"{recall(ids, gt[:n], 10):.4f}", ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}",
            ms_p95=f"{np.quantile(ms, .95):.3f}", srv_ms_median=f"{np.median(srv):.3f}",
            pass_medians="/".join(f"{np.median(p[0]):.2f}" for p in passes), nq=n)
        if clients > 1 and not kw.get("exact"):
            qps = throughput(reqs, clients)
            log("qdrant_clients", ds.name, collection=name, version=ver, setting=label, keep_one_in=keep or 1, clients=clients, qps=f"{qps:.0f}",
                **pgbench.cpu_fields())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load", "run", "settle", "same"])
    ap.add_argument("dataset")
    ap.add_argument("--collection")
    ap.add_argument("--quant", choices=["int8"])
    ap.add_argument("--nq", type=int, default=500)
    ap.add_argument("--clients", type=int, default=0)
    ap.add_argument("--keep", type=int, default=0)
    ap.add_argument("--segments", type=int, default=0)
    ap.add_argument("--fields", help="payload fields to load and index, e.g. m100,m10 (default: all four)")
    ap.add_argument("--tenant", action="store_true", help="with one field: a keyword tenant index, a graph per tenant (payload_m 16, m 0)")
    ap.add_argument("--bulk", action="store_true", help="no indexing during the upload, then index once (less memory at the peak)")
    ap.add_argument("--m", type=int, default=0, help="the graph's m (Qdrant's default 16)")
    ap.add_argument("--ef-construct", type=int, default=0, help="the graph's ef_construct (Qdrant's default 100)")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    if ds.meta.get("metric", "cos") != "cos":
        sys.exit("qdrantbench.py runs the cosine datasets")
    name = a.collection or ds.name.replace("-", "_") + ("_int8" if a.quant else "")
    if a.what == "load":
        fields = tuple(a.fields.split(",")) if a.fields else None
        if fields and not set(fields) <= set(FIELDS):
            sys.exit(f"--fields: each of {FIELDS}")
        if a.tenant and (not fields or len(fields) != 1):
            sys.exit("--tenant takes one field (--fields m100)")
        load(ds, name, a.quant, a.segments, fields, a.tenant, a.bulk, a.m, a.ef_construct)
    elif a.what in ("settle", "same"):
        (settle if a.what == "settle" else same)(name, os.environ["QDRANT_STORAGE"])
    else:
        run(ds, name, a.nq, a.clients, a.keep)


if __name__ == "__main__":
    main()
