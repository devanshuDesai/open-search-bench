"""Run records into R28's rows (bench/summary.py; bitbm25 write-path plan, Task 5, fix round 1): every
row has an extractor over the records the commands emit, every R28 invalid condition reaches
Row.invalid from those records, missing stays distinct from zero, and Members come from pairs of
runs. The writes record is assembled from writes.py's own helpers (verdicts, _reader_rows,
autovacuum_summary) with run()'s keys, checked against run()'s source; the writepath records come
from the commands themselves (tests/test_writepath_commands.py) or carry their exact keys."""

import ast
import dataclasses
import inspect

import pytest

from bench import summary, tuples, writes
from bench.tuples import K0, Tuple

ON, OFF = True, False
DIG = tuples.Digests(release="r1", measure="m1", w0="w0", w0m="w0m")
PLAN = {"work_rows": 40, "writers": 2, "batch": 10, "rate": 200, "max_seconds": 900}


def txns(flush_ms=30.0, merges=True, waits=True):
    out = []
    for w in range(2):
        for k in range(2):
            ms = flush_ms if (w, k) == (0, 1) else 2.0
            out.append(writes.Txn(w, k * 0.05, k * 0.05, k * 0.05 + ms / 1000, 10, 1 if (w, k) == (0, 1) else 0,
                                  ({"merges": 1 if (w, k) == (1, 1) else 0, "attempts": 1} if merges else None), 0 if waits else None, 0 if waits else None))
    return out


def reader(cls, statements=100, retries=0, zero=0, errors=0, peaks=(150,), live=(90,), samples=5, invalid=0):
    return {"cls": cls, "k": 0, "pid": 1, "lat": [(0.1, 1.0)] * statements, "errors": errors, "retries": retries, "corrections": 0, "zero_passes": zero,
            "heap": [{"live": x, "peak": x} for x in live], "peaks": [[{"participant": 0, "pid": 1, "peak": p, "live": 1, "len": 1, "complete": True}] for p in peaks],
            "pending": [], "samples": samples, "invalid_samples": invalid, "sample_reasons": {}, "cpu_ns": [0, 10, 10 + 1000 * statements],
            "footprint_baseline": 1000, "footprint_peak": 5000, "mappings": None}


def read_back(binary, tuple_text, threshold=None):
    """The tuple settings settings_read_back gives for an index of `tuple_text` on `binary` (W0 has
    neither switch)."""
    t = writes.parse_tuple(tuple_text)
    out = {k: v for k, v in tuples.settings_of(t, threshold=threshold)}
    if binary in summary.W0_KINDS:
        del out["pending_analyzed"], out["merge_on_insert"]
    return sorted([k, v] for k, v in out.items())


def writes_record(binary="w0", *, tuple_text="off,off,off,4", positions=False, invalid=None, readers=None, reference=None, samples=None, **over):
    """A writes.run record: verdicts() and _reader_rows() as run() calls them, and run()'s own keys."""
    merges = binary not in summary.W0_KINDS and "backend_merges" in tuples.OBSERVERS[binary]
    ticks = [writes.Tick(t=float(k), size=8192 * (100 + 10 * k)) for k in range(3)]
    out = writes.verdicts(txns(merges=merges), plan=PLAN, end_s=0.2, query_qps=800.0, reference_qps=1000.0, ticks=ticks)
    rs = readers if readers is not None else [reader("top10"), reader("count")]
    out.update({
        "command": "writes", "positions": positions, "samples": samples or {"total": 10, "invalid": 0, "fraction": 0.0, "reasons": {}, "skipped": 0},
        "quiesced": {"capture": {"incarnation": -7, "generation": 3, "head": 2 << 16, "tail": 4 << 16 | 120}, "invalid": None, "pause_s": 1.0}, "binary": binary, "build": "measure" if "-m" in binary or binary == "w0m" else "release",
        "tuple": tuple_text, "index": "CREATE INDEX ...", "settings": read_back(binary, tuple_text),
        "build_s": 1.0, "end_s": 0.2, "completed": True, "invalid": invalid or {}, "wal": {}, "wal_per_row": 100.0, "all_wal_per_row": 300.0,
        "debt": {"segments": 9, "pending_bytes": 10, "dead_tuples": 0}, "segments_after_build": 4, "size_after_vacuum": 8192 * 110,
        "autovacuum": writes.autovacuum_summary([writes.AutovacuumRun("completed", 2.0, 1), writes.AutovacuumRun("cancelled", None, None)]),
        "standby": {"lag_p99_s": 0.1, "query_p99_s": 0.01, "caught_up": True, "catchup_s": 0.5, "retries_40001": 1, "query_seconds": 100.0},
        "reference": reference if reference is not None else {"peak": 100, "retained": 60, "complete": True}, "trace": None, "fsync": False,
        "merge_counters": writes.merge_counters([x.merges for x in txns(merges=merges)]),
        "readers": writes._reader_rows(rs, 0.2), "ticks": [x._asdict() for x in ticks], "query_qps": 800.0, "reference_qps": 1000.0, "plan_time_mean_ms": 0.2,
        "observers": sorted(tuples.OBSERVERS[binary]), "plan": PLAN, "mix": {},
    })
    out.update(over)
    return out


