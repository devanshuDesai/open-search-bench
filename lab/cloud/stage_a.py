"""Stage a: speed at equal recall, from the load generator, on one database host. Run it on the load generator:

  stage_a.py prep                 the data sets of A_RUNS (or of --runs), once, before the hosts
  stage_a.py run HOST             pgx or pga (both can run at the same time); a rerun skips what has a result line

For each data set and memory mode of A_RUNS: load, build every engine's index, tune each engine for each target on the
tuning half of the queries, then ROUNDS rounds over the engines (forward, backward, forward), each with the server started
again and only that engine's index in use: one client; a sweep of clients (round 1) whose best is the engine's capacity;
the capacity's client count again (later rounds); an open loop at each fraction of the capacity of round 1.
Recall in every line is measured on the reporting half, by the same queries that are timed.
"""
import argparse, json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np

import lab
from lab import CFG, CRITERIA, DATA, HERE, K, Host, Peak, Results, connect, loadgen, say

R = Results("a")
MARGIN = CRITERIA["tuning"]["margin_se"]


def engines(meta):
    """name -> (server, index SQL after USING, settings of the build, families of search settings). A family is (its name, the integer
    setting that is tuned, least, most, other settings); the family that answers one client fastest at the target is taken."""
    ops, n = lab.OPS[meta["metric"]][0], meta["rows"]
    lists = round(4 * n ** 0.5)  # what pgvector, VectorChord and pg_calipers advise at millions of rows, or close to it
    hv, two = f"halfvec_{ops}_ops", f"[{max(8, lists // 64)}, {lists}]" if n >= 50_000_000 else f"[{lists}]"

    def hnsw(m, ef):
        return f"hnsw (embedding {hv}) WITH (m = {m}, ef_construction = {ef})", [], [("ef", "hnsw.ef_search", 10, 1000, [])]
    probes = [("probes", "calipers.probes", 1, 1 << 15, []), ("probes,tail=1", "calipers.probes", 1, 1 << 15, ["SET calipers.tail = 1"])]
    return {
        "calipers": ("main", f"calipers (embedding {hv})", [], probes),
        "calipers_sqrt": ("main", f"calipers (embedding {hv}) WITH (lists = {lists})", [], probes),
        "hnsw_16_64": ("main", *hnsw(16, 64)),
        "hnsw_16_200": ("main", *hnsw(16, 200)),
        "hnsw_32_400": ("main", *hnsw(32, 400)),
        "hnsw1_16_200": ("v1", *hnsw(16, 200)),
        "vchord": ("main", f"vchordrq (embedding {hv}) WITH (options = $$\nresidual_quantization = {'true' if ops == 'l2' or ops == 'cosine' else 'false'}\n[build.internal]\nlists = {two}\n"
                   f"spherical_centroids = {'true' if ops == 'cosine' else 'false'}\nbuild_threads = {{cpus}}\n$$)", [],
                   [(f"eps={e}", "vchordrq.probes", 1, lists, [f"SET vchordrq.epsilon = {e}"]) for e in (1.0, 1.9)]),
        "prism": ("main", f"prism (embedding vec16_{ops}_ops)", [], [("nprobe", "prism.nprobe", 1, lists, [])]),
        "qdrant": ("qdrant", None, [], [(f"rescore,x{o}", None, 10, 4096, o) for o in (1.0, 2.0, 4.0)]),
    }


