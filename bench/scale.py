"""Execution and scale (bitbm25 plan `2026-12-04-execution-scale.md`, Task A10).

Two halves:

- `det-setup` / `det-sql`: the per-piece instruction-count gate (`bench/det/ab.py` over
  single-user backends, `STDIN=<file> postgres --single`). The gate tables (clean, churned,
  `two_field`, `sparse_t`) from synthetic-500000 at 100,000 docs, plus `covered (id, price, body)`
  (index-only output) and `posts` / `authors` with a foreign key (the join's LIMIT hint). The
  judged files leave every switch at its default, off (ruling R3: what the switches' presence
  costs); each `-on` file sets the four `bitbm25.enable_*` switches first, each
  `-enable_<switch>` file that switch alone (head only), recorded for D6.
- Part B's (Task B6): `det-setup` also copies the clean table into `docs_eight`, its index built
  into 8 segments (`target_segment_count`, where the build has it): the `eight-*` files run
  today's top 10 and count there, reported against `docs_bb` on the same side (what 8 segments
  cost today's serial queries).
- Part C's (Task C8), reported on the head: `det-setup` also builds `pc_tenant` (tenant 0 holds 10%
  of the rows, tenants 1-90 1% each) with `partition_by = 'tenant'` and `uc_tenant`, the same rows
  unclustered; `pc_ts`, whose `at` rises with id (`partition_by = 'at'`) and whose `u` holds the same
  instants in another order (both covered); `pc16`, 16 list partitions on `b = id % 16`, each its own
  index. The `pc-*` files run top 10 and count for tenant 7 (1%) and tenant 0 (10%) on both tenant
  tables, top 10 and count under a 10% range of `at` and of `u`, and `pc16`'s top 10 over all 16
  partitions and pruned to one (`b = 3`), under each `bitbm25.partition_statistics` (`pc16g-*`:
  `global`, set once at a file's start). A baseline without `partition_by` or partitioned indexes
  has none of these tables.
- The per-wave gate's (`bench/wave.py --modules bench.scale`): `WAVE_WORKLOADS` (covered-only
  output and the foreign-key join's top 10 over the gate's corpus; the planning of the clean top 10,
  count and the join (EXPLAIN, lead decision 20); Part B's top 10 and count over
  `sc_big`, the corpus repeated to 5,000,000 rows and indexed into 8 segments, with 4 workers and
  serially, and over `sc_eight`, the corpus indexed into 8 segments), `COLD_WORKLOADS` (a restart,
  then `bitbm25.prewarm` of the clean index before the cold queries), `BUILD_WORKLOADS` (Part B's
  `CREATE INDEX` over the corpus with 1, 2 and 4 workers), `PG_SEARCH` (pg_search's counterparts,
  `PG_SEARCH_SETUP` its indexes). Part C's: Part C's tables above over the gate's corpus (`sc_tenant`,
  `sc_untenant`, `sc_ts`, `sc_p16`), the same workloads.

Usage (from the repo root):
    uv run python -m bench.scale det-setup DSN
    uv run python -m bench.scale det-sql DIR
    uv run python -m bench.scale check DSN DIR [judged]
"""

import itertools
import pathlib
import random
import re
import subprocess
import sys

from . import corpus
from .qs_det import N, PLAN_REPS, REPS, _con, _copy, _lit, _queries

SWITCHES = ("enable_read_stream", "enable_index_only", "enable_join_limit_hint", "enable_pending_reuse")
ON = "".join(f"SET bitbm25.{s} = on;\n" for s in SWITCHES)
# each file's copies: as is (the switches off), `-on` (all four), `-<switch>` (that one alone)
VARIANTS = (("", ""), ("-on", ON), *((f"-{s}", f"SET bitbm25.{s} = on;\n") for s in SWITCHES))
AUTHORS = 10_000
TOP = "ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
COVERED = f"SELECT id, price FROM {{t}} WHERE body ==> %s {TOP}"
JOIN = "SELECT p.id, a.name FROM {p} p JOIN {a} a ON a.id = p.author_id WHERE p.body ==> %s ORDER BY bitbm25.score(p.ctid) DESC LIMIT 10"


