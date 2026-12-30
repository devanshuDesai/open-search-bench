"""The native per-wave wall-clock gate (bitbm25 execution-and-scale plan, Task G1; spec §1).

    uv run python -m bench.wave <n> --dataset <name> --side pre=<pg>:<data>:<commit> \\
        --side prev=... --side head=... [--pairs 5] [--max-pairs 10] [--min-seconds 10] \\
        [--clients 1,8] [--modules bench.functions,...] [--side-options SIDE=SETTING=VALUE ...] \\
        [--report PATH]

Each side is a copy of the release Postgres (`install` builds a commit's pg_bitbm25 into one) and
its own data directory, started in turn on port 28900 while the run holds the bench lock (a
directory) and the shared server on that port is stopped. Every pair runs `head` against each
baseline in `gate.pair_order`, a server per side, and the docker gate's workloads and statistics:
today's eight on clean and churned heaps at each client count, prepared and plain, steady insert
and `cold:restart` judged against both baselines; two-field, sparse and the wave-2 workloads
judged against `prev`, reported against `pre` (0b's R4); the size and build check against both;
each module's `WAVE_WORKLOADS` (name, SQL with `%s` for a query, each `%s` the same: the dataset's
OR queries, one client), `COLD_WORKLOADS` (name, SQL run after a restart; then the cold queries) and
`BUILD_WORKLOADS` (name, a `CREATE INDEX` over its own table) judged against `prev`, reported
against `pre`. A workload that fails on `head` fails the gate; one a baseline can't run (it never
ran it, and it isn't one of the workloads judged against both) reads "reported (baseline can't run
it)" with the error, any other baseline failure "inconclusive"; a server that won't start or stop
stops the gate. `--pairs 1` is a smoke: it never extends and judges nothing. Sides are checked
before the lock: each install made by `install` at its commit, each data directory its own and,
if it exists, stamped with this commit, dataset and side options. Report: `bench/reports/wave-<n>.md`,
raw runs beside it (`.jsonl`).

`--side-options SIDE=SETTING=VALUE` (repeatable) starts that side's server with `-c SETTING=VALUE`
after the gate's own settings: head-against-head runs put `prev` and `head` at one commit with a
switch off on one side and on on the other. Before any pair, every side at head's commit must have
`PARALLEL SAFE` markers (`proparallel = 's'`) on the functions of `==>` and `bitbm25.score`, or the
gate stops: a database whose extension was created by an older build keeps its markers (R7) and
would run every parallel workload serially.

`--pg-search-docker` and `--tin-docker` run instead the competitor columns (D6 Step 3, lead decision
22; `bench.competitors`): our extension at head's commit beside pg_search, or beside TIN in
PlanetScale's Lead image, in one container, with Docker started by the user; no native pair runs
with them. Docker and the images are checked before the lock.
"""

import argparse
import contextlib
import dataclasses
import importlib
import json
import math
import os
import pathlib
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time

from . import gate

PG_BENCH = pathlib.Path(os.environ.get("VECBENCH_PG", "/Volumes/ExternalData/XDG/pg-bench"))  # lab/vec/pg.sh's
RELEASE, SHARED_DATA = PG_BENCH / "18.7", PG_BENCH / "data-18"
PG_SH = pathlib.Path(__file__).resolve().parents[1] / "lab" / "vec" / "pg.sh"
LOCKS = pathlib.Path(os.environ.get("BENCH_LOCK_DIR", "/Volumes/ExternalData"))
LOCK, QUIET = LOCKS / "bench.lock", LOCKS / "quiet.lock"
PSI, MEMINFO = pathlib.Path("/proc/pressure/memory"), pathlib.Path("/proc/meminfo")  # Linux
PSI_CRITICAL = 10.0  # % of the last 10 s in which every task waited for memory: read as macOS's level 4
PORT = 28900
# the docker gate's container settings (shared_buffers, work memories), fsync off, and Postgres's
# default two maintenance workers, which the size and build check is judged at
SERVER = f"-c port={PORT} -c listen_addresses=localhost -c shared_buffers=1GB -c fsync=off -c work_mem=64MB -c maintenance_work_mem=1GB -c max_parallel_maintenance_workers=2"
CFG = {"churn": 0.1, "steady_rows": 1_000_000, "size_rows": 1_000_000}  # the docker gate's defaults
TOP = "ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
# gate.MEASURED's SQL: a post-foundation side's, and R4's single-field stand-in on `pre` (None: the
# same SQL, whose tables `pre` doesn't build)
SQL = {
    "two-field:order": (f"SELECT id FROM two_field WHERE body ==> %s {TOP}", f"SELECT id FROM docs_bb WHERE body ==> %s {TOP}"),
    "two-field:other": (f"SELECT id FROM two_field WHERE title ==> %s {TOP}", f"SELECT id FROM titles_bb WHERE body ==> %s {TOP}"),
    "sparse": (f"SELECT id FROM sparse_t WHERE sparse ==> %s {TOP}", f"SELECT id FROM sparse_bb WHERE body ==> %s {TOP}"),
    "filter-top10": (f"SELECT id FROM feat_bb WHERE body ==> %s AND n BETWEEN 100 AND 500 {TOP}", None),
    "sort-col": ("SELECT id FROM feat_bb WHERE body ==> %s ORDER BY n, id LIMIT 10", None),
    "agg-group": ("SELECT cat FROM (SELECT cat, count(*), sum(n) FROM feat_bb WHERE body ==> %s GROUP BY cat) x", None),
}
VS_PRE = ("steady:top10", "steady:count", "cold:restart", "size-build")  # with the term workloads
# the competitor columns (bench.competitors fills them): pg_search, and TIN at its index defaults and at ours
COMPETITOR_COLUMNS = ["pg_search", "TIN (TIN's defaults)", "TIN (our options)"]
NAN = float("nan")


