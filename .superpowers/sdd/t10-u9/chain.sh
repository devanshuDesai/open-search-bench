#!/bin/sh
# run pertask.sh for each group in turn under one campaign; each group's output to logs.noindex/u9-<campaign>-<group>.out
c=$1; shift
for g in "$@"; do
  sh /Volumes/ExternalData/exp/gate-wp/pertask.sh $c $g --gate T11 > /Volumes/ExternalData/exp/gate-wp/logs.noindex/u9-$c-$g.out 2>&1
  echo "exit $?" >> /Volumes/ExternalData/exp/gate-wp/logs.noindex/u9-$c-$g.out
  echo "[$(date +%H:%M:%S)] $g done: $(tail -1 /Volumes/ExternalData/exp/gate-wp/logs.noindex/u9-$c-$g.out)"
done
