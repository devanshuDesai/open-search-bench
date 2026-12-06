"""The paired A/B speed gate (bitbm25 foundation plan 0b, Task 19).

`bench gate <dataset> --baseline <ref> --candidate <ref>` builds one image per ref (same
Dockerfile and ParadeDB tag, only the engine checkout differs), runs the two sides alternately in
pairs, one container at a time on its own volume, and judges each workload on the per-pair qps
ratios (mean and a 95% BCa bootstrap interval) and the p99 ratios.
"""

import dataclasses
import datetime as dt
import json
import math
import random
import re
import shlex
import statistics
import subprocess
import time

QPS_FAIL, QPS_PASS, QPS_LOW, P99_MAX = 0.98, 0.98, 0.95, 1.10
JUDGED = [f"{m}:{k}" for m in ("top10", "count") for k in ("or", "and")]
# each judged term workload twice: every statement prepared from its first execution, and never
# prepared (Codex r5: a client's prepared statements and plain ones cost differently)
PREPARE = {"prep": 0, "plain": None}
MEASURED = ["two-field:order", "two-field:other", "sparse", "filter-top10", "sort-col", "agg-group"]


class GateStop(Exception):
    """The gate stops: `fail: incorrect ...` or `inconclusive: machine`."""


@dataclasses.dataclass
class Run:
    workload: str
    qps: float
    p99_ms: float
    correct: float = 1.0
    status: str = "ok"
    note: str = ""


@dataclasses.dataclass
class Verdict:
    verdict: str  # pass | fail | more | inconclusive
    mean: float
    ci: tuple
    p99_mean: float
    p99_ci: tuple


# ---- statistics ----


def _norm_ppf(p: float) -> float:
    return statistics.NormalDist().inv_cdf(min(max(p, 1e-12), 1 - 1e-12))


def bca_ci(xs: list[float], resamples: int = 10_000, alpha: float = 0.05, seed: int = 0) -> tuple[float, float]:
    """The 95% BCa bootstrap interval of the mean (a percentile interval undercovers at 5 pairs)."""
    n = len(xs)
    mean = sum(xs) / n
    if n < 2 or max(xs) == min(xs):
        return mean, mean
    rng = random.Random(seed)
    boots = sorted(sum(rng.choice(xs) for _ in range(n)) / n for _ in range(resamples))
    below = sum(b < mean for b in boots) / resamples
    z0 = _norm_ppf(below) if 0 < below < 1 else 0.0
    jack = [(sum(xs) - x) / (n - 1) for x in xs]
    jm = sum(jack) / n
    num = sum((jm - j) ** 3 for j in jack)
    den = 6 * sum((jm - j) ** 2 for j in jack) ** 1.5
    a = num / den if den else 0.0

    def at(p):
        z = _norm_ppf(p)
        q = statistics.NormalDist().cdf(z0 + (z0 + z) / (1 - a * (z0 + z)))
        return boots[min(resamples - 1, max(0, int(q * resamples)))]

    return at(alpha / 2), at(1 - alpha / 2)


def paired_verdict(base: list[Run], cand: list[Run], max_pairs: int = 10) -> Verdict:
    ratios = [c.qps / b.qps for b, c in zip(base, cand)]
    p99 = [c.p99_ms / b.p99_ms for b, c in zip(base, cand)]
    mean, ci = sum(ratios) / len(ratios), bca_ci(ratios)
    p99_mean, p99_ci = sum(p99) / len(p99), bca_ci(p99, seed=1)
    if ci[1] < QPS_FAIL or p99_ci[0] > P99_MAX:
        v = "fail"
    elif mean >= QPS_PASS and ci[0] > QPS_LOW and p99_mean <= P99_MAX:
        v = "pass"
    else:
        v = "inconclusive" if len(ratios) >= max_pairs else "more"
    return Verdict(v, mean, ci, p99_mean, p99_ci)


