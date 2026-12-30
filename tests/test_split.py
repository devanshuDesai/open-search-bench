"""bench.split without a server: its statements, what it reads from a plan, and its rules."""

import json

import pytest

from bench import split


def scan(rows, blocks, skipped, segments=1, keys="score DESC", **more):
    return {"Node Type": "Custom Scan", "Custom Plan Provider": "bitbm25", "Sort Keys": keys, "Segments": segments,
            "Rows Scored": rows, "Blocks Scored": blocks, "Blocks Skipped By Bound": skipped, **more}


def plan(*scans, top="Merge Append"):
    return [{"Plan": {"Node Type": "Limit", "Plans": [{"Node Type": top, "Plans": list(scans)}]}}]


def test_work_sums_every_scan():
    got = split.work(plan(scan(5, 2, 70), scan(7, 3, 60, segments=2)))
    assert got == {"rows": 12, "blocks": 5, "skipped": 130, "segments": 3}


def test_work_refuses_a_plan_that_sorts_or_reads_out_of_order():
    with pytest.raises(split.Stop, match="Sort"):
        split.work(plan(scan(5, 2, 70), top="Sort"), ordered=True)
    with pytest.raises(split.Stop, match="score order"):
        split.work(plan(scan(5, 2, 70, keys=None)), ordered=True)
    with pytest.raises(split.Stop, match="no bitbm25 scan"):
        split.work([{"Plan": {"Node Type": "Seq Scan"}}])
    assert split.work(plan(scan(5, 2, 70, keys=None)))["rows"] == 5  # a count needs no order


def test_work_needs_the_engines_counters():
    s = scan(5, 2, 70)
    del s["Rows Scored"]
    with pytest.raises(split.Stop, match="Rows Scored"):
        split.work(plan(s), ordered=True)


def test_merge_keeps_the_best_ten_of_every_shard():
    a, b = [(k, 20.0 - k) for k in range(10)], [(100 + k, 19.5 - k) for k in range(10)]
    got = split.merge([a, b])
    assert len(got) == 10 and got[:4] == [(0, 20.0), (100, 19.5), (1, 19.0), (101, 18.5)]


def test_share_counts_ties_with_the_tenth_score_as_right():
    whole = [(k, 10.0 - k) for k in range(9)] + [(9, 1.0), (10, 1.0), (11, 0.5)]
    assert split.share([(k, 0.0) for k in range(9)] + [(10, 0.0)], whole) == 1.0
    assert split.share([(k, 0.0) for k in range(9)] + [(11, 0.0)], whole) == 0.9
    assert split.share([], []) == 1.0
    assert split.share([(1, 0.0)], [(1, 3.0), (2, 2.0)]) == 0.5  # fewer than ten match


def test_same_scores_ignores_the_order_of_ties_only():
    split.same_scores([(1, 2.0), (2, 1.0)], [(3, 2.0), (2, 1.0)], "shared", "a OR b")
    with pytest.raises(split.Stop, match="shared.*a OR b"):
        split.same_scores([(1, 2.0), (2, 1.0)], [(1, 2.0), (2, 0.9)], "shared", "a OR b")
    with pytest.raises(split.Stop):
        split.same_scores([(1, 2.0)], [(1, 2.0), (2, 0.9)], "shared", "a OR b")


