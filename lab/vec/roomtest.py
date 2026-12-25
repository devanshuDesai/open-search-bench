"""Whether pg_calipers's automatic rebuild starts only when the disk has room for all it writes.

A REINDEX of a calipers index writes a second cache beside the first and, while it reads the table,
a temporary file of every row (the spool: 2 bytes a dimension for halfvec). Up to pg_calipers
5b2f6e7 the rebuild worker checked for room for the cache only. This script makes three cases in
which the disk has room for the cache but not for the spool, and records what the worker does:

- shared: PGDATA on a tmpfs. A ballast file leaves 1.25 caches and 0.4 spools free.
- temp: PGDATA on the system disk. temp_tablespaces names a tablespace on a tmpfs half the
  spool's size.
- limit: temp_file_limit is half the spool's size.

While the worker tries, a side session inserts a small row every 20 ms, and a thread samples
the free bytes. Then the script gives the room back (it removes the ballast, enlarges the tmpfs,
or resets the limit) and waits for the worker's next try (1 minute after a failed one), which
must rebuild the index.

Each case uses its own cluster on 127.0.0.1:28945 (only), run by vecbench, of the Postgres tree
ROOM_PG (a copy of pg-sb with one pg_calipers.so installed). Rows go to log.tsv as test=room.

Usage, as root (it mounts tmpfs):
  ROOM_PG=/root/vecbench/pg-room-new ROOM_LABEL="pg_calipers library <md5>" \
      .venv/bin/python -I lab/vec/roomtest.py [shared] [temp] [limit]
"""
import os, re, shutil, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np
import psycopg

from common import log
import ops

PGROOT = Path(os.environ.get("ROOM_PG", "/root/vecbench/pg-room-new")).resolve()
BIN = PGROOT / "18.7" / "bin"
LABEL = os.environ.get("ROOM_LABEL", "")
PORT = 28945
TOP = Path("/root/vecbench/room")
D, FIRST, MORE = 768, 10_000, 35_000
T, IDX = "room", "room_ix"


def pg(*args, check=True):
    return ops.pg(*args, check=check, bin=BIN)


def sh(*args, check=True):
    r = subprocess.run(list(map(str, args)), capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def connect(autocommit=True):
    return psycopg.connect(f"host=127.0.0.1 port={PORT} dbname=postgres user=bench connect_timeout=10", autocommit=autocommit)


def free(path):
    s = os.statvfs(path)
    return s.f_bavail * s.f_frsize


def mount_tmpfs(path, mb):
    path.mkdir(parents=True, exist_ok=True)
    sh("mount", "-t", "tmpfs", "-o", f"size={mb}m,mode=0700", "tmpfs", path)
    ops.own(path)


def unmount(path):
    if os.path.ismount(path):
        sh("umount", path, check=False)


def conf(extra=""):
    return (f"listen_addresses = '127.0.0.1'\nunix_socket_directories = ''\nport = {PORT}\nshared_buffers = 128MB\n"
            "maintenance_work_mem = 256MB\nmax_connections = 20\njit = off\nwal_level = replica\nmax_wal_size = 64MB\n"
            "min_wal_size = 32MB\nmax_worker_processes = 16\nshared_preload_libraries = 'pg_calipers'\n"
            "calipers.reindex_growth = 0\nlog_line_prefix = '%m [%p] %b '\n" + extra)


class Cluster:
    def __init__(self, data, log):
        self.data = data
        self.log = log  # (on the system disk: a server log on a full disk loses its lines)

    def init(self):
        pg("initdb", "-D", self.data, "-U", "bench", "--no-sync", "--data-checksums")
        with open(self.data / "postgresql.conf", "a") as f:
            f.write(conf())
        self.start()
        with connect() as c:
            c.execute("CREATE EXTENSION vector")
            c.execute("CREATE EXTENSION pg_calipers")

    def start(self):
        pg("pg_ctl", "-D", self.data, "-l", self.log, "-w", "-t", "300", "start")

    def stop(self, mode="fast"):
        if self.data.exists():
            pg("pg_ctl", "-D", self.data, "-m", mode, "-w", "-t", "120", "stop", check=False)

    def text(self):
        return self.log.read_text(errors="replace") if self.log.exists() else ""


def wait_folds(c, quiet_s=2.0, limit_s=300):
    t, quiet = time.time(), 0.0
    while quiet < quiet_s and time.time() - t < limit_s:
        busy = c.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'calipers fold'").fetchone()[0]
        quiet = 0.0 if busy else quiet + 0.5
        time.sleep(0.5)


def load(c, rng):
    c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({D}))")
    c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
    vecs = rng.standard_normal((FIRST + MORE, D)).astype(np.float16)
    ops.copy_rows(c, np.arange(FIRST, dtype=np.int32), vecs[:FIRST], table=T, half=True)
    c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding halfvec_l2_ops)")
    for s in range(FIRST, FIRST + MORE, 5_000):
        ops.copy_rows(c, np.arange(s, s + 5_000, dtype=np.int32), vecs[s : s + 5_000], table=T, half=True)
    c.execute("CREATE TABLE side (id serial PRIMARY KEY, t text)")
    wait_folds(c)
    c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
    wait_folds(c)
    c.execute("CHECKPOINT")


