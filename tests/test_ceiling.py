"""The publication ceiling's run identities, the reader rows and the registry (Task 10 files list; Codex findings 12 and 13): the ceiling is
judged from identified runs summed once each, for the stage the evidence holds, never from one member's stored decision; a passing first stage
never stands in for an incomplete second one."""

import dataclasses
import json

import pytest
import test_writepath as tw

from bench import summary, tuples

DIG, K0, ON = tw.DIG, tw.K0, True
D = tuples.Tuple(ON, ON, ON, 8.0)  # a merge-on tuple
ROW = tuples.ROW["publish_busy_rate"]
N1, N2 = tuples.stages(ROW)


def runs_for(reps, events_in=None, exposure=50):
    """Identified runs for repetitions `reps`: each identity carries `exposure` publications, and `events_in` {identity index: events}."""
    out = []
    for i, rid in enumerate(r for r in tuples.ceiling_runs(D, max(reps), DIG.release) if r.repetition in reps):
        out.append((rid, (events_in or {}).get(i, 0), exposure))
    return out


def add(ev, runs, t=D):
    for rid, events, exposure in runs:
        pair = ((0, 0), (events, exposure))
        ev.add(tuples.Member(digests=tuples.member_digests(DIG, ROW.build, "self"), settings=tuples.settings_of(t, threshold=ROW.threshold), workload=rid.workload,
                             seed=rid.seed, baseline="self", fsync=rid.fsync, role="candidate", tuple_=t, row=ROW.name, pairs=(pair,),
                             decision=tuples.decide(ROW, [pair]), run_id=rid))


def evidence_with(runs):
    """An evidence set where D and its control are otherwise eligible; D's ceiling members are `runs`."""
    ev = tuples.Evidence(DIG)
    tw.preserved(ev)
    for r in tuples.ROWS:  # everything D needs but the ceiling
        if r.kind == "ceiling":
            continue
    tw.judge(ev, D, rows=[r.name for r in tuples.ROWS if r.kind != "ceiling"])
    tw.every_other(ev, [D])
    add(ev, runs)
    return ev


def test_declared_identities_pass_and_choose_picks_the_tuple():
    ev = evidence_with(runs_for(range(1, N1 + 1)))
    c = tw.settle(ev)
    assert isinstance(c, tuples.Choice) and c.default == D
    d = tuples.ceiling_decision(ev, D, ROW)
    assert d.verdict == "pass" and d.n == N1 and d.U == 0.0


def test_n1_then_an_overlapping_n2_counts_each_identity_once():
    # n1's identities carry 1,200 publications and no give-up; n2's others the same and 27 give-ups: 27 / 2,400 = 0.01125 fails
    ev = evidence_with(runs_for(range(1, N1 + 1)))
    add(ev, runs_for(range(1, N1 + 1)))  # the n2 append repeats n1's identities, same counters: still once each
    add(ev, runs_for(range(N1 + 1, N2 + 1), {0: 27}))
    d = tuples.ceiling_decision(ev, D, ROW)
    assert d.n == N2 and d.verdict == "fail" and d.m == pytest.approx(27 / 2400)
    assert tw.settle(ev).default != D  # summing every member would give 27 / 3,600 and pass


def test_a_duplicate_run_counts_once_and_a_disagreeing_one_is_refused():
    ev = evidence_with(runs_for(range(1, N1 + 1)))
    add(ev, runs_for(range(N1 + 1, N2 + 1), {0: 27}))
    add(ev, runs_for(range(N1 + 1, N1 + 2), {0: 27}))  # one repetition's identities appended twice
    assert tuples.ceiling_decision(ev, D, ROW).verdict == "fail"
    bad = runs_for(range(1, 2))
    rid, _, exposure = bad[0]
    add(ev, [(rid, 5, exposure)])
    with pytest.raises(ValueError, match=r"two records of run RunId\(workload='writes', variant='goal'"):
        tuples.ceiling_decision(ev, D, ROW)


def test_a_passing_n1_never_stands_in_for_an_incomplete_n2():
    """Finding 13: n1 passes, n2's runs are adverse but one identity is missing: the second stage is being judged, so the row is missing,
    not the passing first stage's decision."""
    runs2 = runs_for(range(N1 + 1, N2 + 1), {0: 60})
    ev = evidence_with(runs_for(range(1, N1 + 1)) + runs2[:-1])
    assert tuples.ceiling_decision(ev, D, ROW) is None
    c = tw.settle(ev)
    assert isinstance(c, tuples.NeedJudging) and (D, "candidate") in c.tuples
    add(ev, runs2[-1:])  # the last identity arrives: now it fails
    assert tuples.ceiling_decision(ev, D, ROW).verdict == "fail"


