#!/usr/bin/env bash
# FreePi bridge + JWT failover installer for Debian 12 (bookworm).
# Run as root from the extracted bundle: bash deploy/debian12/install.sh
set -Eeuo pipefail

APP_DIR="/opt/freepi-bridge"
UNIT_DIR="/etc/systemd/system"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd -- "$SCRIPT_DIR/../.." && pwd)"

say() { printf '[freepi] %s\n' "$*"; }
die() { printf '[freepi] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || die "run as root (sudo bash deploy/debian12/install.sh)"
[[ -f "$SOURCE_DIR/rotate_freepi.py" && -f "$SOURCE_DIR/docker-compose.yml" && -d "$SOURCE_DIR/src" ]] \
  || die "run this script from the freepi-bridge project tree"
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  [[ "${ID:-}" == "debian" && "${VERSION_ID:-}" == "12" ]] \
    || say "warning: this installer targets Debian 12; detected ${PRETTY_NAME:-unknown}"
fi

command -v python3 >/dev/null || die "python3 is required"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "Python 3.11+ is required (Debian 12 ships 3.11)"
command -v docker >/dev/null || die "Docker is required; install docker-ce and docker-compose-plugin first"
docker compose version >/dev/null 2>&1 \
  || die "Docker Compose v2 plugin is required (package docker-compose-plugin)"
docker info >/dev/null 2>&1 || die "Docker daemon is not reachable (systemctl enable --now docker)"
command -v systemctl >/dev/null || die "systemd is required (systemctl not found)"
[[ -f "$SOURCE_DIR/deploy/debian12/bootstrap_runtime.py" ]] || die "bootstrap_runtime.py is missing from the checkout"

say "1/7 installing application files in $APP_DIR"
install -d -m 0755 "$APP_DIR"
if [[ ! -f "$APP_DIR/rotate_freepi.py" ]]; then
  cp -a "$SOURCE_DIR/." "$APP_DIR/"
elif [[ "$(realpath -- "$SOURCE_DIR")" != "$(realpath -- "$APP_DIR")" ]]; then
  # Upgrade code only. Never overwrite tokens, .env, notification state or logs.
  install -m 0755 "$SOURCE_DIR/rotate_freepi.py" "$APP_DIR/rotate_freepi.py"
  for file in docker-compose.yml Dockerfile Cargo.toml Cargo.lock .env.example README.md .gitignore; do
    if [[ -f "$SOURCE_DIR/$file" ]]; then
      install -m 0644 "$SOURCE_DIR/$file" "$APP_DIR/$file"
    fi
  done
  install -d -m 0755 "$APP_DIR/src" "$APP_DIR/tests" "$APP_DIR/deploy"
  cp -a "$SOURCE_DIR/src/." "$APP_DIR/src/"
  cp -a "$SOURCE_DIR/tests/." "$APP_DIR/tests/"
  cp -a "$SOURCE_DIR/deploy/." "$APP_DIR/deploy/"
fi
install -m 0755 "$APP_DIR/rotate_freepi.py" "$APP_DIR/rotate_freepi.py"

say "2/7 initializing runtime secrets (.env + tokens.json); existing files are preserved"
python3 "$APP_DIR/deploy/debian12/bootstrap_runtime.py" --root "$APP_DIR"

[[ -s "$APP_DIR/tokens.json" ]] || die "missing $APP_DIR/tokens.json after bootstrap"
[[ -s "$APP_DIR/.env" ]] || die "missing $APP_DIR/.env after bootstrap"
grep -q '^FREEPI_TOKEN=.\+' "$APP_DIR/.env" || die "FREEPI_TOKEN is empty in $APP_DIR/.env"
grep -q '^BRIDGE_API_KEY=.\+' "$APP_DIR/.env" || die "BRIDGE_API_KEY is empty in $APP_DIR/.env"

say "3/7 setting ownership and private file modes"
install -d -m 0700 -o 1001 -g 1001 "$APP_DIR/data"
chown -R 1001:1001 "$APP_DIR/data"
chmod 0600 "$APP_DIR/.env" "$APP_DIR/tokens.json"
for file in data/config.env rotate.log notify-state.json pending-notify.txt; do
  if [[ -f "$APP_DIR/$file" ]]; then
    chmod 0600 "$APP_DIR/$file"
  fi
done

say "4/7 validating Python supervisor and deploy helpers"
python3 -m py_compile "$APP_DIR/rotate_freepi.py"
python3 -m py_compile "$APP_DIR/deploy/debian12/bootstrap_runtime.py"
if [[ -f "$APP_DIR/tests/test_rotate_freepi.py" ]]; then
  python3 -m unittest discover -s "$APP_DIR/tests" -p 'test_*.py' >/dev/null
fi

say "5/7 building and starting the bridge with Docker Compose v2"
(cd "$APP_DIR" && docker compose up -d --build)

PORT="$(sed -n 's/^PORT=//p' "$APP_DIR/.env" | tail -n 1)"
PORT="${PORT:-8787}"
case "$PORT" in (*[!0-9]*|'') die "invalid PORT in $APP_DIR/.env" ;; esac

say "6/7 waiting for http://127.0.0.1:${PORT}/health"
healthy=0
for _ in $(seq 1 60); do
  if python3 - "$PORT" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/health", timeout=2) as response:
    payload = json.load(response)
raise SystemExit(0 if response.status == 200 and payload.get("ok") is True else 1)
PY
  then
    healthy=1
    break
  fi
  sleep 2
done
(cd "$APP_DIR" && docker compose ps)
[[ "$healthy" -eq 1 ]] || die "bridge did not become healthy; inspect: docker compose -f $APP_DIR/docker-compose.yml logs --tail 100"

say "7/7 installing systemd timer"
install -m 0644 "$APP_DIR/deploy/debian12/systemd/freepi-rotate.service" "$UNIT_DIR/freepi-rotate.service"
install -m 0644 "$APP_DIR/deploy/debian12/systemd/freepi-rotate.timer" "$UNIT_DIR/freepi-rotate.timer"
systemctl daemon-reload
systemctl enable --now freepi-rotate.timer

say "installation complete"
say "bridge: http://127.0.0.1:${PORT}/v1"
say "client API key: stored as BRIDGE_API_KEY in $APP_DIR/.env (mode 0600; not printed)"
say "timer:  systemctl list-timers freepi-rotate.timer --all"
say "check:  sudo python3 $APP_DIR/rotate_freepi.py --dry-run"
