"""The write-path gates' measurements (bitbm25 write-path plan, Task 5): the shipped analyzers
against the engine's inventory and the extension's option names, the deterministic rows, the
smoke parameters, index WAL from one block-info scan, R28's verdict rules and R17's choice over an
evidence set. No server: the WAL query runs on DuckDB over synthetic block-info rows."""

import dataclasses
import math
import os
import re
from pathlib import Path

import pytest

from bench import analyzers, tuples, walattr, writepath, writepath_rows
from bench.tuples import K0, K0R, ORDER, Tuple

BITBM25 = Path(os.environ.get("BITBM25_SRC", "/Volumes/ExternalData/exp/bitbm25-wp"))
# the release build's analysis features: every one but lindera-zh (plan "Four kinds of build")
SHIPPED_FEATURES = {"icu", "jieba", "chinese-convert", "lindera-ja", "lindera-ko"}


# ---- analyzers (I17) ----


def engine_tokenizers(features=SHIPPED_FEATURES) -> list[str]:
    """`every_tokenizer()` of bitbm25's tests/analysis.rs, evaluated for `features`, read from the file."""
    text = (BITBM25 / "tests" / "analysis.rs").read_text()
    body = text[text.index("fn every_tokenizer()"):]
    body = body[: body.index("\n}\n")]
    out = []
    for line in body.splitlines():
        feats = set(re.findall(r'feature = "([^"]+)"', line))
        lits = re.findall(r'"([^"]*)"', re.sub(r'feature = "[^"]+"', "", line))
        if "cfg!" in line:
            out += lits if feats <= features else []
        elif "vec![" in line:
            out += lits
    return out


def test_inventory_matches_engine():
    got = [a.inventory_form for a in analyzers.SHIPPED]
    assert got == engine_tokenizers()
    assert len(got) == 17 and len(set(got)) == 17
    # positive control: lindera-zh is not shipped, and a build with it would list one more
    assert "lindera_zh" not in got and "lindera_zh" in engine_tokenizers(SHIPPED_FEATURES | {"lindera-zh"})
    assert len({a.name for a in analyzers.SHIPPED}) == 17


def option_table():
    """pg/src/options.rs's analysis options: name -> (key, kind, values), and the text form's
    defaults, read from the file."""
    text = (BITBM25 / "pg" / "src" / "options.rs").read_text()
    consts = {n: re.findall(r'"([^"]*)"', b) for n, b in re.findall(r"pub\(crate\) const (\w+): &\[&str\] = &\[(.*?)\];", text, re.DOTALL)}
    start = text.index("pub(crate) const ANALYSIS")
    block = text[start : text.index("];", start)]
    opts = {}
    for name, key, kind in re.findall(r'opt!\("(\w+)", "(\w*)", (Kind::\w+(?:\([^)]*\))?)\)', block):
        m = re.fullmatch(r"Kind::(\w+)(?:\((.*)\))?", kind)
        k, arg = m.group(1), m.group(2) or ""
        values = consts.get(arg.strip()) if k in ("Set", "List") and not arg.startswith("&") else re.findall(r'"([^"]*)"', arg)
        if k == "Int":
            values = [int(x) for x in arg.split(",")]
        opts[name] = (key, k, values)
    form = text[text.index("// the text form:"):]
    defaults = {}
    for keys, value in re.findall(r'((?:"\w+"\s*\|\s*)*"\w+")\s*=>\s*Some\("(\w+)"\)', form[: form.index("form.parse")]):
        for key in re.findall(r'"(\w+)"', keys):
            defaults[key] = value
    return opts, defaults


def parse_bool(v: str):
    v = v.lower()
    for word, b in (("true", True), ("yes", True), ("false", False), ("no", False)):
        if v and word.startswith(v):
            return b
    return {"on": True, "off": False, "1": True, "0": False}.get(v)


def pct(s: str) -> str:
    return "".join(chr(b) if chr(b).isascii() and (chr(b).isalnum() or chr(b) in "-._~") else f"%{b:02X}" for b in s.encode())


def sql_pairs(options: str) -> list[tuple[str, str]]:
    out = []
    for part in re.findall(r"\s*(\w+)\s*=\s*('(?:[^']|'')*'|[^,]+?)\s*(?:,|$)", options):
        name, value = part
        out.append((name, value[1:-1].replace("''", "'") if value.startswith("'") else value))
    return out


def translate(options: str, opts, defaults=None) -> str:
    """The analyzer text form options.rs writes for `options` (with `defaults` for the effective form)."""
    given = dict(sql_pairs(options))
    tok = given.pop("tokenizer", "unicode").lower()
    form = "standard" if tok == "unicode" else tok
    if "ngram_min" in given:
        form += f" ngram={given.pop('ngram_min')},{given.pop('ngram_max')}"
    for name, (key, kind, _) in opts.items():
        if name in ("tokenizer", "ngram_min", "ngram_max"):
            continue
        v = given.pop(name, None)
        if v is not None:
            v = {"Bool": lambda x: "on" if parse_bool(x) else "off", "Encoded": pct}.get(kind, lambda x: x.lower())(v)
        v = v if v is not None else (defaults or {}).get(key)
        if v is not None:
            form += f" {key}={v}"
    assert not given, f"options outside the analysis set: {given}"
    return form


def test_sql_options_translate():
    opts, defaults = option_table()
    assert defaults == {"case": "fold", "accents": "fold", "maxtoken": "256"}
    for a in analyzers.SHIPPED:
        pairs = sql_pairs(a.sql_options)
        assert pairs, a.name
        for name, value in pairs:
            assert name in opts, f"{a.name}: {name} is not an option of options.rs"
            _, kind, values = opts[name]
            if kind in ("Set", "List"):
                assert all(v.strip().lower() in values for v in value.split(",")), (a.name, name, value)
            elif kind == "Int":
                assert values[0] <= int(value) <= values[1], (a.name, name, value)
            elif kind == "Bool":
                assert parse_bool(value) is not None, (a.name, name, value)
            else:
                assert value, (a.name, name)
        assert translate(a.sql_options, opts) == a.inventory_form, a.name
        assert translate(a.sql_options, opts, defaults) == a.effective_form, a.name
    # positive control: an unknown option name is caught
    with pytest.raises(AssertionError):
        translate("tokenizer = 'whitespace', not_an_option = 1", opts)


