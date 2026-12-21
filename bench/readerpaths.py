"""Top-10 readers beside flushing writers (bitbm25 write-path plan, Task 10; `writepath.py reader_release` and
`extending_readers`).

`reader_release` runs on release builds: eight reader sessions in a closed loop of top-10 queries, a few writers flushing
single-row INSERTs beside them, in three cases that differ in where a flush's claim comes from:
- `empty`: a fresh index with no free page, so every claim extends the file;
- `fragmented`: a fixture of live segments with a recycled free run between each (merge off; releasepaths._fragment), so claims reuse
  free runs and the file stays flat;
- `pressure`: `empty` with the server's `shared_buffers = 16MB` (writepath.sh sets it for this case) and eight more writers inserting
  without pause, valid only if client backends evicted and wrote dirty buffers meanwhile (`pg_stat_io`).
No overlap filter exists on a release build (no extension windows): every reader query of the case counts, so the statistic is the
p50 and p999 over all of them (10,000 queries at least for the p999). With merge on, a writer's flush attempts a merge: the run is
valid only if every writer's own `backend_merges` merges delta is above zero, the generation advanced by more than the flushes
(each merge is a swap) and the segment count rose by less than the flushes; the writers' flushing statements are the
"publication under ordinary contention" path (their p99), which also needs each of those writers to have waited to publish:
`measure_waits`' publication_waits on a measure build (the path's measure twin, `check_twin`), and on a release build, which counts
every kind of structure-lock wait together, at least one wait of any kind.

`extending_readers` runs on head's measure build (it reads `measure_extension_windows`, which W0m doesn't define): see `cmd_extending_readers`.
"""

import threading
import time

from . import releasepaths as rp
from . import tuples, writes

CASES = ("empty", "fragmented", "pressure")
IO = "SELECT coalesce(sum(evictions), 0), coalesce(sum(writes), 0) FROM pg_stat_io WHERE backend_type = 'client backend' AND context = 'normal'"


def params(case: str | None, smoke: bool) -> dict:
    if case is None:
        return {}
    if case not in CASES:
        raise SystemExit(f"reader_release --case {case!r}: one of {', '.join(CASES)}")
    return {"need": {"query": 400 if smoke else 10_000, "writer_flush": 20 if smoke else 1000}, "readers": 8, "writers": {"empty": 4, "fragmented": 8, "pressure": 4}[case],
            "pressure_writers": 8 if case == "pressure" else 0, "rows": 2000 if smoke else 20_000, "threshold": tuples.MIN_THRESHOLD, "words": 160, "pool": 400,
            "segments": 100 if smoke else 2400, "seconds": 120 if smoke else 1200, "shared_buffers": "16MB" if case == "pressure" else None}


