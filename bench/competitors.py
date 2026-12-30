"""The wave gate's competitor columns (bitbm25 execution-and-scale plan, D6 Step 3; lead decision 22).

    uv run python -m bench.wave <n> --dataset <name> --side head=<pg>:<data>:<commit> \\
        [--pg-search-docker] [--tin-docker] [--pairs 5] [--min-seconds 10] [--clients 1,8] [--modules ...]

`--pg-search-docker` fills the report's pg_search column, `--tin-docker` its two TIN columns (TIN at
its index defaults, and at our index options where they differ). They run alone, never beside the
native pairs (Docker's VM would perturb them), after the judged runs, with Docker started by the user.

Our extension is measured in the same container as the competitor beside it: one server from an
image with pg_bitbm25 at head's commit built in (ParadeDB's image for pg_search, as the README's
benchmark did; PlanetScale's Lead image for TIN), `wave.SERVER`'s settings less its port, and two
databases: `ours`, set up as the native gate sets up head (`gate._setup`, the modules' WAVE_SETUP),
and `theirs`, a copy of it (`CREATE DATABASE theirs TEMPLATE ours`: the same rows, the same heap)
with pg_bitbm25 dropped and the competitor's indexes in place of ours; its churned table is rebuilt
and churned after the competitor's index, as ours was after ours. Lead's `==>` would collide with
ours in one database: two databases of one server keep them apart.

A workload runs on an engine only as its exact counterpart (`translate`): term workloads through
engine objects (pg_search's `|||`/`&&&` and pdb.score, TIN's `==>` and tin.score), SQL workloads by
the explicit rules below, pg_search's from a module's `PG_SEARCH` map where it names one. Anything
else reads `not supported: <why>`, never a near-equivalent. Runs alternate ours and theirs in
`gate.pair_order`; a cell is the ours/theirs qps ratio (mean and 95% BCa interval over the pairs),
the p99 ratio, and each side's correctness against the exact reference where the harness has one
(`reference`), checked on the untimed pass. Raw runs: `wave-<n>.competitors.jsonl` beside the report.

Docker and the images are checked before the bench lock (`check`): starting Docker, building an
image and pulling its base are the user's, a download asked first naming the image and its size.
TIN numbers stay in this private harness's report until Lead's licence is checked for a clause on
publishing benchmarks and the user decides (decision 22).
"""

import dataclasses
import importlib
import json
import os
import pathlib
import re
import statistics
import subprocess
import time
from collections.abc import Sequence

from . import gate, tinql, wave
from .engines.postgres import BitBm25Pg

MODULES = ("bench.functions", "bench.ql", "bench.analysis", "bench.covering", "bench.qs_det", "bench.scale")
LABEL = "bitbm25.commit"  # the image label docker/*.Dockerfile set from BITBM25_COMMIT
DOCKER = os.environ.get("BENCH_DOCKER", "docker")  # the container command: docker, or podman
PORT = 5434  # the container's, on loopback: 5432 and 5433 (compose's) are others'


@dataclasses.dataclass(frozen=True)
class Engine:
    name: str  # the flag's: pg_search, tin
    label: str  # in cells
    base: str  # the competitor's image
    tag: str  # ours built into it, at {commit}
    build: str  # how the user builds it
    extension: str


ENGINES = {
    "pg_search": Engine("pg_search", "pg_search", "paradedb/paradedb:0.26.6-pg18", "bench-paradedb-bitbm25:{commit}-0.26.6-pg18",
                        "docker compose build paradedb", "pg_search"),
    # bench.writes' (the wave's column keeps the release its published numbers ran)
    "pg_search-0.28.4": Engine("pg_search", "pg_search", "paradedb/paradedb:0.28.4-pg18", "bench-paradedb-bitbm25:{commit}-0.28.4-pg18",
                               "PARADEDB_TAG=0.28.4-pg18 docker compose build paradedb", "pg_search"),
    "tin": Engine("tin", "TIN", "planetscale/lead:1.0.6-pg18", "bench-lead-bitbm25:{commit}-1.0.6-pg18",
                  "docker compose --profile lead build lead", "tin"),
}
VARIANTS = {"pg_search": ["defaults"], "tin": ["defaults", "ours"]}
COLUMN = {("pg_search", "defaults"): "pg_search", ("tin", "defaults"): "TIN (TIN's defaults)", ("tin", "ours"): "TIN (our options)"}
assert list(COLUMN.values()) == wave.COMPETITOR_COLUMNS


def image(engine: Engine, commit: str) -> str:
    return engine.tag.format(commit=commit)


def build_hint(engine: Engine, commit: str) -> str:
    return (f"`BITBM25_REF={commit} BITBM25_COMMIT=$(git -C <pg_bitbm25 repo> rev-parse {commit}) "
            f"BITBM25_DIR=<a checkout of pg_bitbm25 at {commit}> {engine.build.replace('docker', DOCKER)}`")


# ---- Docker, through an injectable runner: run(cmd, input=None) -> CompletedProcess ----


def runner(run):
    """`run`, with a missing executable as exit 127 (`docker: not found`)."""

    def wrapped(cmd, input=None):
        try:
            return run(cmd, input=input)
        except FileNotFoundError:
            return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not found")

    return wrapped


run_cmd = runner(lambda cmd, input=None: subprocess.run(cmd, capture_output=True, text=True, input=input, check=False))


