#!/bin/bash
# Sets up the per-wave gate (bench/wave.py) on a dedicated Linux host (Ubuntu/Debian; the spec asks
# for x86-64, 8 cores, 32 GB, local NVMe): release builds of Postgres 17 and 18, pg_search at the
# version the published comparisons measured, the Python environment, the corpora, and a copy of
# the Postgres 18 install per gate side with that side's pg_bitbm25. Modeled on lab/vec/cloud/setup.sh.
# Written, not run (execution-and-scale plan R4): no such host exists yet.
#
#   SIDES="pre=741d794 prev=<commit> head=<commit>" bench/cloud/setup.sh [step ...]
#
# Steps: deps postgres rust pg_search python data sides. Each can be rerun alone. Everything built
# goes under $WAVEBENCH (default ~/wavebench); the corpora under data/ here. Then, from here:
#   VECBENCH_PG=$WAVEBENCH/pg-bench uv run python -m bench.wave <n> --dataset synthetic-500000 \
#     --side pre=$WAVEBENCH/sides/pg-<commit>:$WAVEBENCH/sides/data-pre:<commit> --side prev=... --side head=...
# (bench.wave's machine checks read macOS's sysctl: a Linux run needs PSI there first.)
set -euo pipefail
cd "$(dirname "$0")/../.."
REPO=$PWD
WAVEBENCH=${WAVEBENCH:-$HOME/wavebench}
PG=$WAVEBENCH/pg-bench            # bench/wave.py and lab/vec/pg.sh read this as VECBENCH_PG
PG17=17.12 PG18=18.7              # the laptop's release builds
PGRX=0.20.1                       # pg_bitbm25's
PG_SEARCH="https://github.com/paradedb/paradedb.git v0.26.6"   # the pg_search the comparisons ran
BITBM25=https://github.com/devanshuDesai/bitbm25.git
export CARGO_HOME=${CARGO_HOME:-$WAVEBENCH/cargo} RUSTUP_HOME=${RUSTUP_HOME:-$WAVEBENCH/rustup}
export PATH=$CARGO_HOME/bin:$PATH VECBENCH_PG=$PG
JOBS=${JOBS:-$(nproc)}
SUDO=$([ "$(id -u)" = 0 ] && echo "" || echo sudo)
mkdir -p "$WAVEBENCH/src" "$WAVEBENCH/sides"

checkout() {  # checkout <repo url> <ref> <dir>: just that ref, shallow
  [ -d "$3/.git" ] || { git init -q "$3" && git -C "$3" remote add origin "$1"; }
  git -C "$3" fetch -q --depth 1 origin "$2" && git -C "$3" checkout -q FETCH_HEAD
}

deps() {
  $SUDO apt-get update -q
  $SUDO apt-get install -y -q build-essential git curl ca-certificates pkg-config bison flex \
    libreadline-dev zlib1g-dev libicu-dev libssl-dev libxml2-dev clang libclang-dev python3 python3-venv
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
}

postgres() {  # release builds: no assertions, no debug allocation
  for v in $PG17 $PG18; do
    [ -x "$PG/$v/bin/pg_config" ] && continue
    cd "$WAVEBENCH/src"
    [ -d postgresql-$v ] || curl -fsSL https://ftp.postgresql.org/pub/source/v$v/postgresql-$v.tar.bz2 | tar xj
    cd postgresql-$v
    ./configure -q --prefix="$PG/$v" --with-icu CFLAGS="-O2"
    make -s -j"$JOBS" world-bin && make -s install-world-bin
  done
  cd "$REPO"
}

rust() {
  command -v rustup >/dev/null || curl -sSf https://sh.rustup.rs | sh -s -- -y --no-modify-path --default-toolchain stable
  rustup default stable
  [ "$(cargo pgrx --version 2>/dev/null)" = "cargo-pgrx $PGRX" ] || cargo install -q --locked cargo-pgrx --version $PGRX
  PGRX_HOME=$WAVEBENCH/pgrx cargo pgrx init --pg17 "$PG/$PG17/bin/pg_config" --pg18 "$PG/$PG18/bin/pg_config"
}

pg_search() {  # into both installs, with the cargo-pgrx its Cargo.toml pins, kept apart
  cd "$WAVEBENCH/src"
  checkout $PG_SEARCH paradedb
  v=$(grep -hoE '^pgrx = .*"=?[0-9]+\.[0-9]+\.[0-9]+' paradedb/Cargo.toml | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
  [ -x "$WAVEBENCH/pgrx-$v/bin/cargo-pgrx" ] || cargo install -q --locked cargo-pgrx --version "$v" --root "$WAVEBENCH/pgrx-$v"
  PGRX_HOME=$WAVEBENCH/pgrx-$v/home "$WAVEBENCH/pgrx-$v/bin/cargo-pgrx" pgrx init --pg17 "$PG/$PG17/bin/pg_config" --pg18 "$PG/$PG18/bin/pg_config"
  for p in $PG17 $PG18; do
    (cd paradedb/pg_search && PGRX_HOME=$WAVEBENCH/pgrx-$v/home "$WAVEBENCH/pgrx-$v/bin/cargo-pgrx" pgrx install --release --pg-config "$PG/$p/bin/pg_config")
  done
  cd "$REPO"
}

python() {
  uv sync -q
}

data() {  # the gate's synthetic corpus, and the Wikipedia corpus (a download)
  [ -f data/synthetic-500000/queries.jsonl ] || uv run bench prepare synthetic --docs 500000
  [ -f data/paradedb-wikipedia/queries.jsonl ] || uv run bench prepare paradedb:wikipedia
}

sides() {  # each side: a bitbm25 checkout at its commit and a copy of the 18 install with its pg_bitbm25
  for s in ${SIDES:?set SIDES, e.g. pre=741d794 prev=... head=...}; do
    c=${s#*=}
    checkout $BITBM25 "$c" "$WAVEBENCH/src/bitbm25-$c"
    PGRX_HOME=$WAVEBENCH/pgrx uv run python -c "import pathlib, sys; from bench import wave; \
wave.install(wave.Side('${s%%=*}', pathlib.Path(sys.argv[1]), pathlib.Path(), '$c'), pathlib.Path(sys.argv[2]))" \
      "$WAVEBENCH/sides/pg-$c" "$WAVEBENCH/src/bitbm25-$c"
  done
}

steps=("$@")
[ ${#steps[@]} -gt 0 ] || steps=(deps postgres rust pg_search python data sides)
for s in "${steps[@]}"; do echo "== $s"; $s; done
