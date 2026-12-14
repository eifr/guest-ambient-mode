#!/usr/bin/env bash
# Install the friendly-name dnsmasq entry (photos.home.arpa -> Pi LAN IP).
#
# Usage:  sudo ./deploy/scripts/setup-dnsmasq.sh 192.168.1.50 [domain]
#   domain defaults to photos.home.arpa
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo $0 <pi-lan-ip> [domain]" >&2
  exit 1
fi

PI_IP="${1:-}"
DOMAIN="${2:-photos.home.arpa}"

if [[ -z "${PI_IP}" ]]; then
  echo "Usage: sudo $0 <pi-lan-ip> [domain]" >&2
  exit 1
fi

if ! [[ "${PI_IP}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
  echo "Not an IPv4 address: ${PI_IP}" >&2
  exit 1
fi

if ! command -v dnsmasq >/dev/null 2>&1 && ! command -v pihole-FTL >/dev/null 2>&1; then
  echo "dnsmasq is not installed. Install it with: sudo apt-get install -y dnsmasq" >&2
  exit 1
fi

CONF_DIR="/etc/dnsmasq.d"
CONF_FILE="${CONF_DIR}/guest-ambient.conf"
mkdir -p "${CONF_DIR}"

if [[ -f "${CONF_FILE}" ]]; then
  cp "${CONF_FILE}" "${CONF_FILE}.bak.$(date +%s)"
fi

{
  echo "# Managed by guest-ambient setup-dnsmasq.sh"
  echo "address=/${DOMAIN}/${PI_IP}"
  echo "address=/welcome.home.arpa/${PI_IP}"
} > "${CONF_FILE}"

if command -v dnsmasq >/dev/null 2>&1; then
  if ! dnsmasq --test; then
    echo "dnsmasq configuration test failed; restoring backup" >&2
    if ls "${CONF_FILE}.bak."* >/dev/null 2>&1; then
      cp "$(ls -t "${CONF_FILE}.bak."* | head -1)" "${CONF_FILE}"
    else
      rm -f "${CONF_FILE}"
    fi
    exit 1
  fi
fi

if command -v pihole >/dev/null 2>&1; then
  pihole restartdns
elif systemctl list-unit-files | grep -q '^dnsmasq\.service'; then
  systemctl restart dnsmasq
elif systemctl list-unit-files | grep -q '^pihole-FTL\.service'; then
  systemctl restart pihole-FTL
else
  echo "Could not find a dnsmasq/Pi-hole service to restart; restart it manually." >&2
fi

echo "Configured ${DOMAIN} -> ${PI_IP} (config: ${CONF_FILE})"
echo "Point your router's DNS (or Pi-hole upstream) at this Pi so LAN clients resolve it."
