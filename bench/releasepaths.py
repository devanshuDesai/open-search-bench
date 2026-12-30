"""The per-task release check's cases (bitbm25 write-path plan, Task 10 Step 4; `writepath.py
release_paths --case C`): each path Task 10 touches, timed on a release build, one call one run.

A release build has no measure functions, so a case reads what a run does from the public JSON
(`bitbm25.index_info`, `backend_flushes`, `backend_merges`) and `pg_relation_size`, read outside the
timing; `index_info`, which opens every segment's cache file, on the command's observer session
(`Observer`), never in a session that runs a timed statement (review M7). Every case states its path-validity contract (Codex finding 17) and enforces it on both
sides' runs: a path whose precondition or outcome can't be shown is `invalid`, never a pass.

The contracts, one per case:
- `insert`: a fresh index (no free pages, no flush, no merge: the pending list only); every
  statement grows the file by 0 pages (`tail`) or exactly 1 (`new_page`), and the run ends with no
  flush, no segment and the generation unchanged;
- `flush_small`, `flush_large`: each flushing statement (a statement whose `backend_flushes` delta
  is 1) adds exactly one segment, and the pages its bytes fill (`segments.bytes` delta over the
  page's capacity) are 1-8 or over 64;
- `pending_flush_overflow`: the pending list holds over 1,000 pages of bytes before the flushing
  statement and no rows after, and one segment was added;
- `vacuum_noop`: segments (count, bytes, rows' exclusions), claims and the pending list don't change over the timed VACUUM. The
  plan's "generation unchanged" is wrong for t9: every cleanup runs two swaps (vacuum.rs:128-140 at 92be82e), one of which advances
  the generation, so the generation delta is recorded (pertask ledgers it beside the baseline's) and not required to be 0;
- `bulk_delete_warm`, `bulk_delete_cold`: on a fresh fixture each repetition, `segments.excluded`
  rises by exactly the deleted rows with the segment count unchanged (no rewrite took the
  exclusions); cold also has its cache files removed after the settings were read, and 1,000 pending
  rows that the VACUUM flushes.

A quantile p needs at least 10 / (1 - p) observations per run and per split (`MIN_OBS`): p50 20,
p99 1,000, p999 10,000 (R28's missing, finding 15). A run below that, in any split, is invalid; the
fixture repeats inside the run until it has them (or its cap says invalid).
"""

import math
import os
import re
import time

from . import tuples, writepath_rows, writes

MIN_OBS = {"p50": 20, "p99": 1000, "p999": 10_000}  # 10 / (1 - p), exact integers
# the highest quantile each split of each case must support (pertask.PATHS repeats these; a test holds them equal)
NEED: dict[str, dict[str, str]] = {
    "insert": {"tail": "p99", "new_page": "p99"},
    "flush_small": {"flush": "p99"},
    "flush_large": {"flush": "p99"},
    "pending_flush_overflow": {"flush": "p50"},
    "vacuum_noop": {"vacuum": "p50"},
    "bulk_delete_warm": {"vacuum": "p50"},
    "bulk_delete_cold": {"vacuum": "p50"},
    "flush_concurrent": {"flush": "p99"},
    "vacuum_merge": {"vacuum": "p50"},
    "vacuum_reclaim": {"vacuum": "p50"},
    "vacuum_recycle": {"vacuum": "p50"},
    "cold_race": {"query": "p99"},
    "recovered_repair": {"first_insert": "p50", "first_query": "p50"},
    "merge_on": {"merged": "p99", "not_merged": "p99"},
    "flush_fragmented": {"flush": "p99"},
    "fragmented_in_flight": {"flush": "p99", "query": "p999"},
    "aftermath": {"flush": "p99", "query": "p999", "vacuum": "p50"},
}
CASES: dict = {}
BLOCK = 8192


def case(name: str):
    def reg(fn):
        CASES[name] = fn
        return fn

    return reg


def params(name: str | None, smoke: bool) -> dict:
    """The case's sizes, full and smoke. `need` is each split's observation count the fixture runs
    until it has (the quantile's minimum), `cap` the statements after which it gives up (invalid)."""
    if name is None:
        return {}
    if name == "insert":
        # the fixture repeats `reps` times in the run (a fresh index each): each repetition reaches `need` of both outcomes, so the run
        # has reps x need of each, and its p99 is over 30,000 statements, not the 1,000 minimum: at 10 repetitions a run's p99 moved
        # 5-15% with one episode of the machine's; 30 keep the run's WAL (about 25 segments) under a checkpoint (Task 10 U9)
        return {"need": {"tail": 30, "new_page": 30} if smoke else {"tail": 1000, "new_page": 1000}, "reps": 2 if smoke else 30,
                "cap": 1_500 if smoke else 15_000, "words": 440, "pool": 400 if smoke else 2000, "warmup": 20 if smoke else 200,
                "wal_segments": 2 if smoke else 32}  # a run writes about 25 segments
    if name in ("flush_small", "flush_large"):
        small = name == "flush_small"
        # flush_small writes about 26 WAL segments a run, made before it; flush_large writes several GB, more than making them
        # first would be worth (Task 10 U9)
        return {"need": {"flush": (20 if small else 3) if smoke else 1000}, "cap": (40_000 if smoke else 400_000) if small else (30_000 if smoke else 5_000_000),
                "threshold": tuples.MIN_THRESHOLD if small else 2_621_440, "words": 160, "pool": 400 if smoke else (2000 if small else 20_000),
                "pages": (1, 8) if small else (65, None), "wal_segments": (2 if smoke else 32) if small else 0}
    if name == "pending_flush_overflow":
        return {"need": {"flush": 20 if smoke else 40}, "batch": 50, "pool": 400 if smoke else 2000, "words": 440, "min_pages": 1000, "margin": 1.1}
    if name == "vacuum_noop":
        # a no-op VACUUM takes about 85 us, and its level moves 2-3% with the server start and with the machine's state over seconds,
        # so the run's 80,000 are spread over 40 starts of 2,000 (about 20 s); each start warms up first, since the first ~400
        # VACUUMs after the setup ran up to 120 us (Task 10 U9)
        return {"need": {"vacuum": 20 if smoke else 80_000}, "rows": 2_000 if smoke else 20_000, "warmup": 2 if smoke else 500, "check_every": 5 if smoke else 100,
                "starts": 1 if smoke else 40}
    if name in ("bulk_delete_warm", "bulk_delete_cold"):
        # 180 repetitions (about 75 s) outlast a slow stretch of the machine (Task 10 U9)
        # the table unkeyed: a primary key's btree is VACUUMed in the timed statement too, core's work and its slow mode
        # (test_bulk_delete_tables_have_no_btree)
        return {"need": {"vacuum": 20 if smoke else 180}, "rows": 2_000 if smoke else 10_000, "deleted": 10, "pending": 1000, "key": False}
    if name == "flush_concurrent":
        return {"need": {"flush": 30 if smoke else 1000}, "sessions": 4, "threshold": tuples.MIN_THRESHOLD, "words": 160, "pool": 400 if smoke else 2000,
                "cap": 40_000 if smoke else 1_500_000, "pages": (1, 8)}
    if name == "vacuum_merge":
        return {"need": {"vacuum": 20 if smoke else 40}, "segments": 6, "threshold": tuples.MIN_THRESHOLD, "words": 160, "pool": 400}
    if name == "merge_on":
        # a fixed number of flushing statements, so W0's run (the same schedule) covers every ordinal HEAD's classes use; each class needs
        # `need` of them (p99), so `flushes` is several times that
        return {"need": {"merged": 20 if smoke else 1000, "not_merged": 20 if smoke else 1000}, "flushes": 120 if smoke else 4000, "threshold": tuples.MIN_THRESHOLD,
                "words": 160, "pool": 400 if smoke else 2000}
    if name == "recovered_repair":
        return {"need": {"first_insert": 20 if smoke else 24, "first_query": 20 if smoke else 24}, "threshold": 1_048_576, "words": 160, "pool": 400, "rows": 2000,
                "min_gap": 8, "tries": 6}
    if name == "cold_race":
        # a rep is one cold start: two segments, no cache file, `readers` new backends and a VACUUM released together; the
        # p99 is over every reader's first query, so `reps` x `readers` of them
        return {"need": {"query": 40 if smoke else 1000}, "readers": 8, "reps": 5 if smoke else 125, "threshold": tuples.MIN_THRESHOLD, "words": 160, "pool": 400,
                "min_raced": 0.9}
    if name == "vacuum_recycle":
        return {"need": {"vacuum": 20 if smoke else 40}, "segments": 6, "threshold": tuples.MIN_THRESHOLD, "words": 160, "pool": 400, "pages": (1, 8)}
    if name in ("vacuum_reclaim", "aftermath", "fragmented_in_flight"):
        return {"need": {"vacuum": 20 if smoke else 24, "flush": 40 if smoke else 1000, "query": 400 if smoke else 10_000}, "threshold": 1_048_576 if smoke else 2_621_440,
                "words": 160, "pool": 400 if smoke else 4000, "cancel": 100 if name == "aftermath" else 8, "want_claims": 1 if name == "aftermath" else 8, "cancel_cap": 200, "rows": 2000 if smoke else 20_000,
                "segments": 400 if smoke else 2800, "min_segments": 400 if smoke else 2800, "min_free_runs": 150 if smoke else 1400, "frag_threshold": tuples.MIN_THRESHOLD, "pages": (1, 8)}
    if name == "flush_fragmented":
        # each flush leaves one run of pending pages (a run serves one or two flushes), so 2,400 leave runs enough for 1,000 timed flushes and the fragmentation lasts the interval
        return {"need": {"flush": 30 if smoke else 1000}, "segments": 400 if smoke else 2400, "min_segments": 400 if smoke else 2400, "min_free_runs": 150 if smoke else 1100, "threshold": tuples.MIN_THRESHOLD,
                "words": 160, "pool": 400 if smoke else 2000, "cap": 60_000 if smoke else 600_000, "pages": (1, 8)}
    raise KeyError(name)


