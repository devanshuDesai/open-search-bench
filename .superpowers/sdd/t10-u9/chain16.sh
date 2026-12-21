#!/bin/sh
# Task 10 U9, from 18:47: once another session's python (pid $1, dictstats.py at one core) ends: t10-final-13 flush_small,
# static, bulk_delete_warm (head's second build), flush_large. t10-final-12 flush_small was stopped in its A/A set.
S=/private/tmp/claude-501/s/875142368987/scratchpad/u9
while kill -0 $1 2>/dev/null; do sleep 15; done
echo "[$(date +%H:%M:%S)] pid $1 ended"
sh $S/chain.sh t10-final-13 flush_small static bulk_delete_warm flush_large
echo "[$(date +%H:%M:%S)] all done"
