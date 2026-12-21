"""The per-task release check's verdicts (bitbm25 write-path plan, Task 10 Step 4): HEAD against a
baseline on release builds, path by path, judged by R28's procedure.

    uv run python -m bench.pertask plan  --group insert --stage aa|n1|n2|twin --campaign C [--smoke]
    uv run python -m bench.pertask judge --campaign C [--group G | --core | --all] [--dir DIR] [--dry-run]

`PATHS` is the only list of what Step 4 covers: one row per ledger line (case, split, statistic,
baseline side `t9` or `base`, the row it is judged as). A path with no records is missing, never
skipped. Each path runs its own tuple (`TUPLE`, by its baseline side: a merge-off path K0 on both
sides, a merge-on path HEAD's merge-on tuple, which writepath.sh runs on W0 as `off,r,off,t`), and a
record of any other tuple is refused (finding 14: HEAD's merge-off record on a merge-on path would
compare merge off with merge off and pass). `plan` prints the writepath.sh calls of one stage in R28's order (head, base, base, head,
head, base, ...), `judge` reads the records (`labels` set by `plan`'s calls), checks each run's
evidence, forms each path's per-run statistic, calls `tuples.calibrate` on the A/A set and
`tuples.decide` on HEAD's pairs, and prints the ledger table. A path whose evidence a release build can't read alone (`Path.twin`:
the free list, `releasepaths.TWINS`; the reader writers' publication waits, rr_on_empty's writer_flush) also needs its measure twin,
the same case and schedule run once on HEAD's measure build (`plan --stage twin`), whose record must pass its command's `check_twin`
(the free runs agreeing with index_info's; each measured writer's own publication_waits positive): without it the path is missing
(finding 17, Codex M3). HEAD's release record reads the free runs itself, from index_info's metapage.free_runs (fix 1), and its
contract judges them.

Exit status: 0 every line passes with no cost; 1 any `fail`, `ineligible`, `cost`, `invalid`,
`refused` or missing line; 10 only `needs n2` lines are outstanding (run the n2 stage and judge
again).
"""

import argparse
import dataclasses
import glob
import json
import os
import sys
from dataclasses import dataclass

from . import readerpaths, releasepaths, tuples

LOGS = "/Volumes/ExternalData/exp/gate-wp/logs.noindex"  # a *.noindex folder: Spotlight imported the records while runs were timed (U9)
HEAD_BINARY = "head@T11"
BASE_BINARY = {"t9": "t9", "base": "w0"}
# Each path's tuple (a,r,m,t), by its baseline side. Merge-off paths: K0 on HEAD and t9 alike (ledger line 628). Merge-on paths: the merge-on
# tuple nearest K0 (every merge-on tuple of tuples.ORDER has reuse on: K0R with merge on), which writepath.sh runs on W0 as off,on,off,4.
TUPLE = {"t9": "off,off,off,4", "base": "off,on,on,4"}
SAMPLE_QUANTILE = {"p50": 50, "p99": 99, "p999": 99.9}


@dataclass(frozen=True)
class Path:
    key: str  # the ledger's path column: case/split
    command: str  # the writepath.sh command that produces its records
    case: str | None  # --case (release_paths, reader_release)
    split: str  # the observations' split in the record
    stat: str  # p50 | p99 | p999
    side: str  # the baseline: t9 (merge off) or base (W0, merge on)
    judged_as: str  # "n/c" (L = 1, so L' = 1 + tau) or the tuples.ROWS row a merge-on path is judged as
    evidence: str  # what the plan's table says shows the path ran
    core: bool = False  # a decision that must run during Task 10 (merge off, the paths most users hit)
    gname: str = ""  # the run group where the case alone doesn't name it (the reader cases run merge off against t9 and merge on against W0)
    matched: bool = False  # HEAD's class is judged against the baseline's statements at the same ordinals (merge on: finding 18)

    @property
    def group(self) -> str:
        return self.gname or self.case or self.command

    @property
    def tuple_(self) -> str:
        """HEAD's tuple (and t9's, which runs the same)."""
        return TUPLE[self.side]

    @property
    def base_tuple(self) -> str:
        """The baseline's tuple: t9 runs HEAD's; W0 runs it without its switches (writepath.sh's base mapping)."""
        if self.side == "t9":
            return self.tuple_
        _, r, _, t = self.tuple_.split(",")
        return f"off,{r},off,{t}"

    @property
    def cls(self) -> str:
        return {"p50": "F", "p99": "G", "p999": "G"}[self.stat]

    @property
    def twin(self) -> bool:
        """Whether the path needs a measure twin: its free list (releasepaths.TWINS), or its writers' publication waits, which a release
        build counts only together with their other structure-lock waits (Codex M3)."""
        if self.command == "release_paths":
            return self.case in releasepaths.TWINS
        return self.command == "reader_release" and self.split == "writer_flush"


