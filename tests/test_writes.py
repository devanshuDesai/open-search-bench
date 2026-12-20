"""The write benchmark (bitbm25 execution-and-scale plan, Task D2): its summary from synthetic
latencies, its writers, and its pg_search mode (lead decisions 22 and 25: the translation, the
index, the sampler and the container's sequence), without a server or Docker."""

import contextlib
import json
import math
import time
from typing import ClassVar

import pytest

from bench import writes


def test_writes_summary():
    # 1,000 write transactions of 2 ms, one in a hundred published a flush (8 ms), and one more flush
    # of 40 ms
    inserts = [writes.Insert(t=i * 0.1, ms=2.0, flushed=0, generation=0) for i in range(1000)]
    for k, i in enumerate(range(50, 1000, 100)):
        inserts[i] = writes.Insert(t=i * 0.1, ms=8.0, flushed=1, generation=k + 1)
    inserts.append(writes.Insert(t=35.05, ms=40.0, flushed=1, generation=4))
    # queries: 10 ms through the first 70 s, then 20 ms; the reference run's p99 is 10 ms
    queries = [writes.Query(t=i * 0.05, ms=10.0 if i * 0.05 < 70 else 20.0) for i in range(2000)]
    reference = [10.0] * 2000
    # debt sampled every 10 s: past the threshold from 60 s on
    samples = [writes.Sample(t=10.0 * k, debt=0.05 if k < 6 else 0.3, segments=3 + k, unlisted=0) for k in range(11)]

    s = writes.summarize(inserts, queries, reference, samples, threshold=0.2, window_s=10.0)

    assert s["insert_p50_ms"] == 2.0
    assert s["insert_p99_ms"] == pytest.approx(8.0)
    assert s["insert_p99_at_flush_ms"] == pytest.approx(36.8)  # [8] * 10 + [40], linear interpolation
    assert s["flushes"] == 11  # the flushes the transactions published, each counted by its own
    assert s["inserts_at_flush"] == 11 and s["flusher_max_ms"] == 40.0 and s["flusher_p50_ms"] == 8.0
    assert s["query_p50_ms"] == 10.0
    assert s["query_p99_ms"] == 20.0
    assert s["reference_query_p99_ms"] == 10.0
    assert s["query_p99_degradation"] == pytest.approx(1.0)
    assert s["debt_max"] == 0.3
    assert s["dead_percent_threshold"] == 0.2
    assert s["segments_max"] == 13 and s["debt_unlisted_max"] == 0
    # 10 s windows: the queries degrade from 70 s; a window's debt is the most of the samples at
    # its ends, past the threshold from the window ending at 60 s
    w = s["windows"]
    assert [x["t"] for x in w] == [10.0 * k for k in range(10)]
    assert [x["query_p99_degradation"] for x in w] == [pytest.approx(v) for v in [0.0] * 7 + [1.0] * 3]
    assert [x["debt"] for x in w] == [0.05] * 5 + [0.3] * 5
    # spec §9's two triggers for D3
    assert s["calls_for_d3"] == {"flush_spike": True, "degraded_under_debt": True}


