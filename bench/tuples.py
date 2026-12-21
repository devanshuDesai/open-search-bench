"""The write-path gates' verdicts and default selection (bitbm25 write-path plan, Task 5): R28's
row verdicts, R17's choice of a default and a searches column over the 18 tuples, the evidence set
both read, and the observer matrix (I18).

A tuple is (a, r, m, t) = (`pending_analyzed`, `bitbm25.enable_pending_reuse`, `merge_on_insert`,
`max_mutable_segment_size` in MB). Every number here is predeclared in the plan; nothing is derived
from a run. `writes.py`, `writepath.py` and the gate scripts read `ROWS`, `OBSERVERS` and `decide`.

Rulings made here (ledgered in progress.md):
- rows whose baseline is not unadjusted W0 (merge-on WAL against its control, peak size against the
  own after-VACUUM size, the reader heap against its own reference, the merge-lock wait against
  head's own at-merge p99, the safety ceilings with a budget added) decide eligibility only; their
  cost is classified by the matching row against W0 (R26, R27's direct W0 costs);
- a decision with fewer pairs than n1 (screening's single pair) can only fail; it never removes K0
  or K0r, whose screening members are ignored;
- a "needs n2" verdict or cost on a tuple the choice depends on is a NeedJudging, not a verdict.
"""

import dataclasses
import itertools
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from bench import analyzers

# ---- tuples (R17) ----


@dataclass(frozen=True)
class Tuple:
    analyzed: bool
    reuse: bool
    merge: bool
    threshold_mb: float


K0 = Tuple(False, False, False, 4.0)
K0R = Tuple(False, True, False, 4.0)
THRESHOLDS = (8.0, 4.0, 2.0, 1.0)
# switch sets (a, m, r) in priority order (R17); (on, off, off) and (off, off, off) only at 4 MB
SETS = [(True, True, True), (False, True, True), (True, False, True), (False, False, True), (True, False, False), (False, False, False)]
ORDER: list[Tuple] = [Tuple(a, r, m, t) for a, m, r in SETS for t in (THRESHOLDS if r else (4.0,))]
assert len(ORDER) == 18 and len(set(ORDER)) == 18 and ORDER.count(K0R) == 1 and ORDER[-1] == K0
ALL: list[Tuple] = [K0, K0R, Tuple(True, False, False, 4.0), Tuple(True, True, False, 4.0)] + [
    Tuple(a, True, m, t) for a in (False, True) for m in (False, True) for t in THRESHOLDS if not (not m and t == 4.0)]
assert set(ALL) == set(ORDER) and len(ALL) == 18


def switch_set(t: Tuple) -> tuple[bool, bool, bool]:
    return (t.analyzed, t.merge, t.reuse)


def name_of(t: Tuple) -> str:
    if t == K0:
        return "K0"
    if t == K0R:
        return "K0r"
    on = lambda b: "on" if b else "off"
    return f"({on(t.analyzed)}, {on(t.reuse)}, {on(t.merge)}, {t.threshold_mb:g})"


def threshold_bytes(t: Tuple) -> int:
    return int(t.threshold_mb * 1048576)


# options a neighbour may add (R17); the evidence keeps them apart from the tuple's own settings
NEIGHBOUR_OPTIONS = {"": {}, "target_segment_count = 128": {"target_segment_count": "128"}, "partition_by": {"partition_by": "grp"}}
OPTION_KEYS = {"target_segment_count", "partition_by"}


# the thresholds some rows' runs fix on both sides instead of the tuple's (writepath.py): the
# no-flush isolation's 64 MB (R28) and max_mutable_segment_size's minimum
NO_FLUSH = 64 << 20
MIN_THRESHOLD = 131_072
W0_THRESHOLD = 4 << 20  # W0's own max_mutable_segment_size: its side of the threshold policy (R27, writepath cmd_policy)


def settings_of(t: Tuple, options: str = "", threshold: int | None = None) -> frozenset[tuple[str, str]]:
    """The settings that read back for `t` (pg_settings and the index's effective reloptions);
    `threshold` replaces the tuple's where a row's runs fix it."""
    s = {("pending_analyzed", "true" if t.analyzed else "false"), ("bitbm25.enable_pending_reuse", "on" if t.reuse else "off"),
         ("merge_on_insert", "true" if t.merge else "false"), ("max_mutable_segment_size", str(threshold if threshold is not None else threshold_bytes(t)))}
    return frozenset(s | set(NEIGHBOUR_OPTIONS[options].items()))


# ---- rows (R28) ----

TAU: dict[str, float] = {"I": 0.005, "B": 0.01, "F": 0.02, "G": 0.03}
SAMPLES: dict[str, tuple[int, int]] = {"I": (5, 10), "F": (5, 10), "G": (4, 8)}
EPS = 1e-12  # float slack on every comparison against a limit


def _always(_t: Tuple) -> bool:
    return True


def _a_on(t: Tuple) -> bool:
    return t.analyzed


def _a_off(t: Tuple) -> bool:
    return not t.analyzed


def _m_on(t: Tuple) -> bool:
    return t.merge


def _m_off(t: Tuple) -> bool:
    return not t.merge


def _m_off_a_on(t: Tuple) -> bool:
    return t.analyzed and not t.merge


def _m_off_a_off(t: Tuple) -> bool:
    return not t.analyzed and not t.merge


def _m_on_a_on(t: Tuple) -> bool:
    return t.merge and t.analyzed


def _m_on_a_off(t: Tuple) -> bool:
    return t.merge and not t.analyzed


def _invalid(*extra: str, own_incompleteness: bool = False) -> Callable[[dict], str | None]:
    """A row's invalid-run condition over the run's context (`summary.observe` builds it from the
    records the commands emit): the checks every row has (an observer absent on the binary, sampler
    gaps, a skipped sample, over 10% invalid samples, and incomplete equal work in the run the row
    reads, R28), then
    `extra`'s by name, then the command's own check. `own_incompleteness`: the row's observation is
    the incompleteness itself (the incomplete and backlog rows), so an incomplete run is its event,
    not a reason to discard it."""
    checks = {
        "flush": lambda r: "a flush in a no-flush row" if r.get("flushes") else None,
        "standby": lambda r: f"standby: {r['standby_invalid']}" if r.get("standby_invalid") else None,
        "wal": lambda r: "the phase's WAL was recycled" if r.get("wal_not_retained") else None,
        "trace": lambda r: f"trace gaps: {r['trace_gaps']}" if r.get("trace_gaps") else
        (f"trace ambiguous (rerun): {r['trace_ambiguous']}" if r.get("trace_ambiguous") else None),
        "zero_passes": lambda r: "a count statement with 0 passes" if r.get("zero_passes") else None,
        "list": lambda r: f"the list missed its target: {r['list_invalid']}" if r.get("list_invalid") else None,
    }
    chosen = [checks[e] for e in extra]

    def invalid(run: dict) -> str | None:
        if run.get("observers_absent"):
            return f"observer absent on this binary: {', '.join(run['observers_absent'])}"
        if run.get("sampler_gaps"):
            return f"sampler gaps: {run['sampler_gaps']}"
        if run.get("samples_skipped"):
            return f"sampler fell behind: {run['samples_skipped']} skipped"
        if (run.get("invalid_samples") or 0) > 0.10:
            return "over 10% of samples invalid"
        if run.get("incomplete") and not own_incompleteness:
            return "incomplete equal work"
        for c in chosen:
            if (why := c(run)) is not None:
                return why
        if run.get("record_invalid"):
            return str(run["record_invalid"])
        return None

    return invalid


