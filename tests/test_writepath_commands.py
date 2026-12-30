"""bench.writepath's commands against a fake server (bitbm25 write-path plan, Task 5, fix round 1):
COPY timed without generating its documents, the policy list checked before any reading, the
concurrent writers' equal shares under a time cap, the disk command's scratch high-water read on the
processes that merge, W0's outcome workload, and every record carrying its settings read back and
summarizing into rows. No server: FakeConn answers each statement the commands send."""

import contextlib
import re
import threading
import time
import types

import pytest

from bench import summary, tuples, writepath, writes


class Server:
    """State shared by a fake server's connections."""

    def __init__(self, binary="w0", data_dir="/nonexistent", flush_every=None, scratch=None, reuse="off"):
        self.binary, self.data_dir, self.flush_every, self.reuse = binary, data_dir, flush_every, reuse
        self.reloptions, self.rows, self.bytes, self.flushes, self.events = {}, 0, 0, 0, []
        self.scratch = scratch or {}  # application name prefix -> measure_scratch_peak() value
        self.meter = {"live": 0, "peak": 0, "columns": ("live", "peak")}  # measure_scratch_server's segment
        self.lock = threading.Lock()


class FakeConn:
    def __init__(self, server: Server, name: str):
        self.s, self.name, self.row, self.rowcount = server, name, (0,), 0
        self.description = [types.SimpleNamespace(name="x")]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    @contextlib.contextmanager
    def transaction(self):
        yield

    def cursor(self):
        return self

    @contextlib.contextmanager
    def copy(self, sql):
        s = self.s

        class Cp:
            def write_row(self, row):
                with s.lock:
                    s.events.append(("copy_row", row[0]))
                    s.rows += 1

        yield Cp()

    def execute(self, sql, params=None, prepare=None):
        s, self.row, self.rowcount = self.s, (0,), 0
        self.description = [types.SimpleNamespace(name="x")]
        with s.lock:
            s.events.append(("sql", self.name, sql.split()[0]))
            if sql.startswith("CREATE INDEX") and " WITH (" in sql:
                body = sql[sql.index(" WITH (") + 7:-1]
                s.reloptions = {k.strip(): v.strip().strip("'") for k, _, v in (o.partition("=") for o in writepath.split_options(body))}
            if sql.startswith(("INSERT", "UPDATE")):
                n = len(params[0]) if params and isinstance(params[0], list) else 1
                s.rows += n
                s.bytes += sum(len(x) for x in params[1]) if params and len(params) > 1 and isinstance(params[1], list) else 100
                self.rowcount = 1
                if s.flush_every and s.rows % s.flush_every == 0:
                    s.flushes += 1
            if "pg_backend_pid" in sql:
                self.row = (abs(hash(self.name)) % 100_000,)
            elif "backend_flushes" in sql:
                self.row = (s.flushes,)
            elif "index_info" in sql:
                self.row = ({"pending": {"rows": s.rows, "bytes": s.bytes, "max_mutable_segment_size": int(s.reloptions.get("max_mutable_segment_size", 4 << 20))},
                             "fields": [{"analyzer": "standard-form"}], "segments": {"count": 3, "excluded": 0}},)
            elif "FROM pg_settings WHERE name LIKE" in sql:
                self.rows = [("bitbm25.enable_pending_reuse", s.reuse)]
            elif "reloptions" in sql:
                self.row = ([f"{k}={v}" for k, v in s.reloptions.items()],)
            elif "maintenance_work_mem" in sql:
                self.row = (1 << 30,)
            elif "measure_scratch_server" in sql:
                m = s.meter
                m["peak"] = m["live"] if params[0] else max(m["peak"], m.get("grows", 0))  # a read after the write phase: what it held at most
                self.description = [types.SimpleNamespace(name=c) for c in m["columns"]]
                self.row = (m["live"], m["peak"])[:len(m["columns"])]
            elif "measure_scratch_peak" in sql:
                self.row = (next((v for k, v in s.scratch.items() if self.name.startswith(k)), 0),)
            elif "SHOW data_directory" in sql:
                self.row = (s.data_dir,)
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return getattr(self, "rows", [self.row])


