"""bitbm25, the experimental kernel this benchmark was built to evaluate. Lives in its own repo and is
installed separately (`uv pip install ../bitbm25`) so the benchmark carries no dependency on it.
The index is saved and served from the mapped file, as the other engines serve theirs from disk."""

import importlib.metadata
import time


class BitBM25:
    def build(self, docs, workdir):
        import bitbm25

        t0 = time.perf_counter()
        self.path = workdir / "index.bitbm25"
        bitbm25.build(str(self.path), docs)  # batches on all cores, merged into the file
        self.idx = bitbm25.Index.open(str(self.path))
        return time.perf_counter() - t0

    def top10(self, kind, terms):
        return self.idx.top_k(terms, kind == "and", 10, phrase=kind == "phrase")

    def count(self, kind, terms):
        return self.idx.count(terms, kind == "and", phrase=kind == "phrase")

    def size_bytes(self):
        return self.path.stat().st_size

    def version(self):
        return f"bitbm25 {importlib.metadata.version('bitbm25')}, mmap"

    def close(self):
        pass