@dataclass(frozen=True)
class Row:
    name: str
    cls: str  # I, B, F, G, C (R28)
    lower_is_better: bool
    kind: str  # "limit" | "rate" | "zero" | "cost" | "ceiling" (events / exposure over identified runs against an absolute limit)
    limit: float | None  # the spec's L; None = n/c (L = 1)
    applies: Callable[[Tuple], bool]
    exposure: str
    statistic: str
    baseline: str  # "w0" | "w0-same" | "control" | "self"
    invalid: Callable[[dict], str | None]
    build: str = "release"  # the digest the row's members are read under: "release" (W0) or "measure" (W0m)
    cases: tuple[str, ...] = ("",)  # one member per case: an analyzer, a reader class, a path count ...
    fsyncs: tuple[bool, ...] = (False,)
    samples: tuple[int, int] | None = None  # n1 -> n2 where the class follows its run (B, C)
    classify_cost: bool = True  # False: eligibility only, the cost read from a row against W0
    threshold: int | None = None  # the threshold the row's runs fix on both sides (read back instead of the tuple's)


def _r(name, cls, lower, kind, limit, applies, exposure, statistic, baseline, invalid=None, **kw) -> Row:
    return Row(name, cls, lower, kind, limit, applies, exposure, statistic, baseline, invalid or _invalid(), **kw)


OPS = ("insert", "update", "upsert")
OTHER_ANALYZERS = tuple(a.name for a in analyzers.SHIPPED if a.name != "standard")
EVERY_ANALYZER = tuple(a.name for a in analyzers.SHIPPED)
READER_CLASSES = ("top10", "count", "aggregate", "ordered", "rescoring", "during_inserts")
READS = ("top10", "count")
OUTCOMES = ("merges", "no_run", "deferred_planning", "skipped_busy", "output_over_cap", "interrupted", "publish_busy")
RELEASE_OUTCOMES = tuple(o for o in OUTCOMES if o != "publish_busy")  # publish_busy is reached through the measure build's gate: its own rows
READER_CASES = ("empty", "fragmented", "pressure")
PATHS = ("10", "100", "500", "1000")
BOTH = (False, True)
GOAL = {"fsyncs": BOTH, "samples": (4, 8)}  # a goal-run row: screened and judged at both fsync settings


