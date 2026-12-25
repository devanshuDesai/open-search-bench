"""Searches over a mask: does a cache whose removed rows a mask clears search as fast as a whole cache
of the same live rows?

The objection: a vacuum that writes a mask (pg_calipers 169348f) leaves the removed rows in the cache
file, and every search passes over them until a whole fold drops them, so searches slow down.

One throwaway cluster of the benchmark's build ($VECBENCH_PG), on loopback port MASKS_PORT, in
MASKS_DIR (removed at the start and the end). For each share s in SHARES (percent of the rows):
two tables, m<s>a and m<s>b, each the first ROWS rows of Cohere 1M as halfvec, each with a calipers
index. In both, the same rows are deleted (ids whose id mod 20 falls below s/5), then VACUUM: each
vacuum writes a mask. Then one row (the data set's row ROWS, not in either table) goes into both,
and calipers_fold on m<s>b folds it: a fold that is not a vacuum's writes a whole cache, the live rows
of the masked file and the new row. m<s>a keeps its mask and holds the new row unfolded (a search
reads it from the index pages). calipers_fold folds nothing while no row waits, so without that row
m<s>b would keep its mask too (the first run of this script, 2026-12-13 22:40, so compared a mask
with a mask). Logged: each index's fold and cache file (calipers_index_info) and the .mask files that
name it. Checked: the exact search (calipers.recall = 1) of each query gives the same ids on both
tables, and the same as a sequential scan for the first 20.

Then ROUNDS rounds, in turn: in each round each table (a then b, b then a in the next round) runs
NQ queries at each setting in SETTINGS, one client. Logged per table, setting and round: median,
p95 and mean milliseconds, and recall against the exact answers.

Usage: python -I lab/vec/masks.py
"""
import os, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).parent))
from common import Dataset, log

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve() / "18.7" / "bin"
LABEL = Path(os.environ.get("VECBENCH_PG", "pg-bench")).name
DIR = Path(os.environ.get("MASKS_DIR", "/dev/shm/masks"))
PORT = int(os.environ.get("MASKS_PORT", "28979"))
DS = os.environ.get("MASKS_DS", "cohere-1m")
ROWS = int(os.environ.get("MASKS_ROWS", "300000"))
SHARES = [int(x) for x in os.environ.get("MASKS_SHARES", "10,25").split(",")]
NQ = int(os.environ.get("MASKS_NQ", "300"))
ROUNDS = int(os.environ.get("MASKS_ROUNDS", "3"))
SETTINGS = os.environ.get("MASKS_SETTINGS", "0.9,0.95,0.99,1").split(",")
SB = os.environ.get("MASKS_SB", "2GB")
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
SQL = "SELECT id FROM {t} ORDER BY embedding <=> %s LIMIT 10"


def pg(*args, check=True):
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def connect():
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True, prepare_threshold=None)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:
        pass
    return c


def setup():
    if DIR.name != "masks":
        sys.exit(f"MASKS_DIR must end in /masks: it is removed at the start and the end ({DIR})")
    teardown()
    DIR.mkdir(mode=0o700)
    if AS:
        import shutil
        shutil.chown(DIR, "vecbench", "vecbench")
    pg("initdb", "-D", DIR, "-U", "bench", "--data-checksums")
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = {SB}\n"
                "maintenance_work_mem = 2GB\nmax_parallel_maintenance_workers = 3\nmax_parallel_workers_per_gather = 0\n"
                "fsync = off\nsynchronous_commit = off\nfull_page_writes = off\njit = off\nmax_connections = 20\n"
                "max_worker_processes = 16\nautovacuum = off\ncalipers.replaced_cache_keep = 0\n")
    pg("pg_ctl", "-D", DIR, "-l", DIR / "log", "-w", "start")
    with connect() as c:
        for ext in ("vector", "pg_calipers"):
            c.execute(f"CREATE EXTENSION IF NOT EXISTS {ext} CASCADE")


def teardown():
    if DIR.exists():
        pg("pg_ctl", "-D", DIR, "-m", "immediate", "-w", "stop", check=False)
        subprocess.run(["rm", "-rf", "--", str(DIR)], check=True)