def _scale_tables(c, docs, p: str = "") -> None:
    """`{p}covered (id, price, body)` with an index covering id and price, and `{p}posts` whose
    `author_id` is a validated NOT NULL foreign key to `{p}authors`, over `docs`; vacuumed, so
    every page is all-visible."""
    rng = random.Random(11)
    c.execute(f"CREATE TABLE {p}covered (id bigint NOT NULL, price int NOT NULL, body text NOT NULL)")
    _copy(c, f"{p}covered", "id, price, body", ((i, rng.randrange(1, 100_000), d) for i, d in enumerate(docs)))
    c.execute(f"CREATE INDEX {p}covered_idx ON {p}covered USING bitbm25 (body, id, price) WITH (tokenizer = 'whitespace')")
    c.execute(f"CREATE TABLE {p}authors (id int PRIMARY KEY, name text NOT NULL)")
    _copy(c, f"{p}authors", "id, name", ((i, f"author {i}") for i in range(AUTHORS)))
    c.execute(f"CREATE TABLE {p}posts (id bigint NOT NULL, author_id int NOT NULL REFERENCES {p}authors, body text NOT NULL)")
    _copy(c, f"{p}posts", "id, author_id, body", ((i, i % AUTHORS, d) for i, d in enumerate(docs)))
    c.execute(f"CREATE INDEX {p}posts_idx ON {p}posts USING bitbm25 (body, id, author_id) WITH (tokenizer = 'whitespace')")
    c.execute(f"VACUUM ANALYZE {p}covered, {p}authors, {p}posts")


# Part C's tables (Task C8). Tenants: 0 every tenth row (10%), 1-90 the rest in runs of ten (1% each).
TENANT_1, TENANT_10 = 7, 0
TENANT = "CASE WHEN id % 10 = 0 THEN 0 ELSE (id / 10) % 90 + 1 END"
T0 = "timestamptz '2020-01-01 00:00+00'"
SPAN = 100_000  # minutes: `ts`'s instants, whatever its rows


def _part_c_tables(c, src: str, n: int, p: str) -> None:
    """`{p}tenant` (`partition_by = 'tenant'`, 16 ranges) and `{p}untenant` (the same rows, one
    index without it); `{p}ts` (`at` = T0 + id * SPAN / n minutes, `partition_by = 'at'`; `u` the
    same instants in another order, id * 7919 mod n for id); `{p}p16` (list partitions on
    `b = id % 16`, an index on the parent: one per partition); from `src (id, body)` of `n` rows, ids
    0..n-1."""
    ws = "tokenizer = 'whitespace'"
    c.execute(f"CREATE TABLE {p}tenant AS SELECT id, ({TENANT})::int AS tenant, body FROM {src}")
    c.execute(f"CREATE TABLE {p}untenant AS SELECT * FROM {p}tenant")
    c.execute(f"CREATE INDEX {p}tenant_idx ON {p}tenant USING bitbm25 (body, tenant) WITH ({ws}, partition_by = 'tenant', target_segment_count = 16)")
    c.execute(f"CREATE INDEX {p}untenant_idx ON {p}untenant USING bitbm25 (body, tenant) WITH ({ws})")
    c.execute(f"""CREATE TABLE {p}ts AS SELECT id, {T0} + id * interval '{SPAN} minutes' / {n} AS at,
        {T0} + ((id * 7919) % {n}) * interval '{SPAN} minutes' / {n} AS u, body FROM {src}""")
    c.execute(f"CREATE INDEX {p}ts_idx ON {p}ts USING bitbm25 (body, at, u) WITH ({ws}, partition_by = 'at', target_segment_count = 16)")
    c.execute(f"CREATE TABLE {p}p16 (id bigint NOT NULL, b int NOT NULL, body text NOT NULL) PARTITION BY LIST (b)")
    for k in range(16):
        c.execute(f"CREATE TABLE {p}p16_{k} PARTITION OF {p}p16 FOR VALUES IN ({k})")
    c.execute(f"INSERT INTO {p}p16 SELECT id, id % 16, body FROM {src}")
    c.execute(f"CREATE INDEX {p}p16_idx ON {p}p16 USING bitbm25 (body, b) WITH ({ws})")
    c.execute(f"VACUUM ANALYZE {p}tenant, {p}untenant, {p}ts, {p}p16")