def test_writes_record_has_runs_keys():
    """The test's writes record carries exactly the keys writes.run() writes (its out.update and
    verdicts' return), read from their source: the shapes summarize reads are run()'s own."""
    def dict_keys(fn, inside):
        tree = ast.parse(inspect.getsource(fn))
        keys = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == inside and node.args and isinstance(node.args[0], ast.Dict):
                keys |= {k.value for k in node.args[0].keys if isinstance(k, ast.Constant)}
            if inside == "return" and isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
                keys |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        return keys

    run_keys = dict_keys(writes.run, "update") | dict_keys(writes.verdicts, "return")
    assert run_keys == set(writes_record()), run_keys ^ set(writes_record())
    assert {"command", "positions", "samples", "settings", "invalid"} <= run_keys


def test_every_row_extracted_missing_is_not_zero():
    """Every row of ROWS has an extractor; a row with no record is missing (value None, saying why),
    never 0; an observed zero is a value."""
    assert set(summary.EXTRACT) == set(tuples.ROW)
    got = summary.summarize([writes_record()], K0)
    want = {k for r in tuples.ROWS if r.applies(K0) for k in tuples.keys(r)}
    assert set(got) == want
    assert got["copy_rows_s"].value is None and got["copy_rows_s"].invalid.startswith("missing")
    assert got["lateness_p99"].valid
    assert got["incomplete"].value == (0, 1) and got["incomplete"].valid  # an observed zero
    assert got["reads_qps:top10"].valid and got["reads_qps:count"].valid
    assert got["reader_memory_footprint:ordered"].invalid.startswith("missing")  # no ordered readers in the run