# ---- what a run reads outside its timing ----

SIZE_FLUSHES = "SELECT bitbm25.backend_flushes(), pg_relation_size(%s::regclass)"
SIZE = "SELECT pg_relation_size(%s::regclass)"
INFO = "SELECT i FROM bitbm25.index_info(%s::regclass) AS i"
INSERT = "INSERT INTO {t} (id, body) VALUES (%s, %s)"


def blocks(c, idx: str) -> int:
    return int(c.execute(SIZE, [idx], prepare=True).fetchone()[0]) // BLOCK


class Observer:
    """The command's own session for the index's public state. `index_info` opens every segment's cache file, so read in a session
    that runs a timed statement it would map the inputs that statement then finds warm (review M7): no timed statement runs here,
    and `snap` reads through nothing else. Connected on first use, and again after `reset` (a server restart)."""

    def __init__(self, ctx):
        self.ctx, self._c = ctx, None

    def execute(self, sql: str, args=None):
        if self._c is None:
            self._c = self.ctx.connect("rp-observer")
        return self._c.execute(sql, args)

    def reset(self) -> None:
        self._c = None


def snap(o: Observer, idx: str) -> dict:
    """The index's public state, read on the observer: generation, segments, pending list, claims, cache files, and where index_info
    carries them (head) the metapage's blocks and the free list's runs (fix 1) and its claims by owner kind (fix 4)."""
    if not isinstance(o, Observer):
        raise TypeError(f"snap reads index_info on the command's observer session (ctx.observer()), never on a {type(o).__name__}")
    i = o.execute(INFO, [idx]).fetchone()[0]
    return {"generation": i["generation"], "segments": i["segments"]["count"], "seg_bytes": i["segments"]["bytes"], "excluded": i["segments"]["excluded"],
            "seg_rows": i["segments"]["rows"], "pending_rows": i["pending"]["rows"], "pending_bytes": i["pending"]["bytes"], "claims": i["metapage"]["claims"],
            "capacity": i["metapage"]["capacity"], "cache_files": i["cache"]["files"], "meta_blocks": i["metapage"].get("blocks"),
            "meta_free_runs": i["metapage"].get("free_runs"), "owners": i["metapage"].get("claims_by_owner")}


def gap_source(binary: str, s: dict) -> str:
    """What recovered_repair judges its gap against: `meta` (the metapage's `blocks`, where index_info carries it: head, fix 1) or `file`
    (the file's length before the truncation: t9, whose index_info has no blocks). A head build without the column is refused."""
    if s["meta_blocks"] is not None:
        return "meta"
    if binary in writes.T9_KINDS:
        return "file"
    raise SystemExit(f"recovered_repair on {binary} judges the gap against index_info's metapage.blocks (fix 1), which this build's index_info lacks")


def free_runs_source(binary: str, s: dict, case: str = "this case") -> str:
    """What a release record shows the free list by (finding 17): `meta` (index_info's metapage.free_runs, its run count: head, fix 1)
    or `file` (t9, whose index_info has none: the file's size alone, as before). A head build without the key is refused."""
    if s["meta_free_runs"] is not None:
        return "meta"
    if binary in writes.T9_KINDS:
        return "file"
    raise SystemExit(f"{case} on {binary} reads the free runs from index_info's metapage.free_runs (fix 1), which this build's index_info lacks")


def abandoned_source(binary: str, s: dict) -> str:
    """How the claim cases count the claims dead writers abandoned: `owner_kind` (index_info's metapage.claims_by_owner, its ended
    count: the claims whose owner's transaction ended, which VACUUM reclaims; head, Task 10 fix 4) or `deltas` (t9, whose index_info
    has no kinds: each cancelled statement's own claim delta, summed). A head build without the key is refused."""
    if s["owners"] is not None:
        return "owner_kind"
    if binary in writes.T9_KINDS:
        return "deltas"
    raise SystemExit(f"the claim cases on {binary} count abandoned claims by index_info's metapage.claims_by_owner (Task 10 fix 4), which this build's index_info lacks")


def pool(n: int, words: int, seed: int) -> list[str]:
    """`n` documents, the same for the same seed: a run cycles through them (both sides, one order)."""
    return writepath_rows.rows("english", n, seed=seed, words=words)


class Run:
    """One run's observations by split, its evidence and its problems (any one makes it invalid)."""

    def __init__(self, ctx, name: str):
        self.ctx, self.name, self.p = ctx, name, ctx.p
        self.splits = dict(NEED[name])  # the splits the run must fill, with the quantile each supports
        self.us: dict[str, list[float]] = {s: [] for s in self.splits}
        self.evidence: dict = {}
        self.problems: list[str] = []

    @staticmethod
    def timed(c, sql: str, args=None) -> float:
        s = time.perf_counter_ns()
        c.execute(sql, args, prepare=True) if args is not None else c.execute(sql)
        return (time.perf_counter_ns() - s) / 1000

    def record(self) -> dict:
        problems = list(self.problems)
        for split in self.splits:
            need = self.p["need"][split] * (self.p["reps"] if self.name == "insert" else 1)
            if len(self.us[split]) < need:
                problems.append(f"undersized: {len(self.us[split])} observations in split {split}, {need} needed")
        rec = {"case": self.name, "splits": self.us, "evidence": self.evidence, "need": self.p["need"], "min_obs": {s: MIN_OBS[q] for s, q in self.splits.items()}}
        problems += check(rec)
        rec["problems"] = problems
        rec["invalid"] = "; ".join(dict.fromkeys(problems)) or None
        return rec


# ---- the contracts as checks over a record (the run's own and pertask's) ----


def check(rec: dict) -> list[str]:
    """The case's path-validity contract over its record: what each statement's evidence must show."""
    if rec.get("case") == "reader_release":  # readerpaths' own (it adds the case to the problems itself)
        return []
    fn = CHECKS.get(rec.get("case"))
    return fn(rec) if fn else [f"no contract for case {rec.get('case')!r}"]


def _check_insert(rec: dict) -> list[str]:
    reps, out = rec["evidence"]["reps"], []
    if sum(r["new_page_growth"] for r in reps) != len(rec["splits"]["new_page"]):
        out.append("new_page statements and the file's growth disagree")
    for k, e in enumerate(reps):
        if e["other_growth"]:
            out.append(f"repetition {k}: {e['other_growth']} statements grew the file by other than 0 or 1 page")
        elif e["growth_blocks"] != e["new_page_growth"]:
            out.append(f"repetition {k}: the file grew {e['growth_blocks']} pages over {e['new_page_growth']} new_page statements")
        if e["flushes"] != 0 or e["segments"] != 0 or e["generation_delta"] != 0:
            out.append(f"repetition {k}: the pending list alone must be exercised: {e['flushes']} flushes, {e['segments']} segments, generation +{e['generation_delta']}")
        if e["start"]["segments"] != 0 or e["start"]["pending_rows"] != 0:
            out.append(f"repetition {k}: not a fresh index: {e['start']}")
        if e["pending_rows"] != e["statements"]:
            out.append(f"repetition {k}: pending.rows {e['pending_rows']} != {e['statements']} statements")
    return out[:3]


def _check_flush(rec: dict) -> list[str]:
    lo, hi = rec["evidence"]["pages_range"]
    flushes, out = rec["evidence"]["flushes"], []
    if rec["evidence"].get("multi_flush"):
        out.append(f"{rec['evidence']['multi_flush']} statements flushed more than once")
    if len(flushes) != len(rec["splits"]["flush"]):
        out.append("a flushing statement without its evidence")
    bad = [f for f in flushes if f["segments_delta"] != 1 or f["pages"] < lo or (hi is not None and f["pages"] > hi)]
    if bad:
        out.append(f"{len(bad)} of {len(flushes)} flushes outside the contract (one segment of {lo}-{hi or 'any'} pages): first {bad[0]}")
    return out


def _check_overflow(rec: dict) -> list[str]:
    reps, out = rec["evidence"]["reps"], []
    for k, r in enumerate(reps):
        if r["pending_bytes_before"] <= r["min_pages"] * r["block"]:
            out.append(f"repetition {k}: pending.bytes {r['pending_bytes_before']} not over {r['min_pages']} pages")
        if r["pending_rows_after"] != 0 or r["segments_delta"] != 1 or r["flushes"] != 1:
            out.append(f"repetition {k}: pending.rows {r['pending_rows_after']} after, {r['segments_delta']} segments added, {r['flushes']} flushes")
    return out[:3]


def _check_noop(rec: dict) -> list[str]:
    bad = [r for r in rec["evidence"]["reps"] if r["segments_delta"] or r["bytes_delta"] or r["excluded_delta"] or r["pending_rows"] or r["claims_delta"]]
    return [f"{len(bad)} VACUUMs changed the index (a no-op cleanup leaves segments, exclusions, claims and the pending list alone): first {bad[0]}"] if bad else []


def _check_bulk(rec: dict) -> list[str]:
    cold, out = rec["evidence"]["cold"], []
    for k, r in enumerate(rec["evidence"]["reps"]):
        if r["excluded_delta"] != r["deleted"] or r["segments_delta"] != (1 if cold else 0):
            out.append(f"repetition {k}: excluded +{r['excluded_delta']} for {r['deleted']} deleted rows, segments {r['segments_delta']:+d}")
        if cold and (r["pending_rows_before"] != r["pending"] or r["pending_rows_after"] != 0):
            out.append(f"repetition {k}: pending.rows {r['pending_rows_before']} before (want {r['pending']}) and {r['pending_rows_after']} after (want 0)")
        if cold and r["cache_files_before_vacuum"] != 0:
            out.append(f"repetition {k}: {r['cache_files_before_vacuum']} cache files left before the VACUUM")
    return out[:3]


