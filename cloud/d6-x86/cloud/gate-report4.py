"""Step 4's report from runab.py's outputs (gate/runs/<group>/<a>__<b>[.repeatN].txt), beside the
aarch64 figures in cloud/d6-x86/context/es-d6-ledger.md. Usage: python3 report4.py > report.md"""
import glob, os, re, sys

G = "/home/dev/wb/gate"; RUNS = f"{G}/runs"
LEDGER = "/home/user/open-search-bench/cloud/d6-x86/context/es-d6-ledger.md"
JUDGED = ("top10-or-clean top10-or-churned top10-and-clean top10-and-churned count-or-clean count-or-churned "
          "count-and-clean count-and-churned two-field-order two-field-other sparse").split()
W9 = ("top10-or-clean top10-or-churned top10-and-clean top10-and-churned two-field-order two-field-other "
      "sparse count-or-clean count-and-churned").split()
SWITCHES = ("enable_read_stream enable_index_only enable_join_limit_hint enable_pending_reuse "
            "enable_generic_order_pushdown max_parallel_workers all").split()
LEDGER_COLS = ["enable_read_stream", "enable_index_only", "enable_join_limit_hint", "enable_pending_reuse",
               "enable_generic_order_pushdown", "max_parallel_workers", "all"]


def thr(row):
    return 1.03 if row == "build" else 1.005


def read(group, fa, fb):
    """[(tag, A, B, ratio, pair ratios)] for the main run and each repeat."""
    out = []
    for p in sorted(glob.glob(f"{RUNS}/{group}/{fa}__{fb}*.txt"), key=lambda p: (".repeat" in p, p)):
        tag = p[len(f"{RUNS}/{group}/{fa}__{fb}"):-4].lstrip(".") or "run"
        lines = open(p).read().splitlines()
        m = next((re.match(r"median A ([\d,]+)\s+B ([\d,]+)\s+B/A ([\d.]+)", l) for l in lines if l.startswith("median")), None)
        pairs = [l.split()[-1] for l in lines if re.match(r"^\d+ [\d,-]+ [\d,-]+ [\d.]+$", l)]
        if m:
            out.append((tag, int(m[1].replace(",", "")), int(m[2].replace(",", "")), float(m[3]), pairs))
        else:
            out.append((tag, None, None, None, [lines[-1] if lines else "no output"]))
    return out


def ledger():
    """{('base-on'|'off-on', row): ratio} and {(switch, row): ratio} from the aarch64 ledger."""
    gate, attr, section = {}, {}, None
    for l in open(LEDGER):
        if l.startswith("| row | c2fa63d -> on"):
            section = "gate"; continue
        if l.startswith("| row | read_stream"):
            section = "attr"; continue
        if not l.startswith("|"):
            section = None if not l.strip() == "" else section
            continue
        cells = [c.strip() for c in l.strip().strip("|").split("|")]
        if cells[0].startswith("---"):
            continue
        if section == "gate" and len(cells) == 3:
            gate[("base-on", cells[0])], gate[("off-on", cells[0])] = cells[1], cells[2]
        elif section == "attr" and len(cells) == 8:
            for x, v in zip(LEDGER_COLS, cells[1:]):
                attr[(x, cells[0])] = v
    return gate, attr


def verdict(r, t):
    if r is None:
        return "no result"
    v = "**over**" if r > t else "pass"
    if abs(r - t) <= 0.001:
        v += " (within 0.1%: repeat)"
    return v


def fmt(r):
    return "-" if r is None else f"{r:.4f}"


def main():
    gate, attr = ledger()
    print("## Gate: the judged rows (2 pairs a row, medians, setup subtracted)\n")
    print("Thresholds: each judged query ≤ 1.005, its planning ≤ 1.005, REINDEX (`build`) ≤ 1.03.")
    print("\"aarch64\" is the laptop's ratio (ledger, 6 pairs). Repeats are listed after the first run.\n")
    for group, title in (("base-on", "c2fa63d (d6base) → 3896a05 all-on (d6on)"), ("off-on", "3896a05 as is (d6off) → 3896a05 all-on (d6on)")):
        print(f"### {title}\n")
        print("| row | A (median) | B (median) | x86 B/A | pairs | threshold | verdict | aarch64 |")
        print("|---|---:|---:|---:|---|---:|---|---:|")
        for row in JUDGED + ["plan-" + w for w in JUDGED] + ["build"]:
            for tag, a, b, r, pairs in read(group, row, row):
                name = row if tag == "run" else f"{row} ({tag})"
                print(f"| {name} | {a or 0:,} | {b or 0:,} | {fmt(r)} | {' '.join(pairs)} | {thr(row)} | {verdict(r, thr(row))} | {gate.get((group, row), '-')} |")
        print()
    print("## Attribution: d6off, one switch SET on at a time, then all (2 pairs a row)\n")
    print("Each cell: x86 B/A, then the aarch64 figure in brackets. Bold: over 1.005. A repeat shows as a second x86 figure.\n")
    print("| row | " + " | ".join(SWITCHES) + " |")
    print("|---|" + "---:|" * len(SWITCHES))
    for w in W9:
        for p in ("", "plan-"):
            row = p + w
            cells = []
            for x in SWITCHES:
                rs = [r for _, _, _, r, _ in read("attr-" + x, row, f"{row}-{x}")]
                xs = " / ".join(("**" + fmt(r) + "**") if (r is not None and r > 1.005) else fmt(r) for r in rs) or "-"
                cells.append(f"{xs} [{attr.get((x, row), '-')}]")
            print(f"| {row} | " + " | ".join(cells) + " |")
    print()


main()
