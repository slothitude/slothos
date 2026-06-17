#!/bin/bash
# SlothOS flash script — proven FAT32-pre-format + dd procedure.
# Usage: sudo ./flash.sh /dev/mmcblk0
# (Run on Ryan with SD card inserted)

set -euo pipefail

IMG="$(dirname "$0")/slothos-dev-v0.1.img"
DEV="${1:-}"

if [ -z "$DEV" ]; then
  echo "Usage: $0 /dev/sdX|/dev/mmcblk0"
  echo "Available block devices:"
  ls -la /dev/sd? /dev/mmcblk? 2>/dev/null
  exit 1
fi

if [ ! -f "$IMG" ]; then
  echo "ERROR: image not found: $IMG"
  exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo"
  exit 1
fi

echo "=== SlothOS flash ==="
echo "Image: $IMG"
echo "Target: $DEV"
lsblk "$DEV" 2>/dev/null || true
echo
read -p "Type WIPE to destroy all data on $DEV: " confirm
[ "$confirm" = "WIPE" ] || { echo "Aborted"; exit 1; }

echo "[1/6] Wiping signatures"
wipefs -a "$DEV"
sgdisk --zap-all "$DEV"
parted -s "$DEV" mklabel gpt
parted -s "$DEV" mkpart primary fat32 0% 100%
partprobe "$DEV" || true
sleep 1

echo "[2/6] Pre-formatting FAT32 (REQUIRED for UHS-I cards)"
mkfs.vfat -F 32 "${DEV}p1" 2>/dev/null || mkfs.vfat -F 32 "${DEV}1"

echo "[3/6] Writing image ($(du -h "$IMG" | cut -f1))"
dd if="$IMG" of="$DEV" bs=4M conv=fsync status=progress
sync

echo "[4/6] Rereading partition table"
blockdev --rereadpt "$DEV"

echo "[5/6] Verifying boot0 magic at sector 16 offset 4"
# eGON.BT0 layout: [4-byte ARM branch][8-byte magic eGON.BT0][stamp...]
# Magic lives at byte offset 8192 + 4 = 8196 (sector 16 * 512 + 4)
SIG=$(dd if="$DEV" bs=1 count=8 skip=8196 2>/dev/null)
echo "  boot0 magic: $SIG"
[ "$SIG" = "eGON.BT0" ] && echo "  OK — eGON.BT0 present" || \
  { echo "  WARN — eGON.BT0 not found, card may not boot"; }

echo "[6/6] Done. Eject card, insert in TF1, power on RG35XX H."
echo
echo "Next: join device to WiFi via Anbernic UI, find its DHCP lease,"
echo "      ssh root@<device-ip> (password: slothitude2026)"
