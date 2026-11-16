"""bitbm25, the experimental kernel this benchmark was built to evaluate. Lives in its own repo and is
installed separately (`uv pip install ../bitbm25`) so the benchmark carries no dependency on it.
Phase 1 index is in memory only, so size is heap footprint rather than bytes on disk."""

import importlib.metadata
import time


class BitBM25:
    def build(self, docs, workdir):
        import bitbm25

        t0 = time.perf_counter()
        self.idx = bitbm25.Index(docs)
        return time.perf_counter() - t0

    def top10(self, kind, terms):
        if kind == "phrase":
            raise NotImplementedError("bitbm25 stores no positions yet")
        return self.idx.top_k(terms, kind == "and", 10)

    def count(self, kind, terms):
        if kind == "phrase":
            raise NotImplementedError("bitbm25 stores no positions yet")
        return self.idx.count(terms, kind == "and")

    def size_bytes(self):
        return self.idx.size_bytes()

    def version(self):
        return f"bitbm25 {importlib.metadata.version('bitbm25')} (in-memory)"

    def close(self):
        pass
