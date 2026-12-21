#!/bin/sh
# Task 10 U9: what limits a path. One untimed-for-the-ledger run of a group's case on <side> (writepath.sh, so under bench.lock
# and on a fresh cluster), with macOS `sample` taken of the busiest backend of that cluster and of the client for <secs> seconds,
# <delay> seconds after the run starts. Writes <out>.backend.txt and <out>.client.txt (sample's call trees and its top-of-stack
# list) and the run's record under the probe's name.
# Usage: profile_probe.sh <name> <group> <side> <delay> <secs> <out> [K=JSON ...]
set -e
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
name=$1 group=$2 side=$3 delay=$4 secs=$5 out=$6; shift 6
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
case=$(cd $OSB && $UV -c "from bench import pertask; print(next(p.case or '' for p in pertask.PATHS if p.group == '$group'))")
cmd=$(cd $OSB && $UV -c "from bench import pertask; print(next(p.command for p in pertask.PATHS if p.group == '$group'))")
params=
for kv in "$@"; do params="$params --param $kv"; done
# shellcheck disable=SC2086
sh $G/writepath.sh $cmd $name $side --build release --gate T11 --tuple off,off,off,4 ${case:+--case $case} -- --label pt=u9prof,group=$group,set=probe,pair=1,role=$side $params > $G/logs.noindex/$name.run.log 2>&1 &
run=$!
D=$G/data-writepath-$name.noindex
until [ -f $D/postmaster.pid ] && grep -q "bench.writepath" $G/logs.noindex/$name.run.log 2>/dev/null; do sleep 1; kill -0 $run 2>/dev/null || exit 1; done
sleep $delay
pm=$(head -1 $D/postmaster.pid)
be=$(ps -axo pid=,ppid=,%cpu= | awk -v p=$pm '$2 == p' | sort -k3 -rn | head -1 | awk '{print $1}')
cl=$(pgrep -f "bench.writepath $cmd .*$name" | while read -r p; do ps -o pid=,comm= -p $p; done | awk '/python/ {print $1}' | tail -1)
echo "postmaster $pm backend $be client $cl"
sample $be $secs -mayDie -file $out.backend.txt > /dev/null 2>&1 &
s1=$!
[ -n "$cl" ] && sample $cl $secs -mayDie -file $out.client.txt > /dev/null 2>&1
wait $s1 || true
wait $run
echo "run exit $?"