def _part_c(t: dict) -> dict:
    """{name: SQL with %s for a query} over Part C's tables (`t`: tenant, untenant, ts, p16), the
    10% ranges the middle tenth of SPAN."""
    lo, hi = SPAN * 45 // 100, SPAN * 55 // 100
    rng = lambda col: f"{col} >= {T0} + interval '{lo} minutes' AND {col} < {T0} + interval '{hi} minutes'"
    out = {}
    for tag, tenant in (("t1", TENANT_1), ("t10", TENANT_10)):
        for side, table in (("pb", t["tenant"]), ("un", t["untenant"])):
            out[f"{side}-{tag}-top10"] = f"SELECT id FROM {table} WHERE body ==> %s AND tenant = {tenant} {TOP}"
            out[f"{side}-{tag}-count"] = f"SELECT count(*) FROM {table} WHERE body ==> %s AND tenant = {tenant}"
    for col in ("at", "u"):
        out[f"ts-{col}10-top10"] = f"SELECT id FROM {t['ts']} WHERE body ==> %s AND {rng(col)} {TOP}"
        out[f"ts-{col}10-count"] = f"SELECT count(*) FROM {t['ts']} WHERE body ==> %s AND {rng(col)}"
    out["p16-top10"] = f"SELECT id FROM {t['p16']} WHERE body ==> %s {TOP}"
    out["p16-pruned-top10"] = f"SELECT id FROM {t['p16']} WHERE body ==> %s AND b = 3 {TOP}"
    return out


GLOBAL = "SET bitbm25.partition_statistics = global;\n"
PC = {"tenant": "pc_tenant", "untenant": "pc_untenant", "ts": "pc_ts", "p16": "pc_p16"}
SC = {"tenant": "sc_tenant", "untenant": "sc_untenant", "ts": "sc_ts", "p16": "sc_p16"}
# det files that start with a SET, once (not repeated with the statements)
PREFIX = {f"pc16g-{name}": GLOBAL for name in ("p16-top10", "p16-pruned-top10")}


