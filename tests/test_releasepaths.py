"""bench.releasepaths against a stateful stand-in server (tests/pgsim.py): each case reaches its
path, records the evidence its contract names, and a run that doesn't show the path (or has too few
observations) is invalid, never a pass (Task 10 Step 4; Codex findings 15 and 17)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from pgsim import Sim, SimConn  # noqa: E402

from bench import releasepaths, writepath, writes  # noqa: E402


def run(monkeypatch, case, sim=None, *extra, smoke=True):
    sim = sim or Sim()
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: SimConn(sim, name))
    a = writepath.parse(["release_paths", "--dsn", "fake", "--out", "/dev/null", *(["--smoke"] if smoke else []), "--binary", "t9", "--tuple", "off,off,off,4",
                         "--case", case, *extra])
    ctx = writepath.Ctx(a)
    return ctx, sim, writepath.HANDLERS["release_paths"](ctx)


def test_insert_splits_by_growth_and_is_valid(monkeypatch):
    ctx, sim, rec = run(monkeypatch, "insert")
    assert rec["invalid"] is None, rec["problems"]
    n = {s: len(v) for s, v in rec["splits"].items()}
    assert n["tail"] >= 30 and n["new_page"] >= 30
    e = rec["evidence"]
    assert e["flushes"] == 0 and e["segments"] == 0 and e["growth_blocks"] == e["new_page_growth"] == n["new_page"] and e["pending_rows"] == e["statements"]
    assert dict(rec["settings"] if "settings" in rec else ctx.settings)["max_mutable_segment_size"] == str(writepath.NO_FLUSH)


def test_insert_with_a_flush_or_a_stale_index_is_invalid(monkeypatch):
    sim = Sim()
    sim.threshold = 1  # not what the case sets: the CREATE INDEX option overrides it, so flush directly
    ctx, sim, rec = run(monkeypatch, "insert")
    bad = dict(rec, evidence=dict(rec["evidence"], flushes=1))
    assert any("pending list alone" in p for p in releasepaths.check(bad))
    bad = dict(rec, evidence=dict(rec["evidence"], growth_blocks=rec["evidence"]["growth_blocks"] + 3))
    assert any("file grew" in p for p in releasepaths.check(bad))
    bad = dict(rec, evidence=dict(rec["evidence"], start={"segments": 2, "pending_rows": 0}))
    assert any("fresh index" in p for p in releasepaths.check(bad))
    bad = dict(rec, evidence=dict(rec["evidence"], other_growth=2))
    assert any("other than 0 or 1" in p for p in releasepaths.check(bad))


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