def test_writes_summary_triggers_need_both_halves():
    inserts = [writes.Insert(t=i * 0.1, ms=2.0, flushed=i % 100 == 0, generation=i // 100) for i in range(1000)]
    queries = [writes.Query(t=i * 0.05, ms=20.0 if i * 0.05 < 50 else 10.0) for i in range(2000)]
    samples = [writes.Sample(t=10.0 * k, debt=0.05 if k < 6 else 0.3, segments=3, unlisted=0) for k in range(11)]
    s = writes.summarize(inserts, queries, [10.0] * 2000, samples, threshold=0.2, window_s=10.0)
    # flushes cost nothing more, and the degraded windows had no debt
    assert s["calls_for_d3"] == {"flush_spike": False, "degraded_under_debt": False}


def test_writes_summary_without_flushes_says_so():
    inserts = [writes.Insert(t=i * 0.1, ms=2.0, flushed=False, generation=0) for i in range(100)]
    queries = [writes.Query(t=i * 0.1, ms=10.0) for i in range(100)]
    s = writes.summarize(inserts, queries, [10.0] * 100, [writes.Sample(t=0.0, debt=0.0, segments=1, unlisted=0)], threshold=0.2)
    assert s["flushes"] == 0 and s["insert_p99_at_flush_ms"] is None
    assert s["calls_for_d3"]["flush_spike"] is None  # undecided, not "no"


def test_writes_summary_flags_unlisted_segments():
    s = writes.summarize(
        [writes.Insert(t=0.0, ms=1.0, flushed=True, generation=1)],
        [writes.Query(t=0.0, ms=1.0)],
        [1.0],
        [writes.Sample(t=0.0, debt=0.1, segments=70, unlisted=6)],
        threshold=0.2,
    )
    # index_info lists 64 segments one by one: the debt is over those, and the report says how many weren't
    assert s["debt_unlisted_max"] == 6
    assert not math.isnan(s["debt_max"])


# readings a second: the pending list grows by 100 rows a second and a flush empties it between 2 s
# and 3 s (generation 1 -> 2)
def readings():
    return [writes.Sample(t=float(k), debt=0.0, segments=3 if k < 3 else 4, unlisted=0, generation=1 if k < 3 else 2, pending=p) for k, p in enumerate([100, 200, 300, 20, 120, 220])]


def test_label_inserts_from_the_readings():
    rows = [(0.5, 10.0, 0), (2.5, 600.0, 1), (1.99, 20.0, 0), (3.5, 1.0, 0), (5.5, 1.0, 0)]
    got = writes.label_inserts(rows, readings())
    # at a flush: exactly the transaction that published one, not the one that merely overlapped its
    # second (1.99 s + 20 ms); generation: the first reading at or after the end (the last reading's
    # past the last one)
    assert list(got[:, 2]) == [0, 1, 0, 0, 0]
    assert list(got[:, 3]) == [1, 2, 2, 2, 2]  # (the one ending at 2.01 s: read at 3 s)
    assert list(got[:, 1]) == [10.0, 600.0, 20.0, 1.0, 1.0]


def test_label_inserts_without_readings():
    got = writes.label_inserts([(0.0, 1.0, 1)], [])
    assert got.shape == (1, 4) and got[0, 2] == 1 and math.isnan(got[0, 3])


def test_summary_flush_timeline():
    inserts = writes.label_inserts([(0.5, 10.0, 0), (2.5, 600.0, 1), (1.99, 20.0, 0), (3.5, 1.0, 0)], readings())
    s = writes.summarize(inserts, [writes.Query(t=0.0, ms=1.0), writes.Query(t=1.0, ms=3.0)], [1.0], readings(), threshold=0.2)
    # the timeline places the flush in its sampler second, with the slowest transaction overlapping it
    assert s["flush_timeline"] == [{"t": 2.0, "t_end": 3.0, "pending_before": 300, "pending_after": 20, "generation": 2, "segments": 4, "inserts": 2, "slowest_insert_ms": 600.0}]
    # the at-flush figures are the flusher's alone
    assert s["flusher_p50_ms"] == 600.0 and s["flusher_max_ms"] == 600.0
    assert s["flushes"] == 1 and s["inserts_at_flush"] == 1 and s["insert_p99_at_flush_ms"] == 600.0
    assert s["insert_max_ms"] == 600.0 and s["query_max_ms"] == 3.0


def test_at_flush_is_exact_not_its_sampler_second():
    """(D3 review M11) A transaction that ran in a flush's second without publishing it is not at a
    flush, so the flush-spike trigger reads the flushers' latencies, undiluted."""
    rows = [(2.0 + i * 0.01, 2.0, 0) for i in range(99)] + [(2.5, 50.0, 1)]
    samples = [writes.Sample(t=float(k), debt=0.0, segments=3, unlisted=0, generation=1 + (k >= 3), pending=p) for k, p in enumerate([100, 200, 300, 20])]
    s = writes.summarize(writes.label_inserts(rows, samples), [writes.Query(t=0.0, ms=1.0)], [1.0], samples, threshold=0.2)
    assert s["inserts_at_flush"] == 1 and s["insert_p99_at_flush_ms"] == 50.0
    assert s["calls_for_d3"]["flush_spike"] is True  # 50 ms > 10 x the 2 ms median


def test_writers_run_nothing_but_their_transactions():
    # (D2b: a probe of index_info around every write transaction slowed the writers it measured)
    import contextlib
    import threading
    import time

    stop, seen = threading.Event(), []

    class Conn:
        flushes, inside = 4, False

        def execute(self, sql, params=None):
            seen.append(("in " if self.inside else "out ") + sql.split()[0])
            if sql.startswith("INSERT"):
                self.flushes += 1  # this transaction's insert flushed
            self.row = (self.flushes,)
            return self

        def fetchone(self):
            return self.row

        @contextlib.contextmanager
        def transaction(self):
            self.inside = True
            yield
            self.inside = False
            stop.set()

    cfg = {"writers": 1, "rows": 10, "batch": 2, "churn": 0.5, "seed": 0, "rate": 1000}
    out = writes._write(Conn(), 0, "t", (cfg, ["a b", "c d"]), time.time(), stop)
    # the transaction runs its own statements alone; its flush count is read outside it (D3 review
    # M11: backend_flushes(), one backend-local counter, after the commit and off the timed window)
    assert seen == ["out SELECT", "in INSERT", "in DELETE", "in UPDATE", "out SELECT"]
    assert writes.FLUSHES == "SELECT bitbm25.backend_flushes()"
    assert len(out) == 3 and out[2] == 1  # one transaction: (t, ms, the flushes it published)


def test_pg_search_writers_read_no_flush_count():
    import contextlib
    import threading
    import time

    stop, seen = threading.Event(), []

    class Conn:
        def execute(self, sql, params=None):
            seen.append(sql.split()[0])
            return self

        @contextlib.contextmanager
        def transaction(self):
            yield
            stop.set()

    cfg = {"writers": 1, "rows": 10, "batch": 2, "churn": 0.0, "seed": 0, "rate": 1000, "engine": "pg_search"}
    out = writes._write(Conn(), 0, "t", (cfg, ["a b", "c d"]), time.time(), stop)
    assert seen == ["INSERT"] and len(out) == 3 and math.isnan(out[2])


# ---- --pg-search-docker (lead decisions 22 and 25; D6): the same benchmark on pg_search, beside
# ours in one container ----

QS = writes.queries()
PDB_TOP10 = "SELECT id FROM t WHERE body ||| replace(%s, ' OR ', ' ') ORDER BY pdb.score(id) DESC LIMIT 10"


def test_reader_query_on_each_engine():
    """Ours runs the top 10 as it is; pg_search its exact counterpart as bench.competitors
    translates a query: the OR's words through `|||`, ordered by pdb.score of the key."""
    assert writes.reader_sql("bitbm25", "t", QS) == ("SELECT id FROM t WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10", "")
    assert writes.reader_sql("pg_search", "t", QS) == (PDB_TOP10, "")


def test_a_reader_query_pg_search_cant_express_reads_not_supported():
    """`|||` reads an OR of plain words exactly; anything else reads not supported, never a
    near-equivalent: a text with TINQL syntax in it, or a TINQL query built in SQL."""
    sql, cell = writes.reader_sql("pg_search", "t", ["w1 OR w2", 'w1 OR "w2 w3"'])
    assert sql is None and cell.startswith("not supported: ") and '\'w1 OR "w2 w3"\'' in cell
    sql, cell = writes.reader_sql("pg_search", "t", QS, "SELECT id FROM {t} WHERE body ==> (%s || ' w1^2') ORDER BY bitbm25.score(ctid) DESC LIMIT 10")
    assert sql is None and cell.startswith("not supported: a TINQL query built in SQL")
    assert writes.reader_sql("bitbm25", "t", ['w1 OR "w2 w3"']) == ("SELECT id FROM t WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10", "")


class Recorder:
    """A connection that records what runs on it."""

    def __init__(self, log, rows=(), columns=()):
        import types

        self.log, self._rows = log, list(rows)
        self.description = [types.SimpleNamespace(name=c) for c in columns]

    def execute(self, sql, params=None):
        self.log.append(sql if params is None else (sql, params))
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


def test_pg_search_index_is_the_readme_benchmarks():
    """pg_search's index on the write table is built as the README's benchmark builds it (the
    `paradedb` engine: ParadeDB's benchmarker settings), in place of ours on the copied table."""
    import threading

    from bench.engines import postgres

    readme = []
    e = postgres.ParadeDB()
    e.table, e.index = "writes_docs", "writes_docs_idx"
    local = threading.local()
    local.con = Recorder(readme)
    e.__dict__["_local"] = local
    e.create_index()
    seen = []
    writes._index_pg_search(Recorder(seen), "writes_docs")
    assert seen[0] == "DROP EXTENSION pg_bitbm25 CASCADE"
    assert seen[1:3] == readme
    assert readme[1] == ("CREATE INDEX writes_docs_idx ON writes_docs USING bm25 (id, (body::pdb.unicode_words('pnorms=true'))) "
                         "WITH (key_field='id', target_segment_count=8, partition_by='ctid')")
    assert seen[3:] == ["VACUUM ANALYZE writes_docs"]


def test_pg_search_sample_reads_its_segments():
    """pg_search shows its segments (paradedb.index_info: a row a visible segment, its live and
    deleted documents), not a pending list or a generation: those read None, and so does the merge
    threshold, which it doesn't have. The debt is a segment's largest deleted share, as ours is."""
    seen = []
    rows = [("i", "a", 90, 10), ("i", "b", 50, 0), ("i", "c", 30, 10)]
    con = Recorder(seen, rows, ["index_name", "segno", "num_docs", "num_deleted"])
    sample, threshold = writes._sample(con, "t", 1.5, engine="pg_search")
    assert sample == writes.Sample(t=1.5, debt=0.25, segments=3, unlisted=0, generation=None, pending=None) and threshold is None
    assert seen == [("SELECT * FROM paradedb.index_info(%s::regclass)", ["t_idx"])]
    empty, _ = writes._sample(Recorder([], [], ["segno", "num_docs", "num_deleted"]), "t", 0.0, engine="pg_search")
    assert empty.segments == 0 and empty.debt == 0.0
    with pytest.raises(RuntimeError, match="num_deleted"):
        writes._sample(Recorder([], [("i", "a", 9)], ["index_name", "segno", "num_docs"]), "t", 0.0, engine="pg_search")


def test_summary_without_a_pending_list_reads_not_observed():
    """With no pending list to read (pg_search), flushes and the at-flush figures read None (not
    observed), never 0; without a merge threshold the debt trigger is undecided."""
    samples = [writes.Sample(t=float(k), debt=0.1, segments=5, unlisted=0, generation=None, pending=None) for k in range(5)]
    ins = writes.label_inserts([(0.5, 2.0, math.nan), (2.5, 3.0, math.nan)], samples)
    s = writes.summarize(ins, [writes.Query(t=0.0, ms=1.0)], [1.0], samples, threshold=None)
    assert s["flushes"] is None and s["inserts_at_flush"] is None and s["flush_timeline"] == []
    assert s["insert_p99_at_flush_ms"] is None and s["flusher_p50_ms"] is None and s["flusher_max_ms"] is None
    assert s["calls_for_d3"] == {"flush_spike": None, "degraded_under_debt": None}
    assert s["segments_max"] == 5 and s["debt_max"] == 0.1 and s["insert_p50_ms"] == 2.5


def test_pg_search_docker_checks_docker_before_the_lock(tmp_path, monkeypatch):
    """As bench.wave's competitor flags: Docker and the image (labelled with our commit) are
    checked first; Docker down stops before the lock is taken, naming the user's step."""
    import subprocess

    from bench import competitors

    locked = []

    def down(cmd, input=None):
        locked.append((tmp_path / "l").exists())
        return subprocess.CompletedProcess(cmd, 1, "", "Cannot connect")

    monkeypatch.setattr(competitors, "run_cmd", down)
    with pytest.raises(SystemExit, match="Docker isn't running"):
        writes.main(["--pg-search-docker", "--commit", "ed045fb"], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert locked == [False] and not (tmp_path / "l").exists()
    with pytest.raises(SystemExit, match="--commit"):
        writes.main(["--pg-search-docker"], lock=tmp_path / "l", quiet=tmp_path / "q")
    with pytest.raises(SystemExit, match="--dsn"):
        writes.main(["--pg-search-docker", "--commit", "ed045fb", "--dsn", "postgresql://x"], lock=tmp_path / "l", quiet=tmp_path / "q")
    with pytest.raises(SystemExit, match="--dsn"):
        writes.main([], lock=tmp_path / "l", quiet=tmp_path / "q")


def docker_mode(tmp_path, monkeypatch, fail=None):
    """The mode with its seams faked: Docker's check, the container, the connections, our setup and
    each engine's measurement. Returns what each recorded."""
    from bench import competitors, wave

    log = {"container": [], "sql": [], "setup": [], "measure": [], "shared": []}

    class Container:
        def __init__(self, engine, commit, run):
            assert engine is competitors.ENGINES["pg_search"] and commit == "ed045fb"
            self.image = competitors.image(engine, commit)

        def up(self):
            log["container"].append("up")

        def ready(self):
            log["container"].append("ready")

        def down(self):
            log["container"].append("down")

        def dsn(self, db):
            return f"pg://{db}"

    monkeypatch.setattr(competitors, "check", lambda engines, commit, run: log.setdefault("check", (engines, commit)))
    monkeypatch.setattr(competitors, "Container", Container)
    monkeypatch.setattr(writes, "_connect", lambda dsn, name="writes": contextlib.nullcontext(Recorder(Logged(log["sql"], dsn))))
    monkeypatch.setattr(writes, "setup", lambda dsn, table, rows, seed, index_options="": log["setup"].append((dsn, table, rows, index_options)) or 1.0)

    def measure(dsn, engine, reader, table, built, **kw):
        log["measure"].append((dsn, engine, reader, (tmp_path / "l").exists(), kw["minutes"], kw["writers"], kw["readers"]))
        if fail:
            raise RuntimeError(fail)
        return {"query_qps": 1.0, "engine": engine}

    monkeypatch.setattr(writes, "measure", measure)
    monkeypatch.setattr(wave, "_running", lambda pg, data: True)
    monkeypatch.setattr(wave, "_cmd", lambda *cmd: log["shared"].append(cmd[-1]) or "")
    return log


class Logged(list):
    """A list that tags each entry with the connection's database."""

    def __init__(self, into, dsn):
        super().__init__()
        self.into, self.db = into, dsn.rsplit("/", 1)[-1]

    def append(self, x):
        self.into.append((self.db, x))



def test_pg_search_docker_runs_ours_then_pg_search_in_one_container(tmp_path, monkeypatch):
    """Under the bench lock, the shared server stopped: one container of ParadeDB's image with ours
    built in. `ours` gets our table and index (its settings as given); `theirs` is a TEMPLATE copy
    (the same rows and heap) with pg_search's index in place of ours; the same phases run on each,
    ours first, then pg_search, ours' database dropped between so its leftovers don't load
    pg_search's run. The container goes, the shared server comes back."""
    log = docker_mode(tmp_path, monkeypatch)
    out = tmp_path / "out.json"
    argv = ["--pg-search-docker", "--commit", "ed045fb", "--minutes", "10", "--readers", "8", "--writers", "8", "--rows", "500000",
            "--index-options", ", max_mutable_segment_size = 2097152", "--ours-setting", "bitbm25.enable_pending_reuse=on", "--out", str(out)]
    assert writes.main(argv, lock=tmp_path / "l", quiet=tmp_path / "q") == 0
    assert log["check"] == (["pg_search"], "ed045fb")
    assert log["container"] == ["up", "ready", "down"] and log["shared"] == ["stop", "start"]
    assert not (tmp_path / "l").exists()
    sql = [(db, s) for db, s in log["sql"] if s != "SET statement_timeout = 0"]
    assert sql[:4] == [("bench", "DROP DATABASE IF EXISTS theirs WITH (FORCE)"), ("bench", "DROP DATABASE IF EXISTS ours WITH (FORCE)"),
                       ("bench", "CREATE DATABASE ours TEMPLATE template0"), ("bench", "ALTER DATABASE ours SET bitbm25.enable_pending_reuse = 'on'")]
    assert log["setup"] == [("pg://ours", "writes_docs", 500000, ", max_mutable_segment_size = 2097152")]
    assert sql[4:6] == [("bench", "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'ours' AND pid <> pg_backend_pid()"),
                        ("bench", "CREATE DATABASE theirs TEMPLATE ours")]
    assert [s for db, s in sql if db == "theirs"][:2] == ["DROP EXTENSION pg_bitbm25 CASCADE", "CREATE EXTENSION IF NOT EXISTS pg_search"]
    assert sql[-1] == ("bench", "DROP DATABASE ours WITH (FORCE)")
    ours_reader = "SELECT id FROM writes_docs WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
    theirs_reader = "SELECT id FROM writes_docs WHERE body ||| replace(%s, ' OR ', ' ') ORDER BY pdb.score(id) DESC LIMIT 10"
    assert log["measure"] == [("pg://ours", "bitbm25", (ours_reader, ""), True, 10.0, 8, 8),
                              ("pg://theirs", "pg_search", (theirs_reader, ""), True, 10.0, 8, 8)]
    got = json.loads(out.read_text())
    assert got["image"] == "bench-paradedb-bitbm25:ed045fb-0.26.6-pg18" and got["commit"] == "ed045fb"
    assert got["ours"]["engine"] == "bitbm25" and got["pg_search"]["engine"] == "pg_search"
    assert got["ours"]["reader"] == ours_reader and got["pg_search"]["reader"] == theirs_reader
    assert got["ours"]["database_settings"] == {"bitbm25.enable_pending_reuse": "on"}
    assert got["ours"]["index"] == ("CREATE INDEX writes_docs_idx ON writes_docs USING bitbm25 (body) "
                                    "WITH (tokenizer = 'whitespace', max_mutable_segment_size = 2097152)")
    assert "CREATE INDEX writes_docs_idx ON writes_docs USING bm25" in got["pg_search"]["index"]
    assert "paradedb.index_info" in got["index_state"]["pg_search"] and "not observed" in got["index_state"]["pg_search"]


def test_pg_search_docker_cleans_up_when_a_run_fails(tmp_path, monkeypatch):
    log = docker_mode(tmp_path, monkeypatch, fail="server closed the connection")
    with pytest.raises(RuntimeError, match="server closed"):
        writes.main(["--pg-search-docker", "--commit", "ed045fb"], lock=tmp_path / "l", quiet=tmp_path / "q")
    assert log["container"] == ["up", "ready", "down"] and log["shared"] == ["stop", "start"]
    assert not (tmp_path / "l").exists()
    with pytest.raises(SystemExit, match="NAME=VALUE"):
        writes.main(["--pg-search-docker", "--commit", "ed045fb", "--ours-setting", "work_mem"], lock=tmp_path / "l", quiet=tmp_path / "q")


def test_a_sampler_error_stops_the_phase(monkeypatch):
    """A reading that fails (pg_search's index_info without the columns it reads) stops the phase
    and goes to `_phase`'s errors, never a run whose readings were silently cut short."""
    import threading
    import time

    monkeypatch.setattr(writes, "_connect", lambda dsn, name="writes": contextlib.nullcontext(Recorder([], [], ["index_name", "segno", "num_docs"])))
    stop, errors, out = threading.Event(), [], []
    writes._sampler("pg://x", "t", time.time(), stop, out, "pg_search", errors)
    assert stop.is_set() and out == [] and len(errors) == 1 and "num_deleted" in errors[0]


# ---- the write-path gates' equal-work runs (bitbm25 write-path plan, Task 5) ----

from bench import tuples

OUT = {c: 0 for c in writes.MERGE_COLUMNS}


def txn(w, k, service_ms, *, interval=0.1, late_ms=1.0, flushes=0, merges=None, waits=None, wait_us=None, rows=10):
    scheduled = k * interval
    start = scheduled + late_ms / 1000
    return writes.Txn(writer=w, scheduled=scheduled, start=start, commit=start + service_ms / 1000, rows=rows, flushes=flushes,
                      merges=merges, waits=waits, wait_us=wait_us)


def merged(**kw):
    return {**OUT, "attempts": 1, **kw}


def run_txns():
    """Two writers, ten 10-row transactions each, every 0.1 s: 2 ms each but a flusher (30 ms), a
    merger (40 ms), an attempt with no run (5 ms) and a waiting insert (6 ms, 3 ms of it waiting)."""
    out = []
    for w in (0, 1):
        for k in range(10):
            if (w, k) == (0, 5):
                out.append(txn(w, k, 30.0, flushes=1, merges=dict(OUT), waits=0, wait_us=0))
            elif (w, k) == (1, 7):
                out.append(txn(w, k, 40.0, merges=merged(merges=1), waits=0, wait_us=0))
            elif (w, k) == (1, 3):
                out.append(txn(w, k, 5.0, merges=merged(no_run=1), waits=0, wait_us=0))
            elif (w, k) == (0, 8):
                out.append(txn(w, k, 6.0, merges=dict(OUT), waits=1, wait_us=3000))
            else:
                out.append(txn(w, k, 2.0, merges=dict(OUT), waits=0, wait_us=0))
    return out


PLAN = {"work_rows": 200, "writers": 2, "batch": 10, "rate": 100, "max_seconds": 900}


def test_writes_verdicts():
    txns = run_txns()
    ticks = [writes.Tick(t=float(k), size=s) for k, s in enumerate([8192 * 100, 8192 * 130, 8192 * 120])]
    end = max(x.commit for x in txns)
    v = writes.verdicts(txns, plan=PLAN, end_s=end, query_qps=800.0, reference_qps=1000.0, ticks=ticks)
    assert v["rows"] == 200 and v["incomplete"] is False and v["backlog_rows"] == 0
    assert v["achieved_rows_s"] == pytest.approx(200 / 0.903)
    # service sorted: [2] * 16, 5, 6, 30, 40; p99 at rank 18.81 (linear): 30 + 0.81 * 10
    assert v["g2_p99_ms"] == pytest.approx(38.1)
    assert v["txn10_p50_ms"] == pytest.approx(2.0)
    # lateness = commit - scheduled = service + 1 ms
    assert v["lateness_p99_ms"] == pytest.approx(39.1)
    assert (v["at_flush_p99_ms"], v["at_flush_max_ms"], v["at_flush"]) == (pytest.approx(30.0), pytest.approx(30.0), 1)
    assert (v["at_merge_p99_ms"], v["at_merge_max_ms"], v["at_merge"]) == (pytest.approx(40.0), pytest.approx(40.0), 1)
    assert v["outcomes"]["merges"]["p99_ms"] == pytest.approx(40.0) and v["outcomes"]["no_run"]["p99_ms"] == pytest.approx(5.0)
    assert v["outcomes"]["skipped_busy"] == {"statements": 0, "p99_ms": None, "max_ms": None}
    assert v["attempts"] == 2
    assert (v["waiting_inserts"], v["waiting_wait_ms"]) == (1, pytest.approx(3.0))
    assert v["g1_ratio"] == pytest.approx(1.25)
    assert v["peak_size_abs"] == 8192 * 130
    assert v["flush_merge_share_p99"] == 1.0  # the one transaction at or past p99 merged

    # W0: no backend_merges, release: no measure_waits -> not observed (None), never 0
    w0 = [x._replace(merges=None, waits=None, wait_us=None) for x in txns]
    v0 = writes.verdicts(w0, plan=PLAN, end_s=end, query_qps=800.0, reference_qps=1000.0, ticks=ticks)
    assert v0["at_merge_p99_ms"] is None and v0["outcomes"] is None and v0["attempts"] is None
    assert v0["waiting_inserts"] is None and v0["at_flush_p99_ms"] == pytest.approx(30.0)

    # a run stopped at the hard stop with work uncommitted: incomplete, with its backlog
    cut = [x for x in txns if not (x.writer == 1 and x.scheduled > 0.65)]
    vi = writes.verdicts(cut, plan={**PLAN, "max_seconds": 0.7}, end_s=0.7, query_qps=800.0, reference_qps=1000.0, ticks=ticks)
    assert vi["rows"] == 170 and vi["incomplete"] is True
    assert vi["backlog_rows"] == 10  # writer 1: 8 scheduled by 0.7 s (k = 0..7), 7 committed
    assert vi["achieved_rows_s"] == pytest.approx(170 / 0.7)


class WriterConn:
    """A writer's connection: counts transactions, raises backend_flushes() and measure_waits() as
    told for chosen transactions."""

    def __init__(self, flush_at=(), wait_at=(), stop_after=None, stop=None):
        self.k, self.flushes, self.waits, self.wait_us, self.log = 0, 0, 0, 0, []
        self.flush_at, self.wait_at, self.stop_after, self.stop, self.inside = set(flush_at), set(wait_at), stop_after, stop, False

    def execute(self, sql, params=None):
        self.log.append(("in " if self.inside else "out ") + sql.split()[0] + (" " + re.search(r"bitbm25\.(\w+)", sql).group(1) if "bitbm25." in sql else ""))
        if sql.startswith("INSERT") and self.k in self.flush_at:
            self.flushes += 1
        if sql.startswith("INSERT") and self.k in self.wait_at:
            self.waits, self.wait_us = self.waits + 1, self.wait_us + 2500
        if "backend_flushes" in sql:
            self.row, self.description = (self.flushes,), [types.SimpleNamespace(name="backend_flushes")]
        elif "measure_waits" in sql:
            self.row = (self.waits, self.wait_us, 0, 0)
            self.description = [types.SimpleNamespace(name=n) for n in ("waits", "wait_us", "flushes", "flush_us")]
        return self

    def fetchone(self):
        return self.row

    @contextlib.contextmanager
    def transaction(self):
        self.inside = True
        yield
        self.inside = False
        self.k += 1
        if self.stop_after is not None and self.k >= self.stop_after:
            self.stop.set()


import re
import types


def writer_cfg(**kw):
    return {"writers": 2, "rows": 100, "batch": 10, "churn": 0.0, "seed": 0, "rate": 10_000, "share": 30, "have": tuples.OBSERVERS["w0"], **kw}


def test_equal_work_stop():
    import threading
    import time

    assert writes.shares(960_000, 8, 10) == [120_000] * 8
    assert writes.shares(20_000, 2, 10) == [10_000, 10_000]
    with pytest.raises(ValueError, match="multiple"):
        writes.shares(1005, 2, 10)
    # a writer stops after its share, without being told
    stop = threading.Event()
    out = writes._equal_writer(WriterConn(), 0, "t", (writer_cfg(), ["a b", "c d"]), time.time(), stop)
    assert len(out) == 3 and sum(writes.Txn(*x).rows for x in out) == 30 and not stop.is_set()
    # the hard stop ends it first: fewer rows
    stop = threading.Event()
    out = writes._equal_writer(WriterConn(stop_after=2, stop=stop), 0, "t", (writer_cfg(), ["a b", "c d"]), time.time(), stop)
    assert len(out) == 2
    # readers stop with the writers: the phase ends once every writer has finished, else at the cap
    done = iter([0, 1, 1, 2])
    stop = threading.Event()
    assert writes.wait_writers(lambda: next(done), 2, stop, max_seconds=5, poll_s=0) is True and stop.is_set()
    stop = threading.Event()
    assert writes.wait_writers(lambda: 1, 2, stop, max_seconds=0, poll_s=0) is False and stop.is_set()
    # schedule: transaction k at k * batch / rate, not later for a slow one before it
    t = [writes.Txn(*x) for x in writes._equal_writer(WriterConn(), 0, "t", (writer_cfg(rate=1000), ["a b"]), time.time(), threading.Event())]
    assert [round(x.scheduled, 6) for x in t] == [0.0, 0.01, 0.02]


def test_waiting_inserts():
    import threading
    import time

    c = WriterConn(wait_at={2}, flush_at={1})
    out = [writes.Txn(*x) for x in writes._equal_writer(c, 0, "t", (writer_cfg(have=tuples.OBSERVERS["w0m"], share=40), ["a b"]), time.time(), threading.Event())]
    assert [x.waits for x in out] == [0, 0, 1, 0] and [x.wait_us for x in out] == [0, 0, 2500, 0]
    assert [x.flushes for x in out] == [0, 1, 0, 0]
    # the observers are read after each commit, outside the timed window
    assert all(not s.startswith("in SELECT") for s in c.log)
    v = writes.verdicts(out, plan={**PLAN, "work_rows": 40, "writers": 1}, end_s=max(x.commit for x in out), query_qps=1.0, reference_qps=1.0, ticks=[writes.Tick(0.0, 1)])
    assert v["waiting_inserts"] == 1 and v["waiting_wait_ms"] == pytest.approx(2.5)
    # a release build has no measure_waits: not read, not observed
    c = WriterConn(wait_at={2})
    out = [writes.Txn(*x) for x in writes._equal_writer(c, 0, "t", (writer_cfg(share=40), ["a b"]), time.time(), threading.Event())]
    assert all(x.waits is None for x in out) and not any("measure_waits" in s for s in c.log)


# trace lines as Postgres logs them (log_line_prefix included)
P = "2026-12-16 10:00:00.000 PST [4242] LOG:  "


def swap(g, kind, who, op, before, added=0, removed=0, index=16401, inc=1):
    return f"{P}bitbm25 swap: index={index} incarnation={inc} generation={g} lsn=0/{g:X}00 kind={kind} who={who} op={op} before={before} added={added} removed={removed} manifest_claim_lsn=0/{g:X}00 refused=0"


def maint(op, phase, g, n, kind="vacuum", index=16401, table=16400):
    # head's format (Task 10): the table after the index
    return f"{P}bitbm25 maintenance: index={index} table={table} op={op} kind={kind} phase={phase} generation={g} segments={n}"


def trace():
    return [
        # op 1: two bulk deletes, a flush and a merge in cleanup
        maint(1, "start", 10, 4), maint(1, "bulkdelete-start", 10, 4), swap(11, "exclusions", "vacuum", 1, 4), maint(1, "bulkdelete-end", 11, 4),
        maint(1, "bulkdelete-start", 11, 4), swap(12, "exclusions", "vacuum", 1, 4), maint(1, "bulkdelete-end", 12, 4),
        maint(1, "cleanup-start", 12, 4), swap(13, "flush", "vacuum", 1, 4, added=1), swap(14, "merge", "vacuum", 1, 5, added=1, removed=3),
        maint(1, "cleanup-end", 14, 3), maint(1, "end", 14, 3),
        # inserters between
        swap(15, "flush", "inserter", 0, 3, added=1), swap(16, "flush", "inserter", 0, 4, added=1),
        # op 2: cleanup only (no bulk delete)
        maint(2, "start", 16, 5), maint(2, "cleanup-start", 16, 5), swap(17, "merge", "vacuum", 2, 5, added=1, removed=2), maint(2, "cleanup-end", 17, 4),
        maint(2, "end", 17, 4),
        # op 3: ordinary, one bulk delete
        maint(3, "start", 17, 4), maint(3, "bulkdelete-start", 17, 4), swap(18, "exclusions", "vacuum", 3, 4), maint(3, "bulkdelete-end", 18, 4),
        maint(3, "cleanup-start", 18, 4), maint(3, "cleanup-end", 18, 4), maint(3, "end", 18, 4),
        # op 4: a VACUUM with no swap at all
        maint(4, "start", 18, 4), maint(4, "cleanup-start", 18, 4), maint(4, "cleanup-end", 18, 4), maint(4, "end", 18, 4),
        # op 5: CREATE INDEX CONCURRENTLY's validation pass: its flush counts, it's no VACUUM
        maint(5, "start", 18, 4, kind="validate"), swap(19, "flush", "vacuum", 5, 4, added=1), maint(5, "end", 19, 5, kind="validate"),
        # op 6: a VACUUM that aborted
        maint(6, "start", 19, 5), maint(6, "abort", 19, 5),
    ]


def ticks(over=None):
    over = over or {}
    rows = [(0.0, 10, 4, 0), (1.0, 13, 5, 0), (2.0, 15, 4, 1), (3.0, 17, 4, 2), (4.0, 19, 5, 4)]
    return [writes.Tick(t=t, size=0, generation=g, manifest_segments=over.get(t, s), vacuums=v) for t, g, s, v in rows]


def test_accounting_reads_both_formats():
    """t9 logs no `table=` and no `refused=`; Task 10's head logs both: the accounting is the same."""
    head = trace()
    t9 = [line.replace(" table=16400", "").replace(" refused=0", "") for line in head]
    assert t9 != head
    key = lambda ops: [(o.op, o.kind, o.start_segments, o.added, o.merged_away, o.end_segments, o.bulk_deletes, o.ended) for o in ops]
    assert key(writes.accounting(t9, ticks())) == key(writes.accounting(head, ticks()))


def test_accounting_identity():
    ops = writes.accounting(trace(), ticks())
    got = {o.op: (o.kind, o.start_segments, o.added, o.merged_away, o.end_segments, o.bulk_deletes, o.ended) for o in ops}
    assert got == {1: ("vacuum", 4, 1, 2, 3, 2, "end"), 2: ("vacuum", 5, 0, 1, 4, 0, "end"), 3: ("vacuum", 4, 0, 0, 4, 1, "end"),
                   4: ("vacuum", 4, 0, 0, 4, 0, "end"), 5: ("validate", 4, 1, 0, 5, 0, "end"), 6: ("vacuum", 5, 0, 0, None, 0, "abort")}
    for o in ops:  # C_end = C_start + added by flushes - (inputs removed - outputs added) by merges
        if o.end_segments is not None:
            assert o.end_segments == o.start_segments + o.added - o.merged_away

    def gap(lines, tk=None, match=""):
        with pytest.raises(writes.TraceGap, match="trace_gaps_detected" + (".*" + match if match else "")):
            writes.accounting(lines, tk or ticks())

    t = trace()
    gap([x for x in t if "generation=11 " not in x or "maintenance" in x], match="generation")  # a missing exclusion line
    gap([x for x in t if not ("generation=15 " in x and "swap" in x) and not ("generation=17 " in x and "swap" in x)], match="generation")
    gap([x for x in t if x != maint(1, "start", 10, 4)], match="start")
    gap([x for x in t if x != maint(1, "end", 14, 3)], match="end")
    gap([x for x in t if "op=2 " not in x], match="generation")  # all of one operation's lines (it swapped)
    gap([x for x in t if "op=4 " not in x], match="census")  # a zero-swap VACUUM: no gap, the census fails
    gap(t, ticks({3.0: 5}), match="replay")  # a sample whose count disagrees with the replayed trace
    gap(t + [swap(19, "flush", "inserter", 0, 4, added=1)], match="generation")  # a generation twice
    # P11 (Task 7): a VACUUM swap with no operation identity is accepted where operations aren't traced yet
    t7 = [swap(11, "exclusions", "vacuum", 0, 4), swap(12, "flush", "inserter", 0, 4, added=1)]
    t7k = [writes.Tick(t=0.0, size=0, generation=10, manifest_segments=4, vacuums=0), writes.Tick(t=1.0, size=0, generation=12, manifest_segments=5, vacuums=1)]
    assert writes.accounting(t7, t7k, require_ops=False) == []
    gap(t7, t7k, match="operation")


AV_LOG = """\
2026-12-16 10:00:01.000 PST [123] LOG:  automatic vacuum of table "postgres.public.writes_docs": index scans: 1
\tpages: 0 removed, 120 remain, 120 scanned (100.00% of total), 0 eagerly scanned
\tsystem usage: CPU: user: 0.10 s, system: 0.01 s, elapsed: 1.25 s
2026-12-16 10:00:02.000 PST [124] LOG:  automatic analyze of table "postgres.public.writes_docs"
\tsystem usage: CPU: user: 0.01 s, system: 0.00 s, elapsed: 0.20 s
2026-12-16 10:00:05.000 PST [125] ERROR:  canceling autovacuum task
2026-12-16 10:00:05.000 PST [125] CONTEXT:  while scanning block 3 of relation "public.writes_docs"
\tautomatic vacuum of table "postgres.public.writes_docs"
2026-12-16 10:00:09.000 PST [126] LOG:  automatic aggressive vacuum of table "postgres.public.writes_docs": index scans: 0
\tsystem usage: CPU: user: 0.00 s, system: 0.00 s, elapsed: 0.50 s
2026-12-16 10:00:10.000 PST [127] LOG:  automatic vacuum of table "postgres.public.other": index scans: 1
\tsystem usage: CPU: user: 0.00 s, system: 0.00 s, elapsed: 9.00 s
"""


def test_autovacuum_runs():
    runs = writes.autovacuum_runs(AV_LOG, "writes_docs")
    assert runs == [writes.AutovacuumRun("completed", 1.25, 1), writes.AutovacuumRun("cancelled", None, None), writes.AutovacuumRun("completed", 0.5, 0)]
    s = writes.autovacuum_summary(runs)
    assert s == {"completed": 2, "cancelled": 1, "runs": 3, "total_s": pytest.approx(1.75), "median_s": pytest.approx(0.875)}
    assert writes.autovacuum_summary([]) == {"completed": 0, "cancelled": 0, "runs": 0, "total_s": 0.0, "median_s": None}


def test_standby_validity():
    ok = [writes.Tick(t=float(k), size=0, replay_lag=0.01 * k, replay_lsn=f"0/{k:X}", streaming=True) for k in range(5)]
    assert writes.standby_validity(ok, caught_up=True) is None
    assert writes.standby_validity(ok, caught_up=False) == "the standby didn't catch up after the writers stopped"
    off = ok[:2] + [ok[2]._replace(streaming=False)] + ok[3:]
    assert writes.standby_validity(off, caught_up=True) == "the standby wasn't streaming at 2.0 s"
    holey = ok[:2] + ok[4:]
    assert writes.standby_validity(holey, caught_up=True) == "a sampler gap: 1.0 s to 4.0 s"
    assert writes.standby_validity([], caught_up=True) == "no standby samples"


def ev(path, k, gap_ms, confirmed=True):
    release = 100.0 + k
    return writes.WaitEvent(path=path, start=release - 0.05, completion=release + gap_ms / 1000, release=release, confirmed=confirmed, acquired_us=None)


def test_waits_handshake():
    events = [ev("threshold", k, 1.0 + k) for k in range(9)] + [ev("threshold", 9, 500.0, confirmed=False)]
    events += [ev("extend", k, 10.0) for k in range(10)]
    events += [ev("publication", k, 3.0) for k in range(4)] + [ev("publication", 4, 3.0, False), ev("publication", 5, 3.0, False)]
    rows = writes.waits_rows(events)
    # completion - release per path; the unconfirmed waiter is invalid, not a sample; never pooled
    th = rows["threshold"]
    assert (th["events"], th["invalid"], th["run_invalid"]) == (10, 1, False)  # 10% is not over 10%
    assert th["p50_ms"] == pytest.approx(5.0) and th["max_ms"] == pytest.approx(9.0)
    assert rows["extend"]["p50_ms"] == pytest.approx(10.0) and rows["extend"]["p99_ms"] == pytest.approx(10.0)
    pub = rows["publication"]
    assert (pub["events"], pub["invalid"], pub["run_invalid"]) == (6, 2, True)  # a third invalid
    assert set(rows) == {"threshold", "extend", "publication"}
    assert writes.waits_rows([])["threshold"]["events"] == 0


class StubConn:
    """A connection answering every query writes.py may make, recording the bitbm25 functions called."""

    ROWS: ClassVar[dict] = {
        "backend_flushes": ((3,), ["backend_flushes"]),
        "backend_merges": (tuple(range(len(writes.MERGE_COLUMNS))), list(writes.MERGE_COLUMNS)),
        "measure_waits": ((0, 0, 0, 0), ["waits", "wait_us", "flushes", "flush_us"]),
        "segment_count": ((4,), ["segment_count"]),
        "measure_manifest_state": ((7, 4, -5, 3 << 16, 4 << 16 | 120), ["generation", "segments", "incarnation", "head", "tail"]),
        "measure_page_accounting": ((10, 2, 1, 0, 0), ["reachable", "free", "retired", "in_flight", "unaccounted"]),
        "measure_scratch_peak": ((0,), ["measure_scratch_peak"]),
        "measure_heap_scope": ((100, 100), ["live", "peak"]),
        "measure_count_passes": ((1,), ["measure_count_passes"]),
        "measure_count_corrections": ((0,), ["measure_count_corrections"]),
        "measure_pending_counters": ((1, None, None, None, None, None, 5, None), ["builds", "part_builds", "rows_added", "compactions", "rows_rewritten", "expired", "build_us", "preflight_checked"]),
        "measure_pending_peaks": ((0, 1, 200, 150, 90, True), ["participant", "pid", "peak", "live", "len", "complete"]),
        "measure_single_reference": ((180, 120, True), ["peak", "retained", "complete"]),
        "measure_mappings": ((3, 4096, 0), ["slots", "mapped_bytes", "unlinked"]),
        "index_info": (({"pending": {"rows": 5, "bytes": 500}, "segments": {"count": 4}},), ["i"]),
    }

    def __init__(self):
        self.called, self.sql = [], []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        names = re.findall(r"bitbm25\.(\w+)\(", sql)
        self.called += names
        hit = next((n for n in names if n in self.ROWS), None)
        if hit:
            self.row, cols = self.ROWS[hit]
        else:
            self.row, cols = (0,), ["x"]
        self.description = [types.SimpleNamespace(name=c) for c in cols]
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [self.row]


def test_observer_matrix():
    every = set().union(*tuples.OBSERVERS.values())
    assert tuples.OBSERVERS["w0"] == {"backend_flushes"} == tuples.OBSERVERS["head@T7"]
    assert tuples.OBSERVERS["head@T11"] == {"backend_flushes", "backend_merges", "segment_count"}
    t3 = {"measure_count_passes", "measure_count_corrections", "measure_pending_counters", "measure_heap_scope", "measure_pending_ids",
          "measure_page_accounting", "measure_manifest_state", "measure_waits", "measure_hold_structure_lock", "measure_scratch_peak"}
    t4 = {"measure_pending_peaks", "measure_single_reference"}
    # both measure binaries have the server-wide scratch meter (I8; W0m since review M4); only head has
    # extension windows (W0m 69b3852 defines no measure_extension_windows: review M7)
    head_only = {"measure_anchor", "measure_claims", "measure_extension_windows"}
    assert tuples.OBSERVERS["w0m"] == {"backend_flushes"} | t3 | t4 | {"measure_mappings", "measure_scratch_server"}
    assert tuples.OBSERVERS["head-m@T7"] == {"backend_flushes", "trace_swaps"} | t3 | t4
    assert tuples.OBSERVERS["head-m@T11"] == tuples.OBSERVERS["head-m@T7"] | {"backend_merges", "segment_count", "measure_mappings", "measure_scratch_server"} | head_only
    # bitbm25.measure_publication_gate is a setting head's schedules SET, not a function anything calls
    assert not any("measure_publication_gate" in have for have in tuples.OBSERVERS.values())
    assert tuples.SETTINGS == {"head-m@T11": {"bitbm25.measure_publication_gate"}}
    assert tuples.OBSERVERS["t9"] == {"backend_flushes"}
    assert tuples.EXTENSION_WINDOW_COLUMNS == ("kind", "site", "blocks", "pages", "start_us", "end_us")  # six, on both binaries (finding 13)
    for kind, have in tuples.OBSERVERS.items():
        c = StubConn()
        writes.observe_txn(c, have)
        writes.sample_tick(c, "t", 1.0, have)
        sampled = list(c.called)
        writes.debt(c, "t", have)
        writes.reader_open(c, have)
        writes.reader_after(c, have)
        writes.sample_query(c, have, "t", "SELECT 1 WHERE %s", "q", "top10")
        writes.count_after(c, have)
        writes.reference(c, have, "t")
        writes.mappings(c, have, "t")
        called = set(c.called) & every
        assert called == have & writes.USES, (kind, called ^ (have & writes.USES))
        assert "index_info" not in sampled  # the sampler opens no segment
        assert "measure_hold_structure_lock" not in called  # the waits schedule's, not writes.py's


def test_partitioned_index_covers_its_key():
    """--partitioned: partition_by names a column the index covers (bitbm25 refuses one it doesn't),
    and the table's grp is a declared int spreading every row, the writers' too, over 8 ranges."""
    ddl = writes.index_ddl("t", None, None, "head@T7", "grp")
    assert ddl == "CREATE INDEX t_idx ON t USING bitbm25 (body, grp) WITH (partition_by = 'grp')"
    assert writes.index_ddl("t", None, None, "head@T7") == "CREATE INDEX t_idx ON t USING bitbm25 (body)"
    assert writes.table_ddl("t", "grp") == "CREATE TABLE t (id bigint PRIMARY KEY, body text, grp int GENERATED ALWAYS AS ((id % 8)::int) STORED)"
    assert writes.table_ddl("t", None) == "CREATE TABLE t (id bigint PRIMARY KEY, body text)"
    from bench import writepath

    assert writepath.index_columns("body", ["partition_by = 'grp'"]) == "body, grp"
    assert writepath.index_columns("body", ["target_segment_count = 128"]) == "body"


class _PlanConn:
    """Answers plan_time_mean's two queries: whether pg_stat_statements is loaded, and its sums."""

    def __init__(self, loaded, sums):
        self.loaded, self.sums, self.sql = loaded, sums, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        row = (self.loaded,) if "shared_preload_libraries" in sql else self.sums
        return type("R", (), {"fetchone": lambda _s: row})()


def test_plan_time_mean():
    """plan_time_mean_ms: the readers' statements' planning, from pg_stat_statements; None (missing,
    never 0) when the library isn't loaded or nothing was planned."""
    c = _PlanConn(True, (12.0, 4))
    assert writes.plan_time_mean(c) == 3.0
    assert "==>" in c.sql[-1] and "pg_stat_statements" in c.sql[-1]
    assert writes.plan_time_mean(_PlanConn(False, (12.0, 4))) is None
    assert writes.plan_time_mean(_PlanConn(True, (None, 0))) is None


# ---- fix round 1: sampling on its own connection, the quiesced reference, gaps, debt, settings ----


class CountServer:
    """Count readers' backends: each execution of the count statement adds one pass to the backend
    that ran it (also under EXPLAIN ANALYZE or measure_pending_peaks, which run it once);
    measure_count_passes() swaps that backend's passes to 0. `stop` is set after `iterations`
    heap reads on the reader's backend (one per reader iteration), each taking `iteration_s`, so a
    sampler of instant samples keeps pace (a sample still queued at stop is skipped, not run)."""

    iteration_s = 0.0005

    def __init__(self, stop, iterations):
        self.stop, self.iterations, self.heap_reads = stop, iterations, 0

    def conn(self, name, plan=None, peaks_complete=True):
        return CountConn(self, name, plan, peaks_complete)


class CountConn:
    def __init__(self, server, name, plan, peaks_complete):
        self.server, self.name, self.passes, self.sql = server, name, 0, []
        self.plan = plan or [{"Plan": {"Node Type": "Aggregate", "Plans": [{"Node Type": "Custom Scan", "Custom Plan Provider": "bitbm25 count"}]}}]
        self.peaks_complete = peaks_complete

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.description, self.row = [types.SimpleNamespace(name="x")], (0,)
        runs = "count(*)" in sql and (not sql.startswith("EXPLAIN") or sql.startswith("EXPLAIN (ANALYZE")) or "measure_pending_peaks" in sql
        if runs:
            self.passes += 1
        if sql.startswith("EXPLAIN"):
            self.row = (self.plan,)
        elif "pg_backend_pid" in sql:
            self.row = (hash(self.name) % 10_000,)
        elif "measure_count_passes" in sql:
            self.row, self.passes = (self.passes,), 0
        elif "measure_heap_scope(false)" in sql:
            self.row, self.description = (100, 120), [types.SimpleNamespace(name=n) for n in ("live", "peak")]
            if self.name == "reader":
                time.sleep(self.server.iteration_s)
                self.server.heap_reads += 1
                if self.server.heap_reads >= self.server.iterations:
                    self.server.stop.set()
        elif "measure_pending_peaks" in sql:
            self.description = [types.SimpleNamespace(name=n) for n in ("participant", "pid", "peak", "live", "len", "complete")]
            self.row = (0, 1, 200, 150, 90, self.peaks_complete)
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [self.row]


def _reader_run(monkeypatch, cls="count", iterations=999, plan=None, peaks_complete=True, binary="head-m@T7"):
    import inspect
    import threading

    from bench import footprint

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1000, 2000))
    stop = threading.Event()
    srv = CountServer(stop, iterations)
    c, sc = srv.conn("reader"), srv.conn("sampler", plan, peaks_complete)
    work = {"cls": cls, "qs": ["alpha", "beta"], "have": tuples.OBSERVERS[binary], "warmup": 2, "binary": binary}
    kw = {"sc": sc} if "sc" in inspect.signature(writes._equal_reader).parameters else {}
    return writes._equal_reader(c, 0, "t", work, 0.0, stop, **kw), c, sc


def test_count_retries_not_phantom(monkeypatch):
    """R24 (Important 2): the reviewer's stub, one pass per execution. A sampled query run on the
    reader's own connection put its pass into the next statement's read: 49 retries over 950
    statements. Sampled on the sampling connection, the reader counts its own statements only."""
    out, c, sc = _reader_run(monkeypatch)
    assert out["retries"] == 0 and out["zero_passes"] == 0
    assert len(out["lat"]) == 999  # every iteration runs and times the reader's statement
    assert out["samples"] == 49 and out["invalid_samples"] == 0
    assert not any("measure_pending_peaks" in x or "ANALYZE" in x for x in c.sql)  # nothing sampled on the reader's backend
    assert sum("measure_pending_peaks" in x for x in sc.sql) == 49 and sum(x.startswith("EXPLAIN (ANALYZE, FORMAT JSON)") for x in sc.sql) == 49
    assert "measure_heap_scope(true)" in " ".join(sc.sql)  # the sampling backend's own scope, opened before its first sample
    assert out["peaks"] and all(p[0]["complete"] for p in out["peaks"])


def test_parallel_samples_checked(monkeypatch):
    """Important 3: a parallel top-10 sample without Gather or Gather Merge, without a launched
    worker, or with incomplete accounting is invalid; the run's fraction is counted."""
    gather = [{"Plan": {"Node Type": "Gather", "Workers Launched": 2, "Plans": [{"Node Type": "Custom Scan"}]}}]
    no_workers = [{"Plan": {"Node Type": "Gather Merge", "Workers Launched": 0, "Plans": []}}]
    serial = [{"Plan": {"Node Type": "Limit", "Plans": [{"Node Type": "Custom Scan"}]}}]
    have = tuples.OBSERVERS["head-m@T7"]
    sql = writes._reader_sql("parallel_top10", "t")
    srv = CountServer(None, 0)
    assert writes.sample_query(srv.conn("s", gather), have, "t", sql, "a", "parallel_top10")["invalid"] is None
    assert writes.sample_query(srv.conn("s", serial), have, "t", sql, "a", "parallel_top10")["invalid"] == "no Gather or Gather Merge"
    assert writes.sample_query(srv.conn("s", no_workers), have, "t", sql, "a", "parallel_top10")["invalid"] == "no worker launched"
    assert writes.sample_query(srv.conn("s", gather, peaks_complete=False), have, "t", sql, "a", "parallel_top10")["invalid"] == "incomplete accounting"
    assert writes.sample_query(srv.conn("s", serial), have, "t", sql, "a", "top10")["invalid"] is None  # a serial class needs no Gather
    s = srv.conn("s", gather)
    writes.sample_query(s, have, "t", sql, "it's", "parallel_top10")
    assert "'it''s'" in s.sql[0] and s.sql[0].startswith("EXPLAIN (ANALYZE, FORMAT JSON) SELECT")
    out, c, sc = _reader_run(monkeypatch, cls="parallel_top10", iterations=210, plan=serial)
    assert (out["samples"], out["invalid_samples"], out["sample_reasons"]) == (10, 10, {"no Gather or Gather Merge": 10})
    assert any("max_parallel_workers_per_gather" in x for x in sc.sql) and any("bitbm25.max_parallel_workers" in x for x in c.sql)
    s = writes.sample_summary([out, {**out, "samples": 10, "invalid_samples": 0, "sample_reasons": {}}])
    assert s == {"total": 20, "invalid": 10, "fraction": 0.5, "reasons": {"no Gather or Gather Merge": 10}, "skipped": 0}
    w0, _, _ = _reader_run(monkeypatch, cls="parallel_top10", iterations=50, plan=gather, binary="w0m")
    assert w0["samples"] == 2  # W0 sets PostgreSQL's parallel costs only (it has no bitbm25 parallel controls)


class CaptureConn:
    """A backend reading the capture (incarnation, generation, head, tail: measure_manifest_state's
    columns) from a shared list of captures it walks through, and building the reference."""

    def __init__(self, captures, complete=True):
        self.captures, self.complete, self.sql = captures, complete, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if "measure_manifest_state" in sql:
            inc, gen, head, tail = self.captures.pop(0)
            self.row = (gen, 4, inc, head, tail)
            self.description = [types.SimpleNamespace(name=n) for n in ("generation", "segments", "incarnation", "head", "tail")]
        elif "measure_single_reference" in sql:
            self.row, self.description = (180, 120, self.complete), [types.SimpleNamespace(name=n) for n in ("peak", "retained", "complete")]
        return self

    def fetchone(self):
        return self.row


def test_reference_at_matched_capture():
    """Important 4 (R25): the reference is built at the generation both backends read alike, and
    the first backend reads it unchanged after; a capture that moved is read again; never matched
    is invalid, never a guess."""
    have = tuples.OBSERVERS["head-m@T7"]
    cap = (-7, 5, 2 << 16 | 40, 9 << 16 | 300)
    shared = [cap] * 3
    a, fresh = CaptureConn(shared), CaptureConn(shared)
    got = writes.matched_reference(a, fresh, have, "t")
    assert got["invalid"] is None and got["capture"] == {"incarnation": -7, "generation": 5, "head": 2 << 16 | 40, "tail": 9 << 16 | 300}
    assert got["reference"]["complete"]
    assert ("SELECT * FROM bitbm25.measure_single_reference(%s::regclass, %s, %s, %s)", ["t_idx", 5, 2 << 16 | 40, 9 << 16 | 300]) in fresh.sql
    later = (-7, 6, 9 << 16 | 300, 11 << 16 | 20)
    moved = [cap, later, later, later, later]  # autovacuum moved it after the first read
    got = writes.matched_reference(CaptureConn(moved), CaptureConn(moved), have, "t")
    assert got["invalid"] is None and got["capture"] == dict(zip(writes.CAPTURE_FIELDS, later, strict=True))
    never = [(1, k, k, k) for k in range(20)]
    got = writes.matched_reference(CaptureConn(never), CaptureConn(never), have, "t")
    assert got["reference"] is None and got["invalid"] == "the reference's capture never matched in 3 tries"


def test_writers_pause_at_quiesced_point():
    """The driver's quiesced point: writers idle between transactions while paused and resume on
    their schedule shifted by the pause, so the pause adds no lateness."""
    import threading
    import time

    class Value:
        def __init__(self):
            self.value, self._lock = 0, threading.Lock()

        def get_lock(self):
            return self._lock

    pause, resume, paused, stop = threading.Event(), threading.Event(), Value(), threading.Event()
    pause.set()
    out = []
    th = threading.Thread(target=lambda: out.extend(writes._equal_writer(WriterConn(), 0, "t", (writer_cfg(rate=1000, share=50), ["a b"], (pause, resume, paused)),
                                                                          time.time(), stop)))
    th.start()
    deadline = time.monotonic() + 5
    while paused.value < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert paused.value == 1 and not out  # idle before its first transaction
    time.sleep(0.3)
    pause.clear()
    resume.set()
    th.join(5)
    t = [writes.Txn(*x) for x in out]
    assert len(t) == 5 and paused.value == 0
    assert max(x.commit - x.scheduled for x in t) < 0.2  # the 0.3 s pause isn't lateness


def test_sampler_gaps():
    """Every equal-work run checks its sampler (R28: sampler gaps make the run invalid)."""
    ticks = [writes.Tick(t=float(k), size=1) for k in (0.2, 1.1, 2.0, 3.0)]
    assert writes.sampler_gaps(ticks, end_s=3.5) is None
    assert writes.sampler_gaps([*ticks[:2], writes.Tick(t=4.0, size=1)], end_s=4.2) == "1.1 s to 4.0 s"
    assert writes.sampler_gaps(ticks, end_s=9.0) == "3.0 s to the end at 9.0 s"
    assert writes.sampler_gaps([], end_s=1.0) == "no sampler readings"


def test_debt_segments_on_every_binary():
    """Minor h: the debt's segments come from segment_count(), else the manifest state (measure
    builds), else index_info: never None on a binary that has an index."""
    for kind, want in (("head@T11", 4), ("head-m@T7", 4), ("w0", 4)):
        c = StubConn()
        d = writes.debt(c, "t", tuples.OBSERVERS[kind])
        assert d["segments"] == want, kind
    c = StubConn()
    writes.debt(c, "t", tuples.OBSERVERS["head-m@T7"])
    assert "measure_manifest_state" in c.called and "segment_count" not in c.called


class SettingsConn:
    def __init__(self, reloptions, threshold):
        self.reloptions, self.threshold = reloptions, threshold

    def execute(self, sql, params=None):
        if "pg_settings" in sql:
            self.rows = [("bitbm25.enable_pending_reuse", "on")]
        elif "reloptions" in sql:
            self.rows = [(self.reloptions,)]
        elif "index_info" in sql:
            self.rows = [({"pending": {"max_mutable_segment_size": self.threshold}},)]
        return self

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


def test_settings_read_back_optionless():
    """Important 9: an optionless index reads back "default" for the switches, its effective
    threshold from index_info, and ("optionless", "true"); an explicit one its options; W0 has no
    switches to read."""
    got = dict(writes.settings_read_back(SettingsConn([], 8 << 20), "t", "head@T11"))
    assert got == {"bitbm25.enable_pending_reuse": "on", "pending_analyzed": "default", "merge_on_insert": "default",
                   "max_mutable_segment_size": str(8 << 20), "optionless": "true"}
    d = tuples.Tuple(True, True, True, 8.0)
    ev = tuples.Evidence(tuples.Digests("r", "", "w", ""), defaults={"pending_analyzed": "true", "merge_on_insert": "true"})
    m = tuples.Member(digests=tuples.Digests("r", "", "w", ""), settings=frozenset(got.items()), workload="", seed=0, baseline="w0-reuse-on", fsync=False,
                      role="candidate", tuple_=d, row="vacuum_s", pairs=((1.0, 1.0),) * 5, decision=tuples.decide(tuples.ROW["vacuum_s"], [(1.0, 1.0)] * 5))
    ev.add(m)
    assert ev.get(d, "vacuum_s", "candidate", "w0-reuse-on", False, optionless=True) is m
    explicit = dict(writes.settings_read_back(SettingsConn(["pending_analyzed=true", "merge_on_insert=false", "max_mutable_segment_size=4194304",
                                                            "tokenizer=whitespace"], 4 << 20), "t", "head@T11"))
    assert "optionless" not in explicit and explicit["merge_on_insert"] == "false" and explicit["tokenizer"] == "whitespace"
    assert tuples.settings_of(tuples.Tuple(True, True, False, 4.0)) <= set(explicit.items())
    w0 = dict(writes.settings_read_back(SettingsConn(["max_mutable_segment_size=4194304"], 4 << 20), "t", "w0"))
    assert "pending_analyzed" not in w0 and "optionless" not in w0


# ---- fix round 2 ----


class SlowConn:
    """The re-review's stub: the reader's statement takes `ms`, and on a sampler EXPLAIN ANALYZE takes
    `ms`; counts the reader statements it ran."""

    GATHER: ClassVar[list] = [{"Plan": {"Node Type": "Gather", "Workers Launched": 2, "Plans": []}}]

    def __init__(self, ms, samples_ms=(), holds=None):
        import threading
        import types

        self.ms, self.statements, self.sql, self.starts = ms, 0, [], []
        self.samples_ms = list(samples_ms)  # the first samples' own durations, then `ms`
        self.holds = holds or {}  # sample index (from 0) -> an Event the sample waits for
        self.busy = threading.Event()  # set while a sample runs
        self.description = [types.SimpleNamespace(name="x")]

    def execute(self, sql, params=None):
        import time

        self.sql.append(sql)
        self.row = (1,)
        if sql.startswith("EXPLAIN (ANALYZE"):
            self.starts.append(time.monotonic())
            self.busy.set()
            if (hold := self.holds.get(len(self.starts) - 1)) is not None:
                assert hold.wait(10)
            time.sleep((self.samples_ms.pop(0) if self.samples_ms else self.ms) / 1000)
            self.busy.clear()
            self.row = (self.GATHER,)
        elif sql.startswith("EXPLAIN"):
            self.row = (self.GATHER,)
        elif sql.startswith("SELECT") and "pg_backend_pid" not in sql:
            time.sleep(self.ms / 1000)
            self.statements += 1
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [self.row]


def test_samples_off_the_readers_clock(monkeypatch):
    """N1 (R24): a sample runs on the reader's sampler, a thread with its own connection, so it never
    takes the reader's time. The re-review's stub moved a parallel top-10 reader's statements by 12%
    between a sample costing 1x and 4x a statement; now the reader's count doesn't follow the sample's
    cost. A release reader of a serial class isn't sampled at all."""
    import threading

    from bench import footprint

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1, 2))

    def run(sample_ms, cls="parallel_top10", stop=None):
        stop = stop or threading.Event()
        threading.Timer(1.0, stop.set).start()
        sc = SlowConn(sample_ms)
        out = writes._equal_reader(SlowConn(2.0), 0, "t", {"cls": cls, "qs": ["a"], "have": set(), "warmup": 0, "binary": "w0"}, 0.0, stop, sc)
        return out, sc

    # side by side, so the machine's load falls on both: inline, an 8x sample would cost the reader
    # a quarter of its statements (16 ms per 20 statements of 2-3 ms)
    got, stop = {}, threading.Event()
    ths = [threading.Thread(target=lambda m=m: got.update({m: run(m, stop=stop)[0]})) for m in (2.0, 16.0)]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    one, eight = got[2.0], got[16.0]
    assert one["samples"] > 10 and eight["samples"] > 10
    assert one["samples_skipped"] == eight["samples_skipped"] == 0  # the final offer, if never run, isn't counted
    assert abs(len(eight["lat"]) / len(one["lat"]) - 1) < 0.10, (len(one["lat"]), len(eight["lat"]))
    serial, sc = run(8.0, "top10")
    assert serial["samples"] == 0 and sc.sql == [] and not writes.sampled("top10", set()) and writes.sampled("top10", tuples.OBSERVERS["w0m"])


