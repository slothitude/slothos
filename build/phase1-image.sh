#!/bin/bash
# SlothOS Phase 1 — assemble mainline standalone OS SD-card image.
#
# Consumes artifacts produced in ~/slothos-build/{u-boot,linux,rootfs,boot}/
# (see docs/phase1-plan.md, steps 1.1–1.4) and bakes them into a single
# ~2 GB image ready to flash:
#
#   u-boot/u-boot-sunxi-with-spl.bin   (SPL + U-Boot proper, sunxi combined)
#   linux/arch/arm64/boot/Image                         (mainline kernel)
#   linux/arch/arm64/boot/dts/allwinner/sun50i-h700-anbernic-rg35xx-h.dtb
#   boot/boot.scr.uimg                                  (compiled boot.scr)
#   rootfs/                                             (Debian arm64 rootfs)
#
# Layout on the produced image:
#   sector 16 (8 KB offset) : u-boot-sunxi-with-spl.bin (sunxi BROM convention)
#   p1 FAT32 256 MB         : kernel Image + dtb + boot.scr.uimg
#   p2 ext4 (rest)          : Debian rootfs (/)
#
# Run on Lappy (aaron@192.168.0.33). Requires root for losetup/mount/rsync.
#
# Usage:
#   sudo SLOTHOS_BUILD=/home/aaron/slothos-build ./build/phase1-image.sh [out]
#
# Reuses: build-v0.2.sh's losetup -fP pattern; flash.sh's UHS-I FAT32
# pre-format pattern (lines 36–45 of build/flash.sh).

set -euo pipefail

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
SLOTHOS_BUILD="${SLOTHOS_BUILD:-$HOME/slothos-build}"
UBOOT_BIN="$SLOTHOS_BUILD/u-boot/u-boot-sunxi-with-spl.bin"
KERNEL_IMG="$SLOTHOS_BUILD/linux/arch/arm64/boot/Image"
DTB="$SLOTHOS_BUILD/linux/arch/arm64/boot/dts/allwinner/sun50i-h700-anbernic-rg35xx-h.dtb"
BOOT_SCR_UIMG="$SLOTHOS_BUILD/boot/boot.scr.uimg"
ROOTFS="$SLOTHOS_BUILD/rootfs"
OUT="${1:-$SLOTHOS_BUILD/output/slothos-phase1.img}"

BOOT_SCR_SRC="$(dirname "$0")/phase1-boot.scr"
IMG_SIZE_MB="${IMG_SIZE_MB:-2048}"   # sparse; only consumes real disk for written blocks
BOOT_MB="${BOOT_MB:-256}"

# ----------------------------------------------------------------------------
# Pre-flight
# ----------------------------------------------------------------------------
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo (needs losetup/mount)."; exit 1; }

for f in "$UBOOT_BIN" "$KERNEL_IMG" "$DTB" "$BOOT_SCR_UIMG" "$ROOTFS/bin/sh"; do
  [ -e "$f" ] || { echo "ERROR: missing artifact: $f"; exit 1; }
done

# If no compiled boot.scr.uimg, build one from phase1-boot.scr.
if [ ! -s "$BOOT_SCR_UIMG" ]; then
  echo "[preflight] boot.scr.uimg missing — compiling from $BOOT_SCR_SRC"
  command -v mkimage >/dev/null || { echo "ERROR: mkimage not found (apt install u-boot-tools)."; exit 1; }
  mkdir -p "$(dirname "$BOOT_SCR_UIMG")"
  mkimage -C none -A arm64 -T script -d "$BOOT_SCR_SRC" "$BOOT_SCR_UIMG"
fi

mkdir -p "$(dirname "$OUT")"

echo "=== SlothOS Phase 1 image assembly ==="
echo "  Output     : $OUT"
echo "  U-Boot     : $UBOOT_BIN"
echo "  Kernel     : $KERNEL_IMG"
echo "  DTB        : $DTB"
echo "  boot.scr   : $BOOT_SCR_UIMG"
echo "  Rootfs     : $ROOTFS"
echo "  Image size : ${IMG_SIZE_MB} MB (sparse), boot part ${BOOT_MB} MB"
echo

# ----------------------------------------------------------------------------
# 1. Create sparse image + MBR partition table
#
# IMPORTANT: must be MBR (DOS), NOT GPT. The sunxi BROM loads the SPL from
# sector 16 (8 KB offset) — the standard GPT partition entries occupy
# sectors 2-33, which would collide with the SPL. MBR puts the partition
# table entirely in sector 0, leaving sectors 1-2047 free for the SPL and
# U-Boot proper (we write them later with `dd seek=8`).
# ----------------------------------------------------------------------------
echo "[1/8] Creating sparse image and MBR partitions"
truncate -s "${IMG_SIZE_MB}M" "$OUT"
BOOT_END_SECTOR=$(( 2048 + BOOT_MB * 1024 * 1024 / 512 - 1 ))
sfdisk --no-reread --no-tell-kernel "$OUT" <<EOF
label: dos
unit: sectors
start=2048,size=$(( BOOT_MB * 1024 * 1024 / 512 )),type=0c,bootable
start=$(( BOOT_END_SECTOR + 1 )),type=83
EOF
sync

