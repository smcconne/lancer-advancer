#!/usr/bin/env bash
#
# Start, stop and inspect the local Lancer Advancer development server.
#
#   scripts/dev.sh start     # start in the background (writes .run/devserver.pid)
#   scripts/dev.sh stop      # stop it
#   scripts/dev.sh restart   # stop, then start
#   scripts/dev.sh status    # report whether it is running
#   scripts/dev.sh logs      # follow the server log
#
# Environment:
#   PORT           port to bind (default 8080)
#   HOST           address to bind (default 0.0.0.0)
#   STOP_TIMEOUT   seconds to wait for a graceful stop (default 10)
#
# The server runs Daphne's ASGI stack: Django's runserver hands off to daphne
# because "daphne" precedes "staticfiles" in INSTALLED_APPS, so WebSockets
# work. State lives in memory only, so stopping the server drops every room.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

RUN_DIR="${PROJECT_ROOT}/.run"
PID_FILE="${RUN_DIR}/devserver.pid"
LOG_FILE="${RUN_DIR}/devserver.log"
VENV_DIR="${PROJECT_ROOT}/.venv"
PYTHON="${VENV_DIR}/bin/python"
ENV_FILE="${PROJECT_ROOT}/.env"

PORT="${PORT:-8080}"
HOST="${HOST:-0.0.0.0}"
STOP_TIMEOUT="${STOP_TIMEOUT:-10}"

cd "${PROJECT_ROOT}"

# -- output helpers -------------------------------------------------------

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
fail() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
Start, stop and inspect the local Lancer Advancer development server.

  scripts/dev.sh start     start in the background (writes .run/devserver.pid)
  scripts/dev.sh stop      stop it
  scripts/dev.sh restart   stop, then start
  scripts/dev.sh status    report whether it is running
  scripts/dev.sh logs      follow the server log

Environment:
  PORT           port to bind (default 8080)
  HOST           address to bind (default 0.0.0.0)
  STOP_TIMEOUT   seconds to wait for a graceful stop (default 10)
EOF
}

# -- environment helpers ---------------------------------------------------

# Read a key from .env without sourcing the file.
read_env_value() {
    local key="$1" file="$2" line value
    [[ -f "${file}" ]] || return 0
    line="$(grep -E "^[[:space:]]*${key}=" "${file}" | tail -n 1 || true)"
    [[ -n "${line}" ]] || return 0
    value="${line#*=}"
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
    printf '%s' "${value}"
}

# The local origins must be trusted by Django's CSRF middleware. Merge them
# with whatever the project already trusts so custom origins survive.
csrf_origins() {
    local port="$1" configured
    configured="$(read_env_value DJANGO_CSRF_TRUSTED_ORIGINS "${ENV_FILE}")"
    {
        printf 'http://localhost:%s' "${port}"
        printf ',http://127.0.0.1:%s' "${port}"
        [[ -n "${configured}" ]] && printf ',%s' "${configured}"
    } | tr ',' '\n' | awk 'NF && !seen[$0]++' | paste -sd, -
}

# -- virtualenv -----------------------------------------------------------

ensure_venv() {
    if [[ ! -x "${PYTHON}" ]]; then
        info "Creating virtualenv at .venv"
        python3 -m venv "${VENV_DIR}" || fail "could not create the virtualenv"
    fi
    if ! "${PYTHON}" -c "import django, channels, daphne, whitenoise" >/dev/null 2>&1; then
        info "Installing Python dependencies"
        "${PYTHON}" -m pip install --quiet --upgrade pip || true
        "${PYTHON}" -m pip install --quiet -r "${PROJECT_ROOT}/requirements.txt" \
            || fail "could not install the dependencies"
    fi
}

# -- process helpers ------------------------------------------------------

# The recorded pid is only trusted when it still belongs to our server.
running_pid() {
    local pid cmdline
    [[ -f "${PID_FILE}" ]] || return 1
    pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
    [[ -n "${pid}" ]] || return 1
    [[ -d "/proc/${pid}" ]] || return 1
    cmdline="$(tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null || true)"
    [[ "${cmdline}" == *"manage.py"* ]] || return 1
    printf '%s' "${pid}"
}

server_url() { printf 'http://localhost:%s' "${PORT}"; }

