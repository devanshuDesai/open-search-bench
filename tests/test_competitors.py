"""The wave gate's competitor columns (D6 Step 3, lead decision 22): pg_search and TIN beside our
extension in one container, without Docker or a server. Each translation rule has its own test:
a workload runs on an engine only as its exact counterpart, else its cell says why not."""

import importlib
import json
import subprocess

import pytest

from bench import competitors as cx
from bench import functions, gate, ql, scale, wave

TEXTS = ["w1 OR w2 OR w3", "w4 OR w5"]
EXTRA = [(n, kind, sql) for m in ("functions", "ql", "analysis", "covering", "qs_det", "scale")
         for kind in ("WAVE_WORKLOADS", "COLD_WORKLOADS", "BUILD_WORKLOADS") for n, sql in getattr(importlib.import_module(f"bench.{m}"), kind, [])]
NAMES = wave.judged_names([1, 8], [(n, sql) for n, _, sql in EXTRA])
ROWS = cx.workloads(NAMES, EXTRA)


def plan(engine, name, variant="defaults", texts=TEXTS):
    kind, sql = ROWS[name]
    return cx.translate(engine, name, kind, sql, texts, variant)


def refused(engine, name, *why):
    p = plan(engine, name)
    assert not p.runs and p.sql is None and p.cell.startswith("not supported: "), (engine, name, p)
    for w in why:
        assert w in p.cell, (engine, name, p.cell)


# ---- translation: one test per rule ----


def test_term_workloads_run_on_both_engines_as_engine_objects():
    """Today's term workloads run through engine objects: `|||`/`&&&` and pdb.score for pg_search
    (the README's method), `==>` and tin.score for TIN."""
    for engine in ("pg_search", "tin"):
        for name in ("clean:top10:or:c1:prep", "churned:count:and:c8:plain"):
            p = plan(engine, name)
            assert p.runs and p.sql is None and p.cell == ""
    assert cx.Tin.TOP == "SELECT id FROM {t} WHERE body ==> %s ORDER BY tin.score(ctid) DESC LIMIT 10"


def test_plain_score_is_tin_score_on_tin_and_pdb_score_on_pg_search():
    """Lead decision 22: TIN runs as TIN is used, `tin.score(ctid)`; pg_search scores by its key
    and reads the OR text as a match disjunction of its words."""
    assert plan("tin", "two-field:other").sql == "SELECT id FROM two_field WHERE title ==> %s ORDER BY tin.score(ctid) DESC LIMIT 10"
    assert plan("pg_search", "two-field:other").sql == (
        "SELECT id FROM two_field WHERE title ||| replace(%s, ' OR ', ' ') ORDER BY pdb.score(id) DESC LIMIT 10")
    assert plan("tin", "scale-join-top10").sql.endswith("WHERE p.body ==> %s ORDER BY tin.score(p.ctid) DESC LIMIT 10")
    assert plan("tin", "cold:restart").sql == "SELECT id FROM docs_bb WHERE body ==> %s ORDER BY tin.score(ctid) DESC LIMIT 10"
    assert plan("pg_search", "cold:restart").sql == (
        "SELECT id FROM docs_bb WHERE body ||| replace(%s, ' OR ', ' ') ORDER BY pdb.score(id) DESC LIMIT 10")


def test_score_options_map_to_tins_exact_counterparts():
    """dense_ratio 0.1 is tin.score's own elision; dense_ratio NULL with k1 is tin.full_score (b at
    0.75, ours); max_score and score_inspect as Lead's t/033 pairs them."""
    assert plan("tin", "dense_ratio").sql == "SELECT id, tin.score(ctid) AS s FROM fn_docs WHERE body ==> %s ORDER BY s DESC LIMIT 10"
    assert plan("tin", "k1").sql == "SELECT id, tin.full_score(ctid, 2, 0.75) AS s FROM fn_docs WHERE body ==> %s ORDER BY s DESC LIMIT 10"
    assert plan("tin", "max_score").sql == (
        "SELECT id, tin.score(ctid) / tin.max_score(ctid) FROM fn_docs WHERE body ==> %s ORDER BY tin.score(ctid) DESC LIMIT 10")
    assert plan("tin", "score_inspect").sql == "SELECT * FROM tin.score_inspect('fn_docs_idx', %s)"