def ctx_for(monkeypatch, server: Server, command: str, *extra) -> writepath.Ctx:
    import fakereader

    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: FakeConn(server, name))
    monkeypatch.setattr(writepath.Ctx, "reader_connector", lambda self: fakereader.connect)  # the readers are processes: no shared fake
    return writepath.Ctx(writepath.parse([command, "--dsn", "fake", "--out", "/dev/null", "--smoke", "--binary", server.binary, *extra]))


def test_copy_documents_generated_before_the_timer(monkeypatch):
    """Important 12: COPY's documents are generated before its timer starts."""
    srv = Server()
    ctx = ctx_for(monkeypatch, srv, "copy")
    from bench import corpus

    real = corpus.synthetic
    clock = iter(range(10_000_000))
    monkeypatch.setattr(corpus, "synthetic", lambda n, seed: (srv.events.append(("gen",)), real(n, seed=seed))[1])
    monkeypatch.setattr(time, "perf_counter", lambda: (srv.events.append(("clock",)), float(next(clock)))[1])
    rec = writepath.cmd_copy(ctx)
    ev = srv.events
    first = next(i for i, e in enumerate(ev) if e[0] == "copy_row" and e[1] >= ctx.p["base_rows"])
    start = max(i for i, e in enumerate(ev[:first]) if e == ("clock",))
    assert not [e for e in ev[start:] if e == ("gen",)]  # nothing generated inside the timed COPY
    assert rec["copy_rows_s"] > 0 and dict(ctx.settings)["max_mutable_segment_size"] == str(4 << 20)  # main() puts it in the record


def test_policy_checks_the_list_before_reading(monkeypatch):
    """Minor b: the policy list's target (>= 0.9 T bytes under 16,384 rows) is asserted before any
    reader reads; a list that misses it reads nothing and is invalid."""
    srv = Server()
    ctx = ctx_for(monkeypatch, srv, "policy")
    reads = []
    monkeypatch.setattr(writepath._Readers, "run", lambda self: reads.append(self) or [{"k": 0, "first_us": 1.0, "p50_us": 1.0, "qps": 10.0, "lat_us": [1.0]}])
    monkeypatch.setattr(writepath.writepath_rows, "policy_rows", lambda threshold, seed: ["x" * 10] * 20)  # 200 bytes: far under 0.9 T
    rec = writepath.cmd_policy(ctx)
    assert rec["list_invalid"].startswith("the list reached") and rec["invalid"] == rec["list_invalid"]
    assert not reads and rec["single_row"] == [] and rec["static"]["warm"] is None
    got = summary.observe([{"command": "policy", "binary": "w0", **rec}], tuples.ROW["policy_static"])["policy_static:warm"]
    assert got.invalid.startswith("the list missed its target")


def test_concurrent_writers_equal_share(monkeypatch):
    """Important 11: each concurrent writer commits the same share of rows; one cut by the time cap
    marks the run incomplete."""
    from bench import footprint

    srv = Server()
    monkeypatch.setattr(writes, "_connect_as", lambda dsn, name, tuple_: FakeConn(srv, name))
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1000, 3000))

    class Q(list):
        put = list.append

    q = Q()
    writepath._concurrent_writer("fake", None, [], 0, 200, 60.0, ["a b"] * 10, q)
    assert q[0] == (0, 1000, 3000, 200, None)
    q.clear()
    writepath._concurrent_writer("fake", None, [], 1, 10**9, 0.05, ["a b"] * 10, q)
    _, _, _, done, err = q[0]
    assert err is None and 0 < done < 10**9  # stopped by the cap


