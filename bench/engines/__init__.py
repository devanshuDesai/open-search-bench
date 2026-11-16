"""Engine adapters. Each adapter implements:

    build(docs, workdir) -> float      seconds spent creating the index (data loading excluded)
    top10(kind, terms) -> list[int]    doc ids, best first; kind is "or" | "and" | "phrase"
    count(kind, terms) -> int          number of matching docs
    size_bytes() -> int                on-disk index size
    version() -> str
    close()

Raise NotImplementedError for a workload the engine cannot express; it is reported as unsupported.
"""

import importlib
import pathlib

ENGINES = {
    "tantivy": "bench.engines.tantivy_:Tantivy",
    "duckdb": "bench.engines.duckdb_:DuckDB",
    "lance": "bench.engines.lance_:Lance",
    "paradedb": "bench.engines.postgres:ParadeDB",
    "gin": "bench.engines.postgres:Gin",
    "bitbm25": "bench.engines.bitbm25_:BitBM25",
}


def get(name: str):
    module, cls = ENGINES[name].split(":")
    return getattr(importlib.import_module(module), cls)()


def dir_size(path: pathlib.Path) -> int:
    return sum(f.stat().st_size for f in pathlib.Path(path).rglob("*") if f.is_file())
