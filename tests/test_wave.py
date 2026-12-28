"""The native wave gate (bitbm25 execution-and-scale plan, Task G1): its judged names, failure
attribution, report, verdicts and bench lock, without a server."""

import contextlib
import dataclasses
import json
import pathlib
import subprocess
import sys

import pytest

from bench import gate, wave


def test_judged_names():
    names = wave.judged_names([1, 8], [])
    assert len(names) == 16 * 2 + 10 == 42 and len(set(names)) == 42
    assert "clean:top10:or:c1:prep" in names and "churned:count:and:c8:plain" in names
    assert names[32:] == ["steady:top10", "steady:count", "cold:restart", "two-field:order", "two-field:other",
                          "sparse", "filter-top10", "sort-col", "agg-group", "size-build"]
    one = wave.judged_names([1, 8], [("snippet", "SELECT id FROM fn_docs WHERE body ==> %s")])
    assert len(one) == 43 and one[-1] == "snippet"
    three = wave.judged_names([1, 4, 8], [])
    assert len(three) == 16 * 3 + 10 == 58 and "clean:top10:and:c4:plain" in three


def fake(fail):
    def runner(side, name):
        if (side, name) in fail:
            raise RuntimeError(f"{name} on {side}")
        return gate.Run(name, qps=100.0, p99_ms=10.0)

    return runner


def gate_run(names, runner, baselines=("pre", "prev"), session=lambda side: contextlib.nullcontext()):
    res, errors = {}, {}
    wave.run_pair(0, baselines, names, runner, res, errors, session)
    return wave.judge(baselines, res, errors, names, max_pairs=1)


def test_failure_attribution():
    names = ["clean:top10:or:c1:prep", "sparse", "snippet"]
    v = gate_run(names, fake({("head", "sparse")}))
    assert v["sparse"]["prev"].verdict == "fail: RuntimeError('sparse on head')"
    assert v["sparse"]["pre"].verdict.startswith("fail")  # head can't run it: fails against every baseline
    assert wave.failed(v) == ["sparse"]
    v = gate_run(names, fake({("prev", "snippet")}))
    assert v["snippet"]["prev"].verdict == "reported (baseline can't run it): RuntimeError('snippet on prev')"
    assert v["snippet"]["pre"].verdict == "reported"  # a module workload: reported against pre
    assert v["clean:top10:or:c1:prep"]["pre"].verdict == "pass"  # judged against both baselines
    assert wave.failed(v) == []


def test_pairs_alternate_against_each_baseline():
    seen = []

    @contextlib.contextmanager
    def session(side):
        seen.append(side)
        yield

    res, errors = {}, {}
    for pair in (0, 1):
        wave.run_pair(pair, ["pre", "prev"], ["sparse"], fake(set()), res, errors, session)
    assert seen == ["pre", "head", "prev", "head", "head", "pre", "head", "prev"]
    assert len(res["pre"]["head"]["sparse"]) == len(res["prev"]["head"]["sparse"]) == 2


def judged(ratios, name="clean:count:or:c8:plain"):
    res = {"prev": {"prev": {name: [gate.Run(name, 100.0, 10.0) for _ in ratios]},
                    "head": {name: [gate.Run(name, 100.0 * r, 10.0) for r in ratios]}}}
    return wave.judge(["prev"], res, {}, [name], max_pairs=10)[name]["prev"].verdict


def test_verdict_rules():
    assert judged([1.0] * 10) == "pass"
    assert judged([0.97] * 10) == "fail"
    straddle = [1.06, 0.92, 1.05, 0.91, 1.0]  # its interval straddles 0.95
    assert judged(straddle) == "more"
    assert judged(straddle * 2) == "inconclusive"


def test_size_build_row():
    res = {"prev": {"prev": {"size-build": [(1000, 10.0)] * 3}, "head": {"size-build": [(1010, 10.2)] * 3}}}
    v = wave.judge(["prev"], res, {}, ["size-build"], max_pairs=10)["size-build"]["prev"]
    assert v.verdict.startswith("pass") and "1,000 → 1,010" in v.verdict and abs(v.mean - 1.02) < 1e-9
    res["prev"]["head"]["size-build"] = [(1030, 10.0)] * 3  # index plus cache bytes past 1.02x
    assert wave.judge(["prev"], res, {}, ["size-build"], max_pairs=10)["size-build"]["prev"].verdict.startswith("fail")


def test_report_lines(tmp_path):
    ok = gate.Verdict("pass", 1.001, (0.98, 1.02), 1.0, (0.99, 1.01))
    verdicts = {
        "clean:top10:or:c1:prep": {"prev": ok, "pre": ok},
        "snippet": {"prev": ok, "pre": wave.row("reported (baseline can't run it): UndefinedObject('positions')")},
    }
    facts = {"dataset": "synthetic-500000", "commits": {"pre": "741d794", "prev": "ed045fb", "head": "abc1234"}, "pairs": 5}
    path = tmp_path / "wave-3.md"
    wave.report(3, verdicts, facts, path)
    lines = path.read_text().splitlines()
    assert "laptop" in lines[0] and "synthetic-500000" in lines[0]
    assert all(c in lines[0] for c in ("741d794", "ed045fb", "abc1234"))
    table = [line for line in lines if line.startswith("| ")]
    for col in ("ratio", "95% CI", "p99", "verdict", "pg_search"):
        assert col in table[0]
    rows = table[1:]
    assert len(rows) == 2
    assert rows[0].startswith("| clean:top10:or:c1:prep | 1.001 | [0.980, 1.020] | 1.000 | pass |")
    assert rows[0].endswith("| not run |")
    assert rows[1].startswith("| snippet | 1.001 |")
    assert "| - | - | - | reported (baseline can't run it): UndefinedObject('positions') |" in rows[1]