def test_analyzer_corpora():
    by = {a.name: a for a in analyzers.SHIPPED}
    assert by["standard"].corpus == "english" and by["source_code"].corpus == "code"
    assert {a.corpus for a in analyzers.SHIPPED if a.inventory_form.startswith(("jieba", "chinese_compatible"))} == {"zh"}
    assert {a.corpus for a in analyzers.SHIPPED if a.inventory_form.startswith("lindera_ja")} == {"ja"}
    assert by["lindera_ko"].corpus == "ko"
    assert all(a.corpus in writepath_rows.CORPORA for a in analyzers.SHIPPED)


# ---- rows ----


def test_rows_deterministic():
    for corpus in writepath_rows.CORPORA:
        a, b = writepath_rows.rows(corpus, 50, seed=3), writepath_rows.rows(corpus, 50, seed=3)
        assert a == b and len(a) == 50 and all(isinstance(r, str) and r for r in a)
        assert writepath_rows.rows(corpus, 50, seed=4) != a
    cjk = lambda s, lo, hi: any(lo <= ord(ch) <= hi for ch in s)
    assert all(cjk(r, 0x4E00, 0x9FFF) for r in writepath_rows.rows("zh", 20, seed=0))
    assert all(cjk(r, 0x3040, 0x30FF) for r in writepath_rows.rows("ja", 20, seed=0))
    assert all(cjk(r, 0xAC00, 0xD7A3) for r in writepath_rows.rows("ko", 20, seed=0))
    assert all(re.search(r"[A-Za-z_]+\(", r) for r in writepath_rows.rows("code", 20, seed=0))
    # the static list: one seeded generator, 3 MB of raw text, the same rows in the same order
    s1, s2 = writepath_rows.static_rows(3_000_000, seed=0), writepath_rows.static_rows(3_000_000, seed=0)
    assert s1 == s2
    total = sum(len(r.encode()) for r in s1)
    assert 3_000_000 <= total < 3_000_000 + max(len(r.encode()) for r in s1)
    # the policy list: rows of at least T / 14,000 bytes reach 0.9 T before W0's 16,384-row trigger
    t = 8 << 20
    p = writepath_rows.policy_rows(t, seed=0)
    assert all(len(r.encode()) >= t / 14_000 for r in p)
    assert sum(len(r.encode()) for r in p) >= 0.9 * t and len(p) < 16_384


# ---- smoke parameters ----


def test_smoke_args():
    full = {c: writepath.params(c, smoke=False) for c in writepath.COMMANDS}
    smoke = {c: writepath.params(c, smoke=True) for c in writepath.COMMANDS}
    assert set(writepath.COMMANDS) == {"insert", "update", "upsert", "firstuse", "sparse", "copy", "build", "static", "policy", "vacuum",
                                       "widevacuum", "waits", "outcomes", "neighbours", "concurrent", "disk", "release_paths", "reader_release", "extending_readers", "cold_race"}
    assert all(smoke[c] == full[c] == {} for c in ("release_paths", "reader_release", "extending_readers", "cold_race"))  # its sizes are the case's (releasepaths.params)
    for c in ("insert", "update", "upsert"):
        assert smoke[c] == {"runs": 1, "statements": 200, "analyzers": 2, "warmup": 200}
        assert full[c] == {"runs": 1, "statements": 2000, "analyzers": len(analyzers.SHIPPED), "warmup": 200}  # one cold run per call (R28's pair)
    assert smoke["firstuse"] == {"backends": 2, "analyzers": 2} and full["firstuse"] == {"backends": 20, "analyzers": len(analyzers.SHIPPED)}
    assert smoke["sparse"]["paths"] == (10, 100) and full["sparse"]["paths"] == (10, 100, 500, 1000)
    assert smoke["copy"] == {"copy_rows": 20_000, "base_rows": 20_000} and full["copy"] == {"copy_rows": 200_000, "base_rows": 500_000}
    assert smoke["build"] == {"rows": 20_000} and full["build"] == {"rows": 500_000}
    for c in ("static", "policy"):
        assert (smoke[c]["list_bytes"], smoke[c]["readers"], smoke[c]["queries"]) == (200_000, 2, 20)
    assert (full["static"]["readers"], full["static"]["queries"]) == (8, 60_000)  # test_static_times_sixty_thousand_queries_a_reader
    assert (full["policy"]["readers"], full["policy"]["queries"]) == (8, 1000)
    assert full["static"]["list_bytes"] == 3_000_000
    for c in ("vacuum", "widevacuum", "waits", "outcomes", "neighbours", "concurrent", "disk"):
        assert (smoke[c]["writers"], smoke[c]["seconds"], smoke[c]["operations"]) == (2, 30, 2), c
    assert (full["vacuum"]["vacuums"], full["vacuum"]["cic"], full["vacuum"]["reindex"]) == (20, 10, 10)
    assert (full["disk"]["cancelled"], full["disk"]["cycles"]) == (20, 200)
    assert full["concurrent"]["writers"] == 8 and (full["concurrent"]["rows"], smoke["concurrent"]["rows"]) == (100_000, 2_000)  # each writer's share
    # one side of one pair per call by default (R28: a pair is one cold run per side, interleaved h, b, b, h); --runs overrides
    a = writepath.parse(["insert", "--dsn", "d", "--out", "/tmp/x.json"])
    assert writepath.Ctx(a).p["runs"] == 1
    assert writepath.Ctx(writepath.parse(["insert", "--dsn", "d", "--out", "/tmp/x.json", "--runs", "3"])).p["runs"] == 3
    # the CLI: every subcommand takes --dsn, --out and --smoke
    for c in writepath.COMMANDS:
        a = writepath.parse([c, "--dsn", "postgresql://localhost:29706/postgres", "--out", "/tmp/x.json", "--smoke"])
        assert (a.command, a.smoke, a.dsn) == (c, True, "postgresql://localhost:29706/postgres")
    from bench import writes

    assert writes.SMOKE == {"rows": 20_000, "work_rows": 20_000, "writers": 2, "readers": 2, "max_seconds": 60}


