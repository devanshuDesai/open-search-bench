"""The write-path gates' per-statement and per-operation measurements (bitbm25 write-path plan,
Task 5; I17, I19, I23): one side of a pair per invocation, on the server at `--dsn` running the
binary `--binary` (a key of `tuples.OBSERVERS`), the tuple's settings explicit with `--tuple`.

    uv run python -m bench.writepath <command> --dsn postgresql://localhost:29706/postgres --out run.json \\
        [--binary w0|w0m|head@T7|...] [--tuple a,r,m,t] [--smoke]

Commands (`params` gives each one's sizes, full and smoke):
- insert, update, upsert: the per-row cost in no-flush isolation, per shipped analyzer (I24);
- firstuse: each new backend's first INSERT, per analyzer (R27);
- sparse: single-row INSERT and read p50 on a jsonb index at 10..1,000 descriptor paths;
- copy: COPY rows/s, segments right after, autovacuum's seconds to clear them;
- build: CREATE INDEX and REINDEX wall clock;
- static: the same logical list, no flush, warm and fresh readers (I23);
- policy: the tuple's own threshold with flushes (cost rows, R27);
- vacuum: manual VACUUM, CIC and REINDEX CONCURRENTLY during writes, and their merge-lock waits;
- widevacuum: VACUUM of a wide jsonb index with deletes;
- waits: R29's matched contention, one schedule per path (measure pair);
- outcomes: inserter-merge outcomes reached deliberately (m on, needs backend_merges);
- neighbours: the default's neighbour configurations on the neighbour rows (R17);
- concurrent: writers' footprints, each and summed;
- disk: scratch and cache bytes, cancelled merges' leftovers, a pooled backend's mapped storage;
- extending_readers: top-10 readers overlapping extension windows, `--case empty|fragmented|pressure` (measure builds; readerpaths.py);
- cold_race: Task 11's cold cache race (releasepaths' case, with the measure build's unlinked-bytes reading);
- reader_release: top-10 readers beside flushing writers on a release build, `--case empty|fragmented|pressure` (readerpaths.py);
- release_paths: one path of Task 10's per-task release check per call, `--case C` (releasepaths.py).

A run that hits its invalid condition says so in its record ("invalid"); it is never a pass. An
observation the binary can't make is None, never 0.
"""

import argparse
import contextlib
import hashlib
import json
import math
import os
import random
import statistics
import sys
import threading
import time

from . import analyzers, readerpaths, releasepaths, tuples, writepath_rows, writes

COMMANDS = ("insert", "update", "upsert", "firstuse", "sparse", "copy", "build", "static", "policy", "vacuum", "widevacuum", "waits",
            "outcomes", "neighbours", "concurrent", "disk", "release_paths", "reader_release", "extending_readers", "cold_race")
NO_FLUSH = tuples.NO_FLUSH  # the no-flush isolation's threshold, both sides (R28)
MIN_THRESHOLD = tuples.MIN_THRESHOLD  # max_mutable_segment_size's minimum
ROW_TRIGGER = writepath_rows.ROW_TRIGGER
N_ANALYZERS = len(analyzers.SHIPPED)
OPS_DEFAULT = {"writers": 8, "seconds": 300, "operations": 20}
OPS_SMOKE = {"writers": 2, "seconds": 30, "operations": 2}


def params(command: str, smoke: bool) -> dict:
    """The command's sizes: the gate's (full) or the smoke's."""
    if command in ("release_paths", "reader_release", "extending_readers", "cold_race"):
        return {}  # the case's sizes: releasepaths.params / readerpaths.params (case, smoke)
    if command in ("insert", "update", "upsert"):  # one cold run per call: R28's pair is one call per side, interleaved h, b, b, h
        return {"runs": 1, "statements": 200, "analyzers": 2, "warmup": 200} if smoke else {"runs": 1, "statements": 2000, "analyzers": N_ANALYZERS, "warmup": 200}
    if command == "firstuse":
        return {"backends": 2, "analyzers": 2} if smoke else {"backends": 20, "analyzers": N_ANALYZERS}
    if command == "sparse":
        return {"paths": (10, 100), "statements": 200} if smoke else {"paths": (10, 100, 500, 1000), "statements": 2000}
    if command == "copy":
        return {"copy_rows": 20_000, "base_rows": 20_000} if smoke else {"copy_rows": 200_000, "base_rows": 500_000}
    if command == "build":
        return {"rows": 20_000} if smoke else {"rows": 500_000}
    if command == "static":
        return {"list_bytes": 200_000, "readers": 2, "queries": 20} if smoke else {"list_bytes": 3_000_000, "readers": 8, "queries": 240_000}
    if command == "policy":
        return {"list_bytes": 200_000, "readers": 2, "queries": 20, "statements": 200} if smoke else {"list_bytes": None, "readers": 8, "queries": 1000, "statements": 2000}
    p = dict(OPS_SMOKE if smoke else OPS_DEFAULT)
    n = p["operations"]
    if command == "vacuum":
        p.update(vacuums=n, cic=n, reindex=n) if smoke else p.update(vacuums=20, cic=10, reindex=10)
    elif command == "widevacuum":
        p.update(paths=50 if smoke else 500, segments=n if smoke else 20, deleted=0.3, rows_per_segment=200 if smoke else 2000)
    elif command == "waits":
        p.update(events=n if smoke else 100)
    elif command == "disk":
        p.update(cancelled=n if smoke else 20, cycles=n if smoke else 200, vacuum_every_s=5 if smoke else 30)
    elif command == "concurrent":
        p.update(rows=2_000 if smoke else 100_000)  # each writer's share (I19: equal work); `seconds` caps it
    return p


def parse(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="bench.writepath", description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=COMMANDS)
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--out", required=True, help="the run's JSON record")
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--binary", default="w0", choices=sorted(tuples.OBSERVERS))
    ap.add_argument("--tuple", help="a,r,m,t: the tuple's settings, explicit (default: the binary's defaults, optionless)")
    ap.add_argument("--schedule", help="a,r,m,t: the tuple whose workload this run reproduces (default --tuple; writepath.sh names the head's for W0, "
                    "which runs it without its switches)")
    ap.add_argument("--options", default="", choices=sorted(tuples.NEIGHBOUR_OPTIONS), help="a neighbour's index option")
    ap.add_argument("--analyzer", action="append", default=[], help="only these analyzers (names in analyzers.SHIPPED)")
    ap.add_argument("--fts", action="store_true", help="insert/update/upsert: the FTS reference (tsvector GENERATED column, GIN)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--case", help="release_paths' and reader_release's case (Task 10 Step 4; releasepaths.CASES)")
    ap.add_argument("--param", action="append", default=[], metavar="K=JSON", help="release_paths: override a case size (tuning and smoke; the record's params show it)")
    ap.add_argument("--label", default="", help="k=v,k=v kept in the record (bench.pertask's campaign, set, pair, role; repetition and build name a ceiling run's run_id)")
    ap.add_argument("--commit", default="", help="the installed package's commit, kept in the record")
    ap.add_argument("--runs", type=int, help="insert/update/upsert: runs in this call (default 1: one side of one R28 pair, cold)")
    return ap.parse_args(argv)


# ---- connections and indexes ----