def test_invalid_conditions_reach_rows():
    """Each R28 invalid condition, from the key the producing code writes, reaches Row.invalid."""
    def one(records, key, t=K0):
        return summary.observe(records, tuples.row_of(key))[key]

    assert one([writes_record(invalid={"incomplete": True})], "lateness_p99").invalid == "incomplete equal work"
    assert one([writes_record(invalid={"sampler_gaps": "3.0 s to 6.0 s"})], "achieved_rows_s").invalid == "sampler gaps: 3.0 s to 6.0 s"
    assert one([writes_record(samples={"total": 10, "invalid": 2, "fraction": 0.2})], "reads_p99:top10").invalid == "over 10% of samples invalid"
    assert one([writes_record(invalid={"wal_not_retained": True})], "index_wal_merge_off_off:plain").invalid == "the phase's WAL was recycled"
    assert one([writes_record(invalid={"standby_invalid": "a sampler gap"})], "standby_lag_p99").invalid == "standby: a sampler gap"
    measure = "head-m@T7"
    assert one([writes_record(measure, readers=[reader("count", zero=1)])], "count_retries").invalid == "a count statement with 0 passes"
    assert one([writes_record(measure, invalid={"trace_gaps": "generation 4 twice"})], "count_retries").invalid == "trace gaps: generation 4 twice"
    assert one([writes_record(measure, invalid={"trace_ambiguous": "table 1 op 2: aborted after cleanup-end"})], "count_retries").invalid \
        == "trace ambiguous (rerun): table 1 op 2: aborted after cleanup-end"
    assert one([writes_record("w0")], "count_retries").invalid.startswith("observer absent on this binary: measure_count_passes")
    assert one([writes_record(measure, invalid={"reference": "the reference's capture never matched in 3 tries"})], "reader_memory_heap:top10:peak").invalid \
        == "the reference's capture never matched in 3 tries"
    # writepath records, with the keys their commands write
    run = {"op": "insert", "analyzer": "standard", "run": 0, "p50_us": 50.0, "p99_us": 60.0, "statements": 2000, "flushes_warmup": 0, "flushes_timed": 1,
           "effective_form": "x", "effective_form_ok": True, "pending": {}, "invalid": "a flush in a no-flush row: 0 in warm-up, 1 timed", "fts": False,
           "settings": None}
    rec = {"command": "insert", "binary": "w0", "runs": [run]}
    assert one([rec], "single_row_off:insert:standard").invalid == "a flush in a no-flush row"
    rec["runs"] = [{**run, "flushes_timed": None, "flushes_warmup": None, "invalid": "backend_flushes() not observed"}]
    assert one([rec], "single_row_off:insert:standard").invalid.startswith("observer absent")
    policy = {"command": "policy", "binary": "w0", "threshold": 4 << 20, "static": {"warm": None, "fresh": None}, "single_row": [],
              "list_invalid": "the list reached 10 bytes in 2 rows: not 0.9 x 4194304 under 16384 rows", "invalid": "..."}
    assert one([policy], "policy_static:warm").invalid.startswith("the list missed its target")
    waits = {"command": "waits", "binary": "w0m", "rows": {"threshold": {"events": 10, "invalid": 2, "run_invalid": True, "p50_ms": 1.0, "p99_ms": 2.0, "max_ms": 3.0}},
             "skipped": None}
    assert one([waits], "waiting_threshold:p99").invalid == "threshold: over 10% of waiters unconfirmed"
    disk = {"command": "disk", "binary": "head-m@T11", "scratch_peak": 10, "fs_peak_cache": 5, "scratch_server_wide": False, "scratch_scope": "concurrent"}
    assert one([disk], "outside_peak").invalid == "concurrent"
    assert one([{**disk, "scratch_server_wide": True}], "outside_peak").value == 15
    copy = {"command": "copy", "binary": "w0", "copy_rows_s": 1.0, "segments_after_copy": 3, "clear_s": None, "invalid": "autovacuum didn't clear"}
    assert one([copy], "copy_clear_s").invalid == "autovacuum didn't clear" and one([copy], "copy_rows_s").valid


def test_a_setting_is_needed_apart_from_observers():
    """bitbm25.measure_publication_gate is a GUC head's publication schedules set (I16), not an observer: a row
    needing it is absent on a binary that doesn't define it, present on head-m@T11, and W0m's side, timed from
    statement start, needs no gate (review item 5)."""
    for row in ("publish_busy_p99", "publish_busy_max", "outcomes_deterministic"):
        assert "bitbm25.measure_publication_gate" in summary.absent(row, "head-m@T7")
        assert "bitbm25.measure_publication_gate" not in summary.absent(row, "head-m@T11")
    assert summary.absent("publish_busy_p99", "head-m@T11") == [] and summary.absent("publish_busy_p99", "w0m") == []
    assert all("measure_publication_gate" not in n for names in summary.NEEDS.values() for n in names)  # observers only


