#!/bin/sh
# Resumable download over several connections: fetch.sh URL OUT [CONNECTIONS]
# Fetches 64 MB ranges into OUT.chunks/, dropping and retrying connections that stall, then joins them.
url=$1 out=$2 n=${3:-8} size=67108864
fsize() { stat -c %s "$1" 2>/dev/null || stat -f %z "$1" 2>/dev/null || echo 0; }  # GNU, then BSD
[ -f "$out" ] && exit 0
total=$(curl -sIL "$url" | tr -d '\r' | awk 'tolower($1)=="content-length:"{v=$2} END{print v+0}')
[ "$total" -gt 0 ] || { echo "no length for $url" >&2; exit 1; }
mkdir -p "$out.chunks"
count=$(( (total + size - 1) / size ))
one() {  # one chunk, resumed from whatever is already there
  i=$1; s=$((i * size)); e=$((s + size - 1)); [ $e -ge $total ] && e=$((total - 1))
  f="$out.chunks/$i"; z=$(fsize "$f")
  [ $((s + z)) -gt $e ] || curl -sS -L --speed-limit 300000 --speed-time 10 -r $((s + z))-$e "$url" >> "$f" 2>/dev/null
}
try=0
while [ $try -lt 50 ]; do
  missing=""
  i=0; while [ $i -lt $count ]; do
    s=$((i * size)); e=$((s + size - 1)); [ $e -ge $total ] && e=$((total - 1))
    [ "$(fsize "$out.chunks/$i")" = "$((e - s + 1))" ] || missing="$missing $i"
    i=$((i + 1))
  done
  [ -z "$missing" ] && break
  running=0
  for i in $missing; do one $i & running=$((running + 1)); [ $running -ge $n ] && { wait; running=0; }; done
  wait
  try=$((try + 1))
done
[ -z "$missing" ] || { echo "gave up on chunks:$missing" >&2; exit 1; }
i=0; while [ $i -lt $count ]; do cat "$out.chunks/$i" >> "$out.tmp"; i=$((i + 1)); done
[ "$(fsize "$out.tmp")" = "$total" ] && mv "$out.tmp" "$out" && /bin/rm -r "$out.chunks"
