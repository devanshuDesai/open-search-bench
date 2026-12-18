"""The per-task release check's cases (bitbm25 write-path plan, Task 10 Step 4; `writepath.py
release_paths --case C`): each path Task 10 touches, timed on a release build, one call one run.

A release build has no measure functions, so a case reads what a run does from the public JSON
(`bitbm25.index_info`, `backend_flushes`, `backend_merges`) and `pg_relation_size`, read outside the
timing. Every case states its path-validity contract (Codex finding 17) and enforces it on both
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
        # has reps x need of each, and its p99 is over 10,000 statements, not the 1,000 minimum
        return {"need": {"tail": 30, "new_page": 30} if smoke else {"tail": 1000, "new_page": 1000}, "reps": 2 if smoke else 10,
                "cap": 1_500 if smoke else 15_000, "words": 440, "pool": 400 if smoke else 2000, "warmup": 20 if smoke else 200}
    if name in ("flush_small", "flush_large"):
        small = name == "flush_small"
        return {"need": {"flush": (20 if small else 3) if smoke else 1000}, "cap": (40_000 if smoke else 400_000) if small else (30_000 if smoke else 5_000_000),
                "threshold": tuples.MIN_THRESHOLD if small else 2_621_440, "words": 160, "pool": 400 if smoke else (2000 if small else 20_000),
                "pages": (1, 8) if small else (65, None)}
    if name == "pending_flush_overflow":
        return {"need": {"flush": 20 if smoke else 24}, "batch": 50, "pool": 400 if smoke else 2000, "words": 440, "min_pages": 1000, "margin": 1.1}
    if name == "vacuum_noop":
        return {"need": {"vacuum": 20 if smoke else 24}, "rows": 2_000 if smoke else 20_000, "warmup": 2}
    if name in ("bulk_delete_warm", "bulk_delete_cold"):
        return {"need": {"vacuum": 20 if smoke else 24}, "rows": 2_000 if smoke else 10_000, "deleted": 10, "pending": 1000}
    raise KeyError(name)


# ---- what a run reads outside its timing ----

SIZE_FLUSHES = "SELECT bitbm25.backend_flushes(), pg_relation_size(%s::regclass)"
SIZE = "SELECT pg_relation_size(%s::regclass)"
INFO = "SELECT i FROM bitbm25.index_info(%s::regclass) AS i"
INSERT = "INSERT INTO {t} (id, body) VALUES (%s, %s)"


def blocks(c, idx: str) -> int:
    return int(c.execute(SIZE, [idx], prepare=True).fetchone()[0]) // BLOCK


def snap(c, idx: str) -> dict:
    """The index's public state: generation, segments, pending list, claims, cache files."""
    i = c.execute(INFO, [idx]).fetchone()[0]
    return {"generation": i["generation"], "segments": i["segments"]["count"], "seg_bytes": i["segments"]["bytes"], "excluded": i["segments"]["excluded"],
            "seg_rows": i["segments"]["rows"], "pending_rows": i["pending"]["rows"], "pending_bytes": i["pending"]["bytes"], "claims": i["metapage"]["claims"],
            "capacity": i["metapage"]["capacity"], "cache_files": i["cache"]["files"]}


def pool(n: int, words: int, seed: int) -> list[str]:
    """`n` documents, the same for the same seed: a run cycles through them (both sides, one order)."""
    return writepath_rows.rows("english", n, seed=seed, words=words)


class Run:
    """One run's observations by split, its evidence and its problems (any one makes it invalid)."""

    def __init__(self, ctx, name: str):
        self.ctx, self.name, self.p = ctx, name, ctx.p
        self.us: dict[str, list[float]] = {s: [] for s in NEED[name]}
        self.evidence: dict = {}
        self.problems: list[str] = []

    def timed(self, c, sql: str, args=None) -> float:
        s = time.perf_counter_ns()
        c.execute(sql, args, prepare=True) if args is not None else c.execute(sql)
        return (time.perf_counter_ns() - s) / 1000

    def record(self) -> dict:
        problems = list(self.problems)
        for split, q in NEED[self.name].items():
            need = self.p["need"][split] * self.p.get("reps", 1)
            if len(self.us[split]) < need:
                problems.append(f"undersized: {len(self.us[split])} observations in split {split}, {need} needed")
        rec = {"case": self.name, "splits": self.us, "evidence": self.evidence, "need": self.p["need"], "min_obs": {s: MIN_OBS[q] for s, q in NEED[self.name].items()}}
        problems += check(rec)
        rec["problems"] = problems
        rec["invalid"] = "; ".join(dict.fromkeys(problems)) or None
        return rec