@dataclasses.dataclass
class Side:
    name: str  # "pre" (pre-foundation), "prev" (previous wave), "head"
    pg: pathlib.Path  # a copy of the release install with this side's pg_bitbm25
    data: pathlib.Path
    commit: str
    options: list = dataclasses.field(default_factory=list)  # (setting, value): `-c` on its server


class ServerStop(gate.GateStop):
    """A server that won't start or stop: the gate stops; no workload is charged with it."""


SETTING = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?")
VALUE = re.compile(r"[A-Za-z0-9_.+:/,-]+")  # no space, quote or shell character: it rides pg_ctl -o


def side_options(specs: list[str], names: set) -> dict:
    """`--side-options` values, `SIDE=SETTING=VALUE` each, as {side: [(setting, value), ...]} in
    the order given."""
    out = {}
    for spec in specs:
        side, eq, rest = spec.partition("=")
        if not eq or side not in names:
            raise SystemExit(f"--side-options {spec!r}: SIDE must be one of {', '.join(sorted(names))}")
        setting, eq, value = rest.partition("=")
        if not eq or not value:
            raise SystemExit(f"--side-options {spec!r}: give SIDE=SETTING=VALUE")
        if not SETTING.fullmatch(setting):
            raise SystemExit(f"--side-options {spec!r}: {setting!r} is not a setting name")
        if not VALUE.fullmatch(value):
            raise SystemExit(f"--side-options {spec!r}: the value {value!r} holds a space, quote or shell character")
        if any(k == setting for k, _ in out.get(side, [])):
            raise SystemExit(f"--side-options: {side}'s {setting} given twice")
        out.setdefault(side, []).append((setting, value))
    return out


def _options(side: Side) -> str:
    return "".join(f" -c {k}={v}" for k, v in side.options)


MARKERS = """SELECT p.oid::regprocedure::text, p.proparallel FROM pg_proc p
 WHERE p.oid IN (SELECT oprcode FROM pg_operator WHERE oprname = '==>')
    OR (p.proname = 'score' AND p.pronamespace = to_regnamespace('bitbm25'))
 ORDER BY 1"""


def check_markers(c, side: str) -> None:
    """The functions of `==>` and `bitbm25.score` in the side's database are PARALLEL SAFE (D6 Step
    2), or the gate stops naming the others."""
    rows = c.execute(MARKERS).fetchall()
    if not rows:
        raise gate.GateStop(f"{side}: no ==> function found: is pg_bitbm25 created in the gate's database?")
    unsafe = [f"{f} ({p})" for f, p in rows if p != "s"]
    if unsafe:
        raise gate.GateStop(f"{side}: not PARALLEL SAFE: {', '.join(unsafe)}: create the extension from this side's install "
                            "in a fresh data directory (R7: a database keeps the markers of the build that created it)")


def _cmd(*cmd) -> str:
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if r.returncode:
        raise ServerStop(f"stop: {pathlib.Path(str(cmd[0])).name} {cmd[-1]}: {(r.stderr or r.stdout)[-500:]}")
    return r.stdout


def _git(worktree: pathlib.Path, *args) -> str:
    return subprocess.run(["git", "-C", str(worktree), *args], capture_output=True, text=True).stdout.strip()


