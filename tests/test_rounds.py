"""`bench run --rounds`: engines timed in turn over the same indexes, before and after a churn."""

import argparse
import json

from bench import corpus, engines
from bench import run as runner


class Fake:
    """Logs what is asked of it; answers every count with 1."""

    def __init__(self, name, log):
        self.name, self.log = name, log

    def build(self, docs, workdir):
        self.log.append(("build", self.name))
        return 1.0

    def churn(self, fraction):
        self.log.append(("churn", self.name, fraction))
        return 1.0

    def version(self):
        return "1"

    def size_bytes(self):
        return 2**20

    def top10(self, kind, terms):
        raise NotImplementedError("no ranking")

    def count(self, kind, terms):
        self.log.append(("count", self.name))
        return 1

    def close(self):
        self.log.append(("close", self.name))


def _run(tmp_path, monkeypatch, **options):
    log = []
    (tmp_path / "d").mkdir()
    qs = [{"kind": k, "terms": ["a"], "count": 1, "acceptable": [0]} for k in ("or", "and", "phrase")]
    (tmp_path / "d" / "queries.jsonl").write_text("".join(json.dumps(q) + "\n" for q in qs))
    monkeypatch.setattr(corpus, "DATA", tmp_path)
    monkeypatch.setattr(corpus, "load", lambda name: ["a"])
    monkeypatch.setattr(runner, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(runner, "INDEXES", tmp_path / "indexes")
    monkeypatch.setattr(engines, "get", lambda name: Fake(name, log))
    args = dict(dataset="d", engines="x,y", warmup=0, clients="1", churn="0", rounds=1)
    runner.run(argparse.Namespace(**{**args, **options}))
    rows = [json.loads(line) for line in next((tmp_path / "results").iterdir()).read_text().splitlines()]
    return log, [r for r in rows if r["workload"] == "count:or"]


def test_rounds_alternate_over_one_build(tmp_path, monkeypatch):
    log, rows = _run(tmp_path, monkeypatch, rounds=3)
    assert log[:2] == [("build", "x"), ("build", "y")]
    assert [e[0] for e in log].count("build") == 2
    assert [r["engine"] for r in rows] == ["x", "y", "y", "x", "x", "y"]
    assert [r["round"] for r in rows] == [1, 1, 2, 2, 3, 3]


def test_clean_rounds_then_churned_ones(tmp_path, monkeypatch):
    log, rows = _run(tmp_path, monkeypatch, rounds=2, churn="0,0.1")
    assert [(r["engine"], r.get("churn", 0)) for r in rows] == [
        ("x", 0), ("y", 0), ("y", 0), ("x", 0), ("x", 0.1), ("y", 0.1), ("y", 0.1), ("x", 0.1)]
    first = log.index(("churn", "x", 0.1))
    assert log[first + 1] == ("churn", "y", 0.1)
    assert [e for e in log[:first] if e[0] == "count"] and log[-2:] == [("close", "x"), ("close", "y")]


def test_answers_are_checked_off_the_clock(monkeypatch):
    clock = [0]
    monkeypatch.setattr(runner.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(runner, "correctness", lambda *a: clock.__setitem__(0, clock[0] + 100) or 1.0)

    class Engine:
        def count(self, kind, terms):
            clock[0] += 1
            return 1

    qs = [{"kind": "or", "terms": ["a"], "count": 1}] * 4
    r = runner.run_workload(Engine(), "count", "or", qs, warmup=0)
    assert r["qps"] == 1.0 and r["correct"] == 1.0


def test_report_gives_median_and_range():
    row = dict(engine="x", workload="count:or", clients=1, status="ok", errors=0, p50_ms=1.0, p99_ms=2.0, client_cpu=0.5)
    text = runner.report([{**row, "qps": q, "correct": c} for q, c in ((10, 1.0), (30, 0.9), (20, 1.0))])
    assert "| 3 | 20.0 (10.0-30.0) | 1.00 | 2.00 | 0.900 | 0.50 |" in text
