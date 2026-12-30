# gate-wp scripts (tracked copy)

The live copies run from `exp/gate-wp/` on the external drive. The write-path plan names a top-level `gate-wp` folder, but the teardown guard refuses new top-level gate folders, so they live under `exp/`.

This folder is a tracked copy so the work survives a lost machine. The write-path controller refreshes it whenever the live scripts change.

## The per-task release check (write-path Task 10, Step 4)

`pertask.sh <campaign> <group>` times one group of paths on release builds, HEAD against the baseline side (`t9`, Task 10's base commit installed by `setup.sh install t9 92be82e`, for merge-off paths; `base`, W0, for merge-on ones), each pair one `writepath.sh` call per side on a fresh data directory in R28's order, each path at its own tuple (`bench.pertask.TUPLE`; a record of another tuple is refused), an A/A set first, then (for the fragmented and recycling cases, whose path is the free list: `bench.releasepaths.TWINS`) the same case and schedule once on HEAD's measure build, the measure twin, without which the path is missing, and whose free runs must agree with index_info's (HEAD's release records read them from index_info's `metapage.free_runs`, fix 1, and a head build without that key is refused), and judges the records with `python -m bench.pertask judge`. `rr_on_empty`'s writers' flushing statements need each writer's own publication waits, which HEAD's release records read from `backend_merges` publication_waits (the extension's Task 10 fix 4; a HEAD build without the column makes the record invalid), so that path has no twin. `bench/pertask.py`'s `PATHS` is the list of what Step 4 covers; `--core` judges the seven merge-off paths that must run during Task 10. Exit 0 pass, 1 any fail, cost, invalid, refused or missing path, 10 needs n2.

`WRITEPATH_DRY=1 sh writepath.sh ...` prints the arguments and the install it would use, without starting anything.

## Spotlight

The drive is indexed by Spotlight, whose importers took up to 290% CPU on each run's fresh cluster and records while later runs were timed (write-path Task 10 U9). A folder named `*.noindex` is never indexed, so `writepath.sh` puts each run's cluster in `data-writepath-<name>.noindex` and every script writes its records and logs to `logs.noindex`. On the live machine `logs` is a link to `logs.noindex`, so older paths still resolve.
