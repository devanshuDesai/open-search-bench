"""What splitting an index over shards costs its block skipping.

    uv run python -m bench.split --dsn postgresql://... --data data/paradedb-wikipedia [--rows N] [--out PATH]
    [BENCH_DOCKER=podman] [BENCH_LOCK_DIR=...] uv run python -m bench.split --docker --commit <ours, short> --data ... \\
        [--shards 8,32,128] [--rounds 5] [--server-setting NAME=VALUE ...] [--out PATH]

A top-10 search skips a block of rows that can't beat the 10th-best score so far. One index has one
such score; S servers have S, each starting from nothing. For each number of shards S the same rows
are searched as

- `whole`: one table, one segment;
- `shared`: one table whose index has S segments of random rows, searched in turn under one score to
  beat: what splitting costs by itself, and the best that passing the score between servers could do;
- `apart`: S tables with an index each (hash partitions of the id), each searched alone for its top
  10, the results merged here: what S servers would do;
- `parent` and `parent, global`: the same S tables through their partitioned parent, with each
  partition's own statistics and with `bitbm25.partition_statistics = global`.

`deep` asks the whole index for its top 10 x S: S shards together must find about as many rows.

The work (rows and blocks scored, blocks skipped by bound: EXPLAIN (ANALYZE)'s counters, summed over
the shards) doesn't depend on the machine's load, and is the result to trust. Times are taken inside
the server, a statement at a time, so no round trip is counted: `total_ms` sums the shards (processor
time spent), `slowest_ms` is the slowest shard's (the wait, before any network). A shard here is S
times smaller than the whole, so more of it fits the processor's caches than on a server filled with
its share of a larger table.

`shared` and `parent, global` must return the whole index's scores; `apart` and `parent` score with
their own statistics, and `share` says how much of the whole index's top 10 they return. Every
statement runs a generic plan with `enable_sort` off (over a small shard the planner may prefer to
sort every match, which skips nothing), and the plan must read rows in score order. Anything else
stops the run.
"""

import argparse
import heapq
import json
import pathlib
import statistics
import sys
import time
import traceback

K = 10
SHARDS = (8, 32, 128)
ROUNDS = 5  # fewer give no verdict
PASSES = 3  # over every text, a round
LEAST_GAP = 0.05  # between the medians
NO_DIFFERENCE = "no measurable difference"
TOP = "SELECT id, bitbm25.score(ctid) FROM {t} WHERE body ==> {q} ORDER BY bitbm25.score(ctid) DESC LIMIT {k}"
COUNT = "SELECT count(*) FROM {t} WHERE body ==> {q}"
COUNTERS = {"rows": "Rows Scored", "blocks": "Blocks Scored", "skipped": "Blocks Skipped By Bound", "segments": "Segments"}
SESSION = ("SET plan_cache_mode = force_generic_plan", "SET enable_sort = off", "SET max_parallel_workers_per_gather = 0", "SET jit = off", "SET statement_timeout = 0")
WHOLE = "split_whole"


class Stop(RuntimeError):
    """What ends the run: its figures wouldn't answer the question."""


# ---- rules, without a server ----


def _nodes(node: dict):
    yield node
    for child in node.get("Plans", ()):
        yield from _nodes(child)


def work(plan: list, ordered: bool = False) -> dict:
    """A plan's engine counters, summed over its bitbm25 scans. `ordered`: the plan must read each of
    them in score order and sort nothing."""
    nodes = list(_nodes(plan[0]["Plan"]))
    scans = [n for n in nodes if n.get("Custom Plan Provider", "").startswith("bitbm25")]
    if not scans:
        raise Stop(f"no bitbm25 scan in the plan: {[n['Node Type'] for n in nodes]}")
    if ordered:
        if any("Sort" in n["Node Type"] for n in nodes):
            raise Stop("the plan has a Sort: it doesn't stop early")
        if any("score DESC" not in str(n.get("Sort Keys")) for n in scans):
            raise Stop("a scan doesn't read its rows in score order")
    missing = [v for v in COUNTERS.values() if any(v not in n for n in scans)]
    if missing:
        raise Stop(f"the plan lacks {', '.join(missing)}")
    return {k: sum(n[v] for n in scans) for k, v in COUNTERS.items()}


