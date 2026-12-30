"""Run records into R28's rows (bitbm25 write-path plan, Task 5): `summarize` reads one side's run
(the JSON records `writes.run` and `bench.writepath` emit, and the det harness's pairs) and gives
every row of `tuples.ROWS` that applies to the tuple, per case, its observation, exposure and
invalid-run reason. A row that applies and has no valid observation is missing, never zero (R28).
`members` pairs two sides' runs, run i against run i, into `tuples.Member` records for the evidence,
refusing a side whose read-back settings don't stand for it (`requires`); `g2_member` reads G2 the
same way; `neighbour_records` splits `bench.writepath neighbours`' record into one side's records
per neighbour.

A row's invalid-run reason is `Row.invalid` over a context built here from the record that row
reads: the observers the row needs that the record's binary lacks (`observers_absent`), the
record's sampler gaps and invalid samples, its flushes in a no-flush row, incomplete equal work,
the standby's, WAL's and trace's checks, count statements with 0 passes, the policy list missing
its target, and the command's own check (`record_invalid`). Incomplete equal work invalidates every
row read from that run, on either side, but the incomplete and backlog rows, whose events it is.
"""

import re
import statistics
from collections.abc import Callable
from typing import NamedTuple

from bench import tuples

W0_KINDS = ("w0", "w0m")


class Obs(NamedTuple):
    value: float | tuple | None  # the run's pair statistic; (events, exposure) for rate and zero rows; None: missing
    invalid: str | None = None  # Row.invalid's reason, or why it is missing
    base: float | None = None  # a "self" row's own reference (its after-VACUUM size, its reference peak, its at-merge p99)
    budget: float = 0.0  # a "w0+budget" row's budget, added to W0's side of the pair
    settings: frozenset | None = None  # the settings read back for the index the value came from
    exposure: str = ""
    smoke: bool = False  # the record came from a smoke run (writepath --smoke)

    @property
    def valid(self) -> bool:
        return self.value is not None and self.invalid is None


# the observers a row needs on the binary its record came from (I18); W0 sides of the at-merge and
# outcome rows read W0's flushing statements (R28's baselines), so they need backend_flushes only,
# and W0's side of the publication waits has no merges to read
_MERGE_ROWS = {"at_merge_p99", "at_merge_max", "outcome_p99", "outcome_max", "widewrite_at_merge_p99", "extending_reader_p999_w0", "extending_reader_max_w0",
               "extending_reader_p999_control", "extending_reader_max_control", "reader_release_p999_w0", "reader_release_max_w0", "reader_release_p999_control",
               "reader_release_max_control", "publish_busy_p99", "publish_busy_max"}
_W0_NEEDS = {"waiting_publication": {"measure_waits", "measure_hold_structure_lock"}}
NEEDS: dict[str, set[str]] = {
    "count_retries": {"measure_count_passes"},
    "reader_memory_heap": {"measure_heap_scope", "measure_pending_peaks", "measure_single_reference"},
    "waiting_threshold": {"measure_waits", "measure_hold_structure_lock"},
    "waiting_extend": {"measure_waits", "measure_hold_structure_lock"},
    "waiting_publication": {"measure_waits", "measure_hold_structure_lock", "backend_merges"},
    "attempts_refused_errored": {"backend_merges"},
    "merge_lock_wait_p99": {"backend_merges"},
    "outside_peak": {"measure_scratch_peak"},
    "mapped_cache_storage": {"measure_mappings"},
    "at_flush_p99": {"backend_flushes"},
    "at_flush_max": {"backend_flushes"},
    "flush_merge_share_p99": {"backend_flushes"},
    "publish_busy_p99": {"measure_hold_structure_lock", "measure_waits"},
    "publish_busy_max": {"measure_hold_structure_lock", "measure_waits"},
    "outcomes_deterministic": {"backend_merges"},
    "cold_race_unlinked_bytes": {"measure_mappings"},
}
for _n in ("extending_reader_p999_w0", "extending_reader_max_w0", "extending_reader_p999_control", "extending_reader_max_control", "extending_reader_flush_p999",
           "extending_reader_flush_max"):
    NEEDS[_n] = {"measure_extension_windows", "backend_flushes"}
for _n in ("reader_release_flush_p999", "reader_release_flush_max"):
    NEEDS[_n] = {"backend_flushes"}
for _r in tuples.ROWS:
    if _r.name.startswith(("single_row_", "sparse_", "static_")):
        NEEDS[_r.name] = {"backend_flushes"}


# the measure settings a row needs on head's side (tuples.SETTINGS); W0m's publish_busy side is timed from statement start (I16)
SETTING_NEEDS = {r: {"bitbm25.measure_publication_gate"} for r in ("publish_busy_p99", "publish_busy_max", "outcomes_deterministic")}


def absent(row: str, binary: str) -> list[str]:
    """The observers and settings `row` needs that `binary` lacks: a row reading any of them is invalid there, never zero."""
    settings = set() if binary in W0_KINDS else SETTING_NEEDS.get(row, set())
    return sorted(needs(row, binary) - tuples.OBSERVERS[binary]) + sorted(settings - tuples.SETTINGS.get(binary, set()))


def needs(row: str, binary: str) -> set[str]:
    if binary in W0_KINDS and row in _W0_NEEDS:
        return _W0_NEEDS[row]
    if row in _MERGE_ROWS:
        return ({"backend_flushes"} if binary in W0_KINDS else {"backend_merges"}) | (NEEDS.get(row, set()) if row.startswith(("extending", "publish")) else set())
    return NEEDS.get(row, set())


