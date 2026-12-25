"""Stage d: a managed Postgres that cannot load pg_calipers, and one machine of ours that copies its table by logical replication and serves
the searches. Run it on the load generator:  stage_d.py

  copy     the table goes to RDS; the subscription copies it; the index is built on the copy
  lag      D_WRITES_S changed rows a second on RDS for D_LAG_S seconds, searches on the copy; a mark is committed on RDS twice a second,
           and the lag is the time until the copy shows it (both times from this machine's clock)
  off      the copy stops for D_OFF_MINUTES under the same writes: what the slot keeps, whether it survives, how long the copy needs
  same     writes stop; every row of both sides is compared; index searches on the copy against sequential scans

RDS's address and password are in /lab/rds-host and /lab/rds-password (aws.sh push d puts them there).
"""
import json, os, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np

import lab
from lab import CFG, DATA, HERE, LAB, LOCAL, Host, Results, connect, say

R = Results("d")
DS, ROWS, RATE = CFG["D_DATASET"], int(CFG["D_ROWS"]), float(CFG["D_WRITES_S"])
SUBH = Host("sub")
if LOCAL:
    PUB, SUB = os.environ["D_PUB"], os.environ["D_SUB"]
else:
    PUB = f"host={(LAB / 'rds-host').read_text().strip()} port=5432 user=lab password={(LAB / 'rds-password').read_text().strip()} dbname=postgres sslmode=require connect_timeout=5"
    SUB = SUBH.dsn()
ROW = "docs (id bigint PRIMARY KEY, ver bigint NOT NULL, embedding halfvec({dim}) NOT NULL)"


def sub(up):
    if LOCAL:
        subprocess.run(os.environ["D_SUB_START" if up else "D_SUB_STOP"], shell=True, check=True, stdout=subprocess.DEVNULL)
    else:
        SUBH.node("serve", "main", "full") if up else SUBH.node("unserve")


def one(dsn, sql, args=None):
    with connect(dsn) as c:
        r = c.execute(sql, args).fetchone()
        return r[0] if len(r) == 1 else r


class Writer(threading.Thread):
    """Changes RATE rows a second on the primary, five a transaction: 35% inserts, 30% deletes, 35% new vectors."""
    def __init__(self, base):
        super().__init__(daemon=True)
        self.base, self.halt, self.n, self.error = base, threading.Event(), 0, None

    def run(self):
        try:
            with connect(PUB) as c:
                top, rng, t0 = one(PUB, "SELECT max(id) FROM docs"), np.random.default_rng(), time.time()
                while not self.halt.is_set():
                    if (ahead := t0 + self.n / RATE - time.time()) > 0:
                        time.sleep(ahead)
                    with c.transaction():
                        for u in rng.random(5):
                            i, v = int(rng.integers(top + 1)), lab.halfvec(self.base[rng.integers(len(self.base))]) if not 0.35 <= u < 0.65 else None
                            if u < 0.35:
                                top += 1
                                c.execute("INSERT INTO docs VALUES (%s, 0, %s::halfvec)", (top, v))
                            elif u < 0.65:
                                c.execute("DELETE FROM docs WHERE id = %s", (i,))
                            else:
                                c.execute("UPDATE docs SET ver = ver + 1, embedding = %s::halfvec WHERE id = %s", (v, i))
                    self.n += 5
                self.rate = self.n / (time.time() - t0)
        except Exception as e:
            self.error, self.rate = str(e), 0

    def stop(self):
        self.halt.set()
        self.join()
        if self.error:
            raise RuntimeError("writer: " + self.error)
        return round(self.rate, 1)


def mark():
    """Commits a new mark on the primary; returns its number and the time of the commit."""
    with connect(PUB) as c:
        return c.execute("INSERT INTO marks DEFAULT VALUES RETURNING id").fetchone()[0], time.time()


def seen(m, timeout, c):
    t = time.time()
    while not (c.execute("SELECT max(id) FROM marks").fetchone()[0] or 0) >= m:
        if time.time() - t > timeout:
            return None
        time.sleep(0.002)
    return time.time()


def slot():
    return one(PUB, "SELECT wal_status, round(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) / 1048576.0)::int, active FROM pg_replication_slots WHERE slot_name = 'lab_sub'")


