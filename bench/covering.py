"""Covering's (bitbm25 wave 2, plan `2026-12-04-covering.md` Task 16) workloads for the per-wave gate
(`bench/wave.py --modules bench.covering`): its timed SQL (the pgbench runs (b) and (c), whose files
are under /Volumes/ExternalData/gate-cv/final/sql) over `cv`, the gate's corpus with that run's
nine covered columns, the query as `%s`: numeric filters, pushed aggregates, facets (windows), array
and range filters and a sort by a range. 0b's filtered top 10, column sort and one-key group are the
gate's own (filter-top10, sort-col, agg-group).
"""

TOP = "ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
TAG = "'tag7' = ANY(tags)"
OVERLAP = "tags && ARRAY['tag7', 'tag99']"
DAY = "during && tstzrange('1996-01-25 00:00+00', '1996-01-26 00:00+00')"

WAVE_WORKLOADS = [
    ("cv/ftop10", f"SELECT id FROM cv WHERE body ==> %s AND n < 100 {TOP}"),
    ("cv/fcount", "SELECT count(*) FROM cv WHERE body ==> %s AND price < 1000.00"),
    ("cv/twokey", "SELECT cat, n, count(*), avg(f) FROM cv WHERE body ==> %s GROUP BY cat, n"),
    ("cv/datebin", "SELECT date_bin('1 day', ts, timestamptz '2000-01-01 00:00+00'), count(*) FROM cv WHERE body ==> %s GROUP BY 1"),
    ("cv/cdistinct", "SELECT count(DISTINCT big) FROM cv WHERE body ==> %s"),
    ("cv/pctcont", "SELECT percentile_cont(ARRAY[0.5, 0.9, 0.99]) WITHIN GROUP (ORDER BY f) FROM cv WHERE body ==> %s"),
    ("cv/stddevint", "SELECT stddev(n) FROM cv WHERE body ==> %s"),
    ("cv/stddevnum", "SELECT stddev(price) FROM cv WHERE body ==> %s"),
    ("cv/facets", f"SELECT id, count(*) OVER (), bitbm25.facet(cat) OVER () FROM cv WHERE body ==> %s {TOP}"),
    ("cv/anytag-top10", f"SELECT id FROM cv WHERE body ==> %s AND {TAG} {TOP}"),
    ("cv/anytag-count", f"SELECT count(*) FROM cv WHERE body ==> %s AND {TAG}"),
    ("cv/overlap-top10", f"SELECT id FROM cv WHERE body ==> %s AND {OVERLAP} {TOP}"),
    ("cv/overlap-count", f"SELECT count(*) FROM cv WHERE body ==> %s AND {OVERLAP}"),
    ("cv/rangeov-top10", f"SELECT id FROM cv WHERE body ==> %s AND {DAY} {TOP}"),
    ("cv/rangeov-count", f"SELECT count(*) FROM cv WHERE body ==> %s AND {DAY}"),
    ("cv/orderduring", "SELECT id FROM cv WHERE body ==> %s ORDER BY during LIMIT 10"),
]

# the run's setup.sql: each covered column a function of the row's id
COLUMNS = """id, body, id % 1000, (1000000007::bigint * id) % 9000000000000,
    to_timestamp(820000000 + id * 60::bigint), (id % 997) * 0.25, ((id::bigint * 37) % 1000000) / 100.0,
    'cat' || (id % 50),
    ARRAY(SELECT 'tag' || ((id * 7 + k * 13) % 200) FROM generate_series(0, id % 4 - 1) k ORDER BY k),
    tstzrange(to_timestamp(820000000 + id * 60::bigint), to_timestamp(820000000 + id * 60::bigint) + (1 + id % 2) * interval '1 hour', '[)')"""


def WAVE_SETUP(con, docs, side: str) -> None:
    """`cv` and its index (the run's pg_side.sh), once."""
    if con.execute("SELECT to_regclass('cv_idx') IS NOT NULL").fetchone()[0]:
        return
    con.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
    con.execute("DROP TABLE IF EXISTS cv")
    con.execute('CREATE TABLE cv (id int PRIMARY KEY, body text, n int, big bigint, ts timestamptz, f float8, price numeric(12,2), cat text COLLATE "C", tags text[] COLLATE "C", during tstzrange)')
    con.execute("CREATE TEMP TABLE cv_text (id int, body text)")
    with con.cursor().copy("COPY cv_text (id, body) FROM STDIN") as cp:
        for i, t in enumerate(docs):
            cp.write_row((i, t))
    con.execute(f"INSERT INTO cv SELECT {COLUMNS} FROM cv_text")
    con.execute("DROP TABLE cv_text")
    con.execute("CREATE INDEX cv_idx ON cv USING bitbm25 (body, n, big, ts, f, price, cat bitbm25_keyword_ops, tags bitbm25_keyword_ops, during) WITH (tokenizer = 'whitespace')")
    con.execute("VACUUM ANALYZE cv")
    con.execute("CHECKPOINT")