class Side:
    """One side's run: its records by command."""

    def __init__(self, records: list[dict]):
        self.records = records

    def all(self, command: str, where: Callable[[dict], bool] | None = None) -> list[dict]:
        return [r for r in self.records if r.get("command") == command and (where is None or where(r))]

    def one(self, command: str, where: Callable[[dict], bool] | None = None) -> dict | None:
        got = self.all(command, where)
        if len(got) > 1:
            raise ValueError(f"{len(got)} {command} records in one run: a run holds one per command (and positions setting)")
        return got[0] if got else None


def _settings(rec: dict | None, key: str = "settings") -> frozenset | None:
    s = (rec or {}).get(key)
    return frozenset(tuple(x) for x in s) if s is not None else None


def _writes_ctx(rec: dict) -> dict:
    inv = rec.get("invalid") or {}
    counted = [v for k, v in (rec.get("readers") or {}).items() if k in ("count", "aggregate")]
    samples = rec.get("samples") or {}
    return {
        "incomplete": inv.get("incomplete"), "wal_not_retained": inv.get("wal_not_retained"), "trace_gaps": inv.get("trace_gaps"),
        "trace_ambiguous": inv.get("trace_ambiguous"),
        "standby_invalid": inv.get("standby_invalid"), "sampler_gaps": inv.get("sampler_gaps"),
        "samples_skipped": samples.get("skipped"), "invalid_samples": samples.get("fraction"),
        "zero_passes": sum(v.get("zero_passes", 0) for v in counted),
    }


def _flush_ctx(*deltas) -> dict:
    """A no-flush row's context: the flushes seen, or the observer absent when one wasn't read."""
    if any(d is None for d in deltas):
        return {"observers_absent": ["backend_flushes (not read)"]}
    return {"flushes": sum(deltas)}


def _median(xs):
    return statistics.median(xs) if xs else None


def _pct(xs, p):
    import numpy as np

    return float(np.percentile(xs, p)) if xs else None


# ---- extractors: (side, binary) -> {case: (value, context, extra)} ----

def _writes(field: str | Callable[[dict], object], where=None, ctx_extra: Callable[[dict], dict] | None = None):
    def get(side: Side, binary: str):
        rec = side.one("writes", where)
        if rec is None:
            return {"": (None, {"missing": "no writes record"}, {})}
        v = field(rec) if callable(field) else rec.get(field)
        ctx = _writes_ctx(rec) | (ctx_extra(rec) if ctx_extra else {})
        return {"": (v, ctx, {"settings": _settings(rec)})}
    return get


def _plain(r: dict) -> bool:
    return not r.get("positions")


def _positions(r: dict) -> bool:
    return bool(r.get("positions"))


def _wal_cases(field: str):
    def get(side: Side, binary: str):
        return {"plain": _writes(field, _plain)(side, binary)[""], "positions": _writes(field, _positions)(side, binary)[""]}
    return get


def _cases_of(fn):
    """A one-case extractor applied per case name: fn(side, binary, case) -> (value, ctx, extra)."""
    def get(side: Side, binary: str, row: tuples.Row):
        return {c: fn(side, binary, c) for c in row.cases}
    get.per_case = True
    return get


def _single(side, binary, case):
    op, analyzer = case.split(":")
    runs = [run for rec in side.all(op) for run in rec.get("runs", [])
            if run.get("analyzer") == analyzer and run.get("op") == op and not run.get("fts")]
    if len(runs) > 1:  # --runs N: the runs after the first are warm; a pair is one cold run per side (R28)
        raise ValueError(f"{len(runs)} {op} runs for {analyzer} in one side's run: R28 pairs one cold run per side per call (--runs 1)")
    if not runs:
        return None, {"missing": f"no {op} run for {analyzer}"}, {}
    run = runs[0]
    ctx = _flush_ctx(run.get("flushes_warmup"), run.get("flushes_timed")) | {"record_invalid": run.get("invalid")}
    if run.get("effective_form_ok") is False:
        ctx["record_invalid"] = f"the analyzer's effective form read back as {run.get('effective_form')!r}"
    return run.get("p50_us"), ctx, {"settings": _settings(run)}


def _sparse(field):
    def fn(side, binary, case):
        rec = side.one("sparse")
        for p in (rec or {}).get("paths", []):
            if str(p.get("paths")) == case:
                return p.get(field), _flush_ctx(p.get("flushes")) | {"record_invalid": p.get("invalid")}, {"settings": _settings(rec)}
        return None, {"missing": f"no sparse run at {case} paths"}, {}
    return fn


def _outcome(stat):
    def fn(side, binary, case):
        rec = side.one("outcomes")
        if rec is None:
            return None, {"missing": "no outcomes record"}, {}
        stmts = [x for v in rec.get("statements", {}).values() for x in v]
        if binary in W0_KINDS:  # R28: W0's flushing statements
            ms = [x["ms"] for x in stmts if (x.get("flushes") or 0) > 0]
            why = None if ms else "no flushing statement in W0's outcome workload"
        else:
            ms = [x["ms"] for x in stmts if (x.get("delta") or {}).get(case, 0) > 0]
            why = None if ms else f"the schedule didn't reach {case}"
        if why:
            return None, {"missing": why}, {}
        return (_pct(ms, 99) if stat == "p99" else max(ms)), {}, {"settings": _settings(rec)}
    return fn


