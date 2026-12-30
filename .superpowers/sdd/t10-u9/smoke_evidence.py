"""Task 10 U9 step 2: each smoke record's evidence that its path ran, and pertask's per-run checks over it.

    uv run --offline python .superpowers/sdd/t10-u9/smoke_evidence.py <campaign> [--dir DIR]

Per record (labels pt=<campaign>): group, role, binary, commit, the record's own invalid condition, each path's observation
count and `pertask.run_problems` (dry: smoke sizes), and a digest of the evidence: a list of dicts is shown as each numeric
field's min..max over the list, a list of numbers as its length and range, anything else as is. Exit 1 when a record is
invalid or a check fails, so a path without evidence can't pass unseen.
"""

import argparse
import sys

from bench import pertask


def rng(xs):
    xs = [x for x in xs if isinstance(x, (int, float)) and not isinstance(x, bool)]
    if not xs:
        return None
    lo, hi = min(xs), max(xs)
    return f"{lo:g}" if lo == hi else f"{lo:g}..{hi:g}"


def digest(v, depth=0):
    if isinstance(v, list):
        if v and all(isinstance(x, dict) for x in v):
            keys = sorted({k for x in v for k in x})
            parts = []
            for k in keys:
                vals = [x.get(k) for x in v]
                r = rng(vals)
                if r is not None:
                    parts.append(f"{k}={r}")
                elif all(isinstance(x, dict) for x in vals if x is not None) and depth < 1:
                    parts.append(f"{k}={{{digest([x for x in vals if x], depth + 1)}}}")
                else:
                    uniq = {repr(x) for x in vals}
                    parts.append(f"{k}={next(iter(uniq)) if len(uniq) == 1 else f'{len(uniq)} values'}")
            return f"[{len(v)}x] " + " ".join(parts)
        r = rng(v)
        return f"[{len(v)}] {r}" if r is not None else repr(v)[:120]
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k}: {digest(x, depth + 1)}" for k, x in v.items()) + "}"
    return repr(v)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("campaign")
    ap.add_argument("--dir", default=pertask.LOGS)
    a = ap.parse_args()
    bad = 0
    for g in pertask.GROUPS:
        recs = pertask.load(a.dir, a.campaign, g)
        paths = [p for p in pertask.PATHS if p.group == g]
        if not recs:
            print(f"== {g}: NO RECORD")
            bad += 1
            continue
        for r in sorted(recs, key=lambda r: r["labels"]["role"], reverse=True):
            print(f"== {g} {r['labels']['role']}: {r['binary']} tuple {r['tuple']} commit {str(r.get('commit'))[:7]} ({r['_file']}, {r['ended'] - r['started']:.0f} s)")
            if r.get("invalid"):
                print(f"   INVALID: {r['invalid']}")
                bad += 1
            for p in paths:
                probs = pertask.run_problems(r, p, True)
                n = len(pertask.observations(r, p))
                print(f"   {p.key} {p.stat}: n={n} {'ok' if not probs else 'PROBLEM: ' + '; '.join(probs)}")
                bad += bool(probs) and r["labels"]["role"] == "head"
            ev = r.get("evidence")
            if ev is None and r["command"] == "static":
                ev = {"flushes": r.get("flushes"), **{s: {"n": len((r.get(s) or {}).get("samples_us") or [])} for s in ("warm", "fresh")}}
            for k, v in (ev or {}).items():
                print(f"   evidence {k}: {digest(v)[:400]}")
    print(f"{bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
