#!/usr/bin/env bash
#
# AItrain — OpenCenter Training Lab launcher.
#
#   ./start.sh              run in the foreground (Ctrl-C to stop)
#   ./start.sh --daemon     run detached, write a pidfile and a log
#   ./start.sh --restart    stop whatever is running, start a fresh daemon
#   ./start.sh --stop       stop the detached instance
#   ./start.sh --status     report whether it is running and on which port
#   ./start.sh --test       run the test suite in the same venv and exit
#
# Everything is overridable by environment variable; the defaults are the safe
# ones. Nothing this script creates is written inside the repository, so a
# secret key or a learner's workspace can never end up in a commit.
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ── Configuration ───────────────────────────────────────────────────────────
AITRAIN_HOST="${AITRAIN_HOST:-127.0.0.1}"
AITRAIN_PORT="${AITRAIN_PORT:-5003}"
AITRAIN_HTTPS="${AITRAIN_HTTPS:-0}"

# State lives outside the checkout. XDG_STATE_HOME if the user set one.
STATE_DIR="${AITRAIN_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/aitrain}"
VENV_DIR="${AITRAIN_VENV:-$SCRIPT_DIR/.venv}"
PIDFILE="$STATE_DIR/aitrain.pid"
LOGFILE="${AITRAIN_LOG:-$STATE_DIR/aitrain.log}"
SECRET_FILE="$STATE_DIR/secret_key"
PYTHON_BIN="${PYTHON_BIN:-python3}"

say()  { printf '[aitrain] %s\n' "$*"; }
die()  { printf '[aitrain] error: %s\n' "$*" >&2; exit 1; }
warn() { printf '[aitrain] warning: %s\n' "$*" >&2; }

# ── Sub-commands that do not need the app running ───────────────────────────
running_pid() {
  [[ -f "$PIDFILE" ]] || return 1
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  printf '%s' "$pid"
}

cmd_stop() {
  local pid
  if ! pid="$(running_pid)"; then
    rm -f "$PIDFILE"
    say "not running"
    return 0
  fi
  say "stopping pid $pid"
  kill "$pid" 2>/dev/null || true
  # Lab commands are children of the app; give them a moment to be reaped
  # before escalating, so a learner's kubectl is not orphaned.
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then
    warn "did not exit on SIGTERM; sending SIGKILL"
    kill -9 "$pid" 2>/dev/null || true
  fi
  rm -f "$PIDFILE"
  say "stopped"
}

cmd_status() {
  local pid
  if pid="$(running_pid)"; then
    say "running (pid $pid) on http://$AITRAIN_HOST:$AITRAIN_PORT"
    say "log: $LOGFILE"
    return 0
  fi
  say "not running"
  return 1
}

# ── Environment setup ───────────────────────────────────────────────────────
setup_state_dir() {
  mkdir -p "$STATE_DIR"
  chmod 0700 "$STATE_DIR"
}

setup_venv() {
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "$PYTHON_BIN not found on PATH"
    say "creating virtualenv at $VENV_DIR"
    "$PYTHON_BIN" -m venv "$VENV_DIR" \
      || die "could not create a virtualenv (on Debian/Ubuntu: apt install python3-venv)"
  fi
  PY="$VENV_DIR/bin/python"

  # Only reinstall when requirements.txt has changed since the last successful
  # install, so a normal start does not pay for a pip resolve every time.
  local stamp="$VENV_DIR/.requirements.sha256"
  local want
  want="$("$PY" - <<'EOF'
import hashlib, pathlib
print(hashlib.sha256(pathlib.Path("requirements.txt").read_bytes()).hexdigest())
EOF
)"
  if [[ ! -f "$stamp" || "$(cat "$stamp")" != "$want" ]]; then
    say "installing dependencies"
    "$PY" -m pip install --quiet --upgrade pip
    "$PY" -m pip install --quiet -r requirements.txt
    printf '%s' "$want" > "$stamp"
  fi
}

# The session cookie signs who a learner is. Without a stable key every restart
# logs everyone out; with a key committed to the repo anyone holding the repo
# can forge a session. So: generate once, 0600, outside the checkout.
setup_secret() {
  if [[ -n "${FLASK_SECRET_KEY:-}" ]]; then
    return 0
  fi
  if [[ ! -s "$SECRET_FILE" ]]; then
    say "generating a session secret at $SECRET_FILE"
    ( umask 077; "$PY" -c 'import secrets; print(secrets.token_hex(32))' > "$SECRET_FILE" )
  fi
  chmod 0600 "$SECRET_FILE"
  FLASK_SECRET_KEY="$(cat "$SECRET_FILE")"
  export FLASK_SECRET_KEY
}

