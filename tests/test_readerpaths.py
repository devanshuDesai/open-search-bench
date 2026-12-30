"""bench.readerpaths: reader_release against a stateful stand-in server and extending_readers' validity rules over synthetic windows
(`extending_readers_overlap`, `reader_release_rows`; Codex findings 12 and 18)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from pgsim import Sim, SimConn

from bench import readerpaths, releasepaths, summary, tuples, writepath, writes


def run_reader(monkeypatch, case, sim=None, binary="t9", tuple_="off,off,off,4"):
    sim = sim or Sim()
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: SimConn(sim, name))
    a = writepath.parse(["reader_release", "--dsn", "fake", "--out", "/dev/null", "--smoke", "--binary", binary, "--tuple", tuple_, "--case", case])
    ctx = writepath.Ctx(a)
    ctx.p.update(need={"query": 60, "writer_flush": 5}, seconds=20)
    return writepath.HANDLERS["reader_release"](ctx)


def test_reader_release_empty_counts_every_query_and_each_writers_flushes(monkeypatch):
    rec = run_reader(monkeypatch, "empty")
    e = rec["evidence"]
    assert rec["invalid"] is None, rec["problems"]
    assert len(rec["splits"]["query"]) >= 60 and "writer_flush" not in rec["splits"]  # a merge-off schedule: no contention path
    assert len(e["writers"]) == 4 and all(w["flushes"] >= 1 for w in e["writers"]) and e["growth_blocks"] > 0
    assert e["shared_buffers"] == "1GB"


def test_reader_release_emits_the_ceilings_counters_and_identity(monkeypatch, tmp_path):
    """Finding 13 (review M7): reader_release's empty and pressure runs are declared ceiling runs (CEILING_RUNS), so a merge-on run
    emits merge_counters summed over every writer's own backend_merges deltas and fsync read on its server; writepath names its
    run_id from the caller's repetition and build labels, and an unlabelled or undeclared run has none (ceiling_members refuses it)."""
    rec = run_reader(monkeypatch, "empty", Sim("head@T11"), binary="head@T11", tuple_="off,on,on,4")
    mc = rec["merge_counters"]
    assert mc["merges"] == sum(w["merges"] for w in rec["evidence"]["writers"]) > 0 and mc["publish_busy"] == 0 and rec["fsync"] is False
    labels = {"repetition": "1", "build": "r1"}
    rid = writepath.ceiling_identity("reader_release", rec, labels, seed=0)
    assert rid == {"workload": "reader_release", "variant": "empty", "seed": 0, "fsync": False, "build": "r1", "repetition": 1}
    assert writepath.ceiling_identity("reader_release", rec, {}, seed=0) is None
    assert writepath.ceiling_identity("reader_release", {**rec, "evidence": {**rec["evidence"], "case": "fragmented"}}, labels, seed=0) is None
    assert writepath.ceiling_identity("release_paths", rec, labels, seed=0) is None
    (m,) = summary.ceiling_members([{"command": "reader_release", **rec, "run_id": rid}], tuples.Tuple(False, True, True, 4.0),
                                   tuples.Digests(release="r1", measure="m1", w0="w0", w0m="w0m"))
    assert m.run_id.variant == "empty" and m.pairs == (((0, 0), (0, mc["merges"] + mc["refused"])),)
    monkeypatch.setitem(writepath.HANDLERS, "reader_release", lambda ctx: rec)
    out = tmp_path / "r.json"
    writepath.main(["reader_release", "--dsn", "fake", "--out", str(out), "--binary", "head@T11", "--tuple", "off,on,on,4", "--case", "empty",
                    "--label", "repetition=1,build=r1"])
    import json

    assert json.loads(out.read_text())["run_id"] == rid


