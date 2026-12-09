"""Cost calibration's fit (bitbm25 execution-and-scale plan, Task D4): synthetic runs in, the
constants out, without a server."""

import math

import numpy as np
import pytest

from bench import calibrate

OPS = calibrate.CPU_OPERATOR_COST


def test_nnls():
    rng = np.random.default_rng(0)
    X = rng.uniform(0, 10, size=(40, 3))
    # a known non-negative solution is recovered
    beta = np.array([2.0, 0.5, 3.0])
    assert calibrate.nnls(X, X @ beta) == pytest.approx(beta)
    # least squares gives the third column a negative coefficient: it is clamped to 0 and the
    # other two are refitted alone
    y = X @ np.array([1.0, 2.0, 0.0]) - 0.8 * X[:, 0] * (X[:, 2] > 5)
    assert np.linalg.lstsq(X, y, rcond=None)[0][2] < 0
    got = calibrate.nnls(X, y)
    assert got[2] == 0.0
    assert got[:2] == pytest.approx(np.linalg.lstsq(X[:, :2], y, rcond=None)[0])
    # nothing feasible but zero: every coefficient 0
    assert calibrate.nnls(X, -X @ beta) == pytest.approx([0.0, 0.0, 0.0])


def _reference(ms_per_unit: float) -> list[dict]:
    """Postgres's own scans, timed at `ms_per_unit` ms per EXPLAIN cost unit."""
    costs = [1500.0, 12.0, 40.0, 130.0, 410.0, 900.0]
    return [{"path": "seqscan" if i == 0 else "indexscan", "cost": c, "ms": c * ms_per_unit} for i, c in enumerate(costs)]


def _counts(n: int = 24) -> list[dict]:
    rng = np.random.default_rng(1)
    rows = []
    for _ in range(n):
        rows.append({
            "path": "count",
            "segments": float(rng.integers(1, 9)),
            "blocks": float(rng.integers(10, 5000)),
            "rows": float(rng.integers(100, 300_000)),
            "heap_pages": float(rng.integers(0, 50)),
        })
    return rows


def _timed(rows: list[dict], ops: dict, ms_per_unit: float) -> list[dict]:
    """`rows` timed as if each counter cost `ops` operators' worth of cost units."""
    for r in rows:
        units = sum(ops[k] * OPS * r[k] for k in ops)
        r["ms"] = units * ms_per_unit
    return rows


def test_fit_rounding():
    ops = {"segments": 1234.5, "blocks": 63.21, "rows": 1.987, "heap_pages": 1530.0}
    rows = _reference(1.0) + _timed(_counts(), ops, 1.0)
    got = calibrate.fit(rows, "count")
    assert got == {"c_segment": 1200.0, "c_block": 63.0, "c_row": 2.0, "heap_page": 1500.0}


def test_cost_unit():
    ops = {"segments": 1000.0, "blocks": 64.0, "rows": 2.0, "heap_pages": 1600.0}
    counts = _timed(_counts(), ops, 1.0)  # the same measured times under both references
    assert calibrate.cost_unit(_reference(2.0)) == pytest.approx(2.0)
    at_one = calibrate.fit(_reference(1.0) + counts, "count")
    at_two = calibrate.fit(_reference(2.0) + counts, "count")
    assert at_one == {"c_segment": 1000.0, "c_block": 64.0, "c_row": 2.0, "heap_page": 1600.0}
    assert at_two == {"c_segment": 500.0, "c_block": 32.0, "c_row": 1.0, "heap_page": 800.0}
    with pytest.raises(ValueError, match="reference"):
        calibrate.fit(counts, "count")


def test_parallel_crossover():
    # the parallel scan is slower below 10,000 matches and faster from 100,000 on; d crosses 0
    # halfway between them in log(matches)
    serial = [{"path": "row_unordered", "query": f"q{m}", "matches": m, "ms": m / 1000} for m in (100, 1000, 10_000, 100_000, 1_000_000)]
    gap = {100: 2.0, 1000: 1.5, 10_000: 1.0, 100_000: -1.0, 1_000_000: -400.0}
    parallel = [{"path": "parallel_row", "query": r["query"], "matches": r["matches"], "ms": r["ms"] + gap[r["matches"]]} for r in serial]
    got = calibrate.fit(serial + parallel, "parallel_row")
    assert got == {"parallel_min_matches": 32_000}  # 10^4.5 = 31,623, to 2 significant digits
    # never faster: no crossover
    slower = [dict(r, ms=r["ms"] + 1.0) for r in serial]
    slower = [dict(r, path="parallel_row") for r in slower]
    assert calibrate.fit(serial + slower, "parallel_row") == {"parallel_min_matches": math.inf}


def test_counters_from_explain():
    plan = [{
        "Plan": {
            "Node Type": "Gather",
            "Workers Launched": 2,
            "Plans": [{
                "Node Type": "Custom Scan",
                "Custom Plan Provider": "bitbm25",
                "Actual Rows": 100.0,
                "Actual Loops": 3,
                "Plan Width": 36,
                "Segments": 4, "Segments Pruned": 0, "Blocks Scored": 17, "Blocks Skipped By Bound": 3,
                "Blocks Skipped By Filter": 0, "Rows Scored": 300, "Searches": 1, "Heap Fetches": 300,
                "Heap Pages": 25, "Cache Files Mapped": 4, "Cache Files Built": 0, "Pending Rows Searched": 0,
            }],
        },
        "Execution Time": 1.5,
    }]
    got = calibrate.counters(plan)
    assert got["segments"] == 4 and got["blocks"] == 17 and got["blocks_skipped_bound"] == 3
    assert got["rows"] == 300 and got["heap_fetches"] == 300 and got["heap_pages"] == 25
    assert got["probes"] == 0  # a single-index scan has no Probes
    assert got["provider"] == "bitbm25" and got["workers_launched"] == 2
    assert got["matches"] == 300 and got["width"] == 36
    # a scan whose counters are hidden (row-level security) or missing is refused, not read as 0
    hidden = [{"Plan": {"Node Type": "Custom Scan", "Custom Plan Provider": "bitbm25", "Engine Counters": "hidden (row-level security)"}}]
    with pytest.raises(ValueError, match="counters"):
        calibrate.counters(hidden)
