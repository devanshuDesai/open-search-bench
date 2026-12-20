"""Mutants of bench/releasepaths.py's free runs on release (finding 17): each must fail at least one test. Restores the file
after each, and checks its hash at the end.

    .venv/bin/python -I .superpowers/sdd/t10-fix1c/mutants_free_runs.py   (from the repository root)
"""

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "bench" / "releasepaths.py"
TESTS = ["tests/test_releasepaths.py", "tests/test_pertask.py", "tests/test_readerpaths.py"]
REFUSE = "        source = free_runs_source(ctx.binary, snap(ctx.observer(), idx), run.name)\n"
FRAG = "        frag = _fragment(ctx, c, idx, t, feed, run, p)\n"
MUTANTS = [
    ("snap doesn't read the key", 'i["metapage"].get("free_runs")', "None"),
    ("a head build without the key read as t9", '    if binary in writes.T9_KINDS:\n        return "file"\n    raise SystemExit(f"{case}',
     '    if True:\n        return "file"\n    raise SystemExit(f"{case}'),
    ("the fragmented contract ignores index_info's runs", '    if e.get("free_runs_source") == "meta":\n        for at, key', "    if False:\n        for at, key"),
    ("vacuum_recycle's contract ignores index_info's runs", '    if rec["evidence"].get("free_runs_source") == "meta":', "    if False:"),
    ("the twin's agreement unchecked", "    if twin is None or meta is None or twin == meta:", "    if True:"),
    ("flush_fragmented refuses only after its fixture", REFUSE + FRAG + "        got = _flush_loop", FRAG + REFUSE + "        got = _flush_loop"),
    ("fragmented_in_flight never refuses", REFUSE + FRAG + "        c.execute", '        source = "file"\n' + FRAG + "        c.execute"),
    ("the end reading not taken from index_info", 'frag["meta_free_runs_end"], frag["free_runs_end"] = snap(ctx.observer(), idx)["meta_free_runs"], free_runs(ctx, idx)',
     'frag["meta_free_runs_end"], frag["free_runs_end"] = None, free_runs(ctx, idx)'),
    ("vacuum_recycle's reps without index_info's reading", '"meta_free_runs_after": after["meta_free_runs"]', '"meta_free_runs_after": None'),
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
    print(f"restored bench/releasepaths.py (sha256 {digest[:12]}); {len(MUTANTS) - len(survived)} of {len(MUTANTS)} killed")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