# ---- index WAL (I16) ----


class Duck:
    """A DuckDB connection standing in for Postgres: psycopg's %(name)s parameters as $name, LSN
    text as integers, and pg_walinspect's two functions as table macros over synthetic records
    (a record is in a scan iff it starts at or after its start and ends at or before its end, as
    pg_walinspect reads them)."""

    def __init__(self, blocks, records):
        import duckdb

        self.c, self.log = duckdb.connect(), []
        self.c.execute("CREATE TABLE blocks (start_lsn BIGINT, end_lsn BIGINT, reltablespace BIGINT, reldatabase BIGINT, relfilenode BIGINT, "
                       "relblocknumber BIGINT, resource_manager TEXT, record_length INT)")
        self.c.execute("CREATE TABLE records (start_lsn BIGINT, end_lsn BIGINT, resource_manager TEXT, record_length INT)")
        self.c.executemany("INSERT INTO blocks VALUES (?, ?, ?, ?, ?, ?, ?, ?)", blocks)
        self.c.executemany("INSERT INTO records VALUES (?, ?, ?, ?)", records)
        self.c.execute("CREATE MACRO pg_get_wal_block_info(s, e, d) AS TABLE SELECT * FROM blocks WHERE start_lsn >= s AND end_lsn <= e")
        self.c.execute("CREATE MACRO pg_get_wal_records_info(s, e) AS TABLE SELECT * FROM records WHERE start_lsn >= s AND end_lsn <= e")

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        p = {k: walattr.lsn_int(v) if isinstance(v, str) and "/" in v else v for k, v in (params or {}).items()}
        sql = re.sub(r"%\((\w+)\)s", r"$\1", re.sub(r"::(pg_lsn|oid|int8|bigint)", "", sql))
        return self.c.execute(sql, p)


IDX, HEAP, DB, SPC = 16_401, 16_384, 5, 1663


def lsn(n: int) -> str:
    return f"{n >> 32:X}/{n & 0xFFFFFFFF:X}"


def test_walattr_counts_records_once():
    # one Generic record touching two index blocks (100 bytes), one heap record (60), one index FPI
    # (XLOG, 8,300), one Generic record on another index's block (40), and a record outside the phase
    blocks = [(1000, 1100, SPC, DB, IDX, 3, "Generic", 100), (1000, 1100, SPC, DB, IDX, 7, "Generic", 100),
              (1100, 1160, SPC, DB, HEAP, 0, "Heap", 60),
              (1160, 9460, SPC, DB, IDX, 9, "XLOG", 8300),
              (9460, 9500, SPC, DB, IDX + 1, 0, "Generic", 40),
              (9500, 9600, SPC, DB, IDX, 3, "Generic", 100)]
    records = [(1000, 1100, "Generic", 100), (1100, 1160, "Heap", 60), (1160, 9460, "XLOG", 8300), (9460, 9500, "Generic", 40),
               (9500, 9600, "Generic", 100)]
    w = walattr.index_wal_on(Duck(blocks, records), lsn(1000), lsn(9500), IDX, DB, SPC)
    assert w == walattr.WalAttr(index_bytes=8400, generic_bytes=100, all_bytes=8500, generated_bytes=8500)
    # positive control: another database's relfilenode of the same number is not ours
    w2 = walattr.index_wal_on(Duck([(1000, 1100, SPC, DB + 1, IDX, 3, "Generic", 100)], [(1000, 1100, "Generic", 100)]), lsn(1000), lsn(1100), IDX, DB, SPC)
    assert w2.index_bytes == 0 and w2.all_bytes == 100


def test_walattr_single_scan():
    # a long index FPI record R straddles B = 5,000: it starts at 4,000 and ends at 6,000
    blocks = [(1000, 1100, SPC, DB, IDX, 1, "Generic", 100), (4000, 6000, SPC, DB, IDX, 2, "XLOG", 2000), (6000, 6050, SPC, DB, IDX, 1, "Generic", 50)]
    records = [(1000, 1100, "Generic", 100), (1100, 4000, "Heap", 2900), (4000, 6000, "XLOG", 2000), (6000, 6050, "Generic", 50)]
    d = Duck(blocks, records)
    w = walattr.index_wal_on(d, lsn(1000), lsn(6050), IDX, DB, SPC)
    assert w.index_bytes == 2150
    scans = [(s, p) for s, p in d.log if "pg_get_wal_block_info" in s]
    assert len(scans) == 1 and (scans[0][1]["start"], scans[0][1]["end"]) == (lsn(1000), lsn(6050))
    assert len([s for s, _ in d.log if "pg_get_wal_records_info" in s]) == 1
    # two half-scans [start, B] and [B, end] lose R
    halves = walattr.index_wal_on(Duck(blocks, records), lsn(1000), lsn(5000), IDX, DB, SPC).index_bytes \
        + walattr.index_wal_on(Duck(blocks, records), lsn(5000), lsn(6050), IDX, DB, SPC).index_bytes
    assert halves == 150
    assert walattr.lsn_int("1/0") == 1 << 32 and walattr.lsn_int("0/1F") == 31


def test_walattr_drain_waits_for_the_flush():
    class Conn:
        def __init__(self):
            self.flushed = [lsn(10), lsn(20), lsn(40)]

        def execute(self, sql, params=None):
            assert "pg_current_wal_flush_lsn" in sql
            self.row = (walattr.lsn_int(self.flushed.pop(0)) >= walattr.lsn_int(params[0]),)
            return self

        def fetchone(self):
            return self.row

    c = Conn()
    walattr.drain(c, lsn(30), timeout_s=5, poll_s=0)
    assert c.flushed == []
    with pytest.raises(TimeoutError):
        walattr.drain(Conn(), lsn(99), timeout_s=0, poll_s=0)


# ---- verdict rules (R28) ----


def row(name, **kw):
    return dataclasses.replace(tuples.ROW[name], **kw) if kw else tuples.ROW[name]