def _check_concurrent(rec: dict) -> list[str]:
    e, out = rec["evidence"], []
    each = e["sessions"]
    if any(x["flushes"] != len(x["us"]) or len(x["us"]) < e["need"] for x in each):
        out.append(f"a session's own flushes weren't counted or fell short of {e['need']}: {[(x['flushes'], len(x['us'])) for x in each]}")
    if sum(x["flushes"] for x in each) != e["segments_delta"]:
        out.append(f"the sessions' own flushes sum to {sum(x['flushes'] for x in each)}, the index gained {e['segments_delta']} segments")
    if e.get("multi_flush"):
        out.append(f"{e['multi_flush']} statements flushed more than once")
    return out


def _check_vacuum_merge(rec: dict) -> list[str]:
    bad = [r for r in rec["evidence"]["reps"] if not (r["segments_after"] < r["segments_before"] and r["generation_delta"] > 0 and r["pending_rows_after"] == 0)]
    return [f"{len(bad)} VACUUMs didn't merge (segments must fall, the generation advance): first {bad[0]}"] if bad else []


def _check_merge_on(rec: dict) -> list[str]:
    e, out = rec["evidence"], []
    if e["side"] == "w0":
        if e["flushes"] != len(rec["splits"]["flush"]) or e["flushes"] < e["expected_flushes"]:
            out.append(f"W0's run has {e['flushes']} flushing statements, {e['expected_flushes']} expected (HEAD's ordinals must all exist)")
        return out
    if len(e["positions"]["merged"]) != len(rec["splits"]["merged"]) or len(e["positions"]["not_merged"]) != len(rec["splits"]["not_merged"]):
        out.append("a class's observations and its ordinals disagree")
    if e["flushes"] < e["expected_flushes"]:
        out.append(f"{e['flushes']} flushing statements, {e['expected_flushes']} expected")
    if e["classes"]["merged"] and e["merged_publications"] != e["classes"]["merged"]:
        out.append(f"{e['classes']['merged']} merged statements but {e['merged_publications']} merges counted")
    if e.get("unattributed"):
        out.append(f"{e['unattributed']} flushing statements whose counters fit no class and no named outcome: {e['unattributed_first']}")
    return out


def _check_repair(rec: dict) -> list[str]:
    out = []
    for k, r in enumerate(rec["evidence"]["reps"]):
        if r.get("gap_source") == "meta":  # the repair's own target: meta.blocks (finding 16)
            short = r["meta_blocks_before"] - r["blocks_before"]
            if short < r["min_gap"]:
                out.append(f"repetition {k}: the file was {short} pages short of meta.blocks {r['meta_blocks_before']} when the server came back, {r['min_gap']} needed")
            if r["blocks_after"] < r["meta_blocks_before"]:
                out.append(f"repetition {k}: the file is {r['blocks_after']} pages after the first allocation, not back to meta.blocks {r['meta_blocks_before']}: the gap wasn't closed")
        elif r.get("gap_source") != "file":
            out.append(f"repetition {k}: no gap source (meta.blocks on head, the file's length on t9)")
        else:
            if r["gap_pages"] < r["min_gap"]:
                out.append(f"repetition {k}: a gap of {r['gap_pages']} pages before timing, {r['min_gap']} needed")
            if r["blocks_before"] * BLOCK > r["size_before_truncate"] - r["gap_pages"] * BLOCK:
                out.append(f"repetition {k}: the file wasn't short when the server came back")
            if r["blocks_after"] * BLOCK < r["size_before_truncate"]:
                out.append(f"repetition {k}: the file is {r['blocks_after']} pages after the first allocation, not back to {r['size_before_truncate'] // BLOCK}: the gap wasn't closed")
        if r["flushes"] != 1:
            out.append(f"repetition {k}: the first INSERT flushed {r['flushes']} times, not once (it must make the first allocation)")
    return out[:3]


def _check_cold_race(rec: dict) -> list[str]:
    reps, out = rec["evidence"]["reps"], []
    for k, r in enumerate(reps):
        if r["segments_before"] != 2 or r["segments_after"] != 1:
            out.append(f"repetition {k}: segments {r['segments_before']} -> {r['segments_after']}, not 2 -> 1 (VACUUM didn't merge the two cold inputs)")
        if r["cache_files_at_start"] != 0:
            out.append(f"repetition {k}: {r['cache_files_at_start']} cache files left at the start")
    raced = sum(1 for r in reps if r["raced"])
    if reps and raced < rec["evidence"]["min_raced"] * len(reps):
        out.append(f"only {raced} of {len(reps)} cold starts showed VACUUM and a query building one cache file at once (two temporary names of one file in one listing; "
                   f"overlap alone isn't the race: a query can finish building the file before VACUUM opens it)")
    return out[:3]


TEMP_NAME = re.compile(r"^(?P<file>.+)\.tmp\.(?P<pid>\d+)\.\d+\.[0-9a-f]{8}$")  # cache.rs's `<file>.tmp.<pid>.<backend start>.<random>`


class Builders:
    """The cold race's own marker (finding 19), read from the cache directory alone: a thread listing it until stopped, keeping
    each set of two or more backends (by the pid in their temporary names) seen building one cache file in one listing."""

    def __init__(self, data: str):
        import threading

        self.root, self.together, self.stop = os.path.join(data, "bitbm25_cache"), [], threading.Event()
        self.th = threading.Thread(target=self._watch, daemon=True)

    def _watch(self):
        while not self.stop.is_set():
            at: dict[str, set[int]] = {}
            for root, _, fs in os.walk(self.root):
                for f in fs:
                    if m := TEMP_NAME.match(f):
                        at.setdefault(os.path.join(root, m["file"]), set()).add(int(m["pid"]))
            for pids in at.values():
                if len(pids) > 1 and sorted(pids) not in self.together:
                    self.together.append(sorted(pids))

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.th.join()
        return False


def _check_recycle(rec: dict) -> list[str]:
    reps, out = rec["evidence"]["reps"], []
    bad = [r for r in reps if r["segments_after"] != r["segments_before"] or r["growth_after"] >= r["pages"]]
    if bad:
        out.append(f"{len(bad)} repetitions: the VACUUM must leave the segments alone and the flush after it grow the file by fewer pages than it claims (it reused recycled pages): first {bad[0]}")
    spare = [r for r in reps if r["control_growth"] < r["control_pages"]]
    if spare:
        out.append(f"{len(spare)} repetitions: the control flush before the VACUUM grew the file by fewer pages than it claims, so free or spare pages existed and the reuse needn't be recycled: first {spare[0]}")
    reclaimed = [r for r in reps if r["claims_after"] != r["claims_before"]]
    if reclaimed:
        out.append(f"{len(reclaimed)} repetitions: the VACUUM changed the metapage's claims (a reclaim, not a recycle): first {reclaimed[0]}")
    if rec["evidence"].get("free_runs_source") == "meta":
        flat = [r for r in reps if r["meta_free_runs_before"] is None or r["meta_free_runs_after"] is None or r["meta_free_runs_after"] <= r["meta_free_runs_before"]]
        if flat:
            out.append(f"{len(flat)} repetitions: index_info's metapage.free_runs says the VACUUM didn't add free runs (it recycled nothing): first {flat[0]}")
    return out


def free_runs(ctx, idx: str) -> int | None:
    """The twin's reading of the manifest's free runs (measure_manifest_state's sixth column, measure builds; read on the
    observer), else None. Release reads the same count from index_info where it carries it (`snap`'s meta_free_runs: head, fix 1;
    finding 17)."""
    if "measure_manifest_state" not in ctx.have:
        return None
    return int(ctx.observer().execute("SELECT free_runs FROM bitbm25.measure_manifest_state(%s::regclass)", [idx]).fetchone()[0])


def _disagree(at: str, twin, meta) -> list[str]:
    """The twin's reading against release's, where both exist: one quantity (m.free.runs()), read one after the other on the
    observer with nothing writing between."""
    if twin is None or meta is None or twin == meta:
        return []
    return [f"measure_manifest_state free_runs {twin} and index_info's metapage.free_runs {meta} {at}: the twin and the release reading disagree"]


def _twin_fragmented(rec: dict) -> list[str]:
    e, out = rec["evidence"], []
    for at, key in (("at the start", "free_runs"), ("at the end", "free_runs_end")):
        if e.get(key) is None:
            out.append(f"no free runs read {at} of the timed flushes: a twin runs on a measure build")
        elif e[key] < e["min_free_runs"]:
            out.append(f"free runs {e[key]} {at} of the timed flushes, under {e['min_free_runs']}: the free space wasn't fragmented through the interval")
        out += _disagree(f"{at} of the timed flushes", e.get(key), e.get(f"meta_{key}"))
    return out


def _twin_recycle(rec: dict) -> list[str]:
    reps = rec["evidence"]["reps"]
    if any(r.get("free_runs_before") is None or r.get("free_runs_after") is None for r in reps):
        return ["no free runs read around the VACUUM: a twin runs on a measure build"]
    flat = [r for r in reps if r["free_runs_after"] <= r["free_runs_before"]]
    out = [f"{len(flat)} repetitions: the VACUUM didn't add free runs (it recycled nothing): first {flat[0]}"] if flat else []
    for k, r in enumerate(reps):
        for side in ("before", "after"):
            out += _disagree(f"{side} the VACUUM (repetition {k})", r[f"free_runs_{side}"], r.get(f"meta_free_runs_{side}"))
    return out[:3]


# the measure twins: a case whose path is the free list is judged with the same case and schedule run on HEAD's measure build, whose
# record must pass these (pertask.py; finding 17), its measure_manifest_state free runs agreeing with index_info's metapage.free_runs
TWINS = {"flush_fragmented": _twin_fragmented, "fragmented_in_flight": _twin_fragmented, "vacuum_recycle": _twin_recycle}


def check_twin(rec: dict) -> list[str]:
    return TWINS[rec["case"]](rec)


def _check_claims(rec: dict) -> list[str]:
    out = []
    for k, r in enumerate(rec["evidence"]["reps"]):
        if r["abandoned_before"] < r["want"] or r["cancelled"] < r["want_cancelled"]:
            out.append(f"repetition {k}: {r['abandoned_before']} abandoned claims after {r['cancelled']} cancelled flushes ({r['attempts']} attempts), wanted {r['want']} / {r['want_cancelled']}")
        if "claims_after" in r and r["claims_after"] != 0:
            out.append(f"repetition {k}: claims {r['claims_after']} after the VACUUM, not 0")
    return out[:3]


