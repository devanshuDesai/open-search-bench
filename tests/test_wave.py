"""The native wave gate (bitbm25 execution-and-scale plan, Task G1): its judged names, failure
attribution, report, verdicts and bench lock, without a server."""

import contextlib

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


def test_judged_run_needs_quiet_lock(tmp_path):
    lock, quiet = tmp_path / "bench.lock", tmp_path / "quiet.lock"
    argv = ["3", "--dataset", "synthetic-10000", "--side", "prev=/pg:/data-prev:a", "--side", "head=/pg:/data-head:b"]
    with pytest.raises(SystemExit, match="quiet.lock"):
        wave.main(argv + ["--pairs", "2"], lock=lock, quiet=quiet)
    assert not lock.exists()
    quiet.mkdir()
    with wave.bench_lock(True, lock, quiet):
        assert lock.is_dir()
    assert not lock.exists()


def test_pg_search_docker_refused(tmp_path):
    argv = ["3", "--dataset", "synthetic-10000", "--side", "prev=/pg:/data-prev:a", "--side", "head=/pg:/data-head:b"]
    with pytest.raises(SystemExit, match="pg_search"):
        wave.main(argv + ["--pairs", "1", "--pg-search-docker"], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert not (tmp_path / "l").exists()


def test_module_workloads():
    from bench import functions

    names = [n for n, _ in functions.WAVE_WORKLOADS]
    assert names == ["snippet", "snippets", "highlight", "highlight_ansi", "tokenize"]
    assert all(sql.count("%s") == 1 for _, sql in functions.WAVE_WORKLOADS)
    assert callable(functions.WAVE_SETUP)
    assert len(wave.judged_names([1, 8], functions.WAVE_WORKLOADS)) == 42 + 5