def test_reader_release_contract_negatives():
    base = {"case": "empty", "merge_on": False, "shared_buffers": "1GB", "expected_shared_buffers": "1GB", "growth_blocks": 50, "generation_delta": 10, "segments_delta": 10,
            "io_delta": None, "writers": [{"w": i, "flushes": 3, "pressure": False, "merges": None, "publish_wait_ms": None, "structure_waits": None} for i in range(4)]}
    rec = lambda **kw: {"evidence": {**base, **kw}}
    assert readerpaths.check(rec()) == []
    assert any("a writer flushed nothing" in p for p in readerpaths.check(rec(writers=[dict(base["writers"][0], flushes=0)] + base["writers"][1:])))
    assert any("never extended" in p for p in readerpaths.check(rec(growth_blocks=0)))
    assert any("16MB" in p for p in readerpaths.check(rec(case="pressure", shared_buffers="1GB", expected_shared_buffers="16MB", io_delta=(5, 5))))  # the gate's 1GB
    assert readerpaths.check(rec(case="pressure", shared_buffers="16MB", expected_shared_buffers="16MB", io_delta=(5, 5))) == []
    assert any("no buffer pressure" in p for p in readerpaths.check(rec(case="pressure", shared_buffers="16MB", expected_shared_buffers="16MB", io_delta=(0, 9))))
    assert any("no free run was used" in p for p in readerpaths.check(rec(case="fragmented", growth_blocks=500)))
    on = {"merge_on": True, "writers": [dict(w, merges=4, publish_wait_ms=1.5, structure_waits=2, publication_waits=2) for w in base["writers"]], "generation_delta": 30,
          "segments_delta": 8}
    assert readerpaths.check(rec(**on)) == []
    assert any("merged nothing" in p for p in readerpaths.check(rec(**{**on, "writers": [dict(on["writers"][0], merges=0)] + on["writers"][1:]})))
    assert any("no merge swap beyond" in p for p in readerpaths.check(rec(**{**on, "generation_delta": 12})))  # a run with no merge can't pass (I16)
    assert any("never fell short" in p for p in readerpaths.check(rec(**{**on, "segments_delta": 12})))
    assert any("no publication wait" in p for p in readerpaths.check(rec(**{**on, "writers": [dict(w, publication_waits=0) for w in on["writers"]]})))
    assert any("Task 10 fix 4" in p for p in readerpaths.check(rec(**{**on, "writers": [dict(w, publication_waits=None) for w in on["writers"]]})))


def test_each_measured_writer_shows_its_own_publication_wait():
    """Finding 18 (review M6): writer_flush times every flushing writer's statements, so each of those writers must show its own
    wait to publish (backend_merges' publication_waits delta: test_a_publication_wait_counts_only_after_a_conditional_miss); one
    waiting writer doesn't stand in for the others."""
    ws = [{"w": i, "flushes": 3, "pressure": False, "merges": 4, "publish_wait_ms": 1.5, "structure_waits": 2, "publication_waits": 2} for i in range(4)]
    ev = {"case": "empty", "merge_on": True, "shared_buffers": "1GB", "expected_shared_buffers": "1GB", "growth_blocks": 50, "generation_delta": 30,
          "segments_delta": 8, "io_delta": None, "writers": ws}
    assert readerpaths.check({"evidence": ev}) == []
    one = [dict(w, publication_waits=0) if w["w"] else w for w in ws]  # writer 0 waited, writers 1-3 never did
    assert any("writers [1, 2, 3]" in p and "publication wait" in p for p in readerpaths.check({"evidence": dict(ev, writers=one)}))
    pressure = ws + [{"w": 100, "flushes": 9, "pressure": True, "merges": 2, "publish_wait_ms": 0, "structure_waits": 0, "publication_waits": 0}]  # not timed
    assert readerpaths.check({"evidence": dict(ev, writers=pressure)}) == []


def test_a_publication_wait_counts_only_after_a_conditional_miss():
    """Codex M3, Task 10 fix 4: a writer's flushing statements show publication under contention only if the writer itself waited to
    publish. A first-try acquisition still adds its elapsed time to publish_wait_ms, and structure_waits counts every waiter kind (a
    threshold flush, a new jsonb path) after a conditional miss; backend_merges' publication_waits counts publication's alone, after a
    first miss, in every build, so the release record reads it. A HEAD record without it (a build before fix 4) can't show the wait."""
    ws = [{"w": i, "flushes": 3, "pressure": False, "merges": 4, "publish_wait_ms": 1.5, "structure_waits": 2, "publication_waits": 2} for i in range(4)]
    ev = {"case": "empty", "merge_on": True, "shared_buffers": "1GB", "expected_shared_buffers": "1GB", "growth_blocks": 50, "generation_delta": 30,
          "segments_delta": 8, "io_delta": None, "writers": ws}
    assert readerpaths.check({"evidence": ev}) == []
    # writer 2 spent time in the publication call and waited for a threshold flush, but never missed the lock to publish
    threshold_only = [dict(w, publish_wait_ms=0.8, structure_waits=1, publication_waits=0) if w["w"] == 2 else w for w in ws]
    assert any("writers [2]" in p and "publication" in p for p in readerpaths.check({"evidence": dict(ev, writers=threshold_only)}))
    # writer 1 timed its first-try acquisitions and never missed the lock
    first_try = [dict(w, publish_wait_ms=0.4, structure_waits=0, publication_waits=0) if w["w"] == 1 else w for w in ws]
    assert any("writers [1]" in p for p in readerpaths.check({"evidence": dict(ev, writers=first_try)}))
    # a HEAD build before fix 4: backend_merges has no publication_waits, so structure_waits alone can't stand for it
    unread = [{k: v for k, v in w.items() if k != "publication_waits"} for w in ws]
    assert any("writers [0, 1, 2, 3]" in p and "Task 10 fix 4" in p for p in readerpaths.check({"evidence": dict(ev, writers=unread)}))


