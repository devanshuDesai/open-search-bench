#!/bin/bash
# Cloud copy of laptop/d6/run.sh (D6 Step 2's wall-clock gate, bench.wave 4). Same sides, modules,
# clients, pairs and --side-options; only paths and machine plumbing differ: no bench.lock wait
# (nothing else runs here), no f1bot pause, quiet.lock created here as on the laptop.
# Usage: run.sh off|on <head commit> [resume pair]
mode=${1:?usage: run.sh off|on <head commit> [resume pair]} c=${2:?usage: run.sh off|on <head commit>} resume=${3:-}
. /home/dev/env.sh
c=$(git -C /home/dev/bitbm25 rev-parse --verify "$c^{commit}") || exit 1
case $mode in
  off) opts=(--side-options head=bitbm25.enable_read_stream=off --side-options head=bitbm25.enable_index_only=off
             --side-options head=bitbm25.enable_join_limit_hint=off --side-options head=bitbm25.enable_pending_reuse=off
             --side-options head=bitbm25.max_parallel_workers=0 --side-options head=bitbm25.enable_parallel_build=off
             --side-options head=bitbm25.enable_generic_order_pushdown=off) ;;
  on)  opts=(--side-options head=bitbm25.enable_read_stream=on --side-options head=bitbm25.enable_index_only=on
             --side-options head=bitbm25.enable_join_limit_hint=on --side-options head=bitbm25.enable_pending_reuse=on
             --side-options head=bitbm25.max_parallel_workers=-1 --side-options head=bitbm25.enable_parallel_build=on
             --side-options head=bitbm25.enable_generic_order_pushdown=on) ;;
  *) echo "usage: run.sh off|on <head commit>"; exit 2 ;;
esac
Q=/Volumes/ExternalData/quiet.lock
mkdir $Q || { echo "quiet.lock already held: $(cat $Q/owner.txt 2>/dev/null)"; exit 1; }
echo "D6 wall-clock gate (bench.wave 4, switches $mode), pid $$, $(date)" > $Q/owner.txt
trap 'rm -rf $Q; echo "== quiet.lock removed $(date)"' EXIT
trap 'exit 143' TERM INT HUP
D=/home/dev/wb/d6
cd /home/user/open-search-bench
echo "== start $(date -u +%FT%TZ) mode $mode head $c ${resume:+resume $resume}"
uv run --offline python -m bench.wave 4 --dataset synthetic-500000 \
  --side pre=$D/pg-741d794:$D/data-pre:741d7948d64603b214df9d08f9cfc60f02c2ad34 \
  --side prev=$D/pg-348c6ff:$D/data-prev:348c6ffcfcb7389c6ead7439bb7f61310d0dd148 \
  --side head=$D/pg-${c:0:7}:$D/data-head-$mode:$c \
  --clients 1,4,8 --pairs 5 "${opts[@]}" \
  --modules bench.functions,bench.ql,bench.analysis,bench.covering,bench.qs_det,bench.scale \
  --report bench/reports/wave-4-$mode-x86.md ${resume:+--resume $resume}
echo "== wave.py exit $? $(date -u +%FT%TZ)"
