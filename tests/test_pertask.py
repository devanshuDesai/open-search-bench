"""bench.pertask over synthetic records (Task 10 Step 4; `pertask_decisions`): R28's verdicts on the
per-run statistics, the A/A calibration, the evidence checks, the pair order, missing paths and exit
codes. The records are shaped as writepath.sh's `release_paths` and `static` produce them."""

import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from pgsim import Sim, SimConn

from bench import pertask, releasepaths, writepath, writes

N = 1000
TUPLE = "off,off,off,4"


def insert_rec(tail, new, *, pair, role, set_, started, binary="t9", tuple_=TUPLE, evidence=None, n=N, smoke=False, commit=None):
    ev = {"statements": 2 * n, "growth_blocks": n, "new_page_growth": n, "other_growth": 0, "segments": 0, "generation_delta": 0, "flushes": 0, "pending_rows": 2 * n,
          "start": {"segments": 0, "pending_rows": 0, "claims": 0, "generation": 2}, **(evidence or {})}
    ev = {"reps": [ev]}
    return {"command": "release_paths", "case": "insert", "binary": binary, "tuple": tuple_, "smoke": smoke, "started": started, "invalid": None,
            "splits": {"tail": [tail] * n, "new_page": [new] * n}, "evidence": ev, "need": {"tail": n, "new_page": n},
            "labels": {"pt": "c", "group": "insert", "set": set_, "pair": str(pair), "role": role}, "commit": commit or ("h" if role == "head" and set_ == "head" else "b")}


def write(tmp_path, recs):
    for i, r in enumerate(recs):
        (tmp_path / f"writepath-release_paths-{i}.json").write_text(json.dumps(r))


def campaign(tmp_path, aa_ratio, head_ratios, *, base=100.0, new_base=500.0, aa_ratios=None):
    """An A/A set of 5 pairs and HEAD's pairs, each in R28's order; HEAD's values are base x ratio."""
    recs, t = [], 0.0
    aa = aa_ratios or [aa_ratio] * 5
    for k, ratio in enumerate(aa, 1):
        for role in pertask.roles(k):
            t += 1
            recs.append(insert_rec(base * (ratio if role == "head" else 1), new_base * (ratio if role == "head" else 1), pair=k, role=role, set_="aa", started=t))
    for k, ratio in enumerate(head_ratios, 1):
        for role in pertask.roles(k):
            t += 1
            recs.append(insert_rec(base * (ratio if role == "head" else 1), new_base * (ratio if role == "head" else 1), pair=k, role=role, set_="head", started=t,
                                   binary="head@T11" if role == "head" else "t9"))
    write(tmp_path, recs)
    return recs


def run(tmp_path, group="insert"):
    paths = [p for p in pertask.PATHS if p.group == group]
    return pertask.judge(str(tmp_path), "c", paths)


def line(lines, key, stat):
    return next(x for x in lines if x.path == key and x.stat == stat)


def test_nine_of_ten_pairs_five_percent_slower_is_a_cost(tmp_path):
    campaign(tmp_path, 1.0, [1.05] * 9 + [1.0])
    lines = run(tmp_path)
    for key in ("insert/tail", "insert/new_page"):
        for stat in ("p50", "p99"):
            x = line(lines, key, stat)
            assert (x.n, x.verdict, x.cost) == (10, "fail", "cost") and x.m == pytest.approx(1.05), x
    assert pertask.exit_code(lines) == 1


def test_one_percent_faster_in_every_pair_passes_at_no_cost(tmp_path):
    campaign(tmp_path, 1.0, [0.99] * 5)
    lines = run(tmp_path)
    assert all((x.verdict, x.cost) == ("pass", "no cost") for x in lines), lines
    assert pertask.exit_code(lines) == 0
    x = line(lines, "insert/tail", "p50")
    assert x.n == 5 and x.U == pytest.approx(0.99) and x.Lo == pytest.approx(0.99) and x.noise == pytest.approx(0.0)


def test_unresolved_first_stage_asks_for_n2(tmp_path):
    campaign(tmp_path, 1.0, [1.0, 1.0, 1.0, 1.0, 1.035])  # U = 1.035 > 1 + tau (F: 1.02), the median is 1.0
    lines = run(tmp_path)
    assert line(lines, "insert/tail", "p50").verdict == "needs n2" and pertask.exit_code(lines) == 10