def test_bench_lock_is_a_directory(tmp_path):
    lock, quiet = tmp_path / "bench.lock", tmp_path / "quiet.lock"
    with wave.bench_lock(False, lock, quiet):
        assert lock.is_dir()
    assert not lock.exists()
    with pytest.raises(RuntimeError):
        with wave.bench_lock(False, lock, quiet):
            raise RuntimeError("a run that dies")
    assert not lock.exists()
    lock.mkdir()  # another session's
    with pytest.raises(SystemExit, match="held"):
        with wave.bench_lock(False, lock, quiet):
            pass
    assert lock.is_dir()  # still theirs


def sides_argv(tmp_path, commit="ed045fb"):
    """Two sides on one installed fake pg (its wave.commit written as `install` writes it)."""
    pg = tmp_path / "pg"
    pg.mkdir(exist_ok=True)
    (pg / "wave.commit").write_text(commit + "207a0c9\n")
    return ["3", "--dataset", "synthetic-10000", "--side", f"prev={pg}:{tmp_path / 'data-prev'}:{commit}",
            "--side", f"head={pg}:{tmp_path / 'data-head'}:{commit}"]


def test_judged_run_needs_quiet_lock(tmp_path):
    lock, quiet = tmp_path / "bench.lock", tmp_path / "quiet.lock"
    with pytest.raises(SystemExit, match="quiet.lock"):
        wave.main(sides_argv(tmp_path) + ["--pairs", "2"], lock=lock, quiet=quiet)
    assert not lock.exists()
    quiet.mkdir()
    with wave.bench_lock(True, lock, quiet):
        assert lock.is_dir()
    assert not lock.exists()


def test_docker_flags_check_docker_before_the_lock(tmp_path, monkeypatch):
    """--pg-search-docker and --tin-docker check Docker and their images first (D6 Step 3): Docker
    down stops before the lock is taken, naming the user's step."""
    from bench import competitors

    monkeypatch.setattr(competitors, "run_cmd", lambda cmd, input=None: subprocess.CompletedProcess(cmd, 1, "", "Cannot connect"))
    for flag in ("--pg-search-docker", "--tin-docker"):
        with pytest.raises(SystemExit, match="Docker isn't running"):
            wave.main(sides_argv(tmp_path) + ["--pairs", "1", flag], lock=tmp_path / "l", quiet=tmp_path / "q")
        assert not (tmp_path / "l").exists()


def test_docker_flags_run_the_competitors_alone(tmp_path, monkeypatch):
    """With Docker and the images there, the competitor phase runs alone under the bench lock: head's
    commit only (no install is checked: ours is built into each image), the shared server stopped
    and restarted around it, no native pair."""
    from bench import competitors

    seen = {}
    monkeypatch.setattr(competitors, "check", lambda engines, commit, run: seen.setdefault("check", (engines, commit)))

    def phase(a, commit, engines, run):
        seen["phase"] = (commit, engines, (tmp_path / "l").exists())
        return 0

    monkeypatch.setattr(competitors, "phase", phase)
    monkeypatch.setattr(wave, "_gate", lambda a, sides: pytest.fail("no native pair beside the competitors"))
    monkeypatch.setattr(wave, "_running", lambda pg, data: True)
    cmds = []
    monkeypatch.setattr(wave, "_cmd", lambda *cmd: cmds.append(cmd) or "")
    argv = ["3", "--dataset", "synthetic-10000", "--side", "head=/nonexistent:/nonexistent:ed045fb", "--pairs", "1", "--pg-search-docker", "--tin-docker"]
    assert wave.main(argv, lock=tmp_path / "l", quiet=tmp_path / "q") == 0
    assert seen == {"check": (["pg_search", "tin"], "ed045fb"), "phase": ("ed045fb", ["pg_search", "tin"], True)}
    assert [c[-1] for c in cmds] == ["stop", "start"] and not (tmp_path / "l").exists()
    with pytest.raises(SystemExit, match="--resume"):
        wave.main(argv + ["--resume", "2"], lock=tmp_path / "l", quiet=tmp_path / "q")


