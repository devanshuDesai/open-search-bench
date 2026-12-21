#!/bin/sh
# Task 10 U9: where flush_small's slow flushes wait. One A/A pair of flush_small on t9 (aa_probe.sh, under bench.lock), and in
# each run, once make_wal's CHECKPOINT is in the server log, every client backend sampled by macOS `sample` (1 ms) for 70 s.
# Usage: fs_sample.sh <campaign>; the call trees go to logs.noindex/<run>.sample-<pid>.txt
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp campaign=$1
watch() {  # $1: run name
  log=$G/logs.noindex/writepath-release_paths-$1.server.log
  until [ -f $log ] && grep -q "checkpoint complete" $log; do sleep 0.5; done
  sleep 2
  pm=$(head -1 $G/data-writepath-$1.noindex/postmaster.pid)  # this run's server only, not another session's
  for pid in $(ps -axo pid=,ppid=,command= | awk -v pm=$pm '$2 == pm && /postgres: .*(127\.0\.0\.1|::1|\[local\])/ {print $1}'); do
    /usr/bin/sample $pid 70 1 -mayDie -file $G/logs.noindex/$1.sample-$pid.txt > /dev/null 2>&1 &
  done
  wait
}
( watch pt-$campaign-flush_small-aa-1-head; watch pt-$campaign-flush_small-aa-1-base ) &
w=$!
sh $OSB/.superpowers/sdd/t10-u9/aa_probe.sh $campaign flush_small 1 t9
wait $w