def cases(*parts: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(":".join(p) for p in itertools.product(*parts))


ROWS: list[Row] = [
    # instructions and builds
    _r("a10_instructions", "I", True, "limit", 1.005, _always, "query", "count", "w0-same", cases=("query", "planning")),
    _r("create_index_instructions", "I", True, "limit", 1.03, _always, "build", "count", "w0"),
    _r("reindex_instructions", "I", True, "limit", 1.03, _always, "build", "count", "w0"),
    _r("create_index_s", "F", True, "limit", 1.03, _always, "build", "wall clock", "w0"),
    _r("reindex_s", "F", True, "limit", 1.03, _always, "build", "wall clock", "w0"),
    # single-row statements, no-flush isolation (R26, I24)
    _r("single_row_standard", "F", True, "limit", 1.5, _a_on, "statement", "p50", "w0", _invalid("flush"), cases=cases(OPS, ("standard",)), threshold=NO_FLUSH),
    _r("single_row_analyzers", "F", True, "limit", 3.0, _a_on, "statement", "p50", "w0", _invalid("flush"), cases=cases(OPS, OTHER_ANALYZERS), threshold=NO_FLUSH),
    _r("single_row_off", "F", True, "limit", None, _a_off, "statement", "p50", "w0", _invalid("flush"), cases=cases(OPS, EVERY_ANALYZER), threshold=NO_FLUSH),
    _r("sparse_insert_on", "F", True, "limit", 1.5, _a_on, "statement", "p50", "w0", _invalid("flush"), cases=PATHS, threshold=NO_FLUSH),
    _r("sparse_insert_off", "F", True, "limit", None, _a_off, "statement", "p50", "w0", _invalid("flush"), cases=PATHS, threshold=NO_FLUSH),
    _r("sparse_read", "F", True, "limit", None, _always, "statement", "p50", "w0", _invalid("flush"), cases=PATHS, threshold=NO_FLUSH),
    _r("txn10_p50_on", "F", True, "limit", 1.15, _a_on, "transaction", "p50", "w0", **GOAL),
    _r("txn10_p50_off", "F", True, "limit", None, _a_off, "transaction", "p50", "w0", **GOAL),
    # the goal run (equal work)
    _r("achieved_rows_s", "G", False, "limit", None, _always, "run", "rate", "w0", **GOAL),
    _r("lateness_p99", "G", True, "limit", None, _always, "transaction", "p99", "w0", **GOAL),
    _r("incomplete", "C", True, "zero", None, _always, "run", "count", "w0", _invalid(own_incompleteness=True), **GOAL),
    _r("backlog", "C", True, "zero", None, _always, "run", "rows", "w0", _invalid(own_incompleteness=True), **GOAL),
    _r("at_flush_p99", "G", True, "limit", None, _always, "transaction", "p99", "w0", **GOAL),
    _r("at_flush_max", "G", True, "limit", None, _always, "transaction", "max", "w0", **GOAL),
    _r("at_merge_p99", "G", True, "limit", None, _m_on, "transaction", "p99", "w0", **GOAL),
    _r("at_merge_max", "G", True, "limit", None, _m_on, "transaction", "max", "w0", **GOAL),
    _r("outcome_p99", "F", True, "limit", None, _m_on, "statement", "p99", "w0", cases=RELEASE_OUTCOMES, threshold=MIN_THRESHOLD),
    _r("outcome_max", "F", True, "limit", None, _m_on, "statement", "max", "w0", cases=RELEASE_OUTCOMES, threshold=MIN_THRESHOLD),
    # publish_busy: the statement's completion from the publication gate's release (W0m: from its start), measure builds (R29's schedule)
    _r("publish_busy_p99", "F", True, "limit", None, _m_on, "statement", "p99", "w0", build="measure", threshold=MIN_THRESHOLD),
    _r("publish_busy_max", "F", True, "limit", None, _m_on, "statement", "max", "w0", build="measure", threshold=MIN_THRESHOLD),
    _r("outcomes_deterministic", "C", True, "zero", None, _m_on, "run", "outcomes missed", "w0", build="measure", threshold=MIN_THRESHOLD),
    # the publication ceiling: publish_busy / (merges + refused + publish_busy) over every run of the tuple that reads backend_merges
    _r("publish_busy_rate", "C", True, "ceiling", 0.01, _m_on, "publication", "count", "self", samples=(4, 8), classify_cost=False),
    _r("attempts_refused_errored", "C", True, "zero", None, _m_on, "attempt", "count", "w0", threshold=MIN_THRESHOLD),
    # waiting statements, matched contention (R29)
    _r("waiting_threshold", "F", True, "limit", None, _always, "statement", "completion - release", "w0", build="measure", cases=("p50", "p99", "max"), threshold=MIN_THRESHOLD),
    _r("waiting_extend", "F", True, "limit", None, _always, "statement", "completion - release", "w0", build="measure", cases=("p50", "p99", "max"), threshold=MIN_THRESHOLD),
    _r("waiting_publication", "F", True, "limit", None, _m_on, "statement", "completion - release", "w0", build="measure", cases=("p50", "p99", "max"), threshold=MIN_THRESHOLD),
    # readers beside extending claims (I44, I45): the measure build attributes (queries overlapping an extension window of the intended kind),
    # the release twin confirms on the shipped binary (every query counts, no window exists); a tuple is eligible only if both pass
    *[_r(f"{pre}_{stat}_{base}", "G", True, "limit", None, pred, "query", stat, bl, build=build, cases=READER_CASES, threshold=MIN_THRESHOLD)
      for pre, build in (("extending_reader", "measure"), ("reader_release", "release"))
      for base, bl, pred in (("w0", "w0", _m_on), ("control", "control", _m_on))
      for stat in ("p999", "max")],
    *[_r(f"{pre}_flush_{stat}", "G", True, "limit", None, _m_off, "query", stat, "w0", build=build, cases=READER_CASES, threshold=MIN_THRESHOLD)
      for pre, build in (("extending_reader", "measure"), ("reader_release", "release")) for stat in ("p999", "max")],
    # the cold cache race (Task 11's driver): cold queries and a manual VACUUM building one file at once
    _r("cold_race_p99", "F", True, "limit", None, _always, "query", "p99", "w0", threshold=MIN_THRESHOLD),
    _r("cold_race_max", "F", True, "limit", None, _always, "query", "max", "w0", threshold=MIN_THRESHOLD),
    _r("cold_race_unlinked_bytes", "C", True, "zero", None, _always, "session", "bytes", "w0", build="measure", threshold=MIN_THRESHOLD),
    # index WAL per row (R26)
    _r("index_wal_merge_off_on", "B", True, "limit", 1.10, _m_off_a_on, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8)),
    _r("index_wal_merge_off_on_positions", "B", True, "limit", 1.25, _m_off_a_on, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8)),
    _r("index_wal_merge_off_off", "B", True, "limit", None, _m_off_a_off, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8), cases=("plain", "positions")),
    _r("index_wal_merge_on_control", "B", True, "limit", 1.5, _m_on, "row", "bytes", "control", _invalid("wal"), samples=(4, 8), cases=("plain", "positions"),
       classify_cost=False),
    _r("index_wal_merge_on_w0", "B", True, "cost", 1.10, _m_on_a_on, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8)),
    _r("index_wal_merge_on_w0_positions", "B", True, "cost", 1.25, _m_on_a_on, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8)),
    _r("index_wal_merge_on_w0_off", "B", True, "cost", None, _m_on_a_off, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8), cases=("plain", "positions")),
    # sizes and bytes outside the relation
    _r("size_after_vacuum", "B", True, "limit", 1.02, _always, "row", "bytes", "w0", samples=(4, 8)),
    _r("peak_size", "B", True, "limit", 1.5, _always, "row", "bytes", "self", samples=(4, 8), classify_cost=False),
    _r("outside_peak", "B", True, "limit", 1.5, _always, "row", "bytes", "w0", build="measure", samples=(4, 8), threshold=MIN_THRESHOLD),
    _r("cache_after_vacuum", "B", True, "limit", 1.02, _always, "row", "bytes", "w0", samples=(4, 8), threshold=MIN_THRESHOLD),
    _r("orphan_files", "C", True, "zero", None, _m_on, "run", "count", "w0", threshold=MIN_THRESHOLD),
    # autovacuum
    _r("autovacuum_run_median", "G", True, "limit", None, _always, "autovacuum run", "median s", "w0", **GOAL),
    _r("autovacuum_total_s", "G", True, "limit", None, _always, "run", "s", "w0", **GOAL),
    _r("autovacuum_debt", "G", True, "limit", None, _always, "run", "debt before cleanup", "w0", **GOAL),
    _r("autovacuum_cancellations", "C", True, "rate", None, _always, "autovacuum run", "events", "w0", **GOAL),
    # standby (R13: both fsync settings)
    _r("standby_lag_p99", "G", True, "limit", 1.1, _always, "run", "p99 s", "w0", _invalid("standby"), fsyncs=BOTH),
    _r("standby_query_p99", "G", True, "limit", 1.1, _always, "standby query", "p99 s", "w0", _invalid("standby"), fsyncs=BOTH),
    _r("standby_catchup", "G", True, "limit", 1.1, _always, "run", "s", "w0", _invalid("standby"), fsyncs=BOTH),
    _r("standby_40001", "C", True, "rate", None, _always, "standby query second", "events", "w0", _invalid("standby"), fsyncs=BOTH),
    # readers (R25, R11, R24)
    _r("reader_memory_footprint", "B", True, "limit", 1.5, _always, "reader", "peak footprint delta", "w0", samples=(5, 10), cases=READER_CLASSES),
    _r("reader_memory_heap", "B", True, "limit", 1.5, _always, "sampled query", "worst ratio", "self", build="measure", samples=(5, 10),
       cases=cases(READER_CLASSES, ("peak", "live")), classify_cost=False, invalid=_invalid("trace")),
    _r("reads_qps", "G", False, "limit", None, _always, "reader", "qps", "w0", cases=READS, **GOAL),
    _r("reads_p99", "G", True, "limit", None, _always, "statement", "p99", "w0", cases=READS, **GOAL),
    _r("count_retries", "C", True, "rate", None, _always, "statement", "events", "w0", _invalid("zero_passes", "trace"), build="measure", **GOAL),
    _r("read_errors", "C", True, "rate", None, _always, "statement", "events", "w0", **GOAL),
    _r("plan_time_mean", "F", True, "limit", None, _always, "statement", "mean", "w0"),
    # COPY
    _r("copy_rows_s", "F", False, "limit", 1 / 0.95, _always, "run", "rate", "w0"),
    _r("copy_segments", "B", True, "limit", None, _always, "run", "count", "w0", samples=(5, 10)),
    _r("copy_clear_s", "G", True, "limit", None, _always, "run", "s", "w0"),
    # the static list (no flush)
    _r("static_p50", "F", True, "limit", None, _always, "statement", "p50", "w0", _invalid("flush"), cases=("warm", "fresh"), threshold=NO_FLUSH),
    _r("static_qps", "F", False, "limit", None, _always, "reader", "qps", "w0", _invalid("flush"), cases=("warm", "fresh"), threshold=NO_FLUSH),
    _r("static_first_query", "F", True, "limit", None, _always, "reader", "first query", "w0", _invalid("flush"), cases=("warm", "fresh"), threshold=NO_FLUSH),
    # maintenance
    _r("vacuum_s", "F", True, "limit", None, _always, "operation", "wall clock", "w0"),
    _r("cic_s", "F", True, "limit", None, _always, "operation", "wall clock", "w0"),
    _r("reindex_concurrently_s", "F", True, "limit", None, _always, "operation", "wall clock", "w0"),
    _r("merge_lock_wait_p99", "F", True, "limit", None, _m_on, "operation", "p99", "self", cases=("vacuum", "cic", "reindex"), classify_cost=False),
    _r("widevacuum_cleanup_s", "F", True, "limit", None, _always, "operation", "s", "w0", threshold=MIN_THRESHOLD),
    _r("widevacuum_segments_left", "C", True, "rate", None, _always, "operation", "count", "w0", threshold=MIN_THRESHOLD),
    _r("widevacuum_exclusions_left", "C", True, "rate", None, _always, "operation", "count", "w0", threshold=MIN_THRESHOLD),
    _r("widevacuum_next_read_p50", "F", True, "limit", None, _always, "statement", "p50", "w0", threshold=MIN_THRESHOLD),
    _r("concurrent_footprint", "B", True, "limit", None, _always, "writer", "peak", "w0+budget", samples=(4, 8), cases=("each", "summed"),
       classify_cost=False),
    _r("widewrite_at_merge_p99", "G", True, "limit", None, _m_on, "transaction", "p99", "w0"),
    _r("widewrite_footprint", "B", True, "limit", None, _m_on, "writer", "peak", "w0+budget", samples=(4, 8), classify_cost=False),
    _r("mapped_cache_storage", "B", True, "limit", None, _always, "backend", "bytes", "w0", build="measure", samples=(4, 8), threshold=MIN_THRESHOLD),
    # direct W0 costs (R27, I24)
    _r("direct_writers_footprint", "B", True, "cost", None, _always, "writer", "peak", "w0", samples=(4, 8), cases=("each", "summed")),
    _r("direct_wide_footprint", "B", True, "cost", None, _always, "writer", "peak", "w0", samples=(4, 8)),
    _r("direct_peak_size", "B", True, "cost", None, _always, "row", "bytes", "w0", samples=(4, 8)),
    _r("direct_maintenance_s", "G", True, "cost", None, _always, "operation", "s", "w0", cases=("autovacuum", "vacuum", "cic")),
    # cost rows (R27)
    _r("firstuse_insert", "F", True, "cost", None, _always, "statement", "first statement", "w0", cases=EVERY_ANALYZER, threshold=NO_FLUSH),
    _r("all_rmgr_wal", "B", True, "cost", None, _always, "row", "bytes", "w0", _invalid("wal"), samples=(4, 8)),
    _r("flush_merge_share_p99", "G", True, "cost", None, _always, "transaction", "share", "w0", **GOAL),
    _r("policy_single_row", "F", True, "cost", None, _always, "statement", "p50/p99", "w0", _invalid("list"), cases=cases(OPS, ("p50", "p99"))),
    _r("policy_static", "F", True, "cost", None, _always, "statement", "p50", "w0", _invalid("list"), cases=("warm", "fresh")),
    _r("reader_cpu", "F", True, "cost", None, _always, "statement", "cpu", "w0", cases=READS),
]
ROW: dict[str, Row] = {r.name: r for r in ROWS}
assert len(ROW) == len(ROWS)

