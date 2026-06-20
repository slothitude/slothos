#!/usr/bin/env bash
# install.sh — SlothOS on-device EmulatorJS AP installer.
#
# Run ON THE DEVICE as root. Turns the RG35XX H into a portable offline arcade
# that broadcasts a "slothos" WiFi AP and serves EmulatorJS + ROMs from the SD
# card over HTTP.
#
# Usage:  bash install.sh
#
# Preflight checks abort cleanly on the two big risks: (1) chipset doesn't
# support AP mode, (2) not enough free space on TF1 for the EmulatorJS bundle.

set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "install: must run as root (try: sudo bash install.sh)" >&2
    exit 1
fi

SERVER_ROOT="/usr/local/slothos/emujs-server"
ROMS_DIR="/mnt/sdcard/ROMs"
EMUJS_BUNDLE_SRC="aaron@192.168.0.33:/opt/slothos-roms/emujs/data/"
EMUJS_BUNDLE_MIN_SIZE_MB=100
FREE_SPACE_MIN_MB=150

# Repo-relative path to the emujs-ap bundle (caller should cd to build/emujs-ap/
# or pass BUNDLE_DIR).
BUNDLE_DIR="${BUNDLE_DIR:-$(cd "$(dirname "$0")" && pwd)}"

echo "================ SlothOS EmulatorJS AP installer ================"
echo "  Bundle dir:  ${BUNDLE_DIR}"
echo "  Server root: ${SERVER_ROOT}"
echo "  ROMs dir:    ${ROMS_DIR}"
echo ""

# ---------------------------------------------------------------- Preflight
echo "[1/9] Preflight checks..."

# (a) WiFi AP mode support — single biggest risk on vendor Wi-Fi drivers.
if ! command -v iw >/dev/null 2>&1; then
    echo "  ERROR: 'iw' command not found. Install iw (apt-get install iw)." >&2
    exit 1
fi
if ! iw list 2>/dev/null | grep -q "'AP'"; then
    echo "  ERROR: wlan0 driver does not advertise AP mode." >&2
    echo "         Run 'iw list' and look for 'Supported interface modes:' > 'AP'." >&2
    echo "         The RTL8821CS (if fitted) often ships a vendor driver that omits AP." >&2
    echo "         Infra-mode fallback is a separate (future) effort — aborting." >&2
    exit 1
fi
echo "  OK: wlan0 advertises AP mode."

# (b) Free space on / (TF1 rootfs).
free_mb="$(df -m / | awk 'NR==2 {print $4}')"
if [ "${free_mb}" -lt "${FREE_SPACE_MIN_MB}" ]; then
    echo "  ERROR: only ${free_mb} MB free on / (need ${FREE_SPACE_MIN_MB} MB)." >&2
    echo "         EmulatorJS bundle alone is ~${EMUJS_BUNDLE_MIN_SIZE_MB} MB." >&2
    exit 1
fi
echo "  OK: ${free_mb} MB free on /."

# (c) ROMs directory exists.
if [ ! -d "${ROMS_DIR}" ]; then
    echo "  ERROR: ${ROMS_DIR} does not exist. Mount the SD card or create the dir." >&2
    exit 1
fi
echo "  OK: ${ROMS_DIR} exists."

# ---------------------------------------------------------------- Packages
echo "[2/9] Installing packages (hostapd dnsmasq busybox)..."
apt-get update
apt-get install -y hostapd dnsmasq busybox

# ---------------------------------------------------------------- Disable conflicts
echo "[3/9] Disabling conflicting services (wpa_supplicant, systemd-resolved)..."
systemctl disable --now wpa_supplicant 2>/dev/null || true
if systemctl is-enabled systemd-resolved >/dev/null 2>&1; then
    systemctl disable --now systemd-resolved
    rm -f /etc/resolv.conf
    echo "nameserver 127.0.0.1" > /etc/resolv.conf
fi

# ---------------------------------------------------------------- Deploy bundle
echo "[4/9] Deploying EmulatorJS bundle from Lappy..."
mkdir -p "${SERVER_ROOT}/static/emujs/data"

if [ -n "${SKIP_EMUJS_COPY:-}" ]; then
    echo "  SKIP_EMUJS_COPY set — skipping. (Assume bundle is already in place.)"