def _check_fragmented(rec: dict) -> list[str]:
    e, out = rec["evidence"], []
    if e["merged_away"] != 0 or e["segments_after_vacuum"] < e["min_segments"]:
        out.append(f"the live segments must stay apart: {e['merged_away']} merged away, {e['segments_after_vacuum']} left of {e['min_segments']} needed")
    if e.get("claims_before") is not None and e["claims_before"] < e["want_claims"]:
        out.append(f"{e['claims_before']} abandoned claims before timing, {e['want_claims']} wanted")
    if "want_claims" in e and ((f := e.get("untimed_flush")) is None or f["generation_delta"] < 1 or f["segments_delta"] != 1 or f["pending_rows"] != 0):
        out.append(f"the untimed flush didn't publish the pending list ({e.get('untimed_flush')}): the claims before timing can't be told from other owners'")
    lo, hi = e["pages_range"]
    flushes = e.get("flushes", [])
    bad = [f for f in flushes if f["segments_delta"] != 1 or f["pages"] < lo or (hi is not None and f["pages"] > hi)]
    if bad:
        out.append(f"{len(bad)} flushes outside the contract: first {bad[0]}")
    reused = [f for f in flushes if f["growth_blocks"] >= f["pages"]]
    if reused:
        out.append(f"{len(reused)} of {len(flushes)} flushes grew the file by their own pages or more (no free run was reused): first {reused[0]}")
    if e.get("free_runs_source") == "meta":
        for at, key in (("at the start", "meta_free_runs"), ("at the end", "meta_free_runs_end")):
            if e.get(key) is None or e[key] < e["min_free_runs"]:
                out.append(f"index_info's metapage.free_runs {e.get(key)} {at} of the timed flushes, under {e['min_free_runs']}: the free space wasn't fragmented through the interval")
    return out[:3]


CHECKS = {"merge_on": _check_merge_on, "recovered_repair": _check_repair, "cold_race": _check_cold_race, "vacuum_recycle": _check_recycle, "flush_concurrent": _check_concurrent, "vacuum_merge": _check_vacuum_merge, "vacuum_reclaim": _check_claims, "aftermath": _check_claims,
          "fragmented_in_flight": _check_fragmented, "flush_fragmented": _check_fragmented, "insert": _check_insert, "flush_small": _check_flush, "flush_large": _check_flush, "pending_flush_overflow": _check_overflow,
          "vacuum_noop": _check_noop, "bulk_delete_warm": _check_bulk, "bulk_delete_cold": _check_bulk}


# ---- the cases ----


def _setup(ctx, run: Run, t: str, threshold: int, rows: int = 0, extra: list[str] | None = None, key: bool = True):
    from . import writepath as wp

    c = ctx.connect(f"rp-{run.name}")
    wp.table(c, t, key=key)
    if rows:
        wp._fill(c, t, rows, ctx.seed)
    wp.create_index(c, t, ctx.index_options(extra or [], threshold))
    ctx.read_back(ctx.observer(), t)  # before any cache file is removed or any timed statement (finding 19); its index_info on the observer
    return c, f"{t}_idx"


@case("insert")
def case_insert(ctx) -> dict:
    """Single-row INSERTs into a fresh index at the no-flush threshold, `reps` times (a fresh table and
    index each), each until `need` statements have each of the two outcomes. A statement is `new_page`
    when the file grew by one page (the pending list took a new page: a fresh index has no free page to
    take), `tail` when it did not; the size is read after each statement, outside its timing."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "insert")
    docs, t, reps = pool(p["pool"], p["words"], ctx.seed), "rp_insert", []
    for rep in range(p["reps"]):
        c, idx = _setup(ctx, run, t, wp.NO_FLUSH)
        with c:
            s0, f0 = snap(ctx.observer(), idx), wp.flushes(c, ctx.have)
            for k in range(p["warmup"]):
                c.execute(INSERT.format(t=t), [10_000_001 + k, docs[k % len(docs)]], prepare=True)
            b = b_start = blocks(c, idx)
            n, grew, other, tail, new = 0, 0, 0, 0, 0
            while n < p["cap"] and (tail < p["need"]["tail"] or new < p["need"]["new_page"]):
                us = run.timed(c, INSERT.format(t=t), [20_000_001 + n, docs[(p["warmup"] + n) % len(docs)]])
                b2, n = blocks(c, idx), n + 1
                d, b = b2 - b, b2
                if d == 0:
                    run.us["tail"].append(us)
                    tail += 1
                elif d == 1:
                    run.us["new_page"].append(us)
                    new += 1
                    grew += 1
                else:
                    other += 1
            s1, f1 = snap(ctx.observer(), idx), wp.flushes(c, ctx.have)
        reps.append({"statements": n + p["warmup"], "growth_blocks": b - b_start, "new_page_growth": grew, "other_growth": other, "segments": s1["segments"],
                     "generation_delta": s1["generation"] - s0["generation"], "flushes": None if f1 is None else f1 - f0, "pending_rows": s1["pending_rows"],
                     "start": {k: s0[k] for k in ("segments", "pending_rows", "claims", "generation")}, "tail": tail, "new_page": new})
    run.evidence = {"reps": reps}
    return run.record()


ROW_TRIGGER = writepath_rows.ROW_TRIGGER


class Feeder:
    """Rows into one table: untimed batches that stop three rows short of the threshold, and single-row
    statements, timed. A batch that flushed anyway is counted (`fill_flushes`: the run's problem, never
    a timed observation) and the per-row bound raised."""

    def __init__(self, ctx, t: str, docs: list[str]):
        self.ctx, self.t, self.docs, self.next_id, self.rows, self.fill_flushes = ctx, t, docs, 1, 0, 0
        self.per_row = max(len(d) for d in docs) * 1.3 + 64  # an upper bound of a record's bytes, raised by what batches show

    def fill(self, c, idx: str, threshold: int) -> dict:
        """Batches until fewer than a few rows remain below `threshold`; the index's state after."""
        while True:
            cur = snap(self.ctx.observer(), idx)
            k = min(int((threshold - cur["pending_bytes"]) / self.per_row) - 3, ROW_TRIGGER - 3 - cur["pending_rows"], 400)
            if k < 2:
                return cur
            c.execute(f"INSERT INTO {self.t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])",
                      [list(range(self.next_id, self.next_id + k)), [self.docs[(self.next_id + j) % len(self.docs)] for j in range(k)]])
            self.next_id, self.rows = self.next_id + k, self.rows + k
            after = snap(self.ctx.observer(), idx)
            if after["segments"] != cur["segments"]:
                self.fill_flushes += 1
                self.per_row *= 2
            else:
                self.per_row = max(self.per_row, 1.25 * (after["pending_bytes"] - cur["pending_bytes"]) / k)

    def one(self, c, run: "Run") -> float:
        us = run.timed(c, INSERT.format(t=self.t), [self.next_id, self.docs[self.next_id % len(self.docs)]])
        self.next_id, self.rows = self.next_id + 1, self.rows + 1
        return us


def _flush_loop(c, idx: str, feed: Feeder, run: Run, count: int, threshold: int, *, timed: bool = True, bounds: list | None = None, cap: int | None = None) -> dict:
    """`count` flushing statements: the Feeder fills to the threshold, a single-row statement flushes. Each
    flush's evidence (pages from the byte delta over the page capacity, segments added, growth) is
    returned; `bounds` collects the id each flush ended at. Not timed when `timed` is False (a fixture)."""
    from . import writepath as wp

    flushes, multi, start_rows, took = [], 0, feed.rows, []
    prev, f_prev, b_prev = snap(run.ctx.observer(), idx), wp.flushes(c, run.ctx.have), blocks(c, idx)
    while len(flushes) < count and feed.rows - start_rows < (cap or run.p.get("cap", 5_000_000)):
        cur = feed.fill(c, idx, threshold)
        if cur["segments"] != prev["segments"]:  # a batch flushed: not an observation
            prev, f_prev, b_prev = cur, wp.flushes(c, run.ctx.have), blocks(c, idx)
        us = feed.one(c, run)
        f, size = c.execute(SIZE_FLUSHES, [idx], prepare=True).fetchone()
        f, b = int(f), int(size) // BLOCK
        if f > f_prev:
            if f - f_prev > 1:
                multi += 1
            s = snap(run.ctx.observer(), idx)
            pages = math.ceil((s["seg_bytes"] - prev["seg_bytes"]) / s["capacity"])
            if timed:
                run.us["flush"].append(us)
            took.append(us)
            flushes.append({"pages": pages, "segments_delta": s["segments"] - prev["segments"], "generation_delta": s["generation"] - prev["generation"],
                            "growth_blocks": b - b_prev, "pending_rows_after": s["pending_rows"]})
            if bounds is not None:
                bounds.append(feed.next_id)
            prev = s
        f_prev, b_prev = f, b
    return {"flushes": flushes, "multi_flush": multi, "took_us": took}


def _flush_case(ctx, name: str) -> dict:
    """Single-row INSERTs, each timed, the flushing ones kept (a statement whose `backend_flushes`
    delta is 1). To reach the next flush without a million statements, the list is filled by the
    Feeder's untimed batches, and the statements at the threshold are single-row, each followed by its
    flush check, outside the timing."""
    p, run = ctx.p, Run(ctx, name)
    docs, t = pool(p["pool"], p["words"], ctx.seed), f"rp_{name}"
    c, idx = _setup(ctx, run, t, p["threshold"])
    feed = Feeder(ctx, t, docs)
    with c:
        got = _flush_loop(c, idx, feed, run, p["need"]["flush"], p["threshold"])
    if feed.fill_flushes:
        run.problems.append(f"{feed.fill_flushes} untimed fill batches flushed")
    got.pop("took_us")
    run.evidence = {**got, "rows": feed.rows, "threshold": p["threshold"], "pages_range": list(p["pages"]), "fill_flushes": feed.fill_flushes}
    return run.record()