def det_setup(dsn: str) -> None:
    c = _con(dsn)
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
    docs = list(itertools.islice(corpus.load("synthetic-500000"), N))
    titles = [" ".join(d.split()[:8]) for d in docs]
    rng = random.Random(7)
    sparse = {i for i in range(len(docs)) if rng.random() < 0.05}
    ws = "WITH (tokenizer = 'whitespace')"
    # the gate tables, as qs_det's
    c.execute("CREATE TABLE docs_bb (id bigint PRIMARY KEY, body text NOT NULL)")
    _copy(c, "docs_bb", "id, body", enumerate(docs))
    c.execute(f"CREATE INDEX docs_bb_idx ON docs_bb USING bitbm25 (body) {ws}")
    c.execute("CREATE TABLE docs_churn AS SELECT * FROM docs_bb")
    c.execute("CREATE INDEX docs_churn_idx ON docs_churn USING bitbm25 (body) WITH (tokenizer = 'whitespace', dead_percent_threshold = 0.01)")
    c.execute("UPDATE docs_churn SET body = body WHERE id % 10 = 0")  # gate.py's churn 0.1
    c.execute("SELECT pg_stat_force_next_flush()")
    c.execute("CREATE TABLE two_field (id bigint, title text, body text)")
    _copy(c, "two_field", "id, title, body", ((i, titles[i], d) for i, d in enumerate(docs)))
    c.execute(f"CREATE INDEX two_field_idx ON two_field USING bitbm25 (title, body) {ws}")
    c.execute("CREATE TABLE sparse_t (id bigint, body text, sparse text)")
    _copy(c, "sparse_t", "id, body, sparse", ((i, d, d if i in sparse else None) for i, d in enumerate(docs)))
    c.execute(f"CREATE INDEX sparse_t_idx ON sparse_t USING bitbm25 (body, sparse) {ws}")
    _scale_tables(c, docs)
    # Part B's: the clean table indexed into 8 segments (a build without the option has no copy)
    c.execute("CREATE TABLE docs_eight AS SELECT * FROM docs_bb")
    try:
        with c.transaction():
            c.execute("SET LOCAL maintenance_work_mem = '256MB'")
            c.execute("CREATE INDEX docs_eight_idx ON docs_eight USING bitbm25 (body) WITH (tokenizer = 'whitespace', target_segment_count = 8)")
    except Exception as e:  # noqa: BLE001 (a baseline before the option: reported, not set up)
        print(f"docs_eight: no index ({str(e).splitlines()[0]})")
        c.execute("DROP TABLE docs_eight")
    # Part C's (a baseline without partition_by or partitioned indexes: reported, not set up)
    try:
        _part_c_tables(c, "docs_bb", len(docs), "pc_")
    except Exception as e:  # noqa: BLE001
        print(f"Part C's tables: not set up ({str(e).splitlines()[0]})")
        c.execute("DROP TABLE IF EXISTS pc_tenant, pc_untenant, pc_ts, pc_p16")
    c.execute("VACUUM ANALYZE")
    c.execute("CHECKPOINT")


def judged() -> dict:
    """{name: [statement]}: today's top 10 and count of OR and AND on clean and churned heaps,
    two-field and sparse (each statement once; files repeat them)."""
    out = {}
    for kind, join in (("or", " OR "), ("and", " ")):
        texts = [join.join(t) for t in _queries(kind)]
        for table in ("docs_bb", "docs_churn"):
            side = "clean" if table == "docs_bb" else "churned"
            out[f"top10-{kind}-{side}"] = [f"SELECT id FROM {table} WHERE body ==> {_lit(t)} {TOP};" for t in texts]
            out[f"count-{kind}-{side}"] = [f"SELECT count(*) FROM {table} WHERE body ==> {_lit(t)};" for t in texts]
    ors = [" OR ".join(t) for t in _queries("or")]
    out["two-field-order"] = [f"SELECT id FROM two_field WHERE title ==> {_lit(t)} {TOP};" for t in ors]
    out["two-field-other"] = [f"SELECT id FROM two_field WHERE body ==> {_lit(t)} {TOP};" for t in ors]
    out["sparse"] = [f"SELECT id FROM sparse_t WHERE sparse ==> {_lit(t)} {TOP};" for t in ors]
    return out


def reported() -> dict:
    """{name: [statement]}: covered-only output (all-visible) and the foreign-key join's top 10,
    run with the switches off and (their `-on` files) on; Part B's `eight-*`: today's top 10 and
    count of OR and AND on `docs_eight` (8 segments), against `docs_bb`'s `*-clean`."""
    ors = [" OR ".join(t) for t in _queries("or")]
    out = {
        "covered-only": [COVERED.format(t="covered") % _lit(t) + ";" for t in ors],
        "join-top10": [JOIN.format(p="posts", a="authors") % _lit(t) + ";" for t in ors],
    }
    for kind, join in (("or", " OR "), ("and", " ")):
        texts = [join.join(t) for t in _queries(kind)]
        out[f"eight-top10-{kind}"] = [f"SELECT id FROM docs_eight WHERE body ==> {_lit(t)} {TOP};" for t in texts]
        out[f"eight-count-{kind}"] = [f"SELECT count(*) FROM docs_eight WHERE body ==> {_lit(t)};" for t in texts]
    for name, sql in _part_c(PC).items():
        out[f"pc-{name}"] = [sql % _lit(t) + ";" for t in ors]
        if f"pc16g-{name}" in PREFIX:
            out[f"pc16g-{name}"] = out[f"pc-{name}"]
    return out


