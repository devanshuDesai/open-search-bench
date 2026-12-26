#!/bin/bash
# Sets up the vector benchmark on a fresh Linux machine (Ubuntu/Debian): a release build of
# Postgres 18.7 on loopback port 28900, the engines at the commits measured on the laptop,
# pg_calipers and the calipers kernel's lab from their repositories, the Python environment, the Cohere datasets, and their tables.
#
#   lab/vec/cloud/setup.sh [step ...]      (from the repository root; no step = all of them, in order)
#
# Steps: deps postgres rust extensions calipers python data load. Each can be rerun alone.
# Everything built goes under $VECBENCH (default ~/vecbench); the datasets under data/vec/ here.
# Needs about 25 GB of disk for Cohere 1M (download, prepared files, table and indexes) and
# 16 GB of memory or more (the HNSW build on 1M rows takes about 4 GB at once).
set -euo pipefail
cd "$(dirname "$0")/../../.."
REPO=$PWD
VECBENCH=${VECBENCH:-$HOME/vecbench}
PG=$VECBENCH/pg-bench            # lab/vec/pg.sh reads this as VECBENCH_PG
PGV=18.7
RUST=1.100.1                     # the Rust toolchain the measured builds used
PG_CONFIG=$PG/$PGV/bin/pg_config
export CARGO_HOME=${CARGO_HOME:-$VECBENCH/cargo} RUSTUP_HOME=${RUSTUP_HOME:-$VECBENCH/rustup}
export PATH=$CARGO_HOME/bin:$PG/$PGV/bin:$PATH
JOBS=${JOBS:-$(nproc)}
SUDO=$([ "$(id -u)" = 0 ] && echo "" || echo sudo)
mkdir -p "$VECBENCH/src"

# The engines as measured (REPORT.md): repository and full commit (a fetch by name needs all 40 digits).
PGVECTOR="https://github.com/pgvector/pgvector.git 26b1afd09e6c571820b7538451f5e21477bf700a"              # 0.8.7
VCHORD="https://github.com/tensorchord/VectorChord.git 0768657e5738ac8d33a0c4b01117281d8a3ac76a"
PRISM="https://github.com/timescale/pg_vectorsearch.git b7cef3d4dc05589eb3ace40722e1c5ea23521689"        # pg_vectorsearch 0.3.0-dev
SCALE="https://github.com/timescale/pgvectorscale.git 3ae6fccff8fe451f55825752e46a60b42dfdfa0d"          # 0.9.2-dev
# calipers and its Postgres extension, in their own repositories: the first commits with these names, which this lab's scripts use
# (the numbers of REPORT.md are of the commits it names, when they were proven and pg_proven)
CALIPERS="https://github.com/devanshuDesai/calipers.git b60eb584f63af8e8e2d7650cdfe496cc1b3d40ac"
PG_CALIPERS="https://github.com/devanshuDesai/pg_calipers.git 466fb588da1224fd82337be62a7ca194002c5d84"

# set -e does not stop at a failed command inside "a && b" or "a || b" unless it is the last one:
# so each step that must not fail stands on its own line.
checkout() {  # checkout <repo url> <commit> <dir>: just that commit, shallow
  if [ ! -d "$3/.git" ]; then
    git init -q "$3"
    git -C "$3" remote add origin "$1"
  fi
  git -C "$3" fetch -q --depth 1 origin "$2"
  git -C "$3" checkout -q FETCH_HEAD
}

deps() {
  $SUDO apt-get update -q
  $SUDO apt-get install -y -q build-essential git curl ca-certificates pkg-config bison flex \
    libreadline-dev zlib1g-dev libicu-dev libssl-dev libxml2-dev clang libclang-dev \
    meson ninja-build python3 python3-venv
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh || pip install --user uv
}

postgres() {
  # each part is checked on its own, so a rerun finishes what an earlier run left undone
  if [ ! -x "$PG_CONFIG" ]; then
    cd "$VECBENCH/src"
    # the release tarball; where ftp.postgresql.org is not reachable, the same release from GitHub's mirror
    if [ ! -f postgresql-$PGV/configure ]; then
      rm -rf postgresql-$PGV
      if ! curl -fsSL https://ftp.postgresql.org/pub/source/v$PGV/postgresql-$PGV.tar.bz2 | tar xj; then
        rm -rf postgresql-$PGV
        checkout https://github.com/postgres/postgres.git REL_${PGV/./_} postgresql-$PGV
      fi
    fi
    cd postgresql-$PGV
    # a release build: no assertions, no debug allocation
    ./configure -q --prefix="$PG/$PGV" --with-icu CFLAGS="-O2"
    make -s -j"$JOBS" world-bin
    make -s install-world-bin
    cd "$REPO"
  fi
  VECBENCH_PG=$PG lab/vec/pg.sh init
  # VectorChord must be preloaded
  conf=$PG/data-18/postgresql.conf
  grep -q "^shared_preload_libraries = 'vchord'" "$conf" || echo "shared_preload_libraries = 'vchord'" >> "$conf"
}

