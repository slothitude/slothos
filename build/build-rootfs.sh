#!/bin/bash
# Build Debian arm64 rootfs via debootstrap — runs on Lappy.
# Idempotent: safe to re-run after a failure.
set -euo pipefail
cd "$HOME/slothos-build"
ROOTFS=rootfs

if [ -d "$ROOTFS/bin" ] && [ -x "$ROOTFS/bin/sh" ]; then
  echo "=== rootfs already has /bin/sh, skipping first stage ==="
else
  echo "=== [1/4] debootstrap first stage (trieste arm64) ==="
  sudo debootstrap --arch=arm64 --foreign --variant=minbase trixie "$ROOTFS" http://deb.debian.org/debian
fi

echo "=== [2/4] qemu-user-static + second stage ==="
sudo cp /usr/bin/qemu-aarch64-static "$ROOTFS/usr/bin/"
sudo chroot "$ROOTFS" /debootstrap/debootstrap --second-stage

echo "=== [3/4] configure rootfs inside chroot ==="
sudo chroot "$ROOTFS" /bin/bash -ex <<'CHROOT_EOF'
export DEBIAN_FRONTEND=noninteractive
echo "slothos" > /etc/hostname

cat > /etc/apt/sources.list <<'APT'
deb http://deb.debian.org/debian trixie main
deb http://deb.debian.org/debian trixie-updates main
deb http://deb.debian.org/debian-security trixie-security main
APT
apt-get update
apt-get install -y --no-install-recommends \
  systemd systemd-sysv \
  util-linux openssh-server \
  ca-certificates

echo "root:slothos" | chpasswd

mkdir -p /etc/systemd/system/getty.target.wants
ln -sf /lib/systemd/system/serial-getty@.service \
       /etc/systemd/system/getty.target.wants/serial-getty@ttyS0.service

cat > /etc/fstab <<'FSTAB'
/dev/mmcblk0p2  /               ext4    errors=remount-ro    0   1
FSTAB

apt-get clean
rm -rf /var/lib/apt/lists/*
CHROOT_EOF

echo "=== [4/4] remove qemu stub ==="
sudo rm -f "$ROOTFS/usr/bin/qemu-aarch64-static"

echo "=== DONE. rootfs at $(pwd)/$ROOTFS ==="
sudo du -sh "$ROOTFS"