def test_tins_functions_map_one_to_one():
    """highlight, highlight_ansi and tokenize are TIN's functions under bitbm25.: the same call."""
    assert plan("tin", "highlight").sql.startswith("SELECT id, tin.highlight(body) FROM fn_docs WHERE body ==> %s")
    assert plan("tin", "highlight_ansi").sql.startswith("SELECT id, tin.highlight_ansi(body, 80) FROM fn_docs")
    assert plan("tin", "tokenize").sql == "SELECT count(*) FROM tin.tokenize(left(repeat(%s || ' ', 1000), 10000))"


def test_a_function_without_a_counterpart_is_not_supported():
    """A function the engine lacks reads not supported naming the call, never a near-equivalent
    (TIN's highlight is no snippet; pdb.more_like_this picks its own terms)."""
    for name, call in (("snippet", "bitbm25.snippet(body)"), ("snippets", "bitbm25.snippets(body, max_num_chars => 50)"),
                       ("explain_score", "bitbm25.explain_score(ctid)"), ("more_like_this", "bitbm25.more_like_this("),
                       ("cv/facets", "bitbm25.facet(cat)"), ("qs-dismax-one", "bitbm25.disjunction_max("), ("cold_prewarm", "bitbm25.prewarm(")):
        refused("tin", name, "TIN has no counterpart of " + call)
    for name, call in (("highlight", "bitbm25.highlight(body)"), ("highlight_ansi", "bitbm25.highlight_ansi(body, 80)"),
                       ("max_score", "bitbm25.max_score(ctid)"), ("score_inspect", "bitbm25.score_inspect("),
                       ("dense_ratio", "bitbm25.score(ctid, dense_ratio => 0.1)"), ("k1", "bitbm25.score(ctid, dense_ratio => NULL, k1 => 2)"),
                       ("more_like_this", "bitbm25.more_like_this("), ("cv/facets", "bitbm25.facet(cat)"),
                       ("qs-dismax-two", "bitbm25.disjunction_max("), ("cold_prewarm", "bitbm25.prewarm(")):
        refused("pg_search", name, "pg_search has no counterpart of " + call)


def test_pg_bitbm25_settings_are_not_supported():
    """A workload that sets one of our settings isn't the engine's (an unknown `bitbm25.` setting
    would be a silent placeholder); Postgres's own settings ride along. pg_search's map gives its
    own counterpart of the 4-worker runs."""
    refused("tin", "scale-5m-top10-4w", "pg_bitbm25's setting bitbm25.max_parallel_workers")
    for engine in ("tin", "pg_search"):
        refused(engine, "scale-p16g-top10", "pg_bitbm25's setting bitbm25.partition_statistics")
    assert plan("tin", "scale-5m-top10-serial").sql == (
        "SET max_parallel_workers_per_gather = 0;\nSELECT id FROM sc_big WHERE body ==> %s ORDER BY tin.score(ctid) DESC LIMIT 10")
    assert plan("pg_search", "scale-5m-top10-4w").sql == scale.PG_SEARCH["scale-5m-top10-4w"].replace("{t}", "sc_big")


def test_tinql_lead_refuses_is_not_supported_on_tin():
    """bench.tinql reads the text; pg_bitbm25's supersets of TINQL (Lead's refusals: constant and
    negative boosts, `*` on a relation's left) read not supported as Lead would refuse them."""
    assert cx.lead_runs("w1 OR w2") is None and cx.lead_runs('"w1 w2"~2') is None
    assert cx.lead_runs("ALL OF [w1 w2 w3] NEAR/10 w1") is None and cx.lead_runs("w1^2 w2") is None
    assert "constant boost" in cx.lead_runs("w1^=2")
    assert "negative boost" in cx.lead_runs("w1^-1")
    assert "`*`" in cx.lead_runs("* NOT ENCLOSES w1") and "`*`" in cx.lead_runs("(* ENCLOSES w1) IN FIRST 2 WORDS")
    assert cx.lead_runs("w1 NEAR w2").startswith("not TINQL: ")
    shape = f"SELECT id FROM fn_docs WHERE body ==> regexp_replace(repeat(%s || ' OR ', 5), '{ql.WORDS}', '\\1^=2') ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
    p = cx.translate("tin", "custom", "WAVE_WORKLOADS", shape, TEXTS)
    assert p.cell.startswith("not supported: Lead refuses 'w1^=2': ") and "constant boost" in p.cell
    assert plan("tin", "ql/near5/top10").sql.endswith("'\\1 NEAR/5 \\2') ORDER BY tin.score(ctid) DESC LIMIT 10")
    assert plan("tin", "tin/allof5-near10/top10").runs and plan("tin", "tin/phrase-prefix/count").runs


