"""The same exact answers as oracle.Oracle, computed by DuckDB so corpora larger than memory work.

An independent implementation on purpose: tests check that both oracles agree.
"""

import pathlib

import duckdb
import numpy as np

from .oracle import B, K1, REL_TIE

TOP_ROWS = 1000  # rows fetched per ranked query; enough to resolve ties at the 10th place


class SqlOracle:
    def __init__(self, parquet: pathlib.Path, db: pathlib.Path):
        self.con = duckdb.connect(str(db))
        self.con.execute("SET memory_limit = '6GB'; SET preserve_insertion_order = false; SET threads = 4")
        if not self.con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'df'").fetchone()[0]:
            # Term frequencies are counted per document (list histogram), so nothing is grouped globally
            # and only the final sort by term has to spill to disk on large corpora.
            self.con.execute(f"""
                CREATE OR REPLACE TABLE docs AS
                  SELECT file_row_number::BIGINT AS id, body FROM read_parquet('{parquet}', file_row_number = true);
                CREATE OR REPLACE TABLE dl AS SELECT id, len(string_split(body, ' '))::INTEGER AS dl FROM docs;
                CREATE OR REPLACE TABLE postings AS
                  SELECT id, unnest(map_keys(h)) AS term, unnest(map_values(h))::INTEGER AS tf, dl FROM (
                    SELECT id, list_aggregate(toks, 'histogram') AS h, len(toks)::INTEGER AS dl
                    FROM (SELECT id, string_split(body, ' ') AS toks FROM docs)
                  )
                  ORDER BY term;
                CREATE OR REPLACE TABLE df AS SELECT term, count(*)::BIGINT AS df FROM postings GROUP BY term;
            """)
        self.n, self.avgdl = self.con.execute("SELECT count(*), avg(dl) FROM dl").fetchone()

    def vocab(self) -> tuple[list[str], np.ndarray]:
        terms, dfs = zip(*self.con.execute("SELECT term, df FROM df ORDER BY term").fetchall())
        return list(terms), np.array(dfs)

    def doc(self, i: int) -> str:
        return self.con.execute("SELECT body FROM docs WHERE id = ?", [int(i)]).fetchone()[0]

    def answer(self, terms: list[str], mode: str, k: int) -> tuple[list[int], list[int], int]:
        terms = list(dict.fromkeys(terms))
        need = len(terms) if mode == "and" else 1
        rows = self.con.execute(
            f"""
            WITH q AS (
              SELECT term, ln(1 + ($n - df + 0.5) / (df + 0.5)) AS idf FROM df WHERE term IN (SELECT unnest($terms))
            ), s AS (
              SELECT p.id, sum(q.idf * p.tf * ({K1} + 1) / (p.tf + {K1} * (1 - {B} + {B} * p.dl / $avgdl))) AS score,
                     count(*) AS hits
              FROM postings p JOIN q USING (term)
              WHERE p.term IN (SELECT unnest($terms))
              GROUP BY p.id
            )
            SELECT count(*) OVER () AS total, id, score FROM s WHERE hits >= $need
            ORDER BY score DESC, id LIMIT {TOP_ROWS}
            """,
            {"n": self.n, "avgdl": self.avgdl, "terms": terms, "need": need},
        ).fetchall()
        if not rows:
            return [], [], 0
        total = rows[0][0]
        kth = rows[min(k, len(rows)) - 1][2]
        return [r[1] for r in rows[:k]], [r[1] for r in rows if r[2] >= kth * (1 - REL_TIE)], total

    def phrase_matches(self, terms: list[str], limit: int | None = None) -> np.ndarray:
        # Text is normalized to single-space-separated [a-z0-9] tokens, so a phrase match is a padded substring.
        sql = "SELECT id FROM docs WHERE contains(' ' || body || ' ', ?) ORDER BY id"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return np.array([r[0] for r in self.con.execute(sql, [f" {' '.join(terms)} "]).fetchall()], np.int64)
