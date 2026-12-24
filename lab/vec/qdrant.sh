#!/bin/sh
# Starts or stops a Qdrant server for qdrantbench.py: on loopback only (HTTP 6333, gRPC 6334), with
# telemetry off, its storage at QDRANT_STORAGE. QDRANT_BIN is the server binary; QDRANT_CONF is a
# directory holding config/config.yaml (the source tree's defaults: the binary reads them from the
# directory it starts in). Settings not named here are Qdrant's defaults.
#
# RUN_MODE is production, as in Qdrant's own Docker image. Until 2026-12-24 this script did not set it, and the
# server then takes config/development.yaml too, if it is there: debug logs, an audit line for each request, every
# feature flag, 4 search threads (JOURNAL P158). QDRANT_MODE=development gives that again, for the comparison.
#
#   QDRANT_BIN=... QDRANT_CONF=... QDRANT_STORAGE=... sh lab/vec/qdrant.sh start|stop|status
set -e
: "${QDRANT_BIN:?set QDRANT_BIN}" "${QDRANT_CONF:?set QDRANT_CONF}" "${QDRANT_STORAGE:?set QDRANT_STORAGE}"
LOGF=${QDRANT_LOG:-$QDRANT_STORAGE.log}
case "$1" in
  start)
    mkdir -p "$QDRANT_STORAGE"
    cd "$QDRANT_CONF"
    RUN_MODE="${QDRANT_MODE:-production}" QDRANT__SERVICE__HOST=127.0.0.1 QDRANT__SERVICE__HTTP_PORT=6333 QDRANT__SERVICE__GRPC_PORT=6334 \
    QDRANT__STORAGE__STORAGE_PATH="$QDRANT_STORAGE" QDRANT__STORAGE__SNAPSHOTS_PATH="$QDRANT_STORAGE/snapshots" \
    QDRANT__TELEMETRY_DISABLED=true QDRANT__CLUSTER__ENABLED=false \
      nohup "$QDRANT_BIN" --disable-telemetry > "$LOGF" 2>&1 &
    echo $! > "$QDRANT_STORAGE.pid"
    for i in $(seq 1 60); do
      if curl -sf http://127.0.0.1:6333/readyz >/dev/null 2>&1; then echo "qdrant ready (pid $(cat "$QDRANT_STORAGE.pid"))"; exit 0; fi
      sleep 1
    done
    echo "qdrant did not start; see $LOGF" >&2; exit 1 ;;
  stop)
    [ -f "$QDRANT_STORAGE.pid" ] && kill "$(cat "$QDRANT_STORAGE.pid")" 2>/dev/null || true
    for i in $(seq 1 60); do
      kill -0 "$(cat "$QDRANT_STORAGE.pid" 2>/dev/null)" 2>/dev/null || { rm -f "$QDRANT_STORAGE.pid"; echo stopped; exit 0; }
      sleep 1
    done
    echo "qdrant still running" >&2; exit 1 ;;
  status)
    curl -sf http://127.0.0.1:6333/ && echo ;;
  *) echo "usage: $0 start|stop|status" >&2; exit 1 ;;
esac