def load(c, ds, t):
    d = ds.d
    c.execute(f"CREATE TABLE {t} (id int PRIMARY KEY, embedding halfvec({d})) WITH (autovacuum_enabled = off)")
    row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])
    with c.cursor().copy(f"COPY {t} (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        for s in range(0, ROWS, 50_000):
            x = ds.base[s:min(s + 50_000, ROWS)]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 2 * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")
    c.execute(f"VACUUM ANALYZE {t}")
    t0 = time.perf_counter()
    c.execute(f"CREATE INDEX {t}_ix ON {t} USING calipers (embedding halfvec_cosine_ops)")
    return time.perf_counter() - t0


def masks_of(t):
    """The .mask files under pg_calipers named for the index (its OID first, its relfilenode third)."""
    with connect() as c:
        oid, node = c.execute("SELECT %s::regclass::oid, pg_relation_filenode(%s::regclass)", (f"{t}_ix", f"{t}_ix")).fetchone()
    return [f for f in (DIR / "pg_calipers").rglob("*.mask") if f.name.split("-")[0] == str(oid) or f.name.split("-")[2] == str(node)]


def answers(c, t, setting, qs):
    cur = c.cursor(binary=True)
    c.execute(f"SET calipers.recall = {setting}")
    out, ms = [], []
    for v in qs:
        t0 = time.perf_counter()
        out.append([r[0] for r in cur.execute(SQL.format(t=t), (HalfVector(v),)).fetchall()])
        ms.append((time.perf_counter() - t0) * 1000)
    c.execute("RESET calipers.recall")
    return out, np.array(ms)


def scan(c, t, qs):
    c.execute("SET enable_indexscan = off")
    c.execute("SET enable_bitmapscan = off")
    cur = c.cursor(binary=True)
    out = [[r[0] for r in cur.execute(SQL.format(t=t), (HalfVector(v),)).fetchall()] for v in qs]
    c.execute("RESET enable_indexscan")
    c.execute("RESET enable_bitmapscan")
    return out


def main():
    ds = Dataset(DS)
    qs = ds.queries[:NQ]
    setup()
    try:
        c = connect()
        truth = {}
        for s in SHARES:
            gone = ", ".join(str(i) for i in range(s // 5))
            for side in "ab":
                t = f"m{s}{side}"
                build_s = load(c, ds, t)
                c.execute(f"DELETE FROM {t} WHERE id % 20 IN ({gone})")
                t0 = time.perf_counter()
                c.execute(f"VACUUM {t}")
                vac_s = time.perf_counter() - t0
                c.execute(f"INSERT INTO {t} (id, embedding) VALUES (%s, %s)", (ROWS, HalfVector(ds.base[ROWS])))
                fold_s = ""
                if side == "b":
                    t0 = time.perf_counter()
                    c.execute("SELECT calipers_fold(%s::regclass)", (f"{t}_ix",))
                    fold_s = f"{time.perf_counter() - t0:.1f}"
                live = c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                m = masks_of(t)
                fold, cache = c.execute("SELECT fold, cache_file FROM calipers_index_info(%s::regclass::oid)", (f"{t}_ix",)).fetchone()
                exact, _ = answers(c, t, 1, qs)
                truth[t] = exact
                sc = scan(c, t, qs[:20])
                log("masks", DS, step="setup", table=t, build=LABEL, rows=ROWS, share=s, live=live, build_s=f"{build_s:.1f}",
                    vacuum_s=f"{vac_s:.2f}", fold_s=fold_s, fold=fold, cache_file=Path(cache or "").name, masks=len(m), mask_bytes=sum(f.stat().st_size for f in m),
                    exact_vs_scan_differ=sum(a != b for a, b in zip(exact[:20], sc)))
            same = sum(a != b for a, b in zip(truth[f"m{s}a"], truth[f"m{s}b"]))
            log("masks", DS, step="check", share=s, build=LABEL, exact_differ_a_b=same, nq=NQ)
        for r in range(ROUNDS):
            for s in SHARES:
                order = "ab" if r % 2 == 0 else "ba"
                for side in order:
                    t = f"m{s}{side}"
                    for setting in SETTINGS:
                        found, ms = answers(c, t, setting, qs)
                        rec = float(np.mean([len(set(f) & set(g)) / 10 for f, g in zip(found, truth[t])]))
                        log("masks", DS, step="search", table=t, side="mask" if side == "a" else "whole", share=s, round=r + 1,
                            setting=setting, build=LABEL, nq=NQ, median_ms=f"{np.median(ms):.3f}", p95_ms=f"{np.percentile(ms, 95):.3f}",
                            mean_ms=f"{ms.mean():.3f}", recall=f"{rec:.4f}")
        c.close()
    finally:
        teardown()


if __name__ == "__main__":
    main()