@case("flush_small")
def case_flush_small(ctx) -> dict:
    """Merge-off flushing INSERTs whose flush claims one to eight pages: single-row statements at
    the minimum threshold; the timed ones are those whose `backend_flushes` delta is 1."""
    return _flush_case(ctx, "flush_small")


@case("flush_large")
def case_flush_large(ctx) -> dict:
    """The same with a flush over 64 pages (the default threshold)."""
    return _flush_case(ctx, "flush_large")


@case("pending_flush_overflow")
def case_overflow(ctx) -> dict:
    """A pending list over 1,000 pages flushed by one INSERT: the list is filled without a flush
    (batches, untimed), the index's threshold lowered by ALTER INDEX (untimed), and the next
    single-row INSERT, timed, flushes it; the threshold is raised again for the next repetition."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "pending_flush_overflow")
    docs, t = pool(p["pool"], p["words"], ctx.seed), "rp_overflow"
    c, idx = _setup(ctx, run, t, wp.NO_FLUSH)
    reps, k, next_id = [], 0, 1
    with c:
        for rep in range(p["need"]["flush"]):
            f0 = wp.flushes(c, ctx.have)
            while True:
                s = snap(ctx.observer(), idx)
                if s["pending_bytes"] > p["min_pages"] * BLOCK * p["margin"]:
                    break
                ids = list(range(next_id, next_id + p["batch"]))
                c.execute(f"INSERT INTO {t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [ids, [docs[(k + j) % len(docs)] for j in range(p["batch"])]])
                next_id, k = next_id + p["batch"], k + p["batch"]
            if wp.flushes(c, ctx.have) != f0:
                run.problems.append(f"repetition {rep}: a flush while the list filled")
            c.execute(f"ALTER INDEX {idx} SET (max_mutable_segment_size = {tuples.MIN_THRESHOLD})")
            us = run.timed(c, INSERT.format(t=t), [next_id, docs[k % len(docs)]])
            next_id, k = next_id + 1, k + 1
            after = snap(ctx.observer(), idx)
            c.execute(f"ALTER INDEX {idx} SET (max_mutable_segment_size = {wp.NO_FLUSH})")
            run.us["flush"].append(us)
            reps.append({"pending_bytes_before": s["pending_bytes"], "pending_rows_before": s["pending_rows"], "pending_rows_after": after["pending_rows"],
                         "segments_delta": after["segments"] - s["segments"], "flushes": wp.flushes(c, ctx.have) - f0, "min_pages": p["min_pages"], "block": BLOCK})
    run.evidence = {"reps": reps}
    return run.record()


@case("vacuum_noop")
def case_vacuum_noop(ctx) -> dict:
    """VACUUM of a table whose index has nothing to do, over `starts` server starts (a clean stop and
    start between them): on each, a new backend's warm-up VACUUMs settle it, then each timed VACUUM
    must leave the segments, exclusions, claims and pending list unchanged."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "vacuum_noop")
    c, idx = _setup(ctx, run, "rp_noop", wp.NO_FLUSH, rows=p["rows"])
    c.close()
    t, reps = "rp_noop", []
    for start in range(p["starts"]):
        if start:
            _restart(ctx)
        with ctx.connect(f"rp-vacuum_noop-{start}") as c:
            for _ in range(p["warmup"]):
                c.execute(f"VACUUM {t}")
            before, n, want = snap(ctx.observer(), idx), 0, p["need"]["vacuum"] // p["starts"]
            while n < want:
                for _ in range(min(p["check_every"], want - n)):
                    run.us["vacuum"].append(run.timed(c, f"VACUUM {t}"))
                    n += 1
                after = snap(ctx.observer(), idx)  # a state read between stretches of VACUUMs: counters only ever grow, so a flat stretch was flat throughout
                reps.append({"start": start, "vacuums": len(run.us["vacuum"]) - sum(r["vacuums"] for r in reps), "generation_delta": after["generation"] - before["generation"],
                             "segments_delta": after["segments"] - before["segments"], "bytes_delta": after["seg_bytes"] - before["seg_bytes"],
                             "excluded_delta": after["excluded"] - before["excluded"], "claims_delta": after["claims"] - before["claims"], "pending_rows": after["pending_rows"]})
                before = after
    run.evidence = {"reps": reps}
    return run.record()