def cmd_reader_release(ctx) -> dict:
    """One run of a case (see the module): every reader query counted, each writer's own counters read before and after."""
    from . import writepath as wp

    p, case = ctx.p, ctx.a.case
    run = rp.Run.__new__(rp.Run)
    run.ctx, run.name, run.p, run.evidence, run.problems = ctx, "reader_release", p, {}, []
    merge_on = bool(ctx.tuple_ and ctx.tuple_.merge)  # the merge evidence: this server's own merges (HEAD's)
    # the writers' flushing statements are a judged path only on a merge-on schedule with four writers (publication under ordinary
    # contention), collected on both sides: W0 runs the schedule with merge off (Codex I3)
    run.splits = {"query": "p999", **({"writer_flush": "p99"} if ctx.schedule and ctx.schedule.merge and case == "empty" else {})}
    run.us = {k: [] for k in run.splits}
    need_flush = p["need"]["writer_flush"] if "writer_flush" in run.splits else 0
    docs, t = rp.pool(p["pool"], p["words"], ctx.seed), "rp_readers"
    extra = rp.NO_MERGE if case == "fragmented" and not merge_on else []
    c, idx = rp._setup(ctx, run, t, p["threshold"], rows=p["rows"], extra=extra)
    qs = wp._queries(p["readers"] * 50, ctx.seed)
    frag, sb = None, None
    with c:
        if case == "fragmented":
            if merge_on:
                raise SystemExit("reader_release fragmented runs merge off: with merge on a flush's merge would join the live segments")
            feed = rp.Feeder(ctx, t, docs)
            feed.next_id = 10_000_000  # above the table's rows
            frag = rp._fragment(ctx, c, idx, t, feed, run, {**p, "min_free_runs": 1, "min_segments": p["segments"]})
        sb = c.execute("SHOW shared_buffers").fetchone()[0]
        fsync = c.execute("SHOW fsync").fetchone()[0] == "on"
        before, blocks0 = rp.snap(ctx.observer(), idx), rp.blocks(c, idx)
        io0 = [int(x) for x in c.execute(IO).fetchone()] if case == "pressure" else None
        stop = threading.Event()
        writers, errors, flushed = [], [], {}

        def writer(w: int, pause: bool):
            try:
                with ctx.connect(f"rp-writer{w}") as wc:
                    st = {"w": w, "flushes": 0, "merges": None, "rows": 0, "pause": pause}
                    m0 = writes.observe_txn(wc, ctx.have).get("merges") if "backend_merges" in ctx.have else None
                    pub0 = publication_waits(wc, ctx.have)
                    f_prev, k = wp.flushes(wc, ctx.have), 0
                    while not stop.is_set():
                        k += 1
                        i = 100_000_000 * (w + 1) + k
                        us = run.timed(wc, rp.INSERT.format(t=t), [i, docs[(i + w) % len(docs)]])
                        f = wp.flushes(wc, ctx.have)
                        if f > f_prev:
                            st["flushes"] += f - f_prev
                            flushed[w] = st["flushes"]
                            if not pause and "writer_flush" in run.us:
                                run.us["writer_flush"].append(us)  # a list append is atomic: the main loop reads its length
                            f_prev = f
                    st["rows"] = k
                    if m0 is not None:
                        m1 = writes.observe_txn(wc, ctx.have)["merges"]
                        st["merges"] = {x: m1[x] - m0.get(x, 0) for x in m1}
                    st["publication_waits"] = None if pub0 is None else publication_waits(wc, ctx.have) - pub0
                    writers.append(st)
            except Exception as e:  # noqa: BLE001 - raised below
                errors.append(f"writer {w}: {e!r}")
                stop.set()

        def reader(r: int):
            try:
                with ctx.connect(f"rp-reader{r}") as rc:
                    k = r
                    while not stop.is_set():
                        run.us["query"].append(run.timed(rc, writes.TOP10.format(t=t), [qs[k % len(qs)]]))
                        k += p["readers"]
            except Exception as e:  # noqa: BLE001 - raised below
                errors.append(f"reader {r}: {e!r}")
                stop.set()

        ths = [threading.Thread(target=writer, args=(w, False)) for w in range(p["writers"])]
        ths += [threading.Thread(target=writer, args=(100 + w, True)) for w in range(p["pressure_writers"])]
        ths += [threading.Thread(target=reader, args=(r,)) for r in range(p["readers"])]
        end = time.monotonic() + p["seconds"]
        for th in ths:
            th.start()
        while time.monotonic() < end and not errors:
            time.sleep(0.2)
            if (len(run.us["query"]) >= p["need"]["query"] and len(run.us.get("writer_flush", [])) >= need_flush
                    and all(flushed.get(w, 0) >= 1 for w in range(p["writers"]))):
                break
        stop.set()
        for th in ths:
            th.join()
        after, blocks1 = rp.snap(ctx.observer(), idx), rp.blocks(c, idx)
        io1 = [int(x) for x in c.execute(IO).fetchone()] if case == "pressure" else None
    if errors:
        raise RuntimeError("; ".join(errors))
    run.evidence = {"case": case, "merge_on": merge_on, "shared_buffers": sb, "expected_shared_buffers": p["shared_buffers"] or "1GB",
                    "writers": [{"w": s["w"], "flushes": s["flushes"], "rows": s["rows"], "merges": (s["merges"] or {}).get("merges"),
                                 "publish_wait_ms": (s["merges"] or {}).get("publish_wait_ms"), "structure_waits": (s["merges"] or {}).get("structure_waits"),
                                 "publication_waits": s["publication_waits"], "pressure": s["pause"]} for s in sorted(writers, key=lambda s: s["w"])],
                    "generation_delta": after["generation"] - before["generation"], "segments_delta": after["segments"] - before["segments"],
                    "growth_blocks": blocks1 - blocks0, "io_delta": None if io0 is None else [b - a for a, b in zip(io0, io1)], "fragment": frag,
                    "queries": len(run.us["query"])}
    rec = run.record()
    rec["problems"] += check(rec)
    rec["invalid"] = "; ".join(dict.fromkeys(rec["problems"])) or None
    # a declared ceiling run (tuples.CEILING_RUNS): every writer's own counters, pressure writers' too; writepath names its run_id
    rec["fsync"], rec["merge_counters"] = fsync, writes.merge_counters([s["merges"] for s in writers])
    return rec