class Ctx:
    """What every command reads: the server, the binary's observers, the tuple, the sizes."""

    def __init__(self, a: argparse.Namespace):
        self.a, self.dsn, self.smoke, self.seed = a, a.dsn, a.smoke, a.seed
        self.binary, self.have = a.binary, tuples.OBSERVERS[a.binary]
        self.tuple_ = writes.parse_tuple(a.tuple) if a.tuple else None
        self.schedule = writes.parse_tuple(a.schedule) if a.schedule else self.tuple_
        self.options = a.options
        if a.command == "cold_race":
            a.case = "cold_race"  # the command runs release_paths' case of that name (plus the measure build's unlinked-bytes reading)
        self.p = {"release_paths": lambda: releasepaths.params(a.case, a.smoke), "cold_race": lambda: releasepaths.params("cold_race", a.smoke),
                  "reader_release": lambda: readerpaths.params(a.case, a.smoke), "extending_readers": lambda: readerpaths.extending_params(a.case, a.smoke)}.get(
            a.command, lambda: params(a.command, a.smoke))()
        for kv in getattr(a, "param", []):
            k, _, v = kv.partition("=")
            self.p[k] = json.loads(v)
        if getattr(a, "runs", None):
            self.p["runs"] = a.runs
        self.settings = None  # the settings read back for the command's index (read_back)
        self._observer = None

    def connect(self, name: str):
        return writes._connect_as(self.dsn, name, self.tuple_)

    def reader_connector(self):
        """How a reader process connects: picklable, so a spawned process can call it with its session name."""
        import functools

        return functools.partial(_reader_connection, self.dsn, self.tuple_)

    def observer(self) -> "releasepaths.Observer":
        """The command's observer session: index_info read apart from every timed session (review M7)."""
        if self._observer is None:
            self._observer = releasepaths.Observer(self)
        return self._observer

    def index_options(self, extra: list[str], threshold: int | None = None) -> list[str]:
        """The index's WITH options: `extra`, the tuple's switches (head only; W0 has neither and
        refuses a tuple with them on), the threshold, and a neighbour's option."""
        opts = list(extra)
        t = self.tuple_
        if t is not None:
            try:
                opts += writes.switch_options(self.binary, t)
            except ValueError as e:
                raise SystemExit(str(e)) from e
        if threshold is not None:
            opts.append(f"max_mutable_segment_size = {threshold}")
        elif t is not None:
            opts.append(f"max_mutable_segment_size = {tuples.threshold_bytes(t)}")
        if self.options == "target_segment_count = 128":
            opts.append("target_segment_count = 128")
        elif self.options == "partition_by":
            opts.append("partition_by = 'grp'")
        return opts

    def threshold(self) -> int:
        return tuples.threshold_bytes(self.tuple_) if self.tuple_ else 4 << 20

    def read_back(self, c, name: str) -> list:
        """The command's index's settings as the evidence keys them (writes.settings_read_back); the
        first index a command reads back is its record's."""
        got = writes.settings_read_back(c, name, self.binary, f"{name}_idx")
        if self.settings is None:
            self.settings = got
        return got


def table(c, name: str, column: str = "body text", autovacuum: bool = False, key: bool = True) -> None:
    grp = ", grp int GENERATED ALWAYS AS ((id % 8)::int) STORED" if column.startswith("body") else ""
    c.execute(f"DROP TABLE IF EXISTS {name}")
    c.execute(f"CREATE TABLE {name} (id bigint{' PRIMARY KEY' if key else ''}, {column}{grp}) WITH (autovacuum_enabled = {str(autovacuum).lower()})")


def index_columns(column: str, opts: list[str]) -> str:
    """The index's columns: with partition_by, the key it names too (bitbm25 refuses a key the
    index doesn't cover)."""
    return f"{column}, grp" if any(o.startswith("partition_by") for o in opts) else column


def create_index(c, name: str, opts: list[str], column: str = "body") -> float:
    t = time.perf_counter()
    c.execute(f"CREATE INDEX {name}_idx ON {name} USING bitbm25 ({index_columns(column, opts)}){' WITH (' + ', '.join(opts) + ')' if opts else ''}")
    return time.perf_counter() - t


def split_options(sql_options: str) -> list[str]:
    """`a = 'x', b = 3` as its parts (commas inside quotes kept)."""
    out, cur, quoted = [], "", False
    for ch in sql_options:
        if ch == "'":
            quoted = not quoted
        if ch == "," and not quoted:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return out + ([cur.strip()] if cur.strip() else [])


def flushes(c, have) -> int | None:
    return int(c.execute("SELECT bitbm25.backend_flushes()").fetchone()[0]) if "backend_flushes" in have else None


def info(c, name: str) -> dict:
    return c.execute("SELECT i FROM bitbm25.index_info(%s::regclass) AS i", [f"{name}_idx"]).fetchone()[0]


def segments(c, ctx: Ctx, name: str) -> int:
    if "segment_count" in ctx.have:
        return int(c.execute("SELECT bitbm25.segment_count(%s::regclass)", [f"{name}_idx"]).fetchone()[0])
    return int(info(c, name)["segments"]["count"])


def pct(xs, p):
    import numpy as np

    return float(np.percentile(xs, p)) if len(xs) else None


def chosen(ctx: Ctx, n: int | None) -> list[analyzers.Analyzer]:
    if ctx.a.analyzer:
        return [analyzers.BY_NAME[x] for x in ctx.a.analyzer]
    return analyzers.pick(n)


# ---- insert, update, upsert (no-flush isolation) and the threshold policy ----

SQL = {
    "insert": "INSERT INTO {t} (id, body) VALUES (%s, %s)",
    "update": "UPDATE {t} SET body = %s WHERE id = %s",
    "upsert": "INSERT INTO {t} (id, body) VALUES (%s, %s) ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body",
}


def _statement(c, op: str, t: str, i: int, body: str) -> int:
    args = [body, i] if op == "update" else [i, body]
    return c.execute(SQL[op].format(t=t), args, prepare=True).rowcount


def single_row(ctx: Ctx, op: str, an: analyzers.Analyzer, statements: int, warmup: int, *, threshold: int, allow_flush: bool, fts: bool = False,
               run: int = 0) -> dict:
    """One run: a fresh table (UPDATE and upsert seed 2,200 rows, ids 1-2,200), `warmup` warm-up
    statements, `statements` timed ones (UPDATE and upsert each asserting one row), on one
    connection with prepared statements. backend_flushes() before warm-up, after it and after the
    timed statements: in no-flush isolation both deltas must be 0, or the run is invalid."""
    t = "wp_t"
    texts = writepath_rows.rows(an.corpus, 2_200 + warmup + statements, seed=ctx.seed * 1000 + run)
    with ctx.connect(f"{op}-{an.name}") as c:
        if fts:
            c.execute(f"DROP TABLE IF EXISTS {t}")
            c.execute(f"CREATE TABLE {t} (id bigint PRIMARY KEY, body text, tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED) "
                      "WITH (autovacuum_enabled = false)")
        else:
            table(c, t)
        if op != "insert":
            with c.cursor().copy(f"COPY {t} (id, body) FROM STDIN") as cp:
                for i in range(1, 2_201):
                    cp.write_row((i, texts[i - 1]))
        if fts:
            c.execute(f"CREATE INDEX {t}_idx ON {t} USING gin (tsv)")
        else:
            create_index(c, t, ctx.index_options(split_options(an.sql_options), threshold))
        c.execute(f"VACUUM ANALYZE {t}")
        effective = None if fts else info(c, t)["fields"][0]["analyzer"]
        settings = None if fts else ctx.read_back(c, t)
        f0 = flushes(c, ctx.have)
        body = iter(texts[2_200:])
        for k in range(warmup):
            i = 10_000_001 + k if op == "insert" else 2_001 + k % 200
            if (n := _statement(c, op, t, i, next(body))) != 1:
                raise RuntimeError(f"{op} warm-up id {i}: {n} rows affected, not 1")
        f1 = flushes(c, ctx.have)
        lat = []
        for k in range(statements):
            i = 20_000_001 + k if op == "insert" else 1 + k % 2_000
            s = time.perf_counter_ns()
            n = _statement(c, op, t, i, next(body))
            lat.append((time.perf_counter_ns() - s) / 1000)
            if n != 1:
                raise RuntimeError(f"{op} id {i}: {n} rows affected, not 1")
        f2 = flushes(c, ctx.have)
        pending = None if fts else info(c, t)["pending"]
    d1 = None if f0 is None else f1 - f0
    d2 = None if f1 is None else f2 - f1
    invalid = None
    if not allow_flush and not fts and (d1 is None or d2 is None):
        invalid = "backend_flushes() not observed: no-flush isolation can't be shown"
    elif not allow_flush and (d1 or d2):
        invalid = f"a flush in a no-flush row: {d1} in warm-up, {d2} timed"
    return {"op": op, "analyzer": an.name, "run": run, "p50_us": pct(lat, 50), "p99_us": pct(lat, 99), "statements": statements,
            "flushes_warmup": d1, "flushes_timed": d2, "effective_form": effective, "effective_form_ok": None if fts else effective == an.effective_form,
            "pending": pending, "invalid": invalid, "fts": fts, "settings": settings}