def _inspect(run, name: str):
    """(labels, bytes) of a local image, or None."""
    r = run([DOCKER, "image", "inspect", "--format", "{{json .Config.Labels}} {{.Size}}", name])
    if r.returncode:
        return None
    labels, size = r.stdout.strip().rsplit(" ", 1)
    return json.loads(labels) or {}, int(size)


def check(engines: list[str], commit: str, run) -> None:
    """Before anything runs: Docker answers, and each engine's image is local, holding pg_bitbm25 at
    `commit` (its label). Otherwise the run stops naming the user's step: starting Docker; building
    the image; pulling its base, asked first with the base's name and size."""
    tool = pathlib.Path(DOCKER).name.capitalize()
    r = run([DOCKER, "info", "--format", "{{.Version.Version}}" if tool == "Podman" else "{{.ServerVersion}}"])
    if r.returncode:
        raise SystemExit(f"{tool} isn't running ({' '.join((r.stderr or r.stdout).split())[:300]}): starting {tool} is the user's; "
                         "start it, then rerun")
    problems = []
    for name in engines:
        e = ENGINES[name]
        img, got = image(e, commit), _inspect(run, image(e, commit))
        if got is None:
            base = _inspect(run, e.base)
            where = (f"its base {e.base} is local ({base[1] / 1e9:.2f} GB)" if base else
                     f"{e.base} isn't local either: pulling it is the user's call, asked first naming the image and its size "
                     f"(`docker manifest inspect -v {e.base}` reads it)")
            problems.append(f"{img} isn't on this machine: building it is the user's call, {build_hint(e, commit)}; {where}")
            continue
        held = got[0].get(LABEL)
        if not held or held == "unknown":
            problems.append(f"{img} has no {LABEL} label: rebuild it, {build_hint(e, commit)}")
        elif not (held.startswith(commit) or commit.startswith(held)):
            problems.append(f"{img} holds pg_bitbm25 {held}, not {commit}: rebuild it, {build_hint(e, commit)}")
    if problems:
        raise SystemExit("the competitor columns can't run:\n" + "\n".join(f"  {p}" for p in problems))


def settings() -> list[str]:
    """wave.SERVER's settings less the port and listen address, which the container sets."""
    return [s for s in wave.SERVER.replace("-c ", "").split() if not s.startswith(("port=", "listen_addresses="))]


class Container:
    """One engine's container: our extension and the competitor in one server, a fresh volume, at
    the server settings given (by default the wave's, `settings`)."""

    def __init__(self, engine: Engine, commit: str, run, port: int = PORT, settings: Sequence[str] = tuple(settings())):
        self.settings = list(settings)
        self.engine, self.image, self.run, self.port = engine, image(engine, commit), run, port
        self.name = f"bench-wave-{engine.name}"

    def command(self) -> list[str]:
        """The same for every engine but its name, volume and image: the same resources and settings."""
        return [DOCKER, "run", "-d", "--name", self.name, "-p", f"127.0.0.1:{self.port}:5432", "--shm-size", "2g",
                "-v", f"{self.name}:/var/lib/postgresql", "-e", "POSTGRES_USER=bench", "-e", "POSTGRES_PASSWORD=bench",
                "-e", "POSTGRES_DB=bench", self.image, "postgres", *[x for s in self.settings for x in ("-c", s)]]

    def dsn(self, db: str) -> str:
        return f"postgresql://bench:bench@localhost:{self.port}/{db}"

    def _do(self, *cmd) -> str:
        r = self.run(list(cmd))
        if r.returncode:
            raise wave.ServerStop(f"{' '.join(cmd[:3])}: {(r.stderr or r.stdout).strip()[-500:]}")
        return r.stdout

    def up(self) -> None:
        self.down()
        self._do(*self.command())

    def down(self) -> None:
        self.run([DOCKER, "rm", "-f", self.name])
        self.run([DOCKER, "volume", "rm", "-f", self.name])

    def ready(self) -> None:
        import psycopg

        for _ in range(180):
            try:
                psycopg.connect(self.dsn("bench"), connect_timeout=2).close()
                return
            except psycopg.OperationalError:
                time.sleep(1)
        raise wave.ServerStop(f"{self.name} never accepted connections")

    def restart(self) -> None:
        self._do(DOCKER, "restart", self.name)
        self.ready()


# ---- translation ----


@dataclasses.dataclass
class Plan:
    sql: str | None = None  # the engine's statement; None for a term workload (engine objects)
    cell: str = ""  # why it doesn't run: not supported / not run / same as TIN's defaults

    @property
    def runs(self) -> bool:
        return not self.cell


