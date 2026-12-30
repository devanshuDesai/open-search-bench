#!/bin/sh
# Task 10 U9 step 2: smoke every release path once on HEAD and t9, release builds, smoke sizes.
# Usage: smoke.sh <campaign> [group ...]   (default: every group of bench.pertask.GROUPS)
# For each group, pair 1 of `bench.pertask plan --stage n1 --smoke` (HEAD then its baseline), one writepath.sh call each.
# A group judged against W0 (side base: merge_on, rr_on_*) runs HEAD only: gate-wp has no pg-base. The measure twins
# (bench.releasepaths.TWINS) need pg-head-m, also absent: their release runs smoke here, the twin does not.
# Records go to gate-wp/logs with labels pt=<campaign>; smoke_evidence.py reads them.
set -e
# held while the scratchpad's hold-smoke exists (flush_small's probe and campaign run first; chain13.sh removes it)
while [ -e /private/tmp/claude-501/s/875142368987/scratchpad/u9/hold-smoke ]; do sleep 10; done
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
campaign=$1; shift
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
groups="$*"
[ -n "$groups" ] || groups=$(cd $OSB && $UV -c "from bench import pertask; print(' '.join(pertask.GROUPS))")
TAB=$(printf '\t')
for g in $groups; do
  (cd $OSB && $UV -m bench.pertask plan --group $g --stage n1 --campaign $campaign --smoke) | head -2 | while IFS=$TAB read -r cmd name side args; do
    if [ $side = base ]; then echo "[$(date +%H:%M:%S)] $g: skip $name (side base: no pg-base)"; continue; fi
    echo "[$(date +%H:%M:%S)] $g: $cmd $name ($side)"
    # shellcheck disable=SC2086
    sh $G/writepath.sh $cmd $name $side $args > $G/logs/$name.run.log 2>&1 || echo "[$(date +%H:%M:%S)] FAILED: $name (see $G/logs/$name.run.log)"
  done
done