def cmd_single(ctx: Ctx, op: str) -> dict:
    p = ctx.p
    return {"runs": [single_row(ctx, op, an, p["statements"], p["warmup"], threshold=NO_FLUSH, allow_flush=False, fts=ctx.a.fts, run=r)
                     for r in range(p["runs"]) for an in chosen(ctx, p["analyzers"])]}


# ---- firstuse ----


def cmd_firstuse(ctx: Ctx) -> dict:
    """Per analyzer, `backends` new connections: each a distinct backend with backend_flushes() at
    0, timing its first INSERT (any dictionary load included), then disconnecting."""
    out = []
    for an in chosen(ctx, ctx.p["analyzers"]):
        t = "wp_first"
        texts = writepath_rows.rows(an.corpus, ctx.p["backends"], seed=ctx.seed)
        with ctx.connect("firstuse-setup") as c:
            table(c, t)
            create_index(c, t, ctx.index_options(split_options(an.sql_options), NO_FLUSH))
            settings = ctx.read_back(c, t)
        pids, lat = set(), []
        for k in range(ctx.p["backends"]):
            with ctx.connect(f"firstuse{k}") as c:
                pid = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                if pid in pids:
                    raise RuntimeError(f"firstuse: backend {pid} reused")
                pids.add(pid)
                if (f := flushes(c, ctx.have)) not in (None, 0):
                    raise RuntimeError(f"firstuse: a new backend's backend_flushes() is {f}")
                s = time.perf_counter_ns()
                c.execute(SQL["insert"].format(t=t), [k + 1, texts[k]])
                lat.append((time.perf_counter_ns() - s) / 1000)
        out.append({"analyzer": an.name, "median_us": statistics.median(lat), "max_us": max(lat), "backends": len(lat), "settings": settings})
    return {"analyzers": out}


# ---- sparse jsonb ----


def _doc(rng: random.Random, paths: int, keys: int) -> str:
    return json.dumps({f"k{j}": f"w{rng.randrange(50)} w{rng.randrange(50)}" for j in rng.sample(range(paths), min(keys, paths))})


def cmd_sparse(ctx: Ctx) -> dict:
    """Per path count P: 200 records written at 10 paths, the descriptor grown to P paths, then
    single-row INSERTs of 10-key records over P paths, and reads over the old pending records."""
    out, n = [], ctx.p["statements"]
    for paths in ctx.p["paths"]:
        rng, t = random.Random(ctx.seed * 7 + paths), "wp_sparse"
        with ctx.connect(f"sparse{paths}") as c:
            table(c, t, "meta jsonb")
            create_index(c, t, ctx.index_options([], NO_FLUSH), column="meta")
            ctx.read_back(c, t)
            for i in range(200):
                c.execute(f"INSERT INTO {t} (id, meta) VALUES (%s, %s::jsonb)", [i, _doc(rng, 10, 10)])
            c.execute(f"INSERT INTO {t} (id, meta) VALUES (%s, %s::jsonb)", [1_000, json.dumps({f"k{j}": "grow" for j in range(paths)})])
            f0 = flushes(c, ctx.have)
            ins = []
            for k in range(n):
                d = _doc(rng, paths, 10)
                s = time.perf_counter_ns()
                c.execute(f"INSERT INTO {t} (id, meta) VALUES (%s, %s::jsonb)", [10_000 + k, d], prepare=True)
                ins.append((time.perf_counter_ns() - s) / 1000)
            reads = []
            for k in range(n):
                s = time.perf_counter_ns()
                c.execute(f"SELECT id FROM {t} WHERE meta->>%s ==> %s", [f"k{k % 10}", f"w{k % 50}"], prepare=True).fetchall()
                reads.append((time.perf_counter_ns() - s) / 1000)
            f1 = flushes(c, ctx.have)
        d = None if f0 is None else f1 - f0
        out.append({"paths": paths, "insert_p50_us": pct(ins, 50), "read_p50_us": pct(reads, 50), "flushes": d,
                    "invalid": f"a flush in a no-flush row: {d}" if d else None})
    return {"paths": out}


# ---- copy, build ----


def _docs(rows: int, seed: int, start: int = 0) -> list[list[str]]:
    """The documents of a fill, chunk by chunk (corpus.synthetic), generated before any timing."""
    from . import corpus

    return [corpus.synthetic(min(writes.CHUNK, rows - at), seed=seed * 1000 + k + start) for k, at in enumerate(range(0, rows, writes.CHUNK))]


def _copy(c, t: str, chunks: list[list[str]], start: int = 0) -> None:
    at = start
    for docs in chunks:
        with c.cursor().copy(f"COPY {t} (id, body) FROM STDIN") as cp:
            for d in docs:
                cp.write_row((at, d))
                at += 1


def _fill(c, t: str, rows: int, seed: int, start: int = 0) -> None:
    _copy(c, t, _docs(rows, seed, start), start)


def cmd_copy(ctx: Ctx) -> dict:
    """COPY `copy_rows` into a `base_rows`-row indexed table: rows/s, the segment count right after,
    and autovacuum's seconds to bring it back to the after-VACUUM count (the server runs autovacuum)."""
    t, p = "wp_copy", ctx.p
    with ctx.connect("copy") as c:
        table(c, t, autovacuum=True)
        _fill(c, t, p["base_rows"], ctx.seed)
        create_index(c, t, ctx.index_options([]))
        ctx.read_back(c, t)
        c.execute(f"VACUUM ANALYZE {t}")
        level = segments(c, ctx, t)
        docs = _docs(p["copy_rows"], ctx.seed + 1, start=p["base_rows"])  # generated outside the timed COPY
        s = time.perf_counter()
        _copy(c, t, docs, start=p["base_rows"])
        took = time.perf_counter() - s
        after = segments(c, ctx, t)
        s, cleared, limit = time.perf_counter(), None, 120 if ctx.smoke else 1800
        while time.perf_counter() - s < limit:
            if segments(c, ctx, t) <= level:
                cleared = time.perf_counter() - s
                break
            time.sleep(1.0)
    return {"copy_rows_s": p["copy_rows"] / took, "segments_after_vacuum": level, "segments_after_copy": after, "clear_s": cleared,
            "invalid": None if cleared is not None else f"autovacuum didn't clear the COPY's segments within {limit} s"}


def cmd_build(ctx: Ctx) -> dict:
    t = "wp_build"
    with ctx.connect("build") as c:
        table(c, t)
        _fill(c, t, ctx.p["rows"], ctx.seed)
        c.execute(f"VACUUM ANALYZE {t}")
        create = create_index(c, t, ctx.index_options([]))
        ctx.read_back(c, t)
        s = time.perf_counter()
        c.execute(f"REINDEX INDEX {t}_idx")
        reindex = time.perf_counter() - s
    return {"create_index_s": create, "reindex_s": reindex, "rows": ctx.p["rows"]}