# Part C's reported pairs (head against head): (file, against)
PART_C_PAIRS = [
    *((f"pc-pb-{t}-{m}", f"pc-un-{t}-{m}") for t in ("t1", "t10") for m in ("top10", "count")),
    *((f"pc-ts-at10-{m}", f"pc-ts-u10-{m}") for m in ("top10", "count")),
    ("pc-p16-pruned-top10", "pc-p16-top10"),
    ("pc16g-p16-pruned-top10", "pc16g-p16-top10"),
    ("pc16g-p16-top10", "pc-p16-top10"),
]


def det_sql(dirname: str) -> None:
    d = pathlib.Path(dirname)
    d.mkdir(parents=True, exist_ok=True)
    for name, stmts in {**judged(), **reported()}.items():
        plans = [f"EXPLAIN (COSTS OFF) {s}" for s in stmts]
        for suffix, first in VARIANTS:
            first += PREFIX.get(name, "")
            (d / f"{name}{suffix}.sql").write_text(first + "\n".join(stmts * REPS) + "\n")
            (d / f"{name}{suffix}.open.sql").write_text(first + stmts[0] + "\n")
            (d / f"plan-{name}{suffix}.sql").write_text(first + "\n".join(plans * PLAN_REPS) + "\n")
            (d / f"plan-{name}{suffix}.open.sql").write_text(first + plans[0] + "\n")
    for suffix, first in VARIANTS:
        (d / f"build{suffix}.sql").write_text(first + "REINDEX INDEX docs_bb_idx;\n")
        (d / f"build{suffix}.open.sql").write_text(first + "SELECT 1;\n")


def check(dsn: str, dirname: str, which: str = "all") -> None:
    """Every file's opening statement runs with no error (`judged`: the judged files only, which a
    base without the switches can run); with the switches on, covered-only output plans
    `Output From Index` and the join `Join Limit Hint`."""
    d = pathlib.Path(dirname)
    bad = []
    for f in sorted(d.glob("*.open.sql")):
        stem = f.name.removesuffix(".open.sql").removeprefix("plan-")
        if which == "judged" and (stem.endswith("-on") or stem not in {*judged(), "build"}):
            continue
        r = subprocess.run(["psql", dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(f)], capture_output=True, text=True)
        if r.returncode != 0:
            bad.append(f"{f.name}: {r.stderr.strip()[:300]}")
    if which != "judged":
        c = _con(dsn)
        for s in SWITCHES:
            c.execute(f"SET bitbm25.{s} = on")
        for name, want in (("covered-only", "Output From Index"), ("join-top10", "Join Limit Hint")):
            plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN (COSTS OFF) {reported()[name][0]}").fetchall())
            if want not in plan:
                bad.append(f"{name}: no {want!r} in\n{plan}")
        for s in SWITCHES:
            c.execute(f"RESET bitbm25.{s}")
        bad += part_c_plans(c, reported())
    if bad:
        sys.exit("\n".join(bad))
    print("ok")


def part_c_plans(c, files: dict) -> list:
    """Part C's files plan what they're named for: the tenant and `at` filters prune segments
    (`Segments Pruned` above 0) where `un-*` and `u10` prune none, `pc16`'s pruned top 10 scans one
    partition and its other 16."""
    bad = []

    def plan(name, analyze=False):
        opts = "ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF" if analyze else "COSTS OFF"
        return "\n".join(r[0] for r in c.execute(f"EXPLAIN ({opts}) {files[name][0]}").fetchall())

    def pruned(text):
        return sum(int(x) for x in re.findall(r"Segments Pruned: (\d+)", text))

    for name in files:
        if not name.startswith("pc-") or "p16" in name:
            continue
        got = pruned(plan(name, analyze=True))
        want_some = name.startswith(("pc-pb-", "pc-ts-at10"))
        if (got > 0) != want_some:
            bad.append(f"{name}: Segments Pruned {got}")
    for name, scans in (("pc-p16-pruned-top10", 1), ("pc-p16-top10", 16)):
        got = plan(name).count("Custom Scan (bitbm25")
        if got != scans:
            bad.append(f"{name}: {got} bitbm25 scans, not {scans}\n{plan(name)}")
    return bad


