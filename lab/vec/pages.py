"""The pages a query reads, per engine: Postgres's buffers are emptied (pg_buffercache_evict_all),
one query runs, and the buffers it filled are listed by relation (index, table, TOAST table, TOAST
index). The page sets go to a file, a line a query, for lab/vec/pagemodel.py to model a cache of
any size over. calipers's own index is a mapped file, not a relation: its pages come from the
kernel (caliperslab --pages); here only its table and TOAST pages are counted.

Only main-fork pages of the four relations are listed (not the visibility or free space maps, not
the catalogs). Buffers the eviction could not evict (pinned) are counted and logged as `skipped`;
they would be listed although the query may not have read them. The log row has the recall on all
queries and on the second half (`recall_test`), the half pagemodel.py counts misses on.

Usage: python -I lab/vec/pages.py <dataset> <out file> [engine ...] [--nq 300] [--only LABEL] [--recall-only]   (the benchmark Postgres must be up)
  --only LABEL    just that setting (one from ENGINES, which need not be in SETTINGS)
  --recall-only   no eviction and no pages: run each setting warm and log its recall (`pg_recall`)"""
import sys
import numpy as np, psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, "lab/vec")
from common import Dataset, log, recall
from pgbench import DSN, ENGINES, ensure_index, index_name, index_names, table

# The settings measured: about recall 0.90 to 0.995 for each, from the scorecard's sweeps.
SETTINGS = {
    "calipers": ["probes=64", "probes=128", "probes=256", "probes=512", "probes=1024"],
    "hnsw": ["ef_search=40", "ef_search=80", "ef_search=160", "ef_search=320", "ef_search=640"],
    "vchordrq": ["probes=10,epsilon=1.9", "probes=20,epsilon=1.9", "probes=40,epsilon=1.9", "probes=80,epsilon=1.9", "probes=160,epsilon=1.9", "probes=320,epsilon=1.9"],
    "prism": ["nprobe=10", "nprobe=20", "nprobe=40", "nprobe=80", "nprobe=160"],
    "diskann": ["list=50,rescore=25", "list=100,rescore=50", "list=100,rescore=100", "list=200,rescore=200", "list=400,rescore=400"],
}
args = [a for a in sys.argv[1:] if not a.startswith("--")]
nq = int(sys.argv[sys.argv.index("--nq") + 1]) if "--nq" in sys.argv else 300
only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
recall_only = "--recall-only" in sys.argv
args = [a for a in args if a not in (str(nq), only)]
ds = Dataset(args[0])
engines = args[2:] or list(SETTINGS)
for e in engines:
    if e not in SETTINGS:
        sys.exit(f"unknown engine {e}")
    if only and only not in [label for label, _ in ENGINES[e][1]]:
        sys.exit(f"{e} has no setting {only}")
if not 2 <= nq <= len(ds.queries):
    sys.exit(f"--nq must be from 2 to {len(ds.queries)}")
out = None if recall_only else open(args[1], "a")
with psycopg.connect(DSN, autocommit=True) as c:
    register_vector(c)
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_buffercache")
    t = table(ds)
    for e in engines:
        ensure_index(c, ds, e)
        with c.transaction(force_rollback=True):
            for other in index_names(c, ds):
                if other != index_name(ds, e):
                    c.execute(f"DROP INDEX {other}")
            idx = index_name(ds, e)
            # relfilenode -> kind: i the index, h the table, t its TOAST table, x the TOAST table's index
            rels = dict(c.execute(f"""SELECT pg_relation_filenode(r), k FROM (VALUES ('{idx}'::regclass, 'i'), ('{t}'::regclass, 'h'),
                ((SELECT reltoastrelid FROM pg_class WHERE oid = '{t}'::regclass)::regclass, 't'),
                ((SELECT indexrelid FROM pg_index WHERE indrelid = (SELECT reltoastrelid FROM pg_class WHERE oid = '{t}'::regclass))::regclass, 'x')) v(r, k)""").fetchall())
            rels = {f: k.decode() if isinstance(k, bytes) else k for f, k in rels.items()}  # (the database is SQL_ASCII: text arrives as bytes)
            db = c.execute("SELECT oid FROM pg_database WHERE datname = current_database()").fetchone()[0]
            cur = c.cursor(binary=True)
            for label, settings in ENGINES[e][1]:
                if (label != only) if only else (label not in SETTINGS[e]):
                    continue
                # a savepoint: this label's SET LOCALs end with it, so none carries into the next label
                with c.transaction(force_rollback=True):
                    for s in settings:
                        c.execute(s.replace("SET ", "SET LOCAL ", 1))
                    query = f"SELECT id FROM {t} ORDER BY embedding <=> %s LIMIT 10"
                    half = nq // 2
                    if recall_only:
                        for qi in range(nq):  # once untimed, so the pages are in memory; recall does not depend on it
                            cur.execute(query, (ds.queries[qi],), prepare=True).fetchall()
                        found = [[r[0] for r in cur.execute(query, (ds.queries[qi],), prepare=True).fetchall()] for qi in range(nq)]
                        log("pg_recall", ds.name, engine=e, setting=label, recall=f"{recall(found, ds.gt[:nq]):.4f}",
                            recall_test=f"{recall(found[half:], ds.gt[half:nq]):.4f}", nq=nq)
                        continue
                    found, counts, skipped = [], {k: 0 for k in "ihtx"}, 0
                    for qi in range(nq):
                        skipped += c.execute("SELECT buffers_skipped FROM pg_buffercache_evict_all()").fetchone()[0]
                        found.append([r[0] for r in cur.execute(query, (ds.queries[qi],), prepare=True).fetchall()])
                        pages = c.execute("SELECT relfilenode::oid, relblocknumber FROM pg_buffercache WHERE reldatabase = %s AND relforknumber = 0 "
                                          "AND relfilenode::oid = ANY(%s)", (db, list(rels))).fetchall()
                        for f, _ in pages:
                            counts[rels[f]] += 1
                        out.write(f"{e} {label} {qi} " + " ".join(f"{rels[f]}{b}" for f, b in pages) + "\n")
                    log("pg_pages", ds.name, engine=e, setting=label, recall=f"{recall(found, ds.gt[:nq]):.4f}",
                        recall_test=f"{recall(found[half:], ds.gt[half:nq]):.4f}", nq=nq, skipped=skipped,
                        **{f"{name}_pages": f"{counts[k] / nq:.1f}" for k, name in zip("ihtx", ("index", "table", "toast", "toast_index"))})
                    out.flush()