# ---- static and policy ----


def _queries(n: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    words = writepath_rows._EN[:200]
    return [f"{rng.choice(words)} OR {rng.choice(words)}" for _ in range(n)]


def _pending_ids_digest(c, ctx: Ctx, t: str) -> str | None:
    """measure_pending_ids' (ordinal, tid) list, hashed: equal on both sides of the measure pair."""
    if "measure_pending_ids" not in ctx.have:
        return None
    rows = c.execute("SELECT ordinal, tid::text FROM bitbm25.measure_pending_ids(%s::regclass) ORDER BY ordinal", [f"{t}_idx"]).fetchall()
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _reader_connection(dsn: str, tuple_, name: str):
    return writes._connect_as(dsn, name, tuple_)


def _reader_main(connect, name: str, sql: str, qs: list[str], k: int, ctl) -> None:
    """One reader process: its own interpreter and connection. Answers "warm" with one untimed query, and "go" with the timed
    queries and their latencies, then exits; "stop" (or its parent gone) ends it before its run. An error is sent back as a
    string."""
    try:
        c = connect(name)
        try:
            ctl.send("ready")
            warmed = 0
            while (msg := ctl.recv()) == "warm":
                c.execute(sql, [qs[0]]).fetchall()
                warmed += 1
                ctl.send("ok")
            if msg != "go":
                return
            lat, s0 = [], time.perf_counter()
            for q in qs:
                s = time.perf_counter_ns()
                c.execute(sql, [q]).fetchall()
                lat.append((time.perf_counter_ns() - s) / 1000)
            ctl.send({"k": k, "pid": os.getpid(), "warm_queries": warmed, "first_us": lat[0], "p50_us": pct(lat, 50),
                      "qps": len(qs) / (time.perf_counter() - s0), "lat_us": lat})
        finally:
            c.close()
    except EOFError:  # the parent closed its end: nothing to answer
        pass
    except Exception as e:  # noqa: BLE001 - sent to the parent, which raises it
        ctl.send(f"reader {k}: {e!r}")


class _Readers:
    """`n` reader processes, each connected before it is used (spawned, so no state of this process is shared, and no
    interpreter lock: as threads of one process the readers spent most of their time waiting for it). `warm()` has each run
    one untimed query and waits for all; `run()` starts every reader's timed queries together and returns their results."""

    def __init__(self, connect, sql: str, qs: list[str], n: int, prefix: str):
        import multiprocessing

        mp = multiprocessing.get_context("spawn")
        self.ends, self.procs = [], []
        for k in range(n):
            mine, theirs = mp.Pipe()
            p = mp.Process(target=_reader_main, args=(connect, f"{prefix}{k}", sql, qs, k, theirs), daemon=True)
            p.start()
            theirs.close()  # the child's end lives in the child only, so a child that dies unheard is EOFError here, not a hang
            self.ends.append(mine)
            self.procs.append(p)
        try:
            self._all("ready")
        except BaseException:
            self.close()
            raise

    def _all(self, want: str | None) -> list:
        got = [e.recv() for e in self.ends]
        errors = [g for g in got if isinstance(g, str) and g != want]
        if errors:
            raise RuntimeError("; ".join(errors))
        return got

    def warm(self) -> None:
        for e in self.ends:
            e.send("warm")
        self._all("ok")

    def run(self) -> list[dict]:
        for e in self.ends:
            e.send("go")
        return self._all(None)

    def close(self) -> None:
        """Ends every reader: one that has not run leaves on "stop"; one still running a query is stopped after 10 s."""
        for e in self.ends:
            with contextlib.suppress(OSError):
                e.send("stop")
            e.close()
        for p in self.procs:
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()
                p.join()


def static_list(ctx: Ctx, rows: list[str], threshold: int, allow_flush: bool, readers: int, queries: int, check=None) -> dict:
    """One writer inserts `rows` in 10-row transactions (the same boundaries on both sides) while
    warm readers read; then warm and fresh readers each run `queries` queries. `check(pending)`
    runs before any reading: a reason it returns makes the list invalid, and nothing is read."""
    t = "wp_static"
    qs = _queries(queries, ctx.seed)
    with ctx.connect("static-writer") as c:
        table(c, t)
        create_index(c, t, ctx.index_options([], threshold))
        settings = ctx.read_back(c, t)
        sql = writes.TOP10.format(t=t)
        warm = _Readers(ctx.reader_connector(), sql, qs, readers, "warm")
        try:
            f0 = flushes(c, ctx.have)
            for at in range(0, len(rows), 10):
                with c.transaction():
                    c.execute(f"INSERT INTO {t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [list(range(at, min(at + 10, len(rows)))), rows[at:at + 10]])
                if at % 500 == 0:
                    warm.warm()
            f1 = flushes(c, ctx.have)
            pend = info(c, t)["pending"]
            ids = _pending_ids_digest(c, ctx, t)
            list_invalid = check(pend) if check else None
            warm_out = None if list_invalid else warm.run()
        finally:
            warm.close()
        fresh_out = None
        if not list_invalid:
            fresh = _Readers(ctx.reader_connector(), sql, qs, readers, "fresh")
            try:
                fresh_out = fresh.run()
            finally:
                fresh.close()
    d = None if f0 is None else f1 - f0
    invalid = None
    if not allow_flush and d is None:
        invalid = "backend_flushes() not observed"
    elif not allow_flush and d:
        invalid = f"a flush in a no-flush row: {d}"
    elif not allow_flush and pend["rows"] != len(rows):
        invalid = f"pending.rows {pend['rows']} != {len(rows)} rows inserted"

    def agg(xs):
        if xs is None:
            return None
        # the readers' own p50s' median (R28's static row), and every query's latency, kept: the per-task release check's p50 and p99 are
        # over these (a p99 over the readers' p50s would be no p99; finding 15)
        return {"p50_us": pct([x["p50_us"] for x in xs], 50), "qps": sum(x["qps"] for x in xs), "first_us": pct([x["first_us"] for x in xs], 50),
                "samples_us": [v for x in xs for v in x["lat_us"]]}

    return {"rows": len(rows), "raw_bytes": sum(len(r.encode()) for r in rows), "pending_rows": pend["rows"], "pending_bytes": pend["bytes"],
            "flushes": d, "pending_ids_digest": ids, "warm": agg(warm_out), "fresh": agg(fresh_out), "invalid": invalid, "list_invalid": list_invalid,
            "settings": settings}


def cmd_static(ctx: Ctx) -> dict:
    p = ctx.p
    return static_list(ctx, writepath_rows.static_rows(p["list_bytes"], ctx.seed), NO_FLUSH, False, p["readers"], p["queries"])


def cmd_policy(ctx: Ctx) -> dict:
    """The threshold policy (R27): the tuple's own threshold T (W0: 4 MB; the smoke sizes T from its
    200 kB list); a list of rows of at least T / 14,000 bytes reaching 0.9 T under 16,384 rows,
    asserted before reading; then single-row statements for `standard` with flushes allowed, and
    the static reads."""
    p = ctx.p
    own = tuples.W0_THRESHOLD if ctx.binary in writes.W0_KINDS else ctx.threshold()
    threshold = own if p["list_bytes"] is None else max(MIN_THRESHOLD, math.ceil(p["list_bytes"] / 0.9))
    rows = writepath_rows.policy_rows(threshold, ctx.seed)

    def target(pend: dict) -> str | None:  # asserted on the list before any reading
        if pend["bytes"] < 0.9 * threshold or pend["rows"] >= ROW_TRIGGER:
            return f"the list reached {pend['bytes']} bytes in {pend['rows']} rows: not 0.9 x {threshold} under {ROW_TRIGGER} rows"
        return None

    st = static_list(ctx, rows, threshold, True, p["readers"], p["queries"], check=target)
    single = []
    if not st["list_invalid"]:
        an = analyzers.BY_NAME["standard"]
        single = [single_row(ctx, op, an, p["statements"], 200, threshold=threshold, allow_flush=True) for op in ("insert", "update", "upsert")]
    return {"threshold": threshold, "static": st, "single_row": single, "list_invalid": st["list_invalid"], "invalid": st["list_invalid"] or st["invalid"]}


# ---- operations during writes ----


def scratch_peak(c, have) -> int | None:
    """This backend's scratch high-water since its last read (measure builds; None elsewhere)."""
    return int(c.execute("SELECT bitbm25.measure_scratch_peak()").fetchone()[0]) if "measure_scratch_peak" in have else None


SCRATCH_SERVER_COLUMNS = ("live", "peak")


def scratch_server(c, reset: bool) -> dict:
    """The server's scratch bytes, `measure_scratch_server(reset)` -> (live, peak) on both measure binaries: every backend's and
    worker's merge scratch summed in one shared segment. With `reset` a new interval begins (peak := live), defined only when no
    session writes scratch; the server raises `scratch-meter-incomplete` while any process wrote scratch it didn't count."""
    cur = c.execute("SELECT * FROM bitbm25.measure_scratch_server(%s)", [reset])
    names = tuple(d.name for d in cur.description)
    if names != SCRATCH_SERVER_COLUMNS:
        raise ValueError(f"measure_scratch_server returned {names}, not ({', '.join(SCRATCH_SERVER_COLUMNS)})")
    return dict(zip(names, (int(x) for x in cur.fetchone())))


class Writers:
    """`n` writer threads committing 10-row transactions with a delete each into `t` until stopped.
    In measure builds each reads its own scratch high-water after each commit (inserter merges run
    in the writers): `scratch` holds each writer's largest."""

    def __init__(self, ctx: Ctx, t: str, n: int, rows: int, rate: int = 200):
        from . import corpus

        self.ctx, self.t, self.stop, self.errors = ctx, t, threading.Event(), []
        self.scratch: list[int | None] = [None] * n
        self.pool = corpus.synthetic(writes.POOL, seed=ctx.seed * 1000 + 900)
        self.threads = [threading.Thread(target=self._go, args=(w, n, rows, rate), daemon=True) for w in range(n)]

    def _go(self, w: int, n: int, rows: int, rate: int) -> None:
        try:
            with self.ctx.connect(f"writer{w}") as c:
                rng, k, next_id = random.Random(w), 0, 10_000_000 + w
                while not self.stop.is_set():
                    ids = list(range(next_id, next_id + n * 10, n))
                    next_id += n * 10
                    with c.transaction():
                        c.execute(f"INSERT INTO {self.t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])",
                                  [ids, [self.pool[(k * 10 + j) % len(self.pool)] for j in range(10)]])
                        c.execute(f"DELETE FROM {self.t} WHERE id = %s", [rng.randrange(rows)])
                    if (sp := scratch_peak(c, self.ctx.have)) is not None:
                        self.scratch[w] = max(self.scratch[w] or 0, sp)
                    k += 1
                    self.stop.wait(10 / rate)
        except Exception as e:  # noqa: BLE001 - raised on exit
            self.errors.append(f"writer {w}: {e!r}")
            self.stop.set()

    def __enter__(self):
        for th in self.threads:
            th.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for th in self.threads:
            th.join()
        if self.errors and exc[0] is None:
            raise RuntimeError("; ".join(self.errors))


def _merge_lock_wait(c, have) -> float | None:
    if "backend_merges" not in have:
        return None
    return float(writes._cols(c.execute("SELECT merge_lock_wait_ms FROM bitbm25.backend_merges()"))["merge_lock_wait_ms"])


def _operation(c, kind: str, t: str, i: int, opts: list[str]) -> float:
    s = time.perf_counter()
    if kind == "vacuum":
        c.execute(f"VACUUM {t}")
        return time.perf_counter() - s
    if kind == "cic":
        c.execute(f"CREATE INDEX CONCURRENTLY {t}_cic{i} ON {t} USING bitbm25 ({index_columns('body', opts)}){' WITH (' + ', '.join(opts) + ')' if opts else ''}")
        took = time.perf_counter() - s
        c.execute(f"DROP INDEX {t}_cic{i}")
        return took
    c.execute(f"REINDEX INDEX CONCURRENTLY {t}_idx")
    return time.perf_counter() - s


def cmd_vacuum(ctx: Ctx) -> dict:
    """During a write phase: manual VACUUMs, CREATE INDEX CONCURRENTLY and REINDEX INDEX
    CONCURRENTLY in a seeded order, each in a session reading its own merge_lock_wait_ms delta
    (W0: not observed; its waits are 0 by construction)."""
    t, p = "wp_vac", ctx.p
    rows = 20_000 if ctx.smoke else 500_000
    with ctx.connect("vacuum-setup") as c:
        table(c, t)
        _fill(c, t, rows, ctx.seed)
        create_index(c, t, ctx.index_options([]))
        ctx.read_back(c, t)
        c.execute(f"VACUUM ANALYZE {t}")
    out = {k: [] for k in ("vacuum", "cic", "reindex")}
    opts = ctx.index_options([])
    with Writers(ctx, t, p["writers"], rows):
        time.sleep(min(10, p["seconds"] / 3))
        plan = ["vacuum"] * p["vacuums"] + ["cic"] * p["cic"] + ["reindex"] * p["reindex"]
        random.Random(ctx.seed).shuffle(plan)
        for i, kind in enumerate(plan):
            with ctx.connect(f"{kind}{i}") as c:
                w0 = _merge_lock_wait(c, ctx.have)
                took = _operation(c, kind, t, i, opts)
                w1 = _merge_lock_wait(c, ctx.have)
                out[kind].append({"s": took, "merge_lock_wait_ms": None if w0 is None else w1 - w0})

    def waits(v, p_):
        xs = [x["merge_lock_wait_ms"] for x in v if x["merge_lock_wait_ms"] is not None]
        return pct(xs, p_)

    return {"operations": out, "summary": {k: {"s": [x["s"] for x in v], "wait_p50_ms": waits(v, 50), "wait_p99_ms": waits(v, 99)} for k, v in out.items()}}


def cmd_widevacuum(ctx: Ctx) -> dict:
    """A jsonb index grown to `paths` paths with `segments` flushed segments and `deleted` of its
    rows deleted: VACUUM's time, the segments and exclusions it leaves, the read p50 after."""
    t, p = "wp_wide", ctx.p
    rng = random.Random(ctx.seed)
    with ctx.connect("widevacuum") as c:
        table(c, t, "meta jsonb")
        create_index(c, t, ctx.index_options([], MIN_THRESHOLD), column="meta")
        ctx.read_back(c, t)
        c.execute(f"INSERT INTO {t} (id, meta) VALUES (0, %s::jsonb)", [json.dumps({f"k{j}": "grow" for j in range(p["paths"])})])
        n, base = 1, segments(c, ctx, t)
        while segments(c, ctx, t) < base + p["segments"]:
            with c.transaction():
                for _ in range(p["rows_per_segment"] // 10):
                    c.execute(f"INSERT INTO {t} (id, meta) SELECT g, %s::jsonb FROM generate_series(%s, %s) g", [_doc(rng, p["paths"], 12), n, n + 9])
                    n += 10
            if n > 50 * p["segments"] * p["rows_per_segment"]:
                raise RuntimeError(f"widevacuum: {n} rows made {segments(c, ctx, t) - base} of {p['segments']} segments")
        c.execute(f"DELETE FROM {t} WHERE id %% 10 < %s", [round(p["deleted"] * 10)])
        s = time.perf_counter()
        c.execute(f"VACUUM {t}")
        took = time.perf_counter() - s
        i = info(c, t)
        reads = []
        for k in range(200):
            s2 = time.perf_counter_ns()
            c.execute(f"SELECT id FROM {t} WHERE meta->>%s ==> %s", [f"k{k % p['paths']}", f"w{k % 50}"]).fetchall()
            reads.append((time.perf_counter_ns() - s2) / 1000)
    return {"vacuum_s": took, "segments_left": i["segments"]["count"], "exclusions_left": i["segments"]["excluded"], "read_p50_us": pct(reads, 50),
            "rows": n}


# ---- waits (R29) ----


def holds(n: int, seed: int) -> list[tuple[int, int]]:
    """The seeded schedule: hold ms in 1-50 (a quarter at 1 ms), reacquire 0 for half the events
    and 3 for the rest (competing holders); the same on both binaries."""
    rng = random.Random(seed)
    return [(1 if rng.random() < 0.25 else rng.randint(1, 50), 0 if k % 2 == 0 else 3) for k in range(n)]


def _blocked(c, pid: int, index_oid: int) -> bool:
    """W0: an ungranted page lock on the index's page 0; head: the structure lock's wait event."""
    r = c.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted AND locktype = 'page' AND relation = %s AND page = 0) "
                  "OR EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = %s AND wait_event = 'Bitbm25StructureLock')", [pid, index_oid, pid]).fetchone()
    return bool(r[0])


def _wait_event(ctx: Ctx, path: str, t: str, k: int, hold_ms: int, reacquire: int, statement) -> writes.WaitEvent:
    """One event: the driver holds advisory lock `key`; the helper takes the structure lock and
    blocks on the advisory lock; the waiter's statement (`statement(conn)`, returning its own start)
    is confirmed blocked; after `hold_ms` the driver releases, the helper records its release."""
    key = 7_000_000 + k
    with ctx.connect("driver") as d, ctx.connect("helper") as h, ctx.connect("waiter") as w:
        oid = int(d.execute("SELECT %s::regclass::oid", [f"{t}_idx"]).fetchone()[0])
        wpid = int(w.execute("SELECT pg_backend_pid()").fetchone()[0])
        hpid = int(h.execute("SELECT pg_backend_pid()").fetchone()[0])
        before = writes._cols(w.execute("SELECT * FROM bitbm25.measure_waits()"))
        d.execute("SELECT pg_advisory_lock(%s)", [key])
        got: dict = {}

        def hold():
            got["release"] = float(h.execute("SELECT bitbm25.measure_hold_structure_lock(%s::regclass, %s, %s)", [f"{t}_idx", key, reacquire]).fetchone()[0])

        def wait():
            got["start"] = statement(w)
            got["completion"] = time.time()

        th = threading.Thread(target=hold)
        th.start()
        deadline = time.monotonic() + 10
        while not d.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND locktype = 'advisory' AND NOT granted)", [hpid]).fetchone()[0]:
            if time.monotonic() > deadline:
                raise RuntimeError("waits: the helper never blocked on the advisory lock")
            time.sleep(0.001)
        tw = threading.Thread(target=wait)
        tw.start()
        confirmed, deadline = False, time.monotonic() + 10
        while time.monotonic() < deadline and tw.is_alive():
            if _blocked(d, wpid, oid):
                confirmed = True
                break
            time.sleep(0.001)
        time.sleep(hold_ms / 1000)
        d.execute("SELECT pg_advisory_unlock(%s)", [key])
        th.join()
        tw.join()
        after = writes._cols(w.execute("SELECT * FROM bitbm25.measure_waits()"))
    return writes.WaitEvent(path, got["start"], got["completion"], got["release"], confirmed, int(after["wait_us"]) - int(before["wait_us"]))