def merge(shards: list[list[tuple]]) -> list[tuple]:
    """The best K rows (id, score) of every shard's own."""
    return heapq.nlargest(K, (row for rows in shards for row in rows), key=lambda row: row[1])


def share(got: list[tuple], whole: list[tuple]) -> float:
    """How much of the whole index's top K `got` holds; `whole` is longer than K, so that a row
    tied with the K-th counts as right."""
    if not whole:
        return 1.0
    want = min(K, len(whole))
    right = {i for i, s in whole if s >= whole[want - 1][1]}
    return sum(i in right for i, _ in got[:want]) / want


def same_scores(got: list[tuple], want: list[tuple], arm: str, text: str) -> None:
    if [s for _, s in got] != [s for _, s in want]:
        raise Stop(f"{arm}: other scores than the whole index's for {text!r}: {got[:3]}, not {want[:3]}")


def texts(data: pathlib.Path) -> dict[str, list[str]]:
    """The corpus's own query texts, as OR and as AND."""
    qs = [json.loads(line) for line in open(pathlib.Path(data) / "queries.jsonl")]
    return {kind: [sep.join(q["terms"]) for q in qs if q["kind"] == kind] for kind, sep in (("or", " OR "), ("and", " "))}


def index(table: str, segments: int = 0) -> str:
    """The same index everywhere (`r`, a mixed unique number, is covered in all), but for the segments."""
    split = f", partition_by = 'r', target_segment_count = {segments}" if segments else ""
    return f"CREATE INDEX {table}_i ON {table} USING bitbm25 (body, r) WITH (tokenizer = 'whitespace'{split})"


def times(shards: list[list[float]], n: int) -> dict:
    """Mean ms a query, from each shard's ms of every statement in turn (`n` texts, pass after pass):
    summed over the shards, and of the slowest shard."""
    per = [[statistics.fmean(ms[k::n]) for k in range(n)] for ms in shards]
    return {"total_ms": statistics.fmean(map(sum, zip(*per))), "slowest_ms": statistics.fmean(map(max, zip(*per)))}


def verdict(a: list[float], b: list[float]) -> str:
    """Times `a` against `b`, a round each: only if every round agrees and the medians are LEAST_GAP apart."""
    if min(len(a), len(b)) < ROUNDS:
        return f"not judged: {min(len(a), len(b))} of {ROUNDS} rounds"
    if abs(statistics.median(a) - statistics.median(b)) < LEAST_GAP * statistics.median(b):
        return NO_DIFFERENCE
    slower = [x > y for x, y in zip(a, b)]
    return "slower" if all(slower) else "faster" if not any(slower) else NO_DIFFERENCE


def rotated(names: list, n: int) -> list:
    n %= len(names)
    return names[n:] + names[:n]


# ---- with one ----


def connect(dsn: str, *settings: str):
    import psycopg

    c = psycopg.connect(dsn, autocommit=True, prepare_threshold=None)
    for s in (*SESSION, *settings):
        c.execute(s)
    return c


def bodies(data: pathlib.Path, limit: int | None):
    import pyarrow.parquet as pq

    n = 0
    for batch in pq.ParquetFile(pathlib.Path(data) / "corpus.parquet").iter_batches(10_000, columns=["body"]):
        for body in batch.column(0).to_pylist():
            if n == limit:
                return
            yield n, body
            n += 1


def settle(c, table: str, tries: int = 10, wait_s: float = 5) -> None:
    """Vacuums until every page of the table, or of its partitions, is all-visible: a few that aren't
    send a count down its slower path."""
    left = ("SELECT coalesce(sum(c.relpages - c.relallvisible), 0)::bigint FROM pg_class c "
            "WHERE c.oid = %s::regclass AND c.relkind = 'r' OR c.oid IN (SELECT relid FROM pg_partition_tree(%s::regclass) WHERE isleaf)")
    for _ in range(tries):
        c.execute(f"VACUUM ANALYZE {table}")
        if not (n := c.execute(left, [table, table]).fetchone()[0]):
            return
        time.sleep(wait_s)
    raise Stop(f"{table}: {n} pages aren't all-visible after {tries} vacuums")


