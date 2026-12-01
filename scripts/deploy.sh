#!/usr/bin/env bash
#
# Deploy Lancer Advancer to Fly.io.
#
#   scripts/deploy.sh              # build and deploy, then check the app
#   scripts/deploy.sh --skip-tests # deploy without running the test suite
#   scripts/deploy.sh --dry-run    # print what would happen, change nothing
#
# Environment:
#   FLY_APP        app to deploy (default: read from fly.toml)
#   FLY_REGION     region to deploy to (default: fly.toml's primary_region)
#
# Notes:
#   * The Dockerfile runs collectstatic at image build time, so hashed
#     static assets ship with the image and WhiteNoise serves them.
#   * The deployment MUST stay at one instance. Rooms and the channel layer
#     live in process memory, so a second instance cannot see the first
#     one's games and clients would split across two servers.
#   * Deploying restarts the process, which drops every in-flight room.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

VENV_DIR="${PROJECT_ROOT}/.venv"
PYTHON="${VENV_DIR}/bin/python"
FLY_TOML="${PROJECT_ROOT}/fly.toml"

SKIP_TESTS=0
DRY_RUN=0

cd "${PROJECT_ROOT}"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
fail() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '3,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# Read a key from fly.toml (simple `key = 'value'` lines).
fly_toml_value() {
    local key="$1" value
    value="$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "${FLY_TOML}" \
        | head -n 1 | cut -d= -f2- | sed -e "s/^[[:space:]]*//" -e "s/[[:space:]]*$//" \
        -e "s/^['\"]//" -e "s/['\"]$//")"
    printf '%s' "${value}"
}

# -- arguments ------------------------------------------------------------

while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-tests) SKIP_TESTS=1; shift ;;
        --dry-run)    DRY_RUN=1; shift ;;
        -h|--help)    usage; exit 0 ;;
        *) usage >&2; fail "unknown argument: $1" ;;
    esac
done

# -- prerequisites --------------------------------------------------------

[[ -f "${FLY_TOML}" ]] || fail "fly.toml not found at ${FLY_TOML}"

APP="${FLY_APP:-$(fly_toml_value app)}"
[[ -n "${APP}" ]] || fail "could not determine the app name; set FLY_APP or add app = '...' to fly.toml"

REGION="${FLY_REGION:-$(fly_toml_value primary_region)}"

# -- preflight ------------------------------------------------------------

if [[ "${DRY_RUN}" -eq 1 ]]; then
    info "Dry run: would deploy app '${APP}'${REGION:+ (primary region ${REGION})}"
    info "Dry run: would run flyctl deploy --app ${APP} --wait-timeout 300"
    info "Dry run: would run manage.py check and manage.py test first"
    exit 0
fi

command -v flyctl >/dev/null 2>&1 || command -v fly >/dev/null 2>&1 \
    || fail "flyctl not found. Install it with:
  curl -L https://fly.io/install.sh | sh"

FLY="$(command -v flyctl 2>/dev/null || command -v fly)"

info "Checking Fly.io login"
"${FLY}" auth whoami >/dev/null 2>&1 \
    || fail "not logged in to Fly.io. Run: ${FLY} auth login"

info "App: ${APP}${REGION:+  Region: ${REGION}}"

# fly.toml carries paths from an older image layout ("/code"). The Dockerfile
# now uses /app, so point out any mismatch rather than shipping it silently.
IMAGE_ROOT="$(grep -E '^[[:space:]]*WORKDIR[[:space:]]+' "${PROJECT_ROOT}/Dockerfile" \
    | head -n 1 | awk '{print $2}' || true)"
if [[ -n "${IMAGE_ROOT}" ]]; then
    STALE_PATHS="$(grep -oE "'/code[^']*'" "${FLY_TOML}" | tr -d "'" | sort -u || true)"
    if [[ -n "${STALE_PATHS}" ]]; then
        while IFS= read -r stale; do
            [[ -n "${stale}" ]] || continue
            warn "fly.toml references '${stale}' but the image uses '${IMAGE_ROOT}'."
        done <<< "${STALE_PATHS}"
    fi
fi

# DJANGO_SECRET_KEY is not in fly.toml, so without a secret the app would
# fall back to the hard-coded development default. Set a real one.
if ! "${FLY}" secrets list --app "${APP}" 2>/dev/null | grep -q '^DJANGO_SECRET_KEY'; then
    SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(64))' 2>/dev/null \
        || openssl rand -base64 48)"
    info "Setting DJANGO_SECRET_KEY secret"
    "${FLY}" secrets set --app "${APP}" "DJANGO_SECRET_KEY=${SECRET_KEY}" \
        || fail "could not set DJANGO_SECRET_KEY"