def pairs_of(qs, base=1.0):
    return [(base, base * x) for x in qs]


def test_verdict_rules():
    nc_f = row("plan_time_mean")  # class F, n/c (L = 1)
    assert nc_f.cls == "F" and nc_f.limit is None and nc_f.lower_is_better
    # calibration checks noise, it never sets a tolerance; an invalid calibration issues no verdict
    assert tuples.calibrate("F", [1.00, 1.01, 0.99, 1.02, 1.40]) == "invalid"
    assert tuples.calibrate("F", [1.00, 1.01, 0.99, 1.02, 1.015]) == "valid"
    d = tuples.decide(nc_f, pairs_of([1.20] * 5), calibrated="invalid")
    assert (d.verdict, d.cost) == ("invalid", "invalid")
    d = tuples.decide(nc_f, pairs_of([1.20] * 5))
    assert (d.cost, d.verdict) == ("cost", "fail")
    # a 1.5x ceiling (class B, five pairs): passes, unresolved for cost at n1; at n2 a cost
    ceil = row("reader_memory_footprint")
    assert ceil.limit == 1.5
    d = tuples.decide(ceil, pairs_of([0.99, 1.40, 1.40, 1.40, 1.40]))
    assert (d.verdict, d.cost) == ("pass", "needs n2")
    d = tuples.decide(ceil, pairs_of([0.99] + [1.40] * 9))
    assert (d.verdict, d.cost) == ("pass", "cost")
    # five 1.51s against 1.5: a fail and a cost (the old fixture said "inconclusive")
    d = tuples.decide(ceil, pairs_of([1.51] * 5))
    assert (d.verdict, d.cost) == ("fail", "cost")
    # Codex's autovacuum example: W0/W0 all 1.000, head/W0 all 1.029, class G (tau 0.03)
    av = row("autovacuum_run_median")
    assert (av.cls, av.limit) == ("G", None)
    assert tuples.calibrate("G", [1.0] * 4) == "valid"
    d = tuples.decide(av, pairs_of([1.029] * 4))
    assert (d.verdict, d.cost) == ("needs n2", "needs n2")  # Lo > 1 at n1
    d = tuples.decide(av, pairs_of([1.029] * 8))
    assert (d.verdict, d.cost) == ("pass", "cost")
    assert (d.L, d.tau, d.n) == (1.0, 0.03, 8)
    assert d.m == pytest.approx(1.029) and d.U == pytest.approx(1.029) and d.Lo == pytest.approx(1.029)
    # orientation: throughput 0.96 of W0's is q = 1.0417
    assert tuples.q(1.0, 0.96, lower_is_better=False) == pytest.approx(1.0417, abs=1e-4)
    # zeros, in both directions
    assert tuples.q(0, 0, True) == 1 and tuples.q(0, 0, False) == 1
    assert tuples.q(0, 2, True) == math.inf and tuples.q(2, 0, True) == 0
    assert tuples.q(0, 2, False) == 0 and tuples.q(2, 0, False) == math.inf
    # q = L exactly passes
    d = tuples.decide(ceil, pairs_of([1.00, 1.10, 1.20, 1.30, 1.50]))
    assert d.verdict == "pass"
    # an autovacuum row at 0.99..1.03 passes and is no cost (U <= 1.03, Lo < 1); one at 1.031 is unresolved
    d = tuples.decide(av, pairs_of([0.99, 1.00, 1.01, 1.02, 1.03][:4]))
    assert (d.verdict, d.cost) == ("pass", "no cost")
    d = tuples.decide(dataclasses.replace(av, samples=(5, 10)), pairs_of([0.99, 1.00, 1.01, 1.02, 1.03]))
    assert (d.verdict, d.cost) == ("pass", "no cost")
    d = tuples.decide(dataclasses.replace(av, samples=(5, 10)), pairs_of([0.99, 1.00, 1.01, 1.02, 1.031]))
    assert (d.verdict, d.cost) == ("needs n2", "needs n2")
    # median under the limit, U over it: unresolved at n1, still at n2 -> ineligible and a cost
    d = tuples.decide(nc_f, pairs_of([0.98, 1.00, 1.01, 1.03, 1.10]))
    assert (d.verdict, d.cost) == ("needs n2", "needs n2")
    d = tuples.decide(nc_f, pairs_of([0.98, 0.99, 1.00, 1.00, 1.01, 1.01, 1.02, 1.03, 1.10, 1.10]))
    assert (d.verdict, d.cost) == ("ineligible", "cost")
    # the false-pass bounds, per decision
    assert tuples.false_pass_bound(5, 10) == 43 / 1024 and tuples.false_pass_bound(4, 8) == 25 / 256
    assert "per decision" in tuples.false_pass_bound.__doc__
    # rate rows: events over exposure; equal events in half the exposure fails; 0 against 0 passes
    rate = row("count_retries")
    assert rate.kind == "rate"
    d = tuples.decide(rate, [((10, 1000), (10, 500))])
    assert (d.verdict, d.cost) == ("fail", "cost")
    d = tuples.decide(rate, [((0, 1000), (0, 900))])
    assert (d.verdict, d.cost) == ("pass", "no cost")
    zero = row("incomplete")
    assert zero.kind == "zero"
    assert tuples.decide(zero, [((0, 1), (0, 1))]).verdict == "pass"
    assert tuples.decide(zero, [((0, 1), (1, 1))]).verdict == "fail"
    # a missing observation is invalid, never a pass
    d = tuples.decide(nc_f, pairs_of([1.0] * 4) + [(1.0, None)])
    assert (d.verdict, d.cost) == ("invalid", "invalid")
    assert tuples.decide(nc_f, []).verdict == "invalid"
    # screening's single pair only removes: a clear fail fails, anything else decides nothing
    assert tuples.decide(nc_f, pairs_of([1.5])).verdict == "fail"
    assert tuples.decide(nc_f, pairs_of([1.0])).verdict == "invalid"