def test_a_missing_workload_is_missing_not_a_pass():
    runs = [r for r in runs_for(range(1, N1 + 1)) if r[0].variant != "autovacuum"]
    ev = evidence_with(runs)
    assert tuples.ceiling_decision(ev, D, ROW) is None
    c = tw.settle(ev)
    assert isinstance(c, tuples.NeedJudging) and any(t == D for t, _ in c.tuples)
    # the release readers' runs read backend_merges too, so they are declared (finding 13)
    assert {(s.workload, s.variant) for s in tuples.CEILING_RUNS} >= {("reader_release", "empty"), ("reader_release", "pressure")}


def test_both_fsync_settings_are_needed_and_sum_together():
    no_on = [r for r in runs_for(range(1, N1 + 1)) if not (r[0].variant == "goal" and r[0].fsync)]
    ev = evidence_with(no_on)
    assert tuples.ceiling_decision(ev, D, ROW) is None
    # give-ups in fsync-on runs alone count against both settings' publications summed
    on = [(rid, 20 if (rid.variant == "goal" and rid.fsync and rid.repetition == 1) else 0, 50) for rid, _, _ in runs_for(range(1, N1 + 1))]
    ev = evidence_with(on)
    d = tuples.ceiling_decision(ev, D, ROW)
    assert d.m == pytest.approx(20 / (6 * N1 * 50)) and d.verdict == "fail"


def test_an_amended_limit_is_applied_to_the_sums_and_other_builds_are_left_out():
    ev = evidence_with(runs_for(range(1, N1 + 1)))
    add(ev, runs_for(range(N1 + 1, N2 + 1), {0: 27}))
    assert tuples.ceiling_decision(ev, D, ROW).verdict == "fail"
    d = tuples.ceiling_decision(ev, D, ROW, [tuples.Amendment("publish_busy_rate", 0.02)])
    assert d.verdict == "pass" and d.L == 0.02
    other = dataclasses.replace(DIG, release="r2")  # another release package's runs carry its build: its identities are then missing
    ev2 = tuples.Evidence(DIG)
    for rid, e, x in runs_for(range(1, N1 + 1)):
        pair = ((0, 0), (e, x))
        ev2.add(tuples.Member(digests=tuples.member_digests(other, ROW.build, "self"), settings=tuples.settings_of(D), workload=rid.workload, seed=rid.seed, baseline="self",
                              fsync=rid.fsync, role="candidate", tuple_=D, row=ROW.name, pairs=(pair,), decision=tuples.decide(ROW, [pair]),
                              run_id=dataclasses.replace(rid, build="r2")))
    assert tuples.ceiling_decision(ev2, D, ROW) is None


def test_zero_exposure_is_missing_and_the_ceiling_decision_is_the_one_pair():
    assert tuples.decide(ROW, [((0, 0), (0, 0))]).verdict == "invalid"
    assert tuples.decide(ROW, [((0, 0), (1, 100))]).verdict == "pass" and tuples.decide(ROW, [((0, 0), (2, 100))]).verdict == "fail"
    assert tuples.decide(ROW, [((0, 0), (1, 100))]).cost == "no cost" and tuples.decide(ROW, [((0, 0), (2, 100))]).cost == "cost"


def test_run_identity_round_trip(tmp_path):
    path = tmp_path / "ev.jsonl"
    ev = tuples.Evidence(DIG, path)
    runs = runs_for(range(1, N1 + 1))
    add(ev, runs)
    again = tuples.Evidence.load(path, DIG)
    assert {m.run_id for m in again.members} == {r for r, _, _ in runs} and len({m.run_id.variant for m in again.members}) == 5  # goal, autovacuum, mixed_readers, and the release readers' empty and pressure
    assert len(again.runs(D, ROW.name)) == len(runs) == 6 * N1
    assert all(m.run_id is not None for m in again.members) and json.loads(path.read_text().splitlines()[0])["run_id"]["variant"]
    # a member of any other row carries no identity
    ev.add(tw.member(K0, "vacuum_s", "preservation", "w0-reuse-off", False, [(1.0, 1.0)] * 5))
    assert tuples.Evidence.load(path, DIG).members[-1].run_id is None
    # one negative case per missing variant leaves the ceiling not known
    for variant in {r.variant for r in tuples.CEILING_RUNS}:
        ev2 = evidence_with([r for r in runs if r[0].variant != variant])
        assert tuples.ceiling_decision(ev2, D, ROW) is None, variant