def test_a_noisy_calibration_makes_every_path_of_the_set_invalid(tmp_path):
    campaign(tmp_path, 1.0, [0.99] * 5, aa_ratios=[1.00, 1.01, 0.99, 1.02, 1.40])
    lines = run(tmp_path)
    assert all(x.verdict == "invalid" and x.cost == "invalid" for x in lines) and all(x.noise == pytest.approx(0.40) for x in lines)
    assert pertask.exit_code(lines) == 1


def test_a_run_without_its_evidence_is_invalid(tmp_path):
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    bad = next(r for r in recs if r["labels"]["set"] == "head" and r["labels"]["pair"] == "3" and r["labels"]["role"] == "head")
    bad["evidence"]["reps"][0]["growth_blocks"] = 0  # a new_page split with no growth
    write(tmp_path, recs)
    lines = run(tmp_path)
    x = line(lines, "insert/new_page", "p50")
    assert x.verdict == "invalid" and "pair 3 head" in x.note and "contract" in x.note
    assert pertask.exit_code(lines) == 1


def test_an_undersized_run_is_invalid_never_a_pass(tmp_path):
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    for r in recs:
        if r["labels"]["set"] == "head" and r["labels"]["pair"] == "2" and r["labels"]["role"] == "base":
            r["splits"]["tail"] = r["splits"]["tail"][:999]  # one under p99's 1,000
            r["need"]["tail"] = 999
    write(tmp_path, recs)
    lines = run(tmp_path)
    assert line(lines, "insert/tail", "p99").verdict == "invalid" and "undersized: 999" in line(lines, "insert/tail", "p99").note
    assert line(lines, "insert/tail", "p50").verdict == "pass"  # p50 needs 20; the same run serves it
    assert pertask.exit_code(lines) == 1


def test_a_missing_path_is_reported_and_exits_nonzero(tmp_path):
    campaign(tmp_path, 1.0, [0.99] * 5)
    lines = pertask.judge(str(tmp_path), "c", [p for p in pertask.PATHS if p.group in ("insert", "flush_small")])
    miss = [x for x in lines if x.path.startswith("flush_small")]
    assert miss and all(x.verdict == "missing" and x.cost == "missing" for x in miss)
    assert pertask.exit_code(lines) == 1
    assert "missing" in pertask.table(lines)


def test_a_pair_order_that_isnt_r28s_is_refused(tmp_path):
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    heads = [r for r in recs if r["labels"]["set"] == "head"]
    heads[0]["started"], heads[1]["started"] = heads[1]["started"], heads[0]["started"]  # pair 1 ran base, head
    write(tmp_path, recs)
    x = line(run(tmp_path), "insert/tail", "p50")
    assert x.verdict == "refused" and "not R28's" in x.note


def test_a_merge_off_path_runs_the_same_tuple_on_both_sides(tmp_path):
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    for r in recs:
        if r["labels"]["set"] == "head" and r["labels"]["role"] == "head" and r["labels"]["pair"] == "1":
            r["tuple"] = "on,off,off,4"
    write(tmp_path, recs)
    x = line(run(tmp_path), "insert/tail", "p50")
    assert x.verdict == "refused" and "pair 1 head ran on,off,off,4" in x.note
    for r in recs:
        if r["labels"]["set"] == "head" and r["labels"]["role"] == "base" and r["labels"]["pair"] == "1":
            r["tuple"] = "on,off,off,4"  # both sides agree on a tuple that isn't the path's
    write(tmp_path, recs)
    assert line(run(tmp_path), "insert/tail", "p50").verdict in ("invalid", "refused")


def test_records_of_the_wrong_binary_or_build_are_refused(tmp_path):
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    recs[-1]["binary"] = "head@T7"
    write(tmp_path, recs)
    assert "ran on head@T7" in line(run(tmp_path), "insert/tail", "p50").note
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    recs[-2]["commit"] = "other"
    write(tmp_path, recs)
    assert "more than one build" in line(run(tmp_path), "insert/tail", "p50").note


def test_smoke_records_count_only_in_a_dry_run(tmp_path):
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    for r in recs:
        r["smoke"] = True
        r["need"] = {"tail": 30, "new_page": 30}
    write(tmp_path, recs)
    assert line(run(tmp_path), "insert/tail", "p50").verdict == "invalid"
    paths = [p for p in pertask.PATHS if p.group == "insert"]
    dry = pertask.judge(str(tmp_path), "c", paths, dry=True)
    assert line(dry, "insert/tail", "p50").verdict == "pass"
    assert "DRY RUN" in pertask.table(dry, dry=True)


