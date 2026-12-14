#!/usr/bin/env bash
# Install Guest Ambient Mode as a systemd service on Raspberry Pi OS
# (fallback path when not using Docker).
#
# Usage:  sudo ./deploy/scripts/install-systemd.sh
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INSTALL_DIR="/opt/guest-ambient"
ENV_DIR="/etc/guest-ambient"
ENV_FILE="${ENV_DIR}/guest-ambient.env"
SERVICE_USER="guest-ambient"

for cmd in python3 rsync systemctl; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Missing required command: ${cmd}" >&2
    echo "On Raspberry Pi OS: sudo apt-get install -y python3 python3-venv python3-pip rsync iproute2 iputils-ping" >&2
    exit 1
  fi
done

if ! python3 -c 'import venv' >/dev/null 2>&1; then
  echo "python3-venv is missing. Install it: sudo apt-get install -y python3-venv" >&2
  exit 1
fi

echo "==> Creating service user ${SERVICE_USER} (if needed)"
if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --home-dir "${INSTALL_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

echo "==> Copying application to ${INSTALL_DIR}"
mkdir -p "${INSTALL_DIR}"
rsync -a --delete \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude 'tv-dreamservice' \
  "${REPO_DIR}/backend" "${REPO_DIR}/frontend" "${REPO_DIR}/fallback_media" \
  "${REPO_DIR}/README.md" "${REPO_DIR}/.env.example" \
  "${INSTALL_DIR}/"

echo "==> Creating virtualenv and installing dependencies"
if [[ ! -x "${INSTALL_DIR}/.venv/bin/python" ]]; then
  python3 -m venv "${INSTALL_DIR}/.venv"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --quiet --upgrade pip
"${INSTALL_DIR}/.venv/bin/pip" install --quiet -r "${INSTALL_DIR}/backend/requirements.txt"

echo "==> Installing environment file"
mkdir -p "${ENV_DIR}"
if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${REPO_DIR}/.env.example" "${ENV_FILE}"
  # Point FALLBACK_MEDIA_DIR at the installed copy.
  sed -i "s|^FALLBACK_MEDIA_DIR=.*|FALLBACK_MEDIA_DIR=${INSTALL_DIR}/fallback_media|" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "    Created ${ENV_FILE} — edit GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and PUBLIC_BASE_URL."
else
  echo "    Keeping existing ${ENV_FILE}"
fi

chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}"

echo "==> Installing systemd unit"
install -m 0644 "${REPO_DIR}/deploy/systemd/guest-ambient.service" /etc/systemd/system/guest-ambient.service
systemctl daemon-reload
systemctl enable --now guest-ambient.service

echo
echo "Done. Check status with:"
echo "  systemctl status guest-ambient"
echo "  journalctl -u guest-ambient -f"
echo
echo "Open http://<pi-ip>:8000/tv on the TV and http://<pi-ip>:8000/qr for the QR code."
