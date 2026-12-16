#!/bin/bash
. /home/dev/env.sh
D=/home/dev/wb/d6 S=/home/dev/wb/smoke
cd /home/user/open-search-bench
uv run --offline python -m bench.wave 4 --dataset synthetic-5000 \
  --side pre=$D/pg-741d794:$S/data-pre:741d7948d64603b214df9d08f9cfc60f02c2ad34 \
  --side prev=$D/pg-348c6ff:$S/data-prev:348c6ffcfcb7389c6ead7439bb7f61310d0dd148 \
  --side head=$D/pg-3896a05:$S/data-head:3896a05a8390387073bb6d51c37ad02ed189af47 \
  --clients 1,4,8 --pairs 1 --min-seconds 0.2 \
  --side-options head=bitbm25.enable_read_stream=on --side-options head=bitbm25.enable_index_only=on \
  --side-options head=bitbm25.enable_join_limit_hint=on --side-options head=bitbm25.enable_pending_reuse=on \
  --side-options head=bitbm25.max_parallel_workers=-1 --side-options head=bitbm25.enable_parallel_build=on \
  --side-options head=bitbm25.enable_generic_order_pushdown=on \
  --modules bench.functions,bench.ql,bench.analysis,bench.covering,bench.qs_det,bench.scale \
  --report $S/wave-4-smoke.md
echo "== wave.py exit $? $(date -u +%FT%TZ)"