def check(rec: dict) -> list[str]:
    """`reader_release`'s validity contract over its record."""
    e, out = rec["evidence"], []
    if e["shared_buffers"] != e["expected_shared_buffers"]:
        out.append(f"shared_buffers {e['shared_buffers']}, the case needs {e['expected_shared_buffers']}")
    flushing = [x for x in e["writers"] if not x["pressure"]]
    if any(x["flushes"] < 1 for x in flushing):
        out.append(f"a writer flushed nothing: {[x['flushes'] for x in flushing]}")
    if e["case"] == "empty" and e["growth_blocks"] <= 0:
        out.append("the empty case's flushes never extended the file")
    if e["case"] == "fragmented" and e["growth_blocks"] >= max(1, sum(x["flushes"] for x in flushing)) * 6:
        out.append(f"the fragmented case's file grew {e['growth_blocks']} pages: no free run was used")
    if e["case"] == "pressure":
        ev, wr = e["io_delta"] or (0, 0)
        if ev <= 0 or wr <= 0:
            out.append(f"no buffer pressure: client backends evicted {ev} and wrote {wr} buffers")
    if e["merge_on"]:
        total = sum(x["flushes"] for x in flushing)
        if any(not x["merges"] for x in flushing):
            out.append(f"a writer merged nothing: {[x['merges'] for x in flushing]}")
        if e["generation_delta"] <= total:
            out.append(f"generation +{e['generation_delta']} for {total} flushes: no merge swap beyond them")
        if e["segments_delta"] >= total:
            out.append(f"segments +{e['segments_delta']} for {total} flushes: the count never fell short of the flushes")
        # each timed writer's own: one writer's waits don't show another's statements contended (finding 18). A wait counts only after a
        # first conditional miss (publish_wait_ms also times a lock taken at once), and only publication's (Codex M3): measure_waits'
        # publication_waits where read; a release build's structure_waits counts every kind, so there it is necessary, not enough
        idle = [x["w"] for x in flushing if x.get("publication_waits") == 0]
        if idle:
            out.append(f"no publication wait for writers {idle} (measure_waits publication_waits 0): their flushing statements' contention isn't shown")
        missed = [x["w"] for x in flushing if x.get("publication_waits") is None and not x["structure_waits"]]
        if missed:
            out.append(f"no structure-lock wait of any kind for writers {missed} (structure_waits 0): none of their flushing statements waited to publish")
    return out


def check_twin(rec: dict) -> list[str]:
    """rr_on_empty's measure twin (pertask; Codex M3): the same case and schedule on HEAD's measure build, where each measured writer's
    own publication_waits is read and, by `check`, positive."""
    unread = [x["w"] for x in rec["evidence"]["writers"] if not x["pressure"] and x.get("publication_waits") is None]
    if unread:
        return [f"no publication_waits read for writers {unread}: a twin runs on a measure build"]
    return check(rec)


def publication_waits(c, have: set[str]) -> int | None:
    """This backend's waits to publish an inserter's merge, each after a first conditional miss (cumulative; measure builds)."""
    if "measure_waits" not in have:
        return None
    got = writes._cols(c.execute("SELECT * FROM bitbm25.measure_waits()")).get("publication_waits")
    return None if got is None else int(got)


# ---- extending_readers (measure builds) ----

SITES = ("extend", "hold", "swap", "publish")
MIN_QUERIES_PER_SITE = 100  # reader queries overlapping each site's windows of the intended kind, per case
P999_QUERIES = 10_000  # 10 / (1 - 0.999): counted queries a p999 reads
WINDOW_COLUMNS = tuples.EXTENSION_WINDOW_COLUMNS
WINDOWS = "SELECT * FROM bitbm25.measure_extension_windows()"


def extending_params(case: str | None, smoke: bool) -> dict:
    if case is None:
        return {}
    p = params(case, smoke)
    p["need_per_site"] = 20 if smoke else MIN_QUERIES_PER_SITE
    p["need"]["counted"] = 200 if smoke else P999_QUERIES
    p["min_free_runs"] = 150 if smoke else 500
    return p


