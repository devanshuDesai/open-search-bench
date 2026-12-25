#!/bin/bash
# Server against server with compiled clients (srvonly.py): builds the clients, loads Qdrant's m 32 collection
# (as JOURNAL P106) in 2 segments (Qdrant's layout for throughput), then Qdrant, calipers, calipers, Qdrant; then the
# same collection again in Qdrant's own segment count (its layout for low latency), and Qdrant once more.
# Servers on cores 0-2, clients on core 3.
# Run as: /root/vecbench/bench.sh bash lab/vec/srvonly.sh   (no other server running)
cd /home/user/open-search-bench
PY=".venv/bin/python -I"
D=/root/vecbench/srvonly
L=$D/srvonly.log
NOPX="env -u https_proxy -u HTTPS_PROXY -u http_proxy -u HTTP_PROXY"
export QDRANT_BIN=/root/vecbench/qdrant-v1.20.3/qdrant QDRANT_CONF=/home/user/qdrant/qdrant QDRANT_STORAGE=/dev/shm/qdrant-storage
export VECBENCH_PG=/root/vecbench/pg-fold
mkdir -p $D
say() { echo "$(date +%H:%M:%S) $*" | tee -a $L; }
pgrep -f "pg-fold/18.7/bin/[p]ostgres|pg-sb/18.7/bin/[p]ostgres|qdrant-v1.20.3/[q]drant" >/dev/null && { say "a server runs: stop"; exit 1; }
[ -e "$QDRANT_STORAGE" ] && { say "$QDRANT_STORAGE exists: stop"; exit 1; }
export RUN_LABEL=toast$(md5sum < /root/vecbench/pg-fold/18.7/lib/postgresql/pg_calipers.so | cut -c1-8)
# the clients
cc -O2 -Wall -o $D/pgclient lab/vec/srvonly/pgclient.c -I/root/vecbench/pg-F/include -L/root/vecbench/pg-F/lib -Wl,-rpath,/root/vecbench/pg-F/lib -lpq -lpthread -lm || exit 1
if [ ! -x $D/qclient ]; then
  (cd lab/vec/srvonly/qclient && PATH=/root/vecbench/cargo/bin:$PATH CARGO_HOME=/root/vecbench/cargo CARGO_TARGET_DIR=$D/target cargo build --release -q) || { say "qclient build failed"; exit 1; }
  cp $D/target/release/qclient $D/qclient && rm -rf -- $D/target
fi
$PY lab/vec/srvonly.py prep >> $L 2>&1 || { say "prep failed"; exit 1; }
cleanup() {
  $NOPX sh lab/vec/qdrant.sh stop >> $L 2>&1
  lab/vec/pg.sh stop >> $L 2>&1
  [ -d /dev/shm/qdrant-storage ] && rm -rf -- /dev/shm/qdrant-storage
  say "cleaned up"
}
trap cleanup EXIT
# (check calipers's plans before the half-hour Qdrant load)
lab/vec/pg.sh start >> $L 2>&1 9>&- || { say "pg start failed"; exit 1; }
$NOPX $PY lab/vec/srvonly.py pgcheck >> $L 2>&1 || { say "calipers plan check failed"; exit 1; }
lab/vec/pg.sh stop >> $L 2>&1
say "calipers plans checked"
C=cohere_1m_int8_m32
$NOPX taskset -c 0-2 sh lab/vec/qdrant.sh start >> $L 2>&1 9>&- || { say "qdrant start failed"; exit 1; }
QPID=$(cat $QDRANT_STORAGE.pid | cut -d' ' -f1)
say "qdrant pid $QPID, affinity $(taskset -cp $QPID | sed 's/.*: //')"
$NOPX $PY lab/vec/qdrantbench.py load cohere-1m --collection $C --quant int8 --segments 2 --fields m100 --m 32 --ef-construct 256 >> $L 2>&1 || { say "load failed"; exit 1; }
say "loaded"
P() {
  taskset -c 0-2 lab/vec/pg.sh start >> $L 2>&1 9>&- || { say "pg start failed"; exit 1; }
  local pid=$(head -1 /root/vecbench/pg-fold/data-18/postmaster.pid)
  say "postgres pid $pid, affinity $(taskset -cp $pid | sed 's/.*: //')"
  local q0=$(ps -o times= -p $QPID | tr -d ' ')
  $NOPX $PY lab/vec/srvonly.py pg $pid >> $L 2>&1 || say "calipers run failed"
  say "qdrant cpu over the calipers block: $q0 -> $(ps -o times= -p $QPID | tr -d ' ')"
  lab/vec/pg.sh stop >> $L 2>&1
}
Q() { $NOPX QD_COLLECTION=$C $PY lab/vec/srvonly.py qd $QPID >> $L 2>&1 || say "qdrant run failed"; say "qdrant ran ($C)"; }
Q; P; P; Q
$NOPX $PY -c "import sys; sys.path.insert(0, 'lab/vec'); import qdrantbench; qdrantbench.connect().delete_collection('$C')" >> $L 2>&1 || { say "delete failed"; exit 1; }
C=cohere_1m_int8_m32_lowlat
$NOPX $PY lab/vec/qdrantbench.py load cohere-1m --collection $C --quant int8 --fields m100 --m 32 --ef-construct 256 >> $L 2>&1 || { say "load (own segments) failed"; exit 1; }
say "loaded $C"
Q
say "srvonly done"