G2 = _r("G2", "G", True, "goal", None, _always, "transaction", "insert p99 ms", "self", fsyncs=BOTH)
G2_MS = 50.0

# the rows a merge-on tuple's merge-off control is judged on (R26)
CONTROL_ROWS = ["index_wal_merge_off_on", "index_wal_merge_off_on_positions", "index_wal_merge_off_off",
                "extending_reader_flush_p999", "extending_reader_flush_max", "reader_release_flush_p999", "reader_release_flush_max"]
# the neighbour rows (R17): the goal run at fsync off, single-row statements under the threshold
# policy, the static list, a top-10 and a count read during inserts, manual VACUUM, COPY
NEIGHBOUR_ROWS = ["achieved_rows_s", "lateness_p99", "incomplete", "backlog", "at_flush_p99", "at_flush_max", "policy_single_row", "static_p50",
                  "static_qps", "reads_qps", "reads_p99", "vacuum_s", "copy_rows_s"]


def keys(r: Row) -> list[str]:
    """The member keys of a row: its name, or name:case per case."""
    return [r.name] if r.cases == ("",) else [f"{r.name}:{c}" for c in r.cases]


def row_of(key: str) -> Row:
    name = key.split(":", 1)[0]
    return G2 if name == "G2" else ROW[name]


def stages(r: Row) -> tuple[int, int]:
    return r.samples or SAMPLES.get(r.cls) or (4, 8)