def overlapping(queries: list[tuple[int, int]], windows: list[dict], kind: str) -> dict[str, int]:
    """Per site, the reader queries (start, end in Unix us) that overlap a window of `kind` at that site; and under `any`, the queries that
    overlap such a window at any site. A query that overlaps only other kinds (an append's page, a flush beside a merge) never counts."""
    ws = {s: sorted((w["start_us"], w["end_us"]) for w in windows if w["kind"] == kind and w["site"] == s) for s in SITES}
    out = {s: 0 for s in SITES} | {"any": 0}
    for a, b in queries:
        hit = False
        for s, spans in ws.items():
            if any(x < b and y > a for x, y in spans):
                out[s] += 1
                hit = True
        out["any"] += hit
    return out


EXTEND_STEP = 64  # pages: alloc.rs extends a claim of at most this many inside its one hold, a larger one outside its holds
PATH_SHAPE = {"flush": "in_hold", "merge": "pre_extended"}  # the claim shape each intended kind's path takes


def claims(windows: list[dict], kind: str) -> list[dict]:
    """Each claim of `kind`, by identity (the writer that drained its windows and the statement after which it did) and size (its holds'
    pages), with its shape: `in_hold` (at most EXTEND_STEP pages, one hold, nothing extended outside it), `pre_extended` (over EXTEND_STEP
    pages, the first hold extending nothing, the rest extended outside holds), or `other`."""
    by: dict[tuple, list[dict]] = {}
    for w in windows:
        if w["kind"] == kind:
            by.setdefault((w["writer"], w["statement"]), []).append(w)
    out = []
    for (writer, statement), ws in sorted(by.items()):
        holds = sorted((w for w in ws if w["site"] == "hold"), key=lambda w: w["start_us"])
        extends = sum(1 for w in ws if w["site"] == "extend")
        pages = sum(h["pages"] for h in holds)
        shape = ("in_hold" if len(holds) == 1 and not extends and pages <= EXTEND_STEP
                 else "pre_extended" if pages > EXTEND_STEP and holds and holds[0]["blocks"] == 0 else "other")
        out.append({"writer": writer, "statement": statement, "pages": pages, "holds": len(holds), "extends": extends, "shape": shape})
    return out


def path_windows(windows: list[dict], intended: str) -> tuple[list[dict], list[dict]]:
    """The windows of `intended` whose claim has the path's shape (only these count a reader's query), and every claim of that kind."""
    cl = claims(windows, intended)
    ok = {(c["writer"], c["statement"]) for c in cl if c["shape"] == PATH_SHAPE[intended]}
    return [w for w in windows if w["kind"] == intended and (w["writer"], w["statement"]) in ok], cl


def required_sites(intended: str) -> tuple[str, ...]:
    """The sites a case must reach. A merge's claim over 64 pages extends outside any metapage hold, so all four exist; a flush claim of at most
    64 pages extends inside its hold (alloc.rs), so no `extend` window outside a hold exists to overlap: requiring it would make every
    merge-off case invalid however many holds, swaps and publications the readers overlap. A claim of the other shape isn't counted at all
    (`path_windows`; finding 12)."""
    return SITES if intended == "merge" else ("hold", "swap", "publish")


