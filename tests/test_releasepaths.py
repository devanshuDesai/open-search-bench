"""bench.releasepaths against a stateful stand-in server (tests/pgsim.py): each case reaches its
path, records the evidence its contract names, and a run that doesn't show the path (or has too few
observations) is invalid, never a pass (Task 10 Step 4; Codex findings 15 and 17)."""

import os
import sys
import threading
import types

import psycopg
import pytest

sys.path.insert(0, os.path.dirname(__file__))

from pgsim import Sim, SimConn

from bench import releasepaths, writepath, writes


def run(monkeypatch, case, sim=None, *extra, smoke=True, binary="t9", tuple_="off,off,off,4"):
    sim = sim or Sim(binary)
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: SimConn(sim, name))
    a = writepath.parse(["release_paths", "--dsn", "fake", "--out", "/dev/null", *(["--smoke"] if smoke else []), "--binary", binary, "--tuple", tuple_,
                         "--case", case, *extra])
    ctx = writepath.Ctx(a)
    return ctx, sim, writepath.HANDLERS["release_paths"](ctx)


def test_insert_splits_by_growth_and_is_valid(monkeypatch):
    ctx, sim, rec = run(monkeypatch, "insert")
    assert rec["invalid"] is None, rec["problems"]
    n = {s: len(v) for s, v in rec["splits"].items()}
    reps = rec["evidence"]["reps"]
    assert len(reps) == 2 and n["tail"] >= 60 and n["new_page"] >= 60  # two fresh fixtures of at least 30 of each
    assert all(e["flushes"] == 0 and e["segments"] == 0 and e["growth_blocks"] == e["new_page_growth"] and e["pending_rows"] == e["statements"] for e in reps)
    assert sum(e["new_page"] for e in reps) == n["new_page"]
    assert dict(ctx.settings)["max_mutable_segment_size"] == str(writepath.NO_FLUSH)


def test_insert_with_a_flush_or_a_stale_index_is_invalid(monkeypatch):
    ctx, sim, rec = run(monkeypatch, "insert")

    def bad(**kw):
        reps = [dict(rec["evidence"]["reps"][0], **kw)] + rec["evidence"]["reps"][1:]
        return releasepaths.check(dict(rec, evidence={"reps": reps}))

    assert any("pending list alone" in p for p in bad(flushes=1))
    assert any("file grew" in p for p in bad(growth_blocks=rec["evidence"]["reps"][0]["growth_blocks"] + 3))
    assert any("fresh index" in p for p in bad(start={"segments": 2, "pending_rows": 0}))
    assert any("other than 0 or 1" in p for p in bad(other_growth=2))
    assert any("pending.rows" in p for p in bad(pending_rows=1))


def test_insert_undersized_is_invalid_never_a_pass(monkeypatch):
    p = releasepaths.params("insert", True)
    monkeypatch.setattr(releasepaths, "params", lambda name, smoke: {**p, "cap": 40})
    _, _, rec = run(monkeypatch, "insert")
    assert rec["invalid"] and "undersized" in rec["invalid"]


@pytest.mark.parametrize("case,lo,hi", [("flush_small", 1, 8), ("flush_large", 65, None)])
def test_flush_cases_derive_pages_from_the_byte_delta(monkeypatch, case, lo, hi):
    sim = Sim(ratio=0.4)
    ctx, sim, rec = run(monkeypatch, case, sim)
    fl = rec["evidence"]["flushes"]
    assert len(fl) == len(rec["splits"]["flush"]) == releasepaths.params(case, True)["need"]["flush"]
    assert all(f["segments_delta"] == 1 and f["pages"] >= lo and (hi is None or f["pages"] <= hi) for f in fl), fl[:2]
    assert rec["invalid"] is None, rec["problems"]
    assert rec["evidence"]["pages_range"] == [lo, hi]


def test_flush_small_with_big_claims_is_invalid(monkeypatch):
    _, _, rec = run(monkeypatch, "flush_small", Sim(ratio=3.0))  # segments 3x the pending bytes: over eight pages
    assert rec["invalid"] and "outside the contract" in rec["invalid"]
    _, _, rec = run(monkeypatch, "flush_large", Sim(ratio=0.02))  # tiny segments: under 64 pages
    assert rec["invalid"] and "outside the contract" in rec["invalid"]


def test_pending_flush_overflow_needs_a_list_over_1000_pages(monkeypatch):
    _, sim, rec = run(monkeypatch, "pending_flush_overflow")
    assert rec["invalid"] is None, rec["problems"]
    reps = rec["evidence"]["reps"]
    assert len(reps) == len(rec["splits"]["flush"]) == 20
    assert all(r["pending_bytes_before"] > 1000 * 8192 and r["pending_rows_after"] == 0 and r["segments_delta"] == 1 and r["flushes"] == 1 for r in reps)
    bad = dict(rec, evidence={"reps": [dict(reps[0], pending_bytes_before=100)]})
    assert any("not over 1000 pages" in p for p in releasepaths.check(bad))


def test_vacuum_noop_generation_unchanged(monkeypatch):
    _, _, rec = run(monkeypatch, "vacuum_noop")
    assert rec["invalid"] is None and len(rec["splits"]["vacuum"]) == 20
    assert all(r["segments_delta"] == 0 and r["claims_delta"] == 0 for r in rec["evidence"]["reps"])
    bad = dict(rec, evidence={"reps": [dict(rec["evidence"]["reps"][0], segments_delta=1)]})
    assert any("changed the index" in p for p in releasepaths.check(bad))