def test_reader_release_reads_each_writers_publication_waits_on_a_release_build(monkeypatch):
    """Task 10 fix 4: on HEAD's release build each flushing writer's publication_waits is its own backend_merges delta, so the run
    shows each waited to publish with no measure build; a HEAD build whose backend_merges lacks the column makes the run invalid."""
    rec = run_reader(monkeypatch, "empty", Sim("head@T11", merge_every=1), binary="head@T11", tuple_="off,on,on,4")
    ws = [w for w in rec["evidence"]["writers"] if not w["pressure"]]
    assert rec["invalid"] is None, rec["problems"]
    assert all(w["publication_waits"] == w["merges"] > 0 for w in ws), ws
    monkeypatch.setattr(writes, "MERGE_COLUMNS", tuple(c for c in writes.MERGE_COLUMNS if c != "publication_waits"))
    rec = run_reader(monkeypatch, "empty", Sim("head@T11", merge_every=1), binary="head@T11", tuple_="off,on,on,4")
    assert rec["invalid"] and "Task 10 fix 4" in rec["invalid"], rec["problems"]


# ---- extending_readers' windows ----

P = readerpaths.extending_params("empty", False)


def win(kind, site, start, end, blocks=1, pages=0, writer=0, statement=0):
    return {"kind": kind, "site": site, "blocks": blocks, "pages": pages, "start_us": start, "end_us": end, "writer": writer, "statement": statement}


def synthetic(kind="flush", sites=None, per_site=140, queries_each=1, pages=None):
    """`per_site` claims of `kind`, each one writer's statement with a window at each of `sites` and `queries_each` queries inside each,
    plus an append window of 5 blocks. Each claim has its path's shape unless `pages` says otherwise: a flush claim is one hold of 8 pages
    that extended them, a merge claim 65 pages whose first hold extended none (its blocks extended outside it)."""
    ws, qs, t = [], [], 0
    sites = sites or (readerpaths.required_sites(kind) if kind in readerpaths.PATH_SHAPE else readerpaths.SITES)  # the sites the kind's path has
    pages = pages if pages is not None else (65 if kind == "merge" else 8)
    for i in range(per_site):
        for s in sites:
            ws.append(win(kind, s, t, t + 10, blocks=0 if s == "hold" and pages > 64 else 1, pages=pages if s == "hold" else 0, statement=i))
            qs += [(t + 1, t + 9)] * queries_each
            t += 20
    ws.append(win("append", "extend", t, t + 5, blocks=5, statement=per_site))
    return qs, ws, sum(w["blocks"] for w in ws)


def check(qs, ws, growth, **kw):
    p = {**P, "need_per_site": 100, "need": {**P["need"], "counted": 400}}
    args = {"case": "empty", "intended": "flush", "queries": qs, "windows": ws, "growth_blocks": growth, "p": p, **kw}
    return readerpaths.validate_case(**args)


def test_valid_case_has_the_four_sites_each_counted_and_the_growth_attributed():
    qs, ws, growth = synthetic(kind="merge", per_site=120, queries_each=1)
    assert check(qs, ws, growth, intended="merge") == []
    got = readerpaths.overlapping(qs, ws, "merge")
    assert got["extend"] == got["hold"] == got["swap"] == got["publish"] == 120 and got["any"] == 480


def test_extension_overlaps_without_a_publish_or_swap_overlap_are_invalid():
    qs, ws, growth = synthetic(sites=("extend", "hold"), per_site=300)
    why = check(qs, ws, growth)
    assert any("swap" in p and "publish" in p for p in why)  # hundreds of extension overlaps, none at the other sites (I15)