def _waits(path):
    def fn(side, binary, case):
        rec = side.one("waits")
        if rec is None:
            return None, {"missing": "no waits record"}, {}
        r = (rec.get("rows") or {}).get(path) or {}
        if path == "publication" and rec.get("skipped"):
            return None, {"missing": rec["skipped"]}, {}
        ctx = {"record_invalid": f"{path}: over 10% of waiters unconfirmed" if r.get("run_invalid") else None}
        return r.get(f"{case}_ms"), ctx, {"settings": _settings(rec)}
    return fn


def _reader(field, agg=None):
    def fn(side, binary, case):
        rec = side.one("writes", _plain)
        cls = (rec or {}).get("readers", {}).get(case)
        if cls is None:
            return None, {"missing": f"no {case} readers in the run"}, {}
        v = cls.get(field)
        return (agg(v) if agg and v else v), _writes_ctx(rec), {"settings": _settings(rec)}
    return fn


def _heap(side, binary, case):
    cls, which = case.split(":")
    rec = side.one("writes", _plain)
    r = (rec or {}).get("readers", {}).get(cls)
    if r is None:
        return None, {"missing": f"no {cls} readers in the run"}, {}
    ref = rec.get("reference") or {}
    ctx = _writes_ctx(rec) | {"record_invalid": (rec.get("invalid") or {}).get("reference")}
    if not ref.get("complete"):
        ctx["record_invalid"] = ctx["record_invalid"] or "the reference is incomplete"
    # R25: per participant, peak against the reference's peak; live after each query against its retained size
    if which == "peak":
        value = max((p["peak"] for sample in r.get("peaks", []) for p in sample), default=None)
    else:
        value = r.get("heap_live_max")
    base = ref.get("peak") if which == "peak" else ref.get("retained")
    return value, ctx, {"settings": _settings(rec), "base": base}


def _rate(fn_events, fn_exposure):
    def get(rec):
        e, x = fn_events(rec), fn_exposure(rec)
        return None if e is None or x is None else (e, x)
    return get


def _counted(rec, field):
    rs = [v for k, v in (rec.get("readers") or {}).items() if k in ("count", "aggregate")]
    return sum(v.get(field, 0) for v in rs) if rs else None


def _readers_sum(rec, field):
    rs = (rec.get("readers") or {}).values()
    return sum(v.get(field, 0) for v in rs) if rs else None


def _cmd(command: str, field: str | Callable[[dict], object], ctx: Callable[[dict], dict] | None = None, where=None):
    def get(side: Side, binary: str):
        rec = side.one(command, where)
        if rec is None:
            return {"": (None, {"missing": f"no {command} record"}, {})}
        v = field(rec) if callable(field) else rec.get(field)
        return {"": (v, ctx(rec) if ctx else {}, {"settings": _settings(rec)})}
    return get


def _cmd_cases(command: str, fn: Callable[[dict, str], object], ctx: Callable[[dict], dict] | None = None):
    def per(side, binary, case):
        rec = side.one(command)
        if rec is None:
            return None, {"missing": f"no {command} record"}, {}
        return fn(rec, case), ctx(rec) if ctx else {}, {"settings": _settings(rec), "smoke": bool(rec.get("smoke"))}
    return per


def _static_ctx(rec: dict) -> dict:
    return _flush_ctx(rec.get("flushes")) | {"record_invalid": rec.get("invalid")}


def _policy_ctx(rec: dict) -> dict:
    return {"list_invalid": rec.get("list_invalid"), "record_invalid": rec.get("invalid")}


def _vacuum_s(kind):
    return lambda r: _median(((r.get("summary") or {}).get(kind) or {}).get("s") or [])


def _disk_ctx(rec: dict) -> dict:
    return {"record_invalid": None if rec.get("scratch_server_wide") else rec.get("scratch_scope") or "the scratch peak isn't server-wide"}


def _outside(rec: dict):
    s, c = rec.get("scratch_peak"), rec.get("fs_peak_cache")
    return None if s is None or c is None else s + c


def _concurrent(field_each, field_sum, budget: bool):
    def per(side, binary, case):
        rec = side.one("concurrent")
        if rec is None:
            return None, {"missing": "no concurrent record"}, {}
        each = rec.get("each") or []
        v = max((x[field_each] for x in each), default=None) if case == "each" else rec.get(field_sum)
        extra = {"settings": _settings(rec)}
        t = rec.get("tuple")
        if budget and t and writes_tuple(t).merge and binary not in W0_KINDS:  # R28: W0 + maintenance_work_mem each when m on
            extra["budget"] = rec["maintenance_work_mem"] * (1 if case == "each" else len(each))
        return v, {"record_invalid": "incomplete equal work" if rec.get("incomplete") else None}, extra
    return per


def writes_tuple(text: str) -> tuples.Tuple:
    from bench import writes

    return writes.parse_tuple(text)


def _merge_lock(side, binary, case):
    rec, goal = side.one("vacuum"), side.one("writes", _plain)
    if rec is None or goal is None:
        return None, {"missing": "the merge-lock wait reads the vacuum record and the goal run's at-merge p99"}, {}
    kind = {"vacuum": "vacuum", "cic": "cic", "reindex": "reindex"}[case]
    # the base is the goal run's at-merge p99: that run's validity (incomplete equal work too) is the row's
    return ((rec.get("summary") or {}).get(kind) or {}).get("wait_p99_ms"), _writes_ctx(goal), {"settings": _settings(rec), "base": goal.get("at_merge_p99_ms")}