def test_plan_runs_in_r28s_order(tmp_path):
    runs = pertask.plan("insert", "n1", "c")
    assert [r["args"][-1].split(",role=")[1] for r in runs] == ["head", "base", "base", "head", "head", "base", "base", "head", "head", "base"]
    assert [r["side"] for r in runs[:4]] == ["head", "t9", "t9", "head"] and all(r["command"] == "release_paths" for r in runs)
    aa = pertask.plan("insert", "aa", "c")
    assert {r["side"] for r in aa} == {"t9"} and len(aa) == 10  # the baseline against itself
    n2 = pertask.plan("insert", "n2", "c")
    assert len(n2) == 10 and n2[0]["args"][-1].endswith("pair=6,role=base") and "--case" in n2[0]["args"]
    assert pertask.plan("static", "n1", "c")[0]["command"] == "static" and "--case" not in pertask.plan("static", "n1", "c")[0]["args"]
    assert pertask.stages_for("insert") == (5, 10)


def test_every_release_path_has_a_sample_size_the_fixture_reaches():
    for p in pertask.PATHS:
        if p.command != "release_paths":
            continue
        assert p.stat in ("p50", "p99", "p999") and p.split in releasepaths.NEED[p.case]
        q = max((x.stat for x in pertask.PATHS if x.case == p.case and x.split == p.split), key=lambda s: releasepaths.MIN_OBS[s])
        assert releasepaths.NEED[p.case][p.split] == q, p
        assert releasepaths.params(p.case, False)["need"][p.split] >= releasepaths.MIN_OBS[q]
    assert {p.key for p in pertask.PATHS if p.core} >= {"insert/tail", "insert/new_page", "flush_small/flush", "flush_large/flush", "pending_flush_overflow/flush",
                                                        "bulk_delete_warm/vacuum", "vacuum_noop/vacuum", "static/warm", "static/fresh"}


def test_static_reads_its_queries_and_a_flush_invalidates(tmp_path):
    recs = []
    t = 0.0
    for set_, ratios in (("aa", [1.0] * 5), ("head", [0.99] * 5)):
        for k, ratio in enumerate(ratios, 1):
            for role in pertask.roles(k):
                t += 1
                v = 100.0 * (ratio if role == "head" and set_ == "head" else 1.0)
                recs.append({"command": "static", "binary": "head@T11" if role == "head" and set_ == "head" else "t9", "tuple": TUPLE, "smoke": False, "started": t,
                             "invalid": None, "flushes": 0 if not (set_ == "head" and k == 2 and role == "base") else 1, "labels": {"pt": "c", "group": "static", "set": set_,
                             "pair": str(k), "role": role}, "commit": "h" if role == "head" and set_ == "head" else "b",
                             **{side: {"p50_us": v, "samples_us": [v] * 1000} for side in ("warm", "fresh")}})
    write(tmp_path, recs)
    x = line(run(tmp_path, "static"), "static/warm", "p99")
    assert x.verdict == "invalid" and "flushes in a no-flush list" in x.note
    for r in recs:
        r["flushes"] = 0
    write(tmp_path, recs)
    lines = run(tmp_path, "static")
    assert {(x.path, x.stat) for x in lines} == {("static/warm", "p50"), ("static/warm", "p99"), ("static/fresh", "p50"), ("static/fresh", "p99")}
    assert all((x.verdict, x.cost) == ("pass", "no cost") for x in lines)


def test_cli_judge_prints_the_ledger_and_returns_the_exit_code(tmp_path, capsys):
    campaign(tmp_path, 1.0, [1.05] * 9 + [1.0])
    rc = pertask.main(["judge", "--campaign", "c", "--group", "insert", "--dir", str(tmp_path), "--json", str(tmp_path / "ledger.json")])
    out = capsys.readouterr().out
    assert rc == 1 and out.splitlines()[0].split()[:8] == ["path", "statistic", "n", "m", "U", "Lo", "verdict", "cost"]
    assert "insert/new_page" in out and json.loads((tmp_path / "ledger.json").read_text())[0]["cost"] == "cost"
    assert pertask.main(["plan", "--group", "insert", "--stage", "aa", "--campaign", "c"]) == 0


