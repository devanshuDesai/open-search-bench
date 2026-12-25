"""Does PRISM lose rows when several sessions insert at once? PRISM takes new index pages with
ReadBufferExtended(P_NEW) and no relation extension lock (pg_vectorsearch src/pg/bufstorage.c,
pg_new_page); since PostgreSQL 16, P_NEW skips that lock, so two inserts can be handed one block.

Each trial: a table of the first BASE rows of Cohere (lab/vec/writes.py's cluster), a PRISM index
on it, then WRITERS sessions insert the next INSERT rows, one a transaction. Then every inserted
row, and a sample of the built rows, is searched for by its own vector at nprobe 10,000 (every
list): a row the index still holds comes back first (distance 0). Rows not found are lost from
the index. One writer is the control. A second check reads the index's posting pages directly
(prism_tids_clusters): which inserted rows' tids they hold at all.

Found (P41, x86, PostgreSQL 18.7, pg_vectorsearch b7cef3d, 100k rows built, 60,000 inserted):
1 writer, 0 rows missed; 3 writers, 1,692 missed by the search, 13 gone from the pages, no error;
8 writers, 1,040 missed, 14 gone, one insert failed ("buffer io ... is not owned by resource
owner Portal"). In lab/vec/writes.py at 1M, one of three writers failed in 2 of 2 runs with
"unexpected data beyond EOF", the error PostgreSQL raises when it catches the race.
Usage: VECBENCH_PG=... python -I lab/vec/prism_race.py [writers ...]   (default 1 8)"""
import os, sys, time
from pathlib import Path
os.environ.setdefault("WRITES_BASE", "100000")
sys.path.insert(0, str(Path(__file__).parent))
import multiprocessing as mp
import numpy as np
import writes as W
from pgvector import HalfVector

INSERT = int(os.environ.get("RACE_INSERT", "60000"))
ENGINE = os.environ.get("RACE_ENGINE", "prism")  # or calipers, vchordrq, hnsw: the same test, each searched as fully as it can be
FULL = {"prism": ["SET prism.nprobe = 10000"], "calipers": [], "vchordrq": ["SET vchordrq.probes = '2000'"], "hnsw": ["SET hnsw.ef_search = 1000"]}


def writer(w, n_writers, q):
    ds = W.Dataset(W.DS)
    done, err = 0, ""
    with W.connect() as c:
        c.execute("SET synchronous_commit = off")  # (a race test: more extensions a second)
        cur = c.cursor(binary=True)
        for i in range(W.BASE + w, W.BASE + INSERT, n_writers):
            try:
                cur.execute("INSERT INTO w (id, embedding) VALUES (%s, %s)", (i, HalfVector(ds.base[i])))
                done += 1
            except Exception as e:
                err = err or str(e).splitlines()[0]
    q.put((done, err))


def trial(ds, n_writers):
    with W.connect() as c:
        c.execute("DROP TABLE IF EXISTS w")
        c.execute(f"CREATE TABLE w (id int, embedding halfvec({ds.d}))")
        c.execute("INSERT INTO w SELECT * FROM base")
        c.execute("ALTER TABLE w SET (autovacuum_enabled = off)")
        c.execute("VACUUM ANALYZE w")
        c.execute(f"CREATE INDEX w_ix ON w USING {W.ENGINES[ENGINE][0]}")
    q = mp.Queue()
    t0 = time.time()
    ps = [mp.Process(target=writer, args=(w, n_writers, q)) for w in range(n_writers)]
    [p.start() for p in ps]
    res = [q.get() for _ in ps]
    [p.join() for p in ps]
    secs = time.time() - t0
    inserted = sum(r[0] for r in res)
    errors = [r[1] for r in res if r[1]]
    rng = np.random.default_rng(7)
    new = np.arange(W.BASE, W.BASE + INSERT)
    old = rng.choice(W.BASE, 1000, replace=False)
    lost_new, lost_old = [], []
    with W.connect() as c:
        for setting in FULL[ENGINE]:
            c.execute(setting)
        c.execute("SET enable_seqscan = off")
        have = {r[0] for r in c.execute("SELECT id FROM w WHERE id >= %s", (W.BASE,)).fetchall()}
        cur = c.cursor(binary=True)
        for ids, lost in ((new, lost_new), (old, lost_old)):
            for i in ids:
                if i >= W.BASE and int(i) not in have:
                    continue  # its insert failed: not in the table
                got = cur.execute("SELECT id, embedding <=> %s FROM w ORDER BY embedding <=> %s LIMIT 5", (HalfVector(ds.base[i]),) * 2).fetchall()
                if not any(g[0] == i or g[1] < 1e-6 for g in got):
                    lost.append(int(i))
        size = c.execute("SELECT pg_relation_size('w_ix')").fetchone()[0]
        # the second check, by the index's own pages: which inserted rows' tids it holds
        held = held_old = None
        if ENGINE == "prism":
            held = c.execute("SELECT count(DISTINCT tid) FROM prism_tids_clusters('w_ix'::regclass, ARRAY(SELECT ctid FROM w WHERE id >= %s))", (W.BASE,)).fetchone()[0]
            held_old = c.execute("SELECT count(DISTINCT tid) FROM prism_tids_clusters('w_ix'::regclass, ARRAY(SELECT ctid FROM w WHERE id < %s))", (W.BASE,)).fetchone()[0]
    print(f"{ENGINE} writers={n_writers} inserted={inserted} in {secs:.0f} s, insert errors={len(errors)} {errors[:1]};"
          f" table has {len(have)} new rows; search at every list misses {len(lost_new)} of them {lost_new[:5]} and {len(lost_old)} of 1000 built rows;"
          f" the posting pages hold {held} of the new rows' tids and {held_old} of {W.BASE} built; index {size >> 20} MB",
          flush=True)


def main():
    ds = W.Dataset(W.DS)
    W.setup(ds)
    try:
        for n in [int(x) for x in sys.argv[1:]] or [1, 8]:
            trial(ds, n)
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)


if __name__ == "__main__":
    main()