# ---- the contracts as checks over a record (the run's own and pertask's) ----


def check(rec: dict) -> list[str]:
    """The case's path-validity contract over its record: what each statement's evidence must show."""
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


CHECKS = {"insert": _check_insert, "flush_small": _check_flush, "flush_large": _check_flush, "pending_flush_overflow": _check_overflow,
          "vacuum_noop": _check_noop, "bulk_delete_warm": _check_bulk, "bulk_delete_cold": _check_bulk}


# ---- the cases ----


def _setup(ctx, run: Run, t: str, threshold: int, rows: int = 0):
    from . import writepath as wp

    c = ctx.connect(f"rp-{run.name}")
    wp.table(c, t)
    if rows:
        wp._fill(c, t, rows, ctx.seed)
    wp.create_index(c, t, ctx.index_options([], threshold))
    ctx.read_back(c, t)  # before any cache file is removed or any timed statement (finding 19)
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
            s0, f0 = snap(c, idx), wp.flushes(c, ctx.have)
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
            s1, f1 = snap(c, idx), wp.flushes(c, ctx.have)
        reps.append({"statements": n + p["warmup"], "growth_blocks": b - b_start, "new_page_growth": grew, "other_growth": other, "segments": s1["segments"],
                     "generation_delta": s1["generation"] - s0["generation"], "flushes": None if f1 is None else f1 - f0, "pending_rows": s1["pending_rows"],
                     "start": {k: s0[k] for k in ("segments", "pending_rows", "claims", "generation")}, "tail": tail, "new_page": new})
    run.evidence = {"reps": reps}
    return run.record()


ROW_TRIGGER = writepath_rows.ROW_TRIGGER