def _at_merge(stat):
    def get(side: Side, binary: str):
        field = f"at_flush_{stat}_ms" if binary in W0_KINDS else f"at_merge_{stat}_ms"  # R28: W0 at-flush
        return _writes(field, _plain)(side, binary)
    return get


def _peak_size(side, binary):
    rec = side.one("writes", _plain)
    if rec is None:
        return {"": (None, {"missing": "no writes record"}, {})}
    return {"": (rec.get("peak_size_abs"), _writes_ctx(rec), {"settings": _settings(rec), "base": rec.get("size_after_vacuum")})}


def _autovacuum(field):
    return _writes(lambda r: (r.get("autovacuum") or {}).get(field), _plain)


def _debt(rec):
    d, after = (rec.get("debt") or {}).get("segments"), rec.get("segments_after_build")
    return None if d is None or after is None else max(0, d - after)


def _standby(field):
    return _writes(lambda r: (r.get("standby") or {}).get(field), _plain)


def _maintenance(side, binary, case):
    if case == "autovacuum":
        rec = side.one("writes", _plain)
        v = ((rec or {}).get("autovacuum") or {}).get("total_s")
        return v, (_writes_ctx(rec) if rec else {"missing": "no writes record"}), {"settings": _settings(rec)}
    rec = side.one("vacuum")
    if rec is None:
        return None, {"missing": "no vacuum record"}, {}
    return _vacuum_s(case)(rec), {}, {"settings": _settings(rec)}


def _firstuse(side, binary, case):
    rec = side.one("firstuse")
    for a in (rec or {}).get("analyzers", []):
        if a.get("analyzer") == case:
            return a.get("median_us"), {}, {"settings": _settings(a)}
    return None, {"missing": f"no firstuse run for {case}"}, {}


def _cpu(side, binary, case):
    rec = side.one("writes", _plain)
    r = (rec or {}).get("readers", {}).get(case)
    if not r or not r.get("statements"):
        return None, {"missing": f"no {case} readers in the run"}, {}
    return sum(r["cpu_ns"]) / r["statements"], _writes_ctx(rec), {"settings": _settings(rec)}


def _none(why: str):
    def get(side, binary, row):
        return {c: (None, {"missing": why}, {}) for c in row.cases}
    get.per_case = True
    return get


def _reader_row(command: str, stat: str):
    """A reader driver's records, one per case: the statistic over the queries the row reads (`reader_release`: every query, no window exists on a
    release build; `extending_readers`: those overlapping a window of the intended kind), invalid as the record says."""
    def fn(side, binary, case):
        recs = side.all(command, lambda r: (r.get("evidence") or {}).get("case") == case)
        if len(recs) != 1:
            return None, {"missing": f"{len(recs)} {command} records for the {case} case"}, {}
        rec = recs[0]
        xs = (rec.get("splits") or {}).get("query") if command == "reader_release" else rec.get("overlapped_us")
        if not xs:
            return None, {"missing": f"the {case} case counted no query"}, {}
        return (_pct(xs, 99.9) if stat == "p999" else max(xs)), {"record_invalid": rec.get("invalid")}, {"settings": _settings(rec), "smoke": bool(rec.get("smoke"))}
    return fn


def _largest_session(sessions: dict | None):
    """The mapped-storage row's statistic: the largest sample over the writer, reader and VACUUM sessions (unlinked bytes included), not the
    writer's last; a record missing a session's samples is missing (C18)."""
    if not sessions or any(not sessions.get(k) for k in ("writer", "reader", "vacuum")):
        return None
    return max(max(v) for v in sessions.values())


def _publish_busy(stat: str):
    def get(side, binary):
        rec = side.one("outcomes")
        xs = ((rec or {}).get("statements") or {}).get("publish_busy") or []
        if rec is None or not xs:
            return {"": (None, {"missing": "no publish_busy statement in the outcome workload"}, {})}
        want = "statement_start" if binary in W0_KINDS else "gate_release"  # head's from the gate's release, W0m's from the statement's start (C18)
        wrong = [x for x in xs if x.get("timed_from") != want]
        ctx = {"record_invalid": f"publish_busy statements timed from {wrong[0].get('timed_from')!r}, not {want!r}"} if wrong else {}
        ms = [x["ms"] for x in xs]
        return {"": ((_pct(ms, 99) if stat == "p99" else max(ms)), ctx, {"settings": _settings(rec)})}
    return get


def _cold(stat):
    def get(side, binary):
        rec = side.one("cold_race")
        if rec is None:
            return {"": (None, {"missing": "no cold_race record"}, {})}
        xs = (rec.get("splits") or {}).get("query") or []
        return {"": ((_pct(xs, 99) if stat == "p99" else max(xs, default=None)), {"record_invalid": rec.get("invalid")}, {"settings": _settings(rec)})}
    return get


_OPS = lambda r, op: next((x for x in (r.get("single_row") or []) if x.get("op") == op), {})