def test_readers_hold_at_quiesced_point(monkeypatch):
    """N5 (R25): at the quiesced point readers hold between statements too, counted as paused, so no
    statement runs without contention while the writers wait; the hold is off the reader's clock."""
    import multiprocessing
    import threading
    import time

    from bench import footprint

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1, 2))
    pause, resume, paused, stop = threading.Event(), threading.Event(), multiprocessing.Value("i", 0), threading.Event()
    c, got = SlowConn(1.0), {}
    work = {"cls": "top10", "qs": ["a"], "have": set(), "warmup": 0, "binary": "w0", "pause": (pause, resume, paused)}
    th = threading.Thread(target=lambda: got.update(out=writes._equal_reader(c, 0, "t", work, 0.0, stop)))
    th.start()
    time.sleep(0.2)
    pause.set()
    deadline = time.monotonic() + 2
    while paused.value < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    reached, at = paused.value == 1, c.statements
    time.sleep(0.3)
    during = c.statements - at
    pause.clear()
    resume.set()
    time.sleep(0.2)
    stop.set()
    th.join(5)
    out = got["out"]
    assert reached and during == 0 and out["paused_s"] >= 0.25 and paused.value == 0
    assert writes.reader_qps([out], 0.7) == pytest.approx(len(out["lat"]) / (0.7 - out["paused_s"]))