rust() {
  # rustup-init straight from static.rust-lang.org (sh.rustup.rs serves the same installer)
  if ! command -v rustup >/dev/null; then
    tmp=$(mktemp -d)
    curl -sSf -o "$tmp/rustup-init" https://static.rust-lang.org/rustup/dist/$(uname -m)-unknown-linux-gnu/rustup-init
    chmod +x "$tmp/rustup-init"
    "$tmp/rustup-init" -y --no-modify-path --default-toolchain $RUST
    rm -rf "$tmp"
  fi
  # the toolchain the results were built with (an older one is too old for cargo-pgrx 0.20.1)
  rustup toolchain install --no-self-update $RUST
  rustup default $RUST
  # pg_calipers builds with cargo-pgrx 0.20.1; pgvectorscale with 0.16.1, kept apart with its own home
  [ "$(cargo pgrx --version 2>/dev/null)" = "cargo-pgrx 0.20.1" ] || cargo install -q --locked cargo-pgrx --version 0.20.1
  PGRX_HOME=$VECBENCH/pgrx cargo pgrx init --pg18 "$PG_CONFIG"
  [ -x "$VECBENCH/pgrx-0.16/bin/cargo-pgrx" ] || cargo install -q --locked cargo-pgrx --version 0.16.1 --root "$VECBENCH/pgrx-0.16"
  PGRX_HOME=$VECBENCH/pgrx-0.16/home "$VECBENCH/pgrx-0.16/bin/cargo-pgrx" pgrx init --pg18 "$PG_CONFIG"
}

extensions() {
  cd "$VECBENCH/src"
  checkout $PGVECTOR pgvector
  make -s -C pgvector PG_CONFIG="$PG_CONFIG" -j"$JOBS"
  make -s -C pgvector PG_CONFIG="$PG_CONFIG" install
  checkout $VCHORD VectorChord
  (cd VectorChord; PG_CONFIG="$PG_CONFIG" make build; PG_CONFIG="$PG_CONFIG" make install)
  checkout $PRISM pg_vectorsearch
  (cd pg_vectorsearch; PATH=$PG/$PGV/bin:$PATH meson setup --wipe builddir --buildtype=release -Dnative=true; meson install -C builddir)
  checkout $SCALE pgvectorscale
  (cd pgvectorscale/pgvectorscale; PGRX_HOME=$VECBENCH/pgrx-0.16/home RUSTFLAGS="-C target-cpu=native" \
    "$VECBENCH/pgrx-0.16/bin/cargo-pgrx" pgrx install --release --pg-config "$PG_CONFIG")
  cd "$REPO"
}

calipers() {
  cd "$VECBENCH/src"
  checkout $PG_CALIPERS pg_calipers
  (cd pg_calipers; PGRX_HOME=$VECBENCH/pgrx cargo pgrx install --release --pg-config "$PG_CONFIG")
  checkout $CALIPERS calipers
  (cd calipers; cargo test --release -q)
  (cd calipers/lab
    cargo build --release -q --bin caliperslab
    cp target/release/caliperslab "$VECBENCH/caliperslab-plain"
    cargo build --release -q --features pages --bin caliperslab
    cp target/release/caliperslab "$VECBENCH/caliperslab-pages")
  cd "$REPO"
}

python() {
  [ -d .venv ] || uv venv -q --python 3.12 .venv
  uv pip install -q --python .venv/bin/python numpy==2.5.5 "psycopg[binary]==3.3.9" pgvector==0.5.1 pyarrow==26.0.1
}

data() {
  # VectorDBBench's Cohere 1M (768 d, cosine): about 3.2 GB to download, plus test and ground truth
  raw=data/vec/raw/cohere_medium_1m
  mkdir -p $raw
  for f in shuffle_train.parquet test.parquet neighbors.parquet; do
    sh lab/vec/fetch.sh https://assets.zilliz.com/benchmark/cohere_medium_1m/$f $raw/$f 8
  done
  [ -f data/vec/cohere-1m/meta.json ] || .venv/bin/python -I lab/vec/prepare.py cohere_medium_1m --out cohere-1m
  [ -f data/vec/cohere-100k/meta.json ] || .venv/bin/python -I lab/vec/prepare.py cohere_medium_1m --n 100000 --out cohere-100k
}

load() {
  VECBENCH_PG=$PG lab/vec/pg.sh status || VECBENCH_PG=$PG lab/vec/pg.sh start
  VECBENCH_PG=$PG lab/vec/pg.sh psql -q -c "CREATE EXTENSION IF NOT EXISTS vector" -c "CREATE EXTENSION IF NOT EXISTS vchord CASCADE" \
    -c "CREATE EXTENSION IF NOT EXISTS pg_vectorsearch" -c "CREATE EXTENSION IF NOT EXISTS vectorscale" \
    -c "CREATE EXTENSION IF NOT EXISTS pg_calipers" -c "CREATE EXTENSION IF NOT EXISTS pg_buffercache"
  for ds in cohere-100k cohere-1m; do .venv/bin/python -I lab/vec/pgbench.py load $ds; done
  VECBENCH_PG=$PG lab/vec/pg.sh stop  # keep the server down when nothing is measured
}

steps=("$@")
[ ${#steps[@]} -gt 0 ] || steps=(deps postgres rust extensions calipers python data load)
for s in "${steps[@]}"; do echo "== $s"; $s; done