def _flush_case(ctx, name: str) -> dict:
    """Single-row INSERTs, each timed, the flushing ones kept. To reach the next flush without a
    million statements, the pending list is filled untimed in batches that stop well short of the
    threshold (a batch that flushed anyway is a problem, never a timed observation) and the
    statements at the threshold are single-row, each followed by its flush check."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, name)
    docs, t = pool(p["pool"], p["words"], ctx.seed), f"rp_{name}"
    c, idx = _setup(ctx, run, t, p["threshold"])
    flushes, multi, fill_flushes = [], 0, 0
    per_row = max(len(d) for d in docs) * 1.3 + 64  # an upper bound of a record's bytes, raised by what batches show
    with c:
        prev, f_prev = snap(c, idx), wp.flushes(c, ctx.have)
        b_prev, n, next_id = blocks(c, idx), 0, 1
        while n < p["cap"] and len(run.us["flush"]) < p["need"]["flush"]:
            cur = snap(c, idx)
            k = min(int((p["threshold"] - cur["pending_bytes"]) / per_row) - 3, ROW_TRIGGER - 3 - cur["pending_rows"], 400)
            if k >= 2:
                c.execute(f"INSERT INTO {t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])",
                          [list(range(next_id, next_id + k)), [docs[(next_id + j) % len(docs)] for j in range(k)]])
                next_id, n = next_id + k, n + k
                after = snap(c, idx)
                if after["segments"] != cur["segments"]:
                    fill_flushes += 1
                    prev, f_prev, b_prev = after, wp.flushes(c, ctx.have), blocks(c, idx)
                    per_row *= 2
                else:
                    per_row = max(per_row, 1.25 * (after["pending_bytes"] - cur["pending_bytes"]) / k)
                continue
            us = run.timed(c, INSERT.format(t=t), [next_id, docs[next_id % len(docs)]])
            next_id, n = next_id + 1, n + 1
            f, size = c.execute(SIZE_FLUSHES, [idx], prepare=True).fetchone()
            f, b = int(f), int(size) // BLOCK
            if f > f_prev:
                if f - f_prev > 1:
                    multi += 1
                s = snap(c, idx)
                pages = math.ceil((s["seg_bytes"] - prev["seg_bytes"]) / s["capacity"])
                run.us["flush"].append(us)
                flushes.append({"pages": pages, "segments_delta": s["segments"] - prev["segments"], "generation_delta": s["generation"] - prev["generation"],
                                "growth_blocks": b - b_prev, "pending_rows_after": s["pending_rows"]})
                prev = s
            f_prev, b_prev = f, b
    if fill_flushes:
        run.problems.append(f"{fill_flushes} untimed fill batches flushed")
    run.evidence = {"flushes": flushes, "multi_flush": multi, "rows": n, "threshold": p["threshold"], "pages_range": list(p["pages"]), "fill_flushes": fill_flushes}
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
                s = snap(c, idx)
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
            after = snap(c, idx)
            c.execute(f"ALTER INDEX {idx} SET (max_mutable_segment_size = {wp.NO_FLUSH})")
            run.us["flush"].append(us)
            reps.append({"pending_bytes_before": s["pending_bytes"], "pending_rows_before": s["pending_rows"], "pending_rows_after": after["pending_rows"],
                         "segments_delta": after["segments"] - s["segments"], "flushes": wp.flushes(c, ctx.have) - f0, "min_pages": p["min_pages"], "block": BLOCK})
    run.evidence = {"reps": reps}
    return run.record()


@case("vacuum_noop")
def case_vacuum_noop(ctx) -> dict:
    """VACUUM of a table whose index has nothing to do: after warm-up VACUUMs settle it, each
    timed VACUUM must leave the generation, segment count and pending list unchanged."""
    from . import writepath as wp

    p, run = ctx.p, Run(ctx, "vacuum_noop")
    c, idx = _setup(ctx, run, "rp_noop", wp.NO_FLUSH, rows=p["rows"])
    t, reps = "rp_noop", []
    with c:
        for _ in range(p["warmup"]):
            c.execute(f"VACUUM {t}")
        for _ in range(p["need"]["vacuum"]):
            before = snap(c, idx)
            run.us["vacuum"].append(run.timed(c, f"VACUUM {t}"))
            after = snap(c, idx)
            reps.append({"generation_delta": after["generation"] - before["generation"], "segments_delta": after["segments"] - before["segments"],
                         "bytes_delta": after["seg_bytes"] - before["seg_bytes"], "excluded_delta": after["excluded"] - before["excluded"],
                         "claims_delta": after["claims"] - before["claims"], "pending_rows": after["pending_rows"]})
    run.evidence = {"reps": reps}
    return run.record()


def _bulk_delete(ctx, cold: bool) -> dict:
    from . import writepath as wp

    name = "bulk_delete_cold" if cold else "bulk_delete_warm"
    p, run = ctx.p, Run(ctx, name)
    docs, t, reps = pool(400, 120, ctx.seed + 7), "rp_bulk", []
    data = None
    for rep in range(p["need"]["vacuum"]):
        c, idx = _setup(ctx, run, t, wp.NO_FLUSH, rows=p["rows"])
        try:
            data = data or c.execute("SHOW data_directory").fetchone()[0]
            if cold and p["pending"]:
                ids = list(range(10_000_000, 10_000_000 + p["pending"]))
                c.execute(f"INSERT INTO {t} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [ids, [docs[j % len(docs)] for j in range(p["pending"])]])
            lo = 100 + rep
            c.execute(f"DELETE FROM {t} WHERE id >= %s AND id < %s", [lo, lo + p["deleted"]])
            before = snap(c, idx)  # read before the cache files go: index_info opens them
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
            after = snap(c, idx)
        finally:
            c.close()
        reps.append({"deleted": p["deleted"], "excluded_delta": after["excluded"] - before["excluded"], "segments_delta": after["segments"] - before["segments"],
                     "pending_rows_before": before["pending_rows"], "pending_rows_after": after["pending_rows"], "pending": p["pending"],
                     "cache_files_before_vacuum": left})
    run.evidence = {"cold": cold, "reps": reps}
    return run.record()


def _cache_files(data: str) -> int:
    return sum(len(fs) for _, _, fs in os.walk(os.path.join(data, "bitbm25_cache")))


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


def run_case(ctx) -> dict:
    name = ctx.a.case
    if name not in CASES:
        raise SystemExit(f"release_paths --case {name!r}: one of {', '.join(sorted(CASES))}")
    return CASES[name](ctx)