def test_disk_scratch_on_the_merging_processes(monkeypatch, tmp_path):
    """Important 5: the scratch high-water is read on the processes that merge: each manual VACUUM's
    own connection right after it, and the writers after their commits; autovacuum is off for the
    table. W0's VACUUMs run one at a time, so their high-water is the server's; head with
    merge_on_insert merges in concurrent writers, and the record says it isn't server-wide."""
    srv = Server("w0m", str(tmp_path), scratch={"disk-vacuum": 7000, "writer": 0})
    srv.meter["grows"] = 7000
    ctx = ctx_for(monkeypatch, srv, "disk")
    ctx.p.update(seconds=0.3, vacuum_every_s=0.1, cancelled=1, cycles=1)
    monkeypatch.setattr(writes, "mappings", lambda c, have, t: {"slots": 1, "mapped_bytes": 4096, "unlinked": 0})
    rec = writepath.cmd_disk(ctx)
    assert rec["scratch_peak"] == 7000 and rec["scratch_server_wide"] is True and len(rec["scratch_by"]["vacuums"]) >= 2
    assert set(rec["scratch_by"]["vacuums"]) == {7000}  # the per-process cross-check, each read on its VACUUM's connection
    sql = [e for e in srv.events if e[0] == "sql" and e[1] == "disk-vacuum"]
    assert [x[2] for x in sql[:2]] == ["VACUUM", "SELECT"]  # the peak read right after its VACUUM, on its connection
    assert rec["mapped_after_last_vacuum"]["mapped_bytes"] == 4096  # W0m runs the pooled cycle too (both sides of the row)
    head = Server("head-m@T7", str(tmp_path), scratch={"writer": 9000, "disk-vacuum": 100})
    hctx = ctx_for(monkeypatch, head, "disk", "--tuple", "on,on,on,4")
    hctx.p.update(seconds=0.3, vacuum_every_s=0.1, cancelled=1, cycles=1)
    hrec = writepath.cmd_disk(hctx)
    assert hrec["scratch_peak"] == 9000 and hrec["scratch_server_wide"] is False  # a binary without the server-wide meter
    obs = summary.observe([{"command": "disk", "binary": "head-m@T7", **hrec}], tuples.ROW["outside_peak"])["outside_peak"]
    assert obs.invalid.startswith("per-process high-water")


@pytest.mark.parametrize("binary,tuple_", [("w0m", "off,on,off,4"), ("head-m@T11", "on,on,on,4")])
def test_disk_reads_the_server_wide_meter(monkeypatch, tmp_path, binary, tuple_):
    """Both measure binaries have measure_scratch_server(reset) -> (live, peak) (I8; W0m since review M4): the disk
    record's peak is the server's, reset on a meter session before any writer starts and read after every writer
    and VACUUM stopped, so head's concurrent inserter merges are counted together and outside_peak is valid on both
    sides; the per-process high-waters stay as a cross-check."""
    srv = Server(binary, str(tmp_path), scratch={"writer": 300, "disk-vacuum": 200})
    srv.meter["grows"] = 12_345
    ctx = ctx_for(monkeypatch, srv, "disk", "--tuple", tuple_)
    ctx.p.update(seconds=0.3, vacuum_every_s=0.1, cancelled=1, cycles=1)
    monkeypatch.setattr(writes, "mappings", lambda c, have, t: {"slots": 1, "mapped_bytes": 4096, "unlinked": 0})
    rec = writepath.cmd_disk(ctx)
    assert rec["scratch_peak"] == 12_345 and rec["scratch_server_wide"] is True and rec["scratch_live_after"] == 0
    assert rec["scratch_by"]["vacuums"] and "measure_scratch_server" in rec["scratch_scope"]
    ev = [(i, e[1], e[2]) for i, e in enumerate(srv.events) if e[0] == "sql"]
    meter = [i for i, who, _ in ev if who == "disk-meter"]
    work = [i for i, who, verb in ev if who.startswith(("writer", "disk-vacuum")) and verb in ("INSERT", "VACUUM")]
    assert len(meter) == 2 and meter[0] < min(work) and meter[1] > max(work)  # reset before the write phase, read after it
    obs = summary.observe([{"command": "disk", "binary": binary, **rec, "fs_peak_cache": 5}], tuples.ROW["outside_peak"])["outside_peak"]
    assert obs.valid and obs.value == 12_345 + 5


