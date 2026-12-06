"""Piece 4 (Functions) part A workloads (bitbm25 plan `2026-12-04-functions.md`, Task A15).

Two halves:

- `det-setup` / `det-sql`: the extension's default paths, for the per-piece instruction-count
  gate (`bench/det/ab.py` over single-user backends, `STDIN=<file> postgres --single`): top 10
  and count of OR and AND queries, their planning (`EXPLAIN`), and a `REINDEX`. Part A adds only
  functions nobody calls on these paths, so a difference is a layout effect.
- `timed`: the spec's added workloads (top 10 with `snippet`, `snippets`, a bound `highlight`,
  `highlight_ansi`; `tokenize` of a 10 kB text; part B's `explain_score`, `more_like_this`, the
  `dense_ratio` and `k1` variants, `score / max_score` and `score_inspect` of 20 terms), timed with 1 and 8 clients on the release
  server and reported against the default top 10. `PG_SEARCH` holds pg_search's counterparts,
  which the per-wave gate runs against ParadeDB.

Usage (from the repo root, `uv run python -m bench.functions ...`):
    det-setup <dsn> [docs]            tables of the det gate (Wikipedia prefix, default 100,000)
    det-sql <dir>                     one .sql and .open.sql per workload
    timed <dsn> [docs] [seconds] [names]  the spec's workloads (Wikipedia prefix, default 250,000;
                                      names: comma-separated, the top 10 always runs)
"""

import json
import pathlib
import sys
import threading
import time

DATA = pathlib.Path("data") / "paradedb-wikipedia"

# pg_search's counterparts of the spec's workloads ("Speed risks and gate workloads")
PG_SEARCH = {
    "snippet": "SELECT id, pdb.snippet(body) FROM {t} WHERE body @@@ %s ORDER BY pdb.score(id) DESC LIMIT 10",
    "snippets": "SELECT id, pdb.snippets(body, max_num_chars => 50) FROM {t} WHERE body @@@ %s ORDER BY pdb.score(id) DESC LIMIT 10",
    "tokenize": "SELECT count(*) FROM paradedb.tokenize(paradedb.tokenizer('default'), %s)",
}

OURS = {
    "top10": "SELECT id, bitbm25.score(ctid) AS s FROM {t} WHERE body ==> %s ORDER BY s DESC LIMIT 10",
    "snippet": "SELECT id, bitbm25.snippet(body) FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "snippets": "SELECT id, bitbm25.snippets(body, max_num_chars => 50) FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "highlight": "SELECT id, bitbm25.highlight(body) FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "highlight_ansi": "SELECT id, bitbm25.highlight_ansi(body, 80) FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "tokenize": "SELECT count(*) FROM bitbm25.tokenize(%s)",
    # part B (plan Task B10 Step 4)
    "explain_score": "SELECT id, bitbm25.explain_score(ctid) FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "more_like_this": "SELECT id FROM {t} WHERE body ==> bitbm25.more_like_this('{t}_idx', (SELECT body FROM {t} WHERE id = %s)) ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "dense_ratio": "SELECT id, bitbm25.score(ctid, dense_ratio => 0.1) AS s FROM {t} WHERE body ==> %s ORDER BY s DESC LIMIT 10",
    "k1": "SELECT id, bitbm25.score(ctid, dense_ratio => NULL, k1 => 2) AS s FROM {t} WHERE body ==> %s ORDER BY s DESC LIMIT 10",
    "max_score": "SELECT id, bitbm25.score(ctid) / bitbm25.max_score(ctid) FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10",
    "score_inspect": "SELECT * FROM bitbm25.score_inspect('{t}_idx', %s, dense_ratio => 0.1)",
}


# The per-wave gate's (`bench/wave.py --modules bench.functions`): the spec's workloads over the
# gate's corpus, each query as `%s`; tokenize over a 10 kB text made of the query; more_like_this
# of the row among ids 0-99 (`timed`'s) the query hashes to; score_inspect of the query's terms.
_PART_B = ("explain_score", "dense_ratio", "k1", "max_score", "score_inspect")
WAVE_WORKLOADS = [(wl, OURS[wl].format(t="fn_docs")) for wl in ("snippet", "snippets", "highlight", "highlight_ansi", *_PART_B)] + [
    ("tokenize", "SELECT count(*) FROM bitbm25.tokenize(left(repeat(%s || ' ', 1000), 10000))"),
    ("more_like_this", "SELECT id FROM fn_docs WHERE body ==> bitbm25.more_like_this('fn_docs_idx', (SELECT body FROM fn_docs WHERE id = mod(abs(hashtext(%s)::int8), 100))) ORDER BY bitbm25.score(ctid) DESC LIMIT 10"),
]


def WAVE_SETUP(con, docs, side: str) -> None:
    """`fn_docs` over the gate's corpus, with positions as `timed` builds it, once."""
    if not con.execute("SELECT to_regclass('fn_docs') IS NOT NULL").fetchone()[0]:
        load(con.info.dsn, "fn_docs", docs, "positions = true")


def docs(n: int) -> list[str]:
    import pyarrow.parquet as pq

    f = pq.ParquetFile(DATA / "corpus.parquet")
    out = []
    for batch in f.iter_batches(batch_size=65_536, columns=["body"]):
        out.extend(batch.column(0).to_pylist())
        if len(out) >= n:
            break
    return out[:n]