def cmd_waits(ctx: Ctx) -> dict:
    """R29's matched contention, one schedule per path: the 4x threshold wait (the waiter inserts
    while the lock is held until an insert blocks at 4x the threshold: that one, which then flushes,
    is the event's statement), descriptor::extend (a new jsonb path), and the inserter merge's
    publication wait (m on, from Task 10; skipped before)."""
    if "measure_hold_structure_lock" not in ctx.have:
        raise SystemExit(f"waits needs measure_hold_structure_lock: a measure build (w0m or head-m), not {ctx.binary}")
    schedule, events = holds(ctx.p["events"], ctx.seed), []
    t, tj = "wp_waits", "wp_waits_j"
    with ctx.connect("waits-setup") as c:
        table(c, t)
        create_index(c, t, ctx.index_options([], MIN_THRESHOLD))
        ctx.read_back(c, t)
        table(c, tj, "meta jsonb")
        create_index(c, tj, ctx.index_options([], NO_FLUSH), column="meta")
    big, n = "x " * 2_000, [0]

    def threshold_stmt(w) -> float:
        while True:
            n[0] += 1
            f0 = flushes(w, ctx.have)
            s = time.time()
            w.execute(f"INSERT INTO {t} (id, body) VALUES (%s, %s)", [n[0], big + str(n[0])])
            if flushes(w, ctx.have) > f0:  # no flush can run while the lock is held: this one waited
                return s

    def extend_stmt(w, k) -> float:
        s = time.time()
        w.execute(f"INSERT INTO {tj} (id, meta) VALUES (%s, %s::jsonb)", [k, json.dumps({f"new{k}": "w"})])
        return s

    for k, (hold_ms, re_) in enumerate(schedule):
        events.append(_wait_event(ctx, "threshold", t, k, hold_ms, re_, threshold_stmt))
    for k, (hold_ms, re_) in enumerate(schedule):
        events.append(_wait_event(ctx, "extend", tj, 10_000 + k, hold_ms, re_, lambda w, k=k: extend_stmt(w, k)))
    skipped = None if (ctx.tuple_ and ctx.tuple_.merge and "backend_merges" in ctx.have) else "publication: needs merge_on_insert and backend_merges (Task 10)"
    rows = writes.waits_rows(events)
    return {"events": [e._asdict() for e in events], "rows": rows, "skipped": skipped,
            "invalid": next((f"{p}: over 10% of waiters unconfirmed" for p, r in rows.items() if r["run_invalid"]), None)}