def _p(case, split, stat, evidence, side="t9", judged="n/c", core=False, command=None, matched=False, gname=""):
    cmd = command or "release_paths"
    key = f"{gname}/{split}" if gname else f"{case}/{split}" if cmd == "release_paths" else f"{cmd}/{split}"
    return Path(key, cmd, case if cmd in ("release_paths", "reader_release") else None, split, stat, side, judged, evidence, core, gname, matched)


def _readers() -> tuple[Path, ...]:
    """The reader paths: merge off against t9 (flushes claim), merge on against W0 (merges claim and publish; the writers' flushing statements
    under ordinary contention are the empty case's `writer_flush` p99)."""
    out = []
    for case in readerpaths.CASES:
        shown = {"empty": "each writer's flushes counted, the file grew", "fragmented": "each writer's flushes counted, free runs used (the file stayed flat)",
                 "pressure": "client backends evicted and wrote buffers (pg_stat_io), shared_buffers 16MB"}[case]
        for stat in ("p50", "p999"):
            out.append(_p(case, "query", stat, shown, command="reader_release", gname=f"rr_{case}"))
    for case in ("empty", "pressure"):
        shown = "each writer merged (merges delta > 0), generation advanced past the flushes, the segment count rose by less than them"
        out.append(_p(case, "query", "p50", shown, side="base", command="reader_release", gname=f"rr_on_{case}"))
        out.append(_p(case, "query", "p999", shown, side="base", command="reader_release", gname=f"rr_on_{case}", judged="reader_release_p999_w0"))
    out.append(_p("empty", "writer_flush", "p99", shown + "; each such writer waited to publish (measure_waits publication_waits on the measure twin)",
                  side="base", command="reader_release", gname="rr_on_empty"))
    return tuple(out)


