"""Damage below the file system: bytes of an index changed on the block device, the file's times,
size and inode as they were. What do searches return, and when is the damage found?

  as root (the test attaches a loop device and mounts it):
  VECBENCH_PG=~/vecbench/pg-sb python -I lab/vec/below.py

An ext4 image (BELOW_IMG_MB) on a loop device is mounted at /root/vecbench/below-mnt. One cluster
(data directory on the ordinary disk, port 28961, loopback only) keeps `calipers.cache_dir` and a
tablespace there. Tables of BELOW_ROWS rows of Cohere 100k (768 d, cosine), each with one index:
  p5  calipers, format 5 (its cache file on the loop device)
  p4  calipers, format 4 (`codes_in_pages = true`; its cache file there too)
  h   HNSW, in the tablespace on the loop device (its pages there; Postgres 18 has data checksums
      on by default, and the test reads `data_checksums`)

To damage an index: find the file (a calipers index's cache file, as `calipers_check_cache` names it,
or the HNSW index's relation file), its extents (`filefrag`), and invert DAMAGE_KB in the middle of
the file through /dev/loopN, then fsync the device. Before and after, `stat` the file: the test
checks that its times, size and inode did not change. The server and every search see the damage
only once the file's pages leave the page cache:
  live      (calipers) the server runs; every client disconnects, so no backend maps the file; the
            page cache is dropped (/proc/sys/vm/drop_caches). A process that still maps the file
            keeps its pages; the test lists them.
  restart   the server stops, the file system is unmounted and mounted again, the server starts.

Checks, each against a sequential scan in the same snapshot (top 10 by distance):
  exact     NQ dataset queries and NROW rows' own vectors (a row is its own nearest, so a damaged
            code of the row can lose it), at `calipers.recall = 1` or, for HNSW, `hnsw.ef_search` =
            EF; a query that raises an error counts as an error, not as a difference; a search
            whose plan does not use the index (a format 5 index is left out of plans while its
            cache is made again) counts as "not by index"
  verify    `calipers_verify(index)` (calipers only), then the same searches again

One log.tsv row per index and step (`below`).
"""
import os, re, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-sb")).expanduser().resolve() / "18.7" / "bin"
IMG = Path("/root/vecbench/below.img")
MNT = Path("/root/vecbench/below-mnt")
DIR = Path("/root/vecbench/below-pg")
PORT = 28961
IMG_MB = int(os.environ.get("BELOW_IMG_MB", "900"))
ROWS = int(os.environ.get("BELOW_ROWS", "50000"))
DAMAGE_KB = int(os.environ.get("BELOW_DAMAGE_KB", "1024"))
NQ, NROW, EF = 20, 200, 400
AS = ["runuser", "-u", "vecbench", "--"]
ds = Dataset("cohere-100k")
loop = None


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def sh(*args, check=True, user=False):
    r = subprocess.run((AS if user else []) + [str(a) for a in args], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed ({r.returncode}): {r.stdout[-1500:]}{r.stderr[-1500:]}")
    return r


def pg(*args, check=True):
    return sh(BIN / args[0], *args[1:], check=check, user=True)


def chown(p):
    import pwd
    o = pwd.getpwnam("vecbench")
    os.chown(p, o.pw_uid, o.pw_gid)


def mount():
    MNT.mkdir(exist_ok=True)
    sh("mount", loop, MNT)


def umount():
    sh("umount", MNT, check=False)


def cleanup():
    if (DIR / "postmaster.pid").exists():
        pg("pg_ctl", "-D", DIR, "-m", "immediate", "-w", "stop", check=False)
    if MNT.exists() and os.path.ismount(MNT):
        umount()
    for l in sh("losetup", "-j", IMG, check=False).stdout.splitlines():
        sh("losetup", "-d", l.split(":")[0], check=False)
    for p in (DIR,):
        if p.exists():
            subprocess.run(["rm", "-rf", "--", str(p)], check=True)
    if IMG.exists():
        IMG.unlink()


def connect(register=True):
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True, prepare_threshold=None)
    if register:
        register_vector(c)
    return c


def vec(v):
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


def start():
    pg("pg_ctl", "-D", DIR, "-l", DIR / "log", "-w", "start")


def stop():
    pg("pg_ctl", "-D", DIR, "-m", "fast", "-w", "stop", check=False)


