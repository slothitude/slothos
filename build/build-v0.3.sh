#!/bin/bash
# build-v0.3.sh — bake Phase 3.5 UI changes into slothos-v0.2.img → slothos-v0.3.img
#
# Phase 3.5 ships:
#   * Split search into its own scene (search.tscn + search.gd)
#   * Shared rom_cell.gd helper (extracted from library.gd)
#   * Responsive layout (3 cols @ 640×480, 6 cols @ ≥800px)
#   * DetailPanel showing backfilled descriptions in browse view
#   * slothos-launch.sh updated with rc=43 game-launch case
#
# No apt changes vs v0.2 — X11/llvmpipe stack already in place. This script
# only refreshes files in /usr/local/slothos/ui/ and /usr/local/slothos/.
#
# Run on Ryan (192.168.0.209) with sudo. Requires:
#   ~/slothos/slothos-v0.2.img            (base)
#   ~/slothos/ui/{library,search,rom_cell,main}.{gd,tscn}
#   ~/slothos/ui/settings.cfg
#   ~/slothos/slothos-launch.sh           (the updated one with rc=43 case)
set -euo pipefail

SLOTHOS_HOME="/home/aaron/slothos"
SRC="${SLOTHOS_HOME}/ui"
LAUNCH_SRC="${SLOTHOS_HOME}/slothos-launch.sh"
DST="${SLOTHOS_HOME}/slothos-v0.3.img"
BASE="${SLOTHOS_HOME}/slothos-v0.2.img"
WORK="${SLOTHOS_HOME}/v0.3-work"

[ -f "$BASE" ] || { echo "ERROR: base image $BASE missing"; exit 1; }
[ -f "$LAUNCH_SRC" ] || { echo "ERROR: $LAUNCH_SRC missing"; exit 1; }

# Start from a fresh copy of v0.2 so v0.3 is reproducible from v0.2 + this overlay.
if [ -f "$DST" ]; then
  echo "Reusing existing $DST (delete it to rebuild from v0.2)"
else
  echo "=== [0/6] Cloning v0.2 → v0.3 ==="
  cp --reflink=auto "$BASE" "$DST"
fi

for f in library.gd library.tscn search.gd search.tscn rom_cell.gd \
         main.gd main.tscn project.godot settings.cfg; do
  [ -f "$SRC/$f" ] || { echo "ERROR: $SRC/$f missing"; exit 1; }
done

echo "=== [1/6] Setup loop device with partition scan ==="
LOOP=$(sudo losetup -fP --show "$DST")
echo "Loop device: $LOOP"
sudo partprobe "$LOOP" 2>/dev/null || true
sleep 1

ROOT_DEV="${LOOP}p5"
[ -b "$ROOT_DEV" ] || { echo "ERROR: $ROOT_DEV not found"; sudo losetup -d "$LOOP"; exit 1; }

echo "=== [2/6] Mount rootfs ==="
mkdir -p "$WORK"
sudo mount -t ext4 "$ROOT_DEV" "$WORK"
sudo mkdir -p "$WORK/usr/local/slothos/ui/assets" "$WORK/usr/local/slothos/ui/.godot/imported"

echo "=== [3/6] Copy Phase 3.5 UI files ==="
# Replace all UI sources so the device ships exactly what's in the repo.
for f in library.gd library.tscn search.gd search.tscn rom_cell.gd \
         main.gd main.tscn project.godot settings.cfg; do
  sudo cp "$SRC/$f" "$WORK/usr/local/slothos/ui/$f"
done

# Refresh assets (PNGs + .import sidecars + ctex cache) in case of icon/bmp changes.
sudo cp "$SRC/assets/"*.png "$WORK/usr/local/slothos/ui/assets/" 2>/dev/null || true
sudo cp "$SRC/assets/"*.import "$WORK/usr/local/slothos/ui/assets/" 2>/dev/null || true
sudo cp "$SRC/.godot/imported/"*.ctex "$WORK/usr/local/slothos/ui/.godot/imported/" 2>/dev/null || true
sudo cp "$SRC/.godot/imported/"*.md5 "$WORK/usr/local/slothos/ui/.godot/imported/" 2>/dev/null || true

echo "=== [4/6] Update slothos-launch.sh (adds rc=43 game-launch case) ==="
sudo cp "$LAUNCH_SRC" "$WORK/usr/local/slothos/slothos-launch.sh"
sudo chmod +x "$WORK/usr/local/slothos/slothos-launch.sh"
grep -A2 'case "$RC"' "$WORK/usr/local/slothos/slothos-launch.sh" | head -8 || true

echo "=== [5/6] Verify launcher.sh still points at slothos ==="
LAUNCHER="$WORK/etc/init.d/launcher.sh"
if grep -q 'slothos/startx-slothos' "$LAUNCHER"; then
  echo "  OK — launcher.sh unchanged (already SlothOS)"
else
  echo "  WARN — launcher.sh does not reference slothos; was v0.2 base correct?"
fi
grep '^Load_app' "$LAUNCHER" || true

echo "=== [6/6] Cleanup + unmount ==="
sync
sudo umount "$WORK"
sudo losetup -d "$LOOP"
rmdir "$WORK" 2>/dev/null || true

echo ""
echo "=== Done. Image: $DST ==="
echo "Next: sudo $(dirname "$0")/finalize-v0.3.sh   (patches p2 bootlogos + gzip)"
ls -la "$DST"