def test_scratch_server_signature_is_checked():
    """measure_scratch_server's result is (live, peak): another shape is refused, not read by position."""
    srv = Server("w0m")
    assert writepath.scratch_server(FakeConn(srv, "m"), True) == {"live": 0, "peak": 0}
    srv.meter["columns"] = ("peak",)
    with pytest.raises(ValueError, match="live, peak"):
        writepath.scratch_server(FakeConn(srv, "m"), False)


def test_outcomes_on_w0_reads_flushing_statements(monkeypatch):
    """R28's outcome baseline is W0's flushing statements: on W0 the same schedule runs and each
    statement's backend_flushes() delta is kept; summarize reads their p99 and max."""
    srv = Server("w0", flush_every=7)
    ctx = ctx_for(monkeypatch, srv, "outcomes", "--tuple", "off,off,off,4")
    rec = writepath.cmd_outcomes(ctx)
    assert rec["flushing"] > 0 and rec["reached"] is None
    r = {"command": "outcomes", "binary": "w0", **rec}
    got = summary.observe([r], tuples.ROW["outcome_p99"])
    flushing = [x["ms"] for v in rec["statements"].values() for x in v if x["flushes"]]
    assert got["outcome_p99:merges"].value == pytest.approx(summary._pct(flushing, 99)) and got["outcome_p99:interrupted"].valid
    with pytest.raises(SystemExit):
        writepath.cmd_outcomes(ctx_for(monkeypatch, Server("head@T7"), "outcomes", "--tuple", "on,on,on,4"))


def test_single_row_records_settings(monkeypatch):
    """Every writepath run records its settings read back (the evidence matches on them): a
    single-row run reads back its no-flush threshold and its analyzer's options."""
    srv = Server("head@T7", reuse="on")
    ctx = ctx_for(monkeypatch, srv, "insert", "--tuple", "on,on,off,4")
    from bench import analyzers

    run = writepath.single_row(ctx, "insert", analyzers.BY_NAME["standard"], 5, 5, threshold=writepath.NO_FLUSH, allow_flush=False)
    st = dict(run["settings"])
    assert st["max_mutable_segment_size"] == str(tuples.NO_FLUSH) and st["pending_analyzed"] == "true" and "optionless" not in st
    assert tuples.settings_of(tuples.Tuple(True, True, False, 4.0), threshold=tuples.ROW["single_row_standard"].threshold) <= set(run["settings"])
    rec = {"command": "insert", "binary": "head@T7", "runs": [run]}
    assert summary.observe([rec], tuples.ROW["single_row_standard"])["single_row_standard:insert:standard"].settings == frozenset(run["settings"])
    assert re.search("max_mutable_segment_size", str(srv.reloptions))