PATHS: tuple[Path, ...] = (
    _p("insert", "tail", "p50", "the file didn't grow", core=True),
    _p("insert", "tail", "p99", "the file didn't grow", core=True),
    _p("insert", "new_page", "p50", "the file grew by one page", core=True),
    _p("insert", "new_page", "p99", "the file grew by one page", core=True),
    _p("flush_small", "flush", "p50", "one segment of 1-8 pages per flush", core=True),
    _p("flush_small", "flush", "p99", "one segment of 1-8 pages per flush", core=True),
    _p("flush_large", "flush", "p50", "one segment of over 64 pages per flush", core=True),
    _p("flush_large", "flush", "p99", "one segment of over 64 pages per flush", core=True),
    _p("pending_flush_overflow", "flush", "p50", "pending.bytes over 1,000 pages before, rows 0 after, one segment", core=True),
    _p("vacuum_noop", "vacuum", "p50", "segments, exclusions, claims and pending list unchanged", core=True),
    _p("bulk_delete_warm", "vacuum", "p50", "segments.excluded rose by the deleted rows, no rewrite", core=True),
    _p("bulk_delete_cold", "vacuum", "p50", "the same, cache files removed, pending list of 1,000 rows flushed"),
    _p("flush_fragmented", "flush", "p50", "live segments kept apart; each flush reused free pages; free_runs >= 1,100 (index_info on head; the measure twin agreeing)"),
    _p("flush_fragmented", "flush", "p99", "live segments kept apart; each flush reused free pages; free_runs >= 1,100 (index_info on head; the measure twin agreeing)"),
    _p("flush_concurrent", "flush", "p50", "each session's own flushes counted; they sum to the segments gained"),
    _p("flush_concurrent", "flush", "p99", "each session's own flushes counted; they sum to the segments gained"),
    _p("fragmented_in_flight", "flush", "p50", "8 abandoned claims before timing, flushes reused free pages; free_runs >= 1,400 (index_info on head; the measure twin agreeing)"),
    _p("fragmented_in_flight", "flush", "p99", "8 abandoned claims before timing, flushes reused free pages; free_runs >= 1,400 (index_info on head; the measure twin agreeing)"),
    _p("fragmented_in_flight", "query", "p50", "the same"),
    _p("fragmented_in_flight", "query", "p999", "the same"),
    _p("merge_on", "merged", "p50", "per statement: one merge, generation +2, the segment count not up", side="base", matched=True),
    _p("merge_on", "merged", "p99", "per statement: one merge, generation +2, the segment count not up", side="base", judged="outcome_p99", matched=True),
    _p("merge_on", "not_merged", "p50", "per statement: one no_run, generation +1, segments +1", side="base", matched=True),
    _p("merge_on", "not_merged", "p99", "per statement: one no_run, generation +1, segments +1", side="base", judged="outcome_p99", matched=True),
    _p("recovered_repair", "first_insert", "p50", "file shorter than before the truncation when the server returned, back to it after; the INSERT flushed once"),
    _p("recovered_repair", "first_query", "p50", "the cold start of a new backend after the repair (apart from the repair)"),
    _p("cold_race", "query", "p99", "VACUUM merged the two cold segments into one; VACUUM and a query built one cache file at once (two temporary names in one listing)"),
    _p("vacuum_merge", "vacuum", "p50", "segments.count fell, generation advanced"),
    _p("vacuum_recycle", "vacuum", "p50", "segments and claims kept, a control flush before it grew by its pages, the flush after it reused pages; free runs rose (index_info on head; the measure twin agreeing)"),
    _p("vacuum_reclaim", "vacuum", "p50", "8 abandoned claims before, metapage.claims 0 after"),
    _p("aftermath", "flush", "p50", "100 cancelled flushes, claims > 0 before the VACUUM and 0 after"),
    _p("aftermath", "flush", "p99", "100 cancelled flushes, claims > 0 before the VACUUM and 0 after"),
    _p("aftermath", "query", "p999", "the same"),
    _p("aftermath", "vacuum", "p50", "the same"),
    _p("static", "warm", "p50", "none needed", command="static", core=True),
    _p("static", "warm", "p99", "none needed", command="static", core=True),
    _p("static", "fresh", "p50", "none needed", command="static", core=True),
    _p("static", "fresh", "p99", "none needed", command="static", core=True),
)
PATHS = PATHS + _readers()
BY_KEY = {(p.key, p.stat): p for p in PATHS}
assert len(BY_KEY) == len(PATHS)
GROUPS = sorted({p.group for p in PATHS})


def row_for(path: Path) -> tuples.Row:
    """The row a path is judged as: a merge-on path's Task 11 row (class and L from `tuples.ROWS`), else
    an n/c row of the statistic's class (p50 F, p99 and p999 G)."""
    if path.judged_as != "n/c":
        return tuples.ROW[path.judged_as]
    return tuples._r(f"pertask:{path.key}:{path.stat}", path.cls, True, "limit", None, tuples._always, "statement", path.stat, "w0")


def stages_for(group: str) -> tuple[int, int]:
    rows = [row_for(p) for p in PATHS if p.group == group]
    return max(tuples.stages(r)[0] for r in rows), max(tuples.stages(r)[1] for r in rows)


# ---- R28's order and the plan ----