# The per-wave gate's: over the gate's corpus (`sc_covered`, `sc_posts`, `sc_authors`), each `%s`
# the dataset's OR query; the switches as the server's defaults set them. Part B's: `sc_big` (the
# corpus repeated to 5,000,000 rows, 8 segments) with 4 workers and with none, `sc_eight` (the
# corpus, 8 segments) as the server plans it; a workload's leading `SET` lines run once on its
# connection.
BIG = 5_000_000
FOUR = "SET max_parallel_workers_per_gather = 4;\nSET bitbm25.max_parallel_workers = 4;\n"
SERIAL = "SET max_parallel_workers_per_gather = 0;\n"
TOP10 = f"SELECT id FROM {{t}} WHERE body ==> %s {TOP}"
COUNT = "SELECT count(*) FROM {t} WHERE body ==> %s"
# Lead decision 20: planning-heavy work timed with the PARALLEL SAFE markers on, at the server's
# default max_parallel_workers_per_gather (R36): EXPLAIN plans and never runs the query
PLAN = "EXPLAIN (COSTS OFF) "
WAVE_WORKLOADS = [
    ("scale-covered-only", COVERED.format(t="sc_covered")),
    ("scale-join-top10", JOIN.format(p="sc_posts", a="sc_authors")),
    ("scale-plan-top10", PLAN + TOP10.format(t="docs_bb")),
    ("scale-plan-count", PLAN + COUNT.format(t="docs_bb")),
    ("scale-plan-join", PLAN + JOIN.format(p="sc_posts", a="sc_authors")),
    ("scale-5m-top10-4w", FOUR + TOP10.format(t="sc_big")),
    ("scale-5m-top10-serial", SERIAL + TOP10.format(t="sc_big")),
    ("scale-5m-count-4w", FOUR + COUNT.format(t="sc_big")),
    ("scale-5m-count-serial", SERIAL + COUNT.format(t="sc_big")),
    ("scale-eight-top10", TOP10.format(t="sc_eight")),
    ("scale-eight-count", COUNT.format(t="sc_eight")),
    # Part C's: over `sc_tenant`, `sc_untenant`, `sc_ts` and `sc_p16` (WAVE_SETUP)
    *((f"scale-{name}", sql) for name, sql in _part_c(SC).items()),
    *((f"scale-p16g-{name.removeprefix('p16-')}", GLOBAL + sql) for name, sql in _part_c(SC).items() if name.startswith("p16")),
]

# Part B's builds over the corpus (`sc_build`, `parallel_workers = 4`): 1, 2 and 4 workers
BUILD_WORKLOADS = [
    (f"scale-build-{w}w", f"SET max_parallel_maintenance_workers = {w};\nCREATE INDEX sc_build_idx ON sc_build USING bitbm25 (body) WITH (tokenizer = 'whitespace')")
    for w in (1, 2, 4)
]

# after the restart, before the cold queries
COLD_WORKLOADS = [("cold_prewarm", "SELECT bitbm25.prewarm('docs_bb_idx')")]