def _finish(c, table: str, segments: int, want: int) -> dict:
    t = time.perf_counter()
    c.execute(index(table, segments))
    took = time.perf_counter() - t
    settle(c, table)
    c.execute("CHECKPOINT")
    leaves = [r[0] for r in c.execute("SELECT relid::regclass::text FROM pg_partition_tree(%s::regclass) WHERE isleaf", [f"{table}_i"])]
    got = [c.execute("SELECT (bitbm25.index_info(%s::regclass)->'segments'->>'count')::int", [i]).fetchone()[0] for i in leaves or [f"{table}_i"]]
    if got != [want] * len(got):
        raise Stop(f"{table}: {got} segments, not {want} an index")
    print(f"{table}: index built in {took:.0f} s", file=sys.stderr, flush=True)
    return {"build_s": took, "indexes": len(got), "segments": sum(got)}


COLUMNS = "(id bigint NOT NULL, r bigint NOT NULL, body text NOT NULL)"


def load_whole(c, data: pathlib.Path, limit: int | None) -> dict:
    c.execute(f"DROP TABLE IF EXISTS {WHOLE}")
    c.execute(f"CREATE TABLE {WHOLE} {COLUMNS}")
    with c.cursor().copy(f"COPY {WHOLE} FROM STDIN") as cp:
        for i, body in bodies(data, limit):
            cp.write_row((i, i * 2654435761 % 2**32, body))
    c.execute(f"ANALYZE {WHOLE}")
    return _finish(c, WHOLE, 0, 1)


def load_split(c, s: int) -> dict:
    shared, parts = f"split_shared_{s}", f"split_parts_{s}"
    c.execute(f"DROP TABLE IF EXISTS {shared}, {parts}")
    c.execute(f"CREATE TABLE {shared} {COLUMNS}")
    c.execute(f"ALTER TABLE {shared} ALTER r SET STATISTICS 1000")  # the build cuts its ranges at the histogram's steps: 100 by default
    c.execute(f"INSERT INTO {shared} SELECT * FROM {WHOLE}")
    c.execute(f"ANALYZE {shared}")
    c.execute(f"CREATE TABLE {parts} {COLUMNS} PARTITION BY HASH (id)")
    for k in range(s):
        c.execute(f"CREATE TABLE {parts}_{k} PARTITION OF {parts} FOR VALUES WITH (MODULUS {s}, REMAINDER {k})")
    c.execute(f"INSERT INTO {parts} SELECT * FROM {WHOLE}")
    return {"shared": _finish(c, shared, s, s), "parts": _finish(c, parts, 0, 1)}


def arms(s: int) -> dict[str, tuple[list[str], str]]:
    """name: (the tables searched, the statistics setting)."""
    parts = f"split_parts_{s}"
    return {"whole": ([WHOLE], "partition"), "shared": ([f"split_shared_{s}"], "partition"), "apart": ([f"{parts}_{k}" for k in range(s)], "partition"),
            "parent": ([parts], "partition"), "parent, global": ([parts], "global")}


class Arm:
    """One arrangement on a connection of its own, its statements prepared there."""

    def __init__(self, dsn: str, tables: list[str], stats: str):
        self.tables, self.c = tables, connect(dsn, f"SET bitbm25.partition_statistics = {stats}")
        self.ready: set = set()

    def _prepared(self, n: int, k: int) -> str:
        name = f"top_{n}_{k}"
        if name not in self.ready:
            self.c.execute(f"PREPARE {name}(text) AS {TOP.format(t=self.tables[n], q='$1', k=k)}")
            self.ready.add(name)
        return name

    def explain(self, text: str, k: int = K) -> dict:
        import psycopg

        out = dict.fromkeys(COUNTERS, 0)
        for n in range(len(self.tables)):
            sql = psycopg.sql.SQL(f"EXPLAIN (ANALYZE, TIMING OFF, BUFFERS OFF, FORMAT JSON) EXECUTE {self._prepared(n, k)}({{}})").format(text)
            for key, v in work(self.c.execute(sql).fetchone()[0], ordered=True).items():
                out[key] += v
        return out

    def top(self, text: str, k: int = K) -> list[tuple]:
        import psycopg

        got = [self.c.execute(psycopg.sql.SQL(f"EXECUTE {self._prepared(n, k)}({{}})").format(text)).fetchall() for n in range(len(self.tables))]
        return got[0] if len(got) == 1 else merge(got)

    def count(self, text: str) -> int:
        return sum(self.c.execute(COUNT.format(t=t, q="%s"), [text]).fetchone()[0] for t in self.tables)

    def timed(self, what: str, qs: list[str], passes: int) -> list[list[float]]:
        """Each table's ms of every statement, timed in the server by a function whose plan is kept."""
        out = []
        for t in self.tables:
            fn = f"pg_temp.time_{what}_{t}"
            if fn not in self.ready:
                body = TOP.format(t=t, q="q", k=K) if what == "top" else COUNT.format(t=t, q="q")
                self.c.execute(f"""CREATE FUNCTION {fn}(texts text[], passes int) RETURNS float8[] LANGUAGE plpgsql AS $f$
                    DECLARE ms float8[] := '{{}}'; q text; t0 timestamptz;
                    BEGIN
                        FOR pass IN 1..passes LOOP
                            FOREACH q IN ARRAY texts LOOP
                                t0 := clock_timestamp();
                                PERFORM {body.removeprefix("SELECT ")};
                                ms := ms || (extract(epoch FROM clock_timestamp() - t0) * 1000)::float8;
                            END LOOP;
                        END LOOP;
                        RETURN ms;
                    END $f$""")
                self.ready.add(fn)
            out.append(self.c.execute(f"SELECT {fn}(%s, %s)", [qs, passes]).fetchone()[0])
        return out