def merge_on_rec(binary, role, pair, set_, started, us, tuple_, positions=None, n=4000):
    ev = {"side": "head" if binary.startswith("head") else "w0", "flushes": n, "expected_flushes": n, "positions": positions or {}, "classes": {}, "others": {}, "unattributed": 0,
          "unattributed_first": None, "merged_publications": len((positions or {}).get("merged", []))}
    splits = {"flush": [us] * n} if ev["side"] == "w0" else {k: [us] * len(v) for k, v in (positions or {}).items()}
    if ev["side"] != "w0":
        ev["classes"] = {k: len(v) for k, v in (positions or {}).items()}
    return {"command": "release_paths", "case": "merge_on", "binary": binary, "tuple": tuple_, "smoke": False, "started": started, "invalid": None, "splits": splits,
            "evidence": ev, "need": {}, "labels": {"pt": "c", "group": "merge_on", "set": set_, "pair": str(pair), "role": role},
            "commit": "h" if binary.startswith("head") and set_ == "head" else "b"}


def test_merge_on_judges_heads_class_against_w0_at_the_same_ordinals(tmp_path):
    pos = {"merged": list(range(2, 4001, 2)), "not_merged": list(range(1, 4000, 2))}
    recs, t = [], 0.0
    for set_, ratio in (("aa", 1.0), ("head", 0.99)):
        for k in range(1, 6):
            for role in pertask.roles(k):
                t += 1
                head = role == "head" and set_ == "head"
                recs.append(merge_on_rec("head@T11" if head else "w0", role, k, set_, t, 100.0 * (ratio if head else 1.0), "off,on,on,4" if head else "off,on,off,4",
                                         pos if head else None))
    write(tmp_path, recs)
    lines = run(tmp_path, "merge_on")
    assert {(x.path, x.stat) for x in lines} == {(f"merge_on/{s}", st) for s in ("merged", "not_merged") for st in ("p50", "p99")}
    assert all((x.verdict, x.cost) == ("pass", "no cost") for x in lines), lines
    assert line(lines, "merge_on/merged", "p99").judged_as == "outcome_p99" and line(lines, "merge_on/merged", "p50").judged_as == "n/c"
    # W0 with fewer flushing statements than HEAD's ordinals reach is refused
    for r in recs:
        if r["labels"]["set"] == "head" and r["binary"] == "w0" and r["labels"]["pair"] == "2":
            r["splits"]["flush"] = r["splits"]["flush"][:3000]
            r["evidence"]["flushes"] = 3000
    write(tmp_path, recs)
    assert line(run(tmp_path, "merge_on"), "merge_on/merged", "p99").verdict == "invalid"
    # W0 must run HEAD's tuple without its switches
    for r in recs:
        if r["binary"] == "w0" and r["labels"]["set"] == "head":
            r["tuple"] = "off,off,off,4"
            r["splits"]["flush"] = [100.0] * 4000
            r["evidence"]["flushes"] = 4000
    write(tmp_path, recs)
    assert "not off,on,off,4" in line(run(tmp_path, "merge_on"), "merge_on/merged", "p50").note


def test_a_matched_paths_aa_reads_the_ordinals_its_comparison_reads(tmp_path):
    """Finding 15 (review M7): a matched path compares HEAD's class with the baseline's statements at that class's ordinals (here
    1,000 of 4,000), so its A/A check reads the same ordinals of both A/A runs, not every flushing statement: A/A runs 10% apart
    at exactly those ordinals are over tau, though every statement's p50 reads them equal."""
    pos = {"merged": list(range(2, 2001, 2)), "not_merged": list(range(1, 2000, 2))}
    at, recs, t = set(pos["merged"]), [], 0.0
    for set_ in ("aa", "head"):
        for k in range(1, 6):
            for role in pertask.roles(k):
                t += 1
                head = role == "head" and set_ == "head"
                r = merge_on_rec("head@T11" if head else "w0", role, k, set_, t, 100.0, "off,on,on,4" if head else "off,on,off,4", pos if head else None)
                if set_ == "aa" and role == "head":
                    r["splits"]["flush"] = [110.0 if i in at else 100.0 for i in range(1, 4001)]  # the merged class's ordinals 10% slower
                recs.append(r)
    write(tmp_path, recs)
    got = line(run(tmp_path, "merge_on"), "merge_on/merged", "p50")
    assert got.noise == pytest.approx(0.1) and "A/A noise 0.100 over tau" in got.note, got
    assert line(run(tmp_path, "merge_on"), "merge_on/not_merged", "p50").noise == 0  # the other class's ordinals ran equal
    for f in tmp_path.iterdir():
        f.unlink()
    write(tmp_path, [r for r in recs if r["labels"]["set"] == "aa"])
    got = line(run(tmp_path, "merge_on"), "merge_on/merged", "p50")
    assert got.noise is None and "HEAD's ordinals" in got.note, got  # nothing to read A/A at before HEAD's class is known


