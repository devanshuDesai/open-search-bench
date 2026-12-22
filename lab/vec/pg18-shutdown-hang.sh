#!/bin/bash
# Postgres 18 (seen on 18.7), no extension: a fast shutdown requested after a crash restart has begun
# ("all server processes terminated; reinitializing") but before the startup process signals that redo
# started never ends. The postmaster stays in PM_WAIT_BACKENDS with FatalError set: with FatalError,
# that state waits for the checkpointer and I/O workers to exit too, the fast shutdown sent them SIGTERM,
# and both ignore SIGTERM (checkpointer.c, method_worker.c). The "redo started" signal that would clear
# FatalError is ignored once a shutdown is requested (postmaster.c, PMSIGNAL_RECOVERY_STARTED).
# `pg_ctl stop -m fast` times out; `-m immediate` stops it. A fast shutdown after "redo starts" ends at once.
#
#   VECBENCH_PG=~/vecbench/pg-sb bash lab/vec/pg18-shutdown-hang.sh     (as root; user vecbench runs Postgres)
#   WHEN="redo starts" ...   the control: the shutdown after redo started
#   IO=sync ...              io_method = sync (then only the checkpointer is left)
set -u
B=$(realpath ${VECBENCH_PG:-$HOME/vecbench/pg-sb})/18.7/bin
D=/root/vecbench/hang
PY=$(dirname "$0")/../../.venv/bin/python
as() { runuser -u vecbench -- "$@"; }
if [ -d /root/vecbench/hang ]; then as $B/pg_ctl -D /root/vecbench/hang -m immediate -w stop >/dev/null 2>&1; rm -rf -- /root/vecbench/hang; fi
mkdir -m 700 /root/vecbench/hang && chown vecbench /root/vecbench/hang
as $B/initdb -D $D -U bench >/dev/null || exit 1
cat >> $D/postgresql.conf <<EOF
listen_addresses = 'localhost'
port = 28971
unix_socket_directories = ''
max_wal_size = 4GB
checkpoint_timeout = 1h
restart_after_crash = on
EOF
[ -n "${IO:-}" ] && echo "io_method = $IO" >> $D/postgresql.conf
grep -E "^(shared_preload|io_method)" $D/postgresql.conf || echo "(no shared_preload_libraries; io_method default)"
as $B/pg_ctl -D $D -l $D/log -w start >/dev/null || exit 1
$PY -I - <<'EOF'
import os, signal, time, psycopg
c = psycopg.connect("host=localhost port=28971 user=bench dbname=postgres", autocommit=True)
print("io_method", c.execute("SHOW io_method").fetchone()[0])
c.execute("CREATE TABLE t AS SELECT g, repeat('x', 200) AS pad FROM generate_series(1, 2000000) g")
v = psycopg.connect("host=localhost port=28971 user=bench dbname=postgres", autocommit=True)
pid = v.execute("SELECT pg_backend_pid()").fetchone()[0]
os.kill(pid, signal.SIGKILL)
print("killed backend", pid)
EOF
PM=$(head -1 $D/postmaster.pid)
W=${WHEN:-reinitializing}
for i in $(seq 1 2000); do grep -q "$W" $D/log && break; sleep 0.005; done
kill -INT $PM
grep -q "redo starts" $D/log && echo "(redo had started before the shutdown request)"
echo "sent SIGINT (fast shutdown) to postmaster $PM after the log line: $W"
for i in $(seq 1 30); do kill -0 $PM 2>/dev/null || break; sleep 1; done
if kill -0 $PM 2>/dev/null; then
  echo "HANG: postmaster $PM still runs 30 s after the fast shutdown request; children:"
  ps --ppid $PM -o pid,stat,cmd
  timeout 20 gdb -p $PM -batch -ex "p (int)pmState" -ex "p (int)Shutdown" -ex "p (char)FatalError" 2>&1 | grep '^\$'
else
  echo "postmaster exited within $i s"
fi
grep -E "redo|shutdown|terminated|reinitializing|shut down" $D/log | cut -c1-160
as $B/pg_ctl -D $D -m immediate -w stop >/dev/null 2>&1
rm -rf -- /root/vecbench/hang
echo "cleaned up"
