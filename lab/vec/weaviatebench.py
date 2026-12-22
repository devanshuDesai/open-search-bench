"""Weaviate on the same rows and queries as pgbench.py and qdrantbench.py: load time, latency and recall, throughput,
a filter.

Weaviate runs as its own server (lab/vec/weaviate.sh starts the release binary with telemetry off and no modules).
Weaviate binds its gRPC port and a cluster port on every interface, so the server and this script run together in a
network namespace with only loopback (lab/vec/loonly.sh). The load goes through the official client (weaviate-client, its gRPC batch). The queries go to the server's
gRPC stub (weaviate.v1.Weaviate/Search) with each request message built before the clock starts, so the client adds as
little as it can, as qdrantbench.py does; both include the round trip on loopback. Weaviate also reports the time it
spent on each query (`took` in its reply), logged as srv_ms_median.

  python -I lab/vec/weaviatebench.py load cohere-1m [--collection C] [--quant default|none|rq8|pq|bq]
  python -I lab/vec/weaviatebench.py run cohere-1m [--collection C] [--nq 500] [--clients 8] [--keep 100]
  python -I lab/vec/weaviatebench.py acorn cohere-1m --keep 100|10 [--nq 200]   (ACORN query by query: see acorn())

load: a collection with cosine distance, vectors given by the client (no vectorizer), and Weaviate's defaults for the
HNSW graph (maxConnections 32, efConstruction 128) and for compression (--quant default: the server's own choice for a
new collection; logged from the collection's config). --quant none asks for no compression; rq8 for 8-bit rotational
quantization. Each object has the properties rid (the row's id), m100 and m10 (id % 100 and id % 10, as pgbench.py's
filter columns), each filterable. The object's UUID is the row id (UUID(int=id)). Logged: the seconds to send every
object, and to every shard's vector queue empty with its index ready.

run: for each setting, the query set once untimed and three timed passes; the row logged is the middle pass, as
pgbench.py logs. Settings: ef 16 to 1024, set on the collection (a schema update, read back; 1.41.3 ignored
vector_index_params sent with each query); with --keep N, the filter
m{N} = pgbench.residue(N), scored against the exact nearest of the rows that pass (pgbench.filtered_truth), with the
server's default filter strategy and with ACORN, sweeping and PathSeer named. With --clients C, each setting runs again from C
processes at once, each with its own channel; the row also gives the Weaviate process's CPU per query (srv_cpu_ms) and
the clients', as qdrantbench.py does.
"""
import argparse, json, multiprocessing, os, sys, time, urllib.request, uuid

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import Dataset, log, recall

HOST, HTTP, GRPC = "127.0.0.1", 8080, 50051
EFS = [16, 32, 64, 128, 256, 512, 1024]


def pb():
    """The client's generated protobuf modules for the newest server API it ships (search_get, base, base_search,
    weaviate_grpc)."""
    import importlib, pkgutil
    import weaviate.proto.v1 as root
    newest = max((m.name for m in pkgutil.iter_modules(root.__path__) if m.name.startswith("v") and m.name[1:].isdigit()),
                 key=lambda n: int(n[1:]))
    base = f"weaviate.proto.v1.{newest}.v1"
    return tuple(importlib.import_module(f"{base}.{n}") for n in ("search_get_pb2", "base_pb2", "base_search_pb2", "weaviate_pb2_grpc"))


