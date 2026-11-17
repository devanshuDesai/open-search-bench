"""DuckDB's core `fts` extension (BM25 via match_bm25). No phrase queries."""

import os
import time

import duckdb
import pyarrow as pa


class DuckDB:
    def build(self, docs, workdir):
        workdir.mkdir(parents=True, exist_ok=True)
        self.path = workdir / "db.duckdb"
        # Keep extension downloads under XDG_DATA_HOME when set, instead of ~/.duckdb
        xdg = os.environ.get("XDG_DATA_HOME")
        config = {"extension_directory": f"{xdg}/duckdb/extensions"} if xdg else {}
        self.con = duckdb.connect(str(self.path), config=config)
        self.con.execute("INSTALL fts; LOAD fts")
        self.con.register("src", pa.table({"id": pa.array(range(len(docs)), pa.int64()), "body": list(docs)}))
        self.con.execute("CREATE TABLE docs AS SELECT * FROM src; CHECKPOINT")
        self.base = os.path.getsize(self.path)
        t0 = time.perf_counter()
        # Text is already normalized; keep DuckDB from altering it (default ignore regex drops digits).
        self.con.execute(
            "PRAGMA create_fts_index('docs', 'id', 'body', stemmer='none', stopwords='none', "
            "ignore='[^a-z0-9]+', strip_accents=0, lower=0, overwrite=1)"
        )
        self.con.execute("CHECKPOINT")
        return time.perf_counter() - t0

    def _scored(self, kind):
        if kind == "phrase":
            raise NotImplementedError("duckdb fts has no phrase queries")
        conj = 1 if kind == "and" else 0
        return f"(SELECT id, fts_main_docs.match_bm25(id, ?, conjunctive := {conj}) AS s FROM docs) WHERE s IS NOT NULL"

    def top10(self, kind, terms):
        sql = f"SELECT id FROM {self._scored(kind)} ORDER BY s DESC LIMIT 10"
        return [r[0] for r in self.con.execute(sql, [" ".join(terms)]).fetchall()]

    def count(self, kind, terms):
        return self.con.execute(f"SELECT count(*) FROM {self._scored(kind)}", [" ".join(terms)]).fetchone()[0]

    def size_bytes(self):
        return os.path.getsize(self.path) - self.base

    def version(self):
        return f"duckdb {duckdb.__version__}"

    def close(self):
        self.con.close()
