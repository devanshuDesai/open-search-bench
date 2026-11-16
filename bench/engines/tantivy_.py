"""Tantivy, the Rust library inside ParadeDB, Quickwit and LanceDB's legacy FTS. Run in-process via tantivy-py."""

import importlib.metadata
import time

import tantivy
from tantivy import Occur, Query

from . import dir_size


class Tantivy:
    def build(self, docs, workdir):
        sb = tantivy.SchemaBuilder()
        sb.add_integer_field("id", stored=False, indexed=False, fast=True)  # columnar lookup, no doc-store fetch
        sb.add_text_field("body", stored=False, tokenizer_name="default", index_option="position")
        self.schema = sb.build()
        self.dir = workdir
        t0 = time.perf_counter()
        index = tantivy.Index(self.schema, path=str(workdir))
        writer = index.writer(heap_size=1_000_000_000)
        for i, d in enumerate(docs):
            writer.add_document(tantivy.Document(id=i, body=d))
        writer.commit()
        writer.wait_merging_threads()
        index.reload()
        self.searcher = index.searcher()
        return time.perf_counter() - t0

    def _query(self, kind, terms):
        if kind == "phrase":
            return Query.phrase_query(self.schema, "body", terms)
        occur = Occur.Must if kind == "and" else Occur.Should
        return Query.boolean_query([(occur, Query.term_query(self.schema, "body", t)) for t in terms])

    def top10(self, kind, terms):
        hits = self.searcher.search(self._query(kind, terms), 10, count=False).hits
        return self.searcher.fast_field_values("id", [addr for _, addr in hits])

    def count(self, kind, terms):
        return self.searcher.search(self._query(kind, terms), 1, count=True).count

    def size_bytes(self):
        return dir_size(self.dir)

    def version(self):
        return f"tantivy-py {importlib.metadata.version('tantivy')}, segments={self.searcher.num_segments}"

    def close(self):
        pass