EXTRACT: dict[str, Callable] = {
    "a10_instructions": _none("instruction pairs come from the det harness (det_record)"),
    "create_index_instructions": _none("instruction pairs come from the det harness (det_record)"),
    "reindex_instructions": _none("instruction pairs come from the det harness (det_record)"),
    "create_index_s": _cmd("build", "create_index_s"),
    "reindex_s": _cmd("build", "reindex_s"),
    "single_row_standard": _cases_of(_single),
    "single_row_analyzers": _cases_of(_single),
    "single_row_off": _cases_of(_single),
    "sparse_insert_on": _cases_of(_sparse("insert_p50_us")),
    "sparse_insert_off": _cases_of(_sparse("insert_p50_us")),
    "sparse_read": _cases_of(_sparse("read_p50_us")),
    "txn10_p50_on": _writes("txn10_p50_ms", _plain),
    "txn10_p50_off": _writes("txn10_p50_ms", _plain),
    "achieved_rows_s": _writes("achieved_rows_s", _plain),
    "lateness_p99": _writes("lateness_p99_ms", _plain),
    "incomplete": _writes(lambda r: (1 if r.get("incomplete") else 0, 1), _plain),
    "backlog": _writes(_rate(lambda r: r.get("backlog_rows"), lambda r: (r.get("plan") or {}).get("work_rows")), _plain),
    "at_flush_p99": _writes("at_flush_p99_ms", _plain),
    "at_flush_max": _writes("at_flush_max_ms", _plain),
    "at_merge_p99": _at_merge("p99"),
    "at_merge_max": _at_merge("max"),
    "outcome_p99": _cases_of(_outcome("p99")),
    "outcome_max": _cases_of(_outcome("max")),
    "attempts_refused_errored": _cmd("outcomes", _rate(lambda r: None if r.get("refused") is None else r["refused"] + r["errored"],
                                                       lambda r: r.get("attempts"))),
    "waiting_threshold": _cases_of(_waits("threshold")),
    "waiting_extend": _cases_of(_waits("extend")),
    "waiting_publication": _cases_of(_waits("publication")),
    "index_wal_merge_off_on": _writes("wal_per_row", _plain),
    "index_wal_merge_off_on_positions": _writes("wal_per_row", _positions),
    "index_wal_merge_off_off": _wal_cases("wal_per_row"),
    "index_wal_merge_on_control": _wal_cases("wal_per_row"),
    "index_wal_merge_on_w0": _writes("wal_per_row", _plain),
    "index_wal_merge_on_w0_positions": _writes("wal_per_row", _positions),
    "index_wal_merge_on_w0_off": _wal_cases("wal_per_row"),
    "size_after_vacuum": _writes("size_after_vacuum", _plain),
    "peak_size": _peak_size,
    "outside_peak": _cmd("disk", _outside, _disk_ctx),
    "cache_after_vacuum": _cmd("disk", "cache_after_vacuum"),
    "orphan_files": _cmd("disk", _rate(lambda r: r.get("orphans"), lambda r: r.get("cancelled"))),
    "autovacuum_run_median": _autovacuum("median_s"),
    "autovacuum_total_s": _autovacuum("total_s"),
    "autovacuum_debt": _writes(_debt, _plain),
    "autovacuum_cancellations": _writes(_rate(lambda r: (r.get("autovacuum") or {}).get("cancelled"), lambda r: (r.get("autovacuum") or {}).get("runs")),
                                        _plain),
    "standby_lag_p99": _standby("lag_p99_s"),
    "standby_query_p99": _standby("query_p99_s"),
    "standby_catchup": _standby("catchup_s"),
    "standby_40001": _writes(_rate(lambda r: (r.get("standby") or {}).get("retries_40001"), lambda r: (r.get("standby") or {}).get("query_seconds")),
                             _plain),
    "reader_memory_footprint": _cases_of(_reader("footprint_delta", max)),
    "reader_memory_heap": _cases_of(_heap),
    "reads_qps": _cases_of(_reader("qps")),
    "reads_p99": _cases_of(_reader("p99_ms")),
    "count_retries": _writes(_rate(lambda r: _counted(r, "retries"), lambda r: _counted(r, "statements")), _plain),
    "read_errors": _writes(_rate(lambda r: _readers_sum(r, "errors"), lambda r: _readers_sum(r, "statements")), _plain),
    "plan_time_mean": _writes("plan_time_mean_ms", _plain),
    "copy_rows_s": _cmd("copy", "copy_rows_s"),
    "copy_segments": _cmd("copy", "segments_after_copy"),
    "copy_clear_s": _cmd("copy", "clear_s", lambda r: {"record_invalid": r.get("invalid")}),
    "static_p50": _cases_of(_cmd_cases("static", lambda r, c: (r.get(c) or {}).get("p50_us"), _static_ctx)),
    "static_qps": _cases_of(_cmd_cases("static", lambda r, c: (r.get(c) or {}).get("qps"), _static_ctx)),
    "static_first_query": _cases_of(_cmd_cases("static", lambda r, c: (r.get(c) or {}).get("first_us"), _static_ctx)),
    "vacuum_s": _cmd("vacuum", _vacuum_s("vacuum")),
    "cic_s": _cmd("vacuum", _vacuum_s("cic")),
    "reindex_concurrently_s": _cmd("vacuum", _vacuum_s("reindex")),
    "merge_lock_wait_p99": _cases_of(_merge_lock),
    "widevacuum_cleanup_s": _cmd("widevacuum", "vacuum_s"),
    "widevacuum_segments_left": _cmd("widevacuum", _rate(lambda r: r.get("segments_left"), lambda r: 1)),
    "widevacuum_exclusions_left": _cmd("widevacuum", _rate(lambda r: r.get("exclusions_left"), lambda r: 1)),
    "widevacuum_next_read_p50": _cmd("widevacuum", "read_p50_us"),
    "concurrent_footprint": _cases_of(_concurrent("delta", "summed_delta", budget=True)),
    "widewrite_at_merge_p99": _none("no command runs the wide-schema write run yet (Task 11)"),
    "widewrite_footprint": _none("no command runs the wide-schema write run yet (Task 11)"),
    "mapped_cache_storage": _cmd("disk", lambda r: _largest_session(r.get("mapped_sessions"))),
    "direct_writers_footprint": _cases_of(_concurrent("delta", "summed_delta", budget=False)),
    "direct_wide_footprint": _none("no command runs the wide-schema write run yet (Task 11)"),
    "direct_peak_size": _writes("peak_size_abs", _plain),
    "direct_maintenance_s": _cases_of(_maintenance),
    "firstuse_insert": _cases_of(_firstuse),
    "all_rmgr_wal": _writes("all_wal_per_row", _plain),
    "flush_merge_share_p99": _writes("flush_merge_share_p99", _plain),
    "policy_single_row": _cases_of(_cmd_cases("policy", lambda r, c: _OPS(r, c.split(":")[0]).get(f"{c.split(':')[1]}_us"), _policy_ctx)),
    "policy_static": _cases_of(_cmd_cases("policy", lambda r, c: ((r.get("static") or {}).get(c) or {}).get("p50_us"), _policy_ctx)),
    "reader_cpu": _cases_of(_cpu),
    **{f"extending_reader_{x}": _cases_of(_reader_row("extending_readers", st)) for x, st in (("p999_w0", "p999"), ("max_w0", "max"), ("p999_control", "p999"),
                                                                                              ("max_control", "max"), ("flush_p999", "p999"), ("flush_max", "max"))},
    **{f"reader_release_{x}": _cases_of(_reader_row("reader_release", st)) for x, st in (("p999_w0", "p999"), ("max_w0", "max"), ("p999_control", "p999"),
                                                                                         ("max_control", "max"), ("flush_p999", "p999"), ("flush_max", "max"))},
    "publish_busy_p99": _publish_busy("p99"),
    "publish_busy_max": _publish_busy("max"),
    "outcomes_deterministic": _cmd("outcomes", _rate(lambda r: len(r.get("missing") or []) if r.get("missing") is not None else None, lambda r: 1)),
    "publish_busy_rate": _none("the publication ceiling is judged from run identities (ceiling_members), never one record"),
    "cold_race_p99": _cold("p99"),
    "cold_race_max": _cold("max"),
    "cold_race_unlinked_bytes": _cmd("cold_race", _rate(lambda r: sum(x.get("unlinked_bytes") or 0 for x in (r.get("evidence") or {}).get("reps", [])), lambda r: 1)),
}
assert set(EXTRACT) == set(tuples.ROW), set(EXTRACT) ^ set(tuples.ROW)