def size_build_verdict(base_bytes: int, cand_bytes: int, base_build_s: list[float], cand_build_s: list[float]) -> str:
    """Index plus cache bytes ≤ 1.02 × baseline, and the paired build-time mean ≤ 1.05."""
    build = sum(c / b for b, c in zip(base_build_s, cand_build_s)) / len(base_build_s)
    return "pass" if cand_bytes <= 1.02 * base_bytes and build <= 1.05 else "fail"


# ---- run checks and schedule ----


def check_run(r: Run):
    """A run counts only if every query succeeded and every answer passed its check."""
    if r.status != "ok" or r.correct < 1.0:
        raise GateStop(f"fail: incorrect: {r.workload}: status {r.status}, correct {r.correct} {r.note}")


def steady_insert_ok(top10: list[int], matches: set[int]) -> bool:
    """Steady inserts use only tokens no query has: every top-10 id is in the subset's matches."""
    return set(top10) <= matches


def timed_passes(one_pass, min_s: float = 10.0, clock=time.perf_counter) -> int:
    """Repeats a workload's query list until at least `min_s` have passed, finishing the pass."""
    t0, passes = clock(), 0
    while clock() - t0 < min_s:
        one_pass()
        passes += 1
    return passes


def pair_order(i: int) -> tuple[str, str]:
    return ("baseline", "candidate") if i % 2 == 0 else ("candidate", "baseline")


def steps(workload: str) -> list[str]:
    """A workload's steps in a run: the cold ones restart (cold:rm with the cache removed) and never
    warm."""
    if workload.startswith("cold"):
        return ["restart", "timed"]
    return ["warmup", "timed"]


def _sh(cmd: str) -> str:
    return subprocess.run(shlex.split(cmd), check=True, capture_output=True, text=True).stdout


SWAP_GROWTH_MB = 768  # swap fluctuates on a laptop in swap: growth past this between runs counts


def machine_ok(prev, sh=_sh):
    """(ok, state): memory pressure normal, host swap and the Docker VM's swap not grown since the
    previous run (read from inside the running container)."""
    level = sh("sysctl -n kern.memorystatus_vm_pressure_level").strip()
    used = float(re.search(r"used = ([\d.]+)M", sh("sysctl vm.swapusage")).group(1))
    mem = dict(re.findall(r"(\w+):\s+(\d+)", sh(VM_MEMINFO)))
    vm = int(mem["SwapTotal"]) - int(mem["SwapFree"])
    state = (used, vm, level)
    # the swap's absolute size isn't the test (the laptop runs in swap): its growth between runs
    # is, and memory pressure short of critical (level 4)
    ok = level != "4" and (prev is None or (used <= prev[0] + SWAP_GROWTH_MB and vm <= prev[1] + SWAP_GROWTH_MB * 1024))
    return ok, state


MIN_FREE_DISK = 10 * 2**30


def guard(step: str):
    """Before every step: under 10 GB free on the system disk, or at memory pressure level 4
    (critical), the containers stop and the gate exits."""
    import shutil

    free = shutil.disk_usage("/System/Volumes/Data").free
    if free < MIN_FREE_DISK:
        subprocess.run(["docker", "compose", "down"], capture_output=True)
        raise GateStop(f"stop: disk: {free / 2**30:.1f} GB free before {step}")
    if _sh("sysctl -n kern.memorystatus_vm_pressure_level").strip() == "4":
        subprocess.run(["docker", "compose", "down"], capture_output=True)
        raise GateStop(f"stop: memory pressure level 4 before {step}")


# ---- orchestration ----

import os  # noqa: E402
import threading  # noqa: E402

VM_MEMINFO = "docker compose exec -T paradedb cat /proc/meminfo"  # Docker Desktop's VM, from inside the container


def _compose(*args, env=None, check=True):
    return subprocess.run(["docker", "compose", *args], check=check, capture_output=True, text=True, env={**os.environ, **(env or {})})


def _side_env(side: str) -> dict:
    """Each side's image (tagged by side), its own named volume, and shared_buffers at 1GB so one
    container fits the 16 GB machine."""
    return {"BITBM25_REF": side, "BENCH_VOLUME": f"bench-gate-{side}", "PG_SHARED_BUFFERS": "1GB"}