def test_neighbour_records_summarize(monkeypatch):
    """N8: cmd_neighbours' nested record reshapes into one side's records per neighbour
    (summary.neighbour_records), each sub-record a command record observe reads, so a neighbour's
    policy, static, copy and vacuum rows aren't missing. The four commands are stubbed with their
    records' shapes; each reads back its own settings."""
    srv = Server(binary="head@T7", reuse="on")

    def stub(cmd):
        def run(ctx):
            ctx.settings = [["bitbm25.enable_pending_reuse", "on"], ["max_mutable_segment_size", str(ctx.threshold())]]
            return {"policy": {"threshold": ctx.threshold(), "list_invalid": None, "invalid": None, "static": {c: {"p50_us": 9.0} for c in ("warm", "fresh")},
                               "single_row": [{"op": op, "p50_us": 5.0, "p99_us": 8.0} for op in ("insert", "update", "upsert")]},
                    "static": {"warm": {"p50_us": 7.0, "qps": 100.0, "first_us": 30.0}, "fresh": {"p50_us": 8.0, "qps": 90.0, "first_us": 40.0}, "flushes": 0,
                               "invalid": None},
                    "copy": {"copy_rows_s": 1000.0, "segments_after_copy": 3, "clear_s": 1.0, "invalid": None},
                    "vacuum": {"summary": {k: {"s": [1.0], "wait_p50_ms": 0.1, "wait_p99_ms": 0.2} for k in ("vacuum", "cic", "reindex")}}}[cmd]
        return run

    for cmd in ("policy", "static", "copy", "vacuum"):
        monkeypatch.setitem(writepath.HANDLERS, cmd, stub(cmd))
    ctx = ctx_for(monkeypatch, srv, "neighbours", "--tuple", "on,on,off,4")
    rec = {"command": "neighbours", "binary": "head@T7", "smoke": True, "settings": None, **writepath.cmd_neighbours(ctx)}
    sides = summary.neighbour_records(rec)
    assert len(sides) == len(rec["neighbours"]) > 1
    for (name, options), records in sides.items():
        assert [r["command"] for r in records] == ["policy", "static", "copy", "vacuum"] and all(r["binary"] == "head@T7" for r in records)
        assert all(r["options"] == options for r in records)
        for row in ("static_p50", "policy_static", "copy_rows_s", "vacuum_s"):
            got = summary.observe(records, tuples.ROW[row])
            assert all(o.valid for o in got.values()), (name, options, row, got)
    with pytest.raises(ValueError, match="a neighbours record"):
        summary.neighbour_records({"command": "static"})


# ---- writepath.sh's sides and arguments (WRITEPATH_DRY prints them without a server) ----

import os
import subprocess

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "gates", "gate-wp", "writepath.sh")


def _sh(*argv, expect=0):
    r = subprocess.run(["sh", SCRIPT, *argv], capture_output=True, text=True, env={**os.environ, "WRITEPATH_DRY": "1"})
    assert r.returncode == expect, (argv, r.stdout, r.stderr)
    return r.stdout.strip()


def test_script_argument_construction_for_every_side():
    """Finding 14: the full argument construction for t9, W0 (side base) and head. t9 runs as binary
    t9 with the tuple as given; base runs it as off,r,off,t; head names its gate and build."""
    t9 = _sh("insert", "n", "t9", "--tuple", "on,on,off,4", "--case", "tail", "--smoke")
    assert " t9 " in t9 and "--binary t9 --tuple on,on,off,4 --case tail --smoke" in t9 and t9.startswith("/Volumes/ExternalData/exp/gate-wp/pg-t9 ")
    base = _sh("insert", "n", "base", "--tuple", "on,on,off,4")
    assert "--binary w0 --tuple off,on,off,4" in base and base.startswith("/Volumes/ExternalData/exp/gate-wp/pg-base ")
    assert "--tuple off,on,off,4 --schedule on,on,off,4 " in base and "--schedule" not in t9  # W0 runs the head's workload (Codex I3)
    head = _sh("insert", "n", "head", "--gate", "T11", "--tuple", "on,on,off,4")
    assert "--binary head@T11 --tuple on,on,off,4" in head and "/pg-head " in head and "--schedule" not in head
    measure = _sh("insert", "n", "head", "--gate", "T11", "--build", "measure")
    assert "--binary head-m@T11" in measure and "/pg-head-m " in measure
    assert "--binary t9" in _sh("release_paths", "n", "t9", "--gate", "T11", "--tuple", "off,off,off,4")  # --gate is ignored on t9


def test_script_refuses_t9_measure_and_unknown_sides():
    _sh("insert", "n", "t9", "--build", "measure", expect=2)
    _sh("insert", "n", "t8", expect=2)
    _sh("nonsense", "n", "t9", expect=2)


def test_script_data_directory_is_outside_spotlight():
    """Task 10 U9: Spotlight indexes the external drive, and its importers (mds, mds_stores, corespotlightd) ran at up to
    190% CPU on the drive's fresh data directories during timed runs (u9-machine.tsv); a folder named *.noindex is never
    indexed, so each run's cluster lives in one and the four performance cores are left to the run."""
    line = _sh("insert", "n", "t9", "--tuple", "off,off,off,4")
    assert line.endswith(" data=/Volumes/ExternalData/exp/gate-wp/data-writepath-n.noindex"), line