class Bench:
    def __init__(self, host, ds):
        self.h, self.ds, self.meta = Host(host), ds, json.loads((DATA / ds / "meta.json").read_text())
        self.e, self.key = engines(self.meta), dict(host=host, dataset=ds)
        self.op, self.up = lab.OPS[self.meta["metric"]][1], None

    def port(self, unit):
        return lab.PORT_V1 if unit == "v1" else lab.PORT_MAIN

    def dsn(self, unit):
        return self.h.dsn(self.port(unit))

    def serve(self, unit, mode="full", again=False):
        if again or self.up != (unit, mode):
            self.up = None
            self.h.node("serve", unit, mode)
            self.up = (unit, mode)

    # ------------------------------------------------------------ data and indexes
    def ensure(self, names):
        units = [u for u in ("main", "v1", "qdrant") if any(self.e[n][0] == u for n in names)]
        for unit in units:
            mine = [n for n in names if self.e[n][0] == unit]
            if all(R.done("build", engine=n, **self.key) for n in mine):
                continue
            self.serve(unit)
            if unit == "qdrant":
                self.qdrant_load()
                continue
            with connect(self.dsn(unit)) as c:
                for x in ["vector", "pg_prewarm"] + (["pg_calipers", "vchord", "pg_vectorsearch"] if unit == "main" else []):
                    if x in ("vector", "pg_prewarm", "pg_calipers") or any(n in mine for n in {"vchord": ("vchord",), "pg_vectorsearch": ("prism",)}[x]):
                        c.execute(f"CREATE EXTENSION IF NOT EXISTS {x} CASCADE")
                got = dict(c.execute("SELECT extname, extversion FROM pg_extension").fetchall())
                # (the file the server has mapped: v1 must run 1.0.0's library, not the one beside it)
                c.execute("LOAD 'vector'")
                lib = self.h.sh(f"awk '/vector.so/{{print $6; exit}}' /proc/{c.info.backend_pid}/maps").strip()
                R.emit("versions", unit=unit, extensions=got, vector_library=lib, **self.key, **json.loads(self.h.node("versions")))
            cpus = self.h.stats(unit)["cpus"]
            t = lab.load_table(self.dsn(unit), self.ds, self.ds, workers=max(1, cpus - 1))
            if t:
                R.emit("load", unit=unit, **self.key, **t)
            if unit == "main" and not R.done("truth", **self.key):
                R.emit("truth", **self.key, **lab.check_truth(self.dsn(unit), self.ds, self.ds, workers=cpus // 2))
            for n in mine:
                self.build(n, unit, cpus)

    def build(self, name, unit, cpus):
        if R.done("build", engine=name, **self.key):
            return
        ix, using = f"{self.ds}_{name}", self.e[name][1].replace("{cpus}", str(cpus))
        with connect(self.dsn(unit)) as c:
            notes = []
            c.add_notice_handler(lambda d: notes.append(d.message_primary))
            c.execute(f"DROP INDEX IF EXISTS {ix}")
            c.execute("CHECKPOINT")
            c.execute(f"SET statement_timeout = '{CFG['A_BUILD_HOURS']}h'")
            cache = lambda: int(self.h.sh(f"du -sb {lab.NVME}/pg/{unit}/pg_calipers 2>/dev/null | cut -f1").strip() or 0)
            before, t, err = cache(), time.time(), None
            with Peak(self.h, unit) as p:
                try:
                    c.execute(f"CREATE INDEX {ix} ON {self.ds} USING {using}")
                    seconds = time.time() - t
                    c.execute("CHECKPOINT")  # (so that what the build left in memory counts as written)
                except Exception as e:
                    seconds, err = time.time() - t, str(e).splitlines()[0]
            size = 0 if err else c.execute("SELECT pg_relation_size(%s)", (ix,)).fetchone()[0]
        R.emit("build", engine=name, **self.key, using=using, seconds=round(seconds, 1), index_mb=round((size + cache() - before) / 2**20, 1), pages_mb=round(size / 2**20, 1),
               peak_mb=round(p.mb), written_mb=round(p.written / 2**20), cpu_s=round(p.cpu_s), notices=notes[:5], **({"error": err} if err else {}))

    def qdrant_client(self):
        from qdrant_client import QdrantClient
        return QdrantClient(host=self.h.addr, grpc_port=lab.GRPC, port=int(lab.os.environ.get("QDRANT_HTTP", 6333)), prefer_grpc=True, timeout=600)

    def qdrant_ready(self, q, timeout):
        """Turns indexing on and waits until every point is in a segment with a graph, once, and that has held for some seconds; returns
        those seconds, or None. (The collection's status alone is not enough: Qdrant was green, with every vector counted as indexed,
        while segments without a graph that it had merged still answered; and after a restart it waits, grey, for an update.)"""
        import urllib.request
        from qdrant_client import models as m
        t0, since, hold, poke = time.time(), None, 3 if lab.LOCAL else 20, 0
        url = f"http://{self.h.addr}:{lab.os.environ.get('QDRANT_HTTP', 6333)}/telemetry?details_level=6"
        while time.time() - t0 < timeout:
            if time.time() - poke > 60:
                poke = time.time()
                q.update_collection(self.ds, optimizers_config=m.OptimizersConfigDiff(indexing_threshold=10_000))
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=60) as r:
                c = next(c for c in json.load(r)["result"]["collections"]["collections"] if c["id"] == self.ds)
            seg = [s["info"] for sh in c["shards"] for s in sh["local"]["segments"]]
            n, graph = sum(s["num_vectors"] for s in seg), sum(s["num_vectors"] for s in seg if s["segment_type"] == "indexed")
            if n == self.meta["rows"] and graph >= 0.99 * n and str(q.get_collection(self.ds).status.value) == "green":
                since = since or time.time()
                if time.time() - since >= hold:
                    return time.time() - since
            else:
                since = None
            time.sleep(1)
        return None

    def qdrant_load(self):
        if R.done("build", engine="qdrant", **self.key):
            return
        from qdrant_client import models as m
        q, n, dim = self.qdrant_client(), self.meta["rows"], self.meta["dim"]
        q.delete_collection(self.ds)
        # the same 16-bit values as the halfvec column; int8 codes in memory; Qdrant's documented settings for throughput (few large segments)
        q.create_collection(self.ds, vectors_config=m.VectorParams(size=dim, distance=m.Distance.COSINE if self.meta["metric"] == "cosine" else m.Distance.EUCLID, datatype=m.Datatype.FLOAT16),
                            hnsw_config=m.HnswConfigDiff(m=32, ef_construct=256), quantization_config=m.ScalarQuantization(scalar=m.ScalarQuantizationConfig(type=m.ScalarType.INT8, quantile=0.99, always_ram=True)),
                            optimizers_config=m.OptimizersConfigDiff(default_segment_number=2, max_segment_size=5_000_000, indexing_threshold=0))
        base = np.memmap(DATA / self.ds / "base.f16", np.float16, "r", shape=(n, dim))
        ids = np.fromfile(DATA / self.ds / "ids.i32", np.int32)
        t = time.time()
        with Peak(self.h, "qdrant") as p:
            for s in range(0, n, 100_000):
                e = min(n, s + 100_000)
                q.upload_collection(self.ds, vectors=np.asarray(base[s:e]).astype(np.float32), ids=ids[s:e].tolist(), batch_size=1000, parallel=4, wait=True)
            loaded = time.time() - t
            ready = self.qdrant_ready(q, float(CFG["A_BUILD_HOURS"]) * 3600)
            seconds = time.time() - t - (ready or 0)
        i = q.get_collection(self.ds)
        size = int(self.h.sh(f"du -sb {lab.NVME}/qdrant/collections/{self.ds} | cut -f1"))
        R.emit("build", engine="qdrant", **self.key, using="m=32 ef_construct=256 int8 float16", seconds=round(seconds, 1), load_s=round(loaded, 1), index_mb=size >> 20,
               pages_mb=0, peak_mb=round(p.mb), written_mb=round(p.written / 2**20), cpu_s=round(p.cpu_s), indexed=i.indexed_vectors_count, segments=i.segments_count,
               **({} if ready else {"error": "not ready in time"}))

    # ------------------------------------------------------------ searches
    def only(self, name, mode, again=False):
        """The engine's server up, its index the only one the planner sees, table and index read into memory."""
        unit = self.e[name][0]
        self.serve(unit, mode, again)
        if unit == "qdrant":
            if not self.qdrant_ready(self.qdrant_client(), 1800):
                raise RuntimeError("Qdrant did not become ready after its start")
            return
        ix = f"{self.ds}_{name}"
        with connect(self.dsn(unit)) as c:
            c.execute("UPDATE pg_index SET indisvalid = (indexrelid = %s::regclass) WHERE indrelid = %s::regclass", (ix, self.ds))
            c.execute("SELECT pg_prewarm(%s)", (self.ds,))
            c.execute("SELECT calipers_prewarm(%s::regclass)" if name.startswith("calipers") else "SELECT pg_prewarm(%s::regclass)", (ix,))
            q = lab.halfvec(np.fromfile(DATA / self.ds / "report.f32", np.float32, self.meta["dim"]))
            c.execute({"calipers": "SET calipers.probes = 16", "vchord": "SET vchordrq.probes = '16'"}.get(name.split("_")[0], "SELECT 1"))
            plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id FROM {self.ds} ORDER BY embedding {self.op} '{q}'::halfvec({self.meta['dim']}) LIMIT 10").fetchall())
            if f"using {ix} " not in plan:
                raise RuntimeError(f"{ix} is not in the plan:\n{plan}")

    def args(self, name, fam, x, half="report", extra_sets=()):
        """loadgen's arguments for an engine at a setting, over one half of the queries."""
        a = ["-q", DATA / self.ds / f"{half}.f32", "-D", self.meta["dim"], "-T", DATA / self.ds / f"{half}.truth", "-K", K]
        unit, _, _, fams = self.e[name]
        if unit == "qdrant":
            return a + ["--qdrant", f"{self.h.addr}:{lab.GRPC}", "--collection", self.ds, "--limit", 10, "--ef", x, "--oversampling", next(f[4] for f in fams if f[0] == fam)]
        a += ["-d", self.dsn(unit), "-s", f"1:10:SELECT id FROM {self.ds} ORDER BY embedding {self.op} $1 LIMIT 10"]
        sets = list(extra_sets)
        if fam:
            _, guc, _, _, other = next(f for f in fams if f[0] == fam)
            sets += [f"SET {guc} = '{x}'", *other]
        return a + [v for s in sets for v in ("-S", s)]

    def most(self, name, fam):
        _, guc, lo, hi, _ = next(f for f in self.e[name][3] if f[0] == fam)
        if guc:
            with connect(self.dsn(self.e[name][0])) as c:
                c.execute("LOAD '%s'" % {"hnsw": "vector", "vchordrq": "vchord", "prism": "pg_vectorsearch", "calipers": "pg_calipers"}[guc.split(".")[0]])  # (its settings are known once it is loaded)
                r = c.execute("SELECT max_val FROM pg_settings WHERE name = %s AND vartype = 'integer'", (guc,)).fetchone()
                hi = min(hi, int(r[0])) if r and r[0] else hi
        return lo, hi

    def tune(self, name, target, threads):
        if (r := R.done("tuned", engine=name, target=target, **self.key)):
            return r
        best = None
        for fam, *_ in self.e[name][3]:
            lo, hi = self.most(name, fam)
            x, line = lab.tune(lambda v: loadgen([*self.args(name, fam, v, "tune"), "--once", "-n", threads]), lo, hi, target, MARGIN)
            if x is None:
                R.emit("tune_miss", engine=name, target=target, family=fam, recall=line["recall"], **self.key)
                best = best or dict(setting=None, recall=line["recall"])
                continue
            ms = loadgen([*self.args(name, fam, x, "tune"), "-n", 1, "-t", 5, "-w", 1])["mean_ms"]
            if not best or best["setting"] is None or ms < best["one_ms"]:
                best = dict(family=fam, setting=x, recall=line["recall"], recall_se=line["recall_se"], one_ms=ms)
        return R.emit("tuned", engine=name, target=target, **self.key, **best)

    def measure(self, name, target, mode, rnd, t, warm):
        k = dict(engine=name, target=target, mem=mode, round=rnd, **self.key)
        base, unit = self.args(name, t["family"], t["setting"]), self.e[name][0]
        s = {f"{x}_s": float(CFG[f"A_{x.upper()}_S"]) for x in ("one", "sweep", "open")}
        extra = dict(family=t["family"], setting=t["setting"])

        def go(kind, args, **f):
            r = R.done(kind, **k, **f)
            return r or R.emit(kind, **{**k, **f, **extra, **loadgen([*base, *args, "-w", warm], self.h, unit)})
        go("one", ["-n", 1, "-t", s["one_s"]])
        cap = R.done("capacity", engine=name, target=target, mem=mode, round=1, **self.key)
        if not cap:
            rows = [go("sweep", ["-n", n, "-t", s["sweep_s"]], clients=int(n)) for n in CFG["A_CLIENTS"].split()]
            b = max(rows, key=lambda r: r["qps"])
            cap = R.emit("capacity", **k, clients=b["clients"], qps=b["qps"], p95_ms=b["p95_ms"], p99_ms=b["p99_ms"], recall=b["recall"], srv_cpu_ms=b.get("srv_cpu_ms"), cli_share=b["cli_share"])
        elif rnd > 1:
            r = go("sweep", ["-n", cap["clients"], "-t", s["sweep_s"]], clients=cap["clients"])
            if not R.done("capacity", **k):
                R.emit("capacity", **k, clients=r["clients"], qps=r["qps"], p95_ms=r["p95_ms"], p99_ms=r["p99_ms"], recall=r["recall"], srv_cpu_ms=r.get("srv_cpu_ms"), cli_share=r["cli_share"])
        for f in CFG["A_FRACTIONS"].split():
            go("open", ["-n", max(cap["clients"], 32), "-t", s["open_s"], "-r", cap["qps"] * float(f)], fraction=float(f))

    def once(self, name, target, t, mode):
        """Recall alone: the data set's own queries at the tuned setting, and what `calipers.recall` gives as a user would set it."""
        k = dict(engine=name, target=target, **self.key)
        if not R.done("official", **k):
            R.emit("official", **k, **loadgen([*self.args(name, t["family"], t["setting"], "official"), "--once", "-n", 8]))
        if name.startswith("calipers") and not R.done("asked", **k):
            a = self.args(name, None, None, extra_sets=[f"SET calipers.recall = {target}"])
            R.emit("asked", **k, **loadgen([*a, "--once", "-n", 1 if lab.LOCAL else 4]))


def run(host, runs, names):
    for spec in runs:
        ds, mode, rounds, *own = spec.split(":")
        mine = [n for n in names if not own or n in own[0].split("+")]
        b = Bench(host, ds)
        b.ensure(mine)
        built = [n for n in mine if R.done("build", engine=n, **b.key)]
        targets = [float(x) for x in CFG["A_TARGETS"].split()]
        for rnd in range(1, int(rounds) + 1):
            for name in built if rnd % 2 else built[::-1]:
                try:
                    b.only(name, mode, again=True)
                    for target in targets:
                        t = b.tune(name, target, 4 if lab.LOCAL else 16)
                        if t["setting"] is None:
                            continue  # (the report shows the target as not reached)
                        if rnd == 1:
                            b.once(name, target, t, mode)
                        b.measure(name, target, mode, rnd, t, warm=(1 if lab.LOCAL else 3) if mode == "full" else 10)
                except Exception as e:
                    R.emit("failed", engine=name, mem=mode, round=rnd, error=str(e)[:500], **b.key)
                    b.up = None
        R.emit("run_done", mem=mode, rounds=int(rounds), **b.key)
    Host(host).node("unserve")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["prep", "run"])
    ap.add_argument("host", nargs="?")
    ap.add_argument("--runs", default=CFG["A_RUNS"])
    ap.add_argument("--engines", default=CFG["A_ENGINES"])
    a = ap.parse_args()
    if a.what == "prep":
        for ds in dict.fromkeys(r.split(":")[0] for r in a.runs.split()):
            R.emit("prep", **lab.prep(ds))
    else:
        run(a.host, a.runs.split(), a.engines.split())
        say("stage a done on", a.host)
