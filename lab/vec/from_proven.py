"""The move from pg_proven to pg_calipers on one server, as pg_calipers' README tells it ("From pg_proven").

usage: from_proven.py BIN DIR [PORT]     BIN holds both libraries; DIR is made and removed; run as a user who may start Postgres
                                         (as root, the server runs as vecbench)
Way 1, no time without an index: both extensions, pg_calipers in a schema of its own, CREATE INDEX CONCURRENTLY beside the old
index under a writer, then the old one goes. Way 2: DROP EXTENSION pg_proven CASCADE, then the new extension and index.
After each step exact searches are compared with a sequential scan, and the plan must name the index it should."""
import os, shutil, subprocess, sys, threading, time
import psycopg

BIN, D, PORT = sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 28994
USER = ["runuser", "-u", "vecbench", "--"] if os.getuid() == 0 else []
N, DIM, fails = 30_000, 256, 0


def run(*a):
    subprocess.run([*USER, *a], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, close_fds=True)


def con():
    return psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True, prepare_threshold=None)


def restart(preload):
    if os.path.exists(f"{D}/postmaster.pid"):
        run(f"{BIN}/pg_ctl", "-D", D, "-m", "fast", "-w", "stop")
    open(f"{D}/postgresql.auto.conf", "a").write(f"shared_preload_libraries = '{preload}'\n")
    run(f"{BIN}/pg_ctl", "-D", D, "-l", f"{D}/log", "-w", "start")


def ok(cond, what):
    global fails
    fails += not cond
    print("PASS" if cond else "FAIL", what, flush=True)


def check(c, tag, index, table="docs", order="embedding <=> (SELECT v FROM qs WHERE i = {q})"):
    """40 exact searches, with and without a filter, against a sequential scan; `index` must be in each plan"""
    bad = named = 0
    for q in range(40):
        for w in ("true", "tenant = 7"):
            sql = f"SELECT array_agg(id) FROM (SELECT id FROM {table} WHERE {w} ORDER BY {order.format(q=q)} LIMIT 20) s"
            c.execute("SET enable_seqscan = off")
            named += index in str(c.execute("EXPLAIN " + sql).fetchall())
            a = c.execute(sql).fetchone()[0]
            c.execute("SET enable_seqscan = on; SET enable_indexscan = off; SET enable_bitmapscan = off")
            b = c.execute(sql).fetchone()[0]
            c.execute("RESET enable_seqscan; RESET enable_indexscan; RESET enable_bitmapscan")
            bad += a != b
    ok(bad == 0 and named == 80, f"{tag}: {bad} of 80 answers differ from the table's; {named} plans use {index}")