def test_baselines_of_r28():
    """At-merge rows read W0's at-flush (R28's baseline); peak size against its own after-VACUUM
    size; the merge-lock wait against head's own at-merge p99; the concurrent ceiling with the
    budget added to W0's side when merge_on_insert is on; zero rows against 0."""
    w0, head = writes_record("w0"), writes_record("head@T11", tuple_text="on,on,on,4")
    assert summary.observe([w0], tuples.ROW["at_merge_p99"])["at_merge_p99"].value == w0["at_flush_p99_ms"]
    assert summary.observe([head], tuples.ROW["at_merge_p99"])["at_merge_p99"].value == head["at_merge_p99_ms"] != head["at_flush_p99_ms"]
    ps = summary.observe([head], tuples.ROW["peak_size"])["peak_size"]
    assert (ps.base, ps.value) == (head["size_after_vacuum"], head["peak_size_abs"])
    vac = {"command": "vacuum", "binary": "head@T11", "summary": {k: {"s": [1.0, 2.0, 3.0], "wait_p50_ms": 1.0, "wait_p99_ms": 4.0} for k in ("vacuum", "cic", "reindex")}}
    ml = summary.observe([head, vac], tuples.ROW["merge_lock_wait_p99"])["merge_lock_wait_p99:vacuum"]
    assert (ml.base, ml.value) == (head["at_merge_p99_ms"], 4.0)
    conc = {"command": "concurrent", "binary": "head@T11", "tuple": "on,on,on,4", "each": [{"writer": 0, "delta": 10, "peak": 20, "rows": 100}] * 2,
            "summed_delta": 20, "summed_peak": 40, "maintenance_work_mem": 1000, "incomplete": False, "settings": read_back("head@T11", "on,on,on,4")}
    got = summary.observe([conc], tuples.ROW["concurrent_footprint"])
    assert (got["concurrent_footprint:each"].budget, got["concurrent_footprint:summed"].budget) == (1000, 2000)
    assert summary.observe([{**conc, "incomplete": True}], tuples.ROW["concurrent_footprint"])["concurrent_footprint:each"].invalid == "incomplete equal work"
    m_on = Tuple(ON, ON, ON, 4.0)
    ms = summary.members([[{**conc, "binary": "w0", "tuple": "off,on,off,4", "settings": read_back("w0", "off,on,off,4")}]], [[conc]], m_on,
                         role="candidate", baseline="w0-reuse-on", digests=DIG,
                         rows=["concurrent_footprint"])
    assert [m.pairs for m in ms] == [((1010, 10),), ((2020, 20),)]


def test_members_from_runs():
    """Members pair run i against run i; settings are the head records'; digests follow the build
    convention; a missing or invalid side makes the pair (None, None) and the decision invalid."""
    t = Tuple(ON, ON, OFF, 4.0)
    base = [[writes_record("w0", tuple_text="off,on,off,4")] for _ in range(5)]
    qs = [0.99, 1.0, 1.01, 1.0, 0.995]
    head = [[writes_record("head@T7", tuple_text="on,on,off,4", lateness_p99_ms=w["lateness_p99_ms"] * qs[i]) for w in base[i]] for i in range(5)]
    ms = {m.row: m for m in summary.members(base, head, t, role="candidate", baseline="w0-reuse-on", digests=DIG)}
    m = ms["lateness_p99"]
    assert len(m.pairs) == 5 and all(h == pytest.approx(b * x) for (b, h), x in zip(m.pairs, qs, strict=True))
    assert m.decision.verdict == "pass" and m.settings == tuples.settings_of(t)
    assert m.digests == tuples.Digests(release="r1", measure="", w0="w0", w0m="")
    assert ms["copy_rows_s"].decision.verdict == "invalid"  # no copy record on either side: missing, never a pass
    assert "a10_instructions:query" not in ms  # instruction pairs come from the det harness
    head[2][0]["invalid"] = {"incomplete": True}
    m2 = {m.row: m for m in summary.members(base, head, t, role="candidate", baseline="w0-reuse-on", digests=DIG)}["lateness_p99"]
    assert m2.pairs[2] == (None, None) and m2.decision.verdict == "invalid"
    with pytest.raises(ValueError, match="a pair is one run per side"):
        summary.members(base[:4], head, t, role="candidate", baseline="w0-reuse-on", digests=DIG)
    g2 = summary.g2_member(head, t, digests=DIG, fsync=True)  # run 2 is incomplete: its G2 pair is invalid too (N2)
    assert g2.row == "G2" and g2.pairs[2] == (None, None) and all(b == tuples.G2_MS for i, (b, _) in enumerate(g2.pairs) if i != 2)