def http(path, method="GET", body=None):
    req = urllib.request.Request(f"http://{HOST}:{HTTP}{path}", method=method,
                                 data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def version():
    return http("/v1/meta").get("version", "?")


def connect():
    import weaviate
    return weaviate.connect_to_local(host=HOST, port=HTTP, grpc_port=GRPC)


def stub():
    import grpc
    _, _, _, wg = pb()
    ch = grpc.insecure_channel(f"{HOST}:{GRPC}", options=[("grpc.max_receive_message_length", 64 << 20)])
    return ch, wg.WeaviateStub(ch)


def queues(name):
    """(objects as the nodes endpoint last counted them, vector queue length summed over shards, every shard's vector
    indexing status READY)"""
    nodes = http(f"/v1/nodes?output=verbose&collection={name}")["nodes"]
    objs = qlen = 0
    ready = True
    for n in nodes:
        for s in n.get("shards") or []:
            if s.get("class") != name:
                continue
            objs += s.get("objectCount", 0)
            qlen += s.get("vectorQueueLength", 0)
            ready &= s.get("vectorIndexingStatus", "READY") == "READY"
    return objs, qlen, ready


def load(ds, name, quant):
    import weaviate.classes.config as wc
    client = connect()
    try:
        if client.collections.exists(name):
            sys.exit(f"collection {name} exists; delete it first")
        q = {"default": None, "none": wc.Configure.VectorIndex.Quantizer.none(), "rq8": wc.Configure.VectorIndex.Quantizer.rq(bits=8),
             "pq": wc.Configure.VectorIndex.Quantizer.pq(), "bq": wc.Configure.VectorIndex.Quantizer.bq()}[quant]
        hnsw = wc.Configure.VectorIndex.hnsw(distance_metric=wc.VectorDistances.COSINE, quantizer=q)
        props = [wc.Property(name=p, data_type=wc.DataType.INT, index_filterable=True, index_range_filters=False) for p in ("rid", "m100", "m10")]
        client.collections.create(name, vector_config=wc.Configure.Vectors.self_provided(vector_index_config=hnsw), properties=props)
        if quant == "none":  # (Quantizer.none() sends skipDefaultQuantization; check that the server kept no compression)
            cfg = http(f"/v1/schema/{name}")
            vic = cfg.get("vectorConfig", {}).get("default", {}).get("vectorIndexConfig") or cfg.get("vectorIndexConfig") or {}
            on = [k for k in ("pq", "bq", "sq", "rq") if (vic.get(k) or {}).get("enabled")]
            if on:
                sys.exit(f"the server compresses this collection ({on}) though none was asked; see its config: {json.dumps(vic)[:400]}")
        col = client.collections.get(name)
        start = time.perf_counter()
        with col.batch.fixed_size(batch_size=1000, concurrent_requests=2) as batch:
            for lo in range(0, ds.n, 10_000):
                block = np.asarray(ds.base[lo:min(lo + 10_000, ds.n)], dtype=np.float32)
                for j, v in enumerate(block):
                    i = lo + j
                    batch.add_object(properties={"rid": i, "m100": i % 100, "m10": i % 10}, vector=v.tolist(), uuid=uuid.UUID(int=i))
                if batch.number_errors:
                    sys.exit(f"batch errors: {batch.number_errors}")
        failed = col.batch.failed_objects
        if failed:
            sys.exit(f"{len(failed)} objects failed, first: {failed[0].message}")
        loaded = time.perf_counter() - start
        while True:  # (the nodes endpoint's object count lags; count with an aggregate)
            objs = col.aggregate.over_all(total_count=True).total_count
            _, qlen, ready = queues(name)
            if objs >= ds.n and qlen == 0 and ready:
                break
            time.sleep(2)
        indexed = time.perf_counter() - start
        cfg = http(f"/v1/schema/{name}")
        vic = cfg.get("vectorConfig", {}).get("default", {}).get("vectorIndexConfig") or cfg.get("vectorIndexConfig") or {}
        comp = [k for k in ("pq", "bq", "sq", "rq") if (vic.get(k) or {}).get("enabled")]
        log("weaviate_load", ds.name, collection=name, version=version(), quant_asked=quant, compression="+".join(comp) or "none",
            max_connections=vic.get("maxConnections"), ef_construction=vic.get("efConstruction"), ef_default=vic.get("ef"),
            filter_strategy=vic.get("filterStrategy"), objects=objs, load_s=f"{loaded:.1f}", ready_s=f"{indexed:.1f}",
            config=json.dumps({k: vic[k] for k in comp}, separators=(",", ":"))[:300] or "-")
    finally:
        client.close()


def request(name, v, ef=None, keep=0, strategy=None):
    sg, bb, bs, _ = pb()
    params = {}
    if ef or strategy:
        vip = sg.VectorIndexParams()
        if ef:
            vip.ef = ef
        if strategy:
            vip.filter_strategy = vip.DESCRIPTOR.fields_by_name["filter_strategy"].enum_type.values_by_name[strategy].number
        params["vector_index_params"] = vip
    flt = bb.Filters(operator=bb.Filters.OPERATOR_EQUAL, target=bb.FilterTarget(property=f"m{keep}"), value_int=pgbench.residue(keep)) if keep else None
    return sg.SearchRequest(collection=name, limit=10, uses_123_api=True, uses_125_api=True, uses_127_api=True,
                            near_vector=bs.NearVector(vector_bytes=np.asarray(v, dtype="<f4").tobytes()),
                            metadata=sg.MetadataRequest(uuid=True), properties=sg.PropertiesRequest(non_ref_properties=[]),
                            **({"filters": flt} if flt else {}), **params)


def ids_of(reply):
    return [uuid.UUID(r.metadata.id).int for r in reply.results]


def client(wire, ready, go, out):
    """One channel of a throughput run, in its own process: the requests once, timed from `go`."""
    sg, _, _, _ = pb()
    reqs = [sg.SearchRequest.FromString(b) for b in wire]
    ch, st = stub()
    for r in reqs[:10]:
        st.Search(r)
    ready.release()
    go.wait()
    c0 = time.process_time()
    start = time.perf_counter()
    for r in reqs:
        st.Search(r)
    end = time.perf_counter()
    out.put((start, end, time.process_time() - c0))
    ch.close()


def server_pid():
    try:
        with open(os.environ["WEAVIATE_DATA"] + ".pid") as f:
            return int(f.read().split()[0])
    except (KeyError, OSError, ValueError, IndexError):
        return None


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
    spans = [out.get(timeout=3600) for _ in procs]
    b1, s1 = pgbench.busy(), pgbench.proc_cpu(pid) if pid else None
    for p in procs:
        p.join()
    wall = max(s[1] for s in spans) - min(s[0] for s in spans)
    pgbench.LAST_CPU.clear()
    pgbench.LAST_CPU.update(queries=clients * len(reqs), wall=wall, busy=b1 - b0, client=sum(s[2] for s in spans),
                            server=s1 - s0 if pid else None)
    return clients * len(reqs) / wall


def configure(name, ef=None, strategy=None, cutoff=None):
    """Set the collection's search settings (ef, filter strategy, flat-search cutoff) with a schema update, and read
    them back: Weaviate 1.41.3 took no notice of vector_index_params sent with each query (a first run's recall was the
    same at every ef), so each setting is the collection's own."""
    import weaviate.classes.config as wc
    client = connect()
    try:
        kw = {}
        if ef is not None:
            kw["ef"] = ef
        if strategy:
            kw["filter_strategy"] = getattr(wc.VectorFilterStrategy, strategy)
        if cutoff is not None:
            kw["flat_search_cutoff"] = cutoff
        client.collections.get(name).config.update(
            vector_config=wc.Reconfigure.Vectors.update(name="default", vector_index_config=wc.Reconfigure.VectorIndex.hnsw(**kw)))
    finally:
        client.close()
    for _ in range(50):
        cfg = http(f"/v1/schema/{name}")
        vic = cfg.get("vectorConfig", {}).get("default", {}).get("vectorIndexConfig") or cfg.get("vectorIndexConfig") or {}
        if (ef is None or vic.get("ef") == ef) and (cutoff is None or vic.get("flatSearchCutoff") == cutoff) and \
                (not strategy or str(vic.get("filterStrategy", "")).lower() == strategy.lower()):
            return vic
        time.sleep(0.2)
    sys.exit(f"the collection did not take ef={ef} strategy={strategy} cutoff={cutoff}: {json.dumps(vic)[:300]}")


def run(ds, name, nq, clients, keep):
    ch, st = stub()
    Q = ds.queries[:nq]
    gt = pgbench.filtered_truth(ds, Q, keep, 10) if keep else ds.gt
    settings = [(f"ef={ef}", dict(ef=ef)) for ef in EFS]
    if keep:
        # The default first (flat-search cutoff 40,000: a filter that keeps fewer objects is searched by brute force),
        # then the graph under the filter (cutoff 1,000), with each strategy.
        settings = [("default,flat_cutoff=40000", dict(ef=-1, cutoff=40000, strategy="ACORN"))]
        settings += [(f"ef={ef},{s.lower()},flat_cutoff=1000", dict(ef=ef, strategy=s, cutoff=1000)) for s in ("ACORN", "SWEEPING", "PATHSEER")
                     for ef in (32, 64, 128, 256, 512)]
    ver = version()
    for label, kw in settings:
        vic = configure(name, **kw)
        reqs = [request(name, Q[i], keep=keep) for i in range(nq)]
        passes = []
        for timed in (False, True, True, True):
            ids, ms, srv = [], np.empty(nq), np.empty(nq)
            for i, r in enumerate(reqs):
                t = time.perf_counter()
                resp = st.Search(r)
                ms[i] = (time.perf_counter() - t) * 1e3
                srv[i] = resp.took * 1e3
                ids.append(ids_of(resp))
            if timed:
                passes.append((ms, srv, ids))
        passes.sort(key=lambda p: np.median(p[0]))
        ms, srv, ids = passes[len(passes) // 2]
        log("weaviate_run", ds.name, collection=name, version=ver, setting=label, ef_config=vic.get("ef"), strategy_config=vic.get("filterStrategy"),
            flat_cutoff_config=vic.get("flatSearchCutoff"), keep_one_in=keep or 1, k=10,
            recall=f"{recall(ids, gt[:nq], 10):.4f}", ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}",
            ms_p95=f"{np.quantile(ms, .95):.3f}", srv_ms_median=f"{np.median(srv):.3f}",
            pass_medians="/".join(f"{np.median(p[0]):.2f}" for p in passes), nq=nq)
        if clients > 1:
            qps = throughput(reqs, clients)
            log("weaviate_clients", ds.name, collection=name, version=ver, setting=label, keep_one_in=keep or 1, clients=clients,
                qps=f"{qps:.0f}", **pgbench.cpu_fields())
    configure(name, ef=-1, strategy="ACORN", cutoff=40000)  # (the defaults again)
    ch.close()


def acorn(ds, name, nq, keep):
    """Why ACORN found 0.47 to 0.75 under 1 in 100 (JOURNAL P103, P112): each setting once over nq queries, after 20
    warm ones, and per query the share of the true 10 found and the rows returned. Settings: a flat search (the
    truth's check: a cutoff of twice the objects that pass, so Weaviate searches them all), then the three filter
    strategies (ACORN, sweeping, PathSeer) at ef 32, 64, 512 and 2,048, their order turned at each ef, so each is
    compared with the others at the same ef; then ACORN at ef 20,000 (at 1 in 100, twice the 10,000 objects that pass:
    the result heap never fills, so the search walks every allowed node it can reach, and a recall well below 1 means
    allowed nodes it cannot reach, not too small an ef; at 1 in 10, 100,000 pass, so this reading does not hold).
    Cutoff 1,000 for the graph settings, as run() uses. A setting stops after 600 s (q_done logged)."""
    ch, st = stub()
    Q = ds.queries[:nq]
    gt = pgbench.filtered_truth(ds, Q, keep, 10)
    ver = version()
    passing = ds.n // keep
    strategies = ["ACORN", "SWEEPING", "PATHSEER"]
    settings = [(f"flat,flat_cutoff={2 * passing}", dict(ef=-1, cutoff=2 * passing, strategy="ACORN"))]
    for i, ef in enumerate((32, 64, 512, 2048)):
        for s in strategies[i % 3:] + strategies[:i % 3]:
            settings.append((f"ef={ef},{s.lower()},flat_cutoff=1000", dict(ef=ef, strategy=s, cutoff=1000)))
    settings.append(("ef=20000,acorn,flat_cutoff=1000", dict(ef=20000, strategy="ACORN", cutoff=1000)))
    for label, kw in settings:
        try:
            vic = configure(name, **kw)
        except SystemExit as e:
            log("weaviate_acorn", ds.name, collection=name, version=ver, setting=label, keep_one_in=keep, status="refused", detail=str(e)[:200])
            continue
        reqs = [request(name, Q[i], keep=keep) for i in range(nq)]
        for r in reqs[:20]:
            st.Search(r)
        per, got, ms = np.empty(nq), np.empty(nq), np.empty(nq)
        start, done = time.perf_counter(), nq
        for i, r in enumerate(reqs):
            if time.perf_counter() - start > 600:
                done = i
                break
            t = time.perf_counter()
            resp = st.Search(r)
            ms[i] = (time.perf_counter() - t) * 1e3
            ids = ids_of(resp)
            got[i] = len(ids)
            per[i] = len(set(ids[:10]) & set(gt[i].tolist())) / 10
        per, got, ms = per[:done], got[:done], ms[:done]
        log("weaviate_acorn", ds.name, collection=name, version=ver, setting=label, ef_config=vic.get("ef"),
            strategy_config=vic.get("filterStrategy"), flat_cutoff_config=vic.get("flatSearchCutoff"), keep_one_in=keep, nq=nq, q_done=done,
            recall=f"{per.mean():.4f}", q_all10=f"{(per == 1).mean():.3f}", q_half_or_less=f"{(per <= 0.5).mean():.3f}",
            q_none=f"{(per == 0).mean():.3f}", recall_p10=f"{np.quantile(per, .1):.2f}", returned_mean=f"{got.mean():.2f}",
            q_short=f"{(got < 10).mean():.3f}", ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", status="ok")
        print(label, f"recall {per.mean():.4f}, all 10 {(per == 1).mean():.3f}, <=5 {(per <= 0.5).mean():.3f}, none {(per == 0).mean():.3f}, "
              f"returned {got.mean():.2f}, {np.median(ms):.2f} ms", flush=True)
    configure(name, ef=-1, strategy="ACORN", cutoff=40000)  # (the defaults again)
    ch.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load", "run", "acorn"])
    ap.add_argument("dataset")
    ap.add_argument("--collection")
    ap.add_argument("--quant", choices=["default", "none", "rq8", "pq", "bq"], default="default")
    ap.add_argument("--nq", type=int, default=500)
    ap.add_argument("--clients", type=int, default=0)
    ap.add_argument("--keep", type=int, default=0, choices=[0, 10, 100])
    ap.add_argument("--limit", type=int, default=0, help="load only the first N rows (a smoke test; recall is then not meaningful)")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    if ds.meta.get("metric", "cos") != "cos":
        sys.exit("weaviatebench.py runs the cosine datasets")
    if a.limit:
        ds.n = a.limit
    name = a.collection or "".join(p.capitalize() for p in ds.name.split("-")) + ("" if a.quant == "default" else a.quant.capitalize())
    if a.what == "load":
        load(ds, name, a.quant)
    elif a.what == "acorn":
        if not a.keep:
            sys.exit("acorn needs --keep 10 or 100")
        acorn(ds, name, a.nq, a.keep)
    else:
        run(ds, name, a.nq, a.clients, a.keep)


if __name__ == "__main__":
    main()