def _means(rows: list[dict]) -> dict:
    return {k: statistics.fmean(r[k] for r in rows) for k in COUNTERS}


def answers_and_work(on: dict[str, Arm], qs: dict[str, list[str]], s: int) -> dict:
    """Every text once an arm: its work, and its answers checked. Mean figures a query, with the
    rows scored of every text."""
    out = {}
    for kind, words in qs.items():
        rows, shares, deep = {a: [] for a in on}, {a: [] for a in on}, []
        for text in words:
            whole = on["whole"].top(text, 10 * K)
            for name, arm in on.items():
                got = arm.top(text)
                if name in ("shared", "parent, global"):
                    same_scores(got, whole[:K], name, text)
                shares[name].append(share(got, whole))
                rows[name].append(arm.explain(text))
            deep.append(on["whole"].explain(text, K * s))
        out[kind] = {"work": {a: _means(r) for a, r in rows.items()} | {"deep": _means(deep)}, "share": {a: statistics.fmean(x) for a, x in shares.items()},
                     "rows_scored": {a: [x["rows"] for x in r] for a, r in rows.items()} | {"deep": [x["rows"] for x in deep]}}
    for text in qs["or"]:
        want = on["whole"].count(text)
        for name in ("shared", "apart", "parent"):
            if (n := on[name].count(text)) != want:
                raise Stop(f"{name}: counts {n} rows for {text!r}, not {want}")
    return out


def timings(on: dict[str, Arm], qs: dict[str, list[str]], rounds: int) -> dict:
    """`rounds` in rotating order, after a pass that isn't kept. Counts are a control: one pass a
    round, and not twice through the parent, whose counts read no statistics."""
    counted = [a for a in on if a != "parent, global"]
    loads = [("top10 or", "top", qs["or"], PASSES, list(on)), ("top10 and", "top", qs["and"], PASSES, list(on)), ("count or", "count", qs["or"], 1, counted)]
    out = {label: {a: {"total_ms": [], "slowest_ms": []} for a in names} for label, _, _, _, names in loads}
    for n in range(-1, rounds):
        for label, what, words, passes, names in loads:
            for name in rotated(names, n):
                got = times(on[name].timed(what, words, 1 if n < 0 else passes), len(words))
                if n >= 0:
                    for k, v in got.items():
                        out[label][name][k].append(v)
    for by_arm in out.values():
        base = by_arm["whole"]["total_ms"]
        for got in by_arm.values():
            got["total, against whole"], got["slowest shard, against whole"] = verdict(got["total_ms"], base), verdict(got["slowest_ms"], base)
    return out


def run(dsn: str, a, out: dict, save) -> None:
    qs = texts(a.data)
    with connect(dsn) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        out["server"] = c.execute("SELECT version()").fetchone()[0]
        out["tables"]["whole"] = load_whole(c, a.data, a.rows)
        out["rows"] = c.execute(f"SELECT count(*) FROM {WHOLE}").fetchone()[0]
        save()
        for s in a.shards:
            out["tables"][str(s)] = load_split(c, s)
            on = {name: Arm(dsn, tables, stats) for name, (tables, stats) in arms(s).items()}
            try:
                got = out["shards"][str(s)] = answers_and_work(on, qs, s)
                save()
                got["times"] = timings(on, qs, a.rounds)
            finally:
                for arm in on.values():
                    arm.c.close()
                save()
            c.execute(f"DROP TABLE split_shared_{s}, split_parts_{s}")
            print(table(s, got), file=sys.stderr, flush=True)