def _bulk_delete(ctx, cold: bool) -> dict:
    from . import writepath as wp

    name = "bulk_delete_cold" if cold else "bulk_delete_warm"
    p, run = ctx.p, Run(ctx, name)
    docs, t, reps = pool(400, 120, ctx.seed + 7), "rp_bulk", []
    data = None
    for rep in range(p["need"]["vacuum"]):
        c, idx = _setup(ctx, run, t, wp.NO_FLUSH, rows=p["rows"], key=p["key"])
        try:
            data = data or c.execute("SHOW data_directory").fetchone()[0]
            if cold and p["pending"]:
                ids = list(range(10_000_000, 10_000_000 + p["pending"]))
                c.execute(f"INSERT INTO {t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [ids, [docs[j % len(docs)] for j in range(p["pending"])]])
            lo = 100 + rep
            c.execute(f"DELETE FROM {t} WHERE id >= %s AND id < %s", [lo, lo + p["deleted"]])
            before = snap(ctx.observer(), idx)  # read before the cache files go: index_info opens them
        finally:
            if cold:
                c.close()
        left = None
        if cold:
            _remove_cache(data)
            c = ctx.connect(f"rp-{name}-vacuum")  # a new backend: nothing mapped
            left = _cache_files(data)
        try:
            if not cold:
                c.execute(writes.TOP10.format(t=t), ["search OR index"]).fetchall()  # maps the inputs in the VACUUMing backend
            run.us["vacuum"].append(run.timed(c, f"VACUUM (INDEX_CLEANUP ON) {t}"))  # a few dead rows would let VACUUM skip the index
            after = snap(ctx.observer(), idx)
        finally:
            c.close()
        reps.append({"deleted": p["deleted"], "excluded_delta": after["excluded"] - before["excluded"], "segments_delta": after["segments"] - before["segments"],
                     "pending_rows_before": before["pending_rows"], "pending_rows_after": after["pending_rows"], "pending": p["pending"],
                     "cache_files_before_vacuum": left})
    run.evidence = {"cold": cold, "reps": reps}
    return run.record()


def _cache_files(data: str) -> int:
    return sum(len(fs) for _, _, fs in os.walk(os.path.join(data, "bitbm25_cache")))


def _cache_inodes(data: str) -> set[tuple[str, int]]:
    out = set()
    for root, _, fs in os.walk(os.path.join(data, "bitbm25_cache")):
        for f in fs:
            try:
                out.add((os.path.join(root, f), os.stat(os.path.join(root, f)).st_ino))
            except FileNotFoundError:
                pass
    return out


def _unbuild(data: str, before: set[tuple[str, int]]) -> int:
    """Removes every cache file (by path and inode) that wasn't there at `before`: what a read made since (index_info builds
    missing files, and under fsync off first wipes a cache stamped by an earlier start), so the next backend finds the cache
    as it was. Returns how many."""
    made = _cache_inodes(data) - before
    for path, _ in made:
        os.remove(path)
    return len(made)


def _remove_cache(data: str) -> int:
    n = 0
    for root, _, fs in os.walk(os.path.join(data, "bitbm25_cache")):
        for f in fs:
            os.remove(os.path.join(root, f))
            n += 1
    return n


@case("bulk_delete_warm")
def case_bulk_warm(ctx) -> dict:
    """Bulk delete with its inputs mapped: per repetition a fresh table and index, rows deleted, a
    query in the VACUUMing session (it maps the segment), then the timed VACUUM."""
    return _bulk_delete(ctx, False)


@case("bulk_delete_cold")
def case_bulk_cold(ctx) -> dict:
    """Bulk delete cold with pending work: 1,000 pending rows, the settings read, the cache files
    removed, and the timed VACUUM in a new backend."""
    return _bulk_delete(ctx, True)


EXTENDED = 4  # blocks: the pending append takes at most one; a flush's claim takes tens
QUERY_CANCELED = "57014"  # the SQLSTATE of a statement pg_cancel_backend cancelled (and of a statement timeout's)
CLAIMS = "SELECT (bitbm25.index_info(%s::regclass)->'metapage'->>'claims')::int"


def _cancel_claims(ctx, c, idx: str, feed: Feeder, run: Run, threshold: int, want_claims: int, want_cancelled: int, cap: int, by_claims: bool = False) -> dict:
    """Flushes cancelled after they claimed pages, so each leaves its transaction's claim in the metapage (the writers
    that died: VACUUM frees them). A statement timeout lands wherever it lands, mostly before the claim; so a second
    session polls the file's size (index_info would queue behind the flush's holds) while the flushing INSERT runs and
    cancels it (pg_cancel_backend) as soon as the file has grown by more than the pending append's page: a fresh index has
    no free page, so the flush's claim extends the file. On a fresh index with no completed flush no free page exists, so the pending list holds no claim of its own
    and `claims` is the abandoned writers' alone; a flush that completes anyway (the monitor missed it, or free pages exist
    by then) can leave the pending list one claim record of its own, so the abandoned count the contract reads is no difference of
    totals. On head it is index_info's ended claims (`abandoned_source`, Task 10 fix 4), which no pending-list record joins; on t9,
    each cancelled statement's own claim delta, read on the observer before and after it, summed (finding 17), which counts a
    pending-list record the statement's own append made. A statement counts as cancelled only when it failed with the cancel's SQLSTATE after the monitor's own request succeeded; any other
    error, a cancel the monitor didn't ask for (a statement timeout) and the monitor's own errors propagate (Codex M4). Runs until
    `want_cancelled` flushes were cancelled and `want_claims` claims stand, or `cap` cancellations (the plan's 200; more is invalid)."""
    import threading

    pid = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
    cancelled = completed = attempts = 0
    cancel_base, deltas = None, []  # each cancelled statement's own claim delta, read on the observer around it (finding 17)
    by = abandoned_source(ctx.binary, snap(ctx.observer(), idx))

    def abandoned(s: dict) -> int:
        return s["owners"]["ended"] if by == "owner_kind" else sum(deltas)

    with ctx.connect("rp-claim-monitor") as m:
        while cancelled < cap and attempts < 3 * cap:
            cur = feed.fill(c, idx, threshold)
            if cancelled >= want_cancelled and abandoned(cur) >= want_claims:
                break
            base, stop, asked = (cur["claims"] if by_claims else blocks(c, idx)), threading.Event(), []

            def watch(base=base, stop=stop, asked=asked):
                # by_claims (a fragmented index, where a claim reuses free pages and the file doesn't grow): index_info's claim count,
                # slower and so likelier to miss a short flush
                try:
                    while not stop.is_set():
                        if (int(m.execute(CLAIMS, [idx]).fetchone()[0]) > base) if by_claims else (blocks(m, idx) > base + EXTENDED):
                            asked.append(bool(m.execute("SELECT pg_cancel_backend(%s)", [pid]).fetchone()[0]))
                            return
                        time.sleep(0.0005)
                except Exception as e:  # noqa: BLE001 - raised by the caller after the join
                    asked.append(e)

            th = threading.Thread(target=watch)
            th.start()
            failed = None
            try:
                c.execute(INSERT.format(t=feed.t), [feed.next_id, feed.docs[feed.next_id % len(feed.docs)]])
            except Exception as e:  # noqa: BLE001 - only the monitor's own cancel is kept below
                failed = e
            finally:
                stop.set()
                th.join()
            if failed is not None and (getattr(failed, "sqlstate", None) != QUERY_CANCELED or asked != [True]):
                raise failed
            if asked and isinstance(asked[0], Exception):
                raise asked[0]
            if failed is None:
                completed += 1
            else:
                cancelled += 1
                after = snap(ctx.observer(), idx)
                # a cancel that landed after the flush's swap left its segment in the pages its claim extended: no base to truncate to
                cancel_base = base if after["generation"] == cur["generation"] else None
                deltas.append(after["claims"] - cur["claims"])  # the claim this dead writer left, if it got that far
            feed.next_id, feed.rows, attempts = feed.next_id + 1, feed.rows + 1, attempts + 1
    cur = snap(ctx.observer(), idx)
    return {"cancelled": cancelled, "completed": completed, "attempts": attempts, "abandoned_before": abandoned(cur), "abandoned_by": by, "claim_deltas": deltas, "claims_before": cur["claims"],
            "want": want_claims, "want_cancelled": want_cancelled, "pending_rows": cur["pending_rows"], "segments": cur["segments"],
            "cancel_base_blocks": cancel_base}


def _queries(ctx, c, t: str, n: int, run: Run) -> None:
    from . import writepath as wp

    for q in wp._queries(n, ctx.seed):
        run.us["query"].append(run.timed(c, writes.TOP10.format(t=t), [q]))


def _claims_case(ctx, name: str) -> dict:
    """The VACUUM after cancelled flushes (`vacuum_reclaim`: 8 abandoned claims; `aftermath`: 100 cancelled flushes, then
    the flushing INSERTs and top-10 queries that follow): per repetition a fresh table of `rows` rows and an index at a
    threshold whose flush takes long enough to cancel; the claims before the VACUUM must be abandoned ones (on head, index_info's
    ended claims: `abandoned_source`), and 0 after."""
    p, run = ctx.p, Run(ctx, name)
    docs, t, reps = pool(p["pool"], p["words"], ctx.seed), f"rp_{name}", []
    reps_n = p["need"]["vacuum"]  # one VACUUM a repetition
    flush_per, query_per = math.ceil(p["need"].get("flush", 0) / reps_n), math.ceil(p["need"].get("query", 0) / reps_n)
    for rep in range(reps_n):
        c, idx = _setup(ctx, run, t, p["threshold"], rows=p["rows"])
        feed = Feeder(ctx, t, docs)
        feed.next_id = 10_000_000
        with c:
            seed = _cancel_claims(ctx, c, idx, feed, run, p["threshold"], p["want_claims"], p["cancel"], p["cancel_cap"])
            run.us["vacuum"].append(run.timed(c, f"VACUUM {t}"))
            after = snap(ctx.observer(), idx)
            seed["claims_after"] = after["claims"]
            if name == "aftermath":
                got = _flush_loop(c, idx, feed, run, flush_per, p["threshold"])
                seed["flushes"], seed["multi_flush"] = len(got["flushes"]), got["multi_flush"]
                _queries(ctx, c, t, query_per, run)
        if feed.fill_flushes:
            run.problems.append(f"repetition {rep}: {feed.fill_flushes} untimed fill batches flushed")
        reps.append(seed)
    run.evidence = {"reps": reps}
    return run.record()


@case("vacuum_reclaim")
def case_vacuum_reclaim(ctx) -> dict:
    return _claims_case(ctx, "vacuum_reclaim")


@case("aftermath")
def case_aftermath(ctx) -> dict:
    return _claims_case(ctx, "aftermath")


@case("vacuum_merge")
def case_vacuum_merge(ctx) -> dict:
    """VACUUM that merges: per repetition a fresh index with `segments` small segments (flushes), then the timed VACUUM,
    which must lower the segment count and advance the generation."""
    p, run = ctx.p, Run(ctx, "vacuum_merge")
    docs, t, reps = pool(p["pool"], p["words"], ctx.seed), "rp_vmerge", []
    for _ in range(p["need"]["vacuum"]):
        c, idx = _setup(ctx, run, t, p["threshold"])
        feed = Feeder(ctx, t, docs)
        with c:
            _flush_loop(c, idx, feed, run, p["segments"], p["threshold"], timed=False)
            before = snap(ctx.observer(), idx)
            run.us["vacuum"].append(run.timed(c, f"VACUUM {t}"))
            after = snap(ctx.observer(), idx)
        reps.append({"segments_before": before["segments"], "segments_after": after["segments"], "generation_delta": after["generation"] - before["generation"],
                     "pending_rows_after": after["pending_rows"]})
    run.evidence = {"reps": reps}
    return run.record()


def _pg_ctl(*args: str) -> None:
    import subprocess

    try:
        bindir, log = os.environ["PG_BIN"], os.environ["PG_LOG"]
    except KeyError as e:
        raise SystemExit(f"this case restarts the server: {e.args[0]} names its bin directory and log (writepath.sh sets them)") from e
    extra = ["-l", log] if args[0] == "start" else []
    subprocess.run([os.path.join(bindir, "pg_ctl"), "-D", os.environ["PGDATA_DIR"], *extra, "-w", *args[1:], args[0]], check=True, capture_output=True)


def _restart(ctx) -> None:
    """A clean stop and start of the run's server (its data directory read from it), and the observer's session opened again."""
    with ctx.connect("rp-restart") as c:
        os.environ["PGDATA_DIR"] = c.execute("SHOW data_directory").fetchone()[0]
    _pg_ctl("stop", "-m", "fast")
    _pg_ctl("start")
    ctx.observer().reset()


@case("recovered_repair")
def case_recovered_repair(ctx) -> dict:
    """The first allocation after a short recovered file. Extending a file isn't WAL-logged, so after a crash, on a standby or in a
    restored backup the file can be shorter than the metapage's `blocks`; the next allocation repairs it. Release builds have no
    test claim, so the gap is made here: per repetition a flush is cancelled once its claim extended the file (a claim no
    transaction will use: its writer is gone), the server is stopped cleanly (the disk is then current), the file is truncated
    to two pages past its length before that statement (the pending append's page stays; everything the claim extended goes), and
    the server restarts. The timed statement is the first INSERT after the restart: the pending list is still over its threshold, so
    it flushes, and its claim repairs the gap up to the metapage's `blocks`, which a cancelled pre-extension can leave below the file's
    old length. The gap is verified before timing and its closure after: against meta.blocks where index_info carries it (head;
    finding 16), against the file's length before the truncation on t9, whose index_info has no blocks. That read (index_info on
    the observer) builds missing cache files, and under fsync off the restart's new stamp has it wipe them first, so every cache
    file it made is removed again (`_unbuild`) before the timed statements; the first
    query of a new backend afterwards is timed apart (`first_query`: the cold start, not the repair)."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "recovered_repair")
    docs, t, reps = pool(p["pool"], p["words"], ctx.seed), "rp_repair", []
    qs = wp._queries(1, ctx.seed)
    for rep in range(p["need"]["first_insert"]):
        for attempt in range(p["tries"]):
            c, idx = _setup(ctx, run, t, p["threshold"], rows=p["rows"])
            feed = Feeder(ctx, t, docs)
            feed.next_id = 10_000_000
            with c:
                data = c.execute("SHOW data_directory").fetchone()[0]
                path = os.path.join(data, c.execute("SELECT pg_relation_filepath(%s::regclass)", [idx]).fetchone()[0])
                c.execute(f"VACUUM {t}")
                seed = _cancel_claims(ctx, c, idx, feed, run, p["threshold"], 0, 1, 20)
            os.environ["PGDATA_DIR"] = data
            _pg_ctl("stop", "-m", "fast")
            size = os.path.getsize(path)
            keep = (seed["cancel_base_blocks"] + 2) * BLOCK if seed["cancel_base_blocks"] is not None else size
            gap = (size - keep) // BLOCK
            if gap >= p["min_gap"]:
                os.truncate(path, keep)
            _pg_ctl("start")
            ctx.observer().reset()  # the restart ended its session
            cached = _cache_inodes(data)
            state = snap(ctx.observer(), idx)  # meta.blocks, the repair's target, read on the observer before the timed INSERT
            unbuilt = _unbuild(data, cached)  # what that read built goes again: the first query after the repair is the cold start
            source = gap_source(ctx.binary, state)
            short = state["meta_blocks"] - os.path.getsize(path) // BLOCK if source == "meta" else gap
            if gap >= p["min_gap"] and short >= p["min_gap"]:
                break
        c = ctx.connect("rp-repair-insert")
        with c:
            before = blocks(c, idx)
            f0 = wp.flushes(c, ctx.have)
            us = feed.one(c, run)
            run.us["first_insert"].append(us)
            f1, after = wp.flushes(c, ctx.have), blocks(c, idx)
        with ctx.connect("rp-repair-query") as q:
            run.us["first_query"].append(run.timed(q, writes.TOP10.format(t=t), [qs[0]]))
        reps.append({"gap_pages": gap, "min_gap": p["min_gap"], "size_before_truncate": size, "blocks_before": before, "blocks_after": after, "flushes": (f1 or 0) - (f0 or 0),
                     "attempts": attempt + 1, "meta_blocks_before": state["meta_blocks"], "gap_source": source, "cache_files_unbuilt": unbuilt})
    run.evidence = {"reps": reps}
    return run.record()


MERGE_OUTCOMES = ("merges", "no_run", "deferred_planning", "skipped_busy", "output_over_cap", "interrupted", "publish_busy", "refused", "errored")


def classify_flush(d: dict, gen: int, segs: int) -> tuple[str, str | None]:
    """A flushing statement's class from its own session's counter deltas `d` (`backend_merges`), the generation's advance and the
    segment count's change: `merged` (one merge, generation +2, the count not up: a flush adds one segment and a two-input merge
    takes one away), `not_merged` (one no_run, generation +1, the count up by one), `other:<outcome>` (a named outcome: a
    deferral, a busy structure, an interruption, ... counted, never timed in either class), or `unattributed`."""
    hot = {k: v for k, v in d.items() if k in MERGE_OUTCOMES and v}
    if hot == {"merges": 1}:
        return ("merged", None) if gen == 2 and segs <= 0 else ("unattributed", f"a merge with generation +{gen}, segments {segs:+d}")
    if hot == {"no_run": 1}:
        return ("not_merged", None) if gen == 1 and segs == 1 else ("unattributed", f"no_run with generation +{gen}, segments {segs:+d}")
    if len(hot) == 1 and sum(hot.values()) == 1:
        return f"other:{next(iter(hot))}", None
    return ("unattributed", f"outcome deltas {hot} with generation +{gen}, segments {segs:+d}")


@case("merge_on")
def case_merge_on(ctx) -> dict:
    """Flushing INSERTs with merge on (HEAD; W0 runs the same schedule as `off,r,off,t`): a fixed `flushes` of them at the minimum
    threshold, each classified from its own session's public counters (`classify_flush`), so a statement whose merge ran isn't timed
    with one whose didn't (finding 18). HEAD's record keeps each class's latencies with their ordinals (the k-th flushing
    statement); W0's keeps every flushing statement's latency, and bench.pertask judges HEAD's class against W0's statements at the
    same ordinals. A flat segment count is the valid result of a two-input merge, not a failure."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "merge_on")
    head = "backend_merges" in ctx.have
    if not head:
        run.splits, run.us = {"flush": "p99"}, {"flush": []}
        run.p = {**p, "need": {"flush": p["flushes"]}}
    docs, t = pool(p["pool"], p["words"], ctx.seed), "rp_merge_on"
    c, idx = _setup(ctx, run, t, p["threshold"])
    feed = Feeder(ctx, t, docs)
    pos = {"merged": [], "not_merged": []}
    classes, others, unattributed, first_bad = {"merged": 0, "not_merged": 0}, {}, 0, None
    merged_pubs = 0
    with c:
        prev = snap(ctx.observer(), idx)
        f_prev = wp.flushes(c, ctx.have)
        m_prev = writes.observe_txn(c, ctx.have).get("merges") if head else None
        k = 0
        while k < p["flushes"]:
            cur = feed.fill(c, idx, p["threshold"])
            if cur["segments"] != prev["segments"] or cur["generation"] != prev["generation"]:
                run.problems.append("an untimed fill batch flushed")
                prev, f_prev = cur, wp.flushes(c, ctx.have)
                m_prev = writes.observe_txn(c, ctx.have).get("merges") if head else None
            us = feed.one(c, run)
            f = wp.flushes(c, ctx.have)
            if f == f_prev:
                continue
            k += 1
            s = snap(ctx.observer(), idx)
            if not head:
                run.us["flush"].append(us)
            else:
                m = writes.observe_txn(c, ctx.have)["merges"]
                d = {x: m[x] - m_prev.get(x, 0) for x in m}
                cls, why = classify_flush(d, s["generation"] - prev["generation"], s["segments"] - prev["segments"])
                if cls in classes:
                    classes[cls] += 1
                    run.us[cls].append(us)
                    pos[cls].append(k)
                    merged_pubs += d["merges"] if cls == "merged" else 0
                elif cls.startswith("other:"):
                    others[cls] = others.get(cls, 0) + 1
                else:
                    unattributed += 1
                    first_bad = first_bad or why
                m_prev = m
            f_prev, prev = f, s
    if feed.fill_flushes:
        run.problems.append(f"{feed.fill_flushes} untimed fill batches flushed")
    run.evidence = {"side": "head" if head else "w0", "flushes": k, "expected_flushes": p["flushes"], "positions": pos, "classes": classes, "others": others,
                    "unattributed": unattributed, "unattributed_first": first_bad, "merged_publications": merged_pubs}
    return run.record()