def test_baseline_failure_on_a_judged_row_is_inconclusive():
    v = gate_run(["clean:top10:or:c1:prep", "sparse"], fake({("prev", "clean:top10:or:c1:prep")}))
    assert v["clean:top10:or:c1:prep"]["prev"].verdict == "inconclusive: baseline failed: RuntimeError('clean:top10:or:c1:prep on prev')"
    assert wave.failed(v) == ["clean:top10:or:c1:prep"]
    # a baseline that ran a workload in one pair and failed it in the next could run it: not "reported"
    seen = []

    def flaky(side, name):
        seen.append(side)
        if seen.count("prev") == 2:
            raise RuntimeError("canceling statement due to statement timeout")
        return gate.Run(name, qps=100.0, p99_ms=10.0)

    res, errors = {}, {}
    for pair in (0, 1):
        wave.run_pair(pair, ["prev"], ["sparse"], flaky, res, errors, lambda side: contextlib.nullcontext())
    assert wave.judge(["prev"], res, errors, ["sparse"], 2)["sparse"]["prev"].verdict.startswith("inconclusive: baseline failed")


def test_server_control_failure_stops_the_gate():
    def runner(side, name):
        raise wave.ServerStop("stop: pg_ctl start: could not start server")

    with pytest.raises(wave.ServerStop):
        wave.run_pair(0, ["prev"], ["cold:restart"], runner, {}, {}, lambda side: contextlib.nullcontext())


def test_extend():
    more = {"sparse": {"prev": wave.row("more")}}
    assert wave.extend(more, {}, 5, 10, False)
    assert not wave.extend(more, {}, 10, 10, False)  # --max-pairs
    assert not wave.extend(more, {}, 5, 10, True)  # swap grew
    assert not wave.extend(more, {("head", "agg-group"): "boom"}, 5, 10, False)  # head failed: no pair changes that
    assert not wave.extend({"sparse": {"prev": wave.row("pass")}}, {}, 5, 10, False)


def test_side_checks(tmp_path):
    pg = tmp_path / "pg"
    pg.mkdir()
    sides = {"prev": wave.Side("prev", pg, tmp_path / "d1", "ed045fb"), "head": wave.Side("head", pg, tmp_path / "d2", "ed045fb")}
    with pytest.raises(SystemExit, match="wave.commit"):  # never installed by wave.install
        wave.check_sides(sides, "synthetic-10000")
    (pg / "wave.commit").write_text("ed045fb207a0c9\n")
    wave.check_sides(sides, "synthetic-10000")  # fresh data directories
    sides["head"].commit = "741d794"
    with pytest.raises(SystemExit, match="741d794"):
        wave.check_sides(sides, "synthetic-10000")
    sides["head"].commit, sides["head"].data = "ed045fb", tmp_path / "d1"
    with pytest.raises(SystemExit, match="share"):
        wave.check_sides(sides, "synthetic-10000")
    d2 = sides["head"].data = tmp_path / "d2"
    d2.mkdir()
    with pytest.raises(SystemExit, match="wave.stamp"):  # a data directory of unknown provenance
        wave.check_sides(sides, "synthetic-10000")
    (d2 / "wave.stamp").write_text(wave.stamp(sides["head"], "synthetic-500000"))
    with pytest.raises(SystemExit, match="synthetic-500000"):  # built for another dataset
        wave.check_sides(sides, "synthetic-10000")
    (d2 / "wave.stamp").write_text(wave.stamp(sides["head"], "synthetic-10000"))
    wave.check_sides(sides, "synthetic-10000")


def test_install_checks_the_worktree(tmp_path):
    repo = tmp_path / "src"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a").write_text("1")
    subprocess.run(git + ["add", "a"], check=True)
    subprocess.run(git + ["commit", "-qm", "one"], check=True)
    first = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    (repo / "a").write_text("2")
    subprocess.run(git + ["commit", "-qam", "two"], check=True)
    side = wave.Side("head", tmp_path / "pg", tmp_path / "data", first[:7])
    with pytest.raises(SystemExit, match="HEAD"):
        wave.install(side, repo)
    subprocess.run(git + ["checkout", "-q", first], check=True)
    (repo / "a").write_text("dirty")
    with pytest.raises(SystemExit, match="uncommitted"):
        wave.install(side, repo)
    assert not side.pg.exists()


REPO = pathlib.Path(__file__).resolve().parents[1]