def _binary(side: Side) -> str:
    kinds = {r.get("binary") for r in side.records if r.get("binary")}
    if len(kinds) != 1:
        raise ValueError(f"one side's run holds one binary's records, not {sorted(kinds)}")
    return kinds.pop()


_G2 = _writes("g2_p99_ms", _plain)  # G2's goal (insert p99), read from the goal run like any writes row


def observe(records: list[dict], row: tuples.Row) -> dict[str, Obs]:
    """`row`'s observation per key (tuples.keys) from one side's run records (G2 too)."""
    side = Side(records)
    binary = _binary(side)
    fn = _G2 if row is tuples.G2 else EXTRACT[row.name]
    got = fn(side, binary, row) if getattr(fn, "per_case", False) else fn(side, binary)
    out = {}
    for case, (value, ctx, extra) in got.items():
        key = row.name if case == "" else f"{row.name}:{case}"
        if "missing" in ctx:
            out[key] = Obs(None, f"missing: {ctx['missing']}", exposure=row.exposure)
            continue
        ctx = {**ctx, "observers_absent": [*ctx.get("observers_absent", []), *absent(row.name, binary)]}
        why = row.invalid(ctx)
        if why is None and value is None:
            why = "missing: the observer reported nothing"
        out[key] = Obs(value, why, extra.get("base"), extra.get("budget", 0.0), extra.get("settings"), row.exposure, bool(extra.get("smoke")))
    if set(out) != set(tuples.keys(row)):
        raise ValueError(f"{row.name}: observed {sorted(out)}, its keys are {tuples.keys(row)}")
    return out


def summarize(records: list[dict], t: tuples.Tuple) -> dict[str, Obs]:
    """Every row of ROWS that applies to `t`, per key: its observation from one side's run, with its
    exposure and invalid-run reason; missing rows have value None and say why (R28)."""
    out = {}
    for row in tuples.ROWS:
        if row.applies(t):
            out |= observe(records, row)
    return out


# ---- the det harness's instruction pairs (gate.sh judged, gate.sh build) ----

DET_PAIR = re.compile(r"^\s*(\d+)\s+([\d,]+)\s+([\d,]+)\s+[\d.]+\s*$")


def det_record(row: str, text: str, case: str = "", workload: str = "") -> dict:
    """The pairs one det comparison printed (bench/det/ab.py and backend_ab.py: `i A B B/A` per pair,
    A the base and B the head), as a record `members` reads for an instruction row."""
    pairs = [(float(m[2].replace(",", "")), float(m[3].replace(",", ""))) for m in map(DET_PAIR.match, text.splitlines()) if m]
    return {"command": "det", "row": row, "case": case, "workload": workload, "pairs": pairs,
            "invalid": None if pairs else "the det harness printed no pairs"}


