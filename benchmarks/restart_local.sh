#!/bin/sh
# Restart a local benchmark API and PostgreSQL, for `benchmarks/seek.py --restart-command`.
#
# Stops the API, restarts PostgreSQL with `pg_ctl restart` (emptying its shared
# buffers), and starts the API again as one uvicorn process. seek.py then waits
# for /health/ready. The API inherits this script's environment, so export
# ANVIL_DATABASE_URL, ANVIL_CURSOR_SECRET and PYTHONPATH before running seek.py.
#
# Settings, from the environment:
#   ANVIL_BENCH_PGDATA        PostgreSQL data directory (required)
#   ANVIL_BENCH_PG_BIN        directory holding pg_ctl (default: pg_ctl on PATH)
#   ANVIL_BENCH_PG_OS_USER    run pg_ctl as this OS user through su (default: the current user)
#   ANVIL_BENCH_API_PORT      API port (default 8080)
#   ANVIL_BENCH_API_PIDFILE   where the API's process id is kept (required)
#   ANVIL_BENCH_API_LOG       API log file (default /dev/null)
#   ANVIL_BENCH_PYTHON        interpreter that has the server installed (default python)
#   ANVIL_BENCH_DROP_CACHES   1 to drop the OS page cache too; fails where that is not allowed
set -eu

: "${ANVIL_BENCH_PGDATA:?Set ANVIL_BENCH_PGDATA}"
: "${ANVIL_BENCH_API_PIDFILE:?Set ANVIL_BENCH_API_PIDFILE}"
port="${ANVIL_BENCH_API_PORT:-8080}"
log="${ANVIL_BENCH_API_LOG:-/dev/null}"
python="${ANVIL_BENCH_PYTHON:-python}"
pg_ctl="pg_ctl"
if [ -n "${ANVIL_BENCH_PG_BIN:-}" ]; then
    pg_ctl="$ANVIL_BENCH_PG_BIN/pg_ctl"
fi

# 1. Stop the API this script started last, and wait until it has exited.
if [ -f "$ANVIL_BENCH_API_PIDFILE" ]; then
    pid=$(cat "$ANVIL_BENCH_API_PIDFILE")
    # Only stop the process if it is still the API this script started: a stale
    # pid file can name a pid the system has since given to something else.
    if tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q "uvicorn anvil_server.app:app" \
        && kill "$pid" 2>/dev/null; then
        for _ in $(seq 600); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.05
        done
        if kill -0 "$pid" 2>/dev/null; then
            echo "restart_local.sh: API pid $pid did not exit within 30 s" >&2
            exit 1
        fi
    fi
    rm -f "$ANVIL_BENCH_API_PIDFILE"
fi

# 2. Restart PostgreSQL; a fast shutdown discards its shared buffers.
if [ -n "${ANVIL_BENCH_PG_OS_USER:-}" ]; then
    su "$ANVIL_BENCH_PG_OS_USER" -s /bin/sh -c \
        "'$pg_ctl' restart -D '$ANVIL_BENCH_PGDATA' -m fast -w -s" >/dev/null
else
    "$pg_ctl" restart -D "$ANVIL_BENCH_PGDATA" -m fast -w -s >/dev/null
fi

# 3. Optionally drop the OS page cache, so events are read from disk.
if [ "${ANVIL_BENCH_DROP_CACHES:-0}" = "1" ]; then
    sync
    echo 3 > /proc/sys/vm/drop_caches
fi

# 4. Start a new API process; seek.py waits for /health/ready.
nohup "$python" -m uvicorn anvil_server.app:app --host 127.0.0.1 --port "$port" \
    --workers 1 --no-access-log >>"$log" 2>&1 &
echo $! > "$ANVIL_BENCH_API_PIDFILE"