def baselines(r: Row, role: str, t: Tuple) -> list[str]:
    """The comparisons a row needs for `t` in `role`, as the row declares them (ruling, Important
    10): a "w0" row against both W0 baselines for a candidate (R11, R17) and W0 at the tuple's own
    reuse setting otherwise; a "w0-same" row (A10's instructions, which differ by reuse mode by
    design) against W0 at the tuple's own reuse setting in every role; control and self rows as named."""
    if r.baseline in ("control", "self"):
        return [r.baseline]
    same = "w0-reuse-on" if t.reuse else "w0-reuse-off"
    if r.baseline == "w0-same":
        return [same]
    return ["w0-reuse-off", "w0-reuse-on"] if role == "candidate" else [same]


# ---- the verdict (R28) ----


def q(base: float, head: float, lower_is_better: bool) -> float:
    """The normalized ratio, q > 1 always worse; 0/0 = 1, x/0 = inf, 0/x = 0."""
    num, den = (head, base) if lower_is_better else (base, head)
    if den == 0:
        return 1.0 if num == 0 else math.inf
    return num / den


def calibrate(cls: str, qs: list[float]) -> str:
    """An A/A pair set's verdict: invalid when its noise max |q - 1| exceeds the class's tau (which
    it never sets or widens)."""
    tau = TAU.get(cls)
    if tau is None or not qs:
        return "valid" if qs else "invalid"
    return "invalid" if max(abs(x - 1) for x in qs) > tau + EPS else "valid"


@dataclass(frozen=True)
class Decision:
    L: float
    tau: float
    n: int
    m: float | None
    U: float | None
    Lo: float | None
    verdict: str  # "pass" | "fail" | "needs n2" | "ineligible" | "invalid"
    cost: str  # "no cost" | "cost" | "needs n2" | "invalid"


def false_pass_bound(n1: int, n2: int) -> float:
    """The chance that a row whose true median is at the limit passes, over both stages (n1 pairs,
    then n2): 2^-n1 + (n2 + 1) 2^-n2. It holds per decision, not across a whole selection."""
    return 2.0**-n1 + (n2 + 1) * 2.0**-n2


def _median(xs: list[float]) -> float:
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def decide(row: Row, pairs, calibrated: str = "valid", limit: float | None = None) -> Decision:
    """R28's verdict for `pairs` of (base, head) observations (rate and zero rows: ((base events,
    base exposure), (head events, head exposure))). `limit` replaces the row's L (an Amendment)."""
    L = limit if limit is not None else (row.limit if row.limit is not None else 1.0)
    tau = TAU.get(row.cls, 0.0)
    bad = Decision(L, tau, len(pairs), None, None, None, "invalid", "invalid")
    if row.kind == "ceiling":  # one pair, ((0, 0), (events, exposure)): zero exposure is missing, never a pass
        he, hx = pairs[0][1] if pairs and pairs[0][1] is not None else (None, None)
        if hx is None or he is None or hx <= 0:
            return bad
        rate = he / hx
        ok = rate <= L + EPS
        return Decision(L, 0.0, 1, rate, rate, rate, "pass" if ok else "fail", "no cost" if ok else "cost")
    if calibrated != "valid" or not pairs or any(b is None or h is None for b, h in pairs):
        return bad
    if row.kind in ("rate", "zero"):
        if any(x is None for b, h in pairs for x in (*b, *h)):
            return bad
        be, bx = sum(b[0] for b, _ in pairs), sum(b[1] for b, _ in pairs)
        he, hx = sum(h[0] for _, h in pairs), sum(h[1] for _, h in pairs)
        if row.kind == "zero":
            ok = he == 0
        else:
            ok = he == 0 or (bx > 0 and hx > 0 and he / hx <= be / bx + EPS)
        r = q(be / bx if bx else 0.0, he / hx if hx else (math.inf if he else 0.0), True)
        return Decision(1.0, 0.0, len(pairs), r, r, r, "pass" if ok else "fail", "no cost" if ok else "cost")
    qs = sorted(q(b, h, row.lower_is_better) for b, h in pairs)
    n, (n1, n2) = len(qs), stages(row)
    Lp = L if L > 1 else 1 + tau
    m = _median(qs)
    over = m > Lp + EPS
    if n < n1:  # screening: one pair only removes
        return Decision(L, tau, n, m, qs[-1], qs[0], "fail" if over else "invalid", "cost" if over else "invalid")
    second = n >= n2
    U, Lo = (qs[-2], qs[1]) if second else (qs[-1], qs[0])
    adverse = Lo > 1 + EPS
    within = U <= Lp + EPS
    small = U <= 1 + tau + EPS
    if second:
        verdict = "fail" if over else "pass" if within else "ineligible"
        cost = "cost" if over or adverse else "no cost" if small else "cost"
    else:
        verdict = "fail" if over else "pass" if within and not adverse else "needs n2"
        cost = "cost" if over else "no cost" if small and not adverse else "needs n2"
    return Decision(L, tau, n, m, U, Lo, verdict, cost)


# ---- the evidence set (I28) ----


@dataclass(frozen=True)
class Digests:
    release: str
    measure: str
    w0: str
    w0m: str


@dataclass(frozen=True)
class RunId:
    """One run of a workload (C23, I17): `variant` names the schedule, since the goal, autovacuum and mixed-reader runs all come from one
    command (`writes`); `build` is the evidence set's release digest; `repetition` counts from 1."""

    workload: str
    variant: str
    seed: int
    fsync: bool
    build: str
    repetition: int


@dataclass(frozen=True)
class RunSpec:
    workload: str
    variant: str
    fsyncs: tuple[bool, ...]
    seeds: tuple[int, ...] = (0,)


# the runs the publication ceiling reads: every non-injected release run whose writers read their own merge outcomes (R28), each
# emitting merge_counters and, named by its caller, run_id (writes --run-id; writepath's repetition and build labels). The waits
# schedule and the outcome workload are out (their holders are injected); the release readers' runs are in (finding 13). The vacuum
# command reads backend_merges for VACUUM's own merge_lock_wait_ms only, an outcome of no inserter, and its writers read none.
CEILING_RUNS = (
    RunSpec("writes", "goal", BOTH),
    RunSpec("writes", "autovacuum", (False,)),
    RunSpec("writes", "mixed_readers", (False,)),
    RunSpec("reader_release", "empty", (False,)),
    RunSpec("reader_release", "pressure", (False,)),
)


def ceiling_runs(t: "Tuple", n: int, build: str) -> list[RunId]:
    """The identities the ceiling row declares for repetitions 1..n on the release build `build`: each workload and variant at each of its
    seeds and fsync settings."""
    return [RunId(s.workload, s.variant, seed, fsync, build, k) for k in range(1, n + 1) for s in CEILING_RUNS for seed in s.seeds for fsync in s.fsyncs]


