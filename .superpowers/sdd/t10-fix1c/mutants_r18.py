"""Mutants of bench/writes.py's R18 accounting: each must fail at least one of the R18 tests. Restores the file after each,
and checks its hash at the end.

    .venv/bin/python -I .superpowers/sdd/t10-fix1c/mutants_r18.py   (from the repository root)
"""

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "bench" / "writes.py"
TESTS = ["tests/test_writes.py", "-k", "accounting or trace or anchor or measure_run or observer_matrix"]
MUTANTS = [
    ("the census check dropped", "if known and not late and delta != committed:", "if False:"),
    ("an abort after cleanup-end counted as committed (the strict checker)", "            elif ends == {\"abort\"}:\n                after =",
     "            elif ends == {\"abort\"} and not (have == tracked and all(x[\"cleanup_ended\"] for x in xs)):\n                after ="),
    ("every tracked index not required", "                if have != tracked:", "                if False:"),
    ("no window: lines outside the anchors count", "[x for x in swaps if x.index == i and w[0].pos < x.pos < w[1].pos]", "[x for x in swaps if x.index == i]"),
    ("samples outside the anchors skipped", "                gaps.append(f\"index {x.index}: a sample at generation {x.generation} lies outside", "                pass  # (f\"index {x.index}: a sample at generation {x.generation} lies outside"),
    ("lines searched, not matched whole", "f = LINES[what].fullmatch(line, m.start())", "f = LINES[what].search(line, m.start())"),
    ("one op id on two tables allowed", "        if len(ts) > 1:", "        if False:"),
    ("a refused swap's claimed change allowed", "            if x.added or x.removed:", "            if False:"),
    ("incomplete accepted", "        if any(m.phase == \"incomplete\" for m in terms):", "        if False:"),
    ("the incarnation compared as printed (no u64 form)", "int(g[2]) % U64, int(g[3])", "int(g[2]), int(g[3])"),
    ("missing generations allowed", "    if missing := [g for g", "    if missing := [] and [g for g"),
    ("track_counts not read", "            if c.track_counts != \"on\":", "            if False:"),
    ("a VACUUM swap may lie outside its operation", "if o is None or not o[\"start\"].pos < x.pos <", "if o is None or not -1 < x.pos <"),
    ("duplicate-op allowed", "        elif len(starts) > 1:", "        elif False:"),
    ("the anchor reads the census without clearing the snapshot", "    conn.execute(\"SELECT pg_stat_clear_snapshot()\")\n", ""),
    ("the failsafe warning ignored", "if FAILSAFE.search(trace_lines[k])]", "if False]"),
    ("the failsafe read outside the anchors", "for k in range(lo + 1, hi)\n", "for k in range(len(trace_lines))\n"),
    ("the anchor doesn't wait for VACUUM", "while (busy := bool(conn.execute(PROGRESS, [table]).fetchone()[0])) and time.monotonic() <= deadline:",
     "while (busy := False):"),
]


def main() -> int:
    original = SRC.read_text()
    digest = hashlib.sha256(original.encode()).hexdigest()
    survived = []
    try:
        for name, old, new in MUTANTS:
            if original.count(old) != 1:
                print(f"NOT APPLIED  {name}: the text occurs {original.count(old)} times")
                survived.append(name)
                continue
            SRC.write_text(original.replace(old, new))
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *TESTS], cwd=ROOT, capture_output=True, text=True)
            failed = [line.split(" - ")[0].removeprefix("FAILED ") for line in r.stdout.splitlines() if line.startswith("FAILED ")]
            print(f"{'killed  ' if failed else 'SURVIVED'}  {name}: {', '.join(t.split('::')[-1] for t in failed) or r.stdout.strip().splitlines()[-1]}")
            if not failed:
                survived.append(name)
    finally:
        SRC.write_text(original)
    assert hashlib.sha256(SRC.read_text().encode()).hexdigest() == digest
    print(f"restored bench/writes.py (sha256 {digest[:12]}); {len(MUTANTS) - len(survived)} of {len(MUTANTS)} killed")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