def _wait_ready():
    import psycopg

    from .engines.postgres import DSN

    for _ in range(120):
        try:
            psycopg.connect(DSN, connect_timeout=2).close()
            return
        except psycopg.OperationalError:
            time.sleep(1)
    raise GateStop("inconclusive: the container never accepted connections")


def _up(side: str):
    """One container at a time: the other side's is stopped first."""
    _compose("down")
    r = _compose("up", "-d", "paradedb", env=_side_env(side), check=False)
    if r.returncode:
        raise GateStop(f"inconclusive: container {side}: {r.stderr[-500:]}")
    _wait_ready()


def _restart_cold(side: str, remove_cache: bool):
    """A cold workload's start: the server restarted, the index's cache files removed first or kept
    (as a restart finds them: written by the build, or by the queries before)."""
    if remove_cache:
        _compose("exec", "-T", "paradedb", "sh", "-c", 'rm -rf "$PGDATA"/bitbm25_cache', env=_side_env(side))
    _compose("restart", "paradedb", env=_side_env(side))
    _wait_ready()


def _worktree(repo: str, ref: str) -> str:
    path = f"/Volumes/ExternalData/tmp-gate-{re.sub(r'[^A-Za-z0-9._-]', '_', ref)}"
    subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", path], capture_output=True)
    subprocess.run(["git", "-C", repo, "worktree", "add", "--detach", "--force", path, ref], check=True, capture_output=True)
    return path


def _image(side: str, checkout: str):
    r = _compose("build", "paradedb", env={**_side_env(side), "BITBM25_DIR": checkout}, check=False)
    if r.returncode:
        raise GateStop(f"inconclusive: image {side}: {r.stderr[-800:]}")


def _con(dsn: str | None = None):
    import psycopg

    from .engines.postgres import DSN

    c = psycopg.connect(dsn or DSN, autocommit=True)
    c.execute("SET statement_timeout = 0")
    return c


CANDIDATE_OPTS = {"value": ""}  # extra WITH options on the candidate's indexes, e.g. ", positions = false"
SIDE = {"value": ""}


def _opts() -> str:
    return CANDIDATE_OPTS["value"] if SIDE["value"] == "candidate" else ""


def _bb(table: str, index: str):
    from .engines.postgres import BitBm25Pg

    e = BitBm25Pg()
    e.table, e.index = table, index

    def create_index():
        e.con.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        e.con.execute(f"CREATE INDEX {index} ON {table} USING bitbm25 (body) WITH (tokenizer = 'whitespace'{_opts()})")

    e.create_index = create_index
    return e


def _exists(c, table: str) -> bool:
    return c.execute("SELECT to_regclass(%s) IS NOT NULL", [table]).fetchone()[0]


def _derived(docs, seed: int = 7):
    """R4's corpora: titles (each document's first 8 tokens), and the sparse field (the text of 5%
    of rows, chosen by seed)."""
    rng = random.Random(seed)
    titles = [" ".join(d.split()[:8]) for d in docs]
    sparse = {i for i in range(len(docs)) if rng.random() < 0.05}
    return titles, sparse