def setup():
    global loop
    cleanup()
    sh("truncate", "-s", f"{IMG_MB}M", IMG)
    sh("mkfs.ext4", "-q", "-F", IMG)
    loop = sh("losetup", "-f", "--show", IMG).stdout.strip()
    mount()
    for d in (MNT / "cache", MNT / "ts"):
        d.mkdir()
        chown(d)
    DIR.mkdir(mode=0o700)
    chown(DIR)
    pg("initdb", "-D", DIR, "-U", "bench")
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 256MB\n"
                f"shared_preload_libraries = 'pg_calipers'\ncalipers.cache_dir = '{MNT / 'cache'}'\njit = off\n"
                "max_parallel_workers_per_gather = 0\nmax_wal_size = 2GB\n")
    start()
    with connect(register=False) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        c.execute(f"CREATE TABLESPACE below LOCATION '{MNT / 'ts'}'")
        c.execute(f"CREATE TABLE p5 (id int PRIMARY KEY, embedding vector({ds.d}))")
        with c.cursor().copy("COPY p5 (id, embedding) FROM STDIN") as cp:
            for i in range(ROWS):
                cp.write_row((i, vec(ds.base[i])))
        c.execute("CREATE TABLE p4 AS SELECT * FROM p5")
        c.execute("CREATE TABLE h AS SELECT * FROM p5")
        for t in ("p4", "h"):
            c.execute(f"ALTER TABLE {t} ADD PRIMARY KEY (id)")
        c.execute("VACUUM ANALYZE")
        c.execute("SET maintenance_work_mem = '1GB'")
        c.execute("CREATE INDEX p5_ix ON p5 USING calipers (embedding vector_cosine_ops)")
        c.execute("CREATE INDEX p4_ix ON p4 USING calipers (embedding vector_cosine_ops) WITH (codes_in_pages = true)")
        c.execute("CREATE INDEX h_ix ON h USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64) TABLESPACE below")
        sums = c.execute("SHOW data_checksums").fetchone()[0]
    say(f"set up: {ROWS} rows a table, loop {loop}, data_checksums {sums}")
    return sums


def queries():
    rng = np.random.default_rng(7)
    rows = rng.choice(ROWS, NROW, replace=False)
    return [ds.queries[i] for i in range(NQ)] + [ds.base[int(i)] for i in rows]


def check(t):
    """(searches that differ from a sequential scan, searches that raised an error, first error,
    searches whose plan did not use the index)"""
    bad, errs, first, seq = 0, 0, "", 0
    with connect() as c:
        c.execute("SET calipers.recall = 1")
        c.execute(f"SET hnsw.ef_search = {EF}")
        c.execute("SET enable_bitmapscan = off")
        for q in queries():
            v = vec(q)
            sql = f"SELECT embedding <=> %s::vector FROM {t} ORDER BY embedding <=> %s::vector LIMIT 10"
            try:
                c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                c.execute("SET LOCAL enable_seqscan = off")
                c.execute("SET LOCAL enable_indexscan = on")
                plan = "\n".join(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql, (v, v)).fetchall())
                seq += f"{t}_ix" not in plan
                got = [r[0] for r in c.execute(sql, (v, v)).fetchall()]
                c.execute("SET LOCAL enable_seqscan = on")
                c.execute("SET LOCAL enable_indexscan = off")
                want = [r[0] for r in c.execute(sql, (v, v)).fetchall()]
                c.execute("COMMIT")
                if len(got) != len(want) or any(abs(a - b) > 1e-6 for a, b in zip(got, want)):
                    bad += 1
            except psycopg.Error as e:
                errs += 1
                first = first or str(e).splitlines()[0][:200]
                c.execute("ROLLBACK")
    return bad, errs, first, seq


def index_file(t):
    """The file of an index's bytes on the loop device: a calipers index's cache file, HNSW's relation file."""
    with connect() as c:
        if t == "h":
            rel = c.execute("SELECT pg_relation_filepath(%s)", (f"{t}_ix",)).fetchone()[0]
            return (DIR / rel).resolve()
        rows = c.execute("SELECT cache_file, bytes, sound FROM calipers_check_cache(%s::regclass)", (f"{t}_ix",)).fetchall()
    if len(rows) != 1 or not rows[0][2]:
        raise RuntimeError(f"{t}_ix: calipers_check_cache gave {rows}")
    p = Path(rows[0][0])
    if not p.is_absolute():  # a bare name: the file is under cache_dir/<system id>/<database oid>/
        found = [f for f in (MNT / "cache").rglob(p.name) if f.is_file()]
        if len(found) != 1:
            raise RuntimeError(f"{t}_ix: {len(found)} files named {p.name} under {MNT / 'cache'}")
        p = found[0]
    p = p.resolve()
    if MNT not in p.parents or p.stat().st_size != rows[0][1]:
        raise RuntimeError(f"{t}_ix: cache file {p} is not on the loop device or its size differs")
    return p