def test_query_texts_are_evaluated_as_postgres_builds_them():
    assert cx.query_texts("%s", TEXTS) == TEXTS
    assert cx.query_texts("replace(%s, ' OR ', ' ')", TEXTS) == ["w1 w2 w3", "w4 w5"]
    rx = f"regexp_replace(repeat(%s || ' OR ', 5), '{ql.WORDS}', '\"\\1 \\2\"')"
    assert cx.query_texts(rx, TEXTS) == ['"w1 w2"', '"w4 w5"']
    prefix = "regexp_replace(repeat(%s || ' OR ', 5), '^(\\S+) OR (\\S{1,3})\\S* OR .*$', '\"\\1 [\\2*]\"')"
    assert cx.query_texts(prefix, ["w1 OR w2345"]) == ['"w1 [w23*]"']
    assert cx.query_texts("lower(%s)", TEXTS) is None
    p = cx.translate("tin", "custom", "WAVE_WORKLOADS", "SELECT count(*) FROM fn_docs WHERE body ==> lower(%s)", TEXTS)
    assert p.cell.startswith("not run: ") and "lower(%s)" in p.cell


def test_tinql_shapes_are_not_supported_on_pg_search():
    """pg_search reads no TINQL: only a plain OR or AND of words has an exact spelling."""
    for name in ("ql/phrase2/top10", "ql/fuzzy1/count", "tin/slop2/top10", "tin/phrase-prefix/count"):
        refused("pg_search", name, "a TINQL query built in SQL", "pg_search has no TINQL")
    assert plan("pg_search", "an/count-and").sql == "SELECT count(*) FROM fn_docs WHERE body &&& replace(%s, ' OR ', ' ')"
    assert plan("pg_search", "cv/ftop10").sql == (
        "SELECT id FROM cv WHERE body ||| replace(%s, ' OR ', ' ') AND n < 100 ORDER BY pdb.score(id) DESC LIMIT 10")


def test_a_score_over_several_conditions_is_not_supported():
    """Lead's t/030 pins the rows of several `==>` conditions, not their scores: a score over two
    conditions, or over an OR with a non-search condition, has no exact counterpart pinned."""
    for engine in ("tin", "pg_search"):
        for name in ("qs-two-index-or", "qs-two-index-and", "qs-one-index-or", "qs-btree-or"):
            refused(engine, name, "a score over several conditions")
    assert plan("tin", "qs-probe-eq-top10").runs and plan("pg_search", "qs-probe-lt-count").runs
    assert plan("tin", "qs-probe-eq-count").runs  # two conditions, one of them `==>`, no score


def test_pg_search_uses_the_modules_own_counterparts():
    """Where a module names pg_search's counterpart (functions.PG_SEARCH, scale.PG_SEARCH), that
    is the translation, its table placeholders resolved from our statement; else the same rewrite
    names pdb's functions (the functions spec's counterparts)."""
    assert plan("pg_search", "snippet").sql == functions.PG_SEARCH["snippet"].replace("{t}", "fn_docs")
    assert plan("pg_search", "snippets").sql == functions.PG_SEARCH["snippets"].replace("{t}", "fn_docs")
    assert plan("pg_search", "explain_score").sql == (
        "SELECT id, pdb.explain_score(id) FROM fn_docs WHERE body ||| replace(%s, ' OR ', ' ') ORDER BY pdb.score(id) DESC LIMIT 10")
    assert plan("pg_search", "scale-covered-only").sql == scale.PG_SEARCH["scale-covered-only"].replace("{t}", "sc_covered")
    assert plan("pg_search", "scale-join-top10").sql == scale.PG_SEARCH["scale-join-top10"].replace("{p}", "sc_posts").replace("{a}", "sc_authors")
    assert plan("pg_search", "scale-5m-count-4w").sql == scale.PG_SEARCH["scale-5m-count-4w"].replace("{t}", "sc_big")
    assert plan("pg_search", "scale-pb-t1-top10").sql == scale.PG_SEARCH["scale-pb-t1-top10"]
    assert plan("pg_search", "scale-build-4w").sql == scale.PG_SEARCH["scale-build-4w"].replace("{t}", "sc_build")


def test_pg_search_tokenizes_our_input():
    """functions.PG_SEARCH's tokenize reads the query alone; the wave's tokenizes 10 kB built from
    it: the same text on both sides, through pg_search's own tokenizer function."""
    assert plan("pg_search", "tokenize").sql == (
        "SELECT count(*) FROM paradedb.tokenize(paradedb.tokenizer('default'), left(repeat(%s || ' ', 1000), 10000))")