def test_texts_are_or_and_and_of_the_corpus_queries(tmp_path):
    lines = [{"kind": "or", "terms": ["a", "b"]}, {"kind": "and", "terms": ["a", "b"]}, {"kind": "phrase", "terms": ["a", "b"]}, {"kind": "or", "terms": ["c"]}]
    (tmp_path / "queries.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    assert split.texts(tmp_path) == {"or": ["a OR b", "c"], "and": ["a b"]}


def test_every_table_has_the_same_index_but_for_its_segments():
    assert split.index("split_whole") == "CREATE INDEX split_whole_i ON split_whole USING bitbm25 (body, r) WITH (tokenizer = 'whitespace')"
    assert split.index("split_shared_8", 8) == (
        "CREATE INDEX split_shared_8_i ON split_shared_8 USING bitbm25 (body, r) WITH (tokenizer = 'whitespace', partition_by = 'r', target_segment_count = 8)")


def test_per_query_time_sums_the_shards_and_takes_the_slowest():
    # two shards, two passes over three texts
    got = split.times([[1.0, 2.0, 3.0, 1.0, 2.0, 5.0], [4.0, 1.0, 1.0, 2.0, 1.0, 1.0]], n=3)
    assert got["total_ms"] == pytest.approx((4.0 + 3.0 + 5.0) / 3)  # mean over texts of the passes' mean sum
    assert got["slowest_ms"] == pytest.approx((3.0 + 2.0 + 4.0) / 3)


def test_verdict_needs_every_round_and_five_percent():
    base = [1.0] * 5
    assert split.verdict([1.2] * 5, base) == "slower"
    assert split.verdict([0.8] * 5, base) == "faster"
    assert split.verdict([1.04] * 5, base) == split.NO_DIFFERENCE
    assert split.verdict([1.2, 1.2, 1.2, 1.2, 0.9], base) == split.NO_DIFFERENCE
    assert split.verdict([1.2] * 4, [1.0] * 4).startswith("not judged")


def test_arms_rotate_so_none_always_runs_first():
    names = ["whole", "shared", "apart"]
    assert [split.rotated(names, n)[0] for n in range(4)] == ["whole", "shared", "apart", "whole"]


def test_shards_must_be_two_or_more_and_rounds_judgeable():
    assert split.parse_args(["--dsn", "x", "--data", "d"]).shards == [8, 32, 128]
    assert split.parse_args(["--dsn", "x", "--data", "d", "--shards", "4,16"]).shards == [4, 16]
    for bad in ("1", "0,8", "x", "2000"):
        with pytest.raises(SystemExit):
            split.parse_args(["--dsn", "x", "--data", "d", "--shards", bad])
    with pytest.raises(SystemExit):
        split.parse_args(["--data", "d"])  # neither a server nor a container
    with pytest.raises(SystemExit):
        split.parse_args(["--docker", "--data", "d"])  # the image's commit is checked


def test_the_container_is_removed_and_the_lock_freed_when_the_run_fails(monkeypatch, tmp_path):
    from bench import competitors

    seen = []

    class Box:
        def __init__(self, engine, commit, run, settings):
            self.image, self.settings = f"{engine.name}:{commit}", settings

        def up(self):
            seen.append("up")

        def ready(self):
            seen.append("ready")

        def dsn(self, db):
            return f"dsn/{db}"

        def down(self):
            seen.append("down")

    def failing(dsn, a, out, save):
        seen.append(dsn)
        raise split.Stop("no")

    monkeypatch.setattr(competitors, "Container", Box)
    monkeypatch.setattr(competitors, "check", lambda engines, commit, run: seen.append(commit))
    monkeypatch.setattr(split, "run", failing)
    a = split.parse_args(["--docker", "--commit", "42c28425", "--data", "d", "--server-setting", "work_mem=64MB"])
    out = {}
    with pytest.raises(split.Stop):
        split.docker(a, out, lambda: None, lock=tmp_path / "lock", quiet=tmp_path / "quiet")
    assert seen == ["42c28425", "up", "ready", "dsn/bench", "down"]
    assert out == {"image": "pg_search:42c28425", "settings": ["work_mem=64MB", "max_wal_size=16GB"]}
    assert not (tmp_path / "lock").exists()


class Vacuums:
    """A connection whose table has every page all-visible after `needed` vacuums."""

    def __init__(self, needed):
        self.needed, self.done = needed, 0

    def execute(self, sql, params=None):
        self.done += sql.startswith("VACUUM")
        self.row = (0 if self.done >= self.needed else 21,)
        return self

    def fetchone(self):
        return self.row


def test_vacuums_until_no_page_is_left_unmarked():
    # 21 of 25,504 pages left unmarked made counts five times slower: 99% isn't enough
    c = Vacuums(3)
    split.settle(c, "t", wait_s=0)
    assert c.done == 3
    with pytest.raises(split.Stop, match="t: 21 pages"):
        split.settle(Vacuums(99), "t", wait_s=0)


class Clock:
    """An arm whose statements all take `ms`; it notes what it was asked."""

    def __init__(self, name, ms, asked):
        self.name, self.ms, self.asked = name, ms, asked

    def timed(self, what, qs, passes):
        self.asked.append((self.name, what, passes))
        return [[self.ms] * len(qs) * passes]


def test_counts_are_a_control_one_pass_and_not_twice_through_the_parent():
    asked = []
    on = {n: Clock(n, ms, asked) for n, ms in (("whole", 1.0), ("apart", 2.0), ("parent, global", 3.0))}
    got = split.timings(on, {"or": ["a", "b"], "and": ["a"]}, rounds=5)
    assert ("parent, global", "count", 1) not in asked and ("apart", "count", 1) in asked and ("apart", "count", split.PASSES) not in asked
    assert asked.count(("apart", "top", split.PASSES)) == 2 * 5 and asked.count(("apart", "top", 1)) == 2  # five rounds, one pass not kept
    assert set(got["count or"]) == {"whole", "apart"}
    assert got["top10 or"]["apart"]["total_ms"] == [2.0] * 5 and got["top10 or"]["apart"]["total, against whole"] == "slower"