def test_rows_executable():
    names = [r.name for r in tuples.ROWS]
    assert len(names) == len(set(names))
    for r in tuples.ROWS:
        assert r.cls in ("I", "B", "F", "G", "C") and r.kind in ("limit", "rate", "zero", "cost", "ceiling"), r.name
        assert r.exposure and r.statistic and r.baseline, r.name
        assert r.build in ("release", "measure"), r.name
        assert r.applies(K0) in (True, False) and r.invalid({}) is None
    # each row's invalid-run condition: a flush in a no-flush row, incomplete equal work, an absent observer
    assert row("single_row_off").invalid({"flushes": 1}) == "a flush in a no-flush row"
    assert row("lateness_p99").invalid({"incomplete": True}) == "incomplete equal work"
    assert row("count_retries").invalid({"observers_absent": ["measure_count_passes"]}).startswith("observer absent")
    assert row("at_merge_p99").applies(dataclasses.replace(K0R, merge=True)) and not row("at_merge_p99").applies(K0R)
    assert row("single_row_standard").applies(Tuple(True, False, False, 4)) and not row("single_row_standard").applies(K0)
    assert row("count_retries").build == "measure" and row("reader_memory_heap").build == "measure"
    assert row("waiting_threshold").build == "measure"


# ---- the choice (R17) ----

ON, OFF = True, False
DIG = tuples.Digests(release="r1", measure="m1", w0="w0", w0m="w0m")


def member(t, key, role, baseline, fsync, pairs, digests=DIG, settings=None):
    r = tuples.row_of(key)
    return tuples.Member(digests=tuples.member_digests(digests, r.build, baseline), settings=settings if settings is not None else tuples.settings_of(t, threshold=r.threshold),
                         workload="synthetic", seed=0, baseline=baseline, fsync=fsync, role=role, tuple_=t, row=key, pairs=tuple(pairs),
                         decision=tuples.decide(r, pairs))


def good_pairs(r, q=1.0):
    """Pairs at ratio `q`: n1 of them at 1.0 (no cost), n2 otherwise (so a constant ratio above 1
    within its limit passes at n2, reproducibly adverse: a cost)."""
    if r.kind in ("rate", "zero"):
        return [((0, 100), (0, 100))]
    n1, n2 = tuples.stages(r)
    n = n1 if q == 1.0 else n2
    return pairs_of([q] * n) if r.lower_is_better else [(1.0, 1.0 / q)] * n


def ceiling_runs(ev, t, reps=None, events=0, exposure=100, digests=DIG, role="candidate"):
    """The publication ceiling's identified runs for repetitions 1..n1 (or `reps`): each (0, 100) unless `events` says otherwise."""
    r = tuples.ROW["publish_busy_rate"]
    for rid in tuples.ceiling_runs(t, reps or tuples.stages(r)[0], digests.release):
        pair = ((0, 0), (events, exposure))
        ev.add(tuples.Member(digests=tuples.member_digests(digests, r.build, "self"), settings=tuples.settings_of(t, threshold=r.threshold), workload=rid.workload,
                             seed=rid.seed, baseline="self", fsync=rid.fsync, role=role, tuple_=t, row=r.name, pairs=(pair,), decision=tuples.decide(r, [pair]),
                             run_id=rid))


def judge(ev, t, role="candidate", q=None, digests=DIG, rows=None):
    """Every member `t` needs as `role`: each applicable row's cases, against its baselines, at
    its fsync settings; ratio rows at 1.0 unless `q` names another ratio for a row key."""
    q = q or {}
    for r in tuples.ROWS:
        if not r.applies(t) or (rows is not None and r.name not in rows):
            continue
        if r.kind == "ceiling":
            ceiling_runs(ev, t, digests=digests, role=role)
            continue
        for key in tuples.keys(r):
            for b in tuples.baselines(r, role, t):
                for f in r.fsyncs:
                    ev.add(member(t, key, role, b, f, good_pairs(r, q.get(key, q.get(r.name, 1.0))), digests))
    if role == "candidate":
        for f in (False, True):
            ev.add(member(t, "G2", role, "self", f, [(100.0, 40.0)] * 4, digests))
    if t.merge and role == "candidate":
        judge(ev, dataclasses.replace(t, merge=False), "control", digests=digests, rows=tuples.CONTROL_ROWS)


def judge_neighbour(ev, p, q=None, digests=DIG):
    """Neighbour configuration `p` (a Planned, with its index option) on every neighbour row."""
    for r in tuples.ROWS:
        if r.name not in tuples.NEIGHBOUR_ROWS or not r.applies(p.tuple_):
            continue
        for key in tuples.keys(r):
            for b in tuples.baselines(r, "neighbour", p.tuple_):
                ev.add(member(p.tuple_, key, "neighbour", b, False, good_pairs(r, (q or {}).get(key, 1.0)), digests,
                              settings=tuples.settings_of(p.tuple_, p.options, r.threshold)))


def settle(ev, approvals=(), amendments=(), digests=DIG):
    """choose(), judging the default's neighbours cost-free whenever it asks for only them."""
    while True:
        c = tuples.choose(ev, approvals, amendments)
        if isinstance(c, tuples.NeedJudging) and c.neighbours and all(role == "neighbour" for _, role in c.tuples):
            for p in c.neighbours:
                judge_neighbour(ev, p, digests=digests)
            continue
        return c


def g2(ev, t, p99, digests=DIG):
    for f in (False, True):
        ev.add(member(t, "G2", "candidate", "self", f, [(100.0, p99)] * 4, digests))


def screen_out(ev, t, digests=DIG):
    ev.add(member(t, "lateness_p99", "candidate", "w0-reuse-off", False, pairs_of([2.0]), digests))


def preserved(ev, digests=DIG):
    judge(ev, K0, "preservation", digests=digests)
    judge(ev, K0R, "preservation", digests=digests)


def every_other(ev, keep, digests=DIG):
    """Screens out every tuple but `keep`."""
    for t in ORDER:
        if t not in keep:
            screen_out(ev, t, digests)


def T(a, r, m, t):
    return Tuple(a, r, m, float(t))


