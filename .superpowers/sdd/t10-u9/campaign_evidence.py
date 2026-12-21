"""Task 10 U9 step 4: one campaign group's evidence over its HEAD-side runs (n1 and n2 sets), for the ledger.

    uv run --offline python .superpowers/sdd/t10-u9/campaign_evidence.py <campaign> <group>

Prints the run count per set and role, each path's observation count range and pertask.run_problems (full sizes) over every
record, and a digest of the evidence of one HEAD record and one baseline record (smoke_evidence.digest).
"""

import sys
from collections import Counter

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from smoke_evidence import digest  # noqa: E402

from bench import pertask  # noqa: E402

campaign, group = sys.argv[1], sys.argv[2]
recs = pertask.load(pertask.LOGS, campaign, group)
paths = [p for p in pertask.PATHS if p.group == group]
print(f"{group} {campaign}: {len(recs)} records;", dict(Counter((r['labels']['set'], r['labels']['role'], r['binary']) for r in recs)))
for p in paths:
    ns = [len(pertask.observations(r, p)) for r in recs]
    probs = [pr for r in recs for pr in pertask.run_problems(r, p, False)]
    print(f"  {p.key} {p.stat}: n {min(ns)}..{max(ns)}; problems {len(probs)} {probs[:2]}")
print("  invalid records:", sum(bool(r.get('invalid')) for r in recs))
for role in ("head", "base"):
    r = next((r for r in recs if r["labels"]["set"] != "aa" and r["labels"]["role"] == role), None)
    if r is None:
        continue
    ev = r.get("evidence")
    if ev is None and r["command"] == "static":
        ev = {"flushes": r.get("flushes"), **{s: {"n": len((r.get(s) or {}).get("samples_us") or [])} for s in ("warm", "fresh")}}
    print(f"  {role} {r['binary']} {r['_file'].rsplit('/', 1)[-1]}:")
    for k, v in (ev or {}).items():
        print(f"    evidence {k}: {digest(v)[:300]}")