def test_index_options_are_each_engines_own():
    """A query the engine expresses runs even where our index uses an option it lacks (covering
    columns, partition_by): index options are each engine's (decision 22: TIN's defaults and ours)."""
    for name in ("scale-covered-only", "scale-pb-t1-top10", "scale-ts-at10-count", "scale-eight-top10", "scale-p16-pruned-top10"):
        assert plan("tin", name).runs, name
    assert plan("pg_search", "scale-un-t10-count").sql == "SELECT count(*) FROM sc_untenant WHERE body ||| replace(%s, ' OR ', ' ') AND tenant = 0"


def test_build_workloads_carry_their_options():
    """A build's options are the workload: one the engine lacks reads not supported; TIN's defaults
    variant builds at its defaults, the our-options variant with our options TIN shares."""
    assert plan("tin", "scale-build-2w").sql == "SET max_parallel_maintenance_workers = 2;\nCREATE INDEX sc_build_idx ON sc_build USING tin (body)"
    assert plan("tin", "scale-build-2w", "ours").sql == (
        "SET max_parallel_maintenance_workers = 2;\nCREATE INDEX sc_build_idx ON sc_build USING tin (body) WITH (tokenizer = 'whitespace')")
    assert plan("tin", "an/build").sql == "CREATE INDEX an_build_idx ON an_build USING tin (body)"
    assert plan("tin", "an/build", "ours").cell.startswith("same as TIN's defaults: ")
    for engine in ("tin", "pg_search"):
        refused(engine, "an/build-en", "stopwords")
    assert plan("pg_search", "an/build").sql == "CREATE INDEX an_build_idx ON an_build USING bm25 (id, body) WITH (key_field = 'id')"
    covered = "CREATE INDEX x_idx ON x_build USING bitbm25 (body, n) WITH (tokenizer = 'whitespace')"
    assert cx.translate("tin", "x", "BUILD_WORKLOADS", covered, TEXTS).cell.startswith("not supported: TIN indexes one column")


def test_gate_machinery_rows_say_why_they_dont_run():
    for engine in ("tin", "pg_search"):
        for name in ("steady:top10", "steady:count", "size-build"):
            p = plan(engine, name)
            assert not p.runs and p.cell.startswith("not run: "), name


def test_every_row_is_translated_or_says_why():
    """Every row of a full gate (all modules) has an explicit plan on both engines; no translated
    statement keeps a pg_bitbm25 name, and pg_search's keeps no `==>`."""
    assert set(ROWS) == set(NAMES)
    for engine in ("tin", "pg_search"):
        for name, (kind, sql) in ROWS.items():
            for variant in cx.VARIANTS[engine]:
                p = cx.translate(engine, name, kind, sql, TEXTS, variant)
                if p.runs:
                    assert p.sql is None or ("bitbm25" not in p.sql and (engine == "tin" or "==>" not in p.sql)), (engine, name, p)
                else:
                    assert p.cell.startswith(("not supported: ", "not run: ", "same as TIN's defaults: ")), (engine, name, p)


# ---- the engines' indexes ----

DOCS_BB = cx.OurIndex("docs_bb_idx", "docs_bb", (("body", "text", "bitbm25_text_ops"),), {"tokenizer": "whitespace"})
FEAT = cx.OurIndex("feat_bb_idx", "feat_bb", (("body", "text", "bitbm25_text_ops"), ("n", "integer", "bitbm25_int4_ops"),
                                               ("cat", "text", "bitbm25_keyword_ops")), {"tokenizer": "whitespace"})
TWO = cx.OurIndex("two_field_idx", "two_field", (("title", "text", "bitbm25_text_ops"), ("body", "text", "bitbm25_text_ops")), {"tokenizer": "whitespace"})
FN = cx.OurIndex("fn_docs_idx", "fn_docs", (("body", "text", "bitbm25_text_ops"),), {"positions": "true"})


