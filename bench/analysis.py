"""Analysis's (bitbm25 wave 2, plan `2026-12-04-analysis.md` Task 12) workloads for the per-wave gate
(`bench/wave.py --modules bench.analysis`): its pgbench smoke (ledger: default analysis, the top 10
of OR queries and the count of AND queries) over `fn_docs` (bench.functions': the gate's corpus,
default analysis), and two of its engine builds over `an_build` (the gate's corpus, no index): the
default analysis, whose build its spec names as the risk, and the English stemmer and stopwords.
"""

from . import functions

WAVE_WORKLOADS = [
    ("an/top10", "SELECT id FROM fn_docs WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10"),
    ("an/count-and", "SELECT count(*) FROM fn_docs WHERE body ==> replace(%s, ' OR ', ' ')"),
]

BUILD_WORKLOADS = [
    ("an/build", "CREATE INDEX an_build_idx ON an_build USING bitbm25 (body)"),
    ("an/build-en", "CREATE INDEX an_build_en_idx ON an_build USING bitbm25 (body) WITH (stemmer = 'en', stopwords = 'en')"),
]


def WAVE_SETUP(con, docs, side: str) -> None:
    """`fn_docs` and `an_build`, once."""
    functions.WAVE_SETUP(con, docs, side)
    if not con.execute("SELECT to_regclass('an_build') IS NOT NULL").fetchone()[0]:
        con.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        con.execute("CREATE TABLE an_build (id int, body text)")
        with con.cursor().copy("COPY an_build (id, body) FROM STDIN") as cp:
            for i, t in enumerate(docs):
                cp.write_row((i, t))
        con.execute("VACUUM ANALYZE an_build")
        con.execute("CHECKPOINT")