def test_tuples_choose(tmp_path):
    # the ordered set: 18 distinct tuples, K0r once, in (off, off, on) at 4 MB
    assert len(ORDER) == 18 and len(set(ORDER)) == 18 and set(ORDER) == set(tuples.ALL)
    assert ORDER.count(K0R) == 1 and ORDER[-1] == K0 and ORDER[-2] == T(ON, OFF, OFF, 4)
    assert ORDER[:4] == [T(ON, ON, ON, t) for t in (8, 4, 2, 1)]
    assert [t for t in ORDER if (t.analyzed, t.merge, t.reuse) == (OFF, OFF, ON)] == [T(OFF, ON, OFF, t) for t in (8, 4, 2, 1)]

    # preservation: K0 or K0r not cost-free blocks shipping
    ev = tuples.Evidence(DIG, tmp_path / "ev.jsonl")
    judge(ev, K0, "preservation")
    judge(ev, K0R, "preservation", q={"lateness_p99": 1.10})
    every_other(ev, [])
    c = settle(ev)
    assert isinstance(c, tuples.Choice) and c.blocked and "K0r" in c.blocked
    # a K0 preservation result never counts as a candidate result
    ev = tuples.Evidence(DIG)
    preserved(ev)
    assert not tuples.eligible(ev, K0) and tuples.cost_free(ev, K0, role="preservation")
    # screening never removes K0 or K0r: with every other tuple screened out, K0r must be judged
    every_other(ev, [])
    c = settle(ev)
    assert isinstance(c, tuples.NeedJudging) and c.tuples == ((K0R, "candidate"),)

    # the first eligible tuple carrying a cost: the searches column and the default differ
    ev = tuples.Evidence(DIG)
    preserved(ev)
    a8, k0r8 = T(ON, ON, ON, 8), T(OFF, ON, OFF, 4)
    judge(ev, a8, q={"lateness_p99": 1.02})  # within its n/c limit (U <= 1.03), reproducibly adverse at n2
    judge(ev, k0r8)
    every_other(ev, [a8, k0r8])
    c = settle(ev)
    assert tuples.eligible(ev, a8) and not tuples.cost_free(ev, a8)
    assert c.searches == a8 and c.default == k0r8

    # a confirmation turning the default from cost-free into eligible-with-cost: a fallback
    ev = tuples.Evidence(DIG)
    preserved(ev)
    d1, d2 = T(ON, ON, ON, 8), T(OFF, ON, OFF, 4)
    judge(ev, d1)
    judge(ev, d2)
    every_other(ev, [d1, d2])
    assert settle(ev).default == d1
    judge(ev, d1, q={"reads_qps": 1.02}, rows=["reads_qps"])
    c = settle(ev)
    assert tuples.eligible(ev, d1) and not tuples.cost_free(ev, d1)
    assert c.default == d2 and c.searches == d1

    # a higher-priority threshold not cost-free on the earlier binary and cost-free now
    old, new = DIG, dataclasses.replace(DIG, release="r2", measure="m2")
    ev = tuples.Evidence(old)
    preserved(ev, old)
    t8, t4 = T(ON, ON, ON, 8), T(ON, ON, ON, 4)
    judge(ev, t8, q={"index_wal_merge_on_w0": 1.2}, digests=old)
    judge(ev, t4, digests=old)
    for t in ORDER[2:]:
        screen_out(ev, t, old)
    c = settle(ev)
    assert c.default == t4
    plan = tuples.confirmation_set(c, ev)
    assert (t8, "candidate") in [(p.tuple_, p.role) for p in plan]
    ev2 = tuples.Evidence(new, members=ev.members)  # the same set, read for the confirmation binary
    assert isinstance(settle(ev2, digests=new), tuples.NeedJudging)  # nothing from the old binary counts
    preserved(ev2, new)
    judge(ev2, t8, digests=new)
    judge(ev2, t4, digests=new)
    for t in ORDER[2:]:
        screen_out(ev2, t, new)
    assert settle(ev2, digests=new).default == t8

    # a fallback needing a tuple without a result on the final binary: NeedJudging
    ev = tuples.Evidence(DIG)
    preserved(ev)
    first, later = ORDER[0], ORDER[1]
    judge(ev, first, q={"txn10_p50_on": 1.5})  # fails its 1.15 limit
    c = settle(ev)
    assert isinstance(c, tuples.NeedJudging) and (later, "candidate") in c.tuples

    # thresholds within a set: 8 (cost-free, misses G2), 4 (cost-free, meets G2) -> 4
    ev = tuples.Evidence(DIG)
    preserved(ev)
    s8, s4, s2, s1 = (T(ON, ON, ON, t) for t in (8, 4, 2, 1))
    for t in (s8, s4, s2, s1):
        judge(ev, t)
    g2(ev, s8, 60.0)
    every_other(ev, [s8, s4, s2, s1])
    assert settle(ev).default == s4
    # none meets G2: 4 when cost-free
    for t in (s4, s2, s1):
        g2(ev, t, 60.0)
    assert settle(ev).default == s4
    # ... else the largest cost-free
    judge(ev, s4, q={"lateness_p99": 1.10})
    assert settle(ev).default == s8

    # a missing row: not eligible
    ev = tuples.Evidence(DIG)
    preserved(ev)
    t = T(ON, ON, ON, 8)
    judge(ev, t, rows=[r.name for r in tuples.ROWS if r.name != "copy_rows_s"])
    assert not tuples.eligible(ev, t)
    judge(ev, t, rows=["copy_rows_s"])
    assert tuples.eligible(ev, t)

    # a screened-out merge-off control is still demanded for its merge-on tuple's WAL row
    ev = tuples.Evidence(DIG)
    preserved(ev)
    m_on, ctrl = T(ON, ON, ON, 8), T(ON, ON, OFF, 8)
    judge(ev, m_on)
    ev.members[:] = [x for x in ev.members if not (x.role == "control" and x.tuple_ == ctrl)]
    screen_out(ev, ctrl)
    c = settle(ev)
    assert isinstance(c, tuples.NeedJudging) and (ctrl, "control") in c.tuples
    judge(ev, ctrl, "control", rows=tuples.CONTROL_ROWS)
    every_other(ev, [m_on])
    assert settle(ev).default == m_on

    # merge-on within 1.5x its control but over 1.10x W0: eligible, never the default without an Approval
    ev = tuples.Evidence(DIG)
    preserved(ev)
    judge(ev, m_on, q={"index_wal_merge_on_control": 1.4, "index_wal_merge_on_w0": 1.2})
    judge(ev, k0r8)
    every_other(ev, [m_on, k0r8])
    c = settle(ev)
    assert tuples.eligible(ev, m_on) and c.default == k0r8 and c.searches == m_on
    u = [x.decision.U for x in ev.members if x.tuple_ == m_on and x.row == "index_wal_merge_on_w0"]
    ok = [tuples.Approval(m_on, "index_wal_merge_on_w0", b, tuples.ROW["index_wal_merge_on_w0"].statistic, 1.25) for b in ("w0-reuse-off", "w0-reuse-on")]
    assert max(u) == pytest.approx(1.2) and settle(ev, approvals=ok).default == m_on

    # an Approval covers its U only: 1.03 under max_U 1.04 is approved; at 1.06 a cost again; a
    # second costly row still blocks
    ev = tuples.Evidence(DIG)
    preserved(ev)
    a = T(ON, ON, ON, 8)
    rm = "reader_memory_footprint"  # a 1.5x ceiling, W0 baseline
    judge(ev, a, q={rm: 1.03})
    stat = tuples.ROW[rm].statistic
    appr = [tuples.Approval(a, rm, b, stat, 1.04) for b in ("w0-reuse-off", "w0-reuse-on")]
    assert tuples.eligible(ev, a) and not tuples.cost_free(ev, a) and tuples.cost_free(ev, a, approvals=appr)
    judge(ev, a, q={rm: 1.06}, rows=[rm])
    assert tuples.eligible(ev, a) and not tuples.cost_free(ev, a, approvals=appr)
    judge(ev, a, q={rm: 1.03}, rows=[rm])
    judge(ev, a, q={"outside_peak": 1.03}, rows=["outside_peak"])
    assert not tuples.cost_free(ev, a, approvals=appr)
    # an approved cost never makes a failed limit pass; an Amendment of the limit does, recorded apart
    judge(ev, a, q={"outside_peak": 1.0}, rows=["outside_peak"])
    judge(ev, a, q={rm: 1.6}, rows=[rm])  # past 1.5
    big = [tuples.Approval(a, rm, b, stat, 2.0) for b in ("w0-reuse-off", "w0-reuse-on")]
    assert not tuples.eligible(ev, a) and not tuples.cost_free(ev, a, approvals=big)
    assert tuples.eligible(ev, a, amendments=[tuples.Amendment(rm, 1.7)])
    assert all(x.decision.verdict == "fail" for x in ev.members if x.tuple_ == a and x.row.startswith(rm) and x.decision.m > 1.5)

    # four results for one tuple (I28): release and measure digests, candidate and preservation,
    # W0 at reuse off and on, fsync on and off; each decision reads only its own member
    ev = tuples.Evidence(DIG)
    k = "lateness_p99"
    for dg in (DIG, dataclasses.replace(DIG, release="r0")):
        for role in ("candidate", "preservation"):
            for b in ("w0-reuse-off", "w0-reuse-on"):
                for f in (False, True):
                    tag = (dg.release == "r1") * 1000 + (role == "candidate") * 100 + (b == "w0-reuse-on") * 10 + f
                    ev.add(member(K0, k, role, b, f, pairs_of([1.0 + tag / 1e5] * 4), dg))
    for role in ("candidate", "preservation"):
        for b in ("w0-reuse-off", "w0-reuse-on"):
            for f in (False, True):
                got = ev.get(K0, k, role, b, f)
                tag = 1000 + (role == "candidate") * 100 + (b == "w0-reuse-on") * 10 + f
                assert got.decision.m == pytest.approx(1.0 + tag / 1e5)
    # a measure row reads the measure digest: the release digest's members don't count for it
    mk = "count_retries"
    ev.add(member(K0, mk, "candidate", "w0-reuse-off", False, [((0, 10), (0, 10))], dataclasses.replace(DIG, measure="m0")))
    assert ev.get(K0, mk, "candidate", "w0-reuse-off", False) is None
    ev.add(member(K0, mk, "candidate", "w0-reuse-off", False, [((0, 10), (0, 10))]))
    assert ev.get(K0, mk, "candidate", "w0-reuse-off", False) is not None
    # settings that don't read back as the tuple's are never used
    wrong = tuples.settings_of(K0R)
    ev.add(member(K0, k, "candidate", "w0-reuse-off", True, pairs_of([9.0] * 4), settings=wrong))
    assert ev.get(K0, k, "candidate", "w0-reuse-off", True).decision.m < 2
    # append-only JSON lines, read back the same
    p = tmp_path / "four.jsonl"
    e1 = tuples.Evidence(DIG, p)
    for x in ev.members[:5]:
        e1.add(x)
    assert tuples.Evidence.load(p, DIG).members == ev.members[:5]

    # only the default runs optionless in the confirmation; neighbours are planned
    ev = tuples.Evidence(DIG)
    preserved(ev)
    judge(ev, a8, q={"lateness_p99": 1.02})
    judge(ev, k0r8)
    every_other(ev, [a8, k0r8])
    c = settle(ev)
    plan = tuples.confirmation_set(c, ev)
    assert [p.tuple_ for p in plan if p.optionless] == [c.default]
    roles = {(p.tuple_, p.role) for p in plan}
    assert {(c.default, "candidate"), (c.searches, "candidate"), (K0, "preservation"), (K0R, "preservation")} <= roles
    assert all((t, "candidate") in roles for t in ORDER[: ORDER.index(c.default)] if t != c.searches)
    nb = [p for p in plan if p.role == "neighbour"]
    assert (T(OFF, OFF, OFF, 4), "") in [(p.tuple_, p.options) for p in nb]  # the other reuse setting
    assert {p.tuple_.threshold_mb for p in nb} == {4.0, 0.125, 64.0}
    assert {p.options for p in nb} == {"", "target_segment_count = 128", "partition_by"}

    # a neighbour with a cost: a fallback to the next default, the old one removed
    ev = tuples.Evidence(DIG)
    preserved(ev)
    d1, d2 = T(ON, ON, ON, 8), T(ON, ON, ON, 4)
    judge(ev, d1)
    judge(ev, d2)
    every_other(ev, [d1, d2])
    c = settle(ev)
    assert c.default == d1
    other = dataclasses.replace(d1, reuse=False)
    assert tuples.Planned(other, "neighbour", False, "") in tuples.confirmation_set(c, ev)
    ev.add(member(other, "vacuum_s", "neighbour", "w0-reuse-off", False, pairs_of([1.2] * 5)))
    c2 = settle(ev)
    assert c2.default == d2 and c2.removed == (d1,)
    # a neighbour measured with an index option is a different configuration from the plain one
    assert ev.get(other, "vacuum_s", "neighbour", "w0-reuse-off", False, options="partition_by").decision.m == 1.0  # not the plain one's 1.2


