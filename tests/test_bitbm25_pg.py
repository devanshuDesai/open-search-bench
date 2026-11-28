"""The bitbm25-pg engine (pg_bitbm25 in the ParadeDB container) and the gate's rules.

The server tests need `docker compose up -d`; they are skipped when it is not reachable."""

import json
import threading
import time

import psycopg
import pytest

from bench import corpus, engines
from bench.engines.postgres import DSN
from bench.run import run_workload


def _up():
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except psycopg.OperationalError:
        return False


server = pytest.mark.skipif(not _up(), reason="needs the ParadeDB container: docker compose up -d")


class _Flaky:
    """Answers every query but the second, which raises as a timeout would."""

    def __init__(self):
        self.calls = 0

    def count(self, kind, terms):
        self.calls += 1
        if self.calls == 2:
            raise TimeoutError("statement timeout")
        return 1


def test_errors_fail_run():
    qs = [{"terms": ["a"], "count": 1}] * 3
    r = run_workload(_Flaky(), "count", "or", qs, warmup=0)
    assert r["status"] == "failed" and r["errors"] == 1 and r["queries"] == 2


@server
def test_synthetic_correct(tmp_path):
    docs = corpus.load("synthetic-50000")
    qs = [json.loads(line) for line in open(corpus.DATA / "synthetic-50000" / "queries.jsonl")]
    e = engines.get("bitbm25-pg")
    try:
        e.build(docs, tmp_path)
        assert e.size_bytes() > 0
        for mode in ("top10", "count"):
            for kind in ("or", "and", "phrase"):
                r = run_workload(e, mode, kind, [q for q in qs if q["kind"] == kind], 0, 1, docs)
                if kind == "phrase":
                    assert r["status"] == "unsupported", r
                else:
                    assert (r["status"], r["errors"], r["correct"]) == ("ok", 0, 1.0), (mode, kind, r)
    finally:
        e.close()


@server
def test_pg_search_still_planned_after_bitbm25(tmp_path):
    docs = corpus.load("synthetic-50000")[:2000]
    for name in ("bitbm25-pg", "paradedb"):
        e = engines.get(name)
        e.build(docs, tmp_path)
        e.close()
    word = docs[0].split()[0]
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("SELECT id FROM docs_bb WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10", [word]).fetchall()
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN SELECT id FROM docs_pdb WHERE body ||| %s ORDER BY pdb.score(id) DESC LIMIT 10", [word]))
    assert "ParadeDB" in plan, plan



class _PerThread:
    """Notes the threads of the first `warm` calls (the warmup), and timed calls from any other."""

    def __init__(self, warm):
        self.lock, self.left, self.warmed, self.cold = threading.Lock(), warm, set(), 0

    def count(self, kind, terms):
        time.sleep(0.001)  # so every client thread takes queries
        me = threading.get_ident()
        with self.lock:
            if self.left:
                self.left -= 1
                self.warmed.add(me)
            elif me not in self.warmed:
                self.cold += 1
        return 1


def test_every_client_warms_up_first():
    # a client's first query on a new connection pays for the connection and a cold backend:
    # timing it measures setup, not search (a c=8 workload can last tens of milliseconds)
    qs = [{"terms": ["a"], "count": 1}] * 64
    e = _PerThread(warm=len(qs))
    r = run_workload(e, "count", "or", qs, 1, clients=4)
    assert r["status"] == "ok"
    assert len(e.warmed) == 4 and e.cold == 0, f"{len(e.warmed)} threads warmed, {e.cold} timed queries on cold threads"
