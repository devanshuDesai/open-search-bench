#!/bin/zsh
# D6 Step 2: the wave-4 wall-clock gate, bench.wave 4 (es-d6 copy of gate-esd/d6/run.sh: adds
# bitbm25.enable_generic_order_pushdown, decision 25 item 2, registered after the staging).
# Usage: run.sh off <head commit>   every switch off (enable_parallel_build too)
#        run.sh on  <head commit>   every candidate default on
# Holds quiet.lock (wave.py refuses a judged run without it) and waits up to 30 min for bench.lock.
# PAUSE_F1BOT=1 pauses the user's f1bot jobs and resumes them on any exit (only on the user's say,
# as for G2 on 2026-12-07). Each side's data directory is fresh on first use (CREATE EXTENSION from
# that side's install, R7); the head's off and on runs use their own (the side options are in its
# stamp), pre and prev are shared by both runs.
mode=${1:?usage: run.sh off|on <head commit>} c=${2:?usage: run.sh off|on <head commit>}
c=$(git -C /Volumes/ExternalData/repos/bitbm25-esd rev-parse --verify "$c^{commit}") || exit 1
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
/bin/mkdir $Q || { echo "quiet.lock already held: $(cat $Q/owner.txt 2>/dev/null)"; exit 1; }
echo "D6 wall-clock gate (bench.wave 4, switches $mode), pid $$, $(date)" > $Q/owner.txt
F1=()
resume() { [ ${#F1} -gt 0 ] && kill -CONT $F1 2>/dev/null; /bin/rm -rf $Q; echo "== quiet.lock removed $(date)"; }
trap 'exit 143' TERM INT HUP
trap resume EXIT
for i in {1..180}; do [ -d /Volumes/ExternalData/bench.lock ] || break; sleep 10; done
[ -d /Volumes/ExternalData/bench.lock ] && { echo "bench.lock still held after 30 min: $(cat /Volumes/ExternalData/bench.lock/owner.txt)"; exit 1; }
if [ -n "$PAUSE_F1BOT" ]; then
  F1=($(pgrep -f 'f1bot corpus'))
  [ ${#F1} -gt 0 ] && kill -STOP $F1 && echo "== paused f1bot (${F1}) $(date)"
fi
W=/Volumes/ExternalData/gate-wave D=/Volumes/ExternalData/gate-esd/d6
cd /Volumes/ExternalData/repos/open-search-bench-es
UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.wave 4 --dataset synthetic-500000 \
  --side pre=$W/pg-741d794:$D/data-pre:741d7948d64603b214df9d08f9cfc60f02c2ad34 \
  --side prev=$W/pg-348c6ff:$D/data-prev:348c6ffcfcb7389c6ead7439bb7f61310d0dd148 \
  --side head=$D/pg-${c:0:7}:$D/data-head-$mode:$c \
  --clients 1,4,8 --pairs 5 $opts \
  --modules bench.functions,bench.ql,bench.analysis,bench.covering,bench.qs_det,bench.scale \
  --report bench/reports/wave-4-$mode.md
echo "== wave.py exit $? $(date)"
