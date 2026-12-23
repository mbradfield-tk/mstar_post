#!/usr/bin/env bash
# Re-install only the root-owned helpers and the task commands of helper.conf after a code
# update (run as root). The service picks them up at once.
set -euo pipefail
APP=$(cd "$(dirname "$0")/.." && pwd)
LIBEXEC=/usr/local/libexec/mstar_post
[[ $(id -u) -eq 0 ]] || { echo "run as root (sudo $0)" >&2; exit 1; }
install -d -m 755 "$LIBEXEC"
install -o root -g root -m 755 "$APP/deploy/helpers/fs_helper.py" "$LIBEXEC/fs"
install -o root -g root -m 755 "$APP/deploy/helpers/run_helper.py" "$LIBEXEC/run"
install -o root -g root -m 755 "$APP/deploy/helpers/auth_helper.py" "$LIBEXEC/auth"
echo "helpers updated in $LIBEXEC"
# the task commands the job launcher accepts (a new calculation needs its entry); the roots
# chosen at installation are kept
CONF=/etc/mstar_post/helper.conf
if [[ -f "$CONF" ]]; then
  python3 "$APP/deploy/helper_conf.py" "$CONF" > "$CONF.tmp"
  chmod 644 "$CONF.tmp"
  mv "$CONF.tmp" "$CONF"
  echo "task commands updated in $CONF"
fi