# ----------------------------------------------------------------------------
# 2. Attach loop device with partition scan
# ----------------------------------------------------------------------------
echo "[2/8] Attaching loop device"
LOOP=$(losetup -fP --show "$OUT")
echo "  loop: $LOOP"
partprobe "$LOOP" 2>/dev/null || true
udevadm settle 2>/dev/null || true
sleep 2

# ----------------------------------------------------------------------------
# 3. Write SPL + U-Boot at sector 16 (8 KB offset — sunxi BROM convention)
#     Done BEFORE mkfs/mount: writing to the whole-block device invalidates
#     the kernel's partition scan, so /dev/loopNpX disappears until we
#     re-trigger it (partprobe below).
# ----------------------------------------------------------------------------
echo "[3/8] Writing u-boot-sunxi-with-spl.bin at sector 16 (seek=8, 1K blocks)"
dd if="$UBOOT_BIN" of="$LOOP" bs=1024 seek=8 conv=fsync status=none

# Verify eGON.BT0 magic at byte offset 8196 (sector 16 * 512 + 4).
SIG=$(dd if="$LOOP" bs=1 count=8 skip=8196 2>/dev/null)
if [ "$SIG" = "eGON.BT0" ]; then
  echo "  OK — eGON.BT0 magic present at sector 16"
else
  echo "  WARN — eGON.BT0 magic not found (got: $SIG); card may not boot"
fi

# Re-establish partition device nodes — the dd above blew them away.
partprobe "$LOOP" 2>/dev/null || blockdev --rereadpt "$LOOP" 2>/dev/null || true
udevadm settle
sleep 2

BOOT_DEV="${LOOP}p1"
ROOT_DEV="${LOOP}p2"
[ -b "$BOOT_DEV" ] || { echo "ERROR: $BOOT_DEV not found after partprobe"; losetup -d "$LOOP"; exit 1; }
[ -b "$ROOT_DEV" ] || { echo "ERROR: $ROOT_DEV not found after partprobe"; losetup -d "$LOOP"; exit 1; }

# ----------------------------------------------------------------------------
# 4. Pre-format FAT32 (UHS-I gotcha — see build/flash.sh lines 36–45)
# ----------------------------------------------------------------------------
echo "[4/8] Formatting p1 FAT32 (UHS-I boot requires this before any write)"
mkfs.vfat -F 32 -n BOOT "$BOOT_DEV"

# ----------------------------------------------------------------------------
# 5. Format p2 ext4
# ----------------------------------------------------------------------------
echo "[5/8] Formatting p2 ext4"
mkfs.ext4 -F -L slothos-root "$ROOT_DEV" >/dev/null

# ----------------------------------------------------------------------------
# 6. Mount p1, drop kernel + dtb + boot.scr.uimg
# ----------------------------------------------------------------------------
echo "[6/8] Populating /boot (p1)"
MNT_BOOT="$(mktemp -d)"
mount -t vfat "$BOOT_DEV" "$MNT_BOOT"
cp "$KERNEL_IMG"     "$MNT_BOOT/Image"
cp "$DTB"            "$MNT_BOOT/$(basename "$DTB")"
cp "$BOOT_SCR_UIMG"  "$MNT_BOOT/boot.scr.uimg"
sync
ls -la "$MNT_BOOT"
umount "$MNT_BOOT"
rmdir "$MNT_BOOT"

# ----------------------------------------------------------------------------
# 7. Mount p2, rsync Debian rootfs
# ----------------------------------------------------------------------------
echo "[7/8] Populating / (p2 — Debian rootfs, this takes a moment)"
MNT_ROOT="$(mktemp -d)"
mount -t ext4 "$ROOT_DEV" "$MNT_ROOT"
rsync -aHAX --info=stats0 "$ROOTFS/" "$MNT_ROOT/"

# Make sure /etc/fstab is sane — debootstrap second-stage may not write one.
if [ ! -s "$MNT_ROOT/etc/fstab" ] || ! grep -q '^/dev/mmcblk0p2' "$MNT_ROOT/etc/fstab"; then
  cat > "$MNT_ROOT/etc/fstab" <<'FSTAB'
# SlothOS Phase 1 /etc/fstab
/dev/mmcblk0p2  /               ext4    errors=remount-ro    0   1
FSTAB
fi

# Hostname
echo "slothos" > "$MNT_ROOT/etc/hostname"

sync
umount "$MNT_ROOT"
rmdir "$MNT_ROOT"

# ----------------------------------------------------------------------------
# 8. Detach loop device
# ----------------------------------------------------------------------------
echo "[8/8] Detaching loop device"
sync
losetup -d "$LOOP"

echo
echo "=== Done. Image: $OUT ($(du -h "$OUT" | cut -f1) on disk) ==="
echo
echo "Next:"
echo "  sudo dd if=$OUT of=/dev/sdX bs=4M conv=fsync status=progress"
echo "  sync"
echo "  # Insert card in INTERNAL slot (TF1), wire UART (3.3 V!), power on."
echo "  # See docs/phase1-uart-wiring.md for the serial terminal setup."