def test_tin_indexes_at_its_defaults_and_at_ours():
    """TIN indexes each searchable text column; its defaults variant sets nothing, the our-options
    variant our options TIN has; our layout options (positions, dead_percent_threshold, ...) are
    ours alone."""
    assert cx.tin_ddl(DOCS_BB, "defaults") == ["CREATE INDEX docs_bb_idx ON docs_bb USING tin (body)"]
    assert cx.tin_ddl(DOCS_BB, "ours") == ["CREATE INDEX docs_bb_idx ON docs_bb USING tin (body) WITH (tokenizer = 'whitespace')"]
    assert cx.tin_ddl(FEAT, "ours") == ["CREATE INDEX feat_bb_idx ON feat_bb USING tin (body) WITH (tokenizer = 'whitespace')"]
    assert cx.tin_ddl(TWO, "defaults") == ["CREATE INDEX two_field_idx_title ON two_field USING tin (title)",
                                           "CREATE INDEX two_field_idx_body ON two_field USING tin (body)"]
    churn = cx.OurIndex("docs_churn_idx", "docs_churn", DOCS_BB.columns, {"tokenizer": "whitespace", "dead_percent_threshold": "0.01"})
    assert cx.tin_ddl(churn, "ours") == ["CREATE INDEX docs_churn_idx ON docs_churn USING tin (body) WITH (tokenizer = 'whitespace')"]
    assert cx.tin_options({"stopwords": "en", "stemmer": "en", "positions": "true"}) == ({"stemmer": "en"}, {"stopwords": "en"})


def test_our_options_variant_runs_only_where_an_option_differs():
    idx = [DOCS_BB, FN, cx.OurIndex("x_idx", "x", DOCS_BB.columns, {"stopwords": "en"})]
    assert cx.options_differ(["docs_bb"], idx) is None
    assert cx.options_differ(["fn_docs"], idx).startswith("same as TIN's defaults: ")
    assert cx.options_differ(["x"], idx) == "not supported: our index on x sets stopwords, which TIN lacks"
    assert cx.tables("SELECT p.id FROM sc_posts p JOIN sc_authors a ON a.id = p.author_id") == ["sc_posts", "sc_authors"]


def test_pg_search_indexes():
    """The term tables as ParadeDB's benchmarker indexes them (the README's method); any other its
    searchable text, keyword and other columns, as gate.py's feat_pdb; a module's own setup first."""
    assert cx.pg_search_ddl(DOCS_BB) == (
        "CREATE INDEX docs_bb_idx ON docs_bb USING bm25 (id, (body::pdb.unicode_words('pnorms=true'))) "
        "WITH (key_field='id', target_segment_count=8, partition_by='ctid')")
    assert cx.pg_search_ddl(FEAT) == (
        "CREATE INDEX feat_bb_idx ON feat_bb USING bm25 (id, (body::pdb.unicode_words('pnorms=true')), n, (cat::pdb.literal)) WITH (key_field = 'id')")
    tenant = cx.OurIndex("sc_tenant_idx", "sc_tenant", DOCS_BB.columns, {})
    assert cx.pg_search_ddl(tenant, cx.setup_overrides([scale])) == scale.PG_SEARCH_SETUP[0]


# ---- Docker and the images: checked before anything runs ----