def meta(p):
    s = p.stat()
    return (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def damage(p):
    """Inverts DAMAGE_KB in the middle of file p through the loop device. Returns (offset, length)."""
    sh("sync")  # the file's bytes on the device, so they can be compared with the file's
    out = sh("filefrag", "-v", "-b4096", p).stdout
    ext = [tuple(int(x) for x in m) for m in re.findall(r"^\s*\d+:\s+(\d+)\.\.\s*(\d+):\s+(\d+)\.\.\s*(\d+):", out, re.M)]
    size = p.stat().st_size
    want = (size // 2) // 4096
    for lo, hi, plo, _ in ext:
        if lo <= want <= hi:
            n = min(DAMAGE_KB // 4, hi - want + 1, max(1, (size // 4096) - want - 1))
            dev_off, file_off = (plo + want - lo) * 4096, want * 4096
            break
    else:
        raise RuntimeError(f"no extent holds block {want} of {p}")
    length = n * 4096
    with open(p, "rb") as f:
        f.seek(file_off)
        before = f.read(length)
    fd = os.open(loop, os.O_RDWR)
    try:
        on_dev = os.pread(fd, length, dev_off)
        if on_dev != before:
            raise RuntimeError("the device's bytes at the extent differ from the file's: the extent map is wrong")
        os.pwrite(fd, bytes(b ^ 0xFF for b in before), dev_off)
        os.fsync(fd)
    finally:
        os.close(fd)
    return file_off, length


def mappers(p):
    """Processes that map file p."""
    out = []
    for m in Path("/proc").glob("[0-9]*/maps"):
        try:
            if str(p) in m.read_text():
                out.append(m.parent.name)
        except OSError:
            pass
    return out


def evict():
    sh("sync")
    Path("/proc/sys/vm/drop_caches").write_text("1\n")


def row(t, case, step, res, **kw):
    bad, errs, first, seq = res
    say(f"  {t} {case} {step}: {bad} of {NQ + NROW} differ, {errs} errors, {seq} not by index"
        f"{(' (' + first + ')') if first else ''} {kw or ''}")
    log("below", f"cohere-100k/{ROWS // 1000}k", engine="hnsw" if t == "h" else "calipers", index=t, case=case, step=step,
        queries=NQ + NROW, differ=bad, errors=errs, not_by_index=seq, first_error=first or "-", **kw)


def recover(t, case, step, limit=240, **kw):
    """Searches until all are by the index and none differ or raise an error, for up to `limit` seconds."""
    t0 = time.time()
    while True:
        res = check(t)
        if (not res[0] and not res[1] and not res[3]) or time.time() - t0 > limit:
            break
        time.sleep(2)
    row(t, case, step, res, waited_s=round(time.time() - t0), **kw)


def live(t):
    """Damage under a running server (calipers): visible once no backend maps the file and the page cache is dropped."""
    p = index_file(t)
    m0 = meta(p)
    with open(p, "rb") as f:
        f.seek(p.stat().st_size // 2 // 4096 * 4096)
        orig = f.read(4096)
    off, length = damage(p)
    for _ in range(50):  # backends of closed connections exit a moment later
        held = mappers(p)
        if not held:
            break
        time.sleep(0.1)
    evict()
    with open(p, "rb") as f:
        f.seek(off)
        now = f.read(4096)
    seen = now != orig
    same = meta(p) == m0
    say(f"  {t} live: damaged {length >> 10} KiB at {off >> 20} MiB of {p.name} ({p.stat().st_size >> 20} MiB); "
        f"visible through the file {seen}; metadata unchanged {same}; mapped by {held or 'none'}")
    row(t, "live", "after damage", check(t), visible=seen, metadata_same=same, mapped_by=len(held))
    t0 = time.time()
    with connect() as c:
        ver = c.execute(f"SELECT string_agg(replace(\"check\", ' ', '_') || ':' || coalesce(ok::text, 'null'), ';') FROM calipers_verify('{t}_ix'::regclass, 100)").fetchone()[0]
    say(f"  {t} calipers_verify: {ver} ({time.time() - t0:.1f} s)")
    # the next search maps the file again, finds it damaged and removes it; a worker makes it again
    recover(t, "live", "after calipers_verify", verify=ver)


def restart(t):
    """Damage while the server is stopped; the file system mounted again (so no page cache), the server started."""
    p = index_file(t)
    m0 = meta(p)
    stop()
    off, length = damage(p)
    umount()
    mount()
    same = meta(p) == m0
    start()
    say(f"  {t} restart: damaged {length >> 10} KiB at {off >> 20} MiB of {p.name}; metadata unchanged {same}")
    row(t, "restart", "first searches", check(t), metadata_same=same)
    if t != "h":
        recover(t, "restart", "recovered")


def main():
    if os.geteuid() != 0:
        sys.exit("run as root: the test attaches a loop device")
    if subprocess.run(["pgrep", "-f", "bin/postgres"], capture_output=True).returncode == 0:
        sys.exit("a Postgres server runs: stop it first")
    try:
        sums = setup()
        for t in ("p5", "p4", "h"):
            row(t, "none", "before damage", check(t), data_checksums=sums)
        for t in ("p5", "p4"):
            live(t)
        for t in ("p5", "p4", "h"):
            restart(t)
        text = (DIR / "log").read_text(errors="replace")
        crashes = [l for l in text.splitlines() if re.search(r"terminated by signal|PANIC", l)]
        say(f"server log: {len(crashes)} crash lines; damage reports: "
            f"{len([l for l in text.splitlines() if re.search(r'damaged|invalid page|checksum', l, re.I)])}")
        log("below_server", f"cohere-100k/{ROWS // 1000}k", crash_lines=len(crashes),
            checksum_lines=len([l for l in text.splitlines() if re.search(r"invalid page|checksum verification failed", l)]))
    finally:
        stop()
        umount()
        if loop:
            sh("losetup", "-d", loop, check=False)


if __name__ == "__main__":
    main()