@dataclass(frozen=True)
class Member:
    digests: Digests
    settings: frozenset
    workload: str
    seed: int
    baseline: str
    fsync: bool
    role: str  # "preservation" | "control" | "candidate" | "neighbour"
    tuple_: Tuple
    row: str
    pairs: tuple
    decision: Decision
    run_id: RunId | None = None  # a ceiling row's member is one run, named; None for every other row


def _tup(x):
    return tuple(_tup(y) for y in x) if isinstance(x, list) else x


def _to_json(m: Member) -> str:
    d = dataclasses.asdict(m)
    d["settings"] = sorted(m.settings)
    return json.dumps(d)


def _from_json(line: str) -> Member:
    d = json.loads(line)
    return Member(digests=Digests(**d["digests"]), settings=frozenset(tuple(x) for x in d["settings"]), workload=d["workload"], seed=d["seed"],
                  baseline=d["baseline"], fsync=d["fsync"], role=d["role"], tuple_=Tuple(**d["tuple_"]), row=d["row"], pairs=_tup(d["pairs"]),
                  decision=Decision(**d["decision"]), run_id=RunId(**d["run_id"]) if d.get("run_id") else None)


def member_digests(d: Digests, build: str, baseline: str) -> Digests:
    """The digests a member records (the convention `Evidence.add` enforces): its own build's
    package and, against a W0 baseline, that build's W0 package; every other digest blank. So a
    release member blanks the measure digests, and a measure member the release ones."""
    w0 = baseline.startswith("w0")
    if build == "measure":
        return Digests(release="", measure=d.measure, w0="", w0m=d.w0m if w0 else "")
    return Digests(release=d.release, measure="", w0=d.w0 if w0 else "", w0m="")


OPTIONLESS = ("optionless", "true")  # read back for an index created with none of the tuple's options