def main():
    os.makedirs(D, exist_ok=False)
    if USER:
        shutil.chown(D, "vecbench")
    os.chmod(D, 0o700)
    run(f"{BIN}/initdb", "-D", D, "-U", "bench", "--no-sync")
    open(f"{D}/postgresql.conf", "a").write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = '{D}'\nshared_buffers = 512MB\nmaintenance_work_mem = 512MB\n")
    restart("pg_proven")
    with con() as c:
        c.execute("CREATE EXTENSION vector; CREATE EXTENSION pg_proven")
        c.execute(f"CREATE FUNCTION rv(s int) RETURNS halfvec LANGUAGE sql AS $$ SELECT array_agg(random() - 0.5 + (s % 13) * 0.1 * (j % 3))::halfvec({DIM}) FROM generate_series(1, {DIM}) j $$")
        c.execute(f"CREATE TABLE docs AS SELECT i id, i % 100 tenant, rv(i) embedding FROM generate_series(1, {N}) i; ALTER TABLE docs ADD PRIMARY KEY (id)")
        c.execute("CREATE TABLE qs AS SELECT i, rv(i) v FROM generate_series(0, 39) i")
        c.execute("CREATE INDEX docs_embedding ON docs USING proven (embedding halfvec_cosine_ops, tenant)")
        check(c, "pg_proven alone", "docs_embedding")
        old = c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_proven'").fetchone()[0]

    # Way 1
    restart("pg_proven,pg_calipers")
    with con() as c:
        c.execute("CREATE SCHEMA calipers; CREATE EXTENSION pg_calipers SCHEMA calipers")
        new = c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_calipers'").fetchone()[0]
        print(f"pg_proven {old}, pg_calipers {new}, Postgres {c.info.server_version}", flush=True)
        check(c, "both loaded, the old index", "docs_embedding")
        stop, wrote, errors = threading.Event(), [0], []

        def writer():
            with con() as w:
                i = 1_000_000
                while not stop.is_set():
                    try:
                        w.execute("INSERT INTO docs SELECT %s, %s, rv(%s)", (i, i % 100, i))
                        w.execute("DELETE FROM docs WHERE id = %s", (i - 1_000_000 + 1,))
                        wrote[0] += 2
                    except psycopg.Error as e:
                        errors.append(str(e))
                    i += 1
                    time.sleep(0.002)

        t = threading.Thread(target=writer)
        t.start()
        t0 = time.time()
        c.execute("CREATE INDEX CONCURRENTLY docs_embedding_new ON docs USING calipers (embedding calipers.halfvec_cosine_ops, tenant)")
        took = time.time() - t0
        time.sleep(3)
        stop.set()
        t.join()
        ok(not errors and wrote[0] > 100, f"the new index in {took:.1f} s beside the old one; {wrote[0]} writes meanwhile, {len(errors)} errors {errors[:1]}")
        c.execute("SET proven.hide_indexes = 'docs_embedding'")
        check(c, "the old index hidden, the new one", "docs_embedding_new")
        c.execute("RESET proven.hide_indexes; SET calipers.hide_indexes = 'docs_embedding_new'")
        check(c, "the new index hidden, the old one", "docs_embedding ")
        c.execute("RESET calipers.hide_indexes")
        c.execute("DROP INDEX CONCURRENTLY docs_embedding")
        c.execute("ALTER INDEX docs_embedding_new RENAME TO docs_embedding")
        check(c, "the old index gone", "docs_embedding")
        c.execute("ALTER DATABASE postgres SET proven.recall = 0.95")
        found = c.execute("SELECT coalesce((SELECT datname FROM pg_database WHERE oid = setdatabase), 'all'), setrole::regrole::text, setconfig FROM pg_db_role_setting WHERE setconfig::text LIKE '%proven.%'").fetchall()
        ok(found == [("postgres", "-", ["proven.recall=0.95"])], f"the README's query finds a setting of the old name: {found}")
        c.execute("DROP EXTENSION pg_proven")
        check(c, "pg_proven dropped", "docs_embedding")
        ok(c.execute("SELECT count(*) FROM pg_am WHERE amname = 'proven'").fetchone()[0] == 0, "no access method of the old name is left")
    restart("pg_calipers")
    with con() as c:
        check(c, "pg_calipers alone, after a restart", "docs_embedding")
        c.execute("INSERT INTO docs SELECT i, i % 100, rv(i) FROM generate_series(2000000, 2003000) i; DELETE FROM docs WHERE id % 50 = 3")
        c.execute("VACUUM docs")
        check(c, "after writes and VACUUM", "docs_embedding")
        c.execute("SET proven.recall = 0.95")
        ok(c.execute("SHOW calipers.recall").fetchone()[0] == "1", "SET proven.recall gives no error without pg_proven, and changes nothing")
        c.execute("ALTER DATABASE postgres RESET proven.recall")
        # (an application that names the operators of pg_calipers itself needs the schema in its search_path)
        try:
            c.execute("SELECT 'a'::text, vquery('a', ARRAY['x'], NULL, 0.5)")
            ok(False, "vquery is found without the schema")
        except psycopg.errors.UndefinedFunction:
            ok(True, "vquery needs the schema in the search_path")
        c.execute("DROP EXTENSION pg_calipers CASCADE; DROP SCHEMA calipers")

    # Way 2
    restart("pg_proven")
    with con() as c:
        c.execute("CREATE EXTENSION pg_proven; CREATE INDEX docs_embedding ON docs USING proven (embedding halfvec_cosine_ops, tenant)")
        check(c, "way 2, the old index", "docs_embedding")
        c.execute("DROP EXTENSION pg_proven CASCADE")
    restart("pg_calipers")
    with con() as c:
        c.execute("CREATE EXTENSION pg_calipers")
        t0 = time.time()
        c.execute("CREATE INDEX docs_embedding ON docs USING calipers (embedding halfvec_cosine_ops, tenant)")
        print(f"the new index in {time.time() - t0:.1f} s")
        check(c, "way 2, the new index", "docs_embedding")
    run(f"{BIN}/pg_ctl", "-D", D, "-m", "fast", "-w", "stop")
    log = open(f"{D}/log").read()
    ok("PANIC" not in log and "terminated by signal" not in log, f"no crash in the log; {log.count('ERROR:')} errors, {log.count('WARNING:')} warnings")
    left = [x for x in ("pg_proven", "pg_calipers") if os.path.isdir(f"{D}/{x}")]
    print("folders in the data directory:", {x: sum(len(f) for _, _, f in os.walk(f"{D}/{x}")) for x in left})
    shutil.rmtree(D)
    print("fails:", fails)
    sys.exit(1 if fails else 0)


main()