# Poll the port until the server answers or the deadline passes.
wait_for_server() {
    local deadline=$((SECONDS + 45))
    while (( SECONDS < deadline )); do
        if curl --silent --fail --max-time 2 --output /dev/null \
            "http://127.0.0.1:${PORT}/" 2>/dev/null; then
            return 0
        fi
        running_pid >/dev/null || return 1
        sleep 0.5
    done
    return 1
}

# -- commands -------------------------------------------------------------

cmd_start() {
    local pid
    if pid="$(running_pid)"; then
        info "Already running (pid ${pid}) on $(server_url)"
        return 0
    fi
    # A stale pid file would block a clean start.
    rm -f "${PID_FILE}"

    ensure_venv

    if [[ ! -f "${ENV_FILE}" ]]; then
        info "Creating .env from .env.example"
        cp "${PROJECT_ROOT}/.env.example" "${ENV_FILE}"
    fi

    mkdir -p "${RUN_DIR}"
    : > "${LOG_FILE}"

    info "Running Django checks"
    "${PYTHON}" manage.py check || fail "Django checks failed"

    # The dev server always runs with DEBUG on: static files are then served
    # straight from the source tree and the build id tracks template edits.
    export DJANGO_DEBUG=true
    export DJANGO_CSRF_TRUSTED_ORIGINS="$(csrf_origins "${PORT}")"

    local -a cmd=("${PYTHON}" manage.py runserver "${HOST}:${PORT}")
    info "Starting on ${HOST}:${PORT}"

    # setsid detaches the server from this shell and gives it its own
    # process group, so stopping it also stops Django's reloader child.
    # The inner shell records its own pid, which stays valid after exec.
    if command -v setsid >/dev/null 2>&1; then
        setsid bash -c '
            echo $$ > "$1"
            shift
            exec "$@"
        ' _ "${PID_FILE}" "${cmd[@]}" >>"${LOG_FILE}" 2>&1 </dev/null &
    else
        warn "setsid not found; the server will share this shell's process group"
        bash -c '
            echo $$ > "$1"
            shift
            exec "$@"
        ' _ "${PID_FILE}" "${cmd[@]}" >>"${LOG_FILE}" 2>&1 </dev/null &
    fi

    if ! wait_for_server; then
        fail "the server did not come up; last log lines:
$(tail -n 20 "${LOG_FILE}" 2>/dev/null || true)"
    fi

    pid="$(running_pid || true)"
    info "Running at $(server_url) (pid ${pid:-unknown})"
    info "Log: ${LOG_FILE}"
}

cmd_stop() {
    local pid
    if ! pid="$(running_pid)"; then
        info "Not running"
        rm -f "${PID_FILE}"
        return 0
    fi

    info "Stopping pid ${pid}"
    # Signal the whole process group: runserver's reloader is a child of the
    # recorded pid and would otherwise survive.
    kill -TERM -- "-${pid}" 2>/dev/null || kill -TERM "${pid}" 2>/dev/null || true

    local deadline=$((SECONDS + STOP_TIMEOUT))
    while (( SECONDS < deadline )); do
        if ! running_pid >/dev/null; then
            rm -f "${PID_FILE}"
            info "Stopped"
            return 0
        fi
        sleep 0.25
    done

    warn "Still running after ${STOP_TIMEOUT}s; sending SIGKILL"
    kill -KILL -- "-${pid}" 2>/dev/null || kill -KILL "${pid}" 2>/dev/null || true
    sleep 0.5
    rm -f "${PID_FILE}"
    info "Stopped"
}

cmd_status() {
    local pid
    if pid="$(running_pid)"; then
        info "Running at $(server_url) (pid ${pid})"
        printf '     log: %s\n' "${LOG_FILE}"
    else
        info "Not running"
        rm -f "${PID_FILE}"
    fi
}

cmd_logs() {
    [[ -f "${LOG_FILE}" ]] || fail "no log file yet at ${LOG_FILE}"
    tail -n 100 -f "${LOG_FILE}"
}

main() {
    local command="${1:-start}"
    case "${command}" in
        start)   cmd_start ;;
        stop)    cmd_stop ;;
        restart) cmd_stop; cmd_start ;;
        status)  cmd_status ;;
        logs)    cmd_logs ;;
        -h|--help|help) usage ;;
        *) usage >&2; fail "unknown command: ${command}" ;;
    esac
}

main "$@"
