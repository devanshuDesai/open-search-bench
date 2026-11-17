"""LanceDB's native (non-Tantivy) inverted index with BM25."""

import importlib.metadata
import time
from datetime import timedelta

import lancedb
import pyarrow as pa
from lancedb.query import FullTextOperator, MatchQuery, PhraseQuery

from . import dir_size


class Lance:
    def build(self, docs, workdir):
        self.dir, self.n = workdir, len(docs)
        db = lancedb.connect(str(workdir))
        self.t = db.create_table("docs", pa.table({"id": pa.array(range(len(docs)), pa.int64()), "body": list(docs)}))
        self.base = dir_size(workdir)
        t0 = time.perf_counter()
        self.t.create_fts_index(
            "body", with_position=True, base_tokenizer="simple", lower_case=False, stem=False,
            remove_stop_words=False, ascii_folding=False, wait_timeout=timedelta(hours=1),
        )
        return time.perf_counter() - t0

    def _search(self, kind, terms, limit):
        text = " ".join(terms)
        if kind == "phrase":
            q = PhraseQuery(text, "body")
        else:
            q = MatchQuery(text, "body", operator=FullTextOperator.AND if kind == "and" else FullTextOperator.OR)
        return self.t.search(q, query_type="fts").select(["id", "_score"]).limit(limit).to_arrow()

    def top10(self, kind, terms):
        return self._search(kind, terms, 10)["id"].to_pylist()

    def count(self, kind, terms):
        # ponytail: no count API for FTS, so fetch every match; this is what a user would have to do today
        return self._search(kind, terms, self.n).num_rows

    def size_bytes(self):
        return dir_size(self.dir) - self.base

    def version(self):
        return f"lancedb {importlib.metadata.version('lancedb')}"

    def close(self):
        pass