def sizes(c, data):
    # (calipers_index_info's cache_file is the file's name only; the file is under pg_calipers/<db>/)
    name = ops.info(c, IDX)["cache_file"]
    files = [p for p in (Path(data) / "pg_calipers").rglob(name) if p.is_file()] if name else []
    cache = sum(p.stat().st_size for p in files)
    if cache == 0:
        sys.exit(f"no cache file {name!r} under {data}/pg_calipers: the room arithmetic needs its size")
    rel = c.execute(f"SELECT pg_relation_size('{IDX}')").fetchone()[0]
    rows = c.execute(f"SELECT count(*) FROM {T}").fetchone()[0]
    return cache, rel, rows


def side_writer(stop, out):
    """Inserts a small row every 20 ms in its own session; counts commits and errors."""
    ok, errors, c = 0, {}, None
    while not stop.is_set():
        try:
            if c is None or c.closed:
                c = connect()
            c.execute("INSERT INTO side (t) VALUES ('x')")
            ok += 1
        except Exception as e:
            msg = re.sub(r"\d+", "N", str(e).strip().splitlines()[0])[:120]
            errors[msg] = errors.get(msg, 0) + 1
            try:
                c.close()
            except Exception:
                pass
            c = None
            time.sleep(0.5)
        time.sleep(0.02)
    out.update(ok=ok, errors=errors)
    if c is not None:
        c.close()


def sampler(path, stop, out):
    low = free(path)
    while not stop.is_set():
        low = min(low, free(path))
        time.sleep(0.05)
    out["low"] = low


def first(text, since, pats, limit_s):
    """Waits for the first of `pats` (name: regex) in the server log past offset `since`."""
    t = time.time()
    while time.time() - t < limit_s:
        tail = text()[since:]
        hits = [(m.start(), name) for name, p in pats.items() for m in [re.search(p, tail)] if m]
        if hits:
            return min(hits)[1], time.time() - t
        time.sleep(0.5)
    return None, time.time() - t


REFUSED = r"calipers: index \"[^\"]+\" holds .*: not rebuilt"
REBUILT = r"rebuilt it with REINDEX CONCURRENTLY"
STOPPED = r"calipers: [^\n]* stopped \("
PANIC = r" PANIC: "