def roles(pair: int) -> tuple[str, str]:
    """Pair k (from 1) runs head then base when k is odd, base then head when even: head, base, base, head, head, ..."""
    return ("head", "base") if pair % 2 else ("base", "head")


def plan(group: str, stage: str, campaign: str, smoke: bool = False, head_gate: str = "T11", head_side: str = "head") -> list[dict]:
    """The runs of a stage, in order: `aa` (n1 pairs of the baseline against itself), `n1` (HEAD's n1 pairs), `n2`
    (pairs n1 + 1 .. n2), `twin` (a group whose case has a measure twin: the same case and schedule once on HEAD's measure
    build; none otherwise). Every run names the group's own tuple (writepath.sh maps it for W0)."""
    paths = [p for p in PATHS if p.group == group]
    tuple_ = paths[0].tuple_
    if stage == "twin":
        if not any(p.twin for p in paths):
            return []
        label = f"pt={campaign},group={group},set=twin,pair=1,role=head"
        args = ["--build", "measure", "--gate", head_gate, "--tuple", tuple_, "--case", paths[0].case] + (["--smoke"] if smoke else [])
        return [{"command": paths[0].command, "name": f"pt-{campaign}-{group}-twin-1-head", "side": "head", "args": args + ["--", "--label", label]}]
    n1, n2 = stages_for(group)
    pairs = range(1, n1 + 1) if stage in ("aa", "n1") else range(n1 + 1, n2 + 1)
    out = []
    for k in pairs:
        for role in roles(k):
            side = paths[0].side if (role == "base" or stage == "aa") else head_side
            name = f"pt-{campaign}-{group}-{'aa' if stage == 'aa' else 'head'}-{k}-{role}"
            args = ["--build", "release", "--gate", head_gate, "--tuple", tuple_]
            if paths[0].case:
                args += ["--case", paths[0].case]
            if smoke:
                args.append("--smoke")
            label = f"pt={campaign},group={group},set={'aa' if stage == 'aa' else 'head'},pair={k},role={role}"
            out.append({"command": paths[0].command, "name": name, "side": side, "args": args + ["--", "--label", label]})
    return out


# ---- records ----


def load(directory: str, campaign: str, group: str) -> list[dict]:
    recs = []
    for f in sorted(glob.glob(os.path.join(directory, "writepath-*.json"))):
        try:
            with open(f) as fh:
                r = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        lab = r.get("labels") or {}
        if lab.get("pt") == campaign and lab.get("group") == group:
            r["_file"] = os.path.basename(f)
            recs.append(r)
    return recs


def observations(rec: dict, path: Path) -> list[float]:
    if path.matched and path.split not in rec["splits"]:  # the baseline's (or an A/A run's) flushing statements, every one
        return list(rec["splits"]["flush"])
    if path.command == "static":
        side = rec.get(path.split)
        return list((side or {}).get("samples_us") or [])
    return list(rec["splits"].get(path.split) or [])


def run_problems(rec: dict, path: Path, dry: bool) -> list[str]:
    """Why a run can't be read for `path`: the record's own invalid condition, the path's contract over its evidence, a
    smoke record at the gate, and too few observations (never a pass)."""
    out = []
    if rec.get("smoke") and not dry:
        out.append("a smoke record (sizes aren't the gate's)")
    if rec.get("invalid"):
        out.append(f"run invalid: {rec['invalid']}")
    if path.command == "release_paths":
        out += [f"contract: {x}" for x in releasepaths.check(rec)]
    elif path.command == "reader_release":
        out += [f"contract: {x}" for x in readerpaths.check(rec)]
    elif path.command == "static" and rec.get("flushes") != 0:
        out.append(f"static: {rec.get('flushes')} flushes in a no-flush list")
    n, need = len(observations(rec, path)), releasepaths.MIN_OBS[path.stat]
    if dry and rec.get("smoke"):
        need = min(need, (rec.get("need") or {}).get(path.split, 5))
    if n < need:
        out.append(f"undersized: {n} observations, {path.stat} needs {need}")
    return out


