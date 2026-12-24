#!/usr/bin/env bash
# Optional first-run helper: install Docker Engine + Compose v2 on Debian 12.
set -Eeuo pipefail

[[ "${EUID}" -eq 0 ]] || { echo "run as root: sudo bash $0" >&2; exit 1; }
[[ -r /etc/os-release ]] || { echo "/etc/os-release not found" >&2; exit 1; }
# shellcheck disable=SC1091
. /etc/os-release
[[ "${ID:-}" == "debian" && "${VERSION_ID:-}" == "12" ]] || {
  echo "this helper targets Debian 12 bookworm; detected ${PRETTY_NAME:-unknown}" >&2
  exit 1
}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl python3 tzdata
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
ARCH="$(dpkg --print-architecture)"
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable\n' "$ARCH" \
  > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
docker --version
docker compose version
python3 --version
