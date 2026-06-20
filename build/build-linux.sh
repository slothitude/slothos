#!/bin/bash
# Build mainline Linux kernel for RG35XX H — runs on Lappy.
# Args: $1 = path to phase1-defconfig-frag (optional, defaults to repo path).
set -euo pipefail
cd "$HOME/slothos-build/linux"

REPO_DIR="${REPO_DIR:-$HOME/slothos-build/slothos}"
FRAG="${1:-$REPO_DIR/build/phase1-defconfig-frag}"

make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- defconfig

if [ -f "$FRAG" ]; then
  echo "=== merging config fragment: $FRAG ==="
  ./scripts/kconfig/merge_config.sh -m .config "$FRAG"
  make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig
else
  echo "WARN: no config fragment at $FRAG — using stock arm64 defconfig"
fi

make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- -j"$(nproc)" Image dtbs modules

echo "=== Linux build complete ==="
ls -la arch/arm64/boot/Image
echo "--- H700 DTBs ---"
find arch/arm64/boot/dts/allwinner -name "*h700*" -o -name "*anbernic*" | sort