def test_vacuum_noop_spreads_its_vacuums_over_server_starts(monkeypatch):
    """Task 10 U9: a no-op VACUUM (about 85 us) sat 2-3% higher or lower for a whole server start: twenty backends of one start
    shared its level, so 100,000 VACUUMs on one start, or 20,000 over twenty backends of one, still read A/A noise 0.025-0.035
    against tau 0.02. Twenty starts of 1,000 (8 s) read 0.013 and 0.022, the machine's state still moving whole runs; forty
    starts of 2,000 (20 s) read 0.010 (u9x-noop40). The first ~400 VACUUMs after the setup ran up to 120 us, so each start
    warms up before it is timed. The case stops and starts its server between stretches."""
    full = releasepaths.params("vacuum_noop", False)
    assert full["starts"] >= 40 and full["warmup"] >= 400 and full["need"]["vacuum"] == 2000 * full["starts"]
    calls = []
    monkeypatch.setattr(releasepaths, "_pg_ctl", lambda *a: calls.append(a[0]))
    small = {**releasepaths.params("vacuum_noop", True), "need": {"vacuum": 20}, "starts": 4, "warmup": 3, "check_every": 5}
    monkeypatch.setattr(releasepaths, "params", lambda name, smoke: small)
    _, _, rec = run(monkeypatch, "vacuum_noop")
    assert rec["invalid"] is None, rec["problems"]
    assert calls == ["stop", "start"] * 3
    assert len(rec["splits"]["vacuum"]) == 20 and [r["start"] for r in rec["evidence"]["reps"]] == [0, 1, 2, 3]


def test_flushing_cases_make_their_wal_before_timing(monkeypatch):
    """Task 10 U9 (test_release_paths_run_without_checkpoints): flush_small and insert make their WAL segments, and a
    CHECKPOINT recycles them, before any statement of the case."""
    for case in ("flush_small", "insert"):
        _, sim, rec = run(monkeypatch, case)
        assert rec["invalid"] is None, rec["problems"]
        first = [e for e in sim.events if e[0] == "rp-wal"]
        assert [verb for _, verb, _ in first] == ["DO", "CHECKPOINT"] and "1..2 LOOP" in first[0][2]
        assert sim.events[:2] == first, sim.events[:3]
    assert releasepaths.params("flush_small", False)["wal_segments"] == releasepaths.params("insert", False)["wal_segments"] == 32
    assert not releasepaths.params("flush_large", False)["wal_segments"]


def test_bulk_delete_runs_180_repetitions():
    """Task 10 U9: a bulk delete's VACUUM took either about 930 us or 1,150-1,700 us (its table's btree, since removed:
    test_bulk_delete_tables_have_no_btree), and the run's p50 is the fast one only while fewer than half its repetitions are slow.
    At 60 repetitions (22 s) a run could sit inside one slow stretch: the first run after an idle minute read p50 +30% in
    three probes of three, and the A/A sets read 0.031 and over. At 180 (about 75 s) no stretch covered half a run, and the
    A/A set read 0.0145 with mediaanalysisd busy for its last pair (u9x-bulk180)."""
    for case in ("bulk_delete_warm", "bulk_delete_cold"):
        assert releasepaths.params(case, False)["need"]["vacuum"] == 180


@pytest.mark.parametrize("case", ["bulk_delete_warm", "bulk_delete_cold"])
def test_bulk_delete_tables_have_no_btree(monkeypatch, case):
    """Task 10 U9: the timed VACUUM vacuums every index of the table, and with the id column's primary key its btree's
    VACUUM (core's, the same on both sides) took about 200 of the statement's 930 us and carried its slow mode: one
    uninstrumented sleep of 200-500 us in 10-40% of the repetitions, more of them as the run went on (u9x-bulkru,
    u9x-bulkwait). Without it, the heap alone read p50 664-681 us and heap and bitbm25 733-737 (u9x-bulkheap2,
    u9x-bulknopk), the slow share 1-14% and flat through the run. The table keeps its id column, unkeyed; other cases keep
    their key."""
    _, sim, rec = run(monkeypatch, case)
    assert rec["invalid"] is None, rec["problems"]
    made = [sql for _, verb, sql in sim.events if verb == "CREATE" and sql.startswith("CREATE TABLE")]
    assert made and not any("PRIMARY KEY" in sql for sql in made), made[:2]
    _, sim, _ = run(monkeypatch, "insert")
    assert any(sql.startswith("CREATE TABLE") and "PRIMARY KEY" in sql for _, _, sql in sim.events)


@pytest.mark.parametrize("case", ["bulk_delete_warm", "bulk_delete_cold"])
def test_bulk_delete_excluded_delta_is_the_deleted_rows(monkeypatch, tmp_path, case):
    cache = tmp_path / "bitbm25_cache" / "x"
    cache.mkdir(parents=True)
    (cache / "seg").write_text("x")
    sim = Sim(data_dir=str(tmp_path))
    _, _, rec = run(monkeypatch, case, sim)
    assert len(rec["splits"]["vacuum"]) == 20
    reps = rec["evidence"]["reps"]
    assert all(r["excluded_delta"] == r["deleted"] == 10 for r in reps), reps[:2]
    if case.endswith("cold"):
        assert all(r["pending_rows_before"] == 1000 and r["pending_rows_after"] == 0 and r["cache_files_before_vacuum"] == 0 for r in reps)
        assert not list(cache.iterdir())  # the cache files were removed
    assert rec["invalid"] is None, rec["problems"]
    bad = dict(rec, evidence=dict(rec["evidence"], reps=[dict(reps[0], excluded_delta=0)]))
    assert any("excluded +0" in p for p in releasepaths.check(bad))


def test_min_obs_are_the_quantiles_minimum():
    assert releasepaths.MIN_OBS == {"p50": 20, "p99": 1000, "p999": 10_000}
    for case, splits in releasepaths.NEED.items():
        for split, q in splits.items():
            assert releasepaths.params(case, False)["need"][split] >= releasepaths.MIN_OBS[q], (case, split)