COLD = "SELECT id FROM docs_bb WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10"  # gate._cold's
AND_TEXT = "replace(%s, ' OR ', ' ')"  # the AND of an OR query's words
NOT_RUN = {
    "steady": "not run: steady-insert (gate._steady: its writer, table and answers) is built on pg_bitbm25's index; not translated in D6 staging",
    "size-build": "not run: the size check reads pg_bitbm25's cache files beside its index (bitbm25.cache_bytes); "
                  "the engines' sizes aren't one measure here; not translated in D6 staging",
}
TIN_RENAMES = [  # Lead's t/033 pairs: tin.score is score(dense_ratio => 0.1), tin.full_score score(dense_ratio => NULL)
    (r"bitbm25\.score\((\w+\.)?ctid, dense_ratio => NULL, k1 => ([0-9.]+)\)", r"tin.full_score(\1ctid, \2, 0.75)"),
    (r"bitbm25\.score\((\w+\.)?ctid(?:, dense_ratio => 0\.1)?\)", r"tin.score(\1ctid)"),
    (r"bitbm25\.max_score\((\w+\.)?ctid\)", r"tin.max_score(\1ctid)"),
    (r"bitbm25\.highlight\(", "tin.highlight("),
    (r"bitbm25\.highlight_ansi\(", "tin.highlight_ansi("),
    (r"bitbm25\.score_inspect\(('\w+'), %s, dense_ratio => 0\.1\)", r"tin.score_inspect(\1, %s)"),
    (r"bitbm25\.tokenize\(", "tin.tokenize("),
]
PG_SEARCH_RENAMES = [  # the functions spec's counterparts
    (r"bitbm25\.score\((\w+\.)?ctid\)", r"pdb.score(\1id)"),
    (r"bitbm25\.explain_score\((\w+\.)?ctid\)", r"pdb.explain_score(\1id)"),
    (r"bitbm25\.snippet\(", "pdb.snippet("),
    (r"bitbm25\.snippets\(", "pdb.snippets("),
    (r"bitbm25\.tokenize\(", "paradedb.tokenize(paradedb.tokenizer('default'), "),
]
# a module's map entry not taken: functions.PG_SEARCH's tokenize reads the query alone, the wave's
# workload 10 kB built from it; the rewrite keeps our input
MAP_SKIP = {"tokenize"}


def _pg_search_map() -> dict:
    out = {}
    for m in MODULES:
        out.update(getattr(importlib.import_module(m), "PG_SEARCH", {}))
    return {k: v for k, v in out.items() if k not in MAP_SKIP}


def workloads(names: list[str], extra: list) -> dict:
    """Each gate row's (kind, our SQL): term, machinery (steady, size-build), cold (cold:restart),
    measured (gate.MEASURED, wave.SQL's post-foundation statement) or a module's kind."""
    mods = {n: (kind, sql) for n, kind, sql in extra}
    out = {}
    for n in names:
        if n.startswith(("clean:", "churned:")):
            out[n] = ("term", None)
        elif n.startswith("steady:") or n == "size-build":
            out[n] = ("machinery", None)
        elif n == "cold:restart":
            out[n] = ("cold", COLD)
        elif n in wave.SQL:
            out[n] = ("measured", wave.SQL[n][0])
        else:
            out[n] = mods[n]
    return out


def _split_sets(sql: str) -> tuple[list[str], str]:
    sets = []
    while sql.startswith("SET "):
        first, sql = sql.split(";\n", 1)
        sets.append(first)
    return sets, sql