def test_reader_paths_judge_every_query_and_check_their_contract(tmp_path):
    base = {"case": "empty", "merge_on": False, "shared_buffers": "1GB", "expected_shared_buffers": "1GB", "growth_blocks": 50, "generation_delta": 10, "segments_delta": 10,
            "io_delta": None, "writers": [{"w": i, "flushes": 3, "pressure": False, "merges": None, "publish_wait_ms": None, "structure_waits": None} for i in range(4)]}
    recs, t = [], 0.0
    for set_, ratio in (("aa", 1.0), ("head", 0.99)):
        for k in range(1, 6):
            for role in pertask.roles(k):
                t += 1
                head = role == "head" and set_ == "head"
                v = 100.0 * (ratio if head else 1.0)
                recs.append({"command": "reader_release", "case": "reader_release", "binary": "head@T11" if head else "t9", "tuple": TUPLE, "smoke": False, "started": t,
                             "invalid": None, "splits": {"query": [v] * 10_000}, "evidence": dict(base), "need": {"query": 10_000},
                             "labels": {"pt": "c", "group": "rr_empty", "set": set_, "pair": str(k), "role": role}, "commit": "h" if head else "b"})
    write(tmp_path, recs)
    lines = run(tmp_path, "rr_empty")
    assert {(x.path, x.stat) for x in lines} == {("rr_empty/query", "p50"), ("rr_empty/query", "p999")}
    assert all((x.verdict, x.cost) == ("pass", "no cost") for x in lines), lines
    recs[-1]["evidence"]["growth_blocks"] = 0  # the empty case's flushes never extended the file
    write(tmp_path, recs)
    x = line(run(tmp_path, "rr_empty"), "rr_empty/query", "p50")
    assert x.verdict == "invalid" and "never extended" in x.note
    recs[-1]["evidence"]["growth_blocks"] = 50
    recs[-1]["splits"]["query"] = [100.0] * 9_999  # one under the p999's 10,000
    write(tmp_path, recs)
    assert "undersized: 9999" in line(run(tmp_path, "rr_empty"), "rr_empty/query", "p999").note


def reader_recs(group, head_tuple, evidence, base_tuple="off,on,off,4", base_binary="w0"):
    """An A/A set and HEAD's pairs of a reader group, every query 100 us (HEAD's 99 us): only the records' tuples and evidence differ."""
    recs, t = [], 0.0
    for set_, ratio in (("aa", 1.0), ("head", 0.99)):
        for k in range(1, 6):
            for role in pertask.roles(k):
                t += 1
                head = role == "head" and set_ == "head"
                recs.append({"command": "reader_release", "case": "reader_release", "binary": "head@T11" if head else base_binary, "tuple": head_tuple if head else base_tuple,
                             "smoke": False, "started": t, "invalid": None, "splits": {"query": [100.0 * (ratio if head else 1.0)] * 10_000, "writer_flush": [50.0] * 1000},
                             "evidence": json.loads(json.dumps(evidence)), "need": {"query": 10_000},
                             "labels": {"pt": "c", "group": group, "set": set_, "pair": str(k), "role": role}, "commit": "h" if head else "b"})
    return recs


SCRIPT = os.path.join(os.path.dirname(__file__), "..", "gates", "gate-wp", "writepath.sh")


def produce(monkeypatch, out_dir, run, sim_for):
    """One planned run as the gate makes it: writepath.sh's own arguments for its side (WRITEPATH_DRY), then bench.writepath on the
    stand-in server with them, the plan's label and smoke sizes small enough for a test. Returns the record it wrote."""
    dry = subprocess.run(["sh", SCRIPT, run["command"], run["name"], run["side"], *run["args"][:run["args"].index("--")]], capture_output=True, text=True,
                         env={**os.environ, "WRITEPATH_DRY": "1"}, check=True).stdout.split()
    args = dry[dry.index(run["command"]):next(i for i, x in enumerate(dry) if x.startswith("autovacuum="))]
    out = out_dir / f"writepath-{run['command']}-{run['name']}.json"
    args[args.index("--out") + 1] = str(out)
    sim = sim_for(args[args.index("--binary") + 1])
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: SimConn(sim, name))
    writepath.main(args + run["args"][run["args"].index("--") + 1:] + ["--param", "need=" + json.dumps({"query": 60, "writer_flush": 5}), "--param", "seconds=20", "--param", "threshold=16384"])
    return json.loads(out.read_text())