fi

# One instance only: the channel layer and every room live in process memory.
# A second instance cannot see the first one's rooms, so a player could end
# up talking to a server that does not know about their game.
MACHINES_JSON="$(mktemp)"
trap 'rm -f "${MACHINES_JSON}"' EXIT
if "${FLY}" machines list --app "${APP}" --json >"${MACHINES_JSON}" 2>/dev/null; then
    if command -v jq >/dev/null 2>&1; then
        RUNNING="$(jq '[.[] | select(.state == "started")] | length' "${MACHINES_JSON}" 2>/dev/null || echo 0)"
    else
        RUNNING="$(grep -c '"state": *"started"' "${MACHINES_JSON}" 2>/dev/null || echo 0)"
    fi
    if [[ "${RUNNING:-0}" -gt 1 ]]; then
        warn "${RUNNING} machines are running. This app must run exactly one instance."
        warn "Stop the extras with: ${FLY} machines stop --app ${APP} <machine-id>"
    fi
fi

# -- local checks ---------------------------------------------------------

if [[ ! -x "${PYTHON}" ]]; then
    info "Creating virtualenv at .venv"
    python3 -m venv "${VENV_DIR}" || fail "could not create the virtualenv"
    "${PYTHON}" -m pip install --quiet --upgrade pip || true
    "${PYTHON}" -m pip install --quiet -r "${PROJECT_ROOT}/requirements.txt" \
        || fail "could not install the dependencies"
fi

info "Running Django checks"
"${PYTHON}" manage.py check || fail "Django checks failed"

if [[ "${SKIP_TESTS}" -eq 0 ]]; then
    info "Running the test suite"
    "${PYTHON}" manage.py test || fail "tests failed; not deploying"
else
    warn "Skipping the test suite (--skip-tests)"
fi

# -- deploy ---------------------------------------------------------------

info "Deploying"
# fly.toml's primary_region already picks the region; --region is only passed
# when FLY_REGION explicitly overrides it.
DEPLOY_ARGS=(deploy --app "${APP}" --wait-timeout 300)
if [[ -n "${FLY_REGION:-}" ]]; then
    DEPLOY_ARGS+=(--region "${FLY_REGION}")
fi
"${FLY}" "${DEPLOY_ARGS[@]}" || fail "deploy failed"

# -- verify ---------------------------------------------------------------

# The host is not in fly.toml, so ask Fly for it.
HOSTNAME=""
if command -v jq >/dev/null 2>&1; then
    HOSTNAME="$("${FLY}" status --app "${APP}" --json 2>/dev/null \
        | jq -r '.Hostname // empty' 2>/dev/null || true)"
fi
if [[ -z "${HOSTNAME}" ]]; then
    HOSTNAME="$("${FLY}" status --app "${APP}" --json 2>/dev/null \
        | grep -o '"Hostname":"[^"]*"' | head -n 1 | cut -d'"' -f4 || true)"
fi
[[ -n "${HOSTNAME}" ]] || HOSTNAME="${APP}.fly.dev"
BASE_URL="https://${HOSTNAME}"

info "Waiting for ${BASE_URL}/ to respond"
PAGE=""
READY=0
for _ in $(seq 1 30); do
    if PAGE="$(curl --silent --fail --max-time 5 "${BASE_URL}/" 2>/dev/null)"; then
        READY=1
        break
    fi
    sleep 2
done

if [[ "${READY}" -ne 1 ]]; then
    warn "the app did not answer at ${BASE_URL}/ yet."
    warn "Check it with: ${FLY} logs --app ${APP}"
    exit 1
fi

# The page links to hashed asset names (collectstatic runs at image build
# time), so fetch the exact URL the page references.
info "Checking static assets"
ASSET="$(printf '%s' "${PAGE}" \
    | grep -oE '(href|src)="/static/[^"]+"' | head -n 1 | cut -d'"' -f2 || true)"
if [[ -z "${ASSET}" ]]; then
    warn "the page did not reference any static assets"
elif curl --silent --fail --max-time 10 --output /dev/null "${BASE_URL}${ASSET}" 2>/dev/null; then
    info "Static assets are being served (${ASSET})"
else
    warn "could not fetch ${ASSET}"
    warn "The image runs collectstatic at build time; check that the build succeeded."
fi

info "Deployed: ${BASE_URL}/"
info "Note: the restart dropped every in-flight room."