def test_overlap_of_another_kind_never_counts():
    qs, ws, growth = synthetic(kind="append")  # a head merge-on case whose readers overlap only append windows
    why = check(qs, ws, growth, intended="merge")
    assert any("under 100" in p for p in why)
    qs, ws, growth = synthetic(kind="flush")  # a flush beside a merge: the merge side needs `merge` windows
    assert any("under 100" in p for p in check(qs, ws, growth, intended="merge"))


def test_windows_must_sum_to_the_files_growth_and_merge_blocks_to_extended_blocks():
    qs, ws, growth = synthetic()
    assert any("went unattributed" in p for p in check(qs, ws, growth + 3))
    qs, ws, growth = synthetic(kind="merge")
    assert check(qs, ws, growth, intended="merge", merge_extended=sum(w["blocks"] for w in ws if w["kind"] == "merge")) == []
    assert any("extended_blocks" in p for p in check(qs, ws, growth, intended="merge", merge_extended=7))


def test_a_p999_needs_10_000_counted_queries():
    qs, ws, growth = synthetic()
    full = {**P, "need_per_site": 100}
    assert full["need"]["counted"] == 10_000 == releasepaths.MIN_OBS["p999"]
    why = readerpaths.validate_case("empty", "flush", qs, ws, growth, full)
    assert any("a p999 needs 10000" in p for p in why)


def test_pressure_and_fragmented_cases_carry_their_own_evidence():
    qs, ws, growth = synthetic()
    assert any("shared_buffers" in p for p in check(qs, ws, growth, case="pressure", shared_buffers="1GB", io_delta=(3, 3)))
    assert any("no buffer pressure" in p for p in check(qs, ws, growth, case="pressure", shared_buffers="16MB", io_delta=(0, 3)))
    assert check(qs, ws, growth, case="pressure", shared_buffers="16MB", io_delta=(3, 3)) == []
    assert any("free_runs" in p for p in check(qs, ws, growth, case="fragmented", free_runs=(600, 100)))  # the fragmentation lasts the interval
    assert check(qs, ws, growth, case="fragmented", free_runs=(600, 520)) == []


def test_a_four_column_window_record_is_invalid():
    qs, ws, growth = synthetic()
    old = [{k: w[k] for k in ("kind", "blocks", "start_us", "end_us")} for w in ws]
    assert "columns" in check(qs, old, growth)[0]
    assert tuples.EXTENSION_WINDOW_COLUMNS == readerpaths.WINDOW_COLUMNS


def test_hold_pages_distribution_records_the_merge_off_claims():
    ws = [win("flush", "hold", 0, 1, pages=n) for n in (3, 5, 8, 64)] + [win("flush", "extend", 0, 1, pages=0)]
    d = readerpaths.hold_pages(ws)
    assert d["n"] == 4 and d["max"] == 64 and d["p50"] == pytest.approx(6.5)


def test_extending_readers_needs_a_measure_build(monkeypatch):
    sim = Sim("head@T11")
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: SimConn(sim, name))
    ctx = writepath.Ctx(writepath.parse(["extending_readers", "--dsn", "fake", "--out", "/dev/null", "--smoke", "--binary", "head@T11", "--tuple", "off,off,on,4", "--case", "empty"]))
    with pytest.raises(SystemExit, match="measure_extension_windows"):
        writepath.HANDLERS["extending_readers"](ctx)


def test_w0m_says_it_has_no_extension_windows(monkeypatch):
    """Review M7: W0m (69b3852) defines no measure_extension_windows, so its extending_readers side says so: the command
    refuses on W0m, and a W0m record that reads none is invalid for the absent observer, never a zero overlap."""
    assert "measure_extension_windows" not in tuples.OBSERVERS["w0m"] and "measure_extension_windows" in tuples.OBSERVERS["head-m@T11"]
    sim = Sim("w0m")
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: SimConn(sim, name))
    ctx = writepath.Ctx(writepath.parse(["extending_readers", "--dsn", "fake", "--out", "/dev/null", "--smoke", "--binary", "w0m",
                                         "--tuple", "off,on,off,4", "--case", "empty"]))
    with pytest.raises(SystemExit, match="w0m defines no measure_extension_windows"):
        writepath.HANDLERS["extending_readers"](ctx)
    rec = {"command": "extending_readers", "binary": "w0m", "evidence": {"case": "empty"}, "overlapped_us": [1.0, 2.0], "invalid": None,
           "settings": [["max_mutable_segment_size", str(tuples.MIN_THRESHOLD)]]}
    for row in ("extending_reader_p999_w0", "extending_reader_max_w0", "extending_reader_flush_p999"):
        got = summary.observe([rec], tuples.ROW[row])[f"{row}:empty"]
        assert got.invalid == "observer absent on this binary: measure_extension_windows", (row, got)