def test_sigterm_releases_the_lock(tmp_path):
    lock = tmp_path / "bench.lock"
    code = (
        "import os, pathlib, signal, sys, time\n"
        "from bench import wave\n"
        "wave._gate = lambda a, sides: (os.kill(os.getpid(), signal.SIGTERM), time.sleep(30))\n"
        f"sys.exit(wave.main({sides_argv(tmp_path) + ['--pairs', '1']!r}, lock=pathlib.Path({str(lock)!r}), quiet=pathlib.Path({str(tmp_path / 'q')!r})))\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert r.returncode == 143, r.stderr
    assert not lock.exists()


def test_failed_start_still_cleans_up(tmp_path, monkeypatch):
    """pg_ctl start fails after the postmaster came up: the side's server is stopped, the shared
    server restarted (it was running), the lock removed, and the run exits 1."""
    from bench import corpus

    (tmp_path / "data" / "synthetic-10000").mkdir(parents=True)
    (tmp_path / "data" / "synthetic-10000" / "queries.jsonl").write_text(json.dumps({"kind": "or", "terms": ["w1"]}) + "\n")
    monkeypatch.setattr(corpus, "DATA", tmp_path / "data")
    monkeypatch.setattr(corpus, "load", lambda name: ["w1 w2"])
    monkeypatch.setattr(gate, "machine_ok", lambda prev, sh=None: (True, (0.0, 0, "1")))
    stopped, cmds = [], []

    def start(side):
        raise wave.ServerStop("stop: pg_ctl start: server did not start in time")

    monkeypatch.setattr(wave, "start", start)
    monkeypatch.setattr(wave, "stop", lambda side: stopped.append(side.name))
    monkeypatch.setattr(wave, "_running", lambda pg, data: True)
    monkeypatch.setattr(wave, "_cmd", lambda *cmd: cmds.append(cmd[-1]))
    lock = tmp_path / "bench.lock"
    rc = wave.main(sides_argv(tmp_path) + ["--pairs", "1", "--report", str(tmp_path / "r.md")], lock=lock, quiet=tmp_path / "q")
    assert rc == 1 and stopped == ["prev"] and cmds == ["stop", "start"] and not lock.exists()


def test_module_workloads():
    from bench import functions

    names = [n for n, _ in functions.WAVE_WORKLOADS]
    assert names == ["snippet", "snippets", "highlight", "highlight_ansi", "explain_score", "dense_ratio", "k1", "max_score", "score_inspect", "tokenize", "more_like_this"]
    assert all(sql.count("%s") == 1 for _, sql in functions.WAVE_WORKLOADS)
    assert callable(functions.WAVE_SETUP)
    assert len(wave.judged_names([1, 8], functions.WAVE_WORKLOADS)) == 42 + 11


def test_every_piece_has_wave_workloads():
    """Waves 2 and 3's pieces each bring a module (QL, Analysis, Covering, Query shape, Functions):
    one run of all of them has no two workloads of one name, every query workload takes the query,
    and every build names its own index on its own table."""
    import importlib
    import re

    mods = [importlib.import_module(f"bench.{m}") for m in ("functions", "ql", "analysis", "covering", "qs_det")]
    extra = [(n, sql) for m in mods for kind in ("WAVE_WORKLOADS", "COLD_WORKLOADS", "BUILD_WORKLOADS") for n, sql in getattr(m, kind, [])]
    names = wave.judged_names([1, 8], extra)
    assert len(set(names)) == len(names)
    assert all(callable(m.WAVE_SETUP) for m in mods)
    assert all("%s" in sql and "==>" in sql for m in mods[1:] for _, sql in m.WAVE_WORKLOADS)
    builds = [sql for m in mods for _, sql in getattr(m, "BUILD_WORKLOADS", [])]
    idx = [re.search(r"INDEX\s+(\w+)\s+ON\s+(\w+)", sql).groups() for sql in builds]
    assert len({i for i, _ in idx}) == len(idx) and all(t.endswith("_build") for _, t in idx)
    qs = dict(importlib.import_module("bench.qs_det").WAVE_WORKLOADS)
    assert {"qs-two-index-or", "qs-two-index-and", "qs-one-index-or", "qs-dismax-one", "qs-dismax-two", "qs-btree-or",
            "qs-probe-eq-top10", "qs-probe-eq-count", "qs-probe-lt-top10", "qs-probe-lt-count", "tin/allof5-near10/top10",
            "tin/then0-then3/count", "tin/slop2/top10", "tin/near10-in-first100/top10", "tin/phrase-prefix/count"} <= set(qs)


def test_sql_timed_binds_the_query_to_every_placeholder(monkeypatch):
    """A workload may name the query more than once (`title ==> %s OR body ==> %s`)."""
    import psycopg

    seen = []

    class Con:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, sql, args):
            seen.append(args)
            return self

        def fetchall(self):
            return []

    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: Con())
    wave._sql_timed("SELECT 1 WHERE %s = %s", ["a OR b"], 0.0)
    assert seen and all(a == ["a OR b", "a OR b"] for a in seen)