def test_the_writers_flush_p99_compares_real_w0_and_head_records(tmp_path, monkeypatch, capsys):
    """Codex I3: rr_on_empty's writer_flush p99 compares W0's flushing statements with HEAD's. writepath.sh runs W0 on HEAD's tuple
    without its switches (off,r,off,t), so the producer can't take the path's schedule from the effective tuple: every W0 run, the
    A/A set's included, must still collect the writers' flushing statements and wait for their minimum, while the merge evidence
    stays HEAD's. The records here are the producer's own, made from the plan's calls through the gate script's arguments, and the
    pair judge reads every pair of them, with the measure twin the path's publication waits need (Codex M3)."""
    # every statement takes 100 us, so the A/A set calibrates and the verdict is the comparison's; the statements timed are the producer's
    monkeypatch.setattr(releasepaths.Run, "timed", staticmethod(lambda c, sql, args=None: (c.execute(sql, args), 100.0)[1]))
    recs = []
    for stage in ("aa", "n1", "twin"):
        for r in pertask.plan("rr_on_empty", stage, "c", smoke=True):
            recs.append(produce(monkeypatch, tmp_path, r, lambda b: Sim(b, merge_every=1)))
    capsys.readouterr()
    lines = pertask.judge(str(tmp_path), "c", [p for p in pertask.PATHS if p.group == "rr_on_empty"], dry=True)
    x = line(lines, "rr_on_empty/writer_flush", "p99")
    assert (x.n, x.verdict, x.cost) == (5, "pass", "no cost"), x
    w0, head = [r for r in recs if r["binary"] == "w0"], [r for r in recs if r["binary"] == "head@T11"]
    assert len(w0) == 15 and all(len(r["splits"]["writer_flush"]) >= 5 and r["evidence"]["merge_on"] is False and r["invalid"] is None for r in w0)
    assert len(head) == 5 and all(r["evidence"]["merge_on"] is True and r["invalid"] is None for r in head), [r["problems"] for r in head]
    (twin,) = [r for r in recs if r["binary"] == "head-m@T11"]  # Codex M3: the measured writers' own publication waits
    assert twin["invalid"] is None and all(w["publication_waits"] > 0 for w in twin["evidence"]["writers"]), twin["problems"]


MERGED = {"case": "empty", "merge_on": True, "shared_buffers": "1GB", "expected_shared_buffers": "1GB", "growth_blocks": 50, "generation_delta": 30, "segments_delta": 2,
          "io_delta": None, "writers": [{"w": i, "flushes": 3, "pressure": False, "merges": 2, "publish_wait_ms": 1.5, "structure_waits": 1} for i in range(4)]}


def test_a_merge_on_path_refuses_a_head_record_that_ran_merge_off(tmp_path):
    """I2 (finding 14): a merge-on path's HEAD record that ran with merge_on_insert off is refused, whatever its own contract says (a merge-off
    reader run has no merge evidence to check, so its contract passes): HEAD ran HEAD's tuple without the switch, W0 the baseline's."""
    off = dict(MERGED, merge_on=False, generation_delta=12, segments_delta=12, writers=[dict(w, merges=None, publish_wait_ms=None, structure_waits=None) for w in MERGED["writers"]])
    write(tmp_path, reader_recs("rr_on_empty", "off,on,off,4", off))
    for key, stat in (("rr_on_empty/query", "p50"), ("rr_on_empty/query", "p999"), ("rr_on_empty/writer_flush", "p99")):
        x = line(run(tmp_path, "rr_on_empty"), key, stat)
        assert x.verdict == "refused" and "merge on" in x.note, x
    # the positive control: the same records with HEAD's merge on (and its merges shown) pass, with the writers' twin (Codex M3)
    write(tmp_path, reader_recs("rr_on_empty", "off,on,on,4", MERGED) + [reader_twin()])
    lines = run(tmp_path, "rr_on_empty")
    assert all((x.verdict, x.cost) == ("pass", "no cost") for x in lines), lines


def reader_twin(writers=None, binary="head-m@T11"):
    """rr_on_empty's measure twin: MERGED's evidence, each measured writer's own publication_waits read (measure_waits), on HEAD's measure build."""
    ev = json.loads(json.dumps(MERGED))
    ev["writers"] = writers or [dict(w, publication_waits=1) for w in ev["writers"]]
    return {"command": "reader_release", "case": "reader_release", "binary": binary, "tuple": "off,on,on,4", "smoke": False, "started": 99.0, "invalid": None,
            "splits": {"query": [100.0] * 10_000, "writer_flush": [50.0] * 1000}, "evidence": ev, "need": {"query": 10_000},
            "labels": {"pt": "c", "group": "rr_on_empty", "set": "twin", "pair": "1", "role": "head"}, "commit": "h"}


