#!/bin/bash
# finalize-v0.2.sh — patch p2 bootlogo + gzip the image for distribution
set -euo pipefail

DST="/home/aaron/slothos/slothos-v0.2.img"

[ -f "$DST" ] || { echo "ERROR: $DST missing"; exit 1; }
[ -f "/home/aaron/slothos/ui/assets/bootlogo-640x480.bmp" ] || { echo "ERROR: bootlogo-640x480.bmp missing"; exit 1; }

echo "=== Patch p2 (boot-resource) with SlothOS boot logos ==="
LOOP=$(sudo losetup -fP --show "$DST")
sudo partprobe "$LOOP" 2>/dev/null || true
sleep 1

P2="${LOOP}p2"
[ -b "$P2" ] || { echo "ERROR: $P2 not found"; sudo losetup -d "$LOOP"; exit 1; }

TMP=$(mktemp -d)
sudo mount -t vfat "$P2" "$TMP"

# Backup stock + install SlothOS
if [ -f "$TMP/bootlogo.bmp" ] && [ ! -f "$TMP/bootlogo.bmp.stock-bak" ]; then
  sudo cp "$TMP/bootlogo.bmp" "$TMP/bootlogo.bmp.stock-bak"
fi
if [ -f "$TMP/fastbootlogo.bmp" ] && [ ! -f "$TMP/fastbootlogo.bmp.stock-bak" ]; then
  sudo cp "$TMP/fastbootlogo.bmp" "$TMP/fastbootlogo.bmp.stock-bak"
fi

sudo cp /home/aaron/slothos/ui/assets/bootlogo-640x480.bmp "$TMP/bootlogo.bmp"
sudo cp /home/aaron/slothos/ui/assets/fastbootlogo-640x480.bmp "$TMP/fastbootlogo.bmp"
ls -la "$TMP/bootlogo.bmp" "$TMP/fastbootlogo.bmp"

sync
sudo umount "$TMP"
rmdir "$TMP"
sudo losetup -d "$LOOP"
echo "  p2 patched"

echo ""
echo "=== Gzipping image for distribution ==="
cd "$(dirname "$DST")"
if [ -f slothos-v0.2.img.gz ]; then
  echo "  existing .gz found, removing"
  rm -f slothos-v0.2.img.gz
fi
gzip -c slothos-v0.2.img > slothos-v0.2.img.gz
sync

sha256sum slothos-v0.2.img.gz > slothos-v0.2.img.gz.sha256
echo ""
echo "=== Done ==="
ls -la slothos-v0.2.img slothos-v0.2.img.gz slothos-v0.2.img.gz.sha256
echo ""
cat slothos-v0.2.img.gz.sha256
