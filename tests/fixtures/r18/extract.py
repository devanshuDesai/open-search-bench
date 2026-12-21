"""Cuts R18's real-trace fixtures out of the engine's own TAP server logs. Rerun it to check or refresh them:

    python tests/fixtures/r18/extract.py [ENGINE_LEDGER_DIR]

The source is the write-path engine ledger's GREEN TAP run t10-tf-run18b (PostgreSQL 18, piece-wp 6083ba1; its
ledger line 819), whose tmp_check/log was copied to t10-tf-run18b-log/. The trace format there is piece-wp's at
dd042d5. Each fixture is a run of that log's lines, verbatim:

- 052_main.log: t/052's `main` interval, table m (16600) with its two bitbm25 indexes m_idx (16607) and m_b (16608):
  eight concurrent inserters, four committed VACUUMs and one cancelled before its cleanup ended. The swap, maintenance
  and anchor lines that name either index, from the index builds through the end anchors.
- 052_rounds.log: t/052's `rounds` interval, table r2 (21405) with r2_a (21412) and r2_b (21413): one VACUUM through
  two bulk-delete rounds, one op id on both indexes. The same three line types for those indexes.
- 052_cancelled.log: t/052's `cancelled` interval, table tr (21437) with tr_idx (21444): a VACUUM cancelled in heap
  truncation, after its cleanup ended. Every log line, STATEMENT and ERROR lines included, from CREATE INDEX through
  the end anchor's statement.
- 051_refused.log: t/051's two refused swaps (`refused=1`): index 16987 (table 16980), an inserter's merge refused
  inside a VACUUM's cleanup, and index 17000 (table 16993), a VACUUM's exclusion swap refused before that VACUUM
  aborted. The swap and maintenance lines of those two indexes. t/051 takes no anchors.

The census each t/052 interval reconciles is in its regress log (regress_log_052_segment_accounting): main 4,
rounds 1, cancelled 0. tests/test_writes.py names the line it reads each from."""

import re
import sys
from pathlib import Path

LEDGER = Path("/Volumes/ExternalData/exp/bitbm25-wp/.superpowers/sdd/2026-12-14-write-path")
RUN = "t10-tf-run18b-log"
TRACE = re.compile(r"LOG:  bitbm25 (?:swap|maintenance|anchor): (?:label=\S+ )?index=(\d+) ")
# name: (log file, first line, last line, indexes; None keeps every line in the range)
CUTS = {
    "052_main.log": ("052_segment_accounting_segment_accounting.log", 1, 9753, {"16607", "16608"}),
    "052_rounds.log": ("052_segment_accounting_segment_accounting.log", 9754, 9883, {"21412", "21413"}),
    "052_cancelled.log": ("052_segment_accounting_segment_accounting.log", 10024, 10110, None),
    "051_refused.log": ("051_insert_merge_insert_merge.log", 5054, 5331, {"16987", "17000"}),
}


def cut(lines: list[str], first: int, last: int, indexes: set[str] | None) -> list[str]:
    keep = []
    for line in lines[first - 1:last]:
        if indexes is None:
            keep.append(line)
        elif (m := TRACE.search(line)) and m.group(1) in indexes:
            keep.append(line)
    return keep


def main(ledger: Path) -> None:
    here = Path(__file__).parent
    for name, (log, first, last, indexes) in CUTS.items():
        lines = (ledger / RUN / log).read_text(errors="replace").split("\n")
        (here / name).write_text("\n".join(cut(lines, first, last, indexes)) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else LEDGER)