def test_insert_runs_thirty_repetitions_a_run():
    """Task 10 U9: at 10 repetitions (4 s a run) one run in ten moved its p99 by 5-15% (a second-long drive or scheduler
    episode inside a 4 s run), so the A/A sets read p99 noise 0.05-0.15 against tau 0.03 in four campaigns; at 30 (15 s,
    about 25 WAL segments, under the 33 that start a checkpoint at max_wal_size 1GB) the A/A set read 0.017 and 0.028
    (u9x-reps30), though a set that meets a longer episode still reads more (t10-final-5). More than 30 would checkpoint inside
    some runs and not others."""
    p = releasepaths.params("insert", False)
    assert p["reps"] == 30 and p["reps"] * p["need"]["tail"] == 30_000 and p["cap"] >= 15 * p["need"]["tail"]


def test_vacuum_merge_must_lower_the_segment_count(monkeypatch):
    _, _, rec = run(monkeypatch, "vacuum_merge")
    assert rec["invalid"] is None and len(rec["splits"]["vacuum"]) == 20
    assert all(r["segments_before"] == 6 and r["segments_after"] == 1 and r["generation_delta"] == 2 for r in rec["evidence"]["reps"])
    bad = dict(rec, evidence={"reps": [dict(rec["evidence"]["reps"][0], segments_after=6)]})
    assert any("didn't merge" in p for p in releasepaths.check(bad))


def test_flush_concurrent_counts_each_sessions_own_flushes(monkeypatch):
    _, _, rec = run(monkeypatch, "flush_concurrent")
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert len(e["sessions"]) == 4 and all(s["flushes"] == len(s["us"]) >= 30 for s in e["sessions"])
    assert sum(s["flushes"] for s in e["sessions"]) == e["segments_delta"]
    assert len(rec["splits"]["flush"]) == sum(len(s["us"]) for s in e["sessions"])
    bad = dict(rec, evidence=dict(e, segments_delta=e["segments_delta"] + 1))
    assert any("sum to" in p for p in releasepaths.check(bad))
    short = dict(e, sessions=[dict(e["sessions"][0], us=e["sessions"][0]["us"][:5])] + e["sessions"][1:])
    assert any("fell short" in p for p in releasepaths.check(dict(rec, evidence=short)))


def test_flush_fragmented_keeps_the_live_segments_apart_and_reuses_free_runs(monkeypatch):
    _, _, rec = run(monkeypatch, "flush_fragmented")
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert e["merged_away"] == 0 and e["segments_after_vacuum"] >= e["min_segments"] and e["free_runs"] is None  # a release build can't read them: the twin's
    assert e["free_runs_source"] == "file" and e["meta_free_runs"] is None and e["meta_free_runs_end"] is None  # nor can t9's index_info
    assert e["twin"].startswith("measure_manifest_state")
    assert all(f["growth_blocks"] < f["pages"] for f in e["flushes"])
    bad = dict(rec, evidence=dict(e, merged_away=3))
    assert any("stay apart" in p for p in releasepaths.check(bad))
    bad = dict(rec, evidence=dict(e, flushes=[dict(e["flushes"][0], growth_blocks=7)] + e["flushes"][1:]))
    assert any("reused" in p for p in releasepaths.check(bad))
    bad = dict(rec, evidence=dict(e, free_runs=3, free_runs_end=3))  # a measure twin's reading: judged as the twin (check_twin)
    assert any("free runs 3 at the start" in p for p in releasepaths.check_twin(bad))


def test_vacuum_recycle_needs_the_flush_after_it_to_reuse_pages(monkeypatch):
    _, _, rec = run(monkeypatch, "vacuum_recycle")
    assert rec["invalid"] is None, rec["problems"]
    bad = dict(rec, evidence={"reps": [dict(rec["evidence"]["reps"][0], growth_after=9)]})
    assert any("reused recycled" in p for p in releasepaths.check(bad))


def test_claim_contracts_read_abandoned_claims_not_cancellations():
    ok = {"abandoned_before": 9, "want": 8, "cancelled": 100, "want_cancelled": 100, "attempts": 300, "claims_after": 0}
    rec = {"case": "vacuum_reclaim", "evidence": {"reps": [ok]}}
    assert releasepaths.check(rec) == []
    assert any("abandoned claims" in p for p in releasepaths.check({"case": "aftermath", "evidence": {"reps": [dict(ok, abandoned_before=2, want=8)]}}))
    assert any("not 0" in p for p in releasepaths.check({"case": "aftermath", "evidence": {"reps": [dict(ok, claims_after=2)]}}))
    assert any("cancelled flushes" in p for p in releasepaths.check({"case": "aftermath", "evidence": {"reps": [dict(ok, cancelled=40)]}}))
    frag = {"merged_away": 0, "segments_after_vacuum": 2800, "min_segments": 2800, "free_runs": None, "min_free_runs": 1400, "claims_before": 3, "want_claims": 8,
            "pages_range": [1, 8], "flushes": [], "untimed_flush": {"generation_delta": 1, "segments_delta": 1, "pending_rows": 0}}
    assert any("abandoned claims before timing" in p for p in releasepaths.check({"case": "fragmented_in_flight", "evidence": frag}))
    assert releasepaths.check({"case": "fragmented_in_flight", "evidence": dict(frag, claims_before=9)}) == []


