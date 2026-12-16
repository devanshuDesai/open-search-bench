#!/bin/sh
# Step 4: one more `ab.py 2` for each row within 0.1% of its threshold (runab.py repeat).
cd /home/dev/wb/det
R="python3 /home/dev/wb/gate/runab.py repeat"
( $R base-on top10-or-clean top10-or-clean 1; $R base-on top10-or-churned top10-or-churned 1 ) &
( for w in top10-or-clean top10-or-churned two-field-order two-field-other; do
    $R attr-enable_index_only $w $w-enable_index_only 1; done
  for w in plan-sparse plan-top10-and-churned plan-top10-or-churned plan-two-field-other; do
    $R attr-enable_generic_order_pushdown $w $w-enable_generic_order_pushdown 1; done ) &
wait
echo "repeats done"