def validate_case(case: str, intended: str, queries: list[tuple[int, int]], windows: list[dict], growth_blocks: int, p: dict, *, merge_extended: int | None = None,
                  io_delta: tuple[int, int] | None = None, shared_buffers: str | None = None, free_runs: tuple[int, int] | None = None) -> list[str]:
    """Why a case's record can't be read (R28's missing): the four sites each below `need_per_site` queries over windows of the intended
    kind whose claim has the path's shape (`path_windows`; finding 12), windows without a claim identity, windows
    whose blocks (every kind, `append` included, every writer) don't sum to the file's growth, a head merge-on case whose `merge` windows'
    blocks differ from its `extended_blocks` delta, too few counted queries for a p999, no buffer pressure in the pressure case, a
    fragmented case that lost its free runs, a window record with no `site`."""
    out = []
    if any(not all(c in w for c in WINDOW_COLUMNS) for w in windows):
        return [f"windows without the {len(WINDOW_COLUMNS)} columns {WINDOW_COLUMNS} (a four-column record has no site)"]
    if any("writer" not in w or "statement" not in w for w in windows):
        return ["windows without their claim identity (the writer and statement that drained them): no claim's size or shape can be read"]
    counted, cl = path_windows(windows, intended)
    got = overlapping(queries, counted, intended)
    sites = required_sites(intended)
    low = {s: got[s] for s in sites if got[s] < p["need_per_site"]}
    if low:
        off = [c for c in cl if c["shape"] != PATH_SHAPE[intended]]
        why = f"; {len(off)} of {len(cl)} {intended} claims aren't the {PATH_SHAPE[intended]} path (first {off[0]}), so their windows don't count" if off else ""
        out.append(f"queries overlapping `{intended}` windows by site {got}: under {p['need_per_site']} at {sorted(low)} (growth of other kinds never makes a case valid){why}")
    total = sum(w["blocks"] for w in windows)
    if total != growth_blocks:
        out.append(f"the windows' blocks sum to {total}, the file grew {growth_blocks}: an extension went unattributed")
    if merge_extended is not None:
        merged = sum(w["blocks"] for w in windows if w["kind"] == "merge")
        if merged != merge_extended:
            out.append(f"merge windows' blocks {merged} differ from backend_merges' extended_blocks delta {merge_extended}")
    if got["any"] < p["need"]["counted"]:
        out.append(f"{got['any']} counted queries, a p999 needs {p['need']['counted']}")
    if case == "pressure":
        if shared_buffers != "16MB":
            out.append(f"shared_buffers {shared_buffers}, the pressure case needs 16MB")
        if not io_delta or io_delta[0] <= 0 or io_delta[1] <= 0:
            out.append(f"no buffer pressure: client backends evicted/wrote {io_delta}")
    if case == "fragmented" and (not free_runs or min(free_runs) < p["min_free_runs"]):
        out.append(f"free_runs {free_runs} (start, end): the fragmentation must keep {p['min_free_runs']} runs through the timed interval")
    return out


def hold_pages(windows: list[dict]) -> dict:
    """The distribution of the `pages` the `hold` windows recorded for their claims (merge-off rows cover small claims)."""
    import numpy as np

    xs = [w["pages"] for w in windows if w["site"] == "hold" and w["kind"] == "flush"]
    return {"n": len(xs), "p50": float(np.percentile(xs, 50)), "p99": float(np.percentile(xs, 99)), "max": max(xs)} if xs else {"n": 0}