def test_det_record():
    """The det harness's printed pairs (`i A B B/A`) as an instruction row's record and Members."""
    text = "0 1,000 1,004 1.0040\n1 1,000 1,003 1.0030\nmedian A 1,000  B 1,003  B/A 1.0030\n"
    rec = summary.det_record("create_index_instructions", text)
    assert rec["pairs"] == [(1000.0, 1004.0), (1000.0, 1003.0)] and rec["invalid"] is None
    assert summary.det_record("create_index_instructions", "nothing")["invalid"]
    ms = summary.det_members([rec], K0, tuples.settings_of(K0), role="preservation", baseline="w0-reuse-off", digests=DIG)
    assert ms[0].row == "create_index_instructions" and ms[0].decision.n == 2


def test_rows_read_their_fixed_threshold():
    """A no-flush row's runs read back 64 MB, not the tuple's threshold: the evidence matches it on
    the row's own threshold."""
    t = Tuple(ON, ON, OFF, 4.0)
    ev = tuples.Evidence(DIG)
    settings = tuples.settings_of(t, threshold=tuples.NO_FLUSH)
    r = tuples.ROW["single_row_standard"]
    m = tuples.Member(digests=tuples.member_digests(DIG, r.build, "w0-reuse-on"), settings=settings, workload="", seed=0, baseline="w0-reuse-on",
                      fsync=False, role="candidate", tuple_=t, row="single_row_standard:insert:standard", pairs=((1.0, 1.0),) * 5,
                      decision=tuples.decide(r, [(1.0, 1.0)] * 5))
    ev.add(m)
    assert ev.get(t, "single_row_standard:insert:standard", "candidate", "w0-reuse-on", False) is m
    assert dataclasses.replace(r, threshold=None).threshold is None


# ---- fix round 2 ----


def test_g2_member_runs_the_invalid_checks():
    """N2: G2's member goes through G2's invalid-run checks like any row. The re-review's stub: four
    head runs with incomplete equal work or sampler gaps gave G2 "pass"; now each pair is invalid."""
    t = Tuple(ON, ON, OFF, 4.0)
    bad = [[writes_record("head@T7", tuple_text="on,on,off,4", invalid=inv)] for inv in
           ({"incomplete": True}, {"sampler_gaps": "3 s to 9 s"}, {"incomplete": True}, {"sampler_gaps": "x"})]
    g2 = summary.g2_member(bad, t, digests=DIG, fsync=False)
    assert g2.pairs == ((None, None),) * 4 and g2.decision.verdict == "invalid"
    good = [[writes_record("head@T7", tuple_text="on,on,off,4")] for _ in range(4)]
    assert summary.g2_member(good, t, digests=DIG, fsync=False).decision.verdict == "pass"
    over = [[writes_record("head@T7", tuple_text="on,on,off,4", samples={"total": 10, "invalid": 2, "fraction": 0.2, "reasons": {}})]] * 4
    assert summary.g2_member(over, t, digests=DIG, fsync=False).decision.verdict == "invalid"