class FailingCountConn(CountConn):
    """A count reader's backend whose every `fail_every`-th statement makes its pass, then fails."""

    def __init__(self, *a, fail_every=10, **k):
        super().__init__(*a, **k)
        self.n, self.fail_every = 0, fail_every

    def execute(self, sql, params=None):
        if self.name == "reader" and sql.startswith("SELECT count(*)"):
            self.n += 1
            if self.n > 2 and self.n % self.fail_every == 0:  # after warm-up
                self.passes += 1
                raise RuntimeError("read error")
        return super().execute(sql, params)


def test_read_error_drains_its_passes(monkeypatch):
    """N11 (R24): a failed count statement's passes are drained with it; the next statement's read
    counts that statement only (no phantom retry)."""
    import threading

    from bench import footprint

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1000, 2000))
    stop = threading.Event()
    srv = CountServer(stop, 200)
    c, sc = FailingCountConn(srv, "reader", None, True), srv.conn("sampler")
    work = {"cls": "count", "qs": ["alpha"], "have": tuples.OBSERVERS["head-m@T7"], "warmup": 2, "binary": "head-m@T7"}
    out = writes._equal_reader(c, 0, "t", work, 0.0, stop, sc)
    assert out["errors"] > 10 and out["retries"] == 0 and out["zero_passes"] == 0


