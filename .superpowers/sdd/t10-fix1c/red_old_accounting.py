"""RED for item 1: R18's controls (tests/test_writes.py, this round) run through accounting() as it stands at 6f3c564, in its
own form: accounting(trace_lines, ticks, require_ops=True, index=None), the census from the ticks' first and last `vacuums`,
the samples from the ticks' (generation, manifest_segments). Each control prints what R18 wants and what the old code did.

    .venv/bin/python -I .superpowers/sdd/t10-fix1c/red_old_accounting.py   (from the repository root, at 6f3c564)
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from bench import writes  # noqa: E402

P = "2026-12-16 10:00:00.000 PST [4242] LOG:  "
IDX, TBL = 16401, 16400
FIX = ROOT / "tests" / "fixtures" / "r18"


def op(k):
    return (7 << 32) | k


def swap(g, kind, who, o, before, added=0, removed=0, index=IDX, refused=0):
    return (f"{P}bitbm25 swap: index={index} incarnation=1 generation={g} lsn=0/{g:X}00 kind={kind} who={who} op={o} before={before} "
            f"added={added} removed={removed} manifest_claim_lsn=0/{g:X}00 refused={refused}")


def maint(o, phase, g, n, kind="vacuum", index=IDX, table=TBL):
    r = " num_pages=10 num_index_tuples=100 estimated_count=false tuples_removed=4 pages_free=0" if phase.endswith("-end") else ""
    return f"{P}bitbm25 maintenance: index={index} table={table} op={o} kind={kind} phase={phase} generation={g} segments={n}{r}"


def anchor(label, g, n, index=IDX):
    return f"{P}bitbm25 anchor: label={label} index={index} incarnation=1 generation={g} segments={n}"


def ticks(*rows):
    """(generation, segments, vacuums) per tick."""
    return [writes.Tick(t=float(k), size=0, generation=g, manifest_segments=n, vacuums=v) for k, (g, n, v) in enumerate(rows)]


def old(lines, tk, index=None):
    try:
        writes.accounting(lines, tk, index=index)
        return "passed"
    except writes.TraceGap as e:
        return f"failed ({str(e)[:110]})"


whole = lambda o, index=IDX, table=TBL: [maint(o, p, 3, 1, index=index, table=table) for p in ("start", "cleanup-start", "cleanup-end", "end")]
cases = []
cases.append(("negative: empty trace, generation 10 -> 11, segments 2 -> 3", "fail",
              old([anchor("start", 10, 2), anchor("end", 11, 3)], ticks((10, 2, 0), (11, 3, 0)))))
cases.append(("negative: empty trace, no census", "fail", old([], [])))
cases.append(("negative: a sample past the end anchor (generation 20)", "fail",
              old([anchor("start", 10, 2), swap(11, "flush", "inserter", 0, 2, added=1), anchor("end", 11, 3)], ticks((10, 2, 0), (11, 3, 0), (20, 9, 0)))))
cases.append(("negative: the start anchor line missing", "fail",
              old([swap(11, "flush", "inserter", 0, 2, added=1), anchor("end", 11, 3)], ticks((10, 2, 0), (11, 3, 0)))))
cases.append(("negative: one op id on two tables (index= one of them; the old code takes one index)", "fail",
              old([anchor("start", 3, 1), *whole(op(1)), *whole(op(1), 16501, 16500), anchor("end", 3, 1)], ticks((3, 1, 0), (3, 1, 1)), index=IDX)))
cases.append(("negative: a maintenance line naming another table", "fail",
              old([anchor("start", 3, 1), *[x.replace("table=16400", "table=16500") for x in whole(op(1))], anchor("end", 3, 1)], ticks((3, 1, 0), (3, 1, 1)))))
cases.append(("negative: a table of two tracked indexes whose VACUUM traced only one", "fail",
              old([anchor("start", 3, 1), *whole(op(1)), anchor("end", 3, 1)], ticks((3, 1, 0), (3, 1, 1)))))
c9 = [anchor("start", 3, 1), maint(op(2), "start", 3, 1), maint(op(2), "bulkdelete-start", 3, 1), maint(op(2), "abort", 3, 1), anchor("end", 3, 1)]
cases.append(("census: C9's history (committed zero-swap VACUUM removed, abort before cleanup-end, census 1)", "fail", old(c9, ticks((3, 1, 0), (3, 1, 1)))))
cancelled = (FIX / "052_cancelled.log").read_text().splitlines()
cases.append(("ambiguity: t/052's cancelled interval, census 0 (abort after cleanup-end)", "ambiguous", old(cancelled, ticks((3, 1, 0), (6, 1, 0)))))
cases.append(("ambiguity: the same, census 1", "ambiguous", old(cancelled, ticks((3, 1, 0), (6, 1, 1)))))
cases.append(("negative: track_counts off at an anchor (the old code reads none)", "fail",
              old([anchor("start", 3, 1), *whole(op(1)), anchor("end", 3, 1)], ticks((3, 1, 0), (3, 1, 1)))))
top = 2**64 - 1
ok = [anchor("start", 3, 1), maint(top, "start", 3, 1), maint(top, "bulkdelete-start", 3, 1), swap(4, "exclusions", "vacuum", top, 1),
      maint(top, "bulkdelete-end", 4, 1), maint(top, "cleanup-start", 4, 1), maint(top, "cleanup-end", 4, 1), maint(top, "end", 4, 1), anchor("end", 4, 1)]
cases.append(("op format: u64 max (positive)", "pass", old(ok, ticks((3, 1, 0), (4, 1, 1)))))
for bad in ("3/17", "0x7", "-5", "007", str(2**64)):
    for k, what in ((1, "start"), (3, "swap")):
        lines = list(ok)
        lines[k] = lines[k].replace(f"op={top} ", f"op={bad} ")
        cases.append((f"op format: op={bad} on the {what} line", "fail", old(lines, ticks((3, 1, 0), (4, 1, 1)))))
cases.append(("positive: a VACUUM 2 -> 3 while an INSERT adds one", "pass",
              old([anchor("start", 10, 2), maint(op(1), "start", 10, 2), maint(op(1), "cleanup-start", 10, 2), swap(11, "flush", "inserter", 0, 2, added=1),
                   maint(op(1), "cleanup-end", 11, 3), maint(op(1), "end", 11, 3), anchor("end", 11, 3)], ticks((10, 2, 0), (11, 3, 1)))))
cases.append(("positive: t/052's rounds interval, census 1", "pass",
              old((FIX / "052_rounds.log").read_text().splitlines(), ticks((3, 1, 0), (6, 1, 1)))))
main = (FIX / "052_main.log").read_text().splitlines()
cases.append(("positive: t/052's main interval, census 4 (m_idx alone; the old code takes one index)", "pass",
              old(main, ticks((10, 8, 0), (138, 32, 4)), index=16607)))
for name, want, got in cases:
    print(f"{want:9} | {got[:150]:150} | {name}")
