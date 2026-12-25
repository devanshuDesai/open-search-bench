"""Stage c: LAION 100M (768 dimensions, L2, 16-bit floats). Run it on the load generator:

  stage_c.py big          loads and builds on one i7i.8xlarge; measures pg_calipers, then PRISM, then HNSW if its build ends in time
  stage_c.py four         the same rows as four shards of 25M on sh1..sh4 (rent them while HNSW builds), asked at once
  stage_c.py big --engines calipers prism        some engines only

Each machine fetches its own files from the source and loads them, so no row passes the load generator. The truth is the data set's
own neighbors.parquet, checked against sequential scans. Of its 1,000 queries one half tunes and the other half is reported.

With C_FILES under 100 (vm.env) only the first files are used, and their truth is computed here.

"four" asks every shard for its 10 nearest and merges by distance: each query is work for each machine. A list index does less than a
quarter of the work on a quarter of the rows only if it scans a quarter of the vectors; with lists in step with the square root of the
rows it scans about half. The lines therefore also hold one shard alone and the queries a second for each vCPU.
"""
import argparse, concurrent.futures as cf, contextlib, json, os, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np

import lab
from lab import CFG, CRITERIA, DATA, HERE, K, LOCAL, Host, Peak, Results, connect, loadgen, say

R = Results("c")
D = DATA / "laion100m"
DIM = lab.DATASETS["laion100m"]["dim"]
FILES, PER_FILE = int(CFG["C_FILES"]), int(os.environ.get("C_PER_FILE", 1_000_000))  # (smaller in the smoke stage)
TARGETS = [float(x) for x in CFG["C_TARGETS"].split()]
OP = "<->"
VCPUS = {}


