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
| `rust` | rustup, cargo-pgrx 0.20.1 (pg_proven) and 0.16.1 (pgvectorscale, installed apart) |
| `extensions` | pgvector 0.8.7, VectorChord, pg_vectorsearch (PRISM) and pgvectorscale, each at the commit measured |
| `proven` | [pg_proven](https://github.com/devanshuDesai/pg_proven) and [proven](https://github.com/devanshuDesai/proven) at pinned commits: the extension installed, the kernel's tests, and its lab harness `provenlab` as `~/vecbench/provenlab-plain` and, with the `pages` feature, `~/vecbench/provenlab-pages` |
| `python` | `.venv` with numpy, psycopg, pgvector and pyarrow at the versions used |
| `data` | VectorDBBench's Cohere 1M from `assets.zilliz.com` (about 3.2 GB), prepared into `data/vec/cohere-1m` and `data/vec/cohere-100k` |
| `load` | starts Postgres, creates the extensions, loads both tables |

`VECBENCH` moves the install (default `~/vecbench`); `JOBS` sets the build's parallelism. After
setup, start and stop the server with `VECBENCH_PG=~/vecbench/pg-bench lab/vec/pg.sh start|stop|psql`.
Not built on Linux before: if a step fails, the engines' own READMEs have their build steps.

The indexes are built the first time a benchmark asks for one (`lab/vec/pgbench.py run cohere-1m
<engine>`). On 1M rows: proven about 1.5 minutes, HNSW about 10 minutes with 4 GB of memory at
once, VectorChord about 2 minutes, pgvectorscale about 24 minutes (it is built serially: its
parallel build gave a worse graph).

## Where it stopped: the page-count model

The question: if the indexes do not fit in memory, does proven keep its lead? Instead of
downloading a 10M dataset, count the 8 KiB pages each query reads, then model a cache of a given
size over those page sets. Three parts, one done:

1. **proven's index pages** (done on the laptop, rerun here in two minutes). Its index is a mapped
   file, not a Postgres relation, so the kernel counts them (`provenlab` built with `--features
   pages`, from the proven repository):

   ```bash
   mkdir -p lab/vec/scratch/pages
   ~/vecbench/provenlab-pages data/vec/cohere-1m --cosine --probes 64,128,256,512,1024 \
     --tail 0.5 --nq 500 --passes 1 --pages lab/vec/scratch/pages/proven-1m.txt
   ```

   Laptop result, pages a query: 613 at 64 lists (recall 0.907), 780 at 128 (0.945), 1,023 at
   256 (0.969), 1,377 at 512 (0.986), 1,890 at 1,024 (0.994). About 275 of each are the list
   centres, which every query reads.

2. **Every other engine's pages, and every engine's table and TOAST pages** (not done: the laptop's
   swap kept stopping it). `lab/vec/pages.py` empties Postgres's buffers before each query
   (`pg_buffercache_evict_all`), runs it, and lists the pages it brought in, by relation:

   ```bash
   VECBENCH_PG=~/vecbench/pg-bench lab/vec/pg.sh start
   .venv/bin/python -I lab/vec/pages.py cohere-1m lab/vec/scratch/pages/pg-1m.txt proven hnsw vchordrq prism diskann --nq 300
   ```

   A 20-query trial on Cohere 100k worked: HNSW read about 1,000 index pages a query at
   ef_search 40 (recall 0.98); pgvectorscale 2,300 to 7,000 plus 30 to 300 table pages for its
   rescoring; for proven Postgres sees its metapage and about 40 table and TOAST pages.

3. **The cache model** (not written: `lab/vec/pagemodel.py`). From the page sets: for a cache of
   C bytes holding the pages the first half of the queries used most, the pages each query of the
   second half misses, per engine and setting, compared at equal recall. Then latency: today every
   engine reads synchronously (Postgres's ReadBuffer; proven's page faults), so a miss costs a
   full read; a proven that asked for all its lists at once would pay about one round trip a
   query. Report misses for C at, say, 0.25, 0.5, 1 and 2 GB, with the table's pages counted in
   the same cache.

Then, if proven keeps its lead in the model, confirm it with a real cap (Postgres in a container
with a memory limit, which on Linux counts the page cache), and only after that a 10M dataset.

## What is different on this machine

- **x86.** proven's hand-written kernels are NEON (Arm). On x86-64 its sketches use pshufb but its
  int8 levels run plain loops, and nothing has been timed there: its query times will be worse
  than the laptop's. Page counts do not depend on the processor; timings do. An Arm machine
  (Graviton) is the fair comparison with the report's numbers.
- **`lab/vec/job.py`** reads memory through macOS's libproc and will not run here; the guards it
  and the laptop's scratch scripts enforced were for that laptop.
- **CPU counters.** `provenlab` reports instructions and cycles on macOS only (0 elsewhere).