def main():
    m = lab.prep(DS)
    base = np.memmap(DATA / DS / "base.f16", np.float16, "r", shape=(m["rows"], m["dim"]))
    if not LOCAL:
        sub(True)
    if not R.done("copy"):
        with connect(PUB) as c:
            c.execute("CREATE EXTENSION IF NOT EXISTS vector")
            if not LOCAL:
                c.execute("GRANT rds_replication TO lab")
            c.execute("CREATE TABLE IF NOT EXISTS " + ROW.format(dim=m["dim"]))
            c.execute("CREATE TABLE IF NOT EXISTS marks (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, at timestamptz DEFAULT clock_timestamp())")
            if not c.execute("SELECT count(*) FROM docs").fetchone()[0]:
                t = time.time()
                lab.copy_rows(c, "docs", ["id", "ver", "embedding"], ({"id": np.arange(s, min(s + 10_000, ROWS), dtype=np.int64), "ver": np.zeros(min(10_000, ROWS - s), np.int64), "embedding": np.array(base[s:min(s + 10_000, ROWS)])} for s in range(0, ROWS, 10_000)))
                R.emit("load", rows=ROWS, seconds=round(time.time() - t, 1), server=one(PUB, "SELECT version()"), vector=one(PUB, "SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
            if not one(PUB, "SELECT count(*) FROM pg_publication WHERE pubname = 'lab_pub'"):
                c.execute("CREATE PUBLICATION lab_pub FOR TABLE docs, marks")
        with connect(SUB) as c:
            for x in ("vector", "pg_calipers"):
                c.execute(f"CREATE EXTENSION IF NOT EXISTS {x}")
            c.execute("CREATE TABLE IF NOT EXISTS " + ROW.format(dim=m["dim"]))
            c.execute("CREATE TABLE IF NOT EXISTS marks (id bigint PRIMARY KEY, at timestamptz)")
            t = time.time()
            if not c.execute("SELECT count(*) FROM pg_subscription").fetchone()[0]:
                c.execute(f"CREATE SUBSCRIPTION lab_sub CONNECTION '{PUB}' PUBLICATION lab_pub WITH (binary = true, streaming = parallel)")
            while c.execute("SELECT count(*) FROM pg_subscription_rel WHERE srsubstate <> 'r'").fetchone()[0]:
                time.sleep(0.2)
            copy_s, rows = time.time() - t, c.execute("SELECT count(*) FROM docs").fetchone()[0]
            t = time.time()
            c.execute("CREATE INDEX IF NOT EXISTS docs_calipers ON docs USING calipers (embedding halfvec_cosine_ops)")
        R.emit("copy", rows=rows, copy_s=round(copy_s, 1), build_s=round(time.time() - t, 1))

    w = Writer(base)
    w.start()
    if not R.done("lag"):
        seconds, lags = float(CFG["D_LAG_S"]), []
        lg = subprocess.Popen([str(HERE / "loadgen"), "-d", SUB, "-q", str(DATA / DS / "report.f32"), "-D", str(m["dim"]), "-s", "1:10:SELECT id FROM docs ORDER BY embedding <=> $1 LIMIT 10", "-S", "SET calipers.recall = 0.95",
                               "-n", "16" if not LOCAL else "3", "-t", str(int(seconds)), "-w", "0", "-r", CFG["D_SEARCH_S"], "--keep"], stdout=subprocess.PIPE, text=True)
        with connect(SUB) as c:
            end = time.time() + seconds
            while time.time() < end:
                k, t = mark()
                s = seen(k, 60, c)
                lags.append(60.0 if s is None else max(0.0, s - t))
                time.sleep(max(0, t + 0.5 - time.time()))
        R.emit("search", where="sub", **json.loads(lg.communicate()[0].strip().splitlines()[-1]))
        R.emit("lag", marks=len(lags), p50_s=round(float(np.percentile(lags, 50)), 4), p95_s=round(float(np.percentile(lags, 95)), 4), max_s=round(max(lags), 4))
    if not R.done("off"):
        minutes = float(CFG["D_OFF_MINUTES"])
        sub(False)
        t0 = time.time()
        time.sleep(minutes * 60)
        state, kept, _ = slot()
        off = (time.time() - t0) / 60
        t = time.time()
        sub(True)
        back = None
        with connect(SUB) as c:
            while time.time() - t < 3600 and slot()[0] != "lost":
                k, at = mark()
                s = seen(k, 1.0, c)  # (level again: a mark shows within a second)
                if s is not None:
                    back = s - t
                    break
        R.emit("off", off_minutes=round(off, 2), wal_kept_mb=kept, slot=slot()[0], slot_while_off=state, catch_up_s=None if back is None else round(back, 1))
    say(f"writer: {w.stop()} rows a second of {RATE:.0f}")
    with connect(SUB) as c:
        if seen(mark()[0], 1800, c) is None:
            raise SystemExit("the copy does not catch up")
    side = []
    for dsn in (PUB, SUB):
        with connect(dsn) as c, c.cursor().copy("COPY (SELECT id, ver, md5(halfvec_send(embedding)) FROM docs) TO STDOUT") as cp:
            side.append(set(b"".join(bytes(b) for b in cp).splitlines()))
    R.emit("same", rows=len(side[0]), differ=len(side[0] ^ side[1]))
    Q, bad, n = np.fromfile(DATA / DS / "report.f32", np.float32).reshape(-1, m["dim"])[: 100 if not LOCAL else 20], 0, 0
    with connect(SUB) as c:
        for q in Q:
            sql = f"SELECT id, embedding <=> '{lab.halfvec(q)}'::halfvec({m['dim']}) AS d FROM docs ORDER BY d LIMIT 10"
            got = []
            for index in (True, False):
                with c.transaction():
                    for s in ("calipers.recall = 1", f"enable_seqscan = {'off' if index else 'on'}", f"enable_indexscan = {'on' if index else 'off'}", "max_parallel_workers_per_gather = 4"):
                        c.execute("SET LOCAL " + s)
                    plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + sql).fetchall())
                    assert ("docs_calipers" in plan) == index, plan
                    got.append(c.execute(sql).fetchall())
            n += 1
            bad += any(abs(a[1] - b[1]) > 1e-6 for a, b in zip(*got)) or len(got[0]) != len(got[1])
    R.emit("exact", checked=n, wrong=bad)
    say("stage d done")


if __name__ == "__main__":
    main()