def cmd_extending_readers(ctx) -> dict:
    """Eight readers in a closed loop of top-10 queries, each query's start and end in Unix us from this host's clock (the server's), beside
    flushing writers; each writer drains `measure_extension_windows()` after every statement. The intended kind is `merge` on head's merge-on
    runs, `flush` on every other side. See `validate_case` for what makes a case valid; the record keeps every window and query so a verdict
    can be recomputed. Needs head's measure build: W0m defines no extension windows."""
    from . import writepath as wp

    if "measure_extension_windows" not in ctx.have:
        raise SystemExit(f"extending_readers reads measure_extension_windows, and {ctx.binary} defines no measure_extension_windows (head-m@T11 alone does; "
                         "a W0m side's extending_reader rows read as observer absent, never zero)")
    p, case = ctx.p, ctx.a.case
    merge_on = bool(ctx.tuple_ and ctx.tuple_.merge) and ctx.binary not in writes.W0_KINDS
    intended = "merge" if merge_on else "flush"
    run = rp.Run.__new__(rp.Run)
    run.ctx, run.name, run.p, run.evidence, run.problems, run.splits, run.us = ctx, "extending_readers", p, {}, [], {}, {}
    docs, t = rp.pool(p["pool"], p["words"], ctx.seed), "rp_extending"
    c, idx = rp._setup(ctx, run, t, p["threshold"], rows=p["rows"], extra=rp.NO_MERGE if case == "fragmented" else [])
    qs = wp._queries(p["readers"] * 50, ctx.seed)
    queries, windows, errors, free_runs, extended = [], [], [], None, []
    with c:
        if case == "fragmented":
            feed = rp.Feeder(ctx, t, docs)
            feed.next_id = 10_000_000
            rp._fragment(ctx, c, idx, t, feed, run, {**p, "min_free_runs": 1, "min_segments": p["segments"]})
            if merge_on:  # the merges that follow claim cap-sized outputs from the fragmented list
                c.execute(f"ALTER INDEX {idx} RESET (max_merged_segment_size)")
                c.execute(f"ALTER INDEX {idx} SET (merge_on_insert = true)")
        sb = c.execute("SHOW shared_buffers").fetchone()[0]
        free0 = int(c.execute("SELECT free_runs FROM bitbm25.measure_manifest_state(%s::regclass)", [idx]).fetchone()[0]) if "measure_manifest_state" in ctx.have else None
        before, blocks0 = rp.snap(ctx.observer(), idx), rp.blocks(c, idx)
        io0 = [int(x) for x in c.execute(IO).fetchone()] if case == "pressure" else None
        stop, lock = threading.Event(), threading.Lock()

        def writer(w: int):
            try:
                with ctx.connect(f"rp-xwriter{w}") as wc:
                    k = 0
                    wc.execute(WINDOWS).fetchall()  # drain: this backend's windows since its last call
                    m0w = writes.observe_txn(wc, ctx.have).get("merges") if merge_on else None
                    while not stop.is_set():
                        k += 1
                        i = 100_000_000 * (w + 1) + k
                        wc.execute(rp.INSERT.format(t=t), [i, docs[(i + w) % len(docs)]], prepare=True)
                        got = [{**x, "writer": w, "statement": k} for x in _window_rows(wc.execute(WINDOWS))]  # each claim's identity
                        if got:
                            with lock:
                                windows.extend(got)
                    if m0w is not None:  # this writer's own merges' claimed blocks
                        extended.append(writes.observe_txn(wc, ctx.have)["merges"]["extended_blocks"] - m0w.get("extended_blocks", 0))
            except Exception as e:  # noqa: BLE001 - raised below
                errors.append(f"writer {w}: {e!r}")
                stop.set()

        def reader(r: int):
            try:
                with ctx.connect(f"rp-xreader{r}") as rc:
                    k = r
                    while not stop.is_set():
                        a = int(time.time() * 1e6)
                        rc.execute(writes.TOP10.format(t=t), [qs[k % len(qs)]]).fetchall()
                        b = int(time.time() * 1e6)
                        with lock:
                            queries.append((a, b))
                        k += p["readers"]
            except Exception as e:  # noqa: BLE001 - raised below
                errors.append(f"reader {r}: {e!r}")
                stop.set()

        ths = [threading.Thread(target=writer, args=(w,)) for w in range(p["writers"] + p["pressure_writers"])] + [threading.Thread(target=reader, args=(r,)) for r in range(p["readers"])]
        end = time.monotonic() + p["seconds"]
        for th in ths:
            th.start()
        while time.monotonic() < end and not errors:
            time.sleep(0.5)
            with lock:
                done = overlapping(list(queries), path_windows(list(windows), intended)[0], intended)
            if all(done[s] >= p["need_per_site"] for s in required_sites(intended)) and done["any"] >= p["need"]["counted"]:
                break
        stop.set()
        for th in ths:
            th.join()
        after, blocks1 = rp.snap(ctx.observer(), idx), rp.blocks(c, idx)
        free1 = int(c.execute("SELECT free_runs FROM bitbm25.measure_manifest_state(%s::regclass)", [idx]).fetchone()[0]) if "measure_manifest_state" in ctx.have else None
        io1 = [int(x) for x in c.execute(IO).fetchone()] if case == "pressure" else None
    if errors:
        raise RuntimeError("; ".join(errors))
    free_runs = (free0, free1) if free0 is not None else None
    merge_extended = sum(extended) if merge_on else None  # the merges ran in the writers' sessions: their own extended_blocks deltas
    why = validate_case(case, intended, queries, windows, blocks1 - blocks0, p, merge_extended=merge_extended, shared_buffers=sb,
                        io_delta=None if io0 is None else (io1[0] - io0[0], io1[1] - io0[1]), free_runs=free_runs)
    on_path, cl = path_windows(windows, intended)
    counted = [b - a for a, b in queries if any(w["start_us"] < b and w["end_us"] > a for w in on_path)]
    return {"case": case, "intended": intended, "merge_on": merge_on, "evidence": {"case": case, "shared_buffers": sb, "growth_blocks": blocks1 - blocks0, "free_runs": free_runs,
            "overlap": overlapping(queries, on_path, intended), "hold_pages": hold_pages(windows), "windows": len(windows), "queries": len(queries),
            "claims": cl, "path_shape": PATH_SHAPE[intended],
            "generation_delta": after["generation"] - before["generation"]}, "overlapped_us": counted, "problems": why, "invalid": "; ".join(why) or None,
            "windows": windows, "query_spans": queries}


def _window_rows(cur) -> list[dict]:
    names = [d.name for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]