def test_records_and_server_logs_are_outside_spotlight():
    """Task 10 U9: Spotlight imported each run's JSON record and server log under gate-wp/logs (corespotlightd at 290% CPU
    a minute after a run, while the next one was timed); the records live in logs.noindex, which the scripts and the
    judge all name (gate-wp/logs is left as a link to it for older paths)."""
    from bench import pertask

    assert "--out /Volumes/ExternalData/exp/gate-wp/logs.noindex/writepath-insert-n.json " in _sh("insert", "n", "t9")
    assert pertask.LOGS == "/Volumes/ExternalData/exp/gate-wp/logs.noindex"
    for script, line in (("pertask.sh", "\nLOGS=${PERTASK_LOGS:-$G/logs.noindex} "), ("writes.sh", "\nLOGS=$G/logs.noindex\n")):
        text = open(os.path.join(os.path.dirname(SCRIPT), script)).read()
        assert line in text, script


def test_release_paths_run_without_autovacuum():
    """Task 10 U9: each release-path repetition creates and drops a table, so with autovacuum on at a 1 s naptime a worker
    vacuumed or analyzed a catalog about every second of a timed run. An analyze holds a snapshot: when one was open across
    a bulk delete's DELETE, the timed VACUUM couldn't remove the deleted rows and excluded none (8 of 1,480 repetitions,
    on both sides, always 0 of 10). No release path times or needs autovacuum (their tables have it off), so their server
    runs without it; copy, which times autovacuum's clearing, keeps it."""
    assert " autovacuum=off " in _sh("release_paths", "n", "t9", "--case", "bulk_delete_warm")
    assert " autovacuum=on " in _sh("copy", "n", "t9")


def test_release_paths_run_without_checkpoints():
    """Task 10 U9: a fresh cluster creates every WAL segment it writes into, and in flush_small the flush that crossed into a
    new one took 17-20 ms against 5.3 (eight ordinals, the same in all ten runs) and up to 2 s when the drive was slow; made
    and recycled before the run (releasepaths.make_wal), they went (u9x-fswal: p99 8-9.5 ms in quiet runs, against 17).
    Recycling needs the WAL kept (min_wal_size 2GB), and a bulk delete's two WAL checkpoints a run raised its slow VACUUMs
    from 24% to 37% while they ran: a release-path server runs no checkpoint but its last."""
    assert " checkpoints=off " in _sh("release_paths", "n", "t9", "--case", "flush_small")
    assert " checkpoints=on " in _sh("copy", "n", "t9")
    assert "min_wal_size = 2GB\\nmax_wal_size = 32GB\\ncheckpoint_timeout = 1h" in open(SCRIPT).read()


def test_script_pressure_case_has_its_own_buffers():
    text = open(SCRIPT).read()
    assert '[ "$CASE" = pressure ] && SB=16MB' in text and "shared_buffers = $SB" in text


def test_static_keeps_every_query_for_its_p99(monkeypatch):
    """Finding 15: `static` exported p50, QPS and the first query only; the per-task release check's
    p99 needs the queries themselves (8 readers x 1,000 at the gate's sizes)."""
    srv = Server("t9")
    ctx = ctx_for(monkeypatch, srv, "static", "--tuple", "off,off,off,4")
    rec = writepath.cmd_static(ctx)
    for side in ("warm", "fresh"):
        assert len(rec[side]["samples_us"]) == ctx.p["readers"] * ctx.p["queries"] and all(x >= 0 for x in rec[side]["samples_us"])
    full = writepath.params("static", False)
    assert full["readers"] * full["queries"] >= 1000  # R28's p99 minimum, 10 / (1 - 0.99)


