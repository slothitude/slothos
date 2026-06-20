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
# iw list prints modes as " * AP" under "Supported interface modes:".
# Match exactly that — don't grep for "'AP'" (literal quotes) which never appears.
if ! iw list 2>/dev/null | grep -A20 'Supported interface modes' \
        | grep -qE '^[[:space:]]*\*[[:space:]]+AP[[:space:]]*$'; then
    echo "  ERROR: wlan0 driver does not advertise AP mode." >&2
    echo "         Run 'iw list' and look for 'Supported interface modes:' > '* AP'." >&2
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
# Originally: apt-get install hostapd dnsmasq busybox. But device rootfs is
# critically tight (296 MB bundle + 388 MB apt lists > free space), and we
# don't actually need busybox — python3 http.server (via serve.py) replaces
# busybox httpd with zero apt deps. hostapd+dnsmasq already on device.
echo "[2/9] Checking required packages (hostapd, dnsmasq)..."
missing=()
for pkg in hostapd dnsmasq; do
    if ! command -v "$pkg" >/dev/null 2>&1; then
        missing+=("$pkg")
    fi
done
if [ "${#missing[@]}" -gt 0 ]; then
    echo "  Missing: ${missing[*]}. Trying apt-get install (needs network + disk space)..."
    apt-get update
    apt-get install -y "${missing[@]}"
else
    echo "  OK: hostapd + dnsmasq already installed. Skipping apt (saves ~400 MB disk)."
fi
echo "  OK: python3 (for serve.py) at $(command -v python3 || echo missing)."

# ---------------------------------------------------------------- Disable conflicts
echo "[3/9] Disabling conflicting services (wpa_supplicant, systemd-resolved, NetworkManager)..."
# wpa_supplicant: stop + mask. plain disable isn't enough — NetworkManager
# D-Bus-activates it, which reconnects wlan0 to saved networks and rips it
# out from under hostapd (AP-ENABLED -> AP-DISABLED within milliseconds).
systemctl disable --now wpa_supplicant 2>/dev/null || true
systemctl mask wpa_supplicant 2>/dev/null || true

# NetworkManager: tell it to unmanage wlan0 (rather than disabling it
# outright — leaving NM running is safer for debugging, and other
# interfaces like bluetooth / USB ethernet keep working).
mkdir -p /etc/NetworkManager/conf.d
cat > /etc/NetworkManager/conf.d/10-unmanage-wlan0.conf <<'NMCONF'
# SlothOS AP — wlan0 is owned by hostapd, not NetworkManager.
[main]
plugins=keyfile

[keyfile]
unmanaged-devices=interface-name:wlan0
NMCONF

# systemd-resolved: disable + replace resolv.conf with a static local one.
if systemctl is-enabled systemd-resolved >/dev/null 2>&1; then
    systemctl disable --now systemd-resolved
    rm -f /etc/resolv.conf
    echo "nameserver 127.0.0.1" > /etc/resolv.conf
fi

# Apply the NM unmanage change.
systemctl restart NetworkManager 2>/dev/null || true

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
install -m 0755 "${BUNDLE_DIR}/scan-roms.sh"         "${SERVER_ROOT}/"
install -m 0755 "${BUNDLE_DIR}/serve.py"             "${SERVER_ROOT}/"

# ---------------------------------------------------------------- /etc config
echo "[6/9] Installing /etc configs..."
mkdir -p /etc/hostapd /etc/dnsmasq.d /etc/network/interfaces.d
install -m 0644 "${BUNDLE_DIR}/hostapd.conf"           /etc/hostapd/hostapd.conf
install -m 0644 "${BUNDLE_DIR}/dnsmasq.conf"           /etc/dnsmasq.d/slothos
install -m 0644 "${BUNDLE_DIR}/interfaces-slothos-ap"  /etc/network/interfaces.d/slothos-ap

# Disable conflicting vendor lines in /etc/dnsmasq.conf (RG35XX H stock
# firmware sets interface=wlan0 + dhcp-range=192.168.1.100-200 +
# listen-address=192.168.1.1 at the bottom of the main config; these
# prevent our /etc/dnsmasq.d/slothos drop-in from loading cleanly).
if [ -f /etc/dnsmasq.conf ] && ! grep -q "^# .*disabled by slothos install" /etc/dnsmasq.conf; then
    cp -n /etc/dnsmasq.conf /etc/dnsmasq.conf.stock-bak
    sed -i \
        -e 's|^interface=wlan0$|# interface=wlan0  # disabled by slothos install|' \
        -e 's|^dhcp-range=192\.168\.1\..*$|# &  # disabled by slothos install|' \
        -e 's|^listen-address=192\.168\.1\.1$|# listen-address=192.168.1.1  # disabled by slothos install|' \
        /etc/dnsmasq.conf
    echo "  Disabled vendor dnsmasq.conf conflict (backup at /etc/dnsmasq.conf.stock-bak)."
fi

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
