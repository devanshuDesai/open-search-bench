"""The write benchmark's summary (bitbm25 execution-and-scale plan, Task D2): synthetic latencies in,
the dict's fields out, without a server."""

import math

import pytest

from bench import writes


def test_writes_summary():
    # 1,000 write transactions of 2 ms, one in a hundred at a flush (8 ms); flush 3 seen by two writers
    inserts = [writes.Insert(t=i * 0.1, ms=2.0, flushed=False, generation=0) for i in range(1000)]
    for k, i in enumerate(range(50, 1000, 100)):
        inserts[i] = writes.Insert(t=i * 0.1, ms=8.0, flushed=True, generation=k + 1)
    inserts.append(writes.Insert(t=35.05, ms=40.0, flushed=True, generation=4))
    # queries: 10 ms through the first 70 s, then 20 ms; the reference run's p99 is 10 ms
    queries = [writes.Query(t=i * 0.05, ms=10.0 if i * 0.05 < 70 else 20.0) for i in range(2000)]
    reference = [10.0] * 2000
    # debt sampled every 10 s: past the threshold from 60 s on
    samples = [writes.Sample(t=10.0 * k, debt=0.05 if k < 6 else 0.3, segments=3 + k, unlisted=0) for k in range(11)]

    s = writes.summarize(inserts, queries, reference, samples, threshold=0.2, window_s=10.0)

    assert s["insert_p50_ms"] == 2.0
    assert s["insert_p99_ms"] == pytest.approx(8.0)
    assert s["insert_p99_at_flush_ms"] == pytest.approx(36.8)  # [8] * 10 + [40], linear interpolation
    assert s["flushes"] == 10  # distinct generations among the inserts at a flush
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
    rows = [(0.5, 10.0), (2.5, 600.0), (1.99, 20.0), (3.5, 1.0), (5.5, 1.0)]
    got = writes.label_inserts(rows, readings())
    # at a flush: those overlapping (2 s, 3 s]; generation: the first reading at or after the end
    # (the last reading's past the last one)
    assert [bool(f) for f in got[:, 2]] == [False, True, True, False, False]
    assert list(got[:, 3]) == [1, 2, 2, 2, 2]  # (the one ending at 2.01 s: read at 3 s)
    assert list(got[:, 1]) == [10.0, 600.0, 20.0, 1.0, 1.0]


def test_label_inserts_without_readings():
    got = writes.label_inserts([(0.0, 1.0)], [])
    assert got.shape == (1, 4) and not got[0, 2]


def test_summary_flush_timeline():
    inserts = writes.label_inserts([(0.5, 10.0), (2.5, 600.0), (1.99, 20.0), (3.5, 1.0)], readings())
    s = writes.summarize(inserts, [writes.Query(t=0.0, ms=1.0), writes.Query(t=1.0, ms=3.0)], [1.0], readings(), threshold=0.2)
    assert s["flush_timeline"] == [{"t": 2.0, "t_end": 3.0, "pending_before": 300, "pending_after": 20, "generation": 2, "segments": 4, "inserts": 2, "slowest_insert_ms": 600.0}]
    assert s["flusher_p50_ms"] == 600.0 and s["flusher_max_ms"] == 600.0
    assert s["flushes"] == 1 and s["inserts_at_flush"] == 2
    assert s["insert_max_ms"] == 600.0 and s["query_max_ms"] == 3.0


def test_writers_run_nothing_but_their_transactions():
    # (D2b: a probe of index_info around every write transaction slowed the writers it measured)
    import contextlib
    import threading
    import time

    stop, seen = threading.Event(), []

    class Conn:
        def execute(self, sql, params=None):
            seen.append(sql.split()[0])
            return self

        def fetchone(self):
            return (0, 0)

        @contextlib.contextmanager
        def transaction(self):
            yield
            stop.set()

    cfg = {"writers": 1, "rows": 10, "batch": 2, "churn": 0.5, "seed": 0, "rate": 1000}
    out = writes._write(Conn(), 0, "t", (cfg, ["a b", "c d"]), time.time(), stop)
    assert seen == ["INSERT", "DELETE", "UPDATE"]
    assert len(out) == 2  # one transaction: (t, ms)
