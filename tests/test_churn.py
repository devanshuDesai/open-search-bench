"""`bench run --churn`: the heap a table that takes writes has, made before the workloads are timed.

Needs `docker compose up -d`; skipped when the server is not reachable."""

import json

import psycopg

from bench import corpus, engines
from bench.engines.postgres import DSN
from bench.run import run_workload
from tests.test_bitbm25_pg import server


@server
def test_churn_updates_and_vacuums(tmp_path):
    docs = corpus.load("synthetic-50000")
    qs = [json.loads(line) for line in open(corpus.DATA / "synthetic-50000" / "queries.jsonl")]
    for name, table in (("bitbm25-pg", "docs_bb"), ("paradedb", "docs_pdb")):
        e = engines.get(name)
        try:
            e.build(docs, tmp_path)
            with psycopg.connect(DSN, autocommit=True) as c:
                built = c.execute(f"SELECT max(xmin::text::bigint) FROM {table}").fetchone()[0]
            e.churn(0.1)
            with psycopg.connect(DSN, autocommit=True) as c:
                new = c.execute(f"SELECT count(*) FROM {table} WHERE xmin::text::bigint > %s", [built]).fetchone()[0]
                dead = c.execute("SELECT n_dead_tup FROM pg_stat_user_tables WHERE relname = %s", [table]).fetchone()[0]
            assert (new, dead) == (len(docs) // 10, 0), name
            # the same rows under new versions: every count is as before. Rankings may move a little:
            # both engines keep the replaced versions in their BM25 statistics until a merge drops them
            ors = [q for q in qs if q["kind"] == "or"]
            r = run_workload(e, "count", "or", ors, 0, 1, docs)
            assert (r["status"], r["errors"], r["correct"]) == ("ok", 0, 1.0), (name, r)
            r = run_workload(e, "top10", "or", ors, 0, 1, docs)
            assert (r["status"], r["errors"]) == ("ok", 0) and r["correct"] > 0.9, (name, r)
        finally:
            e.close()


def test_churn_needs_an_engine_that_can():
    from bench.run import churn

    class Fixed:
        pass

    try:
        churn(Fixed(), "fixed", 0.1)
    except SystemExit as e:
        assert "fixed" in str(e) and "--churn" in str(e)
    else:
        raise AssertionError("an engine without churn was accepted")
