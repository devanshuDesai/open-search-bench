#!/bin/sh
# bitbm25 write-path plan, Task 10 Step 4: one group of the per-task release check, through writepath.sh.
# Usage: pertask.sh <campaign> <group> [--gate T11] [--head-side head|t9] [--smoke] [--stage aa|n1|n2|twin|all] [--dir DIR]
#   <group>     a path group of bench.pertask.PATHS (python -m bench.pertask plan --help lists them):
#               insert flush_small flush_large pending_flush_overflow bulk_delete_warm vacuum_noop static ...
#   <campaign>  names the run set: its records carry it, and a rerun is a new campaign (never over an old one)
# The A/A set (the baseline side against itself, n1 pairs) goes first, then HEAD's n1 pairs against the baseline, each
# pair in R28's order (head, base, base, head, ...), each run one writepath.sh call on a fresh data directory. When
# `bench.pertask judge` exits 10 (needs n2), the n2 pairs run and the group is judged again. Exit status is the judge's:
# 0 pass with no cost, 1 any fail, cost, invalid, refused or missing path, 10 never (n2 runs here).
# --head-side t9 runs the baseline in HEAD's place (a dry run of the machinery before HEAD has the paths).
# A group whose case has a measure twin (bench.releasepaths.TWINS: the free list release can't read) runs it once after n1: the
# same case and schedule on HEAD's measure build; the judge holds the group missing without it (finding 17).
# --stage runs one stage only (aa, n1, n2, twin; default all). Records go to gate-wp/logs.noindex, the judge's table to
# logs.noindex/pertask-<campaign>-<group>.txt. Merge-off paths pair HEAD with side t9, merge-on paths with W0 (side base). Each path's
# tuple is its own (bench.pertask.TUPLE: K0 merge off, off,on,on,4 merge on, W0 run as off,on,off,4); there is no --tuple,
# and the judge refuses a record of any other tuple (finding 14).
set -e
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
LOGS=$G/logs.noindex
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { sed -n '3,17p' "$0"; exit 2; }
[ $# -ge 2 ] || usage
campaign=$1 group=$2; shift 2
GATE=T11 SMOKE= STAGE=all DIR=$LOGS HEAD_SIDE=head
while [ $# -gt 0 ]; do
  case $1 in
    --gate) GATE=$2; shift ;;
    --head-side) HEAD_SIDE=$2; shift ;;
    --smoke) SMOKE=1 ;;
    --stage) STAGE=$2; shift ;;
    --dir) DIR=$2; shift ;;
    *) usage ;;
  esac
  shift
done
case $STAGE in aa|n1|n2|twin|all) ;; *) usage ;; esac
HEAD_BINARY=head@$GATE; [ $HEAD_SIDE = t9 ] && HEAD_BINARY=t9  # --head-side t9: a dry run with the baseline in HEAD's place
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.pertask"
TAB=$(printf '\t')
run_stage() { # one stage's writepath.sh calls, in the order bench.pertask plan prints them
  (cd $OSB && $UV plan --group $group --stage $1 --campaign $campaign --gate $GATE --head-side $HEAD_SIDE ${SMOKE:+--smoke}) | while IFS=$TAB read -r cmd name side args; do
    log "$campaign $group $1: $cmd $name ($side)"
    # shellcheck disable=SC2086
    sh $G/writepath.sh $cmd $name $side $args > $LOGS/$name.run.log 2>&1 || { log "FAILED: $name (see $LOGS/$name.run.log)"; exit 1; }
  done
}
judge() { # the judge's table, and its exit status (a pipe to tee would lose it)
  out=$LOGS/pertask-$campaign-$group.txt j=0
  (cd $OSB && $UV judge --campaign $campaign --group $group --dir $DIR --head-binary $HEAD_BINARY ${SMOKE:+--dry-run}) > $out 2>&1 || j=$?
  cat $out
  return $j
}
case $STAGE in
  all)
    run_stage aa; run_stage n1; run_stage twin
    rc=0; judge || rc=$?
    if [ $rc -eq 10 ]; then run_stage n2; rc=0; judge || rc=$?; fi
    exit $rc ;;
  *) run_stage $STAGE ;;
esac
