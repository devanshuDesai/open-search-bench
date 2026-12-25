"""Per-query recall, not only its mean: how many queries find 5 or fewer of their true 10.

A mean recall of 0.95 can hide queries that find half their neighbours. This script runs every
query of a dataset (untimed) through each vector index on its table, one index at a time (the
others dropped in the transaction, then rolled back), at several settings each, and logs the
distribution of recall@10 over the queries: the mean, the share of queries at or below 0.5 and
0.8, the share below 1, and the 1st, 5th and 10th percentiles.

calipers runs at `calipers.recall` targets (and its default); HNSW at `hnsw.ef_search` values;
VectorChord at `vchordrq.probes` values, if those indexes exist. Compare engines at equal mean.

Usage (the benchmark cluster on 127.0.0.1:28900 must be running; no timing, so any slot does):
  .venv/bin/python -I lab/vec/recalldist.py cohere-1m [--nq 1000] [--label TEXT]
Rows go to log.tsv as experiment `recalldist`.
"""
import argparse, sys

import numpy as np, psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log

DSN = "host=127.0.0.1 port=28900 user=bench dbname=postgres"
SETTINGS = {
    "calipers": [None] + [f"calipers.recall = {t}" for t in ("0.85", "0.9", "0.95", "0.97", "0.99", "0.995")],
    "hnsw": [f"hnsw.ef_search = {e}" for e in (10, 20, 40, 64, 100, 160, 256, 400, 640)],
    "vchordrq": [f"vchordrq.probes = {p}" for p in (5, 10, 20, 40, 80, 160, 320)],
}


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (the benchmark databases are SQL_ASCII)


def dist(per_query):
    r = np.asarray(per_query)
    return dict(recall=f"{r.mean():.4f}", le_05=f"{(r <= 0.5).mean():.4f}", le_08=f"{(r <= 0.8).mean():.4f}",
                lt_1=f"{(r < 1.0).mean():.4f}", p1=f"{np.percentile(r, 1):.2f}", p5=f"{np.percentile(r, 5):.2f}",
                p10=f"{np.percentile(r, 10):.2f}", worst=f"{r.min():.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--nq", type=int, default=1000)
    ap.add_argument("--label", default="")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    table = ds.name.replace("-", "_")
    nq = min(a.nq, len(ds.queries))
    Q, gt = ds.queries[:nq], [set(map(int, g[:10])) for g in ds.gt[:nq]]
    with psycopg.connect(DSN, autocommit=True) as c0:
        register_vector(c0)
        indexes = [(text(i), text(am)) for i, am in c0.execute(
            "SELECT i.indexrelid::regclass::text, a.amname FROM pg_index i JOIN pg_class r ON r.oid = i.indexrelid "
            "JOIN pg_am a ON a.oid = r.relam WHERE i.indrelid = %s::regclass AND a.amname IN ('calipers', 'hnsw', 'vchordrq') "
            "AND i.indisvalid AND i.indpred IS NULL ORDER BY 1", (table,)).fetchall()]
    print(f"{table}: {nq} queries; indexes {indexes}", flush=True)
    for index, am in indexes:
        for setting in SETTINGS[am]:
            with psycopg.connect(DSN) as c:  # one transaction: the other indexes are dropped in it, then rolled back
                register_vector(c)
                for other, _ in indexes:
                    if other != index:
                        c.execute(f"DROP INDEX {other}")
                if setting:
                    c.execute(f"SET LOCAL {setting}")
                cur = c.cursor(binary=True)
                sql = f"SELECT id FROM {table} ORDER BY embedding <=> %s LIMIT 10"
                plan = "\n".join(text(r[0]) for r in c.execute(f"EXPLAIN {sql}", (Q[0],)).fetchall())
                if index not in plan:
                    print(f"{index} {setting}: not planned\n{plan}", flush=True)
                    c.rollback()
                    continue
                per = []
                for v, g in zip(Q, gt):
                    got = {int(r[0]) for r in cur.execute(sql, (v,)).fetchall()}
                    per.append(len(got & g) / 10)
                c.rollback()
            d = dist(per)
            print(f"{am:9s} {index:28s} {setting or 'default':24s} " + " ".join(f"{k}={v}" for k, v in d.items()), flush=True)
            log("recalldist", ds.name, engine=am, index=index, build=a.label, setting=setting or "default", k=10, nq=nq, **d)


if __name__ == "__main__":
    main()
