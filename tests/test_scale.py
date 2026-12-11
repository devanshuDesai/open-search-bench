"""bench.scale's Part C workloads (bitbm25 execution-and-scale plan, Task C8): names, files and
counterparts, without a server."""

import re

from bench import scale


def test_part_c_reported_pairs_name_files():
    files = scale.reported()
    for a, b in scale.PART_C_PAIRS:
        assert a in files and b in files, (a, b)
        assert len(files[a]) == len(files[b]) == len(files["covered-only"])


def test_part_c_statements():
    files = scale.reported()
    assert "AND tenant = 7 ORDER BY" in files["pc-pb-t1-top10"][0] and "FROM pc_tenant " in files["pc-pb-t1-top10"][0]
    assert "FROM pc_untenant " in files["pc-un-t10-count"][0] and "AND tenant = 0;" in files["pc-un-t10-count"][0]
    lo, hi = re.findall(r"interval '(\d+) minutes'", files["pc-ts-u10-top10"][0])
    assert (int(hi) - int(lo)) * 10 == scale.SPAN and " u >= " in files["pc-ts-u10-top10"][0]
    assert files["pc-p16-pruned-top10"][0].endswith("AND b = 3 ORDER BY bitbm25.score(ctid) DESC LIMIT 10;")
    assert files["pc16g-p16-top10"] == files["pc-p16-top10"]


def test_global_files_set_the_mode_once(tmp_path):
    scale.det_sql(str(tmp_path))
    for name in ("pc16g-p16-top10", "pc16g-p16-pruned-top10"):
        for f in (f"{name}.sql", f"{name}.open.sql", f"plan-{name}.sql", f"{name}-on.sql"):
            text = (tmp_path / f).read_text()
            assert text.count("SET bitbm25.partition_statistics = global;") == 1, f
            assert text.index("SET bitbm25.partition_statistics") < text.index("SELECT"), f
    assert "partition_statistics" not in (tmp_path / "pc-p16-top10.sql").read_text()


def test_wave_and_pg_search_counterparts():
    names = dict(scale.WAVE_WORKLOADS)
    assert names["scale-p16g-pruned-top10"].startswith(scale.GLOBAL) and "FROM sc_p16 " in names["scale-p16g-pruned-top10"]
    assert names["scale-pb-t1-top10"].count("%s") == 1
    for name, sql in scale.PG_SEARCH.items():
        if name.startswith(("scale-pb-", "scale-ts-", "scale-p16")):
            assert "==>" not in sql and "bitbm25" not in sql and "@@@ %s" in sql, name
            assert sql.replace("@@@", "==>").replace("pdb.score(id)", "bitbm25.score(ctid)") == names[name], name


def test_wave_planning_workloads():
    """Lead decision 20: D6 times planning-heavy work with the PARALLEL SAFE markers on, at the
    server's default max_parallel_workers_per_gather (R36): EXPLAIN (plans, never runs) of the
    clean top 10, of the count and of the foreign-key join, each the query's `%s`."""
    names = dict(scale.WAVE_WORKLOADS)
    assert names["scale-plan-top10"] == "EXPLAIN (COSTS OFF) SELECT id FROM docs_bb WHERE body ==> %s " + scale.TOP
    assert names["scale-plan-count"] == "EXPLAIN (COSTS OFF) SELECT count(*) FROM docs_bb WHERE body ==> %s"
    assert names["scale-plan-join"] == "EXPLAIN (COSTS OFF) " + names["scale-join-top10"]
    assert not any(names[n].startswith("SET ") for n in ("scale-plan-top10", "scale-plan-count", "scale-plan-join"))