def test_registry_control_rows_observers_and_reader_rows():
    assert tuples.CONTROL_ROWS[3:] == ["extending_reader_flush_p999", "extending_reader_flush_max", "reader_release_flush_p999", "reader_release_flush_max"]
    for n in tuples.CONTROL_ROWS[3:]:
        r = tuples.ROW[n]
        assert r.cls == "G" and r.limit is None and r.cases == tuples.READER_CASES and r.applies(K0) and not r.applies(D) and r.baseline == "w0"
    for pre, build in (("extending_reader", "measure"), ("reader_release", "release")):
        for x, base in (("p999_w0", "w0"), ("max_w0", "w0"), ("p999_control", "control"), ("max_control", "control")):
            r = tuples.ROW[f"{pre}_{x}"]
            assert r.build == build and r.baseline == base and r.applies(D) and not r.applies(K0) and r.name not in tuples.CONTROL_ROWS and r.cls == "G"
        assert tuples.ROW[f"{pre}_flush_p999"].build == build
    assert tuples.ROW["publish_busy_rate"].kind == "ceiling" and tuples.ROW["publish_busy_rate"].limit == 0.01 and tuples.ROW["publish_busy_rate"].baseline == "self"
    assert "publish_busy" in tuples.OUTCOMES and "publish_busy" not in tuples.ROW["outcome_p99"].cases and tuples.ROW["publish_busy_p99"].build == "measure"
    assert tuples.ROW["outcomes_deterministic"].kind == "zero" and tuples.ROW["cold_race_unlinked_bytes"].kind == "zero"
    assert tuples.ROW["mapped_cache_storage"].applies(K0)  # _always (C18)
    # the twins are needed for eligibility: a tuple missing one is not known, one at a time
    ev = evidence_with(runs_for(range(1, N1 + 1)))
    assert tw.settle(ev).default == D
    for name in ("reader_release_p999_w0", "reader_release_max_w0", "reader_release_p999_control", "reader_release_max_control", "reader_release_flush_p999",
                 "reader_release_flush_max"):
        ev2 = evidence_with(runs_for(range(1, N1 + 1)))
        ev2.members[:] = [m for m in ev2.members if not (m.row.startswith(name) and m.tuple_ in (D, tuples._control(D)))]
        assert not tuples.eligible(ev2, D), name


def test_ceiling_members_come_from_records_with_identities(tmp_path):
    rid = {"workload": "writes", "variant": "goal", "seed": 0, "fsync": False, "build": "r1", "repetition": 1}
    recs = [{"command": "writes", "run_id": rid, "merge_counters": {"merges": 380, "refused": 5, "publish_busy": 5}},
            {"command": "writes", "run_id": {**rid, "repetition": 2}, "merge_counters": {"merges": 10, "refused": 0, "publish_busy": 0}, "injected": True}]
    ms = summary.ceiling_members(recs, D, DIG)
    assert len(ms) == 1 and ms[0].pairs == (((0, 0), (5, 390)),) and ms[0].run_id.build == "r1"
    with pytest.raises(ValueError, match="run_id"):
        summary.ceiling_members([{"command": "writes", "merge_counters": {}}], D, DIG)
    assert all(row.kind != "ceiling" for row in tuples.ROWS if summary.members([], [], D, role="candidate", baseline="w0-reuse-off", digests=DIG, rows=[row.name]))


def test_storage_row_reads_the_largest_session_and_a_missing_session_is_missing():
    rec = {"command": "disk", "binary": "w0m", "mapped_sessions": {"writer": [10], "reader": [50], "vacuum": [20]}, "settings": [["max_mutable_segment_size", str(tuples.MIN_THRESHOLD)]]}
    row = tuples.ROW["mapped_cache_storage"]
    assert summary.observe([rec], row)["mapped_cache_storage"].value == 50  # the reader's, not the writer's last (10)
    rec2 = {**rec, "mapped_sessions": {"writer": [10], "reader": [], "vacuum": [20]}}
    got = summary.observe([rec2], row)["mapped_cache_storage"]
    assert got.value is None and not got.valid