def queries(kind: str, k: int) -> list[str]:
    """The first `k` Wikipedia gate queries of `kind` (`or`, `and`) as TINQL."""
    out = []
    for line in open(DATA / "queries.jsonl"):
        q = json.loads(line)
        if q["kind"] == kind:
            words = [w for w in q["terms"] if w.isalnum()]
            if words:
                out.append(f" {kind.upper()} ".join(words))
        if len(out) == k:
            break
    return out


def load(dsn: str, table: str, rows: list[str], opts: str):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(f"CREATE EXTENSION IF NOT EXISTS pg_bitbm25; DROP TABLE IF EXISTS {table}; CREATE TABLE {table} (id int, body text)")
        with c.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
            for i, t in enumerate(rows):
                cp.write_row((i, t))
        c.execute(f"CREATE INDEX {table}_idx ON {table} USING bitbm25 (body) WITH ({opts})")
        c.execute(f"VACUUM ANALYZE {table}")
        c.execute("CHECKPOINT")


def det_setup(dsn: str, n: int = 100_000):
    load(dsn, "gate_docs", docs(n), "positions = true")


def sql_literal(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def det_sql(out: str):
    """Per workload `<wl>.sql` (50 queries x 20 repetitions, one statement a line), `<wl>.open.sql`
    (its first statement once: the library load, view opens and cache mapping the workload's own
    first statement does), `plan-<wl>.sql` (EXPLAIN x 100) and its open file; `build.sql`
    (REINDEX) against `build.open.sql` (SELECT 1)."""
    d = pathlib.Path(out)
    d.mkdir(parents=True, exist_ok=True)
    shapes = {
        "top10": "SELECT id FROM gate_docs WHERE body ==> {q} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;",
        "count": "SELECT count(*) FROM gate_docs WHERE body ==> {q};",
        "snippet": "SELECT id, bitbm25.snippet(body) FROM gate_docs WHERE body ==> {q} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;",
    }
    for kind in ("or", "and"):
        qs = queries(kind, 50)
        for name, shape in shapes.items():
            stmts = [shape.format(q=sql_literal(q)) for q in qs]
            wl = f"{name}-{kind}"
            (d / f"{wl}.sql").write_text("\n".join(stmts * 20) + "\n")
            (d / f"{wl}.open.sql").write_text(stmts[0] + "\n")
            plans = ["EXPLAIN (COSTS OFF) " + s for s in stmts]
            (d / f"plan-{wl}.sql").write_text("\n".join(plans * 100) + "\n")
            (d / f"plan-{wl}.open.sql").write_text(plans[0] + "\n")
    (d / "build.sql").write_text("REINDEX INDEX gate_docs_idx;\n")
    (d / "build.open.sql").write_text("SELECT 1;\n")


def twenty_terms(k: int) -> list[str]:
    """`k` OR queries of 20 distinct gate-query words each (score_inspect's workload)."""
    words = list(dict.fromkeys(w for q in queries("or", 500) for w in q.split(" OR ")))
    return [" OR ".join(words[i * 20 : i * 20 + 20]) for i in range(k)]


def timed(dsn: str, n: int = 250_000, seconds: float = 10.0, names: list[str] | None = None):
    """Each workload's queries per second with 1 and 8 clients, and its ratio to the default top 10
    (`names`: those workloads and the top 10; all by default)."""
    import psycopg

    with psycopg.connect(dsn) as c:
        have = c.execute("SELECT count(*) FROM pg_class WHERE relname = 'fn_docs'").fetchone()[0]
    if not have:
        load(dsn, "fn_docs", docs(n), "positions = true")
    qs = queries("or", 50) + queries("and", 50)
    ten_kb = " ".join(docs(200))[:10_000]
    results = {}
    special = {"tokenize": [(ten_kb,)], "more_like_this": [(i,) for i in range(100)], "score_inspect": [(q,) for q in twenty_terms(50)]}
    for wl, sql in OURS.items():
        if names and wl != "top10" and wl not in names:
            continue
        args = special.get(wl, [(q,) for q in qs])
        for clients in (1, 8):
            done = [0] * clients
            stop = time.perf_counter() + seconds

            def run(k):
                with psycopg.connect(dsn) as c:
                    i = k
                    while time.perf_counter() < stop:
                        c.execute(sql.format(t="fn_docs"), args[i % len(args)]).fetchall()
                        done[k] += 1
                        i += clients

            ts = [threading.Thread(target=run, args=(k,)) for k in range(clients)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            results[f"{wl}:{clients}"] = sum(done) / seconds
    for key, qps in results.items():
        base = results[f"top10:{key.split(':')[1]}"]
        print(f"{key:20s} {qps:10.1f} qps  {qps / base:6.3f} x default top 10")
    return results


if __name__ == "__main__":
    cmd, *rest = sys.argv[1:]
    if cmd == "det-setup":
        det_setup(rest[0], *(int(x) for x in rest[1:]))
    elif cmd == "det-sql":
        det_sql(rest[0])
    elif cmd == "timed":
        timed(rest[0], int(rest[1]) if len(rest) > 1 else 250_000, float(rest[2]) if len(rest) > 2 else 10.0, rest[3].split(",") if len(rest) > 3 else None)
    else:
        sys.exit(__doc__)
