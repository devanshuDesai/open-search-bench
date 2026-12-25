#!/bin/bash
# The smoke stage, on one machine, as root: every stage's script at a small size.   smoke.sh [a b c d]
#
# Part a is the real thing in small: systemd services, the 16 GB limit, all engines. Parts b to d run their machines as separate servers
# on loopback addresses (LAB_LOCAL=1): three Patroni nodes and one etcd; one server and four shards; a publisher and a subscriber.
# So the smoke stage does not test etcd and Patroni as services, several machines, a lost drive, a cut network, a full disk, or RDS.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
export LAB_EXTRA=${LAB_EXTRA:-$HERE/smoke.env}
set -a; . "$HERE/config.env"; set +a
TOP=$LAB; PY="${PY:-$TOP/venv/bin/python} -I"; export PY
PGBIN=${PGBIN:-/usr/lib/postgresql/$PGMAJOR/bin}; U=${PGUSER_OS:-postgres}; NV=${LAB_NVME:-$TOP/nvme}
failed=""
part() { echo "==== $1"; shift; if ! "$@"; then failed="$failed ${*: -1}"; echo "==== FAILED: $*"; fi; }

locals() {  # a second LAB for parts b to d, with the same data and results
  export LAB=$TOP/local LAB_LOCAL=1 LAB_NVME=${NV%/local}/local PORT_MAIN=15432 PORT_V1=15499 PGBIN PGUSER_OS=$U LISTEN=127.0.0.1
  export PG_PORT=15440 PATRONI_PORT=15441 LOCAL_ETCD=127.0.0.20:15442 PATRONI_BIN=${PATRONI_BIN:-$TOP/patroni/bin/patroni}
  export B_SB=128MB B_WAL_SIZE=256MB B_WAL_KEEP=128MB B_MWM=256MB B_AVWM=64MB NO_PROXY=127.0.0.1,127.0.0.20,127.0.0.21,127.0.0.22,127.0.0.23
  mkdir -p "$LAB" "$LAB_NVME" "$TOP/results"; chmod 755 "$LAB" "$LAB_NVME"
  ln -sfn "$TOP/data" "$LAB/data"; ln -sfn "$TOP/results" "$LAB/results"
  [ ! -f "$TOP/run_id" ] || cat "$TOP/run_id" > "$LAB/run_id"
  printf 'pg1 127.0.0.21 local -\npg2 127.0.0.22 local -\npg3 127.0.0.23 local -\n' > "$LAB/hosts"
}
small() {  # small NAME PORT start|stop: a server of parts c and d
  local d=$LAB_NVME/small/$1
  if [ ! -d "$d" ]; then
    install -d -o "$U" -m 700 "$LAB_NVME/small"
    runuser -u "$U" -- "$PGBIN/initdb" -D "$d" -U bench -A trust --wal-segsize=1 --locale=C -E UTF8 >/dev/null
    cat >> "$d/postgresql.conf" <<E
listen_addresses = '127.0.0.1'
port = $2
unix_socket_directories = ''
shared_buffers = 64MB
maintenance_work_mem = 128MB
max_wal_size = 32MB
min_wal_size = 5MB
max_worker_processes = 16
wal_level = logical
jit = off
shared_preload_libraries = 'pg_calipers'
${MAIN_ROOT:+extension_control_path = '$MAIN_ROOT$("$PGBIN/pg_config" --sharedir):\$system'}
${MAIN_ROOT:+dynamic_library_path = '$MAIN_ROOT$("$PGBIN/pg_config" --pkglibdir):\$libdir'}
E
  fi
  if [ "$3" = stop ]; then [ ! -f "$d/postmaster.pid" ] || (cd /; runuser -u "$U" -- "$PGBIN/pg_ctl" -D "$d" -m fast -w stop >/dev/null)
  else [ -f "$d/postmaster.pid" ] || (cd /; exec 9>&-; runuser -u "$U" -- "$PGBIN/pg_ctl" -D "$d" -l "$d/log" -w start >/dev/null 2>&1 < /dev/null); fi
}