@case("cold_race")
def case_cold_race(ctx) -> dict:
    """The cold cache race: per repetition a fresh index of exactly two segments (two flushes), its settings and state read
    first (index_info opens the cache files), then every cache file removed, then `readers` new backends, each running one
    top-10 query, and one new backend running VACUUM, released together; the VACUUM must merge the two cold inputs
    (segments 2 -> 1), and in `min_raced` of the repetitions VACUUM and a query must build one cache file at once: two
    temporary names of one file, VACUUM's pid in one, seen in one listing of the cache directory (`Builders`; finding 19:
    overlap alone isn't the race). The statistic is every reader's first query (the cold one), over independent cold
    starts. Nothing reads index_info between the removal and the race."""
    import threading

    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "cold_race")
    docs, t, reps = pool(p["pool"], p["words"], ctx.seed), "rp_cold", []
    qs, data = wp._queries(p["readers"], ctx.seed), None
    for rep in range(p["reps"]):
        c, idx = _setup(ctx, run, t, p["threshold"])
        with c:
            data = data or c.execute("SHOW data_directory").fetchone()[0]
            feed = Feeder(ctx, t, docs)
            _flush_loop(c, idx, feed, run, 2, p["threshold"], timed=False, cap=100_000)
            before = snap(ctx.observer(), idx)  # opens the cache files; read before they are removed
        _remove_cache(data)
        start = _cache_files(data)
        barrier, out = threading.Barrier(p["readers"] + 2), {}

        def reader(k, barrier=barrier, out=out):
            with ctx.connect(f"rp-cold-r{k}") as r:
                barrier.wait()
                a = time.time()
                us = run.timed(r, writes.TOP10.format(t=t), [qs[k]])
                out[f"r{k}"] = (a, time.time(), us)
                if "measure_mappings" in ctx.have:  # the measure build's own reading of this session's mappings: unlinked bytes, by identity
                    out[f"m{k}"] = int(writes.mappings(r, ctx.have, t)["unlinked_bytes"])

        def vacuum(barrier=barrier, out=out):
            with ctx.connect("rp-cold-vacuum") as v:
                out["vpid"] = int(v.execute("SELECT pg_backend_pid()").fetchone()[0])
                barrier.wait()
                a = time.time()
                us = run.timed(v, f"VACUUM {t}")
                out["v"] = (a, time.time(), us)
                if "measure_mappings" in ctx.have:
                    out["mv"] = int(writes.mappings(v, ctx.have, t)["unlinked_bytes"])

        ths = [threading.Thread(target=reader, args=(k,)) for k in range(p["readers"])] + [threading.Thread(target=vacuum)]
        for th in ths:
            th.start()
        with Builders(data) as built:
            barrier.wait()
            for th in ths:
                th.join()
        after = snap(ctx.observer(), idx)
        va, vb, _ = out["v"]
        overlapped = sum(1 for k in range(p["readers"]) if out[f"r{k}"][0] < vb and out[f"r{k}"][1] > va)
        run.us["query"] += [out[f"r{k}"][2] for k in range(p["readers"])]
        reps.append({"segments_before": before["segments"], "segments_after": after["segments"], "cache_files_at_start": start, "overlapped": overlapped,
                     "vacuum_pid": out["vpid"], "built_together": built.together, "raced": any(out["vpid"] in g for g in built.together),
                     "vacuum_us": out["v"][2], "first_query_us": [out[f"r{k}"][2] for k in range(p["readers"])],
                     "unlinked_bytes": sum(v for k, v in out.items() if k.startswith("m")) if "measure_mappings" in ctx.have else None})
    run.evidence = {"reps": reps, "min_raced": p["min_raced"]}
    return run.record()


