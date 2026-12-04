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
    """A workload's steps in a run: the cold one restarts with the cache removed and never warms."""
    if workload == "cold":
        return ["restart", "timed"]
    return ["warmup", "timed"]


def _sh(cmd: str) -> str:
    return subprocess.run(shlex.split(cmd), check=True, capture_output=True, text=True).stdout


def machine_ok(prev, sh=_sh):
    """(ok, state): memory pressure normal, host swap and the Colima VM's swap not grown since the
    previous run."""
    level = sh("sysctl -n kern.memorystatus_vm_pressure_level").strip()
    used = float(re.search(r"used = ([\d.]+)M", sh("sysctl vm.swapusage")).group(1))
    mem = dict(re.findall(r"(\w+):\s+(\d+)", sh("colima ssh -- cat /proc/meminfo")))
    vm = int(mem["SwapTotal"]) - int(mem["SwapFree"])
    state = (used, vm)
    ok = level == "1" and (prev is None or (used <= prev[0] and vm <= prev[1]))
    return ok, state


# ---- orchestration ----


def _worktree(repo: str, ref: str) -> str:
    path = f"/Volumes/ExternalData/tmp-gate-{re.sub(r'[^A-Za-z0-9._-]', '_', ref)}"
    subprocess.run(["git", "-C", repo, "worktree", "add", "--detach", "--force", path, ref], check=True, capture_output=True)
    return path


def _image(side: str, ref: str, checkout: str) -> str:
    env = {"BITBM25_DIR": checkout, "BITBM25_REF": side}
    subprocess.run(["docker", "compose", "build", "paradedb"], check=True, env={**__import__("os").environ, **env})
    return env["BITBM25_REF"]


def _up(side: str):
    """One container at a time, each side on its own volume (the 16 GB machine never runs two)."""
    import os

    subprocess.run(["docker", "compose", "down"], check=True, capture_output=True)
    env = {**os.environ, "BITBM25_REF": side, "BENCH_VOLUME": f"bench-gate-{side}"}
    subprocess.run(["docker", "compose", "up", "-d", "--wait", "paradedb"], check=True, env=env)


def gate(args):
    """The gate's loop: pairs alternating sides, judged per workload; stops early on a fail, adds
    pairs while straddling, up to --max-pairs."""
    from . import corpus
    from .engines import get
    from .run import RESULTS, run_workload

    repo = args.engine_repo
    sides = {"baseline": args.baseline, "candidate": args.candidate}
    for side, ref in sides.items():
        _image(side, ref, _worktree(repo, ref))
    docs = corpus.load(args.dataset)
    qs = [json.loads(line) for line in open(corpus.DATA / args.dataset / "queries.jsonl")]
    results = {side: {w: [] for w in JUDGED} for side in sides}
    machine, verdicts, pair = None, {}, 0
    while True:
        for side in pair_order(pair):
            for attempt in range(4):
                if attempt == 3:
                    raise GateStop("inconclusive: machine")
                ok, machine = machine_ok(machine)
                if not ok:
                    continue
                _up(side)
                e = get("bitbm25-pg")
                if pair == 0:
                    e.build(docs, None)
                for w in JUDGED:
                    mode, kind = w.split(":")
                    subset = [q for q in qs if q["kind"] == kind]
                    r = run_workload(e, mode, kind, subset, warmup=1)
                    run = Run(w, r.get("qps", 0.0), r.get("p99_ms", 0.0), r.get("correct", 0.0), r["status"], r.get("note", ""))
                    check_run(run)
                    results[side][w].append(run)
                e.close()
                break
        pair += 1
        if pair < args.pairs:
            continue
        verdicts = {w: paired_verdict(results["baseline"][w], results["candidate"][w], args.max_pairs) for w in JUDGED}
        if all(v.verdict != "more" for v in verdicts.values()):
            break
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"gate-{stamp}.md"
    lines = ["| workload | qps ratio | 95% CI | p99 ratio | p99 CI | verdict |", "|---|---|---|---|---|---|"]
    for w, v in verdicts.items():
        lines.append(f"| {w} | {v.mean:.3f} | [{v.ci[0]:.3f}, {v.ci[1]:.3f}] | {v.p99_mean:.3f} | [{v.p99_ci[0]:.3f}, {v.p99_ci[1]:.3f}] | {v.verdict} |")
    out.write_text(f"# Gate {args.baseline} → {args.candidate} on {args.dataset}, {pair} pairs\n\n" + "\n".join(lines) + "\n")
    print(out.read_text())