def test_no_per_transaction_scratch_peak():
    """O2: the writers no longer read measure_scratch_peak after each commit (a per-process figure no
    row reads, autovacuum's merges unseen); disk and concurrent read theirs, with their scope."""
    c = StubConn()
    writes.observe_txn(c, tuples.OBSERVERS["w0m"])
    assert "measure_scratch_peak" not in c.called and "scratch_peak" not in writes.Txn._fields
    assert "measure_scratch_peak" not in writes.USES


# ---- fix round 3 ----


def test_sampler_behind_invalidates_the_run(monkeypatch):
    """S1 (R25): a sampler that falls behind loses samples exactly when they're slow, so a skip makes
    the run invalid, and a sample still queued when the reader's run ends is never run against the
    index after the write phase: it counts as skipped (all but the final offer). The re-review's
    stub shape: 0.5 ms statements, 40 ms samples, a 2 s run skipped 20 samples, stayed valid, and
    drained its backlog for 3 s after stop."""
    import threading
    import time

    from bench import footprint, summary

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1, 2))
    stop, stopped = threading.Event(), []

    def fire():
        stopped.append(time.monotonic())
        stop.set()

    threading.Timer(2.0, fire).start()
    sc = SlowConn(40.0)
    out = writes._equal_reader(SlowConn(0.5), 0, "t", {"cls": "parallel_top10", "qs": ["a"], "have": set(), "warmup": 0, "binary": "w0"}, 0.0, stop, sc)
    returned = time.monotonic() - stopped[0]
    s = writes.sample_summary([out])
    assert s["skipped"] > 0 and s["fraction"] > 0.10, s
    assert tuples.ROW["reads_qps"].invalid({"invalid_samples": s["fraction"]}) == "over 10% of samples invalid"
    assert tuples.ROW["reader_memory_heap"].invalid(summary._writes_ctx({"samples": s})) == f"sampler fell behind: {s['skipped']} skipped"
    assert all(t < stopped[0] for t in sc.starts)  # nothing sampled after the run
    assert returned < 0.5  # at most the sample in flight at stop, no backlog drained
    assert s["total"] == len(sc.starts) + s["skipped"]  # every offer counted, run or skipped