def _setup(side: str, docs, cfg, pg_search: bool = True, post_foundation: bool | None = None) -> dict:
    """The side's tables on its volume, built once (a later run finds them): clean, churned, and
    the measured workloads' tables; pg_search's only when `pg_search`, the two-field, sparse and
    feature tables only when `post_foundation` (by default the candidate). Returns build facts for
    the report."""
    if post_foundation is None:
        post_foundation = side == "candidate"
    c, facts = _con(), {}
    if not _exists(c, "docs_bb"):
        facts["clean_build_s"] = _bb("docs_bb", "docs_bb_idx").build(docs, None)
    if not _exists(c, "docs_churn"):
        c.execute("CREATE TABLE docs_churn AS SELECT * FROM docs_bb")
        # a churned heap; the index rewrites a segment past 1% dead rows, so its statistics (which
        # count excluded rows until a rewrite) and so its answers stay the clean table's
        c.execute(f"CREATE INDEX docs_churn_idx ON docs_churn USING bitbm25 (body) WITH (tokenizer = 'whitespace', dead_percent_threshold = 0.01{_opts()})")
        e = _bb("docs_churn", "docs_churn_idx")
        facts["churn_s"] = e.churn(cfg["churn"])
        e.close()
    titles, sparse = _derived(docs)
    if post_foundation:
        if not _exists(c, "two_field"):
            c.execute("CREATE TABLE two_field (id bigint, title text, body text)")
            with c.cursor().copy("COPY two_field FROM STDIN") as cp:
                for i, d in enumerate(docs):
                    cp.write_row((i, titles[i], d))
            c.execute(f"CREATE INDEX two_field_idx ON two_field USING bitbm25 (title, body) WITH (tokenizer = 'whitespace'{_opts()})")
        if not _exists(c, "sparse_t"):
            c.execute("CREATE TABLE sparse_t (id bigint, body text, sparse text)")
            with c.cursor().copy("COPY sparse_t FROM STDIN") as cp:
                for i, d in enumerate(docs):
                    cp.write_row((i, d, d if i in sparse else None))
            c.execute(f"CREATE INDEX sparse_t_idx ON sparse_t USING bitbm25 (body, sparse) WITH (tokenizer = 'whitespace'{_opts()})")
        if not _exists(c, "feat_bb"):
            c.execute("CREATE TABLE feat_bb AS SELECT id, body, (id % 1000)::int AS n, 'c' || (id % 20) AS cat FROM docs_bb")
            c.execute(f"CREATE INDEX feat_bb_idx ON feat_bb USING bitbm25 (body, n, cat bitbm25_keyword_ops) WITH (tokenizer = 'whitespace'{_opts()})")
        if pg_search and not _exists(c, "feat_pdb"):
            c.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
            c.execute("CREATE TABLE feat_pdb AS SELECT * FROM feat_bb")
            c.execute(
                "CREATE INDEX feat_pdb_idx ON feat_pdb USING bm25 (id, (body::pdb.unicode_words('pnorms=true')), n, (cat::pdb.literal)) "
                "WITH (key_field = 'id')"
            )
    else:
        # R4's baseline: single-field indexes over the same texts
        if not _exists(c, "titles_bb"):
            c.execute("CREATE TABLE titles_bb (id bigint, body text)")
            with c.cursor().copy("COPY titles_bb FROM STDIN") as cp:
                for i in range(len(docs)):
                    cp.write_row((i, titles[i]))
            c.execute("CREATE INDEX titles_bb_idx ON titles_bb USING bitbm25 (body) WITH (tokenizer = 'whitespace')")
        if not _exists(c, "sparse_bb"):
            c.execute("CREATE TABLE sparse_bb (id bigint, body text)")
            with c.cursor().copy("COPY sparse_bb FROM STDIN") as cp:
                for i in sorted(sparse):
                    cp.write_row((i, docs[i]))
            c.execute("CREATE INDEX sparse_bb_idx ON sparse_bb USING bitbm25 (body) WITH (tokenizer = 'whitespace')")
    c.execute("VACUUM ANALYZE")
    c.execute("CHECKPOINT")
    c.close()
    return facts


def _timed(e, mode, kind, qs, clients, min_s, warm=True):
    """One judged run: an untimed warm-up pass (unless cold), then the query list repeated until at
    least `min_s` have passed, the pass finished. (Run, per-query latencies)."""
    from .run import run_workload

    t, n, lat, correct, first = 0.0, 0, [], 1.0, True
    while t < min_s or n == 0:
        r = run_workload(e, mode, kind, qs, 1 if (first and warm) else 0, clients)
        first = False
        if r.get("status") != "ok":
            return Run(f"{mode}:{kind}", 0.0, 0.0, 0.0, r.get("status", "error"), r.get("note", "")), lat
        t += r["queries"] / r["qps"]
        n += r["queries"]
        lat += r["latencies_ms"]
        correct = min(correct, r["correct"])
    return Run(f"{mode}:{kind}", n / t, float(statistics.quantiles(lat, n=100)[98]) if len(lat) > 1 else lat[0], correct), lat


