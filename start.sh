#!/usr/bin/env bash
# fusion-drawing-parser service lifecycle: start|stop|restart|status
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_NAME="fusion-drawing-parser"
DEFAULT_PORT=11491
PORT="${FUSION_DRAWING_PARSER_PORT:-$DEFAULT_PORT}"
HOST="${FUSION_DRAWING_PARSER_HOST:-127.0.0.1}"
PID_FILE="$SCRIPT_DIR/.fusion-drawing-parser.pid"
LOG_DIR="$SCRIPT_DIR/logs"

if [[ -f "$SCRIPT_DIR/../../.venv/bin/activate" ]]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/../../.venv/bin/activate"
elif [[ -f "$HOME/fusion/.venv/bin/activate" ]]; then
    # shellcheck disable=SC1091
    source "$HOME/fusion/.venv/bin/activate"
else
    echo "ERROR: monorepo .venv not found" >&2
    exit 1
fi

pid_alive() {
    [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

do_start() {
    if pid_alive; then
        echo "$PROJECT_NAME already running (pid $(cat "$PID_FILE"))"
        return 0
    fi
    mkdir -p "$LOG_DIR"
    nohup python3 -m fusion_drawing_parser.api.app >> "$LOG_DIR/stdout.log" 2>&1 &
    echo $! > "$PID_FILE"
    echo "$PROJECT_NAME starting on $HOST:$PORT (pid $(cat "$PID_FILE"))"
}

do_stop() {
    if ! pid_alive; then
        echo "$PROJECT_NAME not running"
        rm -f "$PID_FILE"
        return 0
    fi
    local pid
    pid="$(cat "$PID_FILE")"
    echo "stopping $PROJECT_NAME (pid $pid)..."
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 35); do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "graceful stop timed out, sending SIGKILL" >&2
        kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
    echo "$PROJECT_NAME stopped"
}

do_status() {
    if pid_alive; then
        echo "$PROJECT_NAME running (pid $(cat "$PID_FILE"))"
        curl -fsS "http://$HOST:$PORT/health" && echo
    else
        echo "$PROJECT_NAME not running"
        return 1
    fi
}

case "${1:-start}" in
    start) do_start ;;
    stop) do_stop ;;
    restart) do_stop; do_start ;;
    status) do_status ;;
    *) echo "usage: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac
