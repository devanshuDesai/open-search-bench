"""The paired A/B gate (bitbm25 foundation plan 0b, Task 19): its statistics, run checks and
schedule, without a server."""

import pytest

from bench import gate


def runs(qps_ratios, p99_ratios=None):
    p99_ratios = p99_ratios or [1.0] * len(qps_ratios)
    base = [gate.Run("w", qps=100.0, p99_ms=10.0) for _ in qps_ratios]
    cand = [gate.Run("w", qps=100.0 * r, p99_ms=10.0 * p) for r, p in zip(qps_ratios, p99_ratios)]
    return base, cand


def test_verdict_pass():
    assert gate.paired_verdict(*runs([1.0, 0.99, 1.01, 1.0, 0.995])).verdict == "pass"


def test_verdict_fail_mean():
    assert gate.paired_verdict(*runs([0.9, 0.91, 0.89, 0.9, 0.92])).verdict == "fail"


def test_verdict_straddle_then_inconclusive():
    pattern = [1.06, 0.92, 1.05, 0.91, 1.0]
    assert gate.paired_verdict(*runs(pattern)).verdict == "more"
    assert gate.paired_verdict(*runs(pattern * 2), max_pairs=10).verdict == "inconclusive"


def test_p99_fails_alone():
    assert gate.paired_verdict(*runs([1.0] * 5, [1.2, 1.21, 1.19, 1.2, 1.22])).verdict == "fail"
    assert gate.paired_verdict(*runs([1.0] * 5, [1.0, 1.0, 1.0, 1.0, 1.6])).verdict == "more"


def test_incorrect_run_fails():
    with pytest.raises(gate.GateStop, match="fail: incorrect"):
        gate.check_run(gate.Run("top10:or", qps=1, p99_ms=1, correct=0.99))
    with pytest.raises(gate.GateStop, match="fail: incorrect"):
        gate.check_run(gate.Run("top10:or", qps=1, p99_ms=1, status="unsupported"))
    gate.check_run(gate.Run("top10:or", qps=1, p99_ms=1))


def test_steady_insert_check():
    matches = {1, 2, 3, 4}
    assert not gate.steady_insert_ok([1, 2, 9], matches)
    assert gate.steady_insert_ok([3, 1, 2], matches)


def test_min_duration():
    t = [0.0]

    def one_pass():
        t[0] += 0.5  # 302 queries in half a second

    assert gate.timed_passes(one_pass, min_s=10.0, clock=lambda: t[0]) == 20


def test_machine_check_discards():
    out = {
        "sysctl -n kern.memorystatus_vm_pressure_level": "1",
        "sysctl vm.swapusage": "vm.swapusage: total = 2048.00M  used = 100.00M  free = 1948.00M  (encrypted)",
        gate.VM_MEMINFO: "MemTotal: 8000000 kB\nSwapTotal:  4000000 kB\nSwapFree:  3900000 kB\n",
    }
    ok, state = gate.machine_ok(None, sh=lambda cmd: out[cmd])
    assert ok
    out[gate.VM_MEMINFO] = "SwapTotal:  4000000 kB\nSwapFree:  2800000 kB\n"  # VM swap grew past the tolerance
    ok, _ = gate.machine_ok(state, sh=lambda cmd: out[cmd])
    assert not ok
    out["sysctl -n kern.memorystatus_vm_pressure_level"] = "4"
    assert not gate.machine_ok(None, sh=lambda cmd: out[cmd])[0]


def test_pair_order_alternates():
    assert gate.pair_order(0) == ("baseline", "candidate")
    assert gate.pair_order(1) == ("candidate", "baseline")


def test_cold_has_no_warmup():
    assert gate.steps("cold:rm") == gate.steps("cold:restart")
    steps = gate.steps("cold:restart")
    assert "warmup" not in steps and steps.index("restart") < steps.index("timed")
    assert gate.steps("top10:or")[:1] == ["warmup"]


def test_size_build():
    assert gate.size_build_verdict(100, 103, [10.0] * 3, [10.0] * 3) == "fail"
    assert gate.size_build_verdict(100, 101, [10.0] * 3, [10.2] * 3) == "pass"
    assert gate.size_build_verdict(100, 101, [10.0] * 3, [10.6] * 3) == "fail"