def _cold(qs, docs):
    """The cold workload: every query on a new connection, no warm-up (the caller restarted the
    server without cache files), top-10 OR queries."""
    import psycopg

    from .engines.postgres import DSN
    from .run import correctness

    lat, ok = [], []
    t0 = time.perf_counter()
    for q in qs:
        s = time.perf_counter_ns()
        with psycopg.connect(DSN) as c:
            got = [r[0] for r in c.execute("SELECT id FROM docs_bb WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10", [" OR ".join(q["terms"])]).fetchall()]
        lat.append((time.perf_counter_ns() - s) / 1e6)
        ok.append(correctness("top10", q, got, docs))
    wall = time.perf_counter() - t0
    return Run("cold", len(qs) / wall, float(statistics.quantiles(lat, n=100)[98]) if len(lat) > 1 else lat[0], min(ok)), lat


_STEADY_ANSWERS: dict = {}


def _steady(qs, docs, cfg, min_s):
    """steady-insert: a table rebuilt from the first rows of clean, a writer inserting 50 rows/s of
    tokens no query has (`zzins<n>`) throughout, top-10 and count OR queries. Counts must equal the
    subset's, and every top-10 id must be in the subset's match set."""
    from .oracle import Oracle

    c = _con()
    c.execute("DROP TABLE IF EXISTS steady")
    c.execute(f"CREATE TABLE steady AS SELECT * FROM docs_bb WHERE id < {cfg['steady_rows']}")
    c.execute(f"CREATE INDEX steady_idx ON steady USING bitbm25 (body) WITH (tokenizer = 'whitespace'{_opts()})")
    c.execute("VACUUM ANALYZE steady")
    key = (cfg["steady_rows"], len(qs))
    if key not in _STEADY_ANSWERS:  # the same subset every run: its answers computed once
        o = Oracle(list(docs[: cfg["steady_rows"]]) if not isinstance(docs, list) else docs[: cfg["steady_rows"]])
        _STEADY_ANSWERS[key] = [{**q, "count": len(m), "acceptable": [int(i) for i in m]} for q in qs for m in [o.matches(q["terms"], "or")]]
        del o
    subset = _STEADY_ANSWERS[key]
    stop, n, failed = threading.Event(), [0], []

    def writer():
        try:
            w = _con()
            while not stop.is_set():
                t = time.perf_counter()
                w.execute("INSERT INTO steady SELECT 1000000000 + g, 'zzins' || g FROM generate_series(%s::bigint, %s::bigint) g", [n[0], n[0] + 49])
                n[0] += 50
                stop.wait(max(0.0, 1.0 - (time.perf_counter() - t)))
            w.close()
        except Exception as e:  # the run would measure without inserts: it stops the gate
            failed.append(repr(e))

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    try:
        e = _bb("steady", "steady_idx")
        out = {m: _timed(e, m, "or", subset, 1, min_s) for m in ("top10", "count")}
        e.close()
    finally:
        stop.set()
        th.join()
    c.close()
    if failed or n[0] == 0:
        raise GateStop(f"fail: incorrect: steady-insert's writer inserted {n[0]} rows: {failed}")
    return out, n[0]


def _size_build(side: str, cfg, post_foundation: bool | None = None) -> tuple[int, float]:
    """The size check, as today's configuration: one field, a post-foundation side (by default the
    candidate) without positions (the baseline has no positions option); index plus cache bytes,
    and the build's seconds."""
    if post_foundation is None:
        post_foundation = side == "candidate"
    c = _con()
    c.execute("DROP TABLE IF EXISTS sizecheck")
    c.execute(f"CREATE TABLE sizecheck AS SELECT * FROM docs_bb WHERE id < {cfg['size_rows']}")
    opts = "tokenizer = 'whitespace', positions = false" if post_foundation else "tokenizer = 'whitespace'"
    t0 = time.perf_counter()
    c.execute(f"CREATE INDEX sizecheck_idx ON sizecheck USING bitbm25 (body) WITH ({opts})")
    took = time.perf_counter() - t0
    size = c.execute("SELECT pg_relation_size('sizecheck_idx') + bitbm25.cache_bytes('sizecheck_idx'::regclass)").fetchone()[0]
    c.execute("DROP TABLE sizecheck")
    c.close()
    return size, took


