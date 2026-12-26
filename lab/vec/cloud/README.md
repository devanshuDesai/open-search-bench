# Running the vector benchmark on another machine

The work so far ran on one Apple M4 laptop (16 GB) that other work kept pushing into swap. This
is how to set it up on a Linux machine and pick up where it stopped: the **page-count model** of
how each engine would do with its index on disk. See `research/vec/REPORT.md` for everything
measured so far, and `research/vec/results/JOURNAL.md` (P25 and on) for the latest work.

## Setup

From the repository root, on Ubuntu or Debian with 16 GB of memory or more and about 25 GB free:

```bash
lab/vec/cloud/setup.sh
```

It runs these steps in order; any one can be rerun alone (`lab/vec/cloud/setup.sh extensions`):

| step | what it does |
|---|---|
| `deps` | apt packages (compilers, clang for bindgen, meson), and `uv` |
| `postgres` | Postgres 18.7 from source, a release build, under `~/vecbench/pg-bench/18.7`; a data directory on loopback port 28900, user `bench` (`lab/vec/pg.sh init`), with VectorChord preloaded |
| `rust` | rustup with Rust 1.100.1 (the toolchain the measured builds used), cargo-pgrx 0.20.1 (pg_calipers) and 0.16.1 (pgvectorscale, installed apart) |
| `extensions` | pgvector 0.8.7, VectorChord, pg_vectorsearch (PRISM) and pgvectorscale, each at the commit measured |
| `calipers` | [pg_calipers](https://github.com/devanshuDesai/pg_calipers) and [calipers](https://github.com/devanshuDesai/calipers) at pinned commits: the extension installed, the kernel's tests, and its lab harness `caliperslab` as `~/vecbench/caliperslab-plain` and, with the `pages` feature, `~/vecbench/caliperslab-pages` |
| `python` | `.venv` with numpy, psycopg, pgvector and pyarrow at the versions used |
| `data` | VectorDBBench's Cohere 1M from `assets.zilliz.com` (about 3.2 GB), prepared into `data/vec/cohere-1m` and `data/vec/cohere-100k` |
| `load` | starts Postgres if it is not running, creates the extensions, loads both tables, stops Postgres |

`VECBENCH` moves the install (default `~/vecbench`); `JOBS` sets the build's parallelism. After
setup, start and stop the server with `VECBENCH_PG=~/vecbench/pg-bench lab/vec/pg.sh start|stop|status|psql`.
Every step passed on Ubuntu 24.04, x86-64, 4 cores and 15 GB (2026-12-02), after the fixes in
JOURNAL P27. The network must reach github.com, static.rust-lang.org, the package registries and
assets.zilliz.com. Run as root, `pg.sh` runs the server as a system user `vecbench` (it makes
the user, and lets it reach the install, only for `init`, `start`, `stop` and `status`). The
server listens only on localhost, and clients on the machine connect as `bench` without a
password (initdb's default): do not use the cluster for anything but benchmark data.

The indexes are built the first time a benchmark asks for one (`lab/vec/pgbench.py run cohere-1m
<engine>`). On 1M rows: calipers about 1.5 minutes, HNSW about 10 minutes with 4 GB of memory at
once, VectorChord about 2 minutes, pgvectorscale about 24 minutes (49 on the 4-core cloud machine; it is built
serially: its parallel build gave a worse graph).

## The page-count model (2026-12-03; revised after a review, JOURNAL P28)

The question: if the indexes do not fit in memory, does calipers keep its lead? Instead of a 10M
dataset, count the 8 KiB pages each query reads on 1M rows, then model a cache of a given size over
them. Results: `research/vec/REPORT.md` ("If the index does not fit in memory") and JOURNAL P26 to P28.
To run it again (about 3 hours on 4 cores, most of it building HNSW and pgvectorscale; the recall
run about 30 minutes):

```bash
mkdir -p lab/vec/scratch/pages
# calipers's own pages, from the kernel
~/vecbench/caliperslab-pages data/vec/cohere-1m --cosine --probes 64,128,256,512,1024 \
  --tail 0.5 --nq 1000 --passes 1 --pages lab/vec/scratch/pages/calipers-1m.txt
# every engine's pages in Postgres (it builds missing indexes first)
VECBENCH_PG=~/vecbench/pg-bench lab/vec/pg.sh start
.venv/bin/python -I lab/vec/pages.py cohere-1m lab/vec/scratch/pages/pg-1m.txt calipers hnsw vchordrq prism diskann --nq 1000
.venv/bin/python -I lab/vec/pages.py cohere-1m lab/vec/scratch/pages/pg-1m.txt vchordrq --nq 1000 --only probes=320,epsilon=1.9
# recall on the half the model counts (the page runs above log it too; this is only for older runs)
.venv/bin/python -I lab/vec/pages.py cohere-1m - calipers hnsw vchordrq prism diskann --nq 1000 --recall-only
VECBENCH_PG=~/vecbench/pg-bench lab/vec/pg.sh stop
# the model; --sizes takes lines `engine kind pages` (kinds: i index, p calipers's segment,
# h table, t TOAST, x TOAST index), from pg_relation_size and the segment's last page
.venv/bin/python -I lab/vec/pagemodel.py lab/vec/scratch/pages/pg-1m.txt lab/vec/scratch/pages/calipers-1m.txt \
  --sizes lab/vec/scratch/pages/sizes-1m.txt --md research/vec/results/pagemodel/cohere-1m.md
# the same with the halves swapped (train on the second, count the first)
.venv/bin/python -I lab/vec/pagemodel.py lab/vec/scratch/pages/pg-1m.txt lab/vec/scratch/pages/calipers-1m.txt \
  --sizes lab/vec/scratch/pages/sizes-1m.txt --swap --md research/vec/results/pagemodel/cohere-1m-swap.md
```

Run one model at a time: it needs about 3 GB of memory and about 14 minutes on 4 cores. Next: check the model under a real cap
(Postgres in a cgroup with a memory limit, which on Linux counts the page cache), then a 10M
dataset.

## What is different on this machine

- **x86.** calipers's hand-written kernels are NEON (Arm). On x86-64 its sketches use pshufb but its
  int8 levels run plain loops, and nothing has been timed there: its query times will be worse
  than the laptop's. Page counts do not depend on the processor; timings do. An Arm machine
  (Graviton) is the fair comparison with the report's numbers.
- **`lab/vec/job.py`** reads memory through macOS's libproc and will not run here; the guards it
  and the laptop's scratch scripts enforced were for that laptop.
- **CPU counters.** `caliperslab` reports instructions and cycles on macOS only (0 elsewhere).