# ---- outcomes (m on) ----


def cmd_outcomes(ctx: Ctx) -> dict:
    """Inserter-merge outcomes reached deliberately; each statement timed, its backend_merges()
    delta read after it (in a new statement when it aborted: the counters survive the abort). An
    outcome the schedule must reach and didn't is listed missing, never zero. On W0 the same
    schedule runs and each statement's backend_flushes() delta is read: R28's baseline is W0's
    flushing statements."""
    w0 = ctx.binary in writes.W0_KINDS
    if not w0 and ("backend_merges" not in ctx.have or not (ctx.tuple_ and ctx.tuple_.merge)):
        raise SystemExit(f"outcomes needs backend_merges and merge_on_insert on (head@T11 with --tuple a,r,on,t), or W0, not {ctx.binary}")
    t, out = "wp_out", {}
    with ctx.connect("outcomes") as c:
        table(c, t)
        create_index(c, t, ctx.index_options([], MIN_THRESHOLD))
        ctx.read_back(c, t)

        def stmt(name, sql, args=(), timeout_ms=None):
            before = writes.observe_txn(c, ctx.have)
            s, err = time.perf_counter(), None
            try:
                if timeout_ms:
                    c.execute(f"SET statement_timeout = {int(timeout_ms)}")
                c.execute(sql, list(args))
            except Exception as e:  # noqa: BLE001 - interrupted is an outcome
                err = repr(e)
            finally:
                c.execute("SET statement_timeout = 0")
            ms = (time.perf_counter() - s) * 1000
            after = writes.observe_txn(c, ctx.have)
            out.setdefault(name, []).append({"ms": ms, "delta": writes._delta(before, after, "merges"), "flushes": writes._delta(before, after, "flushes"),
                                             "error": err})

        big = "y " * 4_000
        for i in range(400):  # merged and no_run: ordinary flushes and their merges
            stmt("ordinary", f"INSERT INTO {t} (id, body) VALUES (%s, %s)", [i, big + str(i)])
        for i in range(ctx.p["operations"]):  # interrupted: a statement timeout inside a flush's merge
            lo = 100_000 + i * 200
            stmt("timeout", f"INSERT INTO {t} (id, body) SELECT g, %s || g FROM generate_series(%s, %s) g", [big, lo, lo + 199],
                 timeout_ms=random.Random(i).randint(5, 200))
    if w0:
        flushing = sum(1 for v in out.values() for x in v if (x["flushes"] or 0) > 0)
        return {"statements": out, "flushing": flushing, "reached": None, "missing": None, "refused": None, "errored": None, "attempts": None}
    total = lambda o: sum((x["delta"] or {}).get(o, 0) for v in out.values() for x in v)
    reached = {o: total(o) for o in writes.OUTCOMES}
    return {"statements": out, "reached": reached, "missing": [o for o, n in reached.items() if n == 0], "refused": total("refused"), "errored": total("errored"),
            "attempts": total("attempts")}