def statistic(xs: list[float], stat: str) -> float:
    import numpy as np

    return float(np.percentile(xs, SAMPLE_QUANTILE[stat]))


# ---- the ledger ----


@dataclass
class Line:
    path: str
    stat: str
    n: int | None = None
    m: float | None = None
    U: float | None = None
    Lo: float | None = None
    verdict: str = "missing"
    cost: str = "missing"
    noise: float | None = None
    judged_as: str = ""
    note: str = ""


def _order_problem(recs: list[dict]) -> str | None:
    """The records' start times must follow R28's order: pair k's runs, head then base for odd k, base then head for even."""
    ordered = sorted(recs, key=lambda r: r["started"])
    want = [role for k in range(1, len(recs) // 2 + 1) for role in roles(k)]
    got = [r["labels"]["role"] for r in ordered]
    pairs = [int(r["labels"]["pair"]) for r in ordered]
    if len(recs) % 2 or got != want or pairs != [k for k in range(1, len(recs) // 2 + 1) for _ in (0, 1)]:
        return f"the runs' order {list(zip(pairs, got))[:6]}... is not R28's (head, base, base, head, ...)"
    return None


def _head_ordinals(head: list[dict], path: Path) -> list[list[int]] | None:
    """A matched path's comparison ordinals: HEAD's class positions in each HEAD pair, in pair order (None without them)."""
    got = sorted((int(r["labels"]["pair"]), r["evidence"]["positions"].get(path.split)) for r in head
                 if r["labels"]["role"] == "head" and (r.get("evidence") or {}).get("positions"))
    return [at for _, at in got] if got and all(at for _, at in got) else None


def _pairs(recs: list[dict], path: Path, dry: bool, head_binary: str, ordinals: list[list[int]] | None = None):
    """((base, head) values per pair, problem): one record per (pair, role), the right binaries and the same build. A matched
    path's A/A pairs read both runs at `ordinals` (HEAD pair k's, cycled), the statements its comparison reads (finding 15)."""
    by = {}
    for r in recs:
        key = (int(r["labels"]["pair"]), r["labels"]["role"])
        if key in by:
            return None, f"two records for pair {key[0]} {key[1]}: rerun the whole set under a new campaign"
        by[key] = r
    n = max((k for k, _ in by), default=0)
    if any((k, role) not in by for k in range(1, n + 1) for role in ("base", "head")):
        return None, "a pair is missing a run"
    if (bad := _order_problem(recs)) is not None:
        return None, f"refused: {bad}"
    commits = {role: {r.get("commit") for (_, ro), r in by.items() if ro == role} for role in ("base", "head")}
    if any(len(v) > 1 for v in commits.values()):
        return None, f"records of more than one build: {commits}"
    out = []
    for k in range(1, n + 1):
        b, h = by[(k, "base")], by[(k, "head")]
        for r, role in ((h, "head"), (b, "base")):
            is_head = role == "head" and recs[0]["labels"]["set"] != "aa"
            want = head_binary if is_head else BASE_BINARY[path.side]
            if r["binary"] != want:
                return None, f"pair {k} {role} ran on {r['binary']}, not {want}"
            want = path.tuple_ if is_head else path.base_tuple
            if r["tuple"] != want:
                why = f"pair {k} {role} ran {r['tuple']}, not {want}, the tuple of {path.key}"
                if is_head:  # HEAD's record of another tuple measured another path (a merge-on path with merge off compares merge off with merge off)
                    return None, f"refused: {why}" + (", which runs merge on" if path.side == "base" else "")
                return None, why + (" without HEAD's switches" if path.side == "base" else "")
            if bad := run_problems(r, path, dry):
                return None, f"pair {k} {role}: {bad[0]}"
        if path.matched and recs[0]["labels"]["set"] == "aa":
            at = ordinals[(k - 1) % len(ordinals)]
            if max(at) > min(len(b["splits"]["flush"]), len(h["splits"]["flush"])):
                return None, f"pair {k}: an A/A run has fewer flushing statements than HEAD's class reaches (ordinal {max(at)})"
            out.append(tuple(statistic([r["splits"]["flush"][i - 1] for i in at], path.stat) for r in (b, h)))
            continue
        if path.matched:  # HEAD's class against the baseline's statements at its ordinals
            at = h["evidence"]["positions"][path.split]
            if not at or max(at) > len(b["splits"]["flush"]):
                return None, f"pair {k}: the baseline has {len(b['splits']['flush'])} flushing statements, HEAD's class reaches ordinal {max(at or [0])}"
            out.append((statistic([b["splits"]["flush"][i - 1] for i in at], path.stat), statistic(observations(h, path), path.stat)))
            continue
        out.append((statistic(observations(b, path), path.stat), statistic(observations(h, path), path.stat)))
    return out, None


def twin_binary(head_binary: str) -> str:
    return head_binary.replace("head@", "head-m@", 1)


def _twin_problem(path: Path, twin: list[dict], head: list[dict], head_binary: str) -> str | None:
    """Why a path's measure twin can't stand for the evidence its release record lacks (finding 17): no record, another binary,
    tuple or schedule than HEAD's runs, an invalid run, or its twin check failing."""
    want = twin_binary(head_binary)
    if not twin:
        return f"no measure twin record (the same case and schedule on {want}: pertask plan --stage twin)"
    mine = [r for r in head if r["labels"]["role"] == "head"]
    for r in twin:
        if r["binary"] != want:
            return f"twin: ran on {r['binary']}, not {want}"
        if r["tuple"] != path.tuple_:
            return f"twin: ran {r['tuple']}, not {path.tuple_}"
        if any((h.get("params"), h.get("seed"), bool(h.get("smoke"))) != (r.get("params"), r.get("seed"), bool(r.get("smoke"))) for h in mine):
            return "twin: its schedule (params, seed, smoke) isn't HEAD's"
        if r.get("invalid"):
            return f"twin: run invalid: {r['invalid']}"
        if bad := {"release_paths": releasepaths.check_twin, "reader_release": readerpaths.check_twin}[path.command](r):
            return f"twin: {bad[0]}"
    return None


def judge_path(path: Path, aa: list[dict], head: list[dict], dry: bool = False, head_binary: str = HEAD_BINARY, twin: list[dict] | None = None) -> Line:
    line = _judge(path, aa, head, dry, head_binary)
    if path.twin and line.verdict not in ("invalid", "refused") and (bad := _twin_problem(path, twin or [], head, head_binary)):
        line.verdict = line.cost = "missing" if bad.startswith("no measure twin") else "invalid"
        line.note = "; ".join(x for x in (line.note, bad) if x)
    return line


def _judge(path: Path, aa: list[dict], head: list[dict], dry: bool, head_binary: str) -> Line:
    row = row_for(path)
    line = Line(path.key, path.stat, judged_as=path.judged_as)
    if not aa:
        line.note = "no A/A records"
        return line
    n1, _ = tuples.stages(row)
    ordinals = _head_ordinals(head, path) if path.matched else None
    if path.matched and ordinals is None:
        line.note = "a matched path's A/A reads HEAD's ordinals: no HEAD record with its class's positions"
        return line
    apairs, problem = _pairs(aa, path, dry, head_binary, ordinals)
    if problem:
        line.verdict = line.cost = "invalid"
        line.note = f"A/A: {problem}"
        return line
    if len(apairs) < n1:
        line.note = f"A/A set has {len(apairs)} pairs, {n1} needed"
        return line
    qs = [tuples.q(b, h, True) for b, h in apairs]  # every A/A pair run for the group (a matched path: at its comparison's ordinals)
    line.noise = max(abs(x - 1) for x in qs)
    calibrated = tuples.calibrate(row.cls, qs)
    if not head:
        line.note = "no HEAD records" + (f"; A/A noise {line.noise:.3f} is over tau {tuples.TAU[row.cls]}" if calibrated != "valid" else "")
        return line
    pairs, problem = _pairs(head, path, dry, head_binary)
    if problem:
        line.verdict = line.cost = "refused" if problem.startswith("refused") else "invalid"
        line.note = problem
        return line
    if len(pairs) < n1:
        line.note = f"{len(pairs)} pairs, {n1} needed"
        return line
    d = tuples.decide(row, pairs, calibrated)
    line.n, line.m, line.U, line.Lo, line.verdict, line.cost = d.n, d.m, d.U, d.Lo, d.verdict, d.cost
    if calibrated != "valid":
        line.note = f"A/A noise {line.noise:.3f} over tau {tuples.TAU[row.cls]}"
    return line


def judge(directory: str, campaign: str, paths: list[Path], dry: bool = False, head_binary: str = HEAD_BINARY) -> list[Line]:
    cache, lines = {}, []
    for p in paths:
        if p.group not in cache:
            recs = load(directory, campaign, p.group)
            cache[p.group] = tuple([r for r in recs if r["labels"]["set"] == s] for s in ("aa", "head", "twin"))
        aa, head, twin = cache[p.group]
        lines.append(judge_path(p, aa, head, dry, head_binary, twin))
    return lines


BAD_VERDICT = {"fail", "ineligible", "invalid", "refused", "missing"}


def exit_code(lines: list[Line]) -> int:
    if any(x.verdict in BAD_VERDICT or x.cost in ("cost", "invalid", "refused", "missing") for x in lines):
        return 1
    if any("needs n2" in (x.verdict, x.cost) for x in lines):
        return 10
    return 0


def table(lines: list[Line], dry: bool = False) -> str:
    f = lambda v: "-" if v is None else f"{v:.4f}"
    rows = [("path", "statistic", "n", "m", "U", "Lo", "verdict", "cost", "A/A noise", "judged as", "note")]
    rows += [(x.path, x.stat, "-" if x.n is None else str(x.n), f(x.m), f(x.U), f(x.Lo), x.verdict, x.cost, f(x.noise), x.judged_as, x.note) for x in lines]
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    out = ["  ".join(c.ljust(w[i]) for i, c in enumerate(r[:-1])) + ("  " + r[-1] if r[-1] else "") for r in rows]
    return ("DRY RUN: smoke records, sizes are not the gate's, no decision counts\n" if dry else "") + "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bench.pertask", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--group", required=True, choices=GROUPS)
    pl.add_argument("--stage", required=True, choices=("aa", "n1", "n2", "twin"))
    pl.add_argument("--campaign", required=True)
    pl.add_argument("--smoke", action="store_true")
    pl.add_argument("--gate", default="T11")
    pl.add_argument("--head-side", default="head", choices=("head", "t9"), help="t9: the baseline in HEAD's place (a dry run of the machinery)")
    j = sub.add_parser("judge")
    j.add_argument("--campaign", required=True)
    g = j.add_mutually_exclusive_group(required=True)
    g.add_argument("--group", choices=GROUPS)
    g.add_argument("--core", action="store_true", help="the seven merge-off paths that must run during Task 10")
    g.add_argument("--all", action="store_true")
    j.add_argument("--dir", default=LOGS)
    j.add_argument("--dry-run", action="store_true", help="read smoke records; the table says no decision counts")
    j.add_argument("--head-binary", default=HEAD_BINARY, help="the binary HEAD's records ran on (a dry run may use t9 for both)")
    j.add_argument("--json", help="also write the ledger here")
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        for r in plan(a.group, a.stage, a.campaign, a.smoke, a.gate, a.head_side):
            print("\t".join([r["command"], r["name"], r["side"], " ".join(r["args"])]))
        return 0
    paths = [p for p in PATHS if (a.all or (a.core and p.core) or p.group == a.group)]
    lines = judge(a.dir, a.campaign, paths, a.dry_run, a.head_binary)
    print(table(lines, a.dry_run))
    if a.json:
        with open(a.json, "w") as fh:
            json.dump([dataclasses.asdict(x) for x in lines], fh, indent=2)
    return exit_code(lines)


if __name__ == "__main__":
    sys.exit(main())