def test_cold_race_removes_the_cache_after_reading_settings_and_needs_the_merge(monkeypatch, tmp_path):
    cache = tmp_path / "bitbm25_cache" / "x"
    cache.mkdir(parents=True)
    sim = Sim(data_dir=str(tmp_path), merge_at=2, delay=0.03, cold_builds=True)
    seen = []
    orig = releasepaths._remove_cache
    monkeypatch.setattr(releasepaths, "_remove_cache", lambda d: (seen.append([e for e in sim.events if e[1] in ("SELECT",) and "index_info" in e[2]]), orig(d))[1])
    (cache / "f").write_text("x")
    _, _, rec = run(monkeypatch, "cold_race", sim)
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert len(e["reps"]) == 5 and all(r["segments_before"] == 2 and r["segments_after"] == 1 and r["cache_files_at_start"] == 0 for r in e["reps"])
    assert len(rec["splits"]["query"]) == 40 and all(seen)  # index_info (the settings and state) ran before every removal
    no_merge = dict(rec, evidence=dict(e, reps=[dict(e["reps"][0], segments_after=2)] + e["reps"][1:]))
    assert any("2 -> 2" in p for p in releasepaths.check(no_merge))
    warm = dict(rec, evidence=dict(e, reps=[dict(e["reps"][0], cache_files_at_start=3)] + e["reps"][1:]))
    assert any("cache files left" in p for p in releasepaths.check(warm))


def test_recovered_repair_contract_wants_a_verified_gap_and_its_closure():
    ok = {"gap_pages": 45, "min_gap": 8, "size_before_truncate": 3_563_520, "blocks_before": 389, "blocks_after": 483, "flushes": 1, "gap_source": "file",
          "meta_blocks_before": None}  # t9's form: its index_info has no blocks
    rec = {"case": "recovered_repair", "evidence": {"reps": [ok]}}
    assert releasepaths.check(rec) == []
    bad = lambda **kw: releasepaths.check({"case": "recovered_repair", "evidence": {"reps": [dict(ok, **kw)]}})
    assert any("gap of 3 pages" in p for p in bad(gap_pages=3))
    assert any("wasn't short" in p for p in bad(blocks_before=435))  # the file came back at its old length: no gap
    assert any("wasn't closed" in p for p in bad(blocks_after=400))
    assert any("not once" in p for p in bad(flushes=0))  # the first INSERT didn't allocate: a restart after flushes proves nothing (finding 16)


class Recorded:
    """An observer answering index_info with a recorded result."""

    def __init__(self, info):
        self.info = info

    def execute(self, sql, args=None):
        return types.SimpleNamespace(fetchone=lambda: (self.info,))


# head's index_info for a recovered index: inspect.rs:283's metapage with fix 1's `blocks` (meta.blocks) and `free_runs` (the free list's
# runs, m.free.runs().len(); 7 is what bitbm25-wp cf5d47c's index_info_reports_blocks reads after test_fragment_free(7)) as its last keys
HEAD_INFO = {"generation": 7, "segments": {"count": 3, "rows": 2000, "excluded": 0, "bytes": 90_000}, "pending": {"rows": 900, "bytes": 1_000_000,
             "max_mutable_segment_size": 1_048_576}, "metapage": {"claims": 0, "bytes": 140, "capacity": 8140, "blocks": 435, "free_runs": 7},
             "cache": {"files": 3, "bytes": 12_288}}


def test_recovered_repair_judges_the_gap_against_meta_blocks(monkeypatch):
    """Finding 16 (review M6): the first allocation repairs the file up to the metapage's `blocks`, which a cancelled pre-extension can
    leave below the file's length before the truncation, so where index_info carries metapage.blocks (head, fix 1) the gap is meta.blocks
    less the file's pages when the server came back, and its closure the file reaching meta.blocks. t9's index_info has no blocks: its gap
    is the file's length before the truncation, as before, and a head build without the column is refused."""
    obs = Recorded(HEAD_INFO)
    monkeypatch.setattr(releasepaths, "Observer", Recorded)
    assert releasepaths.snap(obs, "i")["meta_blocks"] == 435
    assert releasepaths.gap_source("head@T11", releasepaths.snap(obs, "i")) == "meta"
    no_blocks = Recorded({**HEAD_INFO, "metapage": {k: v for k, v in HEAD_INFO["metapage"].items() if k != "blocks"}})
    assert releasepaths.snap(no_blocks, "i")["meta_blocks"] is None and releasepaths.gap_source("t9", releasepaths.snap(no_blocks, "i")) == "file"
    with pytest.raises(SystemExit, match="metapage.blocks"):
        releasepaths.gap_source("head@T11", releasepaths.snap(no_blocks, "i"))
    ok = {"gap_pages": 45, "min_gap": 8, "size_before_truncate": 445 * 8192, "blocks_before": 390, "blocks_after": 435, "flushes": 1,
          "meta_blocks_before": 435, "gap_source": "meta"}
    rec = lambda **kw: {"case": "recovered_repair", "evidence": {"reps": [dict(ok, **kw)]}}
    assert releasepaths.check(rec()) == []  # the file's last 10 pages past meta.blocks (a cancelled pre-extension) are no part of the gap
    assert any("5 pages short of meta.blocks 395" in p for p in releasepaths.check(rec(meta_blocks_before=395)))  # 55 pages by file length
    assert any("not back to meta.blocks 435" in p for p in releasepaths.check(rec(blocks_after=430)))
    t9 = dict(ok, gap_source="file", meta_blocks_before=None, blocks_after=445)
    assert releasepaths.check({"case": "recovered_repair", "evidence": {"reps": [t9]}}) == []


def test_recovered_repair_needs_the_server_it_restarts(monkeypatch):
    monkeypatch.delenv("PG_BIN", raising=False)
    with pytest.raises(SystemExit, match="restarts the server"):
        releasepaths._pg_ctl("stop", "-m", "fast")