# ---- neighbours ----


def cmd_neighbours(ctx: Ctx) -> dict:
    """The default's neighbours (R17), each on this script's neighbour rows (single-row statements
    for `standard` under the threshold policy, the static list, one manual VACUUM, COPY); the goal
    run and the reads during inserts are writes.sh's, with the same overrides. W0 runs each
    neighbour's reuse, threshold and options (it has neither switch)."""
    if ctx.tuple_ is None:
        raise SystemExit("neighbours: --tuple names the default whose neighbours run")
    out = []
    for nb in tuples.neighbours(ctx.tuple_):
        t = nb.tuple_
        if ctx.binary in writes.W0_KINDS:
            t = tuples.Tuple(False, t.reuse, False, t.threshold_mb)
        on = lambda b: "on" if b else "off"
        sub = argparse.Namespace(**{**vars(ctx.a), "tuple": f"{on(t.analyzed)},{on(t.reuse)},{on(t.merge)},{t.threshold_mb:g}", "options": nb.options})
        rec = {"neighbour": tuples.name_of(nb.tuple_), "options": nb.options}
        for cmd in ("policy", "static", "copy", "vacuum"):
            sub.command = cmd
            sctx = Ctx(sub)
            if cmd == "vacuum":
                sctx.p.update(vacuums=1, cic=0, reindex=0)
            rec[cmd] = {"command": cmd, "binary": ctx.binary, "tuple": sub.tuple, "options": nb.options, "smoke": ctx.smoke, **HANDLERS[cmd](sctx),
                        "settings": sctx.settings}
        out.append(rec)
    return {"default": tuples.name_of(ctx.tuple_), "neighbours": out}


# ---- concurrent ----