# Per-learner lab HOMEs. Default them under the state dir rather than letting
# the app fall back to a temp dir, so a restart does not lose a learner's
# cluster blueprints and GitOps repo mid-session.
setup_lab_base() {
  export OPENCENTER_TRAINING_LAB_BASE="${OPENCENTER_TRAINING_LAB_BASE:-$STATE_DIR/labs}"
  mkdir -p "$OPENCENTER_TRAINING_LAB_BASE"
  chmod 0700 "$OPENCENTER_TRAINING_LAB_BASE"
}

preflight() {
  [[ -f app.py ]] || die "app.py not found in $SCRIPT_DIR"

  # Binding anywhere but loopback exposes the lab command runner to the
  # network. That is a supported deployment, but only behind the SSO proxy the
  # app expects — say so rather than letting it happen quietly.
  if [[ "$AITRAIN_HOST" != "127.0.0.1" && "$AITRAIN_HOST" != "localhost" && "$AITRAIN_HOST" != "::1" ]]; then
    warn "binding to $AITRAIN_HOST — this exposes the lab beyond this machine."
    warn "Put an identity-aware proxy (oauth2-proxy / IdP ingress) in front and set"
    warn "OPENCENTER_TRUST_SSO_HEADERS=1, AITRAIN_HTTPS=1 and OPENCENTER_SSO_LOGIN_URL."
    if [[ "$AITRAIN_HTTPS" != "1" ]]; then
      warn "AITRAIN_HTTPS is not 1, so the session cookie will NOT be marked Secure."
    fi
  fi

  # Already up is a normal thing to walk into, not a failure to debug — say
  # what is running and what the three ways forward are.
  if pid="$(running_pid)"; then
    say "already running detached (pid $pid) on http://$AITRAIN_HOST:$AITRAIN_PORT"
    say "  ./start.sh --status    where it is and which log it writes"
    say "  ./start.sh --restart   stop it and start a fresh daemon"
    say "  ./start.sh --stop      stop it, then ./start.sh to run in this shell"
    exit 1
  fi

  # A stale process from an earlier run holding the port produces a confusing
  # traceback; name the problem instead.
  if "$PY" - "$AITRAIN_HOST" "$AITRAIN_PORT" <<'EOF'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
s = socket.socket()
s.settimeout(0.5)
sys.exit(0 if s.connect_ex((host, port)) == 0 else 1)
EOF
  then
    die "port $AITRAIN_PORT on $AITRAIN_HOST is already in use"
  fi
}

export AITRAIN_HOST AITRAIN_PORT AITRAIN_HTTPS

# ── Dispatch ────────────────────────────────────────────────────────────────
usage() {
  cat <<USAGE
AItrain — OpenCenter Training Lab launcher.

  ./start.sh              run in the foreground (Ctrl-C to stop)
  ./start.sh --daemon     run detached, write a pidfile and a log
  ./start.sh --restart    stop whatever is running, start a fresh daemon
  ./start.sh --stop       stop the detached instance
  ./start.sh --status     report whether it is running and on which port
  ./start.sh --test       run the test suite in the same venv and exit

Serves http://\$AITRAIN_HOST:\$AITRAIN_PORT (default 127.0.0.1:5003).
State — session secret, pidfile, log, learner workspaces — lives in
\$AITRAIN_STATE_DIR (default ~/.local/state/aitrain), never in the checkout.
See the README for the full environment variable table.
USAGE
}

MODE="foreground"
case "${1:-}" in
  --stop)      setup_state_dir; cmd_stop; exit 0 ;;
  --status)    setup_state_dir; cmd_status; exit $? ;;
  --restart|-r) setup_state_dir; cmd_stop; MODE="daemon" ;;
  --daemon|-d) MODE="daemon" ;;
  --test)      MODE="test" ;;
  --help|-h)   usage; exit 0 ;;
  "")          ;;
  *)           die "unknown option '$1' (try --help)" ;;
esac

setup_state_dir
setup_venv

if [[ "$MODE" == "test" ]]; then
  say "running tests"
  "$PY" -m pip install --quiet pytest
  exec "$PY" -m pytest tests/ -q
fi

setup_secret
setup_lab_base
preflight

if [[ "$MODE" == "daemon" ]]; then
  say "starting detached on http://$AITRAIN_HOST:$AITRAIN_PORT"
  nohup "$PY" app.py >> "$LOGFILE" 2>&1 &
  echo $! > "$PIDFILE"
  sleep 1
  if ! running_pid >/dev/null; then
    rm -f "$PIDFILE"
    die "failed to start; last lines of $LOGFILE:$(printf '\n')$(tail -n 20 "$LOGFILE" 2>/dev/null)"
  fi
  say "started (pid $(cat "$PIDFILE")) — log: $LOGFILE"
  say "stop it with: ./start.sh --stop"
  exit 0
fi

say "starting on http://$AITRAIN_HOST:$AITRAIN_PORT  (Ctrl-C to stop)"
say "lab workspaces: $OPENCENTER_TRAINING_LAB_BASE"
exec "$PY" app.py
