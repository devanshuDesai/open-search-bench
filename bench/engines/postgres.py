"""Postgres engines, both served by the ParadeDB container from docker-compose.yml.

ParadeDB: pg_search BM25 index, configured as in ParadeDB's own benchmarker.
Gin: built-in tsvector + GIN, ranked with ts_rank_cd (not BM25).
BitBm25Pg: pg_bitbm25, added to the same image (docker/pg_bitbm25.Dockerfile).
Latencies include the client round trip into the Docker VM.
"""

import os
import threading
import time

import psycopg

DSN = os.environ.get("BENCH_PG_DSN", "postgresql://bench:bench@localhost:5433/bench")
OPS = {"or": "|||", "and": "&&&", "phrase": "###"}
TSOP = {"or": " | ", "and": " & ", "phrase": " <-> "}


class _Postgres:
    table = index = ""

    @property
    def con(self):
        """One connection per client thread; a shared connection would serialize concurrent clients."""
        local = self.__dict__.setdefault("_local", threading.local())
        if not hasattr(local, "con"):
            local.con = psycopg.connect(DSN, autocommit=True)
            local.con.execute("SET statement_timeout = '60s'")
            self.__dict__.setdefault("_all", []).append(local.con)
        return local.con

    def build(self, docs, workdir):
        c = self.con
        c.execute("SET statement_timeout = 0")
        c.execute(f"DROP TABLE IF EXISTS {self.table}")
        c.execute(f"CREATE TABLE {self.table} (id bigint PRIMARY KEY, body text NOT NULL)")
        with c.cursor().copy(f"COPY {self.table} (id, body) FROM STDIN") as cp:
            for i, d in enumerate(docs):
                cp.write_row((i, d))
        c.execute(f"VACUUM ANALYZE {self.table}")
        t0 = time.perf_counter()
        self.create_index()
        c.execute(f"VACUUM ANALYZE {self.table}")
        took = time.perf_counter() - t0
        c.execute("CHECKPOINT")
        c.execute("SET statement_timeout = '60s'")
        return took

    def size_bytes(self):
        return self.con.execute("SELECT pg_relation_size(%s::regclass)", [self.index]).fetchone()[0]

    def churn(self, fraction):
        """Gives this share of the rows a new version with the same text, then vacuums: the heap and the
        index of a table that takes writes, not of one loaded once. Answers don't change."""
        c = self.con
        c.execute("SET statement_timeout = 0")
        t0 = time.perf_counter()
        c.execute(f"UPDATE {self.table} SET body = body WHERE id %% %s = 0", [round(1 / fraction)])
        # the update's own counts reach the statistics before VACUUM reports there are no dead rows left
        c.execute("SELECT pg_stat_force_next_flush()")
        c.execute(f"VACUUM ANALYZE {self.table}")
        took = time.perf_counter() - t0
        c.execute("CHECKPOINT")
        c.execute("SET statement_timeout = '60s'")
        return took

    def close(self):
        for c in self.__dict__.get("_all", []):
            c.close()


class ParadeDB(_Postgres):
    table, index = "docs_pdb", "docs_pdb_bm25"

    def create_index(self):
        self.con.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
        # The index settings from ParadeDB's own benchmarker (datasets/*/paradedb/post.sql): posting-list
        # norms for faster top-k, and segments partitioned by heap position for faster counts.
        self.con.execute(
            f"CREATE INDEX {self.index} ON {self.table} USING bm25 "
            "(id, (body::pdb.unicode_words('pnorms=true'))) "
            "WITH (key_field='id', target_segment_count=8, partition_by='ctid')"
        )

    def top10(self, kind, terms):
        sql = f"SELECT id FROM {self.table} WHERE body {OPS[kind]} %s ORDER BY pdb.score(id) DESC LIMIT 10"
        return [r[0] for r in self.con.execute(sql, [" ".join(terms)]).fetchall()]

    def count(self, kind, terms):
        sql = f"SELECT count(*) FROM {self.table} WHERE body {OPS[kind]} %s"
        return self.con.execute(sql, [" ".join(terms)]).fetchone()[0]

    def version(self):
        v = self.con.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_search'").fetchone()[0]
        return f"pg_search {v}"


class Gin(_Postgres):
    table, index = "docs_gin", "docs_gin_tsv"

    def create_index(self):
        self.con.execute(
            f"ALTER TABLE {self.table} ADD COLUMN tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED"
        )
        self.con.execute(f"CREATE INDEX {self.index} ON {self.table} USING gin (tsv)")

    def top10(self, kind, terms):
        sql = (
            f"SELECT id FROM {self.table}, to_tsquery('simple', %s) q WHERE tsv @@ q "
            "ORDER BY ts_rank_cd(tsv, q) DESC LIMIT 10"
        )
        return [r[0] for r in self.con.execute(sql, [TSOP[kind].join(terms)]).fetchall()]

    def count(self, kind, terms):
        sql = f"SELECT count(*) FROM {self.table} WHERE tsv @@ to_tsquery('simple', %s)"
        return self.con.execute(sql, [TSOP[kind].join(terms)]).fetchone()[0]

    def version(self):
        return self.con.execute("SHOW server_version").fetchone()[0].split()[0]


class BitBm25Pg(_Postgres):
    """pg_bitbm25: the bitbm25 engine as a Postgres index access method, exact BM25, TIN query text."""

    table, index = "docs_bb", "docs_bb_idx"
    positions = False  # the extension's default: a smaller index that answers no phrases

    def create_index(self):
        self.con.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        # the corpus is normalized already (lowercase words): whitespace analysis gives the oracle's terms
        self.con.execute(
            f"CREATE INDEX {self.index} ON {self.table} USING bitbm25 (body) "
            f"WITH (tokenizer = 'whitespace', positions = {str(self.positions).lower()})"
        )

    def _text(self, kind, terms):
        if kind == "phrase":
            if not self.positions:
                raise NotImplementedError("phrases need an index with positions: engine bitbm25-pg-positions")
            return '"' + " ".join(terms) + '"'
        return (" OR " if kind == "or" else " ").join(terms)

    def top10(self, kind, terms):
        sql = f"SELECT id FROM {self.table} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
        return [r[0] for r in self.con.execute(sql, [self._text(kind, terms)]).fetchall()]

    def count(self, kind, terms):
        sql = f"SELECT count(*) FROM {self.table} WHERE body ==> %s"
        return self.con.execute(sql, [self._text(kind, terms)]).fetchone()[0]

    def size_bytes(self):
        """The index's pages and its cache files (the segments mapped from the data directory)."""
        sql = "SELECT pg_relation_size(%s::regclass) + bitbm25.cache_bytes(%s::regclass)"
        return self.con.execute(sql, [self.index, self.index]).fetchone()[0]

    def version(self):
        v = self.con.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_bitbm25'").fetchone()[0]
        return f"pg_bitbm25 {v}"


class BitBm25PgPositions(BitBm25Pg):
    """The same with word positions stored, as pg_search's index has them: answers phrases too."""

    table, index = "docs_bbp", "docs_bbp_idx"
    positions = True