def test_neighbours_block_until_cost_free():
    """R17: each neighbour of the default must be cost-free; R28: unresolved is never free. A
    missing neighbour member, one at "needs n2", and an invalid one each block the default
    (NeedJudging naming that neighbour, with its index option), never pass silently."""
    ev = tuples.Evidence(DIG)
    preserved(ev)
    d1 = T(ON, ON, ON, 8)
    judge(ev, d1)
    every_other(ev, [d1])
    c = tuples.choose(ev)
    assert isinstance(c, tuples.NeedJudging) and set(c.neighbours) == set(tuples.neighbours(d1))  # missing
    assert all(role == "neighbour" for _, role in c.tuples)
    assert settle(ev).default == d1
    p = next(x for x in tuples.neighbours(d1) if x.options == "partition_by")
    r = tuples.ROW["vacuum_s"]
    b = tuples.baselines(r, "neighbour", p.tuple_)[0]
    st = tuples.settings_of(p.tuple_, p.options)
    ev.add(member(p.tuple_, "vacuum_s", "neighbour", b, False, pairs_of([1.01] * 5), settings=st))  # every pair worse at n1: needs n2
    c = tuples.choose(ev)
    assert isinstance(c, tuples.NeedJudging) and c.neighbours == (p,)
    ev.add(member(p.tuple_, "vacuum_s", "neighbour", b, False, [(None, None)] * 5, settings=st))  # an invalid run
    assert tuples.choose(ev).neighbours == (p,)
    ev.add(member(p.tuple_, "vacuum_s", "neighbour", b, False, pairs_of([1.0] * 5), settings=st))
    assert tuples.choose(ev).default == d1