def _measured(side: str, qs, min_s) -> dict:
    """R4's and the feature workloads' qps on this side (reported, not judged)."""
    out = {}
    ors = [q for q in qs if q["kind"] == "or"]

    def bb_sql(name, sql_top):
        from .run import run_workload

        class E:
            def __init__(self):
                self.e = _bb("docs_bb", "docs_bb_idx")

            def top10(self, kind, terms):
                return [r[0] for r in self.e.con.execute(sql_top, [" OR ".join(terms)]).fetchall()]

            count = top10

        e = E()
        t, n = 0.0, 0
        while t < min_s or n == 0:
            r = run_workload(e, "top10", "or", ors, 0 if n else 1, 1)
            if r.get("status") != "ok":
                out[name] = {"status": r.get("status"), "note": r.get("note", "")}
                return
            t += r["queries"] / r["qps"]
            n += r["queries"]
        out[name] = {"qps": n / t}
        e.e.close()

    top = "ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
    if side == "candidate":
        bb_sql("two-field:order", f"SELECT id FROM two_field WHERE body ==> %s {top}")
        bb_sql("two-field:other", f"SELECT id FROM two_field WHERE title ==> %s {top}")
        bb_sql("sparse", f"SELECT id FROM sparse_t WHERE sparse ==> %s {top}")
        bb_sql("filter-top10", f"SELECT id FROM feat_bb WHERE body ==> %s AND n BETWEEN 100 AND 500 {top}")
        bb_sql("sort-col", "SELECT id FROM feat_bb WHERE body ==> %s ORDER BY n, id LIMIT 10")
        bb_sql("agg-group", "SELECT cat FROM (SELECT cat, count(*), sum(n) FROM feat_bb WHERE body ==> %s GROUP BY cat) x")
        pdb_top = "ORDER BY pdb.score(id) DESC LIMIT 10"
        bb_sql("pg_search:filter-top10", f"SELECT id FROM feat_pdb WHERE body ||| %s AND n BETWEEN 100 AND 500 {pdb_top}")
        bb_sql("pg_search:sort-col", "SELECT id FROM feat_pdb WHERE body ||| %s ORDER BY n, id LIMIT 10")
        bb_sql("pg_search:agg-group", "SELECT cat FROM (SELECT cat, count(*), sum(n) FROM feat_pdb WHERE body ||| %s GROUP BY cat) x")
    else:
        bb_sql("two-field:order", f"SELECT id FROM docs_bb WHERE body ==> %s {top}")
        bb_sql("two-field:other", f"SELECT id FROM titles_bb WHERE body ==> %s {top}")
        bb_sql("sparse", f"SELECT id FROM sparse_bb WHERE body ==> %s {top}")
    return out


def gate(args):
    """Pairs alternating sides, judged per workload; adds pairs while straddling, up to --max-pairs.
    The container stops however the gate ends."""
    try:
        _gate(args)
    finally:
        _compose("down")