def test_incomplete_invalidates_every_writes_row():
    """N3 (R28): incomplete equal work invalidates every row read from that run, not only the rows
    that declared it; only the incomplete and backlog rows, whose events are the incompleteness,
    stay. On either side: an incomplete W0 run doesn't pair as equal work."""
    for recs, t in (([writes_record("head-m@T7", invalid={"incomplete": True})], K0),
                    ([writes_record("head@T11", tuple_text="on,on,on,4", invalid={"incomplete": True})], Tuple(ON, ON, ON, 4.0)),
                    ([writes_record("w0", invalid={"incomplete": True})], K0)):
        got = summary.summarize(recs, t)
        valid = {k.split(":")[0] for k, o in got.items() if o.valid}
        assert valid <= {"incomplete", "backlog"}, valid
        writes_keys = {k for k, o in got.items() if o.invalid == "incomplete equal work"}
        assert {"size_after_vacuum", "reader_memory_footprint:top10", "standby_lag_p99", "all_rmgr_wal", "read_errors", "plan_time_mean"} <= writes_keys
    t = Tuple(ON, ON, OFF, 4.0)
    base = [[writes_record("w0", tuple_text="off,on,off,4", invalid={"incomplete": True} if i == 1 else None)] for i in range(5)]
    head = [[writes_record("head@T7", tuple_text="on,on,off,4")] for _ in range(5)]
    ms = {m.row: m for m in summary.members(base, head, t, role="candidate", baseline="w0-reuse-on", digests=DIG)}
    for key in ("reader_memory_footprint:top10", "standby_lag_p99", "count_retries", "lateness_p99"):
        assert ms[key].pairs[1] == (None, None) and ms[key].decision.verdict == "invalid", key


def test_members_refuse_settings_that_dont_stand_for_the_side():
    """N4: each side's read-back settings must stand for its side, or the pairing is refused. The
    re-review's stub: base records at reuse off and 8 MB passed as "w0-reuse-on" for a 4 MB tuple.
    A head side whose settings aren't the tuple's is refused too; "default" resolves through the
    head binary's compiled defaults; W0's side of the threshold policy runs at W0's own 4 MB."""
    t = Tuple(ON, ON, OFF, 4.0)
    wrong = [[writes_record("w0", tuple_text="off,off,off,8")] for _ in range(5)]
    head = [[writes_record("head@T7", tuple_text="on,on,off,4")] for _ in range(5)]
    with pytest.raises(ValueError, match=r"base run 0 doesn't stand for the W0 baseline w0-reuse-on: bitbm25.enable_pending_reuse read back 'off'"):
        summary.members(wrong, head, t, role="candidate", baseline="w0-reuse-on", digests=DIG)
    right = [[writes_record("w0", tuple_text="off,on,off,4")] for _ in range(5)]
    assert summary.members(right, head, t, role="candidate", baseline="w0-reuse-on", digests=DIG)
    off = [[writes_record("w0", tuple_text="off,off,off,4")] for _ in range(5)]
    assert summary.members(off, head, t, role="candidate", baseline="w0-reuse-off", digests=DIG)
    not_t = [[writes_record("head@T7", tuple_text="on,on,on,4")] for _ in range(5)]
    with pytest.raises(ValueError, match="head run 0 doesn't stand for the head of"):
        summary.members(right, not_t, t, role="candidate", baseline="w0-reuse-on", digests=DIG)
    optionless = [[writes_record("head@T7", tuple_text="on,on,off,4",
                                 settings=[[k, "default" if k in ("pending_analyzed", "merge_on_insert") else v] for k, v in read_back("head@T7", "on,on,off,4")])]
                  for _ in range(5)]
    with pytest.raises(ValueError, match="compiled defaults"):
        summary.members(right, optionless, t, role="candidate", baseline="w0-reuse-on", digests=DIG)
    assert summary.members(right, optionless, t, role="candidate", baseline="w0-reuse-on", digests=DIG,
                           defaults={"pending_analyzed": "true", "merge_on_insert": "false"})
    t8 = Tuple(ON, ON, OFF, 8.0)

    def policy(binary, tuple_text, threshold):
        return {"command": "policy", "binary": binary, "smoke": False, "threshold": threshold, "list_invalid": None, "invalid": None,
                "settings": read_back(binary, tuple_text, threshold),
                "static": {c: {"p50_us": 10.0} for c in ("warm", "fresh")},
                "single_row": [{"op": op, "p50_us": 5.0, "p99_us": 9.0} for op in ("insert", "update", "upsert")]}

    heads = [[policy("head@T7", "on,on,off,8", 8 << 20)]] * 5
    with pytest.raises(ValueError, match="max_mutable_segment_size read back '8388608', needs '4194304'"):
        summary.members([[policy("w0", "off,on,off,8", 8 << 20)]] * 5, heads, t8, role="candidate", baseline="w0-reuse-on", digests=DIG,
                        rows=["policy_static"])
    ms = summary.members([[policy("w0", "off,on,off,8", 4 << 20)]] * 5, heads, t8, role="candidate", baseline="w0-reuse-on", digests=DIG,
                         rows=["policy_static", "policy_single_row"])
    assert ms and all(m.decision.verdict != "invalid" for m in ms)
    smoke = lambda b, tt, thr: {**policy(b, tt, thr), "smoke": True}  # the smoke list sets both sides' threshold
    assert summary.members([[smoke("w0", "off,on,off,8", 222_223)]] * 5, [[smoke("head@T7", "on,on,off,8", 222_223)]] * 5, t8, role="candidate",
                           baseline="w0-reuse-on", digests=DIG, rows=["policy_static"])
    with pytest.raises(ValueError, match="smoke policy runs at different thresholds"):
        summary.members([[smoke("w0", "off,on,off,8", 4 << 20)]] * 5, [[smoke("head@T7", "on,on,off,8", 222_223)]] * 5, t8, role="candidate",
                        baseline="w0-reuse-on", digests=DIG, rows=["policy_static"])


