#!/usr/bin/env bash
# Install lighter-bot on a Linux host: venv + requirements + keyless signer check + offline tests (+ systemd units).
#   sudo useradd --system --create-home --home-dir /opt/lighter-bot --shell /usr/sbin/nologin lbot   (once)
#   copy or `git clone` the repo to /opt/lighter-bot, owned by lbot
#   sudo -u lbot /opt/lighter-bot/deploy/linux/install.sh            # venv + tests
#   sudo        /opt/lighter-bot/deploy/linux/install.sh --units     # also installs the systemd units (does NOT start them)
# Starts nothing, creates no .env, places no orders, touches no keys.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UNITS=0
for a in "$@"; do
  case "$a" in
    --units) UNITS=1 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
  esac
done

PYBIN="${PYTHON:-}"
if [ -z "$PYBIN" ]; then
  for c in python3.12 python3.13 python3.11 python3; do
    if command -v "$c" >/dev/null 2>&1; then PYBIN="$c"; break; fi
  done
fi
[ -n "$PYBIN" ] || { echo "no python3 found (need 3.11+; 3.12 is what CI tests)" >&2; exit 1; }
"$PYBIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "python 3.11+ required" >&2; exit 1; }

if [ "$UNITS" = 1 ]; then
  [ "$(id -u)" = 0 ] || { echo "--units needs root (writes /etc/systemd/system)" >&2; exit 1; }
  [ "$APP_DIR" = "/opt/lighter-bot" ] || echo "WARNING: the units point at /opt/lighter-bot but this checkout is $APP_DIR"
  install -m 0644 "$APP_DIR"/deploy/linux/lbot-mm@.service "$APP_DIR"/deploy/linux/lbot-dn@.service "$APP_DIR"/deploy/linux/lbot-notify@.service /etc/systemd/system/
  systemctl daemon-reload
  echo "units installed (not started). Next: put .env in $APP_DIR (chmod 600, owner lbot), then see deploy/linux/README.md"
  exit 0
fi

cd "$APP_DIR"
[ -d .venv ] || "$PYBIN" -m venv .venv
.venv/bin/python -m pip install --upgrade pip >/dev/null
.venv/bin/python -m pip install -r requirements.txt
echo "--- keyless signer check"
.venv/bin/python tools/check_signer.py
echo "--- offline tests"
.venv/bin/python -m pytest -q -p no:cacheprovider
mkdir -p logs state
chmod 700 logs state 2>/dev/null || true
echo "OK. Next: create .env (chmod 600), run '.venv/bin/python -m lbot.alerts test', then 'sudo $APP_DIR/deploy/linux/install.sh --units'."