class Evidence:
    """One release candidate's evidence: members appended, never edited, kept as JSON lines when a
    path is given. `get` returns the latest member for a key whose digests match the row's build
    (release or measure, and the matching W0 package for a W0 baseline) and whose settings read
    back as the tuple's. `defaults` are the binary's compiled reloption defaults (e.g.
    {"pending_analyzed": "true"}): an optionless run reads back "default" for an option it didn't
    set, and only `defaults` resolve it; without them an optionless member matches nothing."""

    def __init__(self, digests: Digests, path: Path | str | None = None, members: list[Member] | None = None, defaults: dict[str, str] | None = None):
        self.digests, self.path = digests, Path(path) if path else None
        self.defaults = dict(defaults or {})
        self.members: list[Member] = list(members or [])
        self._index: dict = {}
        self._n, self._last = -1, None

    @classmethod
    def load(cls, path: Path | str, digests: Digests, defaults: dict[str, str] | None = None) -> "Evidence":
        p = Path(path)
        ms = [_from_json(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []
        return cls(digests, p, ms, defaults)

    def add(self, m: Member) -> None:
        build = row_of(m.row).build
        if m.digests != member_digests(m.digests, build, m.baseline):
            raise ValueError(f"{m.row} ({build} build, baseline {m.baseline}): a member records only its build's digests (member_digests), not {m.digests}")
        self.members.append(m)
        if self.path:
            with self.path.open("a") as f:
                f.write(_to_json(m) + "\n")

    def _sync(self) -> None:
        if self._n == len(self.members) and (not self.members or self._last is self.members[-1]):
            return
        self._index = {}
        for m in self.members:
            self._index.setdefault((m.tuple_, m.row, m.role, m.baseline, m.fsync), []).append(m)
        self._n, self._last = len(self.members), self.members[-1] if self.members else None

    def _matches(self, m: Member, want: frozenset, build: str, optionless: bool) -> bool:
        d, mine = m.digests, self.digests
        if build == "measure":
            ok = d.measure == mine.measure and (not m.baseline.startswith("w0") or d.w0m == mine.w0m)
        else:
            ok = d.release == mine.release and (not m.baseline.startswith("w0") or d.w0 == mine.w0)
        if not ok or (OPTIONLESS in m.settings) != optionless:
            return False
        settings = {(k, self.defaults.get(k, v) if v == "default" else v) for k, v in m.settings}
        if not want <= settings:
            return False
        wanted_opts = {k for k, _ in want if k in OPTION_KEYS}
        return {k for k, _ in m.settings if k in OPTION_KEYS} == wanted_opts

    def get(self, t: Tuple, row: str, role: str, baseline: str, fsync: bool, options: str = "", optionless: bool = False) -> Member | None:
        self._sync()
        r = row_of(row)
        want = settings_of(t, options, r.threshold)
        for m in reversed(self._index.get((t, row, role, baseline, fsync), ())):
            if self._matches(m, want, r.build, optionless):
                return m
        return None


def _runs(self: "Evidence", t: Tuple, key: str, role: str = "candidate", baseline: str = "self") -> dict[RunId, Member]:
    """The members of a ceiling row by run identity: the ones whose digests and settings match this evidence set's. Two members of one
    identity with the same counters are one run (a re-append); with different counters, ValueError names the identity."""
    self._sync()
    r = row_of(key)
    want, out = settings_of(t, "", r.threshold), {}
    for f in r.fsyncs + tuple(x for x in BOTH if x not in r.fsyncs):
        for m in self._index.get((t, key, role, baseline, f), ()):
            if m.run_id is None or not self._matches(m, want, r.build, False):
                continue
            if m.run_id in out and out[m.run_id].pairs != m.pairs:
                raise ValueError(f"two records of run {m.run_id} disagree: {out[m.run_id].pairs} and {m.pairs}")
            out[m.run_id] = m
    return out


Evidence.runs = _runs  # type: ignore[attr-defined]


def ceiling_decision(ev: "Evidence", t: Tuple, row: Row, amendments=()) -> Decision | None:
    """The publication ceiling's decision, or None while it is missing. Which stage is judged is recorded by what the set holds: with any
    run past the first stage's repetitions the second stage is judged, and then every identity of the second stage must be present (a
    passing first stage never stands in for a second one that is incomplete); else the first stage's. Each identity is summed once; the
    amended limit, if any, applies to the sums."""
    n1, n2 = stages(row)
    runs = ev.runs(t, row.name)
    stage = n2 if any(i.repetition > n1 for i in runs) else n1
    want = ceiling_runs(t, stage, ev.digests.release)
    if any(i not in runs for i in want):
        return None
    events = sum(runs[i].pairs[0][1][0] for i in want)
    exposure = sum(runs[i].pairs[0][1][1] for i in want)
    lim = _amended(row, row.name, amendments)
    d = decide(dataclasses.replace(row, limit=lim) if lim is not None else row, [((0, 0), (events, exposure))])
    return dataclasses.replace(d, n=stage)


@dataclass(frozen=True)
class Approval:
    tuple_: Tuple
    row: str
    baseline: str
    statistic: str
    max_U: float


@dataclass(frozen=True)
class Amendment:
    row: str
    limit: float


# ---- eligibility and cost (R17) ----

def _needs(t: Tuple, role: str):
    """(row, key, baseline, fsync) for every member `t` needs in `role`."""
    names = CONTROL_ROWS if role == "control" else NEIGHBOUR_ROWS if role == "neighbour" else None
    for r in ROWS:
        if not r.applies(t) or (names is not None and r.name not in names):
            continue
        for key in keys(r):
            for b in baselines(r, role, t):
                for f in (r.fsyncs if role != "neighbour" else (False,)):
                    yield r, key, b, f


def _amended(r: Row, key: str, amendments) -> float | None:
    for a in amendments:
        if a.row in (r.name, key):
            return a.limit
    return None


def _approved(t: Tuple, r: Row, key: str, b: str, d: Decision, approvals) -> bool:
    return any(a.tuple_ == t and a.row in (r.name, key) and a.baseline == b and a.statistic == r.statistic and d.U is not None and d.U <= a.max_U + EPS
               for a in approvals)


class _State(NamedTuple):
    known: bool  # every member present and final (no "needs n2")
    eligible: bool
    cost_free: bool
    failed: bool  # some present member fails its limit: out whatever else is missing


def _state(ev: Evidence, t: Tuple, role: str, approvals=(), amendments=(), options: str = "") -> _State:
    known, eligible, cost_free, failed = True, True, True, False
    n1_floor = t in (K0, K0R)  # screening never removes K0 or K0r
    for r, key, b, f in _needs(t, role):
        if r.kind == "ceiling":  # the identified runs' sums, never one member's stored decision
            d = ceiling_decision(ev, t, r, amendments)
            if d is None or d.verdict == "invalid":
                known = cost_free = False
                eligible = False
            elif d.verdict in ("fail", "ineligible"):
                eligible = cost_free = False
                failed = True
            continue
        m = ev.get(t, key, role, b, f, options)
        if m is not None and n1_floor and r.kind in ("limit", "cost") and m.decision.n < stages(r)[0]:
            m = None
        if m is None:
            known = cost_free = False
            eligible = eligible and r.kind == "cost"  # cost rows decide no eligibility (R27)
            continue
        d = m.decision
        lim = _amended(r, key, amendments)
        if lim is not None:
            d = decide(dataclasses.replace(r, limit=lim), list(m.pairs))
        if r.kind != "cost":
            if d.verdict in ("fail", "ineligible"):
                eligible = cost_free = False
                failed = True
            elif d.verdict != "pass":
                known = eligible = cost_free = False
        if r.classify_cost and r.kind != "zero":
            if d.cost in ("needs n2", "invalid"):
                known = cost_free = False
            elif d.cost == "cost" and not _approved(t, r, key, b, d, approvals):
                cost_free = False
    return _State(known, eligible, eligible and cost_free, failed)


def _control(t: Tuple) -> Tuple:
    return dataclasses.replace(t, merge=False)


def eligible(ev: Evidence, t: Tuple, amendments=(), role: str = "candidate") -> bool:
    """Every applicable row passes its limit as `role` on this evidence's binary (a merge-on
    candidate's control passing its rows too)."""
    if not _state(ev, t, role, amendments=amendments).eligible:
        return False
    return not (t.merge and role == "candidate") or _state(ev, _control(t), "control", amendments=amendments).eligible


def cost_free(ev: Evidence, t: Tuple, approvals=(), role: str = "candidate", amendments=()) -> bool:
    """Eligible, and every ratio row classified "no cost" (or an approved cost within its max U)."""
    return eligible(ev, t, amendments, role) and _state(ev, t, role, approvals, amendments).cost_free


def g2_met(ev: Evidence, t: Tuple) -> bool | None:
    """G2 (insert p99 <= 50 ms) at both fsync settings; None until both are measured."""
    out = True
    for f in G2.fsyncs:
        m = ev.get(t, "G2", "candidate", "self", f)
        if m is None:
            return None
        out = out and all(h is not None and h <= G2_MS for _, h in m.pairs)
    return out


# ---- the choice (R17 steps 1-3, R10) ----


@dataclass(frozen=True)
class Choice:
    default: Tuple | None
    searches: Tuple | None
    blocked: tuple[str, ...] = ()  # K0 / K0r not cost-free: shipping stops
    removed: tuple[Tuple, ...] = ()  # fallbacks: tuples removed by a neighbour or a confirmation
    g2_unmet: bool = False


@dataclass(frozen=True)
class NeedJudging:
    tuples: tuple[tuple[Tuple, str], ...]  # (tuple, role) to judge first, in order
    removed: tuple[Tuple, ...] = ()
    default: None = None
    searches: None = None
    neighbours: tuple = ()  # the Planned neighbour configurations (with their options) to judge


class Planned(NamedTuple):
    tuple_: Tuple
    role: str
    optionless: bool = False
    options: str = ""


def _candidate_state(ev, t, approvals, amendments) -> tuple[str, list]:
    """("out" | "eligible" | "cost-free" | "unknown", needs) for `t` as a candidate."""
    s = _state(ev, t, "candidate", approvals, amendments)
    if s.failed:
        return "out", []
    need = [] if s.known else [(t, "candidate")]
    if t.merge:
        c = _state(ev, _control(t), "control", amendments=amendments)
        if c.failed:
            return "out", []
        if not c.known:
            need.append((_control(t), "control"))
    if need:
        return "unknown", need
    if g2_met(ev, t) is None:
        return "unknown", [(t, "candidate")]
    return ("cost-free" if s.cost_free else "eligible" if s.eligible else "out"), []


def _pick(ev, want: str, approvals, amendments, removed):
    """R10 over the ordered set: within the first switch set holding a qualifying tuple, the first
    (descending) meeting G2, else 4 MB when it qualifies, else the largest qualifying. Returns
    (tuple or None, needs, g2 unmet)."""
    ok = ("cost-free",) if want == "cost-free" else ("cost-free", "eligible")
    for sw in SETS:
        members = [t for t in ORDER if switch_set(t) == sw and t not in removed]
        qualifying = []
        for t in members:
            st, need = _candidate_state(ev, t, approvals, amendments)
            if st == "unknown":
                return None, need, False
            if st in ok:
                if g2_met(ev, t):
                    return t, [], False
                qualifying.append(t)
        if qualifying:
            four = next((t for t in qualifying if t.threshold_mb == 4.0), None)
            return four or qualifying[0], [], True
    return None, [], False


def neighbours(d: Tuple) -> list[Planned]:
    """The configurations users with overrides land in after the flip (R17), each with the index
    options too."""
    other = dataclasses.replace(d, reuse=not d.reuse)
    base = [other] + [dataclasses.replace(d, threshold_mb=x) for x in (4.0, 0.125, 64.0)] + [dataclasses.replace(other, threshold_mb=x) for x in (4.0, 0.125, 64.0)]
    out, seen = [], set()
    for opts in NEIGHBOUR_OPTIONS:
        for t in base:
            if (t, opts) not in seen:
                seen.add((t, opts))
                out.append(Planned(t, "neighbour", False, opts))
    return out


def _neighbours_state(ev: Evidence, d: Tuple, approvals) -> tuple[str, list]:
    """("cost" | "unresolved" | "cost-free", the neighbours to judge) for the default `d` (R17: each
    neighbour must be cost-free). A failing or costly member is a cost; a missing member, "needs n2"
    or an invalid decision is unresolved (R28: unresolved is never free), and names its neighbour."""
    need: list = []
    for p in neighbours(d):
        unresolved = False
        for r, key, b, f in _needs(p.tuple_, "neighbour"):
            m = ev.get(p.tuple_, key, "neighbour", b, f, p.options)
            if m is None:
                unresolved = True
                continue
            dd = m.decision
            if r.kind != "cost" and dd.verdict in ("fail", "ineligible"):
                return "cost", []
            if r.classify_cost and r.kind != "zero" and dd.cost == "cost" and not _approved(p.tuple_, r, key, b, dd, approvals):
                return "cost", []
            if (r.kind != "cost" and dd.verdict != "pass") or (r.classify_cost and r.kind != "zero" and dd.cost in ("needs n2", "invalid")):
                unresolved = True
        if unresolved:
            need.append(p)
    return ("unresolved", need) if need else ("cost-free", [])


def choose(ev: Evidence, approvals=(), amendments=(), removed=()) -> Choice | NeedJudging:
    """R17 steps 1-3 with R10, G2 read per fsync from `ev`. Neighbours with a cost and removed
    tuples fall back to the next choice."""
    removed = tuple(removed)
    need, blocked = [], []
    for t, name in ((K0, "K0"), (K0R, "K0r")):
        s = _state(ev, t, "preservation", approvals, amendments)
        if not s.known and not s.failed:
            need.append((t, "preservation"))
        elif not s.cost_free:
            blocked.append(name)
    if need:
        return NeedJudging(tuple(need), removed)
    if blocked:
        return Choice(None, None, tuple(blocked), removed)
    while True:
        default, need, unmet = _pick(ev, "cost-free", approvals, amendments, removed)
        if need:
            return NeedJudging(tuple(need), removed)
        if default is not None:
            st, todo = _neighbours_state(ev, default, approvals)
            if st == "cost":
                removed += (default,)
                continue
            if st == "unresolved":
                return NeedJudging(tuple(dict.fromkeys((p.tuple_, p.role) for p in todo)), removed, neighbours=tuple(todo))
        searches, need, _ = _pick(ev, "eligible", approvals, amendments, removed)
        if need:
            return NeedJudging(tuple(need), removed)
        return Choice(default, searches, (), removed, unmet)


def confirmation_set(choice: Choice, ev: Evidence) -> list[Planned]:
    """What the confirmation measures on the final binary (R17): the default (optionless) and the
    searches column as candidates, K0 and K0r as preservation, every tuple earlier in the order than
    either (rejudged), the merge-off control of each merge-on tuple among them, and the default's
    neighbours."""
    plan: list[Planned] = []

    def add(p: Planned):
        if all((x.tuple_, x.role, x.options) != (p.tuple_, p.role, p.options) for x in plan):
            plan.append(p)

    chosen = [t for t in (choice.default, choice.searches) if t is not None]
    if choice.default is not None:
        add(Planned(choice.default, "candidate", True))
    for t in chosen:
        add(Planned(t, "candidate"))
    add(Planned(K0, "preservation"))
    add(Planned(K0R, "preservation"))
    last = max((ORDER.index(t) for t in chosen), default=-1)
    for t in ORDER[:last]:
        add(Planned(t, "candidate"))
    for p in plan:
        if p.role == "candidate" and p.tuple_.merge:
            add(Planned(_control(p.tuple_), "control"))
    if choice.default is not None:
        for p in neighbours(choice.default):
            add(p)
    return plan


# ---- observers (I18) ----

T3 = {"measure_count_passes", "measure_count_corrections", "measure_pending_counters", "measure_heap_scope", "measure_pending_ids",
      "measure_page_accounting", "measure_manifest_state", "measure_waits", "measure_hold_structure_lock", "measure_scratch_peak"}
T4 = {"measure_pending_peaks", "measure_single_reference"}
# measure_extension_windows' columns (I15, I44, RC-I20); head's alone: W0m defines no extension windows (review M7)
EXTENSION_WINDOW_COLUMNS = ("kind", "site", "blocks", "pages", "start_us", "end_us")
SCRATCH_SERVER = {"measure_scratch_server"}  # (reset) -> (live, peak), the server-wide scratch meter: both measure binaries (I8; W0m since review M4)
HEAD_ONLY = {"measure_anchor", "measure_claims", "measure_extension_windows"}
OBSERVERS: dict[str, set[str]] = {
    "w0": {"backend_flushes"},
    "w0m": {"backend_flushes"} | T3 | T4 | {"measure_mappings"} | SCRATCH_SERVER,
    # t9: Task 10's base commit (Task 9 plus its bulk-delete fix), the release baseline of the
    # per-task release check (bench.pertask); a Task 9 binary has backend_flushes and no merge counters
    "t9": {"backend_flushes"},
    "head@T7": {"backend_flushes"},
    "head-m@T7": {"backend_flushes", "trace_swaps"} | T3 | T4,
    "head@T11": {"backend_flushes", "backend_merges", "segment_count"},
    "head-m@T11": {"backend_flushes", "trace_swaps", "backend_merges", "segment_count", "measure_mappings"} | T3 | T4 | SCRATCH_SERVER | HEAD_ONLY,
}
# the measure settings a binary defines: GUCs a schedule sets, not functions anything calls (summary.SETTING_NEEDS)
SETTINGS: dict[str, set[str]] = {"head-m@T11": {"bitbm25.measure_publication_gate"}}