# ---- members ----

def _pair(row: tuples.Row, b: Obs | None, h: Obs) -> tuple:
    if row.kind == "zero":  # expected zero: the base is 0 events
        return ((0, 0), h.value if h.valid else None)
    if row.baseline == "self":
        return (h.base if h.valid else None, h.value if h.valid else None)
    if b is None or not b.valid or not h.valid:
        return (None, None)
    if row.baseline == "w0+budget":
        return (b.value + h.budget, h.value)
    return (b.value, h.value)


_POLICY_ROWS = {"policy_single_row", "policy_static"}


def requires(row: tuples.Row, t: tuples.Tuple, baseline: str, side: str) -> dict[str, str]:
    """The tuple settings one side's runs of `row` must read back to stand for `t` against
    `baseline` (N4): the head side `t`'s; the merge-off control `t` with merge off; a W0 side the
    baseline's reuse and the threshold, W0 having neither switch. The threshold is the row's fixed
    one where it has one; W0's side of the threshold policy runs at W0's own 4 MB (R27)."""
    if side == "head":
        u = t
    elif baseline == "control":
        u = tuples.Tuple(t.analyzed, t.reuse, False, t.threshold_mb)
    else:
        u = tuples.Tuple(False, baseline == "w0-reuse-on", False, t.threshold_mb)
    threshold = row.threshold
    if threshold is None and side == "base" and baseline.startswith("w0") and row.name in _POLICY_ROWS:
        threshold = tuples.W0_THRESHOLD
    want = dict(tuples.settings_of(u, threshold=threshold))
    if side == "base" and baseline.startswith("w0"):
        del want["pending_analyzed"], want["merge_on_insert"]
    return want


def _check_settings(key: str, row: tuples.Row, t: tuples.Tuple, baseline: str, side: str, i: int, o: Obs, defaults: dict[str, str],
                    other: Obs | None = None) -> None:
    """Refuses a valid observation whose read-back settings don't stand for its side (N4). A smoke
    policy run's threshold follows its list on both sides, so there the two sides' thresholds must
    only agree."""
    if not o.valid:
        return
    if o.settings is None:
        raise ValueError(f"{key}: {side} run {i} recorded no settings: nothing shows it ran {baseline if side == 'base' else tuples.name_of(t)}")
    got = {k: (defaults.get(k, v) if v == "default" else v) for k, v in o.settings}
    want = requires(row, t, baseline, side)
    if row.name in _POLICY_ROWS and o.smoke:
        want.pop("max_mutable_segment_size")
        if other is not None and other.valid and other.settings is not None:
            theirs = dict(other.settings).get("max_mutable_segment_size")
            if got.get("max_mutable_segment_size") != theirs:
                raise ValueError(f"{key}: smoke policy runs at different thresholds ({got.get('max_mutable_segment_size')} against {theirs}) in pair {i}")
    bad = {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}
    if bad:
        what = "; ".join(f"{k} read back {g!r}, needs {w!r}" + (" (pass the binary's compiled defaults)" if g == "default" else "") for k, (g, w) in sorted(bad.items()))
        role = f"W0 baseline {baseline}" if side == "base" and baseline.startswith("w0") else f"{side} of {tuples.name_of(t)}"
        raise ValueError(f"{key}: {side} run {i} doesn't stand for the {role}: {what}")


def members(base_runs: list[list[dict]], head_runs: list[list[dict]], t: tuples.Tuple, *, role: str, baseline: str, digests: tuples.Digests,
            fsync: bool = False, workload: str = "synthetic", seed: int = 0, rows: list[str] | None = None,
            defaults: dict[str, str] | None = None) -> list[tuples.Member]:
    """The Members of pairs of runs, run i of `base_runs` against run i of `head_runs` (each a list
    of one side's records; interleaved head, base, base, head by the gate): every key of every row
    that applies to `t` and compares against `baseline` in `role` ("control": `base_runs` are the
    merge-off control's runs; "self": the head runs alone). A pair with a missing or invalid side
    is (None, None), so its decision is invalid. Each side's read-back settings must stand for its
    side (`requires`; "default" resolved through `defaults`, the head binary's compiled defaults),
    or the pairing is refused. Settings are the head records' read-back."""
    if baseline != "self" and len(base_runs) != len(head_runs):
        raise ValueError(f"{len(base_runs)} base runs against {len(head_runs)} head runs: a pair is one run per side")
    defaults = defaults or {}
    out = []
    names = tuples.CONTROL_ROWS if role == "control" else tuples.NEIGHBOUR_ROWS if role == "neighbour" else None
    for row in tuples.ROWS:
        if not row.applies(t) or (rows is not None and row.name not in rows) or (names is not None and row.name not in names):
            continue
        if row.kind == "ceiling":  # judged from run identities: ceiling_members
            continue
        if row.cls == "I" or baseline not in tuples.baselines(row, role, t):  # instruction rows: det_members
            continue
        heads = [observe(r, row) for r in head_runs]
        bases = [observe(r, row) for r in base_runs] if row.baseline != "self" and row.kind != "zero" else [None] * len(heads)
        for key in tuples.keys(row):
            for i, (b, h) in enumerate(zip(bases, heads, strict=True)):
                _check_settings(key, row, t, baseline, "head", i, h[key], defaults, b[key] if b else None)
                if b:
                    _check_settings(key, row, t, baseline, "base", i, b[key], {}, h[key])
            pairs = tuple(_pair(row, b[key] if b else None, h[key]) for b, h in zip(bases, heads, strict=True))
            settings = {h[key].settings for h in heads if h[key].settings is not None}
            if len(settings) > 1:
                raise ValueError(f"{key}: the head runs read back different settings")
            out.append(tuples.Member(digests=tuples.member_digests(digests, row.build, baseline), settings=settings.pop() if settings else frozenset(),
                                     workload=workload, seed=seed, baseline=baseline, fsync=fsync, role=role, tuple_=t, row=key, pairs=pairs,
                                     decision=tuples.decide(row, list(pairs))))
    return out