def test_sampler_idle_wait_is_paused(monkeypatch):
    """W3: at the quiesced point a reader waits for its sampler to go idle before holding; that wait
    is off its clock too (paused_s), like the hold."""
    import multiprocessing
    import threading
    import time

    from bench import footprint

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1, 2))
    pause, resume, paused, stop = threading.Event(), threading.Event(), multiprocessing.Value("i", 0), threading.Event()
    sc, got = SlowConn(1.0, samples_ms=[400.0]), {}
    work = {"cls": "parallel_top10", "qs": ["a"], "have": set(), "warmup": 0, "binary": "w0", "pause": (pause, resume, paused)}
    th = threading.Thread(target=lambda: got.update(out=writes._equal_reader(SlowConn(2.0), 0, "t", work, 0.0, stop, sc)))
    th.start()
    assert sc.busy.wait(5)  # the first sample (400 ms) is running
    t_pause = time.monotonic()
    pause.set()
    while paused.value < 1:
        time.sleep(0.005)
    t_held = time.monotonic()
    time.sleep(0.2)
    pause.clear()
    resume.set()
    t_resume = time.monotonic()
    time.sleep(0.1)
    stop.set()
    th.join(5)
    out = got["out"]
    assert t_held - t_pause > 0.2  # the reader waited for its sampler before holding
    assert out["paused_s"] >= (t_resume - t_pause) - 0.05, (out["paused_s"], t_resume - t_pause)