def test_optionless_default_found():
    """The optionless default (R17's confirmation) reads back "default" for the options it didn't
    set and ("optionless", "true"): the evidence finds it only with the binary's compiled defaults,
    and only for an optionless lookup."""
    d = T(ON, ON, ON, 8)
    optionless = frozenset({("bitbm25.enable_pending_reuse", "on"), ("pending_analyzed", "default"), ("merge_on_insert", "default"),
                            ("max_mutable_segment_size", str(8 << 20)), ("optionless", "true")})
    ev = tuples.Evidence(DIG, defaults={"pending_analyzed": "true", "merge_on_insert": "true"})
    m = member(d, "vacuum_s", "candidate", "w0-reuse-on", False, pairs_of([1.0] * 5), settings=optionless)
    ev.add(m)
    assert ev.get(d, "vacuum_s", "candidate", "w0-reuse-on", False, optionless=True) is m
    assert ev.get(d, "vacuum_s", "candidate", "w0-reuse-on", False) is None  # the explicit tuple's member is another
    assert tuples.Evidence(DIG, members=ev.members).get(d, "vacuum_s", "candidate", "w0-reuse-on", False, optionless=True) is None  # no defaults
    other = tuples.Evidence(DIG, members=ev.members, defaults={"pending_analyzed": "false", "merge_on_insert": "true"})
    assert other.get(d, "vacuum_s", "candidate", "w0-reuse-on", False, optionless=True) is None
    explicit = member(d, "vacuum_s", "candidate", "w0-reuse-on", False, pairs_of([1.0] * 5))
    ev.add(explicit)
    assert ev.get(d, "vacuum_s", "candidate", "w0-reuse-on", False) is explicit
    assert ev.get(d, "vacuum_s", "candidate", "w0-reuse-on", False, optionless=True) is m


def test_member_digest_convention():
    """A member records only its build's digests (Minor e): a release member blanks the measure
    digests and a measure member the release ones; the evidence refuses any other."""
    assert tuples.member_digests(DIG, "release", "w0-reuse-off") == tuples.Digests("r1", "", "w0", "")
    assert tuples.member_digests(DIG, "measure", "w0-reuse-off") == tuples.Digests("", "m1", "", "w0m")
    assert tuples.member_digests(DIG, "release", "self") == tuples.Digests("r1", "", "", "")
    ev = tuples.Evidence(DIG)
    m = member(K0, "lateness_p99", "candidate", "w0-reuse-off", False, pairs_of([1.0] * 4))
    with pytest.raises(ValueError, match="only its build's digests"):
        ev.add(dataclasses.replace(m, digests=DIG))
    ev.add(m)
    assert ev.get(K0, "lateness_p99", "candidate", "w0-reuse-off", False) is m


def test_rows_declared_baseline_governs():
    """Ruling (Important 10): A10's instructions ("w0-same") are judged against W0 at the
    candidate's own reuse setting; a "w0" row against both for a candidate."""
    a10, late = tuples.ROW["a10_instructions"], tuples.ROW["lateness_p99"]
    assert tuples.baselines(a10, "candidate", T(ON, OFF, OFF, 4)) == ["w0-reuse-off"]
    assert tuples.baselines(a10, "candidate", K0R) == ["w0-reuse-on"]
    assert tuples.baselines(a10, "preservation", K0) == ["w0-reuse-off"]
    assert tuples.baselines(late, "candidate", K0R) == ["w0-reuse-off", "w0-reuse-on"]
    assert tuples.baselines(late, "preservation", K0R) == ["w0-reuse-on"]
