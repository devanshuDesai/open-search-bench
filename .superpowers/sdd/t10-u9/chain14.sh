#!/bin/sh
# Task 10 U9, from 18:10: the reviewers' hour (three background codex processes) takes what needs no quiet machine: the
# non-core smoke (u9smk2) and flush_small's sampling probe (u9x-fssample). Then, once no `codex exec` runs (or 19:40),
# t10-final-12 vacuum_noop, static and bulk_delete_warm (the second build; t10-final-11 stopped: bulk's A/A 0.0273);
# then, once go-fs exists (it holds the campaign name), flush_small; then flush_large (t10-final-12).
S=/private/tmp/claude-501/s/875142368987/scratchpad/u9 T=/Volumes/ExternalData/exp/osb-wp/.superpowers/sdd/t10-u9
/bin/rm -f $S/hold-smoke
echo "[$(date +%H:%M:%S)] smoke u9smk2"
sh $T/smoke.sh u9smk2 bulk_delete_cold cold_race flush_concurrent flush_fragmented fragmented_in_flight merge_on recovered_repair rr_empty rr_fragmented rr_on_empty rr_on_pressure rr_pressure vacuum_merge vacuum_reclaim vacuum_recycle > $S/smoke-u9smk2.out 2>&1
echo "[$(date +%H:%M:%S)] smoke done (exit $?); sampling flush_small"
sh $T/fs_sample.sh u9x-fssample > $S/fssample.out 2>&1
echo "[$(date +%H:%M:%S)] sampled; waiting for the reviewers to end"
while pgrep -f "codex exec" > /dev/null && [ $(date +%H%M) -lt 1940 ]; do sleep 30; done
echo "[$(date +%H:%M:%S)] timed groups"
sh $S/chain.sh t10-final-12 vacuum_noop static bulk_delete_warm
echo "[$(date +%H:%M:%S)] waiting for $S/go-fs"; until [ -f $S/go-fs ]; do sleep 10; done
sh $S/chain.sh $(cat $S/go-fs) flush_small
sh $S/chain.sh t10-final-12 flush_large
echo "[$(date +%H:%M:%S)] all done"
