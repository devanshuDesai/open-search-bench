"""Reads results/*.jsonl and says, for each criterion of criteria.json, pass, FAIL or not run; then what was measured, losses included.

  report.py [RESULTS_DIR] [--stage a ...] [--json]      exit 0: every criterion of the stages with results passed; 1: one failed;
                                                        2: none failed, but one could not be judged: no result, or the run was
                                                        too short or too small for it, and the verdict says so
It drops no line: lines it cannot read or place are counted and shown, and a line made under other criteria is a failure.
"""
import argparse, hashlib, json, statistics as st, sys
from collections import defaultdict
from pathlib import Path

SHORT, ONE = "too short", "one computer"  # verdicts of small runs
HERE = Path(__file__).resolve().parent
CR = json.loads((HERE / "criteria.json").read_text())
SHA = hashlib.sha256((HERE / "criteria.json").read_bytes()).hexdigest()[:12]
checks, notes = [], []  # (stage, what, verdict, detail)


def check(stage, what, ok, detail=""):
    """ok: True, False, None (no result), or a text: why the run could not meet the condition, so that it is neither a pass nor a failure."""
    checks.append((stage, what, f"not run ({ok})" if isinstance(ok, str) else "not run" if ok is None else "pass" if ok else "FAIL", detail))


def med(rows, f):
    v = [r[f] for r in rows if r.get(f) is not None]
    return st.median(v) if v else None


def num(x, d=2):
    return "-" if x is None else f"{x:,.0f}" if abs(x) >= 1000 else f"{x:.{d}f}" if isinstance(x, float) else str(x)