def test_merge_on_classifies_each_flushing_statement_from_its_own_counters(monkeypatch):
    ctx, sim, rec = run(monkeypatch, "merge_on", binary="head@T11", tuple_="off,off,on,4")
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert e["flushes"] == 120 and e["classes"] == {"merged": 60, "not_merged": 60} and e["merged_publications"] == 60 and not e["others"]
    assert e["positions"]["merged"] == list(range(2, 121, 2)) and e["positions"]["not_merged"] == list(range(1, 120, 2))
    assert len(rec["splits"]["merged"]) == 60 and len(rec["splits"]["not_merged"]) == 60
    # W0 runs the same schedule: every flushing statement, matched by ordinal
    _, _, w0 = run(monkeypatch, "merge_on", binary="w0", tuple_="off,off,off,4")
    assert w0["invalid"] is None and w0["evidence"]["side"] == "w0" and len(w0["splits"]["flush"]) == 120
    bad = dict(rec, evidence=dict(e, unattributed=2, unattributed_first="a merge with generation +1"))
    assert any("fit no class" in p for p in releasepaths.check(bad))
    bad = dict(rec, evidence=dict(e, merged_publications=3))
    assert any("merges counted" in p for p in releasepaths.check(bad))


def test_classify_flush_separates_the_outcomes_and_allows_a_flat_count():
    c = releasepaths.classify_flush
    assert c({"merges": 1, "attempts": 1}, 2, 0) == ("merged", None)  # flush +1, a two-input merge -1: flat is the valid result
    assert c({"merges": 1}, 2, -2)[0] == "merged"  # a four-input merge
    assert c({"no_run": 1}, 1, 1) == ("not_merged", None)
    assert c({"deferred_planning": 1}, 1, 1) == ("other:deferred_planning", None)
    assert c({"skipped_busy": 1}, 1, 1)[0] == "other:skipped_busy" and c({"publish_busy": 1}, 1, 1)[0] == "other:publish_busy"
    assert c({"merges": 1}, 1, 1)[0] == "unattributed"  # a merge counted but the generation says no swap
    assert c({"no_run": 1}, 2, 0)[0] == "unattributed"
    assert c({"merges": 2}, 3, -1)[0] == "unattributed" and c({}, 1, 1)[0] == "unattributed"


WORK = ("INSERT", "VACUUM", "DELETE", "ALTER")  # what a case times or prepares in its own sessions


@pytest.mark.parametrize("case,binary,tuple_", [("insert", "t9", "off,off,off,4"), ("flush_small", "t9", "off,off,off,4"), ("merge_on", "head@T11", "off,off,on,4"),
                                                ("vacuum_merge", "t9", "off,off,off,4"), ("flush_fragmented", "t9", "off,off,off,4"),
                                                ("pending_flush_overflow", "t9", "off,off,off,4"), ("vacuum_noop", "t9", "off,off,off,4")])
def test_index_info_is_read_apart_from_every_timed_session(monkeypatch, tmp_path, case, binary, tuple_):
    """Review M7: index_info opens every segment's cache file, so read in the session that runs the timed statements it maps the
    inputs a timed merge then finds warm. Every case reads it on the run's observer session, which runs no work, and snap refuses
    a connection that isn't the observer."""
    _, sim, rec = run(monkeypatch, case, Sim(data_dir=str(tmp_path)), binary=binary, tuple_=tuple_)
    assert rec["invalid"] is None, rec["problems"]
    readers = {who for who, _, sql in sim.events if "index_info" in sql}
    workers = {who for who, verb, _ in sim.events if verb in WORK}
    assert readers == {"rp-observer"} and not readers & workers, (readers, workers)
    with pytest.raises(TypeError, match="observer"):
        releasepaths.snap(SimConn(sim, "timed"), "t_idx")


class ClaimServer:
    """A server for _cancel_claims alone: statement k of `cancel_at` claims (one claim left in the metapage, the file extended past the
    pending append's page) and is cancelled once the monitor asks (QueryCanceled, SQLSTATE 57014); every other completes, and the pending
    list holds no claim of its own (a fresh index with no free page). Statement k of `fail_at` fails after its claim with another error (a
    full disk); of `timeout_at`, is cancelled by a statement timeout (57014, no monitor asked). A cancelled statement of `pending_at` also
    leaves the pending list a claim record of its own (its append took a free page: alloc.rs hold_for_pending). With `kinds`, index_info
    counts the claims by owner kind (head since Task 10 fix 4): the pending list's records pending, the dead writers' ended."""

    def __init__(self, cancel_at, threshold, published_at=(), fail_at=(), timeout_at=(), pending_at=(), kinds=False):
        self.cancel_at, self.threshold, self.claims, self.n, self.events = set(cancel_at), threshold, 0, 0, []
        self.pending_at, self.pending, self.kinds = set(pending_at), 0, kinds
        self.published_at, self.generation = set(published_at), 1  # statements whose cancel lands after their swap
        self.fail_at, self.timeout_at, self.blocks, self.asked = set(fail_at), set(timeout_at), 0, threading.Event()

    def connect(self, name):
        srv = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, args=None, prepare=None):
                srv.events.append((name, sql.split()[0]))
                row = (0,)
                if "index_info" in sql:
                    row = ({"generation": srv.generation, "segments": {"count": srv.generation - 1, "bytes": 0, "excluded": 0, "rows": 0}, "pending": {"rows": 10, "bytes": srv.threshold},
                            "metapage": {"claims": srv.claims + srv.pending, "capacity": 8000,
                                         **({"claims_by_owner": {"pending": srv.pending, "released": 0, "live": 0, "ended": srv.claims}} if srv.kinds else {})},
                            "cache": {"files": 0}},)
                elif "pg_relation_size" in sql:
                    row = (srv.blocks * releasepaths.BLOCK,)
                elif "pg_cancel_backend" in sql:
                    srv.asked.set()
                    row = (True,)
                elif sql.startswith("INSERT INTO") and "VALUES" in sql:
                    srv.n += 1
                    if srv.n in srv.fail_at:
                        srv.claims += 1
                        raise psycopg.errors.DiskFull("could not extend file")
                    if srv.n in srv.timeout_at:
                        srv.claims += 1
                        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
                    if srv.n in srv.cancel_at:
                        srv.claims += 1
                        srv.pending += srv.n in srv.pending_at
                        srv.blocks += releasepaths.EXTENDED + 1
                        srv.generation += srv.n in srv.published_at
                        assert srv.asked.wait(10), "no monitor asked for the cancel"
                        srv.asked.clear()
                        raise psycopg.errors.QueryCanceled("canceling statement due to user request")
                elif "pg_backend_pid" in sql:
                    row = (1,)
                return types.SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row])

        return Conn()


