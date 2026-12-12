"""The write benchmark (bitbm25 execution-and-scale plan, Task D2): its summary from synthetic
latencies, its writers, and its pg_search mode (lead decisions 22 and 25: the translation, the
index, the sampler and the container's sequence), without a server or Docker."""

import contextlib
import json
import math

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