def test_the_writers_flush_path_needs_its_measured_writers_publication_waits(tmp_path):
    """Codex M3: a release build counts a writer's publication waits only together with its other structure-lock waits, so
    rr_on_empty's writer_flush path, like a free-list path, also needs its measure twin: the same case and schedule once on HEAD's
    measure build, where each measured writer's own publication_waits must be positive. Without the twin the path is missing; with a
    writer that never waited to publish there, or no publication_waits read, invalid. The group's query paths need no twin."""
    recs = reader_recs("rr_on_empty", "off,on,on,4", MERGED)
    write(tmp_path, recs)
    lines = run(tmp_path, "rr_on_empty")
    x = line(lines, "rr_on_empty/writer_flush", "p99")
    assert (x.verdict, x.cost) == ("missing", "missing") and "measure twin" in x.note, x
    assert all((y.verdict, y.cost) == ("pass", "no cost") for y in lines if y.path == "rr_on_empty/query"), lines
    write(tmp_path, recs + [reader_twin()])
    assert all((y.verdict, y.cost) == ("pass", "no cost") for y in run(tmp_path, "rr_on_empty")), run(tmp_path, "rr_on_empty")
    idle = [dict(w, publication_waits=0 if w["w"] == 3 else 1) for w in MERGED["writers"]]  # writer 3 waited only for other kinds
    write(tmp_path, recs + [reader_twin(idle)])
    x = line(run(tmp_path, "rr_on_empty"), "rr_on_empty/writer_flush", "p99")
    assert x.verdict == "invalid" and "twin" in x.note and "writers [3]" in x.note, x
    write(tmp_path, recs + [reader_twin(MERGED["writers"])])  # no publication_waits read: not a measure build's record
    x = line(run(tmp_path, "rr_on_empty"), "rr_on_empty/writer_flush", "p99")
    assert x.verdict == "invalid" and "measure build" in x.note, x
    (twin,) = pertask.plan("rr_on_empty", "twin", "c")
    assert twin["command"] == "reader_release" and twin["args"][:2] == ["--build", "measure"] and twin["args"][twin["args"].index("--case") + 1] == "empty"
    assert twin["args"][twin["args"].index("--tuple") + 1] == "off,on,on,4" and pertask.plan("rr_empty", "twin", "c") == []


def test_each_path_runs_its_own_tuple():
    """I2: the tuple is the path's, never one default for every group: a merge-off group plans K0 on both sides, a merge-on group HEAD's
    merge-on tuple (writepath.sh runs W0 as off,r,off,t)."""
    assert {p.tuple_ for p in pertask.PATHS if p.side == "t9"} == {"off,off,off,4"}
    assert {p.tuple_ for p in pertask.PATHS if p.side == "base"} == {"off,on,on,4"}
    for group, want in (("insert", "off,off,off,4"), ("rr_empty", "off,off,off,4"), ("rr_on_empty", "off,on,on,4"), ("merge_on", "off,on,on,4")):
        for stage in ("aa", "n1", "n2"):
            for r in pertask.plan(group, stage, "c"):
                assert r["args"][r["args"].index("--tuple") + 1] == want, (group, stage, r)


def test_a_record_of_another_tuple_is_refused(tmp_path):
    """I2: a merge-off path's records ran K0 on both sides; a pair whose tuples agree on another tuple is refused all the same (the path's
    tuple, not the pair's agreement, is the check), and so is an A/A run of another tuple."""
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    for r in recs:
        if r["labels"]["set"] == "head":
            r["tuple"] = "off,on,off,4"
    write(tmp_path, recs)
    x = line(run(tmp_path), "insert/tail", "p50")
    assert x.verdict == "refused" and "off,off,off,4" in x.note, x
    recs = campaign(tmp_path, 1.0, [0.99] * 5)
    recs[0]["tuple"] = "off,on,off,4"  # an A/A run
    write(tmp_path, recs)
    x = line(run(tmp_path), "insert/tail", "p50")
    assert x.verdict == "invalid" and "A/A" in x.note and "off,off,off,4" in x.note, x