def queries():
    """tune.f32, report.f32 and their truth, from the data set's test.parquet and neighbors.parquet."""
    if (D / "report.truth").exists():
        return
    if LOCAL:  # (a small stand-in: rows and queries of stage b's data set)
        x = _local_rows()
        D.mkdir(parents=True, exist_ok=True)
        for name in ("tune", "report"):
            Q = np.fromfile(DATA / CFG["B_DATASET"] / f"{name}.f32", np.float32).reshape(-1, DIM)[:200]
            Q.tofile(D / f"{name}.f32"), lab.exact_truth(x, np.arange(len(x)), Q, "l2").tofile(D / f"{name}.truth")
        return
    import pyarrow.parquet as pq
    lab.fetch_one(lab.DATASETS["laion100m"]["test"], DATA / "raw"), lab.fetch_one(lab.DATASETS["laion100m"]["neighbors"], DATA / "raw")
    D.mkdir(parents=True, exist_ok=True)
    got = list(lab.parquet_rows(DATA / "raw" / lab.DATASETS["laion100m"]["test"], DIM))
    qi, Q = np.concatenate([i for i, _ in got]), lab.f16(np.concatenate([v for _, v in got]))
    t = pq.read_table(DATA / "raw" / lab.DATASETS["laion100m"]["neighbors"])
    near = dict(zip(t.column("id").to_pylist(), t.column("neighbors_id").to_pylist()))
    T = np.array([near[int(i)][:K] for i in qi], np.int32)
    assert T.shape == (len(Q), K), f"neighbors: {T.shape}"
    if FILES < len(lab.DATASETS["laion100m"]["files"]):  # (that truth is of all 100 files: compute the truth of these)
        x, ids = np.memmap(D / "base.f16", np.float16, "w+", shape=(FILES * PER_FILE, DIM)), np.empty(FILES * PER_FILE, np.int64)
        at = 0
        for f in lab.DATASETS["laion100m"]["files"][:FILES]:
            for i, v in lab.parquet_rows(lab.fetch_one(f, DATA / "raw"), DIM):
                x[at:at + len(i)], ids[at:at + len(i)] = v.astype(np.float16), i
                at += len(i)
        assert at == len(ids), f"{at} rows"
        T = lab.exact_truth(x, ids, Q, "l2")
    p = np.random.default_rng(20261224).permutation(len(Q))
    for name, idx in (("tune", p[:len(Q) // 2]), ("report", p[len(Q) // 2:])):
        Q[idx].tofile(D / f"{name}.f32"), T[idx].tofile(D / f"{name}.truth")


def hosts(where):
    """(host, port, first file, last file) of each machine of a layout."""
    q = FILES // 4
    if where == "big":
        return [(Host("big"), lab.PORT_MAIN, 0, FILES - 1)]
    return [(Host(f"sh{i + 1}"), lab.PORT_MAIN + (1 + i if LOCAL else 0), i * q, i * q + q - 1) for i in range(4)]


def engine(name, rows):  # (rows: of one machine)
    """name -> (index SQL, statement timeout in hours, families: name, setting, least, most, other settings)."""
    lists = round(4 * rows ** 0.5)
    probes = [("probes", "calipers.probes", 1, 1 << 15, []), ("probes,tail=1", "calipers.probes", 1, 1 << 15, ["SET calipers.tail = 1"])]
    return {"calipers": (f"calipers (embedding halfvec_l2_ops) WITH (lists = {lists})", 8, probes),
            "prism": ("prism (embedding vec16_l2_ops)", 8, [("nprobe", "prism.nprobe", 1, lists, [])]),
            "hnsw": ("hnsw (embedding halfvec_l2_ops) WITH (m = 16, ef_construction = 64)", float(CFG["C_HNSW_HOURS"]), [("ef", "hnsw.ef_search", 10, 1000, [])])}[name]


def load(h, port, a, b):
    if not LOCAL:
        h.node("serve", "main", "full")
    with connect(h.dsn(port)) as c:
        for x in ("vector", "pg_prewarm", "pg_calipers"):
            c.execute(f"CREATE EXTENSION IF NOT EXISTS {x}")
        have = c.execute("SELECT to_regclass('laion')").fetchone()[0] and c.execute("SELECT count(*) FROM loaded").fetchone()[0]
    want = (b - a + 1) * PER_FILE
    if have != b - a + 1:
        t = time.time()
        if LOCAL:
            _local_load(h.dsn(port), a, b)
        else:
            h.sh(f"cd {HERE} && LAB={lab.LAB} LAB_NVME={lab.NVME} {lab.LAB}/venv/bin/python -I lab.py copyfiles laion {a} {b} > {lab.LAB}/log/copyfiles.log 2>&1")
        with connect(h.dsn(port)) as c:
            c.execute("VACUUM (ANALYZE, FREEZE) laion")
        R.emit("load", where=h.name, rows=want, seconds=round(time.time() - t, 1))
    with connect(h.dsn(port)) as c:
        got = c.execute("SELECT count(*) FROM laion").fetchone()[0]
    if got != want:
        raise SystemExit(f"{h.name}: {got} rows, want {want}")
    R.emit("versions", where=h.name, **json.loads(h.node("versions")))


def _local_rows():
    m = lab.prep(CFG["B_DATASET"])
    return np.memmap(DATA / CFG["B_DATASET"] / "base.f16", np.float16, "r", shape=(m["rows"], m["dim"]))[:FILES * PER_FILE]


def _local_load(dsn, a, b):
    """The smoke stage's stand-in for the LAION files: PER_FILE rows to a "file"."""
    with connect(dsn) as c:
        c.execute("CREATE TABLE loaded (file int PRIMARY KEY, rows bigint)")
        c.execute(f"CREATE TABLE laion (id int NOT NULL, embedding halfvec({DIM}) NOT NULL)")
        i = np.arange(a * PER_FILE, (b + 1) * PER_FILE)
        lab.copy_rows(c, "laion", ["id", "embedding"], [{"id": i.astype(np.int32), "embedding": np.array(_local_rows()[i])}])
        c.execute("INSERT INTO loaded SELECT f, %s FROM generate_series(%s::int, %s::int) f", (PER_FILE, a, b))


def truth(hs, where):
    """Queries whose 10 distances in the truth file differ from sequential scans over all the machines."""
    if R.done("truth", where=where):
        return
    n = 10
    Q, T = np.fromfile(D / "report.f32", np.float32).reshape(-1, DIM)[:n], np.fromfile(D / "report.truth", np.int32).reshape(-1, K)[:n]

    def one(h):
        out = []
        with connect(h[0].dsn(h[1])) as c:
            for s in ("enable_indexscan = off", "enable_bitmapscan = off", "max_parallel_workers_per_gather = 30"):
                c.execute("SET " + s)
            for i in range(n):
                q = f"'{lab.halfvec(Q[i])}'::halfvec({DIM})"
                out.append((c.execute(f"SELECT id, embedding {OP} {q} FROM laion ORDER BY 2 LIMIT 10").fetchall(), c.execute(f"SELECT id, embedding {OP} {q} FROM laion WHERE id = ANY(%s)", (T[i, :10].tolist(),)).fetchall()))
        return out
    with cf.ThreadPoolExecutor(4) as ex:
        got = list(ex.map(one, hs))
    bad = 0
    for i in range(n):
        want, mine = (sorted(r[1] for g in got for r in g[i][k])[:10] for k in (0, 1))
        bad += len(mine) != 10 or any(abs(a - b) > 1e-4 for a, b in zip(mine, want))
    R.emit("truth", where=where, queries=n, mismatched=bad)


def build(h, port, name, rows):
    if (r := R.done("build", engine=name, where=h.name)) or any(x["kind"] == "build" and x["engine"] == name and x["where"] == h.name for x in R.rows):
        return bool(r)
    using, hours, _ = engine(name, rows)
    with connect(h.dsn(port)) as c:
        if name == "prism":
            c.execute("CREATE EXTENSION IF NOT EXISTS pg_vectorsearch CASCADE")
        c.execute(f"DROP INDEX IF EXISTS laion_{name}")
        c.execute(f"SET statement_timeout = '{round(hours * 3600)}s'")
        t, err = time.time(), None
        tmp0 = lambda: int(c.execute("SELECT coalesce(sum(temp_bytes), 0)::bigint FROM pg_stat_database").fetchone()[0])
        a = tmp0()
        with contextlib.nullcontext() if LOCAL else Peak(h, "main") as p:
            try:
                c.execute(f"CREATE INDEX laion_{name} ON laion USING {using}")
            except Exception as e:
                err = str(e).splitlines()[0] + f" (stopped after {hours:g} h)" * ("timeout" in str(e))
        peak, written = (p.mb, p.written) if p else (0, 0)
        seconds = time.time() - t
        size = 0 if err else c.execute("SELECT pg_relation_size(%s)", (f"laion_{name}",)).fetchone()[0]
        if name == "calipers" and not LOCAL:
            size += int(h.sh(f"du -sb {lab.NVME}/pg/main/pg_calipers 2>/dev/null | cut -f1").strip() or 0)
        R.emit("build", engine=name, where=h.name, using=using, rows=rows, seconds=round(seconds, 1), index_mb=round(size / 2**20), peak_mb=round(peak), written_mb=round(written / 2**20), temp_mb=round((tmp0() - a) / 2**20), **({"error": err} if err else {}))
    return not err


def only(hs, name, others=("calipers", "prism", "hnsw")):
    """Only this index can be used: the others are set invalid, so that the planner passes them by (and none is dropped)."""
    for h, port, *_ in hs:
        with connect(h.dsn(port)) as c:
            for o in others:
                c.execute("UPDATE pg_index SET indisvalid = %s WHERE indexrelid = to_regclass(%s)", (o == name, f"laion_{o}"))
            c.execute("LOAD %s" % {"calipers": "'pg_calipers'", "prism": "'pg_vectorsearch'", "hnsw": "'vector'"}[name])
            q = np.fromfile(D / "tune.f32", np.float32, DIM)
            plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id FROM laion ORDER BY embedding {OP} '{lab.halfvec(q)}'::halfvec({DIM}) LIMIT 10").fetchall())
            assert f"laion_{name}" in plan, plan
            c.execute("SELECT pg_prewarm(%s)", (f"laion_{name}",))


def measure(hs, sets, half, *more):
    dsn = [x for h, port, *_ in hs for x in ("-d", h.dsn(port, "options='-c jit=off'"))]
    return loadgen([*dsn, *(["--scatter"] if len(hs) > 1 else []), "-q", D / f"{half}.f32", "-D", DIM, "-T", D / f"{half}.truth", "-K", K,
                    "-s", f"1:10:SELECT id, embedding {OP} $1 AS d FROM laion ORDER BY embedding {OP} $1 LIMIT 10" if len(hs) > 1 else f"1:10:SELECT id FROM laion ORDER BY embedding {OP} $1 LIMIT 10",
                    *[x for s in sets for x in ("-S", s)], *more], *([hs[0][0], "main"] if len(hs) == 1 and not LOCAL else []))


def speed(where, hs, name, rows):
    vcpus = sum(VCPUS.setdefault(h.name, os.cpu_count() if LOCAL else int(h.sh("nproc"))) for h, *_ in hs)
    ts = (5, 5, 15) if not LOCAL else (1, 1, 1)
    todo = [t for t in TARGETS if not R.done("speed_done", where=where, engine=name, target=t)]
    if not todo:
        return
    only(hs, name)
    for t in todo:
        best = None
        for fam, guc, lo, hi, extra in engine(name, rows)[2]:
            sets = lambda x: extra + [f"SET {guc} = {x}"]
            x, r = lab.tune(lambda x: measure(hs, sets(x), "tune", "--once", "-n", 16 if not LOCAL else 3), lo, hi, t, CRITERIA["tuning"]["margin_se"])
            if x is None:
                say(f"{where} {name} {fam}: levels off at {r['recall']:.4f}")
                miss = r
                continue
            one = measure(hs, sets(x), "tune", "-n", 1, "-t", ts[0], "-w", 1)
            if best is None or one["mean_ms"] < best[0]:
                best = (one["mean_ms"], fam, x, sets(x), r)
        if best is None:
            R.emit("tuned", where=where, engine=name, target=t, setting=None, recall=miss["recall"])
            continue
        _, fam, x, S, r = best
        key = dict(where=where, engine=name, target=t)
        R.emit("tuned", **key, family=fam, setting=x, recall=r["recall"])
        R.emit("one", **key, setting=x, **measure(hs, S, "report", "-n", 1, "-t", 2 * ts[1], "-w", 2))
        cap = None
        for n in map(int, CFG["C_CLIENTS"].split()):
            r = measure(hs, S, "report", "-n", n, "-t", 2 * ts[1], "-w", 1)
            R.emit("sweep", **key, **{**r, "clients": n})
            if cap is None or r["qps"] > cap["qps"]:
                cap = {**r, "clients": n}
            elif r["qps"] < 0.9 * cap["qps"]:
                break
        R.emit("capacity", **key, setting=x, vcpus=vcpus, qps_per_vcpu=round(cap["qps"] / vcpus, 2), **cap)
        for f in (0.5, 0.7, 0.9):
            R.emit("open", **key, fraction=f, setting=x, **measure(hs, S, "report", "-n", max(16, 2 * cap["clients"]), "-t", 2 * ts[2], "-w", 2, "-r", f * cap["qps"]))
        R.emit("speed_done", **key)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("where", choices=["big", "four"])
    ap.add_argument("--engines", nargs="*", default=["calipers", "prism", "hnsw"])
    a = ap.parse_args()
    queries()
    hs, rows = hosts(a.where), FILES * PER_FILE
    with cf.ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda h: load(*h), hs))
    truth(hs, a.where)
    # (the engine under test first, HNSW last: its build may take all the hours left)
    for name in a.engines if a.where == "big" else ["calipers"]:
        with cf.ThreadPoolExecutor(4) as ex:
            ok = all(ex.map(lambda h: build(h[0], h[1], name, rows // len(hs)), hs))
        if not ok:
            say(f"{name}: no index, so no speed")
            continue
        speed(a.where, hs, name, rows // len(hs))
        if a.where == "four":
            R.emit("note", what="one shard alone: its q/s is of a search of 25M rows, so its recall against the truth of 100M rows is not given", **one_shard(hs, name))
    say(f"stage c {a.where} done")


def one_shard(hs, name):
    """What one of the four machines does alone with the setting tuned for 0.95: the shards' q/s in a scatter can be no more than this."""
    t = R.done("tuned", where="four", engine=name, target=TARGETS[0])
    if not t or not t["setting"]:
        return {}
    fam = next(f for f in engine(name, 1)[2] if f[0] == t["family"])
    r = measure(hs[:1], fam[4] + [f"SET {fam[1]} = {t['setting']}"], "report", "-n", 32 if not LOCAL else 3, "-t", 10 if not LOCAL else 1, "-w", 1)
    return dict(shard_qps=r["qps"], shard_p95_ms=r["p95_ms"], setting=t["setting"])


if __name__ == "__main__":
    main()
