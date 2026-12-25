"""A managed-service profile for pg_calipers: no preload, the cache on a local volume of its own.

A managed Postgres service lets a customer add only the provider's libraries to
shared_preload_libraries, and keeps fast local storage apart from the data volume. pg_calipers works
without its preload library (only `calipers.preload` needs it), and `calipers.cache_dir` puts its cache
files on another volume. This script measures what that costs on pg-fold's `cohere_1m_s` (Cohere 1M
as halfvec(768)), through the calipers index only (the table's other indexes are marked invalid while
it runs, as conns.py does). The driver (a shell script) restarts the server between steps and sets
PROFILE to name the setup; steady-state speed comes from conns.py.

    python -I lab/vec/managed.py first [N]       N new connections in turn after a restart: connect, first search, 9 more
    python -I lab/vec/managed.py gap [SECONDS]   a search from a new connection every 0.5 s until 20 in a row take
                                                 under 10 ms (a node whose cache volume is empty: a failover to a new
                                                 instance); START (epoch seconds) is when the server was started
    python -I lab/vec/managed.py verify          calipers_verify on the index, as a scheduled job (pg_cron) would run it
                                                 (needs the extension's current SQL objects, which pg-fold's database lacks)

Each search: the 10 nearest rows to one of the dataset's 1,000 queries, `calipers.recall = 0.95`.
"""
import glob, os, sys, time
from contextlib import contextmanager
from pathlib import Path
import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
T = os.environ.get("TABLE", "cohere_1m_s")
INDEX = os.environ.get("INDEX", "cohere_1m_s_calipers")
PROFILE = os.environ.get("PROFILE", "unnamed")
ds = Dataset("cohere-1m")
Q = [HalfVector(q) for q in ds.queries]
SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s LIMIT 10"


def text(v):
    return v.decode() if isinstance(v, (bytes, bytearray)) else v


def connect():
    c = psycopg.connect(DSN, autocommit=True)
    register_vector(c)
    c.execute("SET calipers.recall = 0.95")
    return c


@contextmanager
def only_calipers():
    """The table's indexes other than INDEX marked invalid, so that a search without the calipers
    index's cache falls to a sequential scan (what a table with only a calipers index gives), not to
    HNSW or VectorChord; restored on exit."""
    c = psycopg.connect(DSN, autocommit=True)
    others = [text(r[0]) for r in c.execute(
        "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass AND indexrelid <> %s::regclass AND indisvalid",
        (T, INDEX)).fetchall()]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    c.execute(flip, (False, others))
    try:
        yield
    finally:
        c.execute(flip, (True, others))
        c.close()


def ms(t0):
    return (time.perf_counter() - t0) * 1000


def first(n):
    rng = np.random.default_rng(229)
    with only_calipers():
        rows = []
        for i in range(n):
            t0 = time.perf_counter()
            c = connect()
            t_conn = ms(t0)
            q = Q[rng.integers(len(Q))]
            t0 = time.perf_counter()
            c.execute(SQL, (q,)).fetchall()
            t_first = ms(t0)
            rest = []
            for _ in range(9):
                q = Q[rng.integers(len(Q))]
                t0 = time.perf_counter()
                c.execute(SQL, (q,)).fetchall()
                rest.append(ms(t0))
            if i == 0:
                plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + SQL, (Q[0],)).fetchall())
            c.close()
            rows.append((t_conn, t_first, float(np.median(rest))))
            log("managed", ds.name, profile=PROFILE, step="first", connection=i + 1, connect_ms=f"{t_conn:.1f}",
                first_ms=f"{t_first:.2f}", next9_median_ms=f"{rows[-1][2]:.2f}")
        a = np.array(rows)
        log("managed", ds.name, profile=PROFILE, step="first summary", connections=n,
            first_ms_conn1=f"{a[0, 1]:.2f}", first_ms_median_2_to_n=f"{np.median(a[1:, 1]):.2f}",
            first_ms_max_2_to_n=f"{a[1:, 1].max():.2f}", next9_median_ms=f"{np.median(a[:, 2]):.2f}",
            uses_index=INDEX in plan)


def gap(seconds):
    start = float(os.environ.get("START", time.time()))
    rng = np.random.default_rng(230)
    # (pg-fold's database holds an older copy of the extension's SQL objects, without the calipers_rebuilds
    # view: the rebuild's end is taken from its file, which it renames into place when done)
    cache_glob = os.environ.get("CACHE_GLOB", "")
    fast_run, first_fast, steady_at, slow, worst, n, cache_at = 0, None, None, 0, 0.0, 0, None
    with only_calipers():
        while time.time() - start < seconds:
            t_loop = time.time()
            q = Q[rng.integers(len(Q))]
            try:
                c = connect()
                c.execute("SET statement_timeout = '20s'")
                t0 = time.perf_counter()
                c.execute(SQL, (q,)).fetchall()
                lat = ms(t0)
                c.close()
            except psycopg.Error as e:
                lat = float("inf")
                log("managed", ds.name, profile=PROFILE, step="gap error", at_s=f"{t_loop - start:.1f}", error=type(e).__name__)
            n += 1
            worst = max(worst, lat)
            if cache_glob and cache_at is None and glob.glob(cache_glob, recursive=True):
                cache_at = time.time() - start
            if lat < 10:
                fast_run += 1
                if first_fast is None:
                    first_fast = t_loop - start
                if fast_run == 20:
                    steady_at = t_loop - start - 19 * 0.5
                    break
            else:
                fast_run = 0
                slow += 1
            time.sleep(max(0.0, 0.5 - (time.time() - t_loop)))
    log("managed", ds.name, profile=PROFILE, step="gap", searches=n, slow_searches=slow,
        worst_ms=f"{worst:.0f}", first_fast_s=f"{first_fast:.1f}" if first_fast is not None else "never",
        steady_s=f"{steady_at:.1f}" if steady_at is not None else f"not within {seconds} s",
        cache_file_s=f"{cache_at:.1f}" if cache_at is not None else "not seen")


def verify():
    c = psycopg.connect(DSN, autocommit=True)
    t0 = time.perf_counter()
    rows = c.execute("SELECT \"check\", ok, detail FROM calipers_verify(%s::regclass)", (INDEX,)).fetchall()
    t = ms(t0)
    log("managed", ds.name, profile=PROFILE, step="verify", seconds=f"{t / 1000:.1f}", all_ok=all(r[1] for r in rows),
        checks="; ".join(f"{text(r[0])}: {r[1]} ({text(r[2])[:120]})" for r in rows))


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "first"
    if what == "first":
        first(int(sys.argv[2]) if len(sys.argv) > 2 else 20)
    elif what == "gap":
        gap(float(sys.argv[2]) if len(sys.argv) > 2 else 300)
    elif what == "verify":
        verify()
    else:
        sys.exit(__doc__)