def recycle_rec(us, *, pair, role, set_, started, binary="t9", seed=0, params=None, free=(0, 6), meta=None):
    head, twin, meta = binary.startswith("head"), binary.startswith("head-m"), meta or free  # head's index_info reads the free runs (fix 1); a measure build, the twin's too
    r = {"control_pages": 3, "control_growth": 4, "claims_before": 0, "claims_after": 0, "segments_before": 7, "segments_after": 7, "pages": 3, "growth_after": 1,
         "free_runs_before": free[0] if twin else None, "free_runs_after": free[1] if twin else None,
         "meta_free_runs_before": meta[0] if head else None, "meta_free_runs_after": meta[1] if head else None}
    return {"command": "release_paths", "case": "vacuum_recycle", "binary": binary, "tuple": TUPLE, "smoke": False, "started": started, "invalid": None,
            "splits": {"vacuum": [us] * 40}, "evidence": {"reps": [r] * 40, "free_runs_source": "meta" if head else "file"}, "need": {"vacuum": 40}, "seed": seed, "params": params or releasepaths.params("vacuum_recycle", False),
            "labels": {"pt": "c", "group": "vacuum_recycle", "set": set_, "pair": str(pair), "role": role}, "commit": "h" if role == "head" and set_ == "head" else "b"}


def recycle_campaign(tmp_path, twin=None, meta=None):
    recs, t = [], 0.0
    for set_ in ("aa", "head"):
        for k in range(1, 6):
            for role in pertask.roles(k):
                t += 1
                recs.append(recycle_rec(99.0 if role == "head" and set_ == "head" else 100.0, pair=k, role=role, set_=set_, started=t,
                                        binary="head@T11" if role == "head" and set_ == "head" else "t9", meta=meta))
    write(tmp_path, recs + ([twin] if twin else []))


def test_a_path_with_a_measure_twin_needs_its_record(tmp_path):
    """Finding 17 (review M6): the twin pertask names is run and judged. A path whose evidence release can't read (the free runs)
    is missing without its twin's record, invalid when the twin's evidence fails or its schedule isn't HEAD's, and judged otherwise."""
    twin = lambda **kw: recycle_rec(100.0, **{"pair": 1, "role": "head", "set_": "twin", "started": 99.0, "binary": "head-m@T11", **kw})
    recycle_campaign(tmp_path)
    x = run(tmp_path, "vacuum_recycle")[0]
    assert (x.verdict, x.cost) == ("missing", "missing") and "measure twin" in x.note, x
    recycle_campaign(tmp_path, twin())
    x = run(tmp_path, "vacuum_recycle")[0]
    assert (x.verdict, x.cost) == ("pass", "no cost"), x
    recycle_campaign(tmp_path, twin(free=(0, 0)))
    x = run(tmp_path, "vacuum_recycle")[0]
    assert x.verdict == "invalid" and "twin" in x.note and "free runs" in x.note, x
    recycle_campaign(tmp_path, twin(seed=7))
    x = run(tmp_path, "vacuum_recycle")[0]
    assert x.verdict == "invalid" and "schedule" in x.note, x
    recycle_campaign(tmp_path, twin(binary="head@T11"))
    x = run(tmp_path, "vacuum_recycle")[0]
    assert x.verdict == "invalid" and "head-m@T11" in x.note, x
    plan = pertask.plan("vacuum_recycle", "twin", "c")
    assert len(plan) == 1 and plan[0]["side"] == "head" and plan[0]["args"][:2] == ["--build", "measure"] and "set=twin" in plan[0]["args"][-1]
    assert pertask.plan("insert", "twin", "c") == []  # no twin: nothing to run
    assert {p.group for p in pertask.PATHS if p.twin} == {"flush_fragmented", "fragmented_in_flight", "vacuum_recycle", "rr_on_empty"}


def test_a_head_release_records_own_free_runs_reach_the_verdict(tmp_path):
    """Finding 17: where index_info carries metapage.free_runs (head, fix 1), HEAD's release record judges the free list itself: a
    VACUUM that, by its own reading, recycled nothing makes the path invalid, whatever its twin shows; the twin's two readings must agree."""
    twin = lambda **kw: recycle_rec(100.0, **{"pair": 1, "role": "head", "set_": "twin", "started": 99.0, "binary": "head-m@T11", **kw})
    recycle_campaign(tmp_path, twin(), meta=(3, 3))
    x = run(tmp_path, "vacuum_recycle")[0]
    assert x.verdict == "invalid" and "metapage.free_runs" in x.note and "didn't add" in x.note, x
    recycle_campaign(tmp_path, twin(meta=(0, 5)))
    x = run(tmp_path, "vacuum_recycle")[0]
    assert x.verdict == "invalid" and "twin" in x.note and "disagree" in x.note, x
