#!/bin/sh
# Task 10 U9: an A/A probe of one group's case with case sizes overridden, to find sizes whose A/A noise is under tau before
# changing releasepaths.params. Runs <pairs> pairs of side <side> against itself, R28's order, one writepath.sh call per run
# (so under bench.lock and on a fresh cluster each), the rest of the machine's CPU seconds
# printed after each (othercpu.py: a ps snapshot before and after, so the wait for bench.lock counts too), records labelled pt=<campaign>,group=<group>,set=aa; runs.py reads them.
# Usage: aa_probe.sh <campaign> <group> <pairs> <side> [K=JSON ...]   e.g. aa_probe.sh u9x-reps100 insert 5 t9 reps=100
set -e
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
campaign=$1 group=$2 pairs=$3 side=$4; shift 4
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
case=$(cd $OSB && $UV -c "from bench import pertask; print(next(p.case or '' for p in pertask.PATHS if p.group == '$group'))")
cmd=$(cd $OSB && $UV -c "from bench import pertask; print(next(p.command for p in pertask.PATHS if p.group == '$group'))")
params=
for kv in "$@"; do params="$params --param $kv"; done
k=1
while [ $k -le $pairs ]; do
  if [ $((k % 2)) -eq 1 ]; then roles="head base"; else roles="base head"; fi
  for role in $roles; do
    name=pt-$campaign-$group-aa-$k-$role
    echo "[$(date +%H:%M:%S)] $name"
    ps -A -o pid=,time=,comm= > $G/logs/$name.ps0; vm_stat > $G/logs/$name.vm0; t0=$(date +%s)
    # shellcheck disable=SC2086
    sh $G/writepath.sh $cmd $name $side --build release --gate T11 --tuple off,off,off,4 ${case:+--case $case} -- --label pt=$campaign,group=$group,set=aa,pair=$k,role=$role $params > $G/logs/$name.run.log 2>&1
    ps -A -o pid=,time=,comm= > $G/logs/$name.ps1; vm_stat > $G/logs/$name.vm1
    echo "    $(python3 $OSB/.superpowers/sdd/t10-u9/othercpu.py $G/logs/$name.ps0 $G/logs/$name.ps1 $(( $(date +%s) - t0 )))"
    echo "    $(python3 $OSB/.superpowers/sdd/t10-u9/vmdelta.py $G/logs/$name.vm0 $G/logs/$name.vm1)"
  done
  k=$((k + 1))
done