def _gate(args):
    from . import corpus

    cfg = {"churn": 0.1, "steady_rows": args.steady_rows, "size_rows": args.size_rows}
    sides = {"baseline": args.baseline, "candidate": args.candidate}
    for side, ref in sides.items():
        _image(side, _worktree(args.engine_repo, ref))
    for side in sides:
        _compose("down")
        subprocess.run(["docker", "volume", "rm", "-f", f"bench-gate-{side}"], capture_output=True)
    docs = corpus.load(args.dataset)
    qs = [json.loads(line) for line in open(corpus.DATA / args.dataset / "queries.jsonl")]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    from .run import RESULTS

    RESULTS.mkdir(exist_ok=True)
    jsonl = open(RESULTS / f"gate-{stamp}.jsonl", "w")
    judged = [(t, c, w, p) for t in ("clean", "churned") for c in args.clients for w in JUDGED for p in PREPARE]
    names = [f"{t}:{w}:c{c}:{p}" for t, c, w, p in judged] + ["cold:restart", "steady:top10", "steady:count"]
    res = {side: {n: [] for n in names + ["cold:rm"]} for side in sides}
    sizes = {side: [] for side in sides}
    measured, facts, inserted, machines = {}, {}, {}, []
    CANDIDATE_OPTS["value"] = args.candidate_opts
    machine, pair, grew = None, 0, False
    while True:
        grew = False  # this pair's: past SWAP_GROWTH_MB in a run, the gate doesn't extend
        for side in pair_order(pair):
            SIDE["value"] = side
            guard(f"pair {pair} {side}")
            for attempt in range(4):
                if attempt == 3:
                    raise GateStop("inconclusive: machine: memory pressure is critical")
                _up(side)
                if args.skip_machine_check:
                    break
                # memory pressure level 4 refuses a run; swap growth (compared with the last accepted
                # run) only stops the gate from extending past --pairs
                ok, state = machine_ok(machine)
                if state[2] != "4":
                    grew = grew or not ok
                    machine = state
                    break
                time.sleep(60)
            machines.append({"pair": pair, "side": side, "swap_used_mb": machine and machine[0], "vm_swap_kb": machine and machine[1], "pressure": machine and machine[2], "grew": grew})
            if pair == 0:
                guard("setup")
                facts[side] = _setup(side, docs, cfg)
                guard("measured")
                measured[side] = _measured(side, qs, args.min_seconds)
                jsonl.write(json.dumps({"pair": pair, "side": side, "measured": measured[side]}) + "\n")
                if not args.skip_machine_check:
                    # the setup's one-time load (the corpus, a side's tables) is no run's growth: the
                    # next run is compared with the machine as this side's timed runs found it
                    machine = machine_ok(None)[1]
            guard("size")
            sizes[side].append(_size_build(side, cfg))
            jsonl.write(json.dumps({"pair": pair, "side": side, "size_bytes": sizes[side][-1][0], "build_s": sizes[side][-1][1]}) + "\n")
            jsonl.flush()
            for (table, clients, w, p), name in zip(judged, names):
                guard(name)
                mode, kind = w.split(":")
                e = _bb("docs_bb", "docs_bb_idx") if table == "clean" else _bb("docs_churn", "docs_churn_idx")
                e.prepare_threshold = PREPARE[p]
                run, lat = _timed(e, mode, kind, [q for q in qs if q["kind"] == kind], clients, args.min_seconds)
                e.close()
                run.workload = name
                check_run(run)
                res[side][name].append(run)
                jsonl.write(json.dumps({"pair": pair, "side": side, **dataclasses.asdict(run), "latencies_ms": lat}) + "\n")
            guard("steady")
            steady, inserted[side] = _steady([q for q in qs if q["kind"] == "or"], docs, cfg, args.min_seconds)
            for m, (run, lat) in steady.items():
                run.workload = f"steady:{m}"
                check_run(run)
                res[side][f"steady:{m}"].append(run)
                jsonl.write(json.dumps({"pair": pair, "side": side, **dataclasses.asdict(run), "latencies_ms": lat}) + "\n")
            # judged: a restart that finds the cache; measured only: the cache removed first
            for name, remove in (("cold:restart", False), ("cold:rm", True)):
                guard(name)
                _restart_cold(side, remove)
                run, lat = _cold([q for q in qs if q["kind"] == "or"], docs)
                run.workload = name
                check_run(run)
                res[side][name].append(run)
                jsonl.write(json.dumps({"pair": pair, "side": side, **dataclasses.asdict(run), "latencies_ms": lat}) + "\n")
            jsonl.flush()
        pair += 1
        if pair < args.pairs:
            continue
        verdicts = {n: paired_verdict(res["baseline"][n], res["candidate"][n], args.max_pairs) for n in names}
        if all(v.verdict != "more" for v in verdicts.values()) or pair >= args.max_pairs or grew:
            break
    # no pair follows: a straddle is inconclusive
    verdicts = {n: paired_verdict(res["baseline"][n], res["candidate"][n], pair) for n in names}
    _compose("down")
    size = size_build_verdict(
        statistics.mean(s for s, _ in sizes["baseline"]), statistics.mean(s for s, _ in sizes["candidate"]),
        [b for _, b in sizes["baseline"]], [b for _, b in sizes["candidate"]],
    )
    lines = [
        f"# Gate {args.baseline} → {args.candidate} on {args.dataset} ({len(docs):,} docs), {pair} pairs",
        "",
        f"steady rows {cfg['steady_rows']:,}; size-check rows {cfg['size_rows']:,}; clients {args.clients}; at least {args.min_seconds}s a run",
        "",
        "| workload | qps ratio | 95% CI | p99 ratio | p99 CI | verdict |",
        "|---|---|---|---|---|---|",
    ]
    for n, v in verdicts.items():
        lines.append(f"| {n} | {v.mean:.3f} | [{v.ci[0]:.3f}, {v.ci[1]:.3f}] | {v.p99_mean:.3f} | [{v.p99_ci[0]:.3f}, {v.p99_ci[1]:.3f}] | {v.verdict} |")
    build_ratio = statistics.mean(c / b for (_, b), (_, c) in zip(sizes["baseline"], sizes["candidate"]))
    lines += ["", f"size and build: {size} (bytes {sizes['baseline'][0][0]:,} → {sizes['candidate'][0][0]:,}; build s {[round(b, 2) for _, b in sizes['baseline']]} → {[round(c, 2) for _, c in sizes['candidate']]}, paired mean ratio {build_ratio:.3f})", ""]
    # the first plan after a flush builds that segment's cache file: steady's and cold's slowest
    # queries, reported apart from the verdicts
    for n in ("steady:top10", "steady:count", "cold:restart", "cold:rm"):
        for side in sides:
            lines.append(f"{n} {side}: p99 {statistics.mean(r.p99_ms for r in res[side][n]):.1f} ms over {len(res[side][n])} runs")
    rm = paired_verdict(res["baseline"]["cold:rm"], res["candidate"]["cold:rm"], args.max_pairs)
    lines.append(f"cold:rm (measured, not judged): qps ratio {rm.mean:.3f} [{rm.ci[0]:.3f}, {rm.ci[1]:.3f}], p99 ratio {rm.p99_mean:.3f} [{rm.p99_ci[0]:.3f}, {rm.p99_ci[1]:.3f}]")
    lines.append("")
    lines += ["| measured | candidate qps | baseline qps | ratio |", "|---|---|---|---|"]
    for n in MEASURED:
        c, b = measured.get("candidate", {}).get(n, {}), measured.get("baseline", {}).get(n, {}) or measured.get("candidate", {}).get(f"pg_search:{n}", {})
        if "qps" in c and "qps" in b:
            lines.append(f"| {n} | {c['qps']:.1f} | {b['qps']:.1f} | {c['qps'] / b['qps']:.3f} |")
        else:
            lines.append(f"| {n} | {c} | {b} | - |")
    lines += ["", f"steady inserts: {inserted}", f"setup: {facts}", f"candidate index options: '{args.candidate_opts}'", f"machine per run: {machines}"]
    out = RESULTS / f"gate-{stamp}.md"
    out.write_text("\n".join(lines) + "\n")
    print(out.read_text())
    failed = [n for n, v in verdicts.items() if v.verdict in ("fail", "inconclusive")]
    if failed or size == "fail":
        raise GateStop(f"verdicts: {', '.join(failed)}{' size/build' if size == 'fail' else ''}")