# pg_search's counterparts (its fast fields for the covered columns); Part C's tables hold a bm25
# index each (PG_SEARCH_SETUP), the partitioned one an index per partition
PG_SEARCH_SETUP = [
    "CREATE INDEX {t}_bm25 ON {t} USING bm25 (id, body, tenant) WITH (key_field = 'id')".replace("{t}", t) for t in ("sc_tenant", "sc_untenant")
] + [
    "CREATE INDEX sc_ts_bm25 ON sc_ts USING bm25 (id, body, at, u) WITH (key_field = 'id')",
    "CREATE INDEX sc_p16_bm25 ON sc_p16 USING bm25 (id, body, b) WITH (key_field = 'id')",
]
PG_SEARCH = {
    "scale-covered-only": "SELECT id, price FROM {t} WHERE body @@@ %s ORDER BY pdb.score(id) DESC LIMIT 10",
    "scale-join-top10": "SELECT p.id, a.name FROM {p} p JOIN {a} a ON a.id = p.author_id WHERE p.body @@@ %s ORDER BY pdb.score(p.id) DESC LIMIT 10",
    "scale-5m-top10-4w": "SET max_parallel_workers_per_gather = 4;\nSELECT id FROM {t} WHERE body @@@ %s ORDER BY pdb.score(id) DESC LIMIT 10",
    "scale-5m-count-4w": "SET max_parallel_workers_per_gather = 4;\nSELECT count(*) FROM {t} WHERE body @@@ %s",
    "scale-build-4w": "SET max_parallel_maintenance_workers = 4;\nCREATE INDEX {t}_idx ON {t} USING bm25 (id, body) WITH (key_field = 'id')",
    # Part C's: the same tables and filters (pg_search has no partition_by: `pb-*` and `un-*` alike)
    **{
        f"scale-{name}": sql.replace("==>", "@@@").replace("bitbm25.score(ctid)", "pdb.score(id)")
        for name, sql in _part_c(SC).items()
        if not name.startswith("un-")
    },
}


def WAVE_SETUP(con, docs, side: str) -> None:
    """`sc_covered`, `sc_posts` and `sc_authors` over the gate's corpus; Part B's `sc_build`,
    `sc_eight` and `sc_big`; Part C's `sc_tenant`, `sc_untenant`, `sc_ts` and `sc_p16`; each once."""
    con.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
    if not con.execute("SELECT to_regclass('sc_posts_idx') IS NOT NULL").fetchone()[0]:
        con.execute("DROP TABLE IF EXISTS sc_covered, sc_posts, sc_authors")
        _scale_tables(con, docs, "sc_")
    if not con.execute("SELECT to_regclass('sc_big_idx') IS NOT NULL").fetchone()[0]:
        con.execute("DROP TABLE IF EXISTS sc_build, sc_eight, sc_big")
        con.execute("CREATE TABLE sc_build (id bigint NOT NULL, body text NOT NULL) WITH (parallel_workers = 4)")
        _copy(con, "sc_build", "id, body", enumerate(docs))
        n = len(docs)
        con.execute("CREATE TABLE sc_eight AS SELECT * FROM sc_build")
        con.execute("CREATE TABLE sc_big (id bigint NOT NULL, body text NOT NULL)")
        con.execute(f"INSERT INTO sc_big SELECT r * {n} + id, body FROM generate_series(0, {(BIG - 1) // n}) r, sc_build WHERE r * {n} + id < {BIG}")
        for t in ("sc_eight", "sc_big"):
            con.execute(f"CREATE INDEX {t}_idx ON {t} USING bitbm25 (body) WITH (tokenizer = 'whitespace', target_segment_count = 8)")
        con.execute("VACUUM ANALYZE sc_build, sc_eight, sc_big")
    if not con.execute("SELECT to_regclass('sc_p16_idx') IS NOT NULL").fetchone()[0]:
        con.execute("DROP TABLE IF EXISTS sc_tenant, sc_untenant, sc_ts, sc_p16")
        _part_c_tables(con, "sc_build", len(docs), "sc_")
    con.execute("CHECKPOINT")


if __name__ == "__main__":
    cmd, *args = sys.argv[1:]
    {"det-setup": det_setup, "det-sql": det_sql, "check": check}[cmd](*args)