def g2_member(head_runs: list[list[dict]], t: tuples.Tuple, *, digests: tuples.Digests, fsync: bool, workload: str = "synthetic",
              seed: int = 0, defaults: dict[str, str] | None = None) -> tuples.Member:
    """G2's member (insert p99 <= 50 ms, read per fsync setting): each run's p99 against the goal,
    through G2's invalid-run checks like any row (`observe`): a run with incomplete equal work,
    sampler gaps or over 10% invalid samples is (None, None), so the decision is invalid."""
    obs = [observe(r, tuples.G2)["G2"] for r in head_runs]
    for i, o in enumerate(obs):
        _check_settings("G2", tuples.G2, t, "self", "head", i, o, defaults or {})
    pairs = tuple((tuples.G2_MS, o.value) if o.valid else (None, None) for o in obs)
    settings = {o.settings for o in obs if o.settings is not None}
    if len(settings) > 1:
        raise ValueError("G2: the head runs read back different settings")
    return tuples.Member(digests=tuples.member_digests(digests, "release", "self"), settings=settings.pop() if settings else frozenset(),
                         workload=workload, seed=seed, baseline="self", fsync=fsync, role="candidate", tuple_=t, row="G2", pairs=pairs,
                         decision=tuples.decide(tuples.G2, list(pairs)))


def neighbour_records(rec: dict) -> dict[tuple[str, str], list[dict]]:
    """`bench.writepath neighbours`' record as one side's records per neighbour, keyed by (the
    neighbour's tuple name, its option): each sub-record a command record `observe` reads, for
    `members(role="neighbour")` beside the goal run's writes records."""
    if rec.get("command") != "neighbours":
        raise ValueError(f"a neighbours record, not {rec.get('command')!r}")
    out = {}
    for nb in rec["neighbours"]:
        out[(nb["neighbour"], nb["options"])] = [{"binary": rec["binary"], "smoke": rec.get("smoke"), **nb[cmd], "command": cmd}
                                                 for cmd in ("policy", "static", "copy", "vacuum")]
    return out


def det_members(records: list[dict], t: tuples.Tuple, settings: frozenset, *, role: str, baseline: str, digests: tuples.Digests) -> list[tuples.Member]:
    """The Members of instruction rows from det records (already paired by the harness)."""
    out = []
    for rec in records:
        row = tuples.ROW[rec["row"]]
        key = row.name if not rec.get("case") else f"{row.name}:{rec['case']}"
        pairs = tuple(rec["pairs"]) if rec.get("invalid") is None else ((None, None),)
        out.append(tuples.Member(digests=tuples.member_digests(digests, row.build, baseline), settings=settings, workload=rec.get("workload", ""), seed=0,
                                 baseline=baseline, fsync=False, role=role, tuple_=t, row=key, pairs=pairs, decision=tuples.decide(row, list(pairs))))
    return out


# ---- the publication ceiling's run identities (C10, C23) ----


def merge_counters(rec: dict) -> tuple[int, int]:
    """(publish_busy, merges + refused + publish_busy) from a run's raw counter deltas (`merge_counters`: the attempts that reached publication)."""
    c = rec.get("merge_counters")
    if c is None:
        raise ValueError("a ceiling run exports its raw counter deltas as merge_counters")
    return (c["publish_busy"], c["merges"] + c["refused"] + c["publish_busy"])


def ceiling_members(records: list[dict], t: tuples.Tuple, digests: tuples.Digests, *, role: str = "candidate") -> list[tuples.Member]:
    """One Member per run of the publication ceiling, with its `run_id` and the pair ((0, 0), (publish_busy, merges + refused + publish_busy)):
    a record without `run_id` is refused (the identity is the point), an injected record (a holder released on purpose, R29's schedule and the
    outcome workload) is skipped, and a record on another build than `digests.release` carries that build in its identity, so it never counts."""
    row = tuples.ROW["publish_busy_rate"]
    out = []
    for rec in records:
        if rec.get("injected"):
            continue
        if not rec.get("run_id"):
            raise ValueError(f"a ceiling run's record names its run_id (workload, variant, seed, fsync, build, repetition): {rec.get('command')!r} has none")
        rid = tuples.RunId(**rec["run_id"])
        pair = ((0, 0), merge_counters(rec))
        out.append(tuples.Member(digests=tuples.member_digests(digests, row.build, "self"), settings=tuples.settings_of(t, threshold=row.threshold), workload=rid.workload,
                                 seed=rid.seed, baseline="self", fsync=rid.fsync, role=role, tuple_=t, row=row.name, pairs=(pair,),
                                 decision=tuples.decide(row, [pair]), run_id=rid))
    return out