def cancel_claims(srv, want_claims, want_cancelled, cap=20, binary="t9"):
    ctx = types.SimpleNamespace(connect=srv.connect, have=set(), p={"cap": 5_000_000}, binary=binary)
    obs = releasepaths.Observer(ctx)
    ctx.observer = lambda: obs
    run = types.SimpleNamespace(ctx=ctx, p=ctx.p)
    feed = releasepaths.Feeder(ctx, "t", ["a b c"])
    return releasepaths._cancel_claims(ctx, srv.connect("rp-timed"), "t_idx", feed, run, srv.threshold, want_claims, want_cancelled, cap)


def test_only_the_monitors_own_cancel_counts(monkeypatch):
    """Codex M4: a cancellation counts only when the statement failed with the cancel's SQLSTATE (57014) after the monitor's own
    request succeeded. Any other error after a claim (a full disk), or a cancel the monitor never asked for (a statement timeout),
    is no seeded abandoned claim: it propagates and the run fails, never filling the cancellation quota."""
    with pytest.raises(psycopg.errors.DiskFull):
        cancel_claims(ClaimServer(cancel_at={1, 3}, fail_at={2}, threshold=1_000_000), 2, 2)
    with pytest.raises(psycopg.errors.QueryCanceled, match="statement timeout"):
        cancel_claims(ClaimServer(cancel_at={1, 3}, timeout_at={2}, threshold=1_000_000), 2, 2)
    got = cancel_claims(ClaimServer(cancel_at={1, 2}, threshold=1_000_000), 2, 2)
    assert (got["cancelled"], got["abandoned_before"]) == (2, 2), got


def test_fragmented_in_flight_counts_the_dead_writers_claims_where_timing_starts(monkeypatch):
    """Codex M4: fragmented_in_flight's claims before timing are the owner records standing where timing starts, after the untimed flush:
    that flush's swap freed the pending list's record and any released one (manifest.rs swap), so each record left is a dead writer's.
    The cancelled statements' summed claim deltas also count another owner's record one of them made, which that flush frees: eight
    dead writers and the pending list's record read as nine."""
    sim = Sim("t9", cancel_flushes=8, other_owner_at_cancel=True)
    _, _, rec = run(monkeypatch, "fragmented_in_flight", sim)
    e = rec["evidence"]
    assert e["cancelled"] == 8 and sim.claims == 8
    assert e["claims_before"] == 8, e
    assert rec["invalid"] is None, rec["problems"]
    unflushed = dict(e, untimed_flush=dict(e["untimed_flush"], generation_delta=0, pending_rows=40))  # no swap: other owners may stand
    assert any("untimed flush" in p for p in releasepaths.check(dict(rec, evidence=unflushed)))


def test_abandoned_claims_are_counted_directly_not_as_claims_less_one(monkeypatch):
    """Finding 17 (review M6): each cancelled flush's own claim delta, read on the observer around its statement, counts the claims the
    dead writers left; `claims - 1` assumed the pending list always holds one of its own, which a fresh index's doesn't."""
    srv = ClaimServer(cancel_at={1, 2, 3}, threshold=1_000_000)
    got = cancel_claims(srv, 3, 3)
    assert got["cancelled"] == 3 and got["abandoned_before"] == 3 == srv.claims and got["claim_deltas"] == [1, 1, 1], got
    assert got["attempts"] == 3  # it stopped once three claims were shown: claims - 1 read two and ran on
    assert not [e for e in srv.events if e[0] == "rp-timed" and "index_info" in e[1]]


def test_head_counts_abandoned_claims_by_owner_kind():
    """Task 10 fix 4: on HEAD the abandoned claims vacuum_reclaim and aftermath seed are index_info's metapage.claims_by_owner ended
    count, the claims whose owner's transaction ended (what VACUUM reclaims: manifest.rs ReclaimInFlight). Each cancelled statement's
    own claim delta also counts a pending-list record its append made, so seven dead writers and that record read as eight and the
    seeding stopped one writer short. t9, whose index_info has no kinds, keeps the deltas; a HEAD build without the key is refused."""
    srv = ClaimServer(cancel_at=range(1, 12), threshold=1_000_000, pending_at={1}, kinds=True)
    got = cancel_claims(srv, 8, 1, binary="head@T11")
    assert (got["cancelled"], got["abandoned_before"], srv.claims) == (8, 8, 8), got  # eight dead writers, each counted once
    assert got["abandoned_by"] == "owner_kind", got
    assert sum(got["claim_deltas"]) == 9, got  # the deltas would read nine
    srv = ClaimServer(cancel_at=range(1, 12), threshold=1_000_000, pending_at={1})
    got = cancel_claims(srv, 8, 1, binary="t9")
    assert (got["abandoned_by"], got["cancelled"], got["abandoned_before"]) == ("deltas", 7, 8), got  # t9: the deltas, as before
    with pytest.raises(SystemExit, match=r"metapage\.claims_by_owner \(Task 10 fix 4\)"):
        cancel_claims(ClaimServer(cancel_at={1}, threshold=1_000_000), 1, 1, binary="head@T11")