def docker(images=None, up=True, record=None):
    """A fake `docker`: `info` answers when up; `image inspect` knows `images` ({name: (labels,
    bytes)}); every command is recorded."""
    images = images or {}

    def run(cmd, input=None):
        if record is not None:
            record.append(cmd)
        if cmd[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(cmd, 0 if up else 1, "27.3.1\n" if up else "",
                                               "" if up else "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")
        if cmd[:3] == ["docker", "image", "inspect"]:
            if cmd[-1] in images:
                labels, size = images[cmd[-1]]
                return subprocess.CompletedProcess(cmd, 0, f"{json.dumps(labels)} {size}\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", f"Error: No such image: {cmd[-1]}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return run


SHA = "ed045fb207a0c9"


def test_docker_down_stops_with_the_users_step():
    seen = []
    with pytest.raises(SystemExit) as e:
        cx.check(["pg_search"], "ed045fb", docker(up=False, record=seen))
    msg = str(e.value)
    assert "Docker isn't running" in msg and "starting Docker is the user's" in msg and "Is the docker daemon running?" in msg
    assert seen == [["docker", "info", "--format", "{{.ServerVersion}}"]]

    def absent(cmd, input=None):
        raise FileNotFoundError(cmd[0])

    with pytest.raises(SystemExit, match="Docker isn't running .*docker: not found"):
        cx.check(["tin"], "ed045fb", cx.runner(absent))


def test_missing_images_are_named_with_who_builds_or_pulls_them():
    """Each missing image is named; building it is the user's call, and so is pulling its base,
    asked first with the image's name and size (the local size, or where to read it)."""
    images = {"paradedb/paradedb:0.26.6-pg18": (None, 1_234_000_000)}
    with pytest.raises(SystemExit) as e:
        cx.check(["pg_search", "tin"], "ed045fb", docker(images))
    msg = str(e.value)
    assert "bench-paradedb-bitbm25:ed045fb-0.26.6-pg18 isn't on this machine" in msg
    assert "bench-lead-bitbm25:ed045fb-1.0.6-pg18 isn't on this machine" in msg
    assert msg.count("building it is the user's call") == 2
    assert "docker compose build paradedb" in msg and "docker compose --profile lead build lead" in msg
    assert "paradedb/paradedb:0.26.6-pg18 is local (1.23 GB)" in msg
    assert "planetscale/lead:1.0.6-pg18 isn't local either: pulling it is the user's call, asked first naming the image and its size" in msg
    assert "docker manifest inspect -v planetscale/lead:1.0.6-pg18" in msg


def test_an_image_of_another_commit_stops():
    image = "bench-paradedb-bitbm25:ed045fb-0.26.6-pg18"
    with pytest.raises(SystemExit, match="holds pg_bitbm25 741d794aaaa, not ed045fb"):
        cx.check(["pg_search"], "ed045fb", docker({image: ({"bitbm25.commit": "741d794aaaa"}, 2_000_000_000)}))
    with pytest.raises(SystemExit, match="no bitbm25.commit label"):
        cx.check(["pg_search"], "ed045fb", docker({image: (None, 2_000_000_000)}))
    cx.check(["pg_search"], "ed045fb", docker({image: ({"bitbm25.commit": SHA}, 2_000_000_000)}))  # passes


def test_both_sides_of_a_column_in_one_container_with_the_gates_settings():
    """Ours and the competitor are two databases of one server in one container; the server takes
    wave.SERVER's settings (less the port and listen address the container sets); the pg_search
    and TIN containers differ only in name, volume and image (one at a time, the same resources)."""
    pdb = cx.Container(cx.ENGINES["pg_search"], "ed045fb", docker())
    tin = cx.Container(cx.ENGINES["tin"], "ed045fb", docker())
    assert pdb.dsn("ours") == "postgresql://bench:bench@localhost:5434/ours" and pdb.dsn("theirs") == "postgresql://bench:bench@localhost:5434/theirs"
    cmd = pdb.command()
    image = cmd.index("bench-paradedb-bitbm25:ed045fb-0.26.6-pg18")
    want = ["postgres"] + [x for s in ("shared_buffers=1GB", "fsync=off", "work_mem=64MB", "maintenance_work_mem=1GB",
                                       "max_parallel_maintenance_workers=2") for x in ("-c", s)]
    assert cmd[image + 1:] == want
    assert set(cx.settings()) | {f"port={wave.PORT}", "listen_addresses=localhost"} == set(wave.SERVER.replace("-c ", "").split())
    assert len(cmd) == len(tin.command())
    assert [(a, b) for a, b in zip(cmd, tin.command()) if a != b] == [
        ("bench-wave-pg_search", "bench-wave-tin"), ("bench-wave-pg_search:/var/lib/postgresql", "bench-wave-tin:/var/lib/postgresql"),
        ("bench-paradedb-bitbm25:ed045fb-0.26.6-pg18", "bench-lead-bitbm25:ed045fb-1.0.6-pg18")]


def test_a_container_takes_the_settings_it_is_given():
    """The writes run passes its own server settings; without any, the image's own hold."""
    e = cx.ENGINES["pg_search-0.28.4"]
    given = cx.Container(e, "ed045fb", docker(), settings=["shared_buffers=8GB", "fsync=on"]).command()
    assert given[given.index("bench-paradedb-bitbm25:ed045fb-0.28.4-pg18") + 1:] == ["postgres", "-c", "shared_buffers=8GB", "-c", "fsync=on"]
    assert cx.Container(e, "ed045fb", docker(), settings=[]).command()[-1] == "postgres"


def test_podman_runs_every_command_when_it_is_named(monkeypatch):
    """Podman's `info` has no ServerVersion field (it fails on the template), and its image
    inspect prints the labels and size as Docker's does."""
    monkeypatch.setattr(cx, "DOCKER", "podman")
    seen, image = [], "bench-paradedb-bitbm25:ed045fb-0.28.4-pg18"

    def podman(cmd, input=None):
        seen.append(cmd)
        if cmd[1] == "info" and "ServerVersion" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 125, "", "can't evaluate field ServerVersion in type *define.Info")
        return subprocess.CompletedProcess(cmd, 0, f'{{"bitbm25.commit":"{SHA}"}} 2000000000\n' if cmd[1] == "image" else "", "")

    cx.check(["pg_search-0.28.4"], "ed045fb", podman)
    c = cx.Container(cx.ENGINES["pg_search-0.28.4"], "ed045fb", podman)
    c.up()
    c.down()
    assert {cmd[0] for cmd in seen} == {"podman"} and image in seen[-3]
    with pytest.raises(SystemExit, match="Podman isn't running .*podman: not found"):
        cx.check(["pg_search-0.28.4"], "ed045fb", lambda cmd, input=None: subprocess.CompletedProcess(cmd, 127, "", "podman: not found"))
    with pytest.raises(SystemExit, match="PARADEDB_TAG=0.28.4-pg18 podman compose build paradedb"):
        cx.check(["pg_search-0.28.4"], "ed045fb", lambda cmd, input=None: subprocess.CompletedProcess(cmd, cmd[1] == "image", "", "no such image"))


def test_container_up_and_down_are_fresh_and_clean():
    seen = []
    c = cx.Container(cx.ENGINES["tin"], "ed045fb", docker(record=seen))
    c.up()
    assert seen == [["docker", "rm", "-f", "bench-wave-tin"], ["docker", "volume", "rm", "-f", "bench-wave-tin"], c.command()]
    seen.clear()
    c.down()
    assert seen == [["docker", "rm", "-f", "bench-wave-tin"], ["docker", "volume", "rm", "-f", "bench-wave-tin"]]

    def refuse(cmd, input=None):
        return subprocess.CompletedProcess(cmd, 125, "", "Bind for 127.0.0.1:5434 failed: port is already allocated")

    with pytest.raises(wave.ServerStop, match="port is already allocated"):
        cx.Container(cx.ENGINES["tin"], "ed045fb", refuse).up()


# ---- correctness against the exact reference ----

DOCS = ["w1 w2 w3", "w1 w1 w4", "w2 w5", "w3 w3 w3 w1", "w6", "w1 w2", "w4 w4", "w2 w3 w6"]


def exact():
    from bench.oracle import Oracle

    o, ors = Oracle(DOCS), [{"kind": "or", "terms": ["w1", "w3"]}, {"kind": "or", "terms": ["w2", "w6"]}]
    for q in ors:
        q["top"], q["acceptable"], q["count"] = o.answer(q["terms"], "or", 10)
    return cx.Exact(DOCS, ors), ors


def test_references_where_the_harness_has_them():
    ex, ors = exact()
    top = ex.check("top10")
    assert top(0, [(i, "snippet") for i in ors[0]["top"]]) == 1.0 and top(0, [(4, "x")]) == 0.0
    assert ex.check("count")(1, [(ors[1]["count"],)]) == 1.0 and ex.check("count")(1, [(0,)]) == 0.0
    assert ex.check("count-and")(0, [(2,)]) == 1.0  # w1 and w3: rows 0 and 3
    assert ex.check("sort-col")(0, [(i,) for i in (0, 1, 3, 5, 7)]) == 1.0 and ex.check("sort-col")(0, [(1,), (0,)]) == 0.0
    assert ex.check("agg-group")(1, [(f"c{i}",) for i in (0, 2, 4, 5, 7)]) == 1.0
    assert ex.check("agg-group")(1, [("c0",)]) == 0.0
    f = ex.check("filtered-top10", lambda i: i % 2 == 1)  # odd rows only: 1, 3, 5, 7 hold w1 or w3
    assert f(0, [(3,), (1,), (5,), (7,)]) == 1.0 and f(0, [(0,)]) == 0.0
    assert ex.check("titles-top10")(0, [(i,) for i in ors[0]["top"]]) == 1.0  # every title is its whole doc here


def test_each_row_names_its_reference_or_why_it_has_none():
    def ref(name):
        return cx.reference(name, *ROWS[name])

    assert ref("snippet")[:2] == ("top10", None) and ref("cold:restart")[0] == "top10" and ref("clean:count:and:c1:prep")[0] == "term"
    kind, pred, why = ref("filter-top10")
    assert kind == "filtered-top10" and pred(150) and not pred(1099) and pred(1100)
    for name in ("k1", "ql/phrase2/top10", "scale-plan-top10", "scale-build-1w", "cv/ftop10"):
        kind, pred, why = ref(name)
        assert kind is None and why.startswith("no exact reference in the harness"), name
    assert "a build" in ref("an/build")[2] and "a plan" in ref("scale-plan-count")[2]


def test_cells():
    ours = [gate.Run("x", 200.0, 5.0, 1.0), gate.Run("x", 220.0, 5.0, 1.0)]
    theirs = [gate.Run("x", 100.0, 10.0, 0.9), gate.Run("x", 100.0, 10.0, 0.9)]
    c = cx.cell(ours, theirs, "")
    assert c.startswith("2.100 [") and "ours/theirs qps (210 / 100)" in c and "p99 0.500" in c and c.endswith("correct ours 1.000, theirs 0.900")
    assert cx.cell(ours, theirs, "no exact reference in the harness (a plan)").endswith("correct: no exact reference in the harness (a plan)")
    b = cx.cell([gate.Run("b", 1 / 2.0, 2000.0)], [gate.Run("b", 1 / 4.0, 4000.0)], "no exact reference in the harness (a build)", build=True)
    assert b.startswith("2.000 [2.000, 2.000] ours/theirs build speed (2.0 s / 4.0 s)")


# ---- the report ----


def test_fill_report_keeps_the_native_columns(tmp_path):
    """The competitor columns go into the native run's report, its own cells untouched; a report of
    the older layout (one pg_search column) gains the TIN columns; cells already filled stay."""
    ok = gate.Verdict("pass", 1.001, (0.98, 1.02), 1.0, (0.99, 1.01))
    path = tmp_path / "wave-4.md"
    facts = {"dataset": "synthetic-500000", "commits": {"prev": "aaa", "head": "ed045fb"}, "pairs": 5}
    wave.report(4, {"clean:top10:or:c1:prep": {"prev": ok}, "snippet": {"prev": wave.row("reported (x | y)")}}, facts, path)
    before = [line for line in path.read_text().splitlines() if line.startswith("| ")]
    assert before[0].endswith("| pg_search | TIN (TIN's defaults) | TIN (our options) |")
    cx.fill_report(path, 4, {"pg_search": {"clean:top10:or:c1:prep": "1.500 [1.4, 1.6]", "snippet": "not supported: a | b"}},
                   {"pg_search": "one container"}, facts)
    lines = path.read_text().splitlines()
    rows = [line for line in lines if line.startswith("| ")]
    assert rows[0] == before[0]
    assert rows[1] == before[1].replace("| not run | not run | not run |", "| 1.500 [1.4, 1.6] | not run | not run |")
    assert rows[2] == before[2].replace("| not run | not run | not run |", "| not supported: a \\| b | not run | not run |")
    assert "reported (x \\| y)" in rows[2] and "competitor pg_search: one container" in lines and "pairs: 5" in lines
    cx.fill_report(path, 4, {"TIN (TIN's defaults)": {"snippet": "not supported: c"}}, {"pg_search": "again", "tin": "two"}, facts)
    lines = path.read_text().splitlines()
    assert [line for line in lines if line.startswith("| ")][2].endswith("| not supported: a \\| b | not supported: c | not run |")
    assert "competitor pg_search: again" in lines and "competitor pg_search: one container" not in lines and "competitor tin: two" in lines
    old = tmp_path / "wave-3.md"
    old.write_text("# Wave 3 gate\n\n| workload | prev ratio | pg_search |\n|---|---|---|\n| sparse | 1.000 | not run |\n\npairs: 5\n")
    cx.fill_report(old, 3, {"TIN (our options)": {"sparse": "2.0", "agg-group": "3.0"}}, {"tin": "x"}, facts)
    assert [line for line in old.read_text().splitlines() if line.startswith("|")] == [
        "| workload | prev ratio | pg_search | TIN (TIN's defaults) | TIN (our options) |", "|---|---|---|---|---|",
        "| sparse | 1.000 | not run | not run | 2.0 |",
        "| agg-group | not run | not run | not run | 3.0 |"]  # a row the native run didn't have: added, never dropped


def test_fill_report_without_a_native_report(tmp_path):
    path = tmp_path / "wave-9.md"
    facts = {"dataset": "synthetic-10000", "commits": {"head": "ed045fb"}}
    cx.fill_report(path, 9, {"pg_search": {"sparse": "1.2"}}, {"pg_search": "x"}, facts, names=["sparse", "agg-group"])
    assert [line for line in path.read_text().splitlines() if line.startswith("| ")] == [
        "| workload | pg_search | TIN (TIN's defaults) | TIN (our options) |",
        "| sparse | 1.2 | not run | not run |", "| agg-group | not run | not run | not run |"]