elif [ -d "${EMUJS_BUNDLE_SRC}" ]; then
    echo "  Copying ~${EMUJS_BUNDLE_MIN_SIZE_MB} MB from ${EMUJS_BUNDLE_SRC}..."
    rsync -a --delete "${EMUJS_BUNDLE_SRC}" "${SERVER_ROOT}/static/emujs/data/"
else
    echo "  ${EMUJS_BUNDLE_SRC} is not reachable (Lappy offline?)." >&2
    echo "  Re-run with the bundle pre-staged, or:" >&2
    echo "    rsync -a aaron@192.168.0.33:/opt/slothos-roms/emujs/data/ ${SERVER_ROOT}/static/emujs/data/" >&2
    exit 1
fi

if [ ! -f "${SERVER_ROOT}/static/emujs/data/loader.js" ]; then
    echo "  ERROR: loader.js missing after bundle deploy." >&2
    exit 1
fi
echo "  OK: loader.js present."

# ---------------------------------------------------------------- Templates + scripts
echo "[5/9] Deploying templates, scanner, and configs to ${SERVER_ROOT}..."
install -m 0644 "${BUNDLE_DIR}/play.template.html"   "${SERVER_ROOT}/"
install -m 0644 "${BUNDLE_DIR}/index.template.html"  "${SERVER_ROOT}/"
install -m 0644 "${BUNDLE_DIR}/cores.conf"           "${SERVER_ROOT}/"
install -m 0644 "${BUNDLE_DIR}/httpd.conf"           "${SERVER_ROOT}/"
install -m 0755 "${BUNDLE_DIR}/scan-roms.sh"         "${SERVER_ROOT}/"

# ---------------------------------------------------------------- /etc config
echo "[6/9] Installing /etc configs..."
mkdir -p /etc/hostapd /etc/dnsmasq.d /etc/network/interfaces.d
install -m 0644 "${BUNDLE_DIR}/hostapd.conf"           /etc/hostapd/hostapd.conf
install -m 0644 "${BUNDLE_DIR}/dnsmasq.conf"           /etc/dnsmasq.d/slothos
install -m 0644 "${BUNDLE_DIR}/interfaces-slothos-ap"  /etc/network/interfaces.d/slothos-ap

# ---------------------------------------------------------------- Systemd units
echo "[7/9] Installing systemd units..."
install -m 0644 "${BUNDLE_DIR}/slothos-ap.service"             /etc/systemd/system/
install -m 0644 "${BUNDLE_DIR}/slothos-emujs-server.service"   /etc/systemd/system/
install -m 0644 "${BUNDLE_DIR}/slothos-emujs-scan.service"     /etc/systemd/system/

# ---------------------------------------------------------------- ROMs symlink
echo "[8/9] Symlinking /roms → ${ROMS_DIR}..."
ln -sfn "${ROMS_DIR}" "${SERVER_ROOT}/roms"

# First scan run — must happen before the server starts so index.html exists.
echo "  Running initial ROM scan..."
"${SERVER_ROOT}/scan-roms.sh" || {
    echo "  WARNING: initial scan failed. Continuing; the service will retry." >&2
}

# ---------------------------------------------------------------- Enable + cron
echo "[9/9] Enabling services + cron..."
systemctl daemon-reload
systemctl enable --now slothos-ap
systemctl enable --now slothos-emujs-scan
systemctl enable --now slothos-emujs-server

# Cron: rescan every 5 minutes so newly-added ROMs appear without a server endpoint.
CRON_LINE="*/5 * * * * ${SERVER_ROOT}/scan-roms.sh >/dev/null 2>&1"
CRON_FILE="/etc/cron.d/slothos-emujs-scan"
echo "${CRON_LINE}" > "${CRON_FILE}"
chmod 0644 "${CRON_FILE}"
systemctl enable --now cron 2>/dev/null || true

echo ""
echo "================ Installation complete ================"
echo ""
echo "Verification:"
echo "  iw dev wlan0 info | grep type         # expect: type ap"
echo "  ip addr show wlan0                     # expect: 192.168.4.1"
echo "  systemctl status slothos-ap slothos-emujs-server slothos-emujs-scan"
echo "  curl -I http://192.168.4.1/"
echo ""
echo "From a phone:"
echo "  1. Join WiFi: slothos / slothos123"
echo "  2. Open http://slothos.local  (or http://192.168.4.1)"
