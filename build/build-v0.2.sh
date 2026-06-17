#!/bin/bash
# build-v0.2.sh — bake Phase 2 changes into slothos-dev-v0.1.img → slothos-v0.2.img
# Run on Ryan with sudo (NOPASSWD configured).
set -euo pipefail

SLOTHOS_HOME="/home/aaron/slothos"
DST="${SLOTHOS_HOME}/slothos-v0.2.img"
WORK="${SLOTHOS_HOME}/v0.2-work"

[ -f "$DST" ] || { echo "ERROR: $DST missing"; exit 1; }
[ -f "/home/aaron/slothos/assets/godot" ] || { echo "ERROR: godot binary missing in ~/slothos/assets/"; exit 1; }

echo "=== [1/8] Setup loop device with partition scan ==="
LOOP=$(sudo losetup -fP --show "$DST")
echo "Loop device: $LOOP"
sudo partprobe "$LOOP" 2>/dev/null || true
sleep 1
ls -la "${LOOP}"* | head -10

ROOT_DEV="${LOOP}p5"
[ -b "$ROOT_DEV" ] || { echo "ERROR: $ROOT_DEV not found"; sudo losetup -d "$LOOP"; exit 1; }

echo "=== [2/8] Mount rootfs ==="
mkdir -p "$WORK"
sudo mount -t ext4 "$ROOT_DEV" "$WORK"
sudo mkdir -p "$WORK/usr/local/slothos/ui/assets" "$WORK/usr/local/slothos/ui/.godot/imported" "$WORK/etc/X11"

echo "=== [3/8] Chroot prep (qemu-user-static) ==="
sudo cp /usr/bin/qemu-aarch64-static "$WORK/usr/bin/"
sudo mount -t proc /proc "$WORK/proc"
sudo mount -t sysfs /sys "$WORK/sys"
sudo mount --bind /dev "$WORK/dev"
sudo mount --bind /dev/pts "$WORK/dev/pts" 2>/dev/null || true
echo "nameserver 8.8.8.8" | sudo tee "$WORK/etc/resolv.conf" >/dev/null

echo "=== [4/8] apt update + install X11 stack ==="
sudo chroot "$WORK" /bin/bash -ex <<'CHROOT_EOF'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  xserver-xorg-core \
  xserver-xorg-video-fbdev \
  xinit \
  xauth \
  libgl1-mesa-dri \
  libgl1-mesa-glx \
  libpulse0
# matchbox-window-manager has a pango/fontconfig symbol mismatch on this Ubuntu; skip it
# (Godot fullscreen doesn't need a WM)
apt-get clean
rm -rf /var/lib/apt/lists/*
CHROOT_EOF

echo "=== [5/8] Drop in /etc/X11/xorg.conf ==="
sudo tee "$WORK/etc/X11/xorg.conf" >/dev/null <<'XORG_EOF'
Section "Device"
    Identifier  "FBDEV"
    Driver      "fbdev"
    Option      "fbdev"  "/dev/fb0"
    Option      "ShadowFB" "true"
EndSection

Section "Monitor"
    Identifier  "Panel"
EndSection

Section "Screen"
    Identifier  "Screen0"
    Device      "FBDEV"
    Monitor     "Panel"
    DefaultDepth 24
    SubSection "Display"
        Depth 24
        Modes "640x480"
    EndSubSection
EndSection

Section "ServerLayout"
    Identifier  "Layout0"
    Screen      0 "Screen0" 0 0
EndSection
XORG_EOF

echo "=== [6/8] Copy SlothOS files ==="
sudo cp "/home/aaron/slothos/assets/godot" "$WORK/usr/local/slothos/godot"
sudo chmod +x "$WORK/usr/local/slothos/godot"

for f in project.godot main.tscn main.gd; do
  sudo cp "/home/aaron/slothos/ui/$f" "$WORK/usr/local/slothos/ui/$f"
done

# assets — PNGs + .import sidecars + ctex cache
sudo cp "/home/aaron/slothos/ui/assets/"*.png "$WORK/usr/local/slothos/ui/assets/"
sudo cp "/home/aaron/slothos/ui/assets/"*.import "$WORK/usr/local/slothos/ui/assets/" 2>/dev/null || true
sudo cp "/home/aaron/slothos/ui/.godot/imported/"*.ctex "$WORK/usr/local/slothos/ui/.godot/imported/" 2>/dev/null || true
sudo cp "/home/aaron/slothos/ui/.godot/imported/"*.md5 "$WORK/usr/local/slothos/ui/.godot/imported/" 2>/dev/null || true

for s in slothos-launch.sh startx-slothos.sh; do
  sudo cp "/home/aaron/slothos/$s" "$WORK/usr/local/slothos/$s"
  sudo chmod +x "$WORK/usr/local/slothos/$s"
done

echo "=== [7/8] Modify /etc/init.d/launcher.sh — Load_app → startx-slothos.sh ==="
LAUNCHER="$WORK/etc/init.d/launcher.sh"
if ! grep -q 'slothos/startx-slothos' "$LAUNCHER"; then
  sudo cp "$LAUNCHER" "${LAUNCHER}.stock-bak"
  sudo sed -i 's|^Load_app=.*|Load_app="/usr/local/slothos/startx-slothos.sh"|' "$LAUNCHER"
  echo "  modified launcher.sh Load_app"
else
  echo "  launcher.sh already points at slothos"
fi
grep '^Load_app' "$LAUNCHER"

echo "=== [8/8] Cleanup + unmount ==="
sudo umount "$WORK/dev/pts" 2>/dev/null || true
sudo umount "$WORK/dev" 2>/dev/null || true
sudo umount "$WORK/proc" 2>/dev/null || true
sudo umount "$WORK/sys" 2>/dev/null || true
sync
sudo umount "$WORK"
sudo losetup -d "$LOOP"
rmdir "$WORK" 2>/dev/null || true

echo ""
echo "=== Done. Image: $DST ==="
echo "Next: gzip -c $DST > $DST.gz"
ls -la "$DST"