def test_publication_waits_w0_side_needs_no_merges():
    """N7: W0's side of the publication waits has no merges to read, as with the at-merge rows: it
    needs the waits observers only, never backend_merges. W2: the W0m record as cmd_waits writes it
    today skips publication (it runs only with merge_on_insert and backend_merges, from Task 10), so
    W0's side is missing for that reason, never for an absent observer."""
    assert summary.needs("waiting_publication", "w0m") == {"measure_waits", "measure_hold_structure_lock"}
    assert "backend_merges" in summary.needs("waiting_publication", "head-m@T11")
    empty = {"events": 0, "invalid": 0, "run_invalid": False, "p50_ms": None, "p99_ms": None, "max_ms": None}
    waited = {"events": 10, "invalid": 0, "run_invalid": False, "p50_ms": 1.0, "p99_ms": 2.0, "max_ms": 3.0}
    rec = {"command": "waits", "binary": "w0m", "settings": read_back("w0m", "off,on,off,4"),
           "events": [{"path": p, "start": 0.0, "completion": 1.0, "release": 0.5, "confirmed": True, "acquired_us": 10}
                      for p in ("threshold", "extend") for _ in range(10)],
           "rows": {"threshold": waited, "extend": waited, "publication": empty},
           "skipped": "publication: needs merge_on_insert and backend_merges (Task 10)", "invalid": None}
    got = summary.observe([rec], tuples.ROW["waiting_publication"])
    assert {o.invalid for o in got.values()} == {"missing: publication: needs merge_on_insert and backend_merges (Task 10)"}, got
    for path in ("threshold", "extend"):
        assert all(o.valid for o in summary.observe([rec], tuples.ROW[f"waiting_{path}"]).values())


def test_single_row_refuses_several_runs():
    """N9: with --runs N > 1 the runs after the first are warm and R28 pairs one cold run per side
    per call, so summary refuses several matching runs instead of reading the first."""
    run = {"op": "insert", "analyzer": "standard", "p50_us": 5.0, "flushes_warmup": 0, "flushes_timed": 0, "settings": [], "invalid": None}
    rec = {"command": "insert", "binary": "w0", "runs": [run, {**run, "p50_us": 4.0}]}
    with pytest.raises(ValueError, match="2 insert runs for standard in one side's run"):
        summary.observe([rec], tuples.ROW["single_row_standard"])
    assert summary.observe([{**rec, "runs": [run]}], tuples.ROW["single_row_standard"])["single_row_standard:insert:standard"].valid