a() {
  local e=0 as=(runuser -u "${SUDO_USER:-root}" -- env "LAB_EXTRA=$LAB_EXTRA")
  "${as[@]}" $PY "$HERE/stage_a.py" prep && "${as[@]}" $PY "$HERE/stage_a.py" run lg || e=1
  "$HERE/node.sh" unserve; return $e
}
b() (
  locals; local e=0 pid soak n
  mkdir -p "$LAB/etcd"
  "${ETCD_BIN:-/usr/local/bin/etcd}" --name e1 --data-dir "$LAB/etcd" --listen-client-urls http://127.0.0.20:15442 --advertise-client-urls http://127.0.0.20:15442 --listen-peer-urls http://127.0.0.20:15443 \
    --initial-advertise-peer-urls http://127.0.0.20:15443 --initial-cluster e1=http://127.0.0.20:15443 --log-level warn > "$LAB/etcd.log" 2>&1 9>&- & pid=$!
  sleep 2
  export B_EVENTS=${B_EVENTS:-switchover kill9 reindex pitr}
  if $PY "$HERE/stage_b.py" setup; then
    $PY "$HERE/stage_b.py" soak & soak=$!
    # the loss of a machine, by the two commands that run.sh uses: here Patroni and Postgres of the primary die at once and come back later
    for _ in $(seq 30); do [ -f "$LAB/run/soak" ] && break; sleep 1; done; sleep 2
    if n=$($PY "$HERE/stage_b.py" begin lose --force | tail -1); then
      pkill -KILL -f "$LAB/patroni-$n.yml"; kill -KILL "$(head -1 "$LAB_NVME/pg/cluster-$n/postmaster.pid")"; sleep 30
      $PY "$HERE/stage_b.py" finish lose "$n" || e=1
    else e=1; fi
    wait $soak || e=1
  else e=1; fi
  for n in pg1 pg2 pg3; do LAB_NODE=$n "$HERE/node.sh" patroni STOP; done
  for _ in $(seq 60); do pgrep -f "$LAB/patroni-pg" >/dev/null || break; sleep 1; done
  for n in pg1 pg2 pg3; do   # (a server can outlive its Patroni)
    [ ! -f "$LAB_NVME/pg/cluster-$n/postmaster.pid" ] || (cd /; runuser -u "$U" -- "$PGBIN/pg_ctl" -D "$LAB_NVME/pg/cluster-$n" -m fast -w stop >/dev/null) || true
  done
  kill $pid; return $e
)
c() (
  locals; local e=0 i; export C_FILES=4 C_PER_FILE=${C_PER_FILE:-2000}
  for i in 0 1 2 3 4; do small "s$i" $((PORT_MAIN + i)) start; done
  $PY "$HERE/stage_c.py" big --engines calipers ${C_OTHERS-prism hnsw} && $PY "$HERE/stage_c.py" four || e=1
  for i in 0 1 2 3 4; do small "s$i" $((PORT_MAIN + i)) stop; done
  return $e
)
d() (
  locals; local e=0
  small s1 $((PORT_MAIN + 1)) start; small s2 $((PORT_MAIN + 2)) start
  export D_PUB="host=127.0.0.1 port=$((PORT_MAIN + 2)) user=bench dbname=postgres" D_SUB="host=127.0.0.1 port=$((PORT_MAIN + 1)) user=bench dbname=postgres"
  export D_SUB_STOP="LAB=$TOP $HERE/smoke.sh small s1 0 stop" D_SUB_START="LAB=$TOP $HERE/smoke.sh small s1 0 start"
  $PY "$HERE/stage_d.py" || e=1
  small s1 0 stop; small s2 0 stop
  return $e
)

if [ "${1:-}" = small ]; then locals; "$@"; exit; fi   # (part d stops and starts its subscriber with this)
for p in ${*:-a b c d}; do part "part $p" "$p"; done
# a part can end well and still hold a wrong answer: look at the lines
$PY - "$TOP/results" <<'E' || failed="$failed lines"
import glob, json, sys
bad = n = 0
for f in sorted(glob.glob(sys.argv[1] + "/[abcd].jsonl")):
    for l in open(f):
        r = json.loads(l); n += 1
        if r["kind"] == "failed" or r.get("error") or any(isinstance(r.get(k), int) and r[k] for k in ("lost", "wrong", "wrong_vectors", "unexpected", "mismatched", "differ", "oom_kills")):
            bad += 1; print("BAD", l.strip()[:300])
print(f"{n} result lines, {bad} with an error, a lost row or a wrong answer")
sys.exit(bad > 0)
E
[ -z "$failed" ] || { echo "SMOKE FAILED:$failed"; exit 1; }
echo "SMOKE PASSED"
