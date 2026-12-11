#!/usr/bin/env bash
# Start M-Star Post (serves the built UI from frontend/dist).
# Personal use: HOST=127.0.0.1 (default) behind an SSH tunnel, `ssh -L 5045:localhost:5045 <server>`.
# Hosted service: deploy/install.sh + systemd runs this as mstar_user with HOST=0.0.0.0;
# guests may view, server accounts log in (tunnel or password). See LAUNCH.md.
# UI development: also run `npm run dev` in frontend/ (http://localhost:5180).
# Settings (env): MSTAR_POST_ROOTS=/data:/data2  MSTAR_POST_DATA=/data/mstar/mstar_post_data
#                 MSTAR_POST_MAX_JOBS=1  MSTAR_POST_ADMINS=  MSTAR_POST_HELPER_DIR=/usr/local/libexec/mstar_post
set -euo pipefail
cd "$(dirname "$0")"

# A manual invocation must not compete with systemd's automatic restart.
if [[ "${SYSTEMD_EXEC_PID:-}" != "$$" ]] && command -v systemctl >/dev/null \
    && systemctl is-active --quiet mstar-post.service; then
  if (( $# )) || [[ -n "${HOST:-}${PORT:-}${PYTHON:-}" ]] || [[ -n "$(compgen -A variable MSTAR_POST_ || true)" ]]; then
    echo "The hosted service is active; run ./run.sh without server overrides to restart it." >&2
    exit 1
  fi
  echo "Restarting the hosted M-Star Post service (running jobs will be interrupted)."
  if [[ -n "${SUDO_ASKPASS:-}" ]]; then
    sudo -A systemctl restart mstar-post.service
  elif ! systemctl restart mstar-post.service; then
    echo "Service restart failed. Check the error above; administrator authorization may be required. Alternatively, configure SUDO_ASKPASS and try again." >&2
    exit 1
  fi
  systemctl is-active --quiet mstar-post.service || { echo "Service failed to start; check systemctl status mstar-post." >&2; exit 1; }
  exit 0
fi

if [[ ! -f frontend/dist/index.html ]]; then
  (cd frontend && npm install --no-audit --no-fund && npm run build)
fi
cd backend

# Only stop this account's matching personal server, never an unrelated port or application.
if [[ "${SYSTEMD_EXEC_PID:-}" != "$$" ]]; then
  requested_port="${PORT:-5045}"
  opts=("$@")
  for ((i = 0; i < ${#opts[@]}; i++)); do
    case "${opts[i]}" in
      --port) ((i += 1)); requested_port="${opts[i]:-}" ;;
      --port=*) requested_port="${opts[i]#--port=}" ;;
    esac
  done
  if [[ ! "$requested_port" =~ ^[0-9]+$ ]]; then
    echo "Invalid server port: $requested_port" >&2
    exit 1
  fi
  for proc in /proc/[0-9]*; do
    [[ -O "$proc" && "$(readlink "$proc/cwd" 2>/dev/null || true)" == "$(pwd -P)" ]] || continue
    args=()
    mapfile -d '' -t args < "$proc/cmdline" 2>/dev/null || continue
    [[ "${args[1]:-}" == "-m" && "${args[2]:-}" == "uvicorn" && "${args[3]:-}" == "app.main:app" ]] || continue
    port=""
    for ((i = 4; i < ${#args[@]}; i++)); do
      case "${args[i]}" in
        --port) ((i += 1)); port="${args[i]:-}" ;;
        --port=*) port="${args[i]#--port=}" ;;
      esac
    done
    [[ "$port" == "$requested_port" ]] || continue
    pid="${proc##*/}"
    echo "Stopping personal M-Star Post instance $pid on port $port (running jobs will be interrupted)."
    kill "$pid" || { echo "Could not stop instance $pid." >&2; exit 1; }
    for ((i = 0; i < 300; i++)); do
      kill -0 "$pid" 2>/dev/null || break
      current=()
      mapfile -d '' -t current < "$proc/cmdline" 2>/dev/null || break
      [[ "${current[1]:-}" == "-m" && "${current[2]:-}" == "uvicorn" && "${current[3]:-}" == "app.main:app" ]] || break
      sleep 0.1
    done
    if (( i == 300 )); then
      echo "Instance $pid did not stop; refusing to start another." >&2
      exit 1
    fi
  done
fi
exec "${PYTHON:-python3}" -m uvicorn app.main:app --host "${HOST:-127.0.0.1}" --port "${PORT:-5045}" "$@"