def test_every_side_is_set_up_before_any_timed_pair(tmp_path, monkeypatch):
    """A side timed right after its own setup (building, VACUUM, CHECKPOINT) runs slower than one that
    wasn't: every side is set up in its own session before pair 0, so no timed session follows one."""
    from bench import corpus

    (tmp_path / "data" / "synthetic-10000").mkdir(parents=True)
    (tmp_path / "data" / "synthetic-10000" / "queries.jsonl").write_text(json.dumps({"kind": "or", "terms": ["w1"]}) + "\n")
    monkeypatch.setattr(corpus, "DATA", tmp_path / "data")
    monkeypatch.setattr(corpus, "load", lambda name: ["w1 w2"])
    monkeypatch.setattr(gate, "machine_ok", lambda prev, sh=None: (True, (0.0, 0, "1")))
    events = []

    def start(side):
        side.data.mkdir(exist_ok=True)
        return "postgresql://bench@localhost:1/postgres"

    def run_pair(pair, baselines, names, runner, res, errors, session, guard):
        events.append(("pair", pair))
        errors.update({("head", n): "stub" for n in names})

    monkeypatch.setattr(wave, "start", start)
    monkeypatch.setattr(wave, "stop", lambda side: None)
    monkeypatch.setattr(wave, "_running", lambda pg, data: data != wave.SHARED_DATA)
    monkeypatch.setattr(gate, "_setup", lambda side, docs, cfg, pg_search=True, post_foundation=None: events.append(("setup", side)) or {})
    monkeypatch.setattr(wave, "run_pair", run_pair)
    no_markers(monkeypatch)
    rc = wave.main(sides_argv(tmp_path) + ["--pairs", "1", "--report", str(tmp_path / "r.md")], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert events == [("setup", "prev"), ("setup", "head"), ("pair", 0)]
    assert rc == 1  # the stub failed every workload on head


def no_markers(monkeypatch):
    """No server behind these runs: the marker check (D6 Step 2, its own tests below) is stubbed."""
    monkeypatch.setattr(gate, "_con", lambda dsn=None: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(wave, "check_markers", lambda c, side: None)


def logging_runner(log, fail=frozenset(), refused=frozenset()):
    """fake(), writing each run to the raw-runs log the way wave's `workload` does: a size-build its
    bytes and seconds; a run `check_run` refuses is logged, then raises. Every qps is distinct, so a
    run's place in the results shows which session it ran in."""
    state = {"pair": 0, "n": 0}

    def runner(side, name):
        if (side, name) in fail:
            raise RuntimeError(f"{name} on {side}")
        state["n"] += 1
        if name == "size-build":
            log.write(json.dumps({"pair": state["pair"], "side": side, "workload": name, "size_bytes": state["n"], "build_s": 2.0}) + "\n")
            return state["n"], 2.0
        run = gate.Run(name, qps=float(state["n"]), p99_ms=10.0, status="error" if (side, name) in refused else "ok")
        log.write(json.dumps({"pair": state["pair"], "side": side, **dataclasses.asdict(run), "latencies_ms": [10.0]}) + "\n")
        gate.check_run(run)
        return run

    return runner, state


def test_replay_rebuilds_completed_pairs(tmp_path):
    """--resume: the completed pairs' raw runs give back run_pair's results, each head run under the
    baseline whose session it ran in (two head sessions in a row in odd pairs), a run that raised
    before it was logged and one check_run refused as errors, and a pair cut short left out."""
    names = ["sparse", "snippet", "size-build"]
    path = tmp_path / "r.jsonl"
    res, errors = {}, {}
    with open(path, "w") as log:
        runner, state = logging_runner(log, fail={("pre", "snippet")}, refused={("prev", "sparse")})
        for pair in (0, 1):
            state["pair"] = pair
            wave.run_pair(pair, ["pre", "prev"], names, runner, res, errors, lambda side: contextlib.nullcontext())
        log.write(json.dumps({"pair": 2, "side": "pre", **dataclasses.asdict(gate.Run("sparse", 1.0, 1.0)), "latencies_ms": [1.0]}) + "\n")
    got, got_errors = wave.replay(path, 2, ["pre", "prev"], names)
    assert got == res and len(res["prev"]["head"]["sparse"]) == 2
    assert set(got_errors) == set(errors) == {("pre", "snippet"), ("prev", "sparse")}
    assert got_errors["prev", "sparse"] == errors["prev", "sparse"]  # check_run's own message
    with pytest.raises(SystemExit, match="fits no session"):
        wave.replay(path, 2, ["prev", "pre"], names)  # another session order: the log doesn't replay


def test_resume_continues_at_its_pair(tmp_path, monkeypatch):
    """--resume N: no side set up again, the pairs from N on, the raw-runs log cut back to the pairs
    before N (the whole log kept beside it)."""
    from bench import corpus

    (tmp_path / "data" / "synthetic-10000").mkdir(parents=True)
    (tmp_path / "data" / "synthetic-10000" / "queries.jsonl").write_text(json.dumps({"kind": "or", "terms": ["w1"]}) + "\n")
    monkeypatch.setattr(corpus, "DATA", tmp_path / "data")
    monkeypatch.setattr(corpus, "load", lambda name: ["w1 w2"])
    monkeypatch.setattr(gate, "machine_ok", lambda prev, sh=None: (True, (0.0, 0, "1")))
    argv = sides_argv(tmp_path)
    for s in ("prev", "head"):
        (tmp_path / f"data-{s}").mkdir()
        (tmp_path / f"data-{s}" / "wave.stamp").write_text("ed045fb207a0c9 synthetic-10000\n")
    raw = tmp_path / "r.jsonl"
    raw.write_text("".join(json.dumps({"pair": p, "side": s, "workload": "size-build", "size_bytes": 1, "build_s": 1.0}) + "\n"
                           for p in (0, 1) for s in ("prev", "head") if (p, s) != (1, "head")))
    monkeypatch.setattr(wave, "replay", lambda path, upto, baselines, names: ({}, {("head", "x"): "replayed"}))
    events = []

    def run_pair(pair, baselines, names, runner, res, errors, session, guard):
        events.append(("pair", pair, errors.get(("head", "x"))))
        errors.update({("head", n): "stub" for n in names})

    monkeypatch.setattr(wave, "start", lambda side: "postgresql://bench@localhost:1/postgres")
    monkeypatch.setattr(wave, "stop", lambda side: None)
    monkeypatch.setattr(wave, "_running", lambda pg, data: data != wave.SHARED_DATA)
    monkeypatch.setattr(gate, "_setup", lambda *a, **k: events.append(("setup",)) or {})
    monkeypatch.setattr(wave, "run_pair", run_pair)
    no_markers(monkeypatch)
    (tmp_path / "q").mkdir()
    wave.main(argv + ["--pairs", "2", "--max-pairs", "2", "--resume", "1", "--report", str(tmp_path / "r.md")], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert events == [("pair", 1, "replayed")]
    assert [json.loads(line)["pair"] for line in raw.read_text().splitlines()] == [0, 0]
    assert len((tmp_path / "r.jsonl.before-resume-1").read_text().splitlines()) == 3
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(SystemExit, match="--resume: .*data-prev"):  # no data directory to resume on
        wave.main(sides_argv(fresh) + ["--resume", "1"], lock=tmp_path / "l", quiet=tmp_path / "q")


def test_guard_waits_out_critical_pressure(monkeypatch):
    """Memory pressure level 4 before a workload waits up to PRESSURE_WAIT minutes for it to ease (a
    passing spike doesn't throw away hours of pairs); still critical after that, the gate stops."""
    slept = []
    monkeypatch.setattr(wave.time, "sleep", slept.append)
    monkeypatch.setattr(wave.shutil, "disk_usage", lambda p: type("U", (), {"free": 10**12})())
    levels = iter(["4", "4", "1"])
    monkeypatch.setattr(gate, "_sh", lambda cmd: next(levels))
    wave._guard("pair 0 head sparse")
    assert slept == [60, 60]
    monkeypatch.setattr(gate, "_sh", lambda cmd: "4")
    with pytest.raises(gate.GateStop, match="memory pressure level 4"):
        wave._guard("pair 0 head sparse")
    assert len(slept) == 2 + wave.PRESSURE_WAIT


# ---- D6 Step 2: head-against-head side options and the PARALLEL SAFE marker assertion ----

def test_side_options_parse():
    sides = {"prev", "head"}
    got = wave.side_options(["head=bitbm25.enable_read_stream=on", "head=work_mem=128MB", "prev=bitbm25.enable_read_stream=off"], sides)
    assert got == {"head": [("bitbm25.enable_read_stream", "on"), ("work_mem", "128MB")], "prev": [("bitbm25.enable_read_stream", "off")]}
    assert wave.side_options([], sides) == {}
    assert wave.side_options(["head=bitbm25.max_parallel_workers=-1"], sides) == {"head": [("bitbm25.max_parallel_workers", "-1")]}
    for bad, why in [("pre=work_mem=1MB", "pre"), ("head=work_mem", "SETTING=VALUE"), ("head=work_mem=", "SETTING=VALUE"),
                     ("head=1bad=on", "1bad"), ("head=work_mem=1 MB", "1 MB"), ("headwork_mem=1MB", "SIDE")]:
        with pytest.raises(SystemExit, match=why):
            wave.side_options([bad], sides)
    with pytest.raises(SystemExit, match="twice"):  # one setting given two values on a side
        wave.side_options(["head=work_mem=1MB", "head=work_mem=2MB"], sides)


def test_side_options_reach_the_server(tmp_path, monkeypatch):
    """A side's options follow the gate's own (`SERVER`) on its postmaster's command line, so they
    win; a side without options starts as before; a cold restart keeps them."""
    cmds = []
    monkeypatch.setattr(wave, "_cmd", lambda *cmd: cmds.append([str(c) for c in cmd]) or "")
    (tmp_path / "d" ).mkdir()
    (tmp_path / "d" / "PG_VERSION").write_text("18\n")
    side = wave.Side("head", tmp_path / "pg", tmp_path / "d", "ed045fb", [("bitbm25.enable_read_stream", "on"), ("work_mem", "128MB")])
    wave.start(side)
    o = cmds[-1][cmds[-1].index("-o") + 1]
    assert o == wave.SERVER + " -c bitbm25.enable_read_stream=on -c work_mem=128MB"
    wave.restart_cold(side, False)
    assert cmds[-1][cmds[-1].index("-o") + 1] == o
    plain = wave.Side("prev", tmp_path / "pg", tmp_path / "d", "ed045fb")
    wave.start(plain)
    assert cmds[-1][cmds[-1].index("-o") + 1] == wave.SERVER


def test_side_options_stamp_the_data(tmp_path):
    """A data directory set up under some options holds what they built (e.g. a parallel build's
    segments): it is stamped with them, and another set of options refuses it."""
    pg = tmp_path / "pg"
    pg.mkdir()
    (pg / "wave.commit").write_text("ed045fb207a0c9\n")
    on = [("bitbm25.enable_parallel_build", "on")]
    prev, head = wave.Side("prev", pg, tmp_path / "d1", "ed045fb"), wave.Side("head", pg, tmp_path / "d2", "ed045fb", on)
    assert wave.stamp(prev, "synthetic-10000") == "ed045fb207a0c9 synthetic-10000\n"  # as before: old stamps stay valid
    assert wave.stamp(head, "synthetic-10000") == "ed045fb207a0c9 synthetic-10000 -c bitbm25.enable_parallel_build=on\n"
    (tmp_path / "d2").mkdir()
    (tmp_path / "d2" / "wave.stamp").write_text(wave.stamp(head, "synthetic-10000"))
    wave.check_sides({"prev": prev, "head": head}, "synthetic-10000")
    head.options = [("bitbm25.enable_parallel_build", "off")]
    with pytest.raises(SystemExit, match="enable_parallel_build=on"):
        wave.check_sides({"prev": prev, "head": head}, "synthetic-10000")


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self

    def fetchall(self):
        return self.rows

    def close(self):
        pass


def test_markers_parallel_safe():
    """Every function of `==>` and `bitbm25.score` is PARALLEL SAFE (`proparallel = 's'`), or the gate
    stops naming the others; none found (no extension, or another's) stops it too."""
    ok = _Cur([("bitbm25_match(text,text)", "s"), ("bitbm25_match_array(text,text[])", "s"), ("bitbm25.score(tid)", "s")])
    wave.check_markers(ok, "head")
    assert "proparallel" in ok.sql[0] and "==>" in ok.sql[0] and "score" in ok.sql[0]
    with pytest.raises(gate.GateStop, match=r"head: .*bitbm25\.score\(tid\) \(r\).*R7"):
        wave.check_markers(_Cur([("bitbm25_match(text,text)", "s"), ("bitbm25.score(tid)", "r")]), "head")
    with pytest.raises(gate.GateStop, match="no ==> function"):
        wave.check_markers(_Cur([]), "head")


def test_markers_checked_on_head_before_any_pair(tmp_path, monkeypatch):
    """The head side (and a side at head's commit, head against head) is checked once, after its
    setup and before pair 0; a resumed run, which skips the setup, checks it too; a failure stops
    the gate before any timed run."""
    from bench import corpus

    (tmp_path / "data" / "synthetic-10000").mkdir(parents=True)
    (tmp_path / "data" / "synthetic-10000" / "queries.jsonl").write_text(json.dumps({"kind": "or", "terms": ["w1"]}) + "\n")
    monkeypatch.setattr(corpus, "DATA", tmp_path / "data")
    monkeypatch.setattr(corpus, "load", lambda name: ["w1 w2"])
    monkeypatch.setattr(gate, "machine_ok", lambda prev, sh=None: (True, (0.0, 0, "1")))
    events = []

    def start(side):
        side.data.mkdir(exist_ok=True)
        return "postgresql://bench@localhost:1/postgres"

    def run_pair(pair, baselines, names, runner, res, errors, session, guard):
        events.append(("pair", pair))
        errors.update({("head", n): "stub" for n in names})

    class Con:
        def __init__(self, side):
            self.side = side

        def close(self):
            pass

    monkeypatch.setattr(wave, "start", start)
    monkeypatch.setattr(wave, "stop", lambda side: None)
    monkeypatch.setattr(wave, "_running", lambda pg, data: data != wave.SHARED_DATA)
    monkeypatch.setattr(gate, "_setup", lambda side, docs, cfg, pg_search=True, post_foundation=None: events.append(("setup", side)) or {})
    monkeypatch.setattr(gate, "_con", lambda dsn=None: Con(None))
    monkeypatch.setattr(wave, "check_markers", lambda c, side: events.append(("markers", side)))
    monkeypatch.setattr(wave, "run_pair", run_pair)
    # sides_argv puts prev and head at one commit: head against head, both checked
    wave.main(sides_argv(tmp_path) + ["--pairs", "1", "--report", str(tmp_path / "r.md")], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert events == [("setup", "prev"), ("markers", "prev"), ("setup", "head"), ("markers", "head"), ("pair", 0)]
    # a prev at another commit (a baseline without the markers) is not checked
    events.clear()
    other = tmp_path / "pg-prev"
    other.mkdir()
    (other / "wave.commit").write_text("741d794aaaa\n")
    argv = ["3", "--dataset", "synthetic-10000", "--side", f"prev={other}:{tmp_path / 'data-prev2'}:741d794",
            "--side", f"head={tmp_path / 'pg'}:{tmp_path / 'data-head2'}:ed045fb", "--pairs", "1", "--report", str(tmp_path / "r2.md")]
    wave.main(argv, lock=tmp_path / "l", quiet=tmp_path / "q")
    assert events == [("setup", "prev"), ("setup", "head"), ("markers", "head"), ("pair", 0)]

    def refuse(c, side):
        raise gate.GateStop(f"{side}: not PARALLEL SAFE")

    events.clear()
    monkeypatch.setattr(wave, "check_markers", refuse)
    rc = wave.main(sides_argv(tmp_path) + ["--pairs", "1", "--report", str(tmp_path / "r3.md")], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert rc == 1 and ("pair", 0) not in events and not (tmp_path / "l").exists()


def test_markers_checked_on_resume(tmp_path, monkeypatch):
    """--resume skips the setup, not the marker check."""
    from bench import corpus

    (tmp_path / "data" / "synthetic-10000").mkdir(parents=True)
    (tmp_path / "data" / "synthetic-10000" / "queries.jsonl").write_text(json.dumps({"kind": "or", "terms": ["w1"]}) + "\n")
    monkeypatch.setattr(corpus, "DATA", tmp_path / "data")
    monkeypatch.setattr(corpus, "load", lambda name: ["w1 w2"])
    monkeypatch.setattr(gate, "machine_ok", lambda prev, sh=None: (True, (0.0, 0, "1")))
    argv = sides_argv(tmp_path)
    for s in ("prev", "head"):
        (tmp_path / f"data-{s}").mkdir()
        (tmp_path / f"data-{s}" / "wave.stamp").write_text("ed045fb207a0c9 synthetic-10000\n")
    (tmp_path / "r.jsonl").write_text(json.dumps({"pair": 0, "side": "prev", "workload": "size-build", "size_bytes": 1, "build_s": 1.0}) + "\n")
    monkeypatch.setattr(wave, "replay", lambda path, upto, baselines, names: ({}, {}))
    events = []

    def run_pair(pair, baselines, names, runner, res, errors, session, guard):
        events.append(("pair", pair))
        errors.update({("head", n): "stub" for n in names})

    monkeypatch.setattr(wave, "start", lambda side: "postgresql://bench@localhost:1/postgres")
    monkeypatch.setattr(wave, "stop", lambda side: None)
    monkeypatch.setattr(wave, "_running", lambda pg, data: data != wave.SHARED_DATA)
    monkeypatch.setattr(gate, "_setup", lambda *a, **k: events.append(("setup",)) or {})
    monkeypatch.setattr(wave, "run_pair", run_pair)
    monkeypatch.setattr(gate, "_con", lambda dsn=None: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(wave, "check_markers", lambda c, side: events.append(("markers", side)))
    wave.main(argv + ["--pairs", "1", "--resume", "1", "--report", str(tmp_path / "r.md")], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert events == [("markers", "prev"), ("markers", "head"), ("pair", 1)]


MEMINFO = "MemTotal:       31457280 kB\nSwapTotal:       8388608 kB\nSwapFree:        5452596 kB\n"


def linux(monkeypatch, tmp_path, full):
    """A Linux host with these PSI numbers and 2,867.2 MB of swap in use."""
    psi, mem = tmp_path / "memory", tmp_path / "meminfo"
    psi.write_text(f"some avg10=50.00 avg60=9.00 avg300=2.00 total=1\nfull avg10={full} avg60=1.00 avg300=0.10 total=1\n")
    mem.write_text(MEMINFO)
    monkeypatch.setattr(wave.sys, "platform", "linux")
    monkeypatch.setattr(wave, "PSI", psi)
    monkeypatch.setattr(wave, "MEMINFO", mem)
    monkeypatch.setattr(gate, "_sh", lambda cmd: pytest.fail(f"a macOS command on Linux: {cmd}"))


def test_linux_machine_check_reads_swap_and_pressure(monkeypatch, tmp_path):
    linux(monkeypatch, tmp_path, "0.00")
    ok, state = gate.machine_ok(None, sh=wave._native_sh)
    assert ok and state == (2867.2, 0, "1")
    grown = MEMINFO.replace("5452596", "4452596")  # 977 MB more in use: past SWAP_GROWTH_MB
    wave.MEMINFO.write_text(grown)
    assert not gate.machine_ok(state, sh=wave._native_sh)[0]


def test_linux_critical_pressure_stops_the_gate(monkeypatch, tmp_path):
    linux(monkeypatch, tmp_path, "10.00")
    assert not gate.machine_ok(None, sh=wave._native_sh)[0]
    slept = []
    monkeypatch.setattr(wave.time, "sleep", slept.append)
    monkeypatch.setattr(wave.shutil, "disk_usage", lambda p: type("U", (), {"free": 10**12})())
    with pytest.raises(gate.GateStop, match="memory pressure"):
        wave._guard("pair 0 head sparse")
    assert len(slept) == wave.PRESSURE_WAIT
    linux(monkeypatch, tmp_path, "9.99")
    wave._guard("pair 0 head sparse")


def test_linux_without_pressure_numbers_is_an_error(monkeypatch, tmp_path):
    """A kernel without PSI must not read as a calm machine."""
    linux(monkeypatch, tmp_path, "0.00")
    wave.PSI.unlink()
    with pytest.raises(FileNotFoundError):
        gate.machine_ok(None, sh=wave._native_sh)


def test_locks_follow_the_environment(tmp_path):
    out = subprocess.run([sys.executable, "-c", "from bench import wave; print(wave.LOCK, wave.QUIET)"], capture_output=True, text=True,
                         check=True, env={"BENCH_LOCK_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}, cwd=pathlib.Path(__file__).parents[1])
    assert out.stdout.split() == [str(tmp_path / "bench.lock"), str(tmp_path / "quiet.lock")]