def test_a_cancel_after_the_publication_leaves_no_truncation_base():
    """Task 10 U9 (smoke u9smk2): recovered_repair truncates the file to two pages past its length before the cancelled flush, so
    that what the flush's claim extended goes. A cancel that lands after the flush's swap leaves its segment in those pages (the
    swap stays when the statement aborts): the truncation then cut a published page, and index_info failed on both sides ('could
    not read blocks 1188..1188', the file read 0 bytes there). A cancelled statement whose generation moved gives no base, so the
    case truncates nothing and tries again."""

    def cancel(published_at):
        return cancel_claims(ClaimServer(cancel_at={1}, threshold=1_000_000, published_at=published_at), 0, 1)

    got = cancel(published_at={1})
    assert got["cancelled"] == 1 and got["cancel_base_blocks"] is None, got
    got = cancel(published_at=())
    assert got["cancelled"] == 1 and got["cancel_base_blocks"] == 0, got


def test_cold_race_needs_vacuum_and_a_query_building_one_file_at_once(monkeypatch, tmp_path):
    """Finding 19 (review M6): overlap alone isn't the race (a query can finish building the file before VACUUM opens it). Its own
    marker is two backends building one cache file at once, VACUUM among them: two temporary names of one file
    (`<file>.tmp.<pid>.<start>.<random>`, cache.rs, on HEAD and t9 alike) in one listing of the cache directory."""
    (tmp_path / "bitbm25_cache" / "x").mkdir(parents=True)
    sim = Sim(data_dir=str(tmp_path), merge_at=2, delay=0.03, cold_builds=True)
    _, _, rec = run(monkeypatch, "cold_race", sim)
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert all(r["raced"] and any(r["vacuum_pid"] in g and len(g) >= 2 for g in r["built_together"]) for r in e["reps"]), e["reps"][0]
    overlap_only = dict(rec, evidence=dict(e, reps=[dict(r, raced=False, built_together=[], overlapped=8) for r in e["reps"]]))
    assert any("building one cache file at once" in p for p in releasepaths.check(overlap_only))
    queries_only = dict(rec, evidence=dict(e, reps=[dict(r, raced=False, built_together=[[1, 2]]) for r in e["reps"]]))  # two queries, not VACUUM
    assert any("building one cache file at once" in p for p in releasepaths.check(queries_only))


def test_vacuum_recycle_tells_recycled_pages_from_spare_ones_and_from_a_reclaim(monkeypatch):
    """Finding 17 (review M6): a flush that doesn't grow the file can reuse spare or already free pages. Release shows the reuse
    came from the VACUUM's recycling: a control flush before it grew the file by its pages (nothing was free), and the VACUUM
    left every claim (no reclaim). The measure twin reads the free runs on both sides of the VACUUM."""
    _, _, rec = run(monkeypatch, "vacuum_recycle")
    assert rec["invalid"] is None, rec["problems"]
    r = rec["evidence"]["reps"][0]
    assert r["control_growth"] >= r["control_pages"] and r["claims_before"] == r["claims_after"] and r["free_runs_before"] is None
    bad = lambda **kw: releasepaths.check({"case": "vacuum_recycle", "evidence": {"reps": [dict(r, **kw)]}})
    assert any("spare" in p for p in bad(control_growth=r["control_pages"] - 1))
    assert any("reclaim" in p for p in bad(claims_after=r["claims_before"] - 1))
    _, _, twin = run(monkeypatch, "vacuum_recycle", binary="head-m@T11")
    t = twin["evidence"]["reps"][0]
    assert t["free_runs_before"] == 0 < t["free_runs_after"] and releasepaths.check_twin(twin) == []
    flat = {"case": "vacuum_recycle", "evidence": {"reps": [dict(t, free_runs_after=t["free_runs_before"])]}}
    assert any("free runs" in p for p in releasepaths.check_twin(flat))
    assert any("measure build" in p for p in releasepaths.check_twin(rec))  # a release record is no twin


def test_the_fragmented_twin_reads_free_runs_where_the_timed_flushes_start_and_end(monkeypatch):
    """Finding 17: the fragmented paths' twin (the same case and schedule on HEAD's measure build) shows the free runs at least
    min_free_runs when the timed flushes start and when they end, read on the observer."""
    _, sim, twin = run(monkeypatch, "flush_fragmented", binary="head-m@T11")
    e = twin["evidence"]
    assert e["free_runs"] is not None and e["free_runs_end"] is not None
    ok = dict(twin, evidence=dict(e, free_runs=200, free_runs_end=160, meta_free_runs=200, meta_free_runs_end=160, min_free_runs=150))
    assert releasepaths.check_twin(ok) == []
    assert any("free runs 40 at the end" in p for p in releasepaths.check_twin(dict(ok, evidence=dict(ok["evidence"], free_runs_end=40, meta_free_runs_end=40))))
    reads = [x for x in sim.events if "measure_manifest_state" in x[2]]
    assert reads and {x[0] for x in reads} == {"rp-observer"}


def test_a_read_after_the_restart_leaves_the_cache_as_the_restart_left_it(tmp_path):
    """Finding 16 with the observer: recovered_repair reads meta.blocks through index_info after the restart, and index_info builds
    every missing cache file (and, under fsync off, wipes a cache whose stamp names the old start first). The first query after
    the repair is timed as the cold start, so whatever that read made (a path or inode the cache didn't have) is removed again."""
    root = tmp_path / "bitbm25_cache" / "x"
    root.mkdir(parents=True)
    (root / "16384.1").write_text("kept")  # survived the restart (fsync on)
    (root / "16384.2").write_text("old")
    before = releasepaths._cache_inodes(str(tmp_path))
    (root / "16384.2").unlink()
    (root / "16384.2").write_text("rebuilt")  # the same name, another file: the read rebuilt it
    (root / "16384.3").write_text("built")  # missing at the restart, built by the read
    assert releasepaths._unbuild(str(tmp_path), before) == 2
    assert sorted(p.name for p in root.iterdir()) == ["16384.1"] and (root / "16384.1").read_text() == "kept"