def table(head, rows):
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(r[i]) for r in [head] + rows) for i in range(len(head))]
    for r in [head, ["-" * x for x in w]] + rows:
        print("  " + "  ".join(c.ljust(w[i]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(r)).rstrip())
    print()


# ---------------------------------------------------------------- stage a
FAMILY = {"calipers": "calipers", "calipers_sqrt": "calipers", "hnsw_16_64": "hnsw", "hnsw_16_200": "hnsw", "hnsw_32_400": "hnsw", "hnsw1_16_200": "hnsw"}


def cells(rows):
    """(host, dataset, mem) -> target -> engine -> measurement medians over the rounds."""
    by = defaultdict(list)
    for r in rows:
        if r["kind"] in ("one", "capacity", "open"):
            by[r["host"], r["dataset"], r["mem"], r["target"], r["engine"], r["kind"] + (f" {r['fraction']}" if r["kind"] == "open" else "")].append(r)
    out = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    for (h, d, m, t, e, k), v in by.items():
        out[h, d, m][t][e][k] = dict(rounds=len(v), qps=med(v, "qps"), p50=med(v, "p50_ms"), p95_ms=med(v, "p95_ms"), p99_ms=med(v, "p99_ms"), p999=med(v, "p999_ms"),
                                     recall=min(r["recall"] for r in v), cpu=med(v, "srv_cpu_ms"), cli=max(r.get("cli_share", 0) for r in v),
                                     unserved=sum(r.get("unserved", 0) for r in v), short=sum(r.get("short", 0) for r in v), clients=v[0].get("clients"))
    return out


def stage_a(rows):
    c = CR["a"]
    for r in rows:
        if r["kind"] == "truth":
            check("a", f"truth equals a sequential scan, {r['host']} {r['dataset']}", r["mismatched"] <= c["truth_max_mismatch"], f"{r['mismatched']} of {r['queries']} queries differ")
    built = {(r["host"], r["dataset"], r["engine"]): r for r in rows if r["kind"] == "build"}
    if built:
        print("Stage a, builds")
        table(["host dataset engine", "minutes", "index MB", "peak MB", "written MB", "CPU min", "result"],
              [[" ".join(k), num(r["seconds"] / 60, 1), num(r["index_mb"]), num(r["peak_mb"]), num(r["written_mb"]), num(r["cpu_s"] / 60, 1), r.get("error", "ok")[:60]] for k, r in built.items()])
    ram = {r["host"]: r["memory_mb"] for r in rows if r["kind"] == "versions" and r.get("memory_mb")}
    table_mb = {(r["host"], r["dataset"]): r["table_mb"] for r in rows if r["kind"] == "load"}
    for (h, d, e), r in built.items():  # (a comparison in which one index is in memory and the other is not must say so)
        need = r["index_mb"] + table_mb.get((h, d), 0)
        if r.get("index_mb") and h in ram and need > 0.8 * ram[h]:
            notes.append(f"{h} {d}: {e}'s index ({num(r['index_mb'])} MB) and the table ({num(table_mb.get((h, d), 0))} MB) do not fit in {num(0.8 * ram[h])} MB, 80% of the machine's memory" + ("; the index alone does" if r["index_mb"] <= 0.8 * ram[h] else "; the index alone does not either"))
    tuned = {(r["host"], r["dataset"], r["engine"], r["target"]): r for r in rows if r["kind"] == "tuned"}
    allc, losses = cells(rows), []
    for (h, d, m), targets in allc.items():
        for t in sorted(set(targets) | set(c["targets"])):
            es = targets.get(t, {})
            names = sorted(set(es) | {e for (hh, dd, e, tt) in tuned if (hh, dd, tt) == (h, d, t)})
            print(f"Stage a, {h}, {d}, memory {m}, recall target {t}")
            row = []
            for e in names:
                x, cap = es.get(e, {}), es.get(e, {}).get("capacity")
                tn = tuned.get((h, d, e, t), {})
                if not cap:
                    row.append([e, "no setting reaches it: best " + num(tn.get("recall"), 4) if tn and tn.get("setting") is None else "no result"] + ["-"] * 9)
                    continue
                o = x.get("one", {})
                row.append([e, f"{tn.get('family', '')}={tn.get('setting', '')}", num(cap["recall"], 4), num(o.get("p50")), num(o.get("p95_ms")), num(o.get("p99_ms")), num(cap["qps"]), num(cap["cpu"], 3)]
                           + [f"{num(x[k]['p95_ms'])}/{num(x[k]['p99_ms'])}/{num(x[k]['p999'])}" if k in x else "-" for k in ("open 0.5", "open 0.7", "open 0.9")])
            table(["engine", "setting", "recall", "1: p50", "p95", "p99", "q/s", "CPU ms", "50%: p95/99/99.9", "70%", "90%"], row)

            ok = lambda e: es.get(e, {}).get("capacity") and es[e]["capacity"]["recall"] >= t
            best = lambda fam: max((e for e in es if FAMILY.get(e) == fam and es[e].get("capacity")), key=lambda e: es[e]["capacity"]["qps"], default=None)
            p, b, where = max((e for e in es if FAMILY.get(e) == "calipers" and ok(e)), key=lambda e: es[e]["capacity"]["qps"], default=None), best("hnsw"), f"{h} {d} {m} at {t}"
            missed = [e for (hh, dd, e, tt), r in tuned.items() if (hh, dd, tt) == (h, d, t) and r["setting"] is None]
            if t in c["targets"]:
                if not p:
                    any_p = best("calipers")
                    check("a", f"calipers reaches the recall, {where}", False if any_p or any(FAMILY.get(e) == "calipers" for e in missed) else None, f"measured {es[any_p]['capacity']['recall']:.4f}" if any_p else "")
                elif not b and not any(FAMILY.get(e) == "hnsw" for e in missed):
                    check("a", f"q/s against the best HNSW, {where}", None, "no HNSW result")
                elif not b:
                    check("a", f"q/s against the best HNSW, {where}", True, "no HNSW build reaches the recall")
                else:
                    P, B = es[p], es[b]
                    ratio = P["capacity"]["qps"] / B["capacity"]["qps"]
                    check("a", f"q/s against the best HNSW, {where}", ratio >= c["min_qps_ratio"], f"{p} {num(P['capacity']['qps'])} / {b} {num(B['capacity']['qps'])} = {ratio:.2f}, wants {c['min_qps_ratio']}")
                    for k in c["latency_at"]:
                        for f in c["latency_no_worse"]:
                            u, v = P.get(k, {}).get(f), B.get(k, {}).get(f)
                            check("a", f"{f[:3]} no worse, {k}, {where}", None if u is None or v is None else u <= v, f"{num(u)} against {num(v)} ms")
            if p:  # every engine that beats the judged calipers build at anything, HNSW and the other calipers build too
                for e in es:
                    if e == p or not es[e].get("capacity"):
                        continue
                    lost = [f"{k} {f}: {num(es[p][k][f])} against {num(es[e][k][f])}" for k in es[p] for f in ("qps", "p50", "p95_ms", "p99_ms", "p999", "cpu")
                            if k in es[e] and es[p][k].get(f) is not None and es[e][k].get(f) is not None and not (k != "capacity" and f == "qps") and (es[p][k][f] < es[e][k][f] if f == "qps" else es[p][k][f] > es[e][k][f])]
                    if lost:
                        losses.append((where, p, e, lost, " (its recall fell short: %.4f)" % es[e]["capacity"]["recall"] if not ok(e) else ""))
            for e in es:
                for k, x in es[e].items():
                    if x["cli"] > c["max_client_cores_share"]:
                        check("a", f"the load generator had CPU to spare, {where}, {e}, {k}", False, f"it used {x['cli']:.0%} of its cores")
                    if x["unserved"]:
                        notes.append(f"{where}, {e}, {k}: {x['unserved']} queries were not answered in time (their wait so far is in the percentiles)")
    for a in [r for r in rows if r["kind"] == "asked"]:
        if a["recall"] < a["target"]:
            notes.append(f"{a['host']} {a['dataset']}: {a['engine']} with calipers.recall = {a['target']} and no tuning found {a['recall']:.4f}")
    for a in [r for r in rows if r["kind"] == "official"]:
        if a["recall"] < a["target"]:
            notes.append(f"{a['host']} {a['dataset']}: {a['engine']} tuned for {a['target']} found {a['recall']:.4f} on the data set's own queries alone")
    print("Stage a, losses of calipers" + ("" if losses else ": none"))
    for where, p, e, lost, why in losses:
        print(f"  {where}: {p} loses to {e}{why}: " + "; ".join(lost))
    print()
    if not allc:
        check("a", "speed", None, "no measurement")


# ---------------------------------------------------------------- stage b
def stage_b(rows):
    c = CR["b"]
    ev, ex, fin = [r for r in rows if r["kind"] == "event"], [r for r in rows if r["kind"] == "exact"], [r for r in rows if r["kind"] == "rows"]
    if ev:
        print("Stage b, events")
        table(["event", "round", "gap s", "p99 before", "worst after", "back in s", "lost", "wrong", "result"],
              [[r["event"], r["round"], num(r.get("gap_s")), num(r.get("p99_before_ms")), num(r.get("p99_worst_ms")), num(r.get("recover_s")), r.get("lost", "-"), r.get("wrong", "-"), str(r.get("error") or r.get("detail", ""))[:70]] for r in ev])
    lost = sum(r["lost"] for r in fin)
    check("b", "acknowledged commits lost", lost <= c["max_lost_commits"] if fin else None, f"{lost} in {len(fin)} checks of the table against the writers' logs, {max((r['acked_ops'] for r in fin), default=0)} row changes")
    other = sum(r.get("unexpected", 0) + r.get("wrong_vectors", 0) for r in fin)
    check("b", "rows the logs do not explain", other == 0 if fin else None, str(other))
    n, bad = sum(r["checked"] for r in ex), sum(r["wrong"] for r in ex)
    check("b", "wrong exact answers", None if not ex else False if bad > c["max_wrong_answers"] else True if n >= c["min_exact_checks"] else SHORT, f"{bad} of {n} (wants at least {c['min_exact_checks']} checks); searches with no index to check: {sum(r.get('no_index', 0) for r in ex)}")
    for kind, limit in (("planned", c["max_gap_planned_s"]), ("unplanned", c["max_gap_unplanned_s"])):
        for name in c[kind]:
            e = [r for r in ev if r["event"] == name and r.get("gap_s") is not None]
            check("b", f"search gap, {kind}: {name}", max(r["gap_s"] for r in e) <= limit if e else None, ", ".join(num(r["gap_s"]) for r in e) + f" s, wants {limit}" if e else "")
    for name in c["events_twice"]:
        e = [r for r in ev if r["event"] == name]
        good = [r for r in e if not r.get("error")]
        check("b", f"twice: {name}", None if not e else False if len(good) < len(e) else True if len(good) >= 2 else SHORT, f"{len(good)} of {len(e)} went through" + ("; wants two" if len(e) == 1 else ""))
        if name != "pitr":
            q = [r for r in e if "recover_s" in r]
            check("b", f"p99 back within {c['p99_within']} times in {c['p99_within_s']} s: {name}", None if not q else all(r["recover_s"] is not None and r["recover_s"] <= c["p99_within_s"] for r in q),
                  ", ".join("never" if r["recover_s"] is None else num(r["recover_s"]) for r in q) + " s" if q else "")
    mem, (lo, hi) = defaultdict(list), c["memory_hours"]
    for r in rows:
        if r["kind"] == "memory":
            mem[r["node"]].append(r)
    seen = False
    for node, v in sorted(mem.items()):
        a, b = [r["anon_mb"] for r in v if lo <= r["hour"] < lo + 1], [r["anon_mb"] for r in v if hi - 1 <= r["hour"] < hi]
        if a and b:
            seen, g = True, st.median(b) / st.median(a) - 1
            check("b", f"memory of the server's processes, {node}, hour {lo} to {hi}", g <= c["memory_growth"], f"{num(st.median(a))} MB to {num(st.median(b))} MB: {g:+.1%}")
    soak = max((r["hour"] for v in mem.values() for r in v), default=None)
    if not seen:
        check("b", f"memory of the server's processes, hour {lo} to {hi}", None if soak is None else SHORT, "" if soak is None else f"the soak has {num(soak)} hours")
    check("b", f"soak of {c['min_soak_hours']} hours", None if soak is None else True if soak >= c["min_soak_hours"] else SHORT, f"{num(soak)} hours")
    for r in rows:
        if r["kind"] == "load_rate" and r.get("searches_s"):
            print(f"Stage b, load: {num(r['searches_s'])} searches a second asked, {num(r['writes_s'])} row changes a second\n")
        if r["kind"] == "search":
            print(f"Stage b, searches on the {r.get('where')}: " + (f"{num(r['queries'])}, p50 {num(r['p50_ms'])}, p99 {num(r['p99_ms'])}, p99.9 {num(r['p999_ms'])} ms over the whole soak; {num(r['errors'])} errors, {num(r['short'])} with fewer rows than asked, {num(r['unserved'])} never answered" if "queries" in r else f"no result: {r.get('error')}") + "\n")
        if r["kind"] == "writers" and r["rate"] < 0.9 * r["asked"]:
            notes.append(f"b: the writers changed {r['rate']:.0f} rows a second of the {r['asked']:.0f} asked")


# ---------------------------------------------------------------- stage c
def stage_c(rows):
    c = CR["c"]
    for r in rows:
        if r["kind"] == "truth":
            check("c", f"truth equals a sequential scan, {r['where']}", r["mismatched"] <= c["truth_max_mismatch"], f"{r['mismatched']} of {r['queries']}")
        if r["kind"] == "build":
            print(f"Stage c, build of {r['engine']} on {r['where']}: {num(r['seconds'] / 60, 1)} minutes, index {num(r['index_mb'])} MB, peak {num(r['peak_mb'])} MB, {r.get('error', 'ok')}")
    m = {(r["where"], r["engine"], r["target"], r["kind"] + (f" {r['fraction']}" if r["kind"] == "open" else "")): r for r in rows if r["kind"] in ("one", "capacity", "open")}
    print()
    if m:
        table(["where engine target what", "recall", "q/s", "p50", "p95", "p99", "p99.9"], [[" ".join(map(str, k)), num(r["recall"], 4), num(r["qps"])] + [num(r.get(f)) for f in ("p50_ms", "p95_ms", "p99_ms", "p999_ms")] for k, r in m.items()])
    n = max((r["rows"] for r in rows if r["kind"] == "build" and r["where"] == "big"), default=None)  # rows of the run: a small set cannot pass a criterion on 100M
    big = lambda ok: ok if ok is None or n is None or n >= c["min_rows"] else f"{n / 1e6:g}M rows"
    vm = any(r.get("size") == "vm" for r in rows)
    for t in c["targets"]:
        x = [r for (w, e, tt, k), r in m.items() if (w, e, tt) == ("big", "calipers", t)]
        miss = any(r["kind"] == "tuned" and r["setting"] is None and r["where"] == "big" and r["engine"] == "calipers" and r["target"] == t for r in rows)
        check("c", f"100M rows on one machine hold recall {t}", False if miss or x and min(r["recall"] for r in x) < t else big(True if x else None), f"least {min(r['recall'] for r in x):.4f}" if x else "")
    for k in c["p95_at"]:
        r = m.get(("big", "calipers", 0.95, k))
        check("c", f"p95 at 0.95, {k}", big(r["p95_ms"] < c["p95_ms_at_095"] if r else None), f"{num(r['p95_ms'])} ms, wants under {c['p95_ms_at_095']}" if r else "")
    for t in c["targets"]:
        a, b = m.get(("four", "calipers", t, "capacity")), m.get(("big", "calipers", t, "capacity"))
        ok = a and b and a["recall"] >= t and b["recall"] >= t
        check("c", f"four machines against one at {t}", (ONE if vm else big(ok and a["qps"] / b["qps"] >= c["min_shard_ratio"])) if a and b else None, ("the shards share its cores, so this shows no scaling: " if vm else "") + f"{num(a['qps'])} / {num(b['qps'])} = {a['qps'] / b['qps']:.2f}, wants {c['min_shard_ratio']}" if a and b else "")
    for (w, e, t, k), r in m.items():
        p = m.get((w, "calipers", t, k))
        if e != "calipers" and p:
            lost = [f"{f} {num(p[f])} against {num(r[f])}" for f in ("p50_ms", "p95_ms", "p99_ms") if p.get(f) and r.get(f) and p[f] > r[f]] + ([f"q/s {num(p['qps'])} against {num(r['qps'])}"] if k == "capacity" and p["qps"] < r["qps"] else [])
            if lost:
                print(f"  loss: {w} at {t}, {k}: calipers to {e}: " + "; ".join(lost))
    print()


# ---------------------------------------------------------------- stage d
def stage_d(rows):
    c = CR["d"]
    f = lambda k: [r for r in rows if r["kind"] == k]
    for r in f("copy"):
        print(f"Stage d, initial copy: {num(r['rows'])} rows in {num(r['copy_s'])} s; index built in {num(r['build_s'])} s\n")
    lag, off, same, ex = f("lag"), f("off"), f("same"), f("exact")
    check("d", "lag p95 under writes", max(r["p95_s"] for r in lag) <= c["max_lag_p95_s"] if lag else None, ", ".join(num(r["p95_s"], 3) for r in lag) + " s" if lag else "")
    check("d", f"node off {c['off_minutes']} minutes, then level again", None if not off else False if not all(r["catch_up_s"] is not None and r["catch_up_s"] <= 60 * c["max_catch_up_minutes"] and r["slot"] not in ("lost", "unreserved") for r in off) else True if all(r["off_minutes"] >= c["off_minutes"] for r in off) else SHORT,
          "; ".join(f"off {num(r['off_minutes'])} min, WAL kept {num(r['wal_kept_mb'])} MB, slot {r['slot']}, level after {num(r['catch_up_s'])} s" for r in off))
    check("d", "rows the same on both sides", max(r["differ"] for r in same) <= c["max_rows_differ"] if same else None, ", ".join(f"{r['differ']} of {num(r['rows'])}" for r in same))
    check("d", "wrong exact answers", sum(r["wrong"] for r in ex) <= c["max_wrong_answers"] if ex else None, f"{sum(r['wrong'] for r in ex)} of {sum(r['checked'] for r in ex)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir", nargs="?", default=str(HERE / "results"))
    ap.add_argument("--stage", nargs="*", help="only these; a stage named here with no results counts as not run")
    ap.add_argument("--json", action="store_true", help="the checks as JSON on the last line")
    a = ap.parse_args()
    lines, bad, stages = 0, 0, defaultdict(list)
    for f in sorted(Path(a.dir).glob("*.jsonl")):
        if f.name.startswith("raw-"):  # (loadgen's windows and gaps: stage b's event lines hold what the criteria need from them)
            continue
        for l in f.read_text().splitlines():
            lines += 1
            try:
                r = json.loads(l)
                r["kind"], stages[r["stage"]]
            except (ValueError, KeyError, TypeError):
                bad += 1
                continue
            stages[r["stage"]].append(r)
    fn = {"a": stage_a, "b": stage_b, "c": stage_c, "d": stage_d}
    want = a.stage or [s for s in fn if stages.get(s)]
    print(f"{lines} result lines in {a.dir}; criteria {SHA}; size: {', '.join(sorted({r.get('size', 'full') for v in stages.values() for r in v}))}; runs: {', '.join(sorted({str(r.get('run')) for v in stages.values() for r in v}))}\n")
    for s in want:
        other = {r.get("criteria") for r in stages[s]} - {SHA}
        if other:
            check(s, "criteria fixed before the run", False, f"lines carry {', '.join(map(str, other))}, criteria.json is {SHA}")
        fn[s](stages[s])
        for r in stages[s]:
            if r["kind"] == "failed" or (r["kind"] == "build" and r.get("error")):
                notes.append(f"{s}: {r['kind']}: {r.get('engine', '')} {r.get('host', r.get('where', ''))} {r.get('dataset', '')} {r.get('mem', '')}: {r.get('error')}")
        known = {"versions", "load", "truth", "build", "tuned", "tune_miss", "one", "sweep", "capacity", "open", "official", "asked", "run_done", "failed", "prep", "event", "exact", "rows", "memory", "load_rate",
                 "writers", "copy", "lag", "off", "same", "speed_done", "standby", "recall", "note", "setup", "search"}
        for k in {r["kind"] for r in stages[s]} - known:
            notes.append(f"{s}: {sum(r['kind'] == k for r in stages[s])} lines of the unknown kind {k}")
    if bad:
        check("-", "every line can be read", False, f"{bad} lines cannot")
    if not want:
        print("no results")
    print("Criteria")
    table(["criterion", "verdict", "detail"], [[f"{s}: {w}", v, d] for s, w, v, d in checks])
    if notes:
        print("Notes")
        for n in notes:
            print("  " + n)
        print()
    n = {v: sum(x[2].startswith(v) for x in checks) for v in ("pass", "FAIL", "not run")}
    print(f"{n['pass']} passed, {n['FAIL']} failed, {n['not run']} not run")
    if a.json:
        print(json.dumps([dict(stage=s, what=w, verdict=v, detail=d) for s, w, v, d in checks]))
    sys.exit(1 if n["FAIL"] else 2 if n["not run"] or not checks else 0)


if __name__ == "__main__":
    main()