def run(case):
    rng = np.random.default_rng(7)
    shutil.rmtree(TOP, ignore_errors=True)
    TOP.mkdir(parents=True)
    ops.own(TOP)
    disk = TOP / "disk"  # the tmpfs of the case (PGDATA's in shared, the temp tablespace's in temp)
    if case == "shared":
        mount_tmpfs(disk, 640)
        data = disk / "data"
        watch = disk
    else:
        data = TOP / "data"
        watch = data.parent
    node = Cluster(data, TOP / f"server-{case}.log")
    node.init()
    stop, wout, sout, threads = threading.Event(), {}, {}, []
    try:
        with connect() as c:
            load(c, rng)
            cache, rel, rows = sizes(c, data)
            spool = rows * D * 2
            need_old = cache + cache // 4
            need_new = need_old + spool + spool // 16
            stage = ""
            if case == "shared":
                target = need_old + int(0.4 * spool) + (2 << 20)
                ballast = free(disk) - target
                if ballast <= 0:
                    sys.exit(f"tmpfs too small: {free(disk) >> 20} MB free, need {target >> 20} MB")
                with open(disk / "ballast", "wb") as f:
                    left = ballast
                    while left > 0:
                        n = min(left, 8 << 20)
                        f.write(b"\0" * n)
                        left -= n
                stage = f"ballast {ballast >> 20} MB, free {free(disk) >> 20} MB"
            elif case == "temp":
                mount_tmpfs(disk, max(8, (spool // 2) >> 20))
                (disk / "ts").mkdir()
                ops.own(disk / "ts")
                c.execute(f"CREATE TABLESPACE roomtmp LOCATION '{disk / 'ts'}'")
                c.execute("ALTER SYSTEM SET temp_tablespaces = 'roomtmp'")
                watch = disk
                stage = f"temp tmpfs {free(disk) >> 20} MB free"
            elif case == "limit":
                c.execute(f"ALTER SYSTEM SET temp_file_limit = '{(spool // 2) >> 10}kB'")
                stage = f"temp_file_limit {(spool // 2) >> 20} MB"
            c.execute("SELECT pg_reload_conf()")
            print(f"[{case}] {rows} rows, cache {cache >> 20} MB, index pages {rel >> 20} MB, spool {spool >> 20} MB; "
                  f"old need {need_old >> 20} MB, new need {need_new >> 20} MB; {stage}", flush=True)
            free0 = free(watch)
            threads += [threading.Thread(target=side_writer, args=(stop, wout)), threading.Thread(target=sampler, args=(watch, stop, sout))]
            for th in threads:
                th.start()
            since = len(node.text())
            c.execute("ALTER SYSTEM SET calipers.reindex_growth = 2")
            c.execute("SELECT pg_reload_conf()")
            time.sleep(1)
            extra = rng.standard_normal((500, D)).astype(np.float16)
            ops.copy_rows(c, np.arange(FIRST + MORE, FIRST + MORE + 500, dtype=np.int32), extra, table=T, half=True)
            c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
            outcome, secs = first(node.text, since, {"refused": REFUSED, "rebuilt": REBUILT, "stopped": STOPPED, "panic": PANIC}, 120)
            print(f"[{case}] first try: {outcome} after {secs:.1f} s", flush=True)
            # give the room back
            if case == "shared":
                (disk / "ballast").unlink()
            elif case == "temp":
                sh("mount", "-o", f"remount,size={(spool * 3) >> 20}m", disk)
            elif case == "limit":
                c2 = connect()
                c2.execute("ALTER SYSTEM RESET temp_file_limit")
                c2.execute("SELECT pg_reload_conf()")
                c2.close()
            since2 = len(node.text())
            if outcome == "rebuilt":
                after, secs2 = "rebuilt", 0.0
            else:
                after, secs2 = first(node.text, since2, {"rebuilt": REBUILT, "refused": REFUSED, "stopped": STOPPED, "panic": PANIC}, 200)
            print(f"[{case}] after room given back: {after} after {secs2:.1f} s", flush=True)
            time.sleep(1)
    finally:
        stop.set()
        for th in threads:
            th.join(timeout=10)
        text = node.text()
        node.stop()
        unmount(disk)
    lines = text.splitlines()
    reason = next((m.group(1) for l in lines for m in [re.search(r"holds .*?, but (.*): not rebuilt", l)] if m), "")
    stopped = next((l.split("stopped (", 1)[1].rstrip(")")[:160] for l in lines if "stopped (" in l), "")
    enospc = sum("No space left on device" in l for l in lines)
    panic = sum(" PANIC: " in l for l in lines)
    crashed = sum("terminated by signal" in l or "was terminated" in l for l in lines)
    errs = "; ".join(f"{k} x{v}" for k, v in sorted(wout.get("errors", {}).items()))
    print(f"[{case}] reason: {reason or '-'}; REINDEX stopped: {stopped or '-'}; ENOSPC lines {enospc}; PANIC {panic}; "
          f"side inserts {wout.get('ok')} ok, errors: {errs or 'none'}; least free {sout.get('low', 0) >> 20} MB of {free0 >> 20} MB", flush=True)
    log("room", "random-45k-768", engine="calipers", build=LABEL, case=case, rows=rows, cache_mb=cache >> 20, index_mb=rel >> 20,
        spool_mb=spool >> 20, need_old_mb=need_old >> 20, need_new_mb=need_new >> 20, free_mb=free0 >> 20,
        least_free_mb=sout.get("low", 0) >> 20, first_try=outcome or "none", first_s=f"{secs:.1f}", reason=reason, reindex_error=stopped,
        enospc_lines=enospc, panics=panic, crashes=crashed, side_ok=wout.get("ok", 0), side_errors=sum(wout.get("errors", {}).values()),
        side_error_kinds=errs, after_room=after or "none", after_s=f"{secs2:.1f}")
    return outcome, after


def main():
    if os.geteuid() != 0:
        sys.exit("run as root (mounts tmpfs)")
    if not (BIN / "postgres").exists():
        sys.exit(f"no Postgres at {BIN}")
    global LABEL
    lib = Path(sh(BIN / "pg_config", "--pkglibdir").stdout.strip()) / "pg_calipers.so"
    md5 = sh("md5sum", lib).stdout[:8]
    LABEL = LABEL or f"pg_calipers library {md5}"
    print(f"{PGROOT}: {LABEL} ({lib})", flush=True)
    cases = sys.argv[1:] or ["shared", "temp", "limit"]
    for case in cases:
        run(case)
    shutil.rmtree(TOP, ignore_errors=True)


if __name__ == "__main__":
    main()
