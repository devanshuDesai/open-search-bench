#!/bin/sh
# Step 5 (docs/x86-count.md, step 1): bench and bench_v2 at fd58fc6 and 3896a05, each with
# cloud-pilot's examples/bench_v2.rs, RUSTFLAGS unset (.cargo/config.toml's target-cpu=x86-64-v2).
set -e
. /home/dev/env.sh
X=/home/dev/wb/x86
mkdir -p $X/bins
for rev in fd58fc6 3896a05; do
  git -C /home/dev/bitbm25 show origin/cloud-pilot:examples/bench_v2.rs > $X/src-$rev/examples/bench_v2.rs
  echo "[$(date -u +%T)] build $rev ($(rustc -V)) RUSTFLAGS=${RUSTFLAGS-unset}"
  (cd $X/src-$rev && cargo build --release --example bench --example bench_v2 > $X/build-$rev.log 2>&1)
  mkdir -p $X/bins/$rev && cp $X/src-$rev/target/release/examples/bench $X/src-$rev/target/release/examples/bench_v2 $X/bins/$rev/
  echo "$rev: $(nm -C $X/bins/$rev/bench | grep -c 'Lanes>::') Lanes symbols, $(objdump -d $X/bins/$rev/bench | grep -c paddusb) paddusb"
done
