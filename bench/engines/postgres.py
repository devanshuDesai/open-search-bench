"""Postgres engines, both served by the ParadeDB container from docker-compose.yml.

ParadeDB: pg_search BM25 index.  Gin: built-in tsvector + GIN, ranked with ts_rank_cd (not BM25).
Latencies include the client round trip into the Docker VM.
"""

import os
import time

import psycopg

DSN = os.environ.get("BENCH_PG_DSN", "postgresql://bench:bench@localhost:5433/bench")
OPS = {"or": "|||", "and": "&&&", "phrase": "###"}
TSOP = {"or": " | ", "and": " & ", "phrase": " <-> "}


class _Postgres:
    table = index = ""

    def build(self, docs, workdir):
        self.con = psycopg.connect(DSN, autocommit=True)
        c = self.con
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
        c.execute("SET statement_timeout = '60s'")
        return took

    def size_bytes(self):
        return self.con.execute("SELECT pg_relation_size(%s::regclass)", [self.index]).fetchone()[0]

    def close(self):
        self.con.close()


class ParadeDB(_Postgres):
    table, index = "docs_pdb", "docs_pdb_bm25"

    def create_index(self):
        self.con.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
        self.con.execute(f"CREATE INDEX {self.index} ON {self.table} USING bm25 (id, body) WITH (key_field='id')")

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