def table(s: int, got: dict) -> str:
    lines = [f"\n{s} shards", "", "| search | arm | rows scored | against whole | blocks scored | share of the whole's top 10 | total ms | slowest shard ms |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for kind in ("or", "and"):
        w, t = got[kind]["work"], got.get("times", {}).get(f"top10 {kind}", {})
        for name, x in w.items():
            ms = [f"{statistics.median(t[name][k]):.3f}" if t.get(name, {}).get(k) else "" for k in ("total_ms", "slowest_ms")]
            right = f"{got[kind]['share'][name]:.3f}" if name in got[kind]["share"] else ""
            lines.append(f"| top 10 {kind.upper()} | {name} | {x['rows']:.0f} | {x['rows'] / max(w['whole']['rows'], 1e-9):.2f}x | {x['blocks']:.0f} | {right} | {ms[0]} | {ms[1]} |")
    for name, x in got.get("times", {}).get("count or", {}).items():
        lines.append(f"| count OR | {name} | | | | | {statistics.median(x['total_ms']):.3f} | {statistics.median(x['slowest_ms']):.3f} |")
    return "\n".join(lines)


def docker(a, out: dict, save, lock=None, quiet=None) -> None:
    """In a container of ParadeDB's image with ours built in at `a.commit` (its label checked before the
    bench lock), as `bench.writes --pg-search-docker` runs; removed whatever happens."""
    from . import competitors, wave, writes

    competitors.check([writes.PARADEDB], a.commit, competitors.run_cmd)
    with wave._unwinding(), wave.bench_lock(False, lock or wave.LOCK, quiet or wave.QUIET, who="bench.split"):
        box = competitors.Container(competitors.ENGINES[writes.PARADEDB], a.commit, competitors.run_cmd, settings=[*a.server_setting, "max_wal_size=16GB"])
        out |= {"image": box.image, "settings": box.settings}
        box.up()
        try:
            box.ready()
            run(box.dsn("bench"), a, out, save)
        finally:
            box.down()


def _shards(text: str) -> list[int]:
    try:
        got = [int(x) for x in text.split(",")]
    except ValueError:
        got = [0]
    if any(not 2 <= s <= 1000 for s in got):  # the histogram that cuts `shared`'s segments has 1,000 steps
        raise argparse.ArgumentTypeError(f"{text!r}: numbers from 2 to 1000, e.g. 8,32,128")
    return got


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--dsn", help="a server with pg_bitbm25; the tables split_* are made there")
    where.add_argument("--docker", action="store_true", help="a container of ParadeDB's image with ours built in, removed afterwards")
    ap.add_argument("--commit", help="--docker: our extension's commit (short), as the image's label carries it")
    ap.add_argument("--server-setting", action="append", default=[], metavar="NAME=VALUE", help="--docker: a setting of the container's server")
    ap.add_argument("--data", type=pathlib.Path, required=True, help="a prepared dataset: corpus.parquet and queries.jsonl")
    ap.add_argument("--rows", type=int, help="only the first N documents")
    ap.add_argument("--shards", type=_shards, default=list(SHARDS))
    ap.add_argument("--rounds", type=int, default=ROUNDS)
    ap.add_argument("--out", type=pathlib.Path, help="also write the result's JSON here, as it grows")
    a = ap.parse_args(argv)
    if a.docker and not a.commit:
        ap.error("--docker: --commit names our extension's commit, which the image's label must carry")
    return a


def main(argv: list[str] | None = None) -> int:
    a = parse_args(argv)
    out: dict = {"commit": a.commit, "rounds": a.rounds, "passes": PASSES, "tables": {}, "shards": {}}

    def save() -> None:
        if a.out:
            a.out.write_text(json.dumps(out, indent=1) + "\n")

    try:
        docker(a, out, save) if a.docker else run(a.dsn, a, out, save)
    except Exception as e:  # noqa: BLE001 - reported, with what there is
        traceback.print_exc()
        out["stopped"] = repr(e)
    save()
    return int("stopped" in out)


if __name__ == "__main__":
    sys.exit(main())