@case("vacuum_recycle")
def case_vacuum_recycle(ctx) -> dict:
    """VACUUM recycling: per repetition a fresh index with `segments` flushes (each retires a pending list's pages, which
    only a VACUUM past the horizon moves to the free list) and no merge possible, the timed VACUUM, then one flush, which
    must reuse recycled pages (the file grows by fewer pages than the flush claims). Release tells the recycled pages from
    spare or already free ones and from a reclaim (finding 17): a control flush before the VACUUM grows the file by its
    pages (nothing was free), and the VACUUM leaves every claim. On head index_info's metapage.free_runs rises across the
    VACUUM; the measure twin reads the free runs on both sides of it too."""
    p, run = ctx.p, Run(ctx, "vacuum_recycle")
    docs, t, reps, source = pool(p["pool"], p["words"], ctx.seed), "rp_recycle", [], None
    for _ in range(p["need"]["vacuum"]):
        c, idx = _setup(ctx, run, t, p["threshold"], extra=NO_MERGE)
        feed = Feeder(ctx, t, docs)
        with c:
            source = source or free_runs_source(ctx.binary, snap(ctx.observer(), idx), run.name)
            _flush_loop(c, idx, feed, run, p["segments"], p["threshold"], timed=False, cap=p["segments"] * 1000)
            control = _flush_loop(c, idx, feed, run, 1, p["threshold"], timed=False, cap=1000)["flushes"][0]  # nothing free or spare yet
            before, runs0 = snap(ctx.observer(), idx), free_runs(ctx, idx)
            run.us["vacuum"].append(run.timed(c, f"VACUUM {t}"))
            after, runs1 = snap(ctx.observer(), idx), free_runs(ctx, idx)
            got = _flush_loop(c, idx, feed, run, 1, p["threshold"], timed=False, cap=1000)["flushes"][0]
        reps.append({"segments_before": before["segments"], "segments_after": after["segments"], "pages": got["pages"], "growth_after": got["growth_blocks"],
                     "control_pages": control["pages"], "control_growth": control["growth_blocks"], "claims_before": before["claims"], "claims_after": after["claims"],
                     "free_runs_before": runs0, "free_runs_after": runs1, "meta_free_runs_before": before["meta_free_runs"], "meta_free_runs_after": after["meta_free_runs"]})
    run.evidence = {"reps": reps, "free_runs_source": source}
    return run.record()


@case("flush_concurrent")
def case_flush_concurrent(ctx) -> dict:
    """Four sessions flushing into one index at the minimum threshold, each statement timed, each session's own
    `backend_flushes` delta saying which of its statements flushed; the sessions' flushes must add up to the segments
    the index gained. Every session runs until all have `need` flushes."""
    import threading

    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "flush_concurrent")
    docs, t = pool(p["pool"], p["words"], ctx.seed), "rp_conc"
    c0, idx = _setup(ctx, run, t, p["threshold"])
    done, stop, errors = [0] * p["sessions"], threading.Event(), []
    sess = [{"us": [], "flushes": 0, "multi": 0} for _ in range(p["sessions"])]

    def worker(w: int):
        try:
            with ctx.connect(f"rp-conc{w}") as c:
                f_prev, k = wp.flushes(c, ctx.have), 0
                while not stop.is_set() and k < p["cap"] // p["sessions"]:
                    k += 1
                    i = 1_000_000 * (w + 1) + k
                    us = run.timed(c, INSERT.format(t=t), [i, docs[(i + w) % len(docs)]])
                    f = wp.flushes(c, ctx.have)
                    if f > f_prev:
                        sess[w]["us"].append(us)
                        sess[w]["flushes"] += f - f_prev
                        sess[w]["multi"] += 1 if f - f_prev > 1 else 0
                        done[w] = len(sess[w]["us"])
                        if all(d >= p["need"]["flush"] for d in done):
                            stop.set()
                    f_prev = f
        except Exception as e:  # noqa: BLE001 - raised below
            errors.append(f"session {w}: {e!r}")
            stop.set()

    with c0:
        before = snap(ctx.observer(), idx)
        ths = [threading.Thread(target=worker, args=(w,)) for w in range(p["sessions"])]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        after = snap(ctx.observer(), idx)
    if errors:
        raise RuntimeError("; ".join(errors))
    run.us["flush"] = [x for s in sess for x in s["us"]]
    run.evidence = {"sessions": [{"us": s["us"], "flushes": s["flushes"]} for s in sess], "multi_flush": sum(s["multi"] for s in sess), "need": p["need"]["flush"],
                    "segments_delta": after["segments"] - before["segments"]}
    return run.record()


# two of the fixture's segments never fit one merge, so VACUUM leaves the live segments apart
NO_MERGE = ["max_merged_segment_size = 64"]


def _fragment(ctx, c, idx: str, t: str, feed: Feeder, run: Run, p: dict) -> dict:
    """The fragmented index: `segments` small flushes, each leaving behind a pending list's pages between the live segments,
    and one VACUUM, which recycles those pages to the free list while (NO_MERGE) it leaves every segment in place: the free
    space is one run per flush with a live segment between each, not one contiguous stretch. No segment merged away and the file's
    size are the public evidence; index_info's metapage.free_runs (`meta_free_runs`, head: fix 1) the free list's own; and the
    measure twin's `free_runs` (read here and after the timed flushes where the binary has it, `free_runs_end`) the independent
    check (`check_twin`), which must agree with index_info's where a build has both."""
    _flush_loop(c, idx, feed, run, p["segments"], p.get("frag_threshold", p["threshold"]), timed=False, cap=p["segments"] * 1000)
    before = snap(ctx.observer(), idx)
    blocks_before = blocks(c, idx)
    c.execute(f"VACUUM {t}")
    after, runs = snap(ctx.observer(), idx), free_runs(ctx, idx)
    return {"segments_before_vacuum": before["segments"], "segments_after_vacuum": after["segments"], "merged_away": before["segments"] - after["segments"],
            "min_segments": p["min_segments"], "free_runs": runs, "meta_free_runs": after["meta_free_runs"], "blocks_before_vacuum": blocks_before, "blocks_after_vacuum": blocks(c, idx),
            "twin": "measure_manifest_state free_runs >= min_free_runs at the start and the end of the timed flushes, the same schedule on a measure build",
            "min_free_runs": p["min_free_runs"]}


def _free_runs_end(ctx, idx: str, frag: dict) -> None:
    """Both readings where the timed flushes end: index_info's (head) and the twin's (measure builds)."""
    frag["meta_free_runs_end"], frag["free_runs_end"] = snap(ctx.observer(), idx)["meta_free_runs"], free_runs(ctx, idx)


@case("flush_fragmented")
def case_flush_fragmented(ctx) -> dict:
    """Flushing INSERTs into a fragmented index (alternate segments removed by VACUUM): each flush must add one segment of
    1-8 pages and grow the file by fewer pages than it claims (it reused free pages)."""
    p, run = ctx.p, Run(ctx, "flush_fragmented")
    docs, t = pool(p["pool"], p["words"], ctx.seed), "rp_frag"
    c, idx = _setup(ctx, run, t, p["threshold"], extra=NO_MERGE)
    feed = Feeder(ctx, t, docs)
    with c:
        source = free_runs_source(ctx.binary, snap(ctx.observer(), idx), run.name)
        frag = _fragment(ctx, c, idx, t, feed, run, p)
        got = _flush_loop(c, idx, feed, run, p["need"]["flush"], p["threshold"])
        _free_runs_end(ctx, idx, frag)
    got.pop("took_us")
    run.evidence = {**frag, **got, "pages_range": list(p["pages"]), "threshold": p["threshold"], "free_runs_source": source}
    return run.record()


@case("fragmented_in_flight")
def case_fragmented_in_flight(ctx) -> dict:
    """The fragmented index plus abandoned claims left by cancelled flushes (8 or more, seeded with at most 200 cancellations), then
    flushing INSERTs and top-10 queries timed. The claims counted are those standing where timing starts, after the untimed flush of
    the pending list the cancelled statements left: that flush's swap frees the pending list's claim record and any released one
    (manifest.rs swap_then), and no other writer runs, so each record left is a dead writer's (Codex M4); `untimed_flush` shows the swap
    happened."""
    p, run = ctx.p, Run(ctx, "fragmented_in_flight")
    docs, t = pool(p["pool"], p["words"], ctx.seed), "rp_inflight"
    c, idx = _setup(ctx, run, t, p["frag_threshold"], rows=p["rows"], extra=NO_MERGE)
    feed = Feeder(ctx, t, docs)
    feed.next_id = 10_000_000
    with c:
        source = free_runs_source(ctx.binary, snap(ctx.observer(), idx), run.name)
        frag = _fragment(ctx, c, idx, t, feed, run, p)
        c.execute(f"ALTER INDEX {idx} SET (max_mutable_segment_size = {p['threshold']})")  # a flush long enough to cancel
        seed = _cancel_claims(ctx, c, idx, feed, run, p["threshold"], p["want_claims"], p["cancel"], p["cancel_cap"], by_claims=True)
        c.execute(f"ALTER INDEX {idx} SET (max_mutable_segment_size = {p['frag_threshold']})")
        before = snap(ctx.observer(), idx)
        feed.one(c, run)  # the big pending list flushes: not an observation
        run.us["flush"].clear()
        start = snap(ctx.observer(), idx)
        got = _flush_loop(c, idx, feed, run, p["need"]["flush"], p["frag_threshold"])
        _free_runs_end(ctx, idx, frag)
        _queries(ctx, c, t, p["need"]["query"], run)
    got.pop("took_us")
    untimed = {"generation_delta": start["generation"] - before["generation"], "segments_delta": start["segments"] - before["segments"], "pending_rows": start["pending_rows"]}
    run.evidence = {**frag, **got, "claims_before": start["claims"], "untimed_flush": untimed, "seeded_claims": seed["abandoned_before"], "want_claims": p["want_claims"],
                    "cancelled": seed["cancelled"], "attempts": seed["attempts"], "pages_range": list(p["pages"]), "threshold": p["frag_threshold"], "free_runs_source": source}
    return run.record()


def make_wal(ctx, segments: int) -> None:
    """`segments` WAL segment files made, then recycled by a CHECKPOINT (writepath.sh keeps 2 GB for recycling and runs no other
    checkpoint), so the case's statements reuse them as a running server does: a fresh cluster creates each segment it
    writes into, and the statement that crossed into one paid for it, 17 ms to 2 s (Task 10 U9)."""
    with ctx.connect("rp-wal") as c:
        c.execute(f"DO $$ BEGIN FOR i IN 1..{segments} LOOP PERFORM pg_logical_emit_message(false, 'wp', 'x'); PERFORM pg_switch_wal(); END LOOP; END $$")
        c.execute("CHECKPOINT")


def run_case(ctx) -> dict:
    name = ctx.a.case
    if name not in CASES:
        raise SystemExit(f"release_paths --case {name!r}: one of {', '.join(sorted(CASES))}")
    if ctx.p.get("wal_segments"):
        make_wal(ctx, ctx.p["wal_segments"])
    return CASES[name](ctx)