def without_free_runs(info: dict) -> dict:
    return {**info, "metapage": {k: v for k, v in info["metapage"].items() if k != "free_runs"}}


def test_release_reads_free_runs_from_index_info_and_refuses_a_head_build_without_them(monkeypatch):
    """Finding 17: fix 1's index_info carries metapage.free_runs (the free list's run count), so a release record reads the
    fragmentation itself where index_info has it (head); t9's has none, and its fragmented paths show the free space by the file's
    size alone, as before. A head build without the key is refused by name, before the case builds its fixture."""
    monkeypatch.setattr(releasepaths, "Observer", Recorded)
    head, bare = releasepaths.snap(Recorded(HEAD_INFO), "i"), releasepaths.snap(Recorded(without_free_runs(HEAD_INFO)), "i")
    assert head["meta_free_runs"] == 7 and releasepaths.free_runs_source("head@T11", head) == "meta"
    assert bare["meta_free_runs"] is None and releasepaths.free_runs_source("t9", bare) == "file"
    for binary in ("head@T11", "head-m@T11"):
        with pytest.raises(SystemExit, match=r"metapage\.free_runs \(fix 1\)"):
            releasepaths.free_runs_source(binary, bare)
    monkeypatch.undo()
    for case in ("flush_fragmented", "fragmented_in_flight", "vacuum_recycle"):
        sim = Sim("t9")  # answers index_info as t9 does, while the run says head
        with pytest.raises(SystemExit, match=rf"^{case} on head@T11 reads the free runs from index_info's metapage\.free_runs"):
            run(monkeypatch, case, sim, binary="head@T11")
        assert sim.flushes == 0, case  # refused before its fixture


def test_a_head_release_record_judges_its_own_free_runs(monkeypatch):
    """Finding 17: on head the release record's own free runs (index_info) must show the path: the fragmented cases at least
    min_free_runs where the timed flushes start and where they end, vacuum_recycle more runs after the VACUUM than before it."""
    _, _, rec = run(monkeypatch, "flush_fragmented", binary="head@T11")
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert e["free_runs_source"] == "meta" and e["free_runs"] is None  # index_info's reading; no measure observer on release
    assert e["meta_free_runs"] >= e["min_free_runs"] and e["meta_free_runs_end"] >= e["min_free_runs"]
    bad = lambda **kw: releasepaths.check(dict(rec, evidence=dict(e, **kw)))
    assert any("metapage.free_runs 3 at the end" in p for p in bad(meta_free_runs_end=3))
    assert any("metapage.free_runs 3 at the start" in p for p in bad(meta_free_runs=3))
    assert any("metapage.free_runs None at the end" in p for p in bad(meta_free_runs_end=None))  # a head record that lost a reading
    frag = {"merged_away": 0, "segments_after_vacuum": 2800, "min_segments": 2800, "free_runs": None, "min_free_runs": 1400, "claims_before": 9, "want_claims": 8,
            "pages_range": [1, 8], "flushes": [], "free_runs_source": "meta", "meta_free_runs": 1500, "meta_free_runs_end": 1450,
            "untimed_flush": {"generation_delta": 1, "segments_delta": 1, "pending_rows": 0}}
    assert releasepaths.check({"case": "fragmented_in_flight", "evidence": frag}) == []
    assert any("metapage.free_runs 40 at the end" in p for p in releasepaths.check({"case": "fragmented_in_flight", "evidence": dict(frag, meta_free_runs_end=40)}))
    _, _, rec = run(monkeypatch, "vacuum_recycle", binary="head@T11")
    assert rec["invalid"] is None, rec["problems"]
    r = rec["evidence"]["reps"][0]
    assert rec["evidence"]["free_runs_source"] == "meta" and r["free_runs_before"] is None and r["meta_free_runs_before"] < r["meta_free_runs_after"]
    flat = dict(rec["evidence"], reps=[dict(r, meta_free_runs_after=r["meta_free_runs_before"])])
    assert any("metapage.free_runs" in p and "didn't add" in p for p in releasepaths.check(dict(rec, evidence=flat)))


def test_the_twin_agrees_with_the_release_reading(monkeypatch):
    """Finding 17: on HEAD's measure build both readings exist, the twin's (measure_manifest_state free_runs) and release's
    (index_info's metapage.free_runs), read one after the other on the observer with nothing writing between: they must agree."""
    _, _, twin = run(monkeypatch, "flush_fragmented", binary="head-m@T11")
    e = twin["evidence"]
    assert twin["invalid"] is None, twin["problems"]
    assert (e["free_runs"], e["free_runs_end"]) == (e["meta_free_runs"], e["meta_free_runs_end"]) and e["free_runs"] is not None
    assert releasepaths.check_twin(twin) == []
    off = releasepaths.check_twin(dict(twin, evidence=dict(e, meta_free_runs_end=e["free_runs_end"] + 1)))
    assert any("disagree" in p and "at the end" in p for p in off), off
    assert releasepaths.check_twin(dict(twin, evidence=dict(e, meta_free_runs=None, meta_free_runs_end=None))) == []  # only where both exist
    _, _, twin = run(monkeypatch, "vacuum_recycle", binary="head-m@T11")
    t = twin["evidence"]["reps"][0]
    assert (t["free_runs_before"], t["free_runs_after"]) == (t["meta_free_runs_before"], t["meta_free_runs_after"]) and releasepaths.check_twin(twin) == []
    off = dict(twin["evidence"], reps=[dict(t, meta_free_runs_after=t["free_runs_after"] + 2)])
    assert any("disagree" in p for p in releasepaths.check_twin(dict(twin, evidence=off)))