def test_reader_rows_summarize_from_their_records():
    on = tuples.Tuple(True, True, True, 4.0)
    rec = {"command": "reader_release", "binary": "head@T11", "evidence": {"case": "empty"}, "splits": {"query": [float(i) for i in range(1, 10_001)]}, "invalid": None,
           "settings": [["max_mutable_segment_size", str(tuples.MIN_THRESHOLD)]]}
    obs = summary.observe([rec], tuples.ROW["reader_release_p999_w0"])
    assert obs["reader_release_p999_w0:empty"].value == pytest.approx(9990.0, rel=1e-3) and obs["reader_release_p999_w0:empty"].valid
    assert not obs["reader_release_p999_w0:fragmented"].valid and "0 reader_release records" in obs["reader_release_p999_w0:fragmented"].invalid
    assert summary.observe([dict(rec, invalid="a writer flushed nothing")], tuples.ROW["reader_release_p999_w0"])["reader_release_p999_w0:empty"].invalid == "a writer flushed nothing"
    x = {"command": "extending_readers", "binary": "head-m@T11", "evidence": {"case": "empty"}, "overlapped_us": [1.0, 2.0, 9.0], "invalid": None, "settings": rec["settings"]}
    assert summary.observe([x], tuples.ROW["extending_reader_max_w0"])["extending_reader_max_w0:empty"].value == 9.0
    assert summary.needs("extending_reader_p999_w0", "head-m@T11") == {"backend_merges", "measure_extension_windows", "backend_flushes"}
    assert summary.needs("reader_release_p999_w0", "w0") == {"backend_flushes"} and on.merge


def test_claims_are_identified_and_counted_only_on_their_paths_shape():
    """Finding 12 (review M6): alloc.rs extends a claim of at most 64 pages inside its one hold and a larger one outside its holds (the
    first extending nothing), so each claim is recorded by identity (the writer, and the statement after which it drained the windows)
    and size (its holds' pages), and a query counts only over windows of claims with the path's shape: a merge-off run whose flush claims
    exceed 64 pages measured the other path, and windows without a claim identity are refused."""
    qs, ws, growth = synthetic(sites=("hold", "swap", "publish"), per_site=140)
    assert check(qs, ws, growth) == []
    cl = readerpaths.claims(ws, "flush")
    assert len(cl) == 140 and cl[0] == {"writer": 0, "statement": 0, "pages": 8, "holds": 1, "extends": 0, "shape": "in_hold"}
    qs, ws, growth = synthetic(sites=("hold", "swap", "publish"), per_site=140, pages=80)  # flush claims of 80 pages: the pre-extension path
    why = check(qs, ws, growth)
    assert any("under 100" in p and "140 of 140 flush claims aren't the in_hold path" in p for p in why), why
    qs, ws, growth = synthetic(kind="merge", per_site=140)
    assert check(qs, ws, growth, intended="merge") == [] and {c["shape"] for c in readerpaths.claims(ws, "merge")} == {"pre_extended"}
    qs, ws, growth = synthetic(kind="merge", per_site=140, pages=40)  # merges this small extend inside their hold: not the merge path
    assert any("aren't the pre_extended path" in p for p in check(qs, ws, growth, intended="merge"))
    anon = [{k: v for k, v in w.items() if k not in ("writer", "statement")} for w in ws]
    assert "claim identity" in check(qs, anon, growth, intended="merge")[0]


def test_a_merge_off_case_needs_no_extend_overlap_a_merge_case_needs_all_four():
    """Finding 12: a flush claim of at most 64 pages extends inside its hold on W0m and head, so no `extend` window outside a hold exists."""
    qs, ws, growth = synthetic(sites=("hold", "swap", "publish"), per_site=140)
    assert readerpaths.required_sites("flush") == ("hold", "swap", "publish") and readerpaths.required_sites("merge") == readerpaths.SITES
    assert check(qs, ws, growth) == []  # merge off: valid with no extend overlap at all
    qs, ws, growth = synthetic(kind="merge", sites=("hold", "swap", "publish"), per_site=140)
    assert any("extend" in p and "under 100" in p for p in check(qs, ws, growth, intended="merge"))