def test_static_times_240_thousand_queries_a_reader():
    """Task 10 U9: with reader processes a query takes about 116 us, so 1,000 a reader timed 0.15 s and 10,000 (1.2 s) read
    A/A warm p50 0.023 and p99 0.057 (u9x-staticp10k). At 60,000 (about 8 s a side, 21 s a run) the runs the rest of the
    machine left alone read warm p50 114.6-116.7 us; the three whose others used 0.73-1.57 cores read 2.5-6.8% high
    (u9x-staticp60k), and pertask.sh now runs those again. Campaign t10-final-8 then read warm p50 0.012 and p99 0.015 but
    fresh p50 0.036: one-second stretches 10-20% slow moved all eight readers together, and an 8 s phase holds too few of
    them to average out (starting the fresh readers' processes earlier didn't change it: u9x-staticlazy, 0.026). 240,000
    a reader (about 32 s a phase, 75 s a run) averages four times as many."""
    assert writepath.params("static", False)["queries"] == 240_000


def test_static_readers_closed_before_their_run_exit_without_reading():
    """A list found invalid closes its warm readers before their timed run: each leaves at once, cleanly, and reads
    nothing more (the first version left them waiting for a word, then killed each after 10 s)."""
    import fakereader

    readers = writepath._Readers(fakereader.connect, "SELECT %s", ["q"], 3, "warm")
    readers.warm()
    t0 = time.monotonic()
    readers.close()
    assert time.monotonic() - t0 < 5 and [p.exitcode for p in readers.procs] == [0, 0, 0]


def test_a_reader_that_dies_unheard_is_an_error_not_a_hang():
    import fakereader

    out = []

    def start():
        try:
            writepath._Readers(fakereader.dying, "SELECT %s", ["q"], 1, "warm")
        except Exception as e:  # noqa: BLE001
            out.append(e)

    th = threading.Thread(target=start, daemon=True)
    th.start()
    th.join(timeout=30)
    assert not th.is_alive() and out and isinstance(out[0], (EOFError, RuntimeError))


def test_static_readers_run_in_their_own_processes():
    """Task 10 U9: static's eight readers were threads of one Python process, and a profile of the client in the timed phase
    (u9prof-static-q10k) found them waiting for the GIL in about 70% of their samples and for the server in about 15%: the
    query latency the run reported was the client's queue for the interpreter, and it moved 3-5% from run to run with
    every server. Each reader is now a process of its own (its own interpreter and connection), warmed on request
    and timed together on `go`."""
    import fakereader

    qs = [f"q{i}" for i in range(50)]
    readers = writepath._Readers(fakereader.connect, "SELECT %s", qs, 3, "warm")
    try:
        readers.warm()
        readers.warm()
        out = readers.run()
    finally:
        readers.close()
    pids = {r["pid"] for r in out}
    assert len(pids) == 3 and os.getpid() not in pids
    assert sorted(r["k"] for r in out) == [0, 1, 2] and all(len(r["lat_us"]) == 50 and r["warm_queries"] == 2 for r in out)


def test_commands_registered_in_python_and_the_script():
    """I36, I43, I16: the four commands are in writepath.py's COMMANDS and HANDLERS and in writepath.sh's COMMANDS and usage lines."""
    new = {"extending_readers", "reader_release", "cold_race", "release_paths"}
    assert new <= set(writepath.COMMANDS) and new <= set(writepath.HANDLERS)
    text = open(SCRIPT).read()
    commands = next(line for line in text.splitlines() if line.startswith("COMMANDS=")).split('"')[1].split()
    assert set(commands) == set(writepath.COMMANDS)
    usage = " ".join(line for line in text.splitlines() if line.startswith("#")).split()
    assert all(c in usage for c in new)
    for c in new:
        _sh(c, "n", "t9", "--tuple", "off,off,off,4")  # accepted by the script, release build, side t9
        assert f" {c} --dsn" in _sh(c, "n", "t9", "--tuple", "off,off,off,4")
    for c in sorted(new):
        _sh(c, "n", "t9", "--build", "measure", expect=2)  # side t9 is a release build only