def _balanced(s: str, start: int) -> str:
    """The call or parenthesized expression starting at `start`, through its closing parenthesis."""
    depth, quoted = 0, False
    for i in range(start, len(s)):
        ch = s[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return s[start:]


def _leftover(sql: str, label: str) -> str:
    """A pg_bitbm25 setting or function the rewrite left: no counterpart on this engine."""
    m = re.search(r"^SET (bitbm25\.\w+)", sql, re.MULTILINE)
    if m:
        return f"not supported: pg_bitbm25's setting {m.group(1)}"
    m = re.search(r"bitbm25\.\w+\(", sql)
    if m:
        return f"not supported: {label} has no counterpart of {_balanced(sql, m.start())}"
    return ""


def _several(sql: str, label: str) -> str:
    n = sql.count("==>")
    if "score(" not in sql or not (n >= 2 or re.search(r"==>\s*%s\s+OR\b|\bOR\s+\w+(?:\.\w+)?\s*==>", sql)):
        return ""
    how = "two `==>`" if n >= 2 else "`==>` OR another condition"
    return (f"not supported: a score over several conditions ({how}): Lead's t/030 pins such rows, not their scores, "
            f"and no exact counterpart on {label} is pinned")


def _operands(sql: str) -> list[tuple[int, int, str]]:
    """Each `==>`'s right side: (start, end, text), `%s` or a call."""
    out = []
    for m in re.finditer(r"==>\s*", sql):
        at = m.end()
        text = "%s" if sql.startswith("%s", at) else _balanced(sql, at)
        out.append((m.start(), at + len(text), text))
    return out


def query_texts(operand: str, texts: list[str]) -> list[str] | None:
    """The query texts Postgres builds from `operand` for `texts`, or None for SQL this harness
    doesn't evaluate: `%s`, `replace(%s, ' OR ', ' ')`, and ql's `regexp_replace(repeat(...))`
    (the first match replaced, as Postgres without the `g` flag)."""
    if operand == "%s":
        return list(texts)
    if operand == AND_TEXT:
        return [t.replace(" OR ", " ") for t in texts]
    m = re.fullmatch(r"regexp_replace\(repeat\(%s \|\| ' OR ', (\d+)\), '((?:[^']|'')*)', '((?:[^']|'')*)'\)", operand)
    if not m:
        return None
    n, pattern, repl = int(m.group(1)), m.group(2).replace("''", "'"), m.group(3).replace("''", "'")
    return [re.sub(pattern, repl, (t + " OR ") * n, count=1) for t in texts]


def _walk(node):
    if isinstance(node, tuple) and node and isinstance(node[0], str):
        yield node
    if isinstance(node, (tuple, list)):
        for x in node:
            yield from _walk(x)


def lead_runs(text: str) -> str | None:
    """None if Lead runs `text`, else why not: bench.tinql's grammar, less pg_bitbm25's supersets of
    TINQL that Lead refuses (t/lead_queries.txt's: constant and negative boosts, `*` on a relation's
    left)."""
    try:
        tree = tinql.parse(text)
    except tinql.TinqlError as e:
        return f"not TINQL: {e}"
    except NotImplementedError as e:
        return f"not TINQL bench.tinql reads: {e}"
    for node in _walk(tree):
        if node[0] == "constant":
            return "a constant boost (`^=`), pg_bitbm25's superset of TINQL"
        if node[0] == "boost" and node[1] < 0:
            return "a negative boost, pg_bitbm25's superset of TINQL"
        if node[0] == "rel" and node[2] == ("star",):
            return "`*` on a relation's left, pg_bitbm25's superset of TINQL"
    return None


def tables(sql: str) -> list[str]:
    """The tables a statement reads (FROM, JOIN) or indexes (ON ... USING), in order."""
    out = []
    for m in re.finditer(r"\b(?:FROM|JOIN)\s+(\w+)|\bON\s+(?:ONLY\s+)?(\w+)\s+USING\b", sql):
        t = m.group(1) or m.group(2)
        if t not in out and not sql.startswith(("(", "."), m.end()):  # not a function: FROM bitbm25.tokenize(...)
            out.append(t)
    return out


def _fill(entry: str, ours: str) -> str:
    """A map entry's table placeholders ({t}, {p}, {a}) from our statement: {t} its first table,
    {p} and {a} the tables those aliases name."""
    names = {"t": (tables(ours) or [""])[0], **{a: t for t, a in re.findall(r"\b(?:FROM|JOIN)\s+(\w+)\s+(?:AS\s+)?(\w+)\b", ours)}}
    for k in re.findall(r"\{(\w)\}", entry):
        entry = entry.replace("{" + k + "}", names[k])
    return entry


def translate(engine: str, name: str, kind: str, sql: str | None, texts: list[str], variant: str = "defaults") -> Plan:
    """A gate row on `engine` (pg_search or tin) at `variant` (TIN's defaults or our options): the
    statement that runs it exactly, or why it doesn't run."""
    label = ENGINES[engine].label
    if kind == "term":
        return Plan()
    if kind == "machinery":
        return Plan(cell=NOT_RUN["steady" if name.startswith("steady:") else name])
    if kind == "BUILD_WORKLOADS":
        return _translate_build(engine, name, sql, variant)
    mapped = _pg_search_map().get(name) if engine == "pg_search" else None
    out = _fill(mapped, sql) if mapped else sql
    if not mapped:
        for pattern, repl in TIN_RENAMES if engine == "tin" else PG_SEARCH_RENAMES:
            out = re.sub(pattern, repl, out)
    why = _leftover(out, label) or ("" if mapped else _several(out, label))
    if why:
        return Plan(cell=why)
    if mapped:
        return Plan(sql=out)
    for start, end, operand in reversed(_operands(out)):
        if engine == "pg_search":
            if operand not in ("%s", AND_TEXT):
                return Plan(cell=f"not supported: a TINQL query built in SQL ({operand}): pg_search has no TINQL")
            out = out[:start] + ("||| " + AND_TEXT if operand == "%s" else "&&& " + AND_TEXT) + out[end:]
        else:
            built = query_texts(operand, texts)
            if built is None:
                return Plan(cell=f"not run: this harness can't evaluate the TINQL {operand} builds, to check it against Lead's grammar")
            for t in built:
                why = lead_runs(t)
                if why:
                    return Plan(cell=f"not supported: Lead refuses {t!r}: {why}")
    return Plan(sql=out)


# ---- index options and the engines' indexes ----

# TIN's index options (scripts/lead_fixtures.py's, the bitbm25 README's): ours of the same name
TIN_OPTIONS = {"tokenizer", "position_gaps", "stemmer", "score_stop_words", "case_folding", "accent_folding", "long_tokens",
               "max_token_bytes", "graphemes"}
# ours alone and no part of the answers: each engine lays its index out its own way
LAYOUT = {"positions", "dead_percent_threshold", "target_segment_count", "initial_segment_count", "max_merged_segment_size",
          "max_mutable_segment_size", "partition_by", "engine_tuning"}
TERM_TABLES = ("docs_bb", "docs_churn")  # the term workloads' clean and churned tables


@dataclasses.dataclass(frozen=True)
class OurIndex:
    name: str
    table: str
    columns: tuple  # (column, type, opclass) each
    options: dict


def _parse_opts(text: str) -> dict:
    return {k: v.strip("'").replace("''", "'") for k, v in re.findall(r"(\w+)\s*=\s*('(?:[^']|'')*'|[^,\s]+)", text)}


def _lit(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def tin_options(options: dict) -> tuple[dict, dict]:
    """Our options as (TIN has them, TIN lacks them); layout options are neither."""
    shared = {k: v for k, v in options.items() if k in TIN_OPTIONS}
    lacking = {k: v for k, v in options.items() if k not in TIN_OPTIONS and k not in LAYOUT}
    return shared, lacking


def _searchable(typ: str, opclass: str) -> bool:
    return typ in ("text", "character varying") and "keyword" not in opclass


def _with(options: dict) -> str:
    return f" WITH ({', '.join(f'{k} = {_lit(v)}' for k, v in options.items())})" if options else ""


def tin_ddl(idx: OurIndex, variant: str) -> list[str]:
    """TIN's indexes for one of ours: one per searchable text column (TIN indexes one column), at
    TIN's defaults or with our options TIN has."""
    cols = [c for c, typ, opc in idx.columns if _searchable(typ, opc)]
    opts = _with(tin_options(idx.options)[0]) if variant == "ours" else ""
    names = [idx.name] if len(cols) == 1 else [f"{idx.name}_{c}" for c in cols]
    return [f"CREATE INDEX {n} ON {idx.table} USING tin ({c}){opts}" for n, c in zip(names, cols)]


def options_differ(tabs: list[str], indexes: list[OurIndex]) -> str | None:
    """For the our-options variant, over the tables a workload reads: None if our indexes there set
    an option TIN has (the variant runs), else why it doesn't."""
    on = [i for i in indexes if i.table in tabs]
    for i in on:
        lacking = tin_options(i.options)[1]
        if lacking:
            return f"not supported: our index on {i.table} sets {', '.join(sorted(lacking))}, which TIN lacks"
    if any(tin_options(i.options)[0] for i in on):
        return None
    return f"same as TIN's defaults: our indexes on {', '.join(tabs)} set no option TIN has"


def setup_overrides(mods) -> dict:
    """A module's own pg_search indexes (PG_SEARCH_SETUP), by table."""
    out = {}
    for m in mods:
        for stmt in getattr(m, "PG_SEARCH_SETUP", []):
            out[re.search(r"\bON\s+(\w+)\s+USING\b", stmt).group(1)] = stmt
    return out


def pg_search_ddl(idx: OurIndex, overrides: dict | None = None) -> str:
    """pg_search's index for one of ours: a module's own (PG_SEARCH_SETUP) first; else its key, each
    searchable text column as gate.py's feat_pdb (unicode words, posting-list norms), keyword
    columns literal, other columns fast; the term tables with ParadeDB's benchmarker settings."""
    if overrides and idx.table in overrides:
        return overrides[idx.table]
    cols = ["id"]
    for c, typ, opc in idx.columns:
        if c == "id":
            continue
        if _searchable(typ, opc):
            cols.append(f"({c}::pdb.unicode_words('pnorms=true'))")
        elif "keyword" in opc:
            cols.append(f"({c}::pdb.literal)")
        else:
            cols.append(c)
    opts = "key_field='id', target_segment_count=8, partition_by='ctid'" if idx.table in TERM_TABLES else "key_field = 'id'"
    return f"CREATE INDEX {idx.name} ON {idx.table} USING bm25 ({', '.join(cols)}) WITH ({opts})"


def _translate_build(engine: str, name: str, sql: str, variant: str) -> Plan:
    """A build's options are the workload: TIN at its defaults or with ours; one an engine lacks
    reads not supported."""
    sets, stmt = _split_sets(sql)
    pre = "".join(f"{s};\n" for s in sets)
    why = _leftover(pre, ENGINES[engine].label)
    if why:
        return Plan(cell=why)
    m = re.fullmatch(r"CREATE INDEX (\w+) ON (\w+) USING bitbm25 \(([^)]*)\)(?: WITH \((.*)\))?", stmt.strip())
    if not m:
        return Plan(cell=f"not run: a build this harness doesn't parse: {stmt}")
    idx, table, cols, opts = m.group(1), m.group(2), [c.strip() for c in m.group(3).split(",")], _parse_opts(m.group(4) or "")
    shared, lacking = tin_options(opts)
    if engine == "pg_search":
        mapped = _pg_search_map().get(name)
        if mapped:
            return Plan(sql=_fill(mapped, sql))
        theirs = {k for k in shared if k != "tokenizer"} | set(lacking)  # scale.PG_SEARCH's builds: pg_search's tokenizer
        if theirs:
            return Plan(cell=f"not supported: the build sets {', '.join(sorted(theirs))}: pg_search's counterparts aren't shown to be ours")
        keys = ", ".join(["id"] + [c for c in cols if c != "id"])
        return Plan(sql=f"{pre}CREATE INDEX {idx} ON {table} USING bm25 ({keys}) WITH (key_field = 'id')")
    if len(cols) > 1:
        return Plan(cell=f"not supported: TIN indexes one column; this build indexes {', '.join(cols)}")
    if lacking:
        return Plan(cell=f"not supported: the build sets {', '.join(sorted(lacking))}, which TIN lacks")
    if variant == "ours" and not shared:
        return Plan(cell="same as TIN's defaults: the build sets no option TIN has")
    return Plan(sql=f"{pre}CREATE INDEX {idx} ON {table} USING tin ({cols[0]}){_with(shared) if variant == 'ours' else ''}")


# ---- correctness against the exact reference ----

TOP10 = {"cold:restart", "two-field:order", "an/top10", "snippet", "snippets", "highlight", "highlight_ansi", "explain_score",
         "max_score", "scale-covered-only", "scale-join-top10", "scale-eight-top10"}  # top 10 by score over a copy of the corpus
REFERENCE = {
    **{n: ("top10", None) for n in TOP10},
    "scale-eight-count": ("count", None),
    "an/count-and": ("count-and", None),
    "two-field:other": ("titles-top10", None),
    "filter-top10": ("filtered-top10", lambda i: 100 <= i % 1000 <= 500),  # feat_bb's n is id % 1000
    "sort-col": ("sort-col", None),
    "agg-group": ("agg-group", None),
}


def reference(name: str, kind: str, sql: str | None) -> tuple:
    """(reference kind, row predicate, "") where the harness has the exact answer (queries.jsonl's,
    or bench.oracle over the corpus), else (None, None, why not)."""
    if kind == "term":
        return "term", None, ""  # gate._timed checks them (run.correctness)
    if name in REFERENCE:
        return (*REFERENCE[name], "")
    if kind == "BUILD_WORKLOADS":
        return None, None, "no exact reference in the harness (a build has no answers)"
    if sql and re.sub(r"^(SET [^;]*;\n)*", "", sql).startswith("EXPLAIN"):
        return None, None, "no exact reference in the harness (a plan, not answers)"
    return None, None, ("no exact reference in the harness (queries.jsonl and bench.oracle answer OR and AND top-10s and counts "
                        "over the corpus; this row asks something else)")


class Exact:
    """The exact answers: queries.jsonl's for the OR queries, bench.oracle's (built when first
    needed) for the rest."""

    def __init__(self, docs, ors: list[dict]):
        self.docs, self.ors, self._oracles = docs, ors, {}

    def oracle(self, which: str):
        if which not in self._oracles:
            from .oracle import Oracle

            self._oracles[which] = Oracle(list(self.docs) if which == "docs" else gate._derived(self.docs)[0])
        return self._oracles[which]

    def _top(self, which: str, terms: list[str], keep=None) -> dict:
        """A query's top-10 answer as run.correctness reads it: its count and every row a top 10 may
        hold (ties honored), over the rows `keep` admits."""
        from .oracle import REL_TIE

        o = self.oracle(which)
        m = o.matches(terms, "or")
        if keep is not None:
            m = m[[bool(keep(int(i))) for i in m]] if len(m) else m
        if not len(m):
            return {"count": 0, "acceptable": []}
        s = o.scores(terms)[m]
        kth = sorted(s, reverse=True)[min(10, len(m)) - 1]
        return {"count": len(m), "acceptable": m[s >= kth * (1 - REL_TIE)].tolist()}

    def check(self, kind: str, pred=None):
        """fn(query index, rows) -> correctness in [0, 1]."""
        from .run import correctness

        def ids(rows):
            return [r[0] for r in rows]

        def go(i, rows):
            q = self.ors[i]
            terms = q["terms"]
            if kind == "top10":
                return correctness("top10", q, ids(rows))
            if kind == "count":
                return float(rows[0][0] == q["count"])
            if kind == "count-and":
                return float(rows[0][0] == len(self.oracle("docs").matches(terms, "and")))
            if kind == "titles-top10":
                return correctness("top10", self._top("titles", terms), ids(rows))
            if kind == "filtered-top10":
                return correctness("top10", self._top("docs", terms, pred), ids(rows))
            m = self.oracle("docs").matches(terms, "or")
            if kind == "sort-col":
                return float(ids(rows) == sorted((int(j) for j in m), key=lambda j: (j % 1000, j))[:10])
            if kind == "agg-group":
                return float(set(ids(rows)) == {f"c{int(j) % 20}" for j in m})
            raise ValueError(f"no reference kind {kind!r}")

        return go


def cell(ours: list, theirs: list, why: str, build: bool = False) -> str:
    """A competitor cell: ours over theirs, paired (gate.paired_verdict's mean and 95% BCa interval),
    each side's mean, the p99 ratio, and correctness (or why there's no reference)."""
    v = gate.paired_verdict(theirs, ours)
    ratio = f"{v.mean:.3f} [{v.ci[0]:.3f}, {v.ci[1]:.3f}]"
    if build:
        secs = [statistics.mean(1 / r.qps for r in rs) for rs in (ours, theirs)]
        head = f"{ratio} ours/theirs build speed ({secs[0]:.1f} s / {secs[1]:.1f} s)"
    else:
        qps = [statistics.mean(r.qps for r in rs) for rs in (ours, theirs)]
        head = f"{ratio} ours/theirs qps ({qps[0]:.0f} / {qps[1]:.0f}); p99 {v.p99_mean:.3f}"
    tail = f"correct: {why}" if why else f"correct ours {min(r.correct for r in ours):.3f}, theirs {min(r.correct for r in theirs):.3f}"
    return f"{head}; {tail}"


# ---- the report ----


def _cells(line: str) -> list[str]:
    return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def fill_report(path: pathlib.Path, n: int, cells: dict, notes: dict, facts: dict, names: list[str] | None = None) -> None:
    """The competitor columns' cells ({column: {workload: cell}}) written into the wave's report,
    every other cell kept (a report without the TIN columns gains them); one `competitor <engine>:`
    line each in its facts. A workload the report has no row for gains one (its other cells "not
    run"). Without a report, one with the competitor columns alone."""
    if not path.exists():
        wave.report(n, {name: {} for name in names or []}, facts, path)
    lines = path.read_text().splitlines()
    head = next(i for i, line in enumerate(lines) if line.startswith("| workload"))
    cols = _cells(lines[head])
    cols += [c for c in wave.COMPETITOR_COLUMNS if c not in cols]
    lines[head], lines[head + 1] = _row(cols), "|" + "---|" * len(cols)
    end = head + 2
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    rows = [_cells(line) for line in lines[head + 2:end]]
    have = {r[0] for r in rows}
    rows += [[name] for by_name in cells.values() for name in by_name if name not in have and not have.add(name)]
    for row in rows:
        row += ["not run"] * (len(cols) - len(row))
        for col, by_name in cells.items():
            if row[0] in by_name:
                row[cols.index(col)] = by_name[row[0]].replace("|", "\\|")
    tail = [line for line in lines[end:] if not any(line.startswith(f"competitor {e}: ") for e in notes)]
    tail += [f"competitor {e}: {text}" for e, text in notes.items()]
    path.write_text("\n".join(lines[:head + 2] + [_row(r) for r in rows] + tail) + "\n")


# ---- the phase: each engine's container, ours and theirs paired ----

OUR_INDEXES = """SELECT i.relname, t.relname, coalesce(i.reloptions, '{}'),
       array_agg(a.attname::text ORDER BY k.n), array_agg(format_type(a.atttypid, a.atttypmod) ORDER BY k.n),
       array_agg(oc.opcname::text ORDER BY k.n)
  FROM pg_index x
  JOIN pg_class i ON i.oid = x.indexrelid
  JOIN pg_am am ON am.oid = i.relam AND am.amname = 'bitbm25'
  JOIN pg_class t ON t.oid = x.indrelid
  CROSS JOIN LATERAL unnest(x.indkey::int2[], x.indclass::oid[]) WITH ORDINALITY AS k(att, cls, n)
  JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.att
  JOIN pg_opclass oc ON oc.oid = k.cls
 WHERE NOT i.relispartition
 GROUP BY i.relname, t.relname, i.reloptions
 ORDER BY 1"""


def our_indexes(con) -> list[OurIndex]:
    """Our indexes in `ours` (a partitioned table's on its parent), from the catalog."""
    out = []
    for name, table, opts, cols, types, opcs in con.execute(OUR_INDEXES).fetchall():
        out.append(OurIndex(name, table, tuple(zip(cols, types, opcs)), dict(o.split("=", 1) for o in opts)))
    return out


class Tin(BitBm25Pg):
    """TIN (Lead) over a table indexed `USING tin`: `==>` with the same TINQL text, tin.score."""

    TOP = "SELECT id FROM {t} WHERE body ==> %s ORDER BY tin.score(ctid) DESC LIMIT 10"

    def top10(self, kind, terms):
        return [r[0] for r in self.con.execute(self.TOP.format(t=self.table), [self._text(kind, terms)]).fetchall()]


def _cold(dsn: str, sql: str, texts: list[str], check):
    """gate._cold over `sql`: every query on a new connection, no warm-up (the caller restarted the
    server); the answers checked after the clock stops."""
    import psycopg

    lat, rows = [], []
    t0 = time.perf_counter()
    for t in texts:
        s = time.perf_counter_ns()
        with psycopg.connect(dsn) as c:
            rows.append(c.execute(sql, [t] * sql.count("%s")).fetchall())
        lat.append((time.perf_counter_ns() - s) / 1e6)
    wall = time.perf_counter() - t0
    correct = min((check(i, r) for i, r in enumerate(rows)), default=1.0) if check else 1.0
    return gate.Run("cold", len(texts) / wall, wave._p99(lat), correct), lat


def _setup_ours(c: Container, docs, mods) -> list[OurIndex]:
    """`ours` as the native gate sets up head: gate._setup's tables, each module's WAVE_SETUP, the
    PARALLEL SAFE markers checked."""
    import psycopg

    from .engines import postgres

    with psycopg.connect(c.dsn("bench"), autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS theirs")
        admin.execute("DROP DATABASE IF EXISTS ours")
        admin.execute("CREATE DATABASE ours TEMPLATE template0")
    postgres.DSN = c.dsn("ours")
    gate._setup("head", docs, wave.CFG, pg_search=False, post_foundation=True)
    for m in mods:
        if hasattr(m, "WAVE_SETUP"):
            con = gate._con()
            try:
                m.WAVE_SETUP(con, docs, "head")
            finally:
                con.close()
    con = gate._con()
    try:
        wave.check_markers(con, "ours")
        con.execute("VACUUM ANALYZE")
        con.execute("CHECKPOINT")
        return our_indexes(con)
    finally:
        con.close()


def _setup_theirs(c: Container, engine: Engine, variant: str, ours: list[OurIndex], overrides: dict) -> dict:
    """`theirs`: a copy of `ours` (the same rows and heap) without pg_bitbm25, the competitor's
    indexes in place of ours, the churned table rebuilt and churned after its index as ours was.
    Returns {table: error} for an index the engine refused (its workloads then read the error)."""
    import psycopg

    with psycopg.connect(c.dsn("bench"), autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('ours', 'theirs') AND pid <> pg_backend_pid()")
        admin.execute("DROP DATABASE IF EXISTS theirs")
        admin.execute("CREATE DATABASE theirs TEMPLATE ours")
    broken = {}
    with psycopg.connect(c.dsn("theirs"), autocommit=True) as con:
        con.execute("SET statement_timeout = 0")
        con.execute("DROP EXTENSION pg_bitbm25 CASCADE")
        con.execute(f"CREATE EXTENSION IF NOT EXISTS {engine.extension}")
        for idx in ours:
            if idx.table == "docs_churn":
                con.execute("DROP TABLE docs_churn")
                con.execute("CREATE TABLE docs_churn AS SELECT * FROM docs_bb")
            ddls = tin_ddl(idx, variant) if engine.name == "tin" else [pg_search_ddl(idx, overrides)]
            if not ddls:  # `==>` over no index of theirs would be no counterpart of ours
                broken[idx.table] = f"no searchable text column in our {idx.name} for {engine.label} to index"
                continue
            try:
                for ddl in ddls:
                    con.execute(ddl)
            except psycopg.Error as e:
                broken[idx.table] = wave._err(e)
                continue
            if idx.table == "docs_churn":  # _Postgres.churn's, at the gate's fraction
                con.execute(f"UPDATE docs_churn SET body = body WHERE id % {round(1 / wave.CFG['churn'])} = 0")
                con.execute("VACUUM ANALYZE docs_churn")
        con.execute("VACUUM ANALYZE")
        con.execute("CHECKPOINT")
    return broken


def phase(a, commit: str, engines: list[str], run=None) -> int:
    """The competitor columns for `engines`, each in its own container in turn; the report filled."""
    from . import corpus
    from .engines import postgres

    run = run or run_cmd
    docs = corpus.load(a.dataset)
    with open(corpus.DATA / a.dataset / "queries.jsonl") as f:
        qs = [json.loads(line) for line in f]
    ors = [q for q in qs if q["kind"] == "or"]
    texts = [" OR ".join(q["terms"]) for q in ors]
    mods = [importlib.import_module(m) for m in a.modules.split(",") if m]
    extra = [(n, kind, sql) for m in mods for kind in ("WAVE_WORKLOADS", "COLD_WORKLOADS", "BUILD_WORKLOADS") for n, sql in getattr(m, kind, [])]
    names = wave.judged_names(a.clients, [(n, sql) for n, _, sql in extra])
    rows, exact, overrides = workloads(names, extra), Exact(docs, ors), setup_overrides(mods)
    path = a.report or pathlib.Path("bench") / "reports" / f"wave-{a.n}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.with_name(f"{path.stem}.competitors.jsonl")
    cells, notes = {}, {}

    def one(c, engine, side, name, kind, sql, check):
        """One run of a row on one side: (Run, latencies)."""
        postgres.DSN = c.dsn(side)
        if kind == "term":
            t, mode, qkind, clients, prep = name.split(":")
            table = TERM_TABLES[t == "churned"]
            if side == "ours":
                e = gate._bb(table, f"{table}_idx")
            else:
                e = postgres.ParadeDB() if engine == "pg_search" else Tin()
                e.table, e.index = table, f"{table}_idx"
            e.prepare_threshold = gate.PREPARE[prep]
            try:
                return gate._timed(e, mode, qkind, [q for q in qs if q["kind"] == qkind], int(clients[1:]), a.min_seconds)
            finally:
                e.close()
        if kind == "cold":
            c.restart()
            return _cold(c.dsn(side), sql, texts, check)
        if kind == "BUILD_WORKLOADS":
            return wave._build(sql)
        return wave._sql_timed(sql, texts, a.min_seconds, check)

    def row_cell(c, engine, variant, name, log, ours_idx, broken):
        kind, ours_sql = rows[name]
        p = translate(engine, name, kind, ours_sql, texts, variant)
        if not p.runs:
            return p.cell
        tabs = [TERM_TABLES[name.startswith("churned:")]] if kind == "term" else tables(ours_sql)
        if variant == "ours" and kind != "BUILD_WORKLOADS":
            why = options_differ(tabs, ours_idx)
            if why:
                return why
        bad = [t for t in tabs if t in broken]
        if bad:
            return f"error: theirs' index on {bad[0]}: {broken[bad[0]]}"
        ref, pred, why = reference(name, kind, ours_sql)
        check = exact.check(ref, pred) if ref and ref != "term" else None
        runs = {"ours": [], "theirs": []}
        try:
            for i in range(a.pairs):
                for role in gate.pair_order(i):
                    side = "theirs" if role == "baseline" else "ours"
                    wave._guard(f"{COLUMN[(engine, variant)]} {name} {side}")
                    r, lat = one(c, engine, side, name, kind, ours_sql if side == "ours" else p.sql, check)
                    r.workload = name
                    log.write(json.dumps({"column": COLUMN[(engine, variant)], "pair": i, "side": side, **dataclasses.asdict(r),
                                          "latencies_ms": lat}) + "\n")
                    log.flush()
                    if r.status != "ok":
                        raise RuntimeError(f"{side}: {r.status} {r.note}")
                    runs[side].append(r)
        except gate.GateStop:
            raise
        except Exception as e:  # the cell says what failed; the other rows still run
            return f"error: {wave._err(e)}"
        return cell(runs["ours"], runs["theirs"], why, build=kind == "BUILD_WORKLOADS")

    def setup(what, f, *args):
        try:
            return f(*args)
        except gate.GateStop:
            raise
        except Exception as err:  # no column runs on a half-built database
            raise gate.GateStop(f"{what} failed: {wave._err(err)}") from err

    try:
        with open(raw, "a") as log:
            for engine in engines:
                e = ENGINES[engine]
                c = Container(e, commit, run)
                c.up()
                try:
                    c.ready()
                    ours_idx, broke = setup(f"{engine}: setting up ours", _setup_ours, c, docs, mods), {}
                    for variant in VARIANTS[engine]:
                        col = COLUMN[(engine, variant)]
                        broken = broke[variant] = setup(f"{col}: setting up theirs", _setup_theirs, c, e, variant, ours_idx, overrides)
                        cells[col] = {name: row_cell(c, engine, variant, name, log, ours_idx, broken) for name in names}
                    notes[engine] = (f"image {image(e, commit)}, one container (-c {' -c '.join(settings())}), ours in database `ours`, "
                                     f"{e.label} in `theirs` (CREATE DATABASE ... TEMPLATE ours); {a.pairs} pairs, at least "
                                     f"{a.min_seconds} s a run; indexes {e.label} refused: {broke or 'none'}"
                                     + ("; TIN numbers stay in this private report until Lead's licence is checked (decision 22)"
                                        if engine == "tin" else ""))
                finally:
                    c.down()
    finally:  # the columns that finished are written, whatever stopped the rest
        if cells:
            fill_report(path, a.n, cells, notes, {"dataset": f"{a.dataset} ({len(docs):,} docs)", "commits": {"head": commit}}, names)
            print(path.read_text())
    errors = [f"{col} {name}" for col, by_name in cells.items() for name, text in by_name.items() if text.startswith("error: ")]
    return 1 if errors else 0
