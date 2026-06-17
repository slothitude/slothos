#!/bin/bash
# finalize-v0.3.sh — patch p2 bootlogo (if changed) + gzip the v0.3 image.
# v0.3 ships no new bootlogos; this just keeps the v0.2 logos in place and
# produces the .gz + sha256 for distribution.
set -euo pipefail

DST="/home/aaron/slothos/slothos-v0.3.img"

[ -f "$DST" ] || { echo "ERROR: $DST missing — run build-v0.3.sh first"; exit 1; }

echo "=== Mounting p2 to verify bootlogos ==="
LOOP=$(sudo losetup -fP --show "$DST")
sudo partprobe "$LOOP" 2>/dev/null || true
sleep 1

P2="${LOOP}p2"
[ -b "$P2" ] || { echo "ERROR: $P2 not found"; sudo losetup -d "$LOOP"; exit 1; }

TMP=$(mktemp -d)
sudo mount -t vfat "$P2" "$TMP"

# Ensure SlothOS bootlogos are present (carry over from v0.2; no art change in v0.3).
if [ ! -f "$TMP/bootlogo.bmp.stock-bak" ] && [ -f "$TMP/bootlogo.bmp" ]; then
  echo "  WARN: no stock-bak for bootlogo.bmp — v0.2 should have made one"
fi
if [ -f /home/aaron/slothos/ui/assets/bootlogo-640x480.bmp ]; then
  sudo cp /home/aaron/slothos/ui/assets/bootlogo-640x480.bmp "$TMP/bootlogo.bmp"
fi
if [ -f /home/aaron/slothos/ui/assets/fastbootlogo-640x480.bmp ]; then
  sudo cp /home/aaron/slothos/ui/assets/fastbootlogo-640x480.bmp "$TMP/fastbootlogo.bmp"
fi
ls -la "$TMP/bootlogo.bmp" "$TMP/fastbootlogo.bmp"

sync
sudo umount "$TMP"
rmdir "$TMP"
sudo losetup -d "$LOOP"
echo "  p2 verified"

echo ""
echo "=== Gzipping image for distribution ==="
cd "$(dirname "$DST")"
if [ -f slothos-v0.3.img.gz ]; then
  echo "  existing .gz found, removing"
  rm -f slothos-v0.3.img.gz
fi
gzip -c slothos-v0.3.img > slothos-v0.3.img.gz
sync

sha256sum slothos-v0.3.img.gz > slothos-v0.3.img.gz.sha256
echo ""
echo "=== Done ==="
ls -la slothos-v0.3.img slothos-v0.3.img.gz slothos-v0.3.img.gz.sha256
echo ""
cat slothos-v0.3.img.gz.sha256