def _concurrent_writer(dsn: str, tuple_, opts: list[str], w: int, share: int, seconds: float, rows: list[str], q):
    """One concurrent writer: its own table and index, `share` rows in 10-row transactions (equal
    work, I19), stopping at `seconds` if it hasn't finished (the run is then incomplete); its
    footprint after its first row and its lifetime peak."""
    from . import footprint

    try:
        c = writes._connect_as(dsn, f"cwriter{w}", tuple_)
        t = f"wp_conc{w}"
        table(c, t)
        create_index(c, t, opts)
        pid = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
        c.execute(f"INSERT INTO {t} (id, body) VALUES (0, %s)", [rows[0]])
        base = footprint.footprint(pid)[0]
        end, k = time.monotonic() + seconds, 1
        while k <= share and time.monotonic() < end:
            with c.transaction():
                c.execute(f"INSERT INTO {t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [list(range(k, k + 10)), [rows[(k + j) % len(rows)] for j in range(10)]])
            k += 10
        peak = footprint.footprint(pid)[1]
        c.close()
        q.put((w, base, peak, k - 1, None))
    except Exception as e:  # noqa: BLE001 - raised by the parent
        q.put((w, None, None, 0, repr(e)))


def cmd_concurrent(ctx: Ctx) -> dict:
    """`writers` writers, each on its own table and index with the tuple's options, each committing
    the same share of rows (equal work, I19) under a time cap that marks the run incomplete: each
    one's footprint delta and lifetime peak, and their sums (against W0 plus the budget, the safety
    ceiling, and against unadjusted W0, the direct cost, R27)."""
    import multiprocessing as mp

    p, mpc = ctx.p, mp.get_context("spawn")
    rows = writepath_rows.rows("english", 2_000, seed=ctx.seed)
    opts = ctx.index_options([])
    q = mpc.Queue()
    procs = [mpc.Process(target=_concurrent_writer, args=(ctx.dsn, ctx.tuple_, opts, w, p["rows"], p["seconds"], rows, q)) for w in range(p["writers"])]
    for pr in procs:
        pr.start()
    got = [q.get(timeout=p["seconds"] + 600) for _ in procs]
    for pr in procs:
        pr.join()
    if errors := [e for *_, e in got if e]:
        raise RuntimeError("concurrent: " + "; ".join(errors))
    with ctx.connect("concurrent") as c:
        mwm = c.execute("SELECT setting::bigint * 1024 FROM pg_settings WHERE name = 'maintenance_work_mem'").fetchone()[0]
        ctx.read_back(c, "wp_conc0")
    each = [{"writer": w, "delta": peak - base, "peak": peak, "rows": done} for w, base, peak, done, _ in sorted(got)]
    incomplete = any(x["rows"] < p["rows"] for x in each)
    return {"each": each, "summed_delta": sum(x["delta"] for x in each), "summed_peak": sum(x["peak"] for x in each), "maintenance_work_mem": mwm,
            "share": p["rows"], "incomplete": incomplete, "invalid": "incomplete equal work: a writer hit the time cap" if incomplete else None}


# ---- disk ----


def _data_dir(c) -> str:
    return c.execute("SHOW data_directory").fetchone()[0]


def _leftovers(data: str) -> dict:
    tmp = os.path.join(data, "base", "pgsql_tmp")
    scratch = [n for n in (os.listdir(tmp) if os.path.isdir(tmp) else []) if ".bitbm25." in n]
    unpublished = [os.path.join(r, f) for r, _, fs in os.walk(os.path.join(data, "bitbm25_cache")) for f in fs if ".tmp" in f]
    return {"scratch": scratch, "unpublished": unpublished}


def cmd_disk(ctx: Ctx) -> dict:
    """Peak scratch during a write run with merges, measured on the processes that merge
    (measure_scratch_peak, every scratch file's growth counted where it is written): the manual
    VACUUMs run every `vacuum_every_s` on their own connection, each read right after it, and the
    writers (inserter merges, head with merge_on_insert), each after its commits. The table has
    autovacuum off, so no autovacuum merge is outside the meter. The per-process high-waters are the
    server's only where merges never overlap: true on W0 and with merge_on_insert off (VACUUMs one
    at a time); with it on, writers merge concurrently and the record says the peak isn't
    server-wide (a server-wide meter is the head side's to add). The 1 s filesystem sample is kept as
    a cross-check. Then the cache after the final VACUUM; VACUUMs cancelled at random points leaving
    no scratch or unpublished cache file; a pooled writer-only backend's mapped storage after each
    VACUUM (C18), on both sides where measure_mappings exists. Where the binary has the server-wide meter
    (measure_scratch_server: both measure binaries at Task 10) the peak is the server's instead, reset on its own
    session before the write phase and read after every writer and VACUUM stopped, so concurrent inserter merges
    count together; the per-process high-waters stay as a cross-check."""
    t, p = "wp_disk", ctx.p
    server = "measure_scratch_server" in ctx.have
    rows = 20_000 if ctx.smoke else 200_000
    with ctx.connect("disk") as c:
        table(c, t)  # autovacuum off for this table
        _fill(c, t, rows, ctx.seed)
        create_index(c, t, ctx.index_options([], MIN_THRESHOLD))
        ctx.read_back(c, t)
        data = _data_dir(c)
    cache, fs, stop = os.path.join(data, "bitbm25_cache"), [], threading.Event()

    def sample():
        while not stop.wait(writes.SAMPLE_S):
            fs.append({"cache": writes._dir_bytes(cache), "scratch": writes._dir_bytes(os.path.join(data, "base", "pgsql_tmp"), ".bitbm25.")})

    th = threading.Thread(target=sample, daemon=True)
    th.start()
    vacuums: list[int | None] = []
    meter, after = ctx.connect("disk-meter") if server else contextlib.nullcontext(), None
    try:
        with meter:
            if server:
                scratch_server(meter, True)  # quiescent: the index is built and no writer has started
            with Writers(ctx, t, p["writers"], rows) as wr, ctx.connect("disk-vacuum") as v:
                end = time.monotonic() + p["seconds"]
                while time.monotonic() < end:
                    time.sleep(min(p["vacuum_every_s"], max(0.0, end - time.monotonic())))
                    v.execute(f"VACUUM {t}")
                    vacuums.append(scratch_peak(v, ctx.have))
                writers_peak = list(wr.scratch)
            if server:
                after = scratch_server(meter, False)  # every writer and VACUUM has stopped
    finally:
        stop.set()
        th.join()
    measured = [x for x in vacuums + writers_peak if x is not None]
    peak_scratch = after["peak"] if after else max(measured) if "measure_scratch_peak" in ctx.have and measured else None
    concurrent = not server and ctx.binary not in writes.W0_KINDS and bool(ctx.tuple_ and ctx.tuple_.merge)
    with ctx.connect("disk-after") as c:
        c.execute(f"VACUUM {t}")
        cache_after = writes._dir_bytes(cache)
        rng = random.Random(ctx.seed)
        for _ in range(p["cancelled"]):
            c.execute(f"SET statement_timeout = {rng.randint(5, 300)}")
            try:
                c.execute(f"VACUUM {t}")
            except Exception:  # noqa: BLE001, S110 - the cancellation is the point
                pass
            c.execute("SET statement_timeout = 0")
    left = _leftovers(data)
    mapped, sessions = None, None
    if "measure_mappings" in ctx.have:
        mapped, sessions = [], {"writer": [], "reader": [], "vacuum": []}
        with ctx.connect("pooled") as w, ctx.connect("vacuumer") as v, ctx.connect("mapped-reader") as rd:
            for k in range(p["cycles"]):
                lo = 60_000_000 + k * 100
                w.execute(f"INSERT INTO {t} (id, body) SELECT g, %s || g FROM generate_series(%s, %s) g", ["cycle " * 200, lo, lo + 99])
                v.execute(f"VACUUM {t}")
                rd.execute(writes.TOP10.format(t=t), ["cycle"]).fetchall()  # the reader maps what the VACUUM published
                mapped.append(writes.mappings(w, ctx.have, t))
                # the row's statistic is the largest session's sample, unlinked bytes included (C18)
                for who, conn in (("writer", w), ("reader", rd), ("vacuum", v)):
                    m = writes.mappings(conn, ctx.have, t)
                    sessions[who].append(int(m["mapped_bytes"]) + int(m.get("unlinked_bytes") or 0))
    return {"scratch_peak": peak_scratch, "scratch_by": {"vacuums": vacuums, "writers": writers_peak}, "scratch_server_wide": not concurrent,
            "scratch_live_after": after["live"] if after else None,
            "scratch_scope": ("the server-wide meter (measure_scratch_server): every process's scratch, reset before the write phase" if server
                              else "per-process high-water of concurrent inserter merges: not the server's (needs a server-wide meter on head)" if concurrent
                              else "the manual VACUUMs' own high-water, one at a time; autovacuum off for this table"),
            "fs_peak_cache": max((x["cache"] for x in fs), default=None), "fs_peak_scratch": max((x["scratch"] for x in fs), default=None),
            "cache_after_vacuum": cache_after, "orphans": len(left["scratch"]) + len(left["unpublished"]), "orphan_files": left, "cancelled": p["cancelled"],
            "mappings": mapped, "mapped_after_last_vacuum": mapped[-1] if mapped else None, "mapped_sessions": sessions}


HANDLERS = {
    "insert": lambda ctx: cmd_single(ctx, "insert"), "update": lambda ctx: cmd_single(ctx, "update"), "upsert": lambda ctx: cmd_single(ctx, "upsert"),
    "firstuse": cmd_firstuse, "sparse": cmd_sparse, "copy": cmd_copy, "build": cmd_build, "static": cmd_static, "policy": cmd_policy,
    "vacuum": cmd_vacuum, "widevacuum": cmd_widevacuum, "waits": cmd_waits, "outcomes": cmd_outcomes, "neighbours": cmd_neighbours,
    "concurrent": cmd_concurrent, "disk": cmd_disk, "release_paths": releasepaths.run_case, "reader_release": readerpaths.cmd_reader_release,
    "extending_readers": readerpaths.cmd_extending_readers, "cold_race": releasepaths.run_case,
}
assert set(HANDLERS) == set(COMMANDS)


def ceiling_identity(command: str, rec: dict, labels: dict, seed: int) -> dict | None:
    """A declared ceiling run's identity (tuples.CEILING_RUNS, C23): the command and its case as workload and variant, its seed, the
    fsync it read, and the caller's `repetition` and `build` (the release digest) labels; None for an undeclared run or without them."""
    variant = (rec.get("evidence") or {}).get("case")
    declared = any(s.workload == command and s.variant == variant for s in tuples.CEILING_RUNS)
    if not declared or not str(labels.get("repetition", "")).isdigit() or not labels.get("build") or "fsync" not in rec:
        return None
    return {"workload": command, "variant": variant, "seed": seed, "fsync": rec["fsync"], "build": labels["build"], "repetition": int(labels["repetition"])}


def main(argv: list[str] | None = None) -> int:
    a = parse(sys.argv[1:] if argv is None else argv)
    ctx = Ctx(a)
    started = time.time()
    rec = HANDLERS[a.command](ctx)
    labels = dict(kv.partition("=")[::2] for kv in a.label.split(",") if kv)
    if (rid := ceiling_identity(a.command, rec, labels, a.seed)) is not None:
        rec = {**rec, "run_id": rid}
    rec = {"command": a.command, "binary": a.binary, "tuple": a.tuple, "schedule": a.schedule or a.tuple, "options": a.options, "smoke": a.smoke, "params": ctx.p, "seed": a.seed,
           "settings": ctx.settings, "labels": labels, "commit": a.commit, "started": started, "ended": time.time(), **rec}
    text = json.dumps(rec, indent=2, default=str)
    with open(a.out, "w") as f:
        f.write(text + "\n")
    print(text if len(text) < 4000 else text[:4000] + "\n...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
