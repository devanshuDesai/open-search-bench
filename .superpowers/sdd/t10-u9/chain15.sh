#!/bin/sh
# Task 10 U9, from 18:40: t10-final-12 flush_small (no verdict yet; its p50 may calibrate), static, bulk_delete_warm (head's
# second build), then flush_large. vacuum_noop's t10-final-12 A/A read 0.0244 and was stopped.
S=/private/tmp/claude-501/s/875142368987/scratchpad/u9
sh $S/chain.sh t10-final-12 flush_small static bulk_delete_warm flush_large
echo "[$(date +%H:%M:%S)] all done"
