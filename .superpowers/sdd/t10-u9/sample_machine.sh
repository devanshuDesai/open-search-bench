#!/bin/sh
# Task 10 U9: the machine's state beside a timed campaign, one TSV line every 30 s until killed (stop it by its pid):
# time, 1-min load, swap used (MB), free + inactive memory (MB), the busiest non-Postgres process and its CPU %.
# Usage: sample_machine.sh <out.tsv>
out=$1
[ -s "$out" ] || printf 'time\tload1\tswap_used_mb\tfree_inactive_mb\ttop_cpu\ttop_pct\n' > "$out"
while :; do
  load=$(sysctl -n vm.loadavg | awk '{print $2}')
  swap=$(sysctl -n vm.swapusage | sed -E 's/.*used = ([0-9.]+)M.*/\1/')
  mem=$(vm_stat | awk '/page size of/ {ps=$8} /Pages free/ {f=$3} /Pages inactive/ {i=$3} END {printf "%d", (f+i)*ps/1048576}')
  top=$(ps -axo %cpu=,comm= | grep -v -e postgres -e ' ps$' | sort -rn | head -1 | awk '{p=$1; $1=""; sub(/^ /,""); n=split($0,a,"/"); printf "%s\t%s", a[n], p}')
  printf '%s\t%s\t%s\t%s\t%s\n' "$(date +%Y-%m-%dT%H:%M:%S)" "$load" "$swap" "$mem" "$top" >> "$out"
  sleep 30
done