# ---- fix round 4 ----


def _held_reader(monkeypatch, sc, release_at: int, release):
    """A parallel top-10 reader (1 ms statements) sampled on `sc`; once the reader has run
    `release_at` statements, `release()` runs on the test's thread. Returns (out, reader conn)."""
    import threading

    from bench import footprint

    monkeypatch.setattr(footprint, "cpu_ns", lambda pid: 0)
    monkeypatch.setattr(footprint, "footprint", lambda pid: (1, 2))
    stop, got, c = threading.Event(), {}, SlowConn(1.0)
    work = {"cls": "parallel_top10", "qs": ["a"], "have": set(), "warmup": 0, "binary": "w0"}
    th = threading.Thread(target=lambda: got.update(out=writes._equal_reader(c, 0, "t", work, 0.0, stop, sc)))
    th.start()
    while c.statements < release_at:
        time.sleep(0.0005)
    release(stop)
    th.join(10)
    return got["out"], c


def test_one_mid_run_skip_invalidates_the_run(monkeypatch):
    """Fix round 4 (S1): the sampler skips exactly when samples are slow, when the pending state is
    largest, so even one skip leaves a worst moment unsampled: the run is invalid, though one sample
    in some 60 is far under R25's 10%. With a backlog of 1, the second sample (offered at statement
    40) holds until statement 85: the one at 60 queues, the one at 80 is skipped."""
    import threading

    from bench import summary

    monkeypatch.setattr(writes, "SAMPLE_BACKLOG", 1)
    hold = threading.Event()
    sc = SlowConn(0.0, holds={1: hold})

    def release(stop):
        hold.set()
        threading.Timer(1.5, stop.set).start()

    out, _ = _held_reader(monkeypatch, sc, 85, release)
    s = writes.sample_summary([out])
    assert s["skipped"] == 1 and s["total"] > 40 and s["fraction"] < 0.10, s
    ctx = summary._writes_ctx({"samples": s})
    assert tuples.ROW["reads_qps"].invalid(ctx) == tuples.ROW["reader_memory_heap"].invalid(ctx) == "sampler fell behind: 1 skipped"