def install(side: Side, worktree: pathlib.Path) -> None:
    """The side's copy of the release install (an APFS clone on macOS), made if missing, with the
    worktree's pg_bitbm25 built into it (`PGRX_HOME` from the environment) and its commit written
    to `<pg>/wave.commit`. The worktree must be clean and at the side's commit."""
    head = _git(worktree, "rev-parse", "HEAD")
    if not head or head != _git(worktree, "rev-parse", "--verify", "--quiet", f"{side.commit}^{{commit}}"):
        raise SystemExit(f"{worktree}: HEAD is {head[:12] or '?'}, not {side.commit}")
    if _git(worktree, "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit(f"{worktree}: uncommitted changes")
    if not side.pg.exists():
        subprocess.run(["/bin/cp", "-cR" if sys.platform == "darwin" else "-R", str(RELEASE), str(side.pg)], check=True)
    subprocess.run(["cargo", "pgrx", "install", "--release", "--pg-config", str(side.pg / "bin" / "pg_config")], cwd=worktree / "pg", check=True)
    (side.pg / "wave.commit").write_text(head + "\n")


def stamp(side: Side, dataset: str) -> str:
    """What a side's data directory holds: its install's commit, the dataset and the side's options
    (none: the stamp of a run before `--side-options`)."""
    return f"{(side.pg / 'wave.commit').read_text().strip()} {dataset}{_options(side)}\n"


def check_sides(sides: dict, dataset: str) -> None:
    """Each install made by `install` at its side's commit; no two sides on one data directory; an
    existing data directory stamped with this side's commit and dataset (else its tables would be
    another commit's indexes, timed silently)."""
    datas = [s.data.resolve() for s in sides.values()]
    if len(set(datas)) != len(datas):
        raise SystemExit("--side: two sides share a data directory")
    for s in sides.values():
        built = s.pg / "wave.commit"
        if not built.exists():
            raise SystemExit(f"{s.name}: {built} is missing: install the side with bench.wave.install")
        if not built.read_text().startswith(s.commit):
            raise SystemExit(f"{s.name}: {s.pg} holds pg_bitbm25 {built.read_text().strip()}, not {s.commit}")
        mark = s.data / "wave.stamp"
        if s.data.exists() and (not mark.exists() or mark.read_text() != stamp(s, dataset)):
            held = f"by {mark.read_text().strip()}" if mark.exists() else "without a wave.stamp"
            raise SystemExit(f"{s.name}: {s.data} was built {held}, not {stamp(s, dataset).strip()}: remove it or name a fresh one")


def _running(pg: pathlib.Path, data: pathlib.Path) -> bool:
    return subprocess.run([str(pg / "bin" / "pg_ctl"), "status", "-D", str(data)], capture_output=True).returncode == 0


def start(side: Side) -> str:
    """pg_ctl start on 28900 (`SERVER`, then the side's options), the data directory created first
    if missing; the DSN."""
    if not (side.data / "PG_VERSION").exists():
        _cmd(side.pg / "bin" / "initdb", "-D", side.data, "-U", "bench", "--no-sync")
    _cmd(side.pg / "bin" / "pg_ctl", "-D", side.data, "-l", side.data / "server.log", "-w", "-o", SERVER + _options(side), "start")
    return f"postgresql://bench@localhost:{PORT}/postgres"


def stop(side: Side) -> None:
    _cmd(side.pg / "bin" / "pg_ctl", "-D", side.data, "-m", "fast", "-w", "stop")


def restart_cold(side: Side, remove_cache: bool) -> None:
    """A cold workload's start, natively: the server stopped, the index cache files removed when
    asked (else as a restart finds them), the server started."""
    stop(side)
    if remove_cache:
        shutil.rmtree(side.data / "bitbm25_cache", ignore_errors=True)
    start(side)


def judged_names(clients: list[int], extra: list[tuple[str, str]]) -> list[str]:
    term = [f"{t}:{w}:c{c}:{p}" for t in ("clean", "churned") for c in clients for w in gate.JUDGED for p in gate.PREPARE]
    return term + ["steady:top10", "steady:count", "cold:restart", *gate.MEASURED, "size-build"] + [n for n, _ in extra]


def _vs_pre(name: str) -> bool:
    """Judged against `pre` too; everything else is reported against it."""
    return name.startswith(("clean:", "churned:")) or name in VS_PRE


def row(verdict: str) -> gate.Verdict:
    """A report row without numbers (an error)."""
    return gate.Verdict(verdict, NAN, (NAN, NAN), NAN, (NAN, NAN))


def _err(e: Exception) -> str:
    return " ".join(repr(e).split())[:300]


def run_pair(pair, baselines, names, runner, res, errors, session, guard=lambda step: None) -> None:
    """One pair against each baseline: it and `head` in `gate.pair_order(pair)`, each side in its own
    session (its server up), every workload once. Results go to res[baseline][side][name]; a
    workload's exception goes to errors[(side, name)] (the first one), not up."""
    for b in baselines:
        for role in gate.pair_order(pair):
            side = b if role == "baseline" else "head"
            with session(side):
                for n in names:
                    guard(f"pair {pair} {side} {n}")
                    try:
                        out = runner(side, n)
                    except ServerStop:
                        raise
                    except Exception as e:  # attributed: head's fails the gate, a baseline's is judged
                        errors.setdefault((side, n), _err(e))
                        continue
                    res.setdefault(b, {}).setdefault(side, {}).setdefault(n, []).append(out)


def _size_row(base, head) -> gate.Verdict:
    """gate.size_build_verdict over each pair's (bytes, build seconds); the ratio is the paired
    build-time mean."""
    bb, hb = statistics.mean(s for s, _ in base), statistics.mean(s for s, _ in head)
    v = gate.size_build_verdict(bb, hb, [t for _, t in base], [t for _, t in head])
    ratio = statistics.mean(h / b for (_, b), (_, h) in zip(base, head))
    return gate.Verdict(f"{v} (bytes {bb:,.0f} → {hb:,.0f})", ratio, (NAN, NAN), NAN, (NAN, NAN))


def judge(baselines, res, errors, names, max_pairs) -> dict:
    """verdicts[name][baseline]: gate.paired_verdict's (or the size check's), "reported" where the
    name is only reported against that baseline, or the failure attributed to a side."""
    out = {}
    for n in names:
        out[n] = {}
        for b in baselines:
            if ("head", n) in errors:
                v = row(f"fail: {errors['head', n]}")
            elif (b, n) in errors:  # a capability only if it never ran and isn't judged against both
                ran = res.get(b, {}).get(b, {}).get(n)
                why = "inconclusive: baseline failed" if _vs_pre(n) or ran else "reported (baseline can't run it)"
                v = row(f"{why}: {errors[b, n]}")
            else:
                v = _size_row(res[b][b][n], res[b]["head"][n]) if n == "size-build" else gate.paired_verdict(res[b][b][n], res[b]["head"][n], max_pairs)
                if b == "pre" and not _vs_pre(n):
                    v.verdict = "reported"
            out[n][b] = v
    return out


def extend(verdicts: dict, errors: dict, pair: int, max_pairs: int, grew: bool) -> bool:
    """Another pair: below --max-pairs, the swap not grown, head not failed (no pair changes that),
    and a judged row straddling."""
    return (pair < max_pairs and not grew and not any(s == "head" for s, _ in errors)
            and any(v.verdict == "more" for rows in verdicts.values() for v in rows.values()))


def failed(verdicts: dict) -> list[str]:
    return [n for n, rows in verdicts.items() if any(v.verdict.startswith(("fail", "inconclusive")) for v in rows.values())]


def _num(x: float) -> str:
    return "-" if math.isnan(x) else f"{x:.3f}"


def report(n: int, verdicts: dict, facts: dict, path: pathlib.Path) -> None:
    f = dict(facts)
    commits, dataset, machine, pg = f.pop("commits"), f.pop("dataset"), f.pop("machine", "laptop"), f.pop("pg_search", {})
    competitors = {"pg_search": pg, **f.pop("competitors", {})}
    bases = [b for b in ("prev", "pre") if any(b in rows for rows in verdicts.values())]
    cols = ["workload"] + [f"{b} {c}" for b in bases for c in ("ratio", "95% CI", "p99", "verdict")] + COMPETITOR_COLUMNS
    lines = [f"# Wave {n} gate: {dataset} on {machine}; " + ", ".join(f"{s} {c}" for s, c in commits.items()), "",
             "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for name, rows in verdicts.items():
        cells = [name]
        for b in bases:
            v = rows[b]
            ci = "-" if math.isnan(v.ci[0]) else f"[{_num(v.ci[0])}, {_num(v.ci[1])}]"
            cells += [_num(v.mean), ci, _num(v.p99_mean), v.verdict.replace("|", "\\|")]
        lines.append("| " + " | ".join(cells + [competitors.get(c, {}).get(name, "not run") for c in COMPETITOR_COLUMNS]) + " |")
    lines += [""] + [f"{k}: {v}" for k, v in f.items()]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


@contextlib.contextmanager
def bench_lock(judged: bool, lock: pathlib.Path = LOCK, quiet: pathlib.Path = QUIET, who: str = "bench.wave"):
    """The bench lock is a directory: taken with an atomic mkdir, removed in `finally` (lead
    decision 2); its owner.txt names `who`. A judged run also needs the lead's quiet lock, which
    pauses every other session."""
    if judged and not quiet.exists():
        raise SystemExit(f"a judged run (--pairs above 1) needs {quiet}, which the lead holds while every other session waits")
    try:
        os.mkdir(lock)
    except FileExistsError:
        owner = lock / "owner.txt"
        raise SystemExit(f"{lock} is held ({owner.read_text().strip() if owner.exists() else 'no owner.txt'}): rerun when it is free")
    try:
        (lock / "owner.txt").write_text(f"{who}, pid {os.getpid()}, started {time.ctime()}\n")
        yield
    finally:
        (lock / "owner.txt").unlink(missing_ok=True)
        os.rmdir(lock)


PRESSURE, SWAP = "sysctl -n kern.memorystatus_vm_pressure_level", "sysctl vm.swapusage"  # gate.machine_ok's


def _native_sh(cmd: str) -> str:
    """gate.machine_ok's commands, natively: there is no Docker VM, so its swap reads zero. On Linux
    the two sysctls are answered from /proc, in macOS's form; a kernel without PSI is an error."""
    if cmd == gate.VM_MEMINFO:
        return "SwapTotal: 0 kB\nSwapFree: 0 kB\n"
    if sys.platform == "darwin":
        return gate._sh(cmd)
    if cmd == PRESSURE:
        return "4" if float(re.search(r"^full avg10=([\d.]+)", PSI.read_text(), re.M).group(1)) >= PSI_CRITICAL else "1"
    if cmd == SWAP:
        mem = dict(re.findall(r"(\w+):\s+(\d+)", MEMINFO.read_text()))
        return f"used = {(int(mem['SwapTotal']) - int(mem['SwapFree'])) / 1024:.1f}M"
    raise ValueError(f"no Linux answer for {cmd!r}")


PRESSURE_WAIT = 10  # minutes memory pressure level 4 may last before a workload before the gate stops


def _guard(step: str) -> None:
    """Before every workload: under 10 GB free on the system disk the gate stops (each side's server
    stops with it); at memory pressure level 4 it waits up to PRESSURE_WAIT minutes for the pressure
    to ease, then stops. Session swap growth still keeps the gate from extending (`machine_check`)."""
    free = shutil.disk_usage("/System/Volumes/Data" if sys.platform == "darwin" else "/").free
    if free < gate.MIN_FREE_DISK:
        raise gate.GateStop(f"stop: disk: {free / 2**30:.1f} GB free before {step}")
    for minute in range(PRESSURE_WAIT + 1):
        if _native_sh(PRESSURE).strip() != "4":
            if minute:
                print(f"waited {minute} min at memory pressure level 4 before {step}", file=sys.stderr, flush=True)
            return
        if minute < PRESSURE_WAIT:
            time.sleep(60)
    raise gate.GateStop(f"stop: memory pressure level 4 for {PRESSURE_WAIT} min before {step}")


def replay(path: pathlib.Path, upto: int, baselines: list[str], names: list[str]) -> tuple[dict, dict]:
    """--resume: run_pair's results and errors for pairs 0..upto-1, rebuilt from the raw-runs log by
    replaying run_pair's session order. A session's runs are consecutive and in `names` order (so a
    head session straight after another starts again at an earlier name); a name with no run in its
    session raised before its run was logged; a logged run `check_run` refuses is an error, as in
    `workload`. A record that fits no session stops the resume."""
    idx = {n: i for i, n in enumerate(names)}
    fields = [f.name for f in dataclasses.fields(gate.Run)]
    recs = []
    with open(path) as f:
        for line in f:
            d = json.loads(line)
            if d["pair"] < upto:
                d.pop("latencies_ms", None)
                recs.append(d)
    res, errors, at = {}, {}, 0
    for p in range(upto):
        for b in baselines:
            for role in gate.pair_order(p):
                side, seen, last = b if role == "baseline" else "head", set(), -1
                while at < len(recs) and recs[at]["pair"] == p and recs[at]["side"] == side and idx.get(recs[at]["workload"], -1) > last:
                    d, at = recs[at], at + 1
                    n = d["workload"]
                    last = idx[n]
                    seen.add(n)
                    if n == "size-build":
                        out = (d["size_bytes"], d["build_s"])
                    else:
                        out = gate.Run(**{k: d[k] for k in fields})
                        try:
                            gate.check_run(out)
                        except gate.GateStop as e:
                            errors.setdefault((side, n), _err(e))
                            continue
                    res.setdefault(b, {}).setdefault(side, {}).setdefault(n, []).append(out)
                for n in names:
                    if n not in seen:
                        errors.setdefault((side, n), "raised before its run was logged (replayed by --resume)")
    if at != len(recs):
        d = recs[at]
        raise SystemExit(f"--resume: {path}: record {at} (pair {d['pair']} {d['side']} {d['workload']}) fits no session")
    return res, errors


def _p99(lat: list[float]) -> float:
    return float(statistics.quantiles(lat, n=100)[98]) if len(lat) > 1 else lat[0]


def _sql_timed(sql: str, texts: list[str], min_s: float, check=None):
    """A SQL workload on one connection: an untimed pass, then passes until `min_s` of query time.
    Each `%s` in the SQL is the query; its leading `SET ...;` lines run once, untimed, first.
    `check(i, rows)`, if given, scores the untimed pass's answer to query i (the Run's correct)."""
    import psycopg

    from .engines import postgres

    sets = []
    while sql.startswith("SET "):
        first, sql = sql.split(";\n", 1)
        sets.append(first)
    n = sql.count("%s")
    with psycopg.connect(postgres.DSN, autocommit=True) as c:
        for s in sets:
            c.execute(s)
        correct = 1.0
        for i, t in enumerate(texts):
            rows = c.execute(sql, [t] * n).fetchall()
            if check is not None:
                correct = min(correct, check(i, rows))
        lat = []
        while sum(lat) < min_s * 1000 or not lat:
            for t in texts:
                t0 = time.perf_counter_ns()
                c.execute(sql, [t] * n).fetchall()
                lat.append((time.perf_counter_ns() - t0) / 1e6)
    return gate.Run("", len(lat) / (sum(lat) / 1000), _p99(lat), correct), lat


def _build(sql: str):
    """A module's build workload: its index dropped if there, built (timed), dropped."""
    idx = re.search(r"INDEX\s+(?:CONCURRENTLY\s+)?(?:IF NOT EXISTS\s+)?(\w+)", sql, re.I).group(1)
    c = gate._con()
    try:
        c.execute(f"DROP INDEX IF EXISTS {idx}")
        t0 = time.perf_counter()
        c.execute(sql)
        took = time.perf_counter() - t0
        c.execute(f"DROP INDEX {idx}")
    finally:
        c.close()
    return gate.Run("", 1 / took, took * 1000), [took * 1000]


def _gate(a, sides: dict) -> int:
    from . import corpus
    from .engines import postgres

    docs = corpus.load(a.dataset)
    qs = [json.loads(line) for line in open(corpus.DATA / a.dataset / "queries.jsonl")]
    ors = [q for q in qs if q["kind"] == "or"]
    texts = [" OR ".join(q["terms"]) for q in ors]
    mods = [importlib.import_module(m) for m in a.modules.split(",") if m]
    extra = [(n, kind, sql) for m in mods for kind in ("WAVE_WORKLOADS", "COLD_WORKLOADS", "BUILD_WORKLOADS") for n, sql in getattr(m, kind, [])]
    names = judged_names(a.clients, [(n, sql) for n, _, sql in extra])
    if len(set(names)) != len(names):
        raise SystemExit(f"--modules: two workloads share a name: {sorted({n for n in names if names.count(n) > 1})}")
    extra = {n: (kind, sql) for n, kind, sql in extra}
    baselines = [b for b in ("pre", "prev") if b in sides]
    max_pairs = a.pairs if a.pairs <= 1 else max(a.pairs, a.max_pairs)  # a smoke never extends
    path = a.report or pathlib.Path("bench") / "reports" / f"wave-{a.n}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.with_suffix(".jsonl")
    state = {"machine": None, "grew": False, "setup": set(), "steady": None, "pair": 0, "marked": set()}
    head_build = (sides["head"].pg / "wave.commit").read_text().strip()
    marked = {s for s, side in sides.items() if (side.pg / "wave.commit").read_text().strip() == head_build}
    facts = {"setup": {}, "setup errors": {}, "steady inserts": {}, "machine per session": []}
    res, errors, pair = {}, {}, 0
    if a.resume:  # the sides' data hold their setup; the log keeps only the completed pairs
        res, errors = replay(raw, a.resume, baselines, names)
        whole = raw.with_name(f"{raw.name}.before-resume-{a.resume}")
        raw.rename(whole)
        with open(whole) as src, open(raw, "w") as dst:
            dst.writelines(line for line in src if json.loads(line)["pair"] < a.resume)
        state["setup"], pair = set(sides), a.resume
        facts["resumed"] = f"at pair {a.resume}: the pairs before it replayed from {whole}"
    log = open(raw, "a")

    def machine_check(s):
        for attempt in range(4):
            if attempt == 3:
                raise gate.GateStop("inconclusive: machine: memory pressure is critical")
            ok, st = gate.machine_ok(state["machine"], sh=_native_sh)
            if st[2] != "4":  # level 4 waits; swap growth only stops the gate from extending
                state["grew"] |= not ok
                state["machine"] = st
                facts["machine per session"].append({"pair": state["pair"], "side": s, "swap_used_mb": st[0], "pressure": st[2], "grew": not ok})
                return
            time.sleep(60)

    def setup(s):
        try:
            facts["setup"][s] = gate._setup(s, docs, CFG, pg_search=False, post_foundation=s != "pre")
        except Exception as e:  # head's fails the gate; a baseline's workloads report their own errors
            facts["setup errors"][s] = _err(e)
        for m in mods:
            if hasattr(m, "WAVE_SETUP"):
                c = gate._con()
                try:
                    m.WAVE_SETUP(c, docs, s)
                except Exception as e:
                    facts["setup errors"][f"{s} {m.__name__}"] = _err(e)
                finally:
                    c.close()
        # the setup's one-time load is no run's swap growth
        state["machine"] = gate.machine_ok(None, sh=_native_sh)[1]

    @contextlib.contextmanager
    def session(s):
        side = sides[s]
        machine_check(s)
        try:
            postgres.DSN = start(side)
            mark = side.data / "wave.stamp"
            if not mark.exists():
                mark.write_text(stamp(side, a.dataset))
            if s not in state["setup"]:
                state["setup"].add(s)
                setup(s)
            if s in marked and s not in state["marked"]:  # before any timed run, a resumed one too
                c = gate._con()
                try:
                    check_markers(c, s)
                finally:
                    c.close()
                state["marked"].add(s)
            yield
        finally:
            if _running(side.pg, side.data):
                stop(side)

    def workload(s, name):
        side, kind, sql = sides[s], *extra.get(name, (None, None))
        if name.startswith(("clean:", "churned:")):
            t, mode, qkind, c, p = name.split(":")
            e = gate._bb("docs_bb", "docs_bb_idx") if t == "clean" else gate._bb("docs_churn", "docs_churn_idx")
            e.prepare_threshold = gate.PREPARE[p]
            try:
                run, lat = gate._timed(e, mode, qkind, [q for q in qs if q["kind"] == qkind], int(c[1:]), a.min_seconds)
            finally:
                e.close()
        elif name.startswith("steady:"):
            if name == "steady:top10":  # one steady-insert run times both
                state["steady"] = None
                state["steady"], inserted = gate._steady(ors, docs, CFG, a.min_seconds)
                facts["steady inserts"].setdefault(s, []).append(inserted)
            if state["steady"] is None:
                raise gate.GateStop("steady-insert didn't run on this side: see steady:top10")
            run, lat = state["steady"][name.split(":")[1]]
        elif name == "cold:restart" or kind == "COLD_WORKLOADS":
            restart_cold(side, False)
            if sql:
                c = gate._con()
                try:
                    c.execute(sql)
                finally:
                    c.close()
            run, lat = gate._cold(ors, docs)
        elif name == "size-build":
            size, took = gate._size_build(s, CFG, post_foundation=s != "pre")
            log.write(json.dumps({"pair": state["pair"], "side": s, "workload": name, "size_bytes": size, "build_s": took}) + "\n")
            log.flush()
            return size, took
        elif name in SQL:
            post, stand_in = SQL[name]
            run, lat = _sql_timed(stand_in if s == "pre" and stand_in else post, texts, a.min_seconds)
        elif kind == "WAVE_WORKLOADS":
            run, lat = _sql_timed(sql, texts, a.min_seconds)
        else:
            run, lat = _build(sql)
        run.workload = name
        log.write(json.dumps({"pair": state["pair"], "side": s, **dataclasses.asdict(run), "latencies_ms": lat}) + "\n")
        log.flush()
        gate.check_run(run)
        return run

    shared = _running(RELEASE, SHARED_DATA)
    if shared:
        _cmd("sh", PG_SH, "stop")
    try:
        # every side set up in a session of its own first: a session timed right after its side's
        # setup (builds, VACUUM, CHECKPOINT) runs slower than its pair's other side
        for s in [*baselines, "head"]:
            with session(s):
                pass
        while True:
            state["pair"] = pair
            run_pair(pair, baselines, names, workload, res, errors, session, _guard)
            pair += 1
            if pair < a.pairs:
                continue
            if not extend(judge(baselines, res, errors, names, max_pairs), errors, pair, max_pairs, state["grew"]):
                break
    finally:
        log.close()
        if shared:
            _cmd("sh", PG_SH, "start")
    verdicts = judge(baselines, res, errors, names, pair)  # no pair follows: a straddle is inconclusive
    head_broke = [n for (s, n) in errors if s == "head"] + [k for k in facts["setup errors"] if k.split()[0] == "head"]
    bad = failed(verdicts)
    out = {
        "dataset": f"{a.dataset} ({len(docs):,} docs)",
        "commits": {s: sides[s].commit for s in ("pre", "prev", "head") if s in sides},
        "machine": "laptop" if sys.platform == "darwin" else platform.node(),
        "gate": "smoke (one pair, not a verdict)" if a.pairs <= 1 else ("fail: " + ", ".join(bad + head_broke) if bad or head_broke else "pass"),
        "pairs": pair, "clients": a.clients, "at least seconds a run": a.min_seconds, "modules": a.modules or "none",
        "server": SERVER, "side options": {s: _options(side).strip() for s, side in sides.items() if side.options} or "none",
        "raw runs": str(path.with_suffix(".jsonl")), **facts,
    }
    report(a.n, verdicts, out, path)
    print(path.read_text())
    return 1 if head_broke or (a.pairs > 1 and bad) else 0


def main(argv: list[str], lock: pathlib.Path = LOCK, quiet: pathlib.Path = QUIET) -> int:
    ap = argparse.ArgumentParser(prog="bench.wave", description=__doc__.split("\n\n")[0])
    ap.add_argument("n", type=int, help="the wave")
    ap.add_argument("--dataset", required=True, help="a folder under data/, e.g. synthetic-500000")
    ap.add_argument("--side", action="append", required=True, help="name=<pg>:<data>:<commit>, name pre, prev or head")
    ap.add_argument("--pairs", type=int, default=5)
    ap.add_argument("--max-pairs", type=int, default=10)
    ap.add_argument("--min-seconds", type=float, default=10.0, help="each timed run repeats its queries at least this long")
    ap.add_argument("--clients", type=lambda v: [int(x) for x in v.split(",")], default=[1, 8])
    ap.add_argument("--modules", default="", help="comma-separated modules with WAVE_WORKLOADS, e.g. bench.functions")
    ap.add_argument("--pg-search-docker", action="store_true",
                    help="fill the pg_search column instead: ours beside pg_search in one container (Docker started by the user)")
    ap.add_argument("--tin-docker", action="store_true",
                    help="fill the TIN columns instead: ours beside TIN in PlanetScale's Lead image, one container")
    ap.add_argument("--side-options", action="append", default=[], metavar="SIDE=SETTING=VALUE",
                    help="start SIDE's server with -c SETTING=VALUE (repeatable), e.g. head=bitbm25.enable_read_stream=on")
    ap.add_argument("--report", type=pathlib.Path, help="default bench/reports/wave-<n>.md")
    ap.add_argument("--resume", type=int, default=0, metavar="PAIR",
                    help="continue a stopped run at this pair: the pairs before it come from the raw-runs log (`replay`), on the sides' set-up data")
    a = ap.parse_args(argv)
    sides = {}
    for s in a.side:
        name, _, spec = s.partition("=")
        pg, data, commit = spec.split(":")
        sides[name] = Side(name, pathlib.Path(pg), pathlib.Path(data), commit)
    docker = [e for e, on in (("pg_search", a.pg_search_docker), ("tin", a.tin_docker)) if on]
    if docker:
        return _competitors(a, sides, docker, lock, quiet)
    if "head" not in sides or not {"pre", "prev"} & set(sides) or not set(sides) <= {"pre", "prev", "head"}:
        raise SystemExit("--side: head and at least one of pre, prev")
    for name, opts in side_options(a.side_options, set(sides)).items():
        sides[name].options = opts
    check_sides(sides, a.dataset)
    if a.resume and not all((s.data / "wave.stamp").exists() for s in sides.values()):
        raise SystemExit(f"--resume: {', '.join(str(s.data) for s in sides.values() if not (s.data / 'wave.stamp').exists())} not set up: nothing to resume")
    with _unwinding(), bench_lock(a.pairs > 1, lock, quiet):
        try:
            return _gate(a, sides)
        except gate.GateStop as e:
            print(e, file=sys.stderr)
            return 1


@contextlib.contextmanager
def _unwinding():
    """A SIGTERM or SIGHUP (a stopped background task) unwinds like Ctrl-C: servers stopped, the
    shared server restarted, the lock removed."""
    old = {sig: signal.signal(sig, lambda signum, frame: sys.exit(128 + signum)) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def _competitors(a, sides: dict, engines: list[str], lock: pathlib.Path, quiet: pathlib.Path) -> int:
    """The competitor columns alone (bench.competitors): Docker and the images checked before the
    lock, the shared server stopped while they run."""
    from . import competitors

    if "head" not in sides:
        raise SystemExit("--pg-search-docker/--tin-docker: --side head=<pg>:<data>:<commit> names our extension's commit")
    if a.resume or a.side_options:
        raise SystemExit("--resume and --side-options are the native gate's: the competitor columns run whole, at head's settings")
    commit = sides["head"].commit
    competitors.check(engines, commit, competitors.run_cmd)
    with _unwinding(), bench_lock(a.pairs > 1, lock, quiet):
        shared = _running(RELEASE, SHARED_DATA)
        if shared:
            _cmd("sh", PG_SH, "stop")
        try:
            return competitors.phase(a, commit, engines, competitors.run_cmd)
        except gate.GateStop as e:
            print(e, file=sys.stderr)
            return 1
        finally:
            if shared:
                _cmd("sh", PG_SH, "start")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