def test_final_offer_not_counted(monkeypatch):
    """Fix round 4 (S1): the one sample offered in the final sample period, still queued at stop
    behind the sample in flight, is never run (no drain after stop) and isn't counted as offered:
    the run stays valid. The in-flight sample started inside the run, so it runs and counts."""
    import threading

    from bench import summary

    hold = threading.Event()
    sc = SlowConn(0.0, holds={2: hold})  # the third sample (statement 60) is in flight at stop

    def release(stop):  # at statement 85 the fourth (statement 80) is queued behind it
        stop.set()
        hold.set()

    out, c = _held_reader(monkeypatch, sc, 85, release)
    s = writes.sample_summary([out])
    assert c.statements < 100 and len(sc.starts) == 3  # no fifth offer; the fourth never ran
    assert (s["total"], s["invalid"], s["skipped"]) == (3, 0, 0), s
    assert tuples.ROW["reader_memory_heap"].invalid(summary._writes_ctx({"samples": s})) is None


# ---- follow-up: capture identity ----


def test_capture_is_r25_identity():
    """R25: a capture is (incarnation, generation, head, tail), read alike on both measure builds.
    Two captures differing only in the pending list's head, or only in its tail, are different
    captures: the reference is never matched across them (rows and bytes alike don't make them
    the same), and a different incarnation (the index reset) isn't the same capture either."""
    have = tuples.OBSERVERS["w0m"]
    assert writes.CAPTURE_FIELDS == ("incarnation", "generation", "head", "tail")
    base = (-7, 5, 2 << 16 | 40, 9 << 16 | 300)
    for i, other in ((2, 2 << 16 | 48), (3, 9 << 16 | 308), (3, 10 << 16 | 300), (0, 8)):
        moved = list(base)
        moved[i] = other
        alternate = [base, tuple(moved)] * 10  # backend `a` reads one, the fresh backend the other
        got = writes.matched_reference(CaptureConn(alternate), CaptureConn(alternate), have, "t")
        assert got["reference"] is None and got["invalid"] == "the reference's capture never matched in 3 tries", (i, other)


def test_capture_needs_the_capture_columns():
    """A measure build whose measure_manifest_state lacks R25's columns (an install from before
    them) is refused by name, never matched on fewer fields."""
    c = CaptureConn([])
    c.execute = lambda sql, params=None: types.SimpleNamespace(
        fetchone=lambda: (5, 4), description=[types.SimpleNamespace(name=n) for n in ("generation", "segments")])
    with pytest.raises(RuntimeError, match="incarnation, head, tail"):
        writes.capture(c, "t")


# ---- side t9 (Task 10's per-task release check; finding 14) ----


def test_t9_binary_option_construction():
    """A Task 9 binary has pending_analyzed and not merge_on_insert: both DDL paths give it the
    first alone, refuse a tuple with merge on, and the settings read-back expects no merge_on_insert."""
    from bench import writepath

    assert "t9" in tuples.OBSERVERS and tuples.OBSERVERS["t9"] == {"backend_flushes"}
    off = tuples.Tuple(True, True, False, 4.0)
    on = tuples.Tuple(True, True, True, 4.0)
    ddl = writes.index_ddl("t", None, off, "t9")
    assert "pending_analyzed = true" in ddl and "merge_on_insert" not in ddl and f"max_mutable_segment_size = {4 << 20}" in ddl
    with pytest.raises(ValueError, match="no merge_on_insert"):
        writes.index_ddl("t", None, on, "t9")
    head = writes.index_ddl("t", None, off, "head@T11")
    assert "pending_analyzed = true" in head and "merge_on_insert = false" in head  # explicit on head, merge off included
    assert writes.switch_options("w0", tuples.K0) == [] and writes.index_ddl("t", None, None, "t9") == "CREATE INDEX t_idx ON t USING bitbm25 (body)"
    ctx = writepath.Ctx(writepath.parse(["insert", "--dsn", "x", "--out", "/dev/null", "--binary", "t9", "--tuple", "on,on,off,4"]))
    opts = ctx.index_options([], writepath.NO_FLUSH)
    assert opts == ["pending_analyzed = true", f"max_mutable_segment_size = {writepath.NO_FLUSH}"]
    with pytest.raises(SystemExit, match="no merge_on_insert"):
        writepath.Ctx(writepath.parse(["insert", "--dsn", "x", "--out", "/dev/null", "--binary", "t9", "--tuple", "on,on,on,4"])).index_options([])
    with pytest.raises(SystemExit, match="no pending_analyzed"):
        writepath.Ctx(writepath.parse(["insert", "--dsn", "x", "--out", "/dev/null", "--binary", "w0", "--tuple", "on,on,off,4"])).index_options([])
    got = dict(writes.settings_read_back(SettingsConn([], 4 << 20), "t", "t9"))
    assert got["pending_analyzed"] == "default" and "merge_on_insert" not in got
    got = dict(writes.settings_read_back(SettingsConn(["pending_analyzed=false", "max_mutable_segment_size=4194304"], 4 << 20), "t", "t9"))
    assert got["pending_analyzed"] == "false" and "merge_on_insert" not in got and "optionless" not in got


def test_a_writes_run_emits_the_ceilings_counters_and_identity():
    """Finding 13 (review M7): the publication ceiling reads each declared run's raw merge counters and its identity
    (summary.ceiling_members), so the writes command emits both: merge_counters summed over its writers' own backend_merges
    deltas (None where none was read), fsync read on its server, and run_id when the caller names a declared variant, the
    repetition and the release build (--run-id); a record so written is a ceiling member as it stands."""
    from bench import summary

    deltas = [{"attempts": 2, "merges": 1, "refused": 0, "publish_busy": 1, "no_run": 0}, None, {"attempts": 1, "merges": 0, "refused": 1, "publish_busy": 0}]
    assert writes.merge_counters(deltas) == {"attempts": 3, "merges": 1, "refused": 1, "publish_busy": 1}
    assert writes.merge_counters([None, None]) is None
    rid = writes.ceiling_id("variant=goal,repetition=2,build=r1", seed=3, fsync=True)
    assert rid == {"workload": "writes", "variant": "goal", "seed": 3, "fsync": True, "build": "r1", "repetition": 2}
    for bad in ("variant=goal,repetition=2", "variant=outcomes,repetition=1,build=r1", "variant=goal,repetition=x,build=r1"):
        with pytest.raises(SystemExit, match="--run-id"):
            writes.ceiling_id(bad, seed=0, fsync=False)
    rec = {"command": "writes", "run_id": rid, "merge_counters": writes.merge_counters(deltas)}
    (m,) = summary.ceiling_members([rec], tuples.Tuple(True, True, True, 4.0), tuples.Digests(release="r1", measure="m1", w0="w0", w0m="w0m"))
    assert m.run_id == tuples.RunId(**rid) and m.pairs == (((0, 0), (1, 3)),)
    assert writes.parse_args(["--dsn", "x", "--run-id", "variant=goal,repetition=1,build=r1"]).run_id == "variant=goal,repetition=1,build=r1"
