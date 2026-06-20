#!/bin/bash
# Build mainline U-Boot for RG35XX H — runs on Lappy.
# NOTE: U-Boot keeps arm64 code under arch/arm/, so ARCH=arm (not arm64).
# CONFIG_ARM64=y in the defconfig picks the aarch64 cross-compile path.
# Requires BL31 from ATF (build-atf.sh) — set BL31 env var if it's not at
# the default path.
set -euo pipefail
cd "$HOME/slothos-build/u-boot"

BL31_PATH="${BL31:-$HOME/slothos-build/trusted-firmware-a/build/sun50i_h616/release/bl31.bin}"
if [ ! -f "$BL31_PATH" ]; then
  echo "ERROR: BL31 not found at $BL31_PATH"
  echo "Run build-atf.sh first, or set BL31=/path/to/bl31.bin"
  exit 1
fi
export BL31="$BL31_PATH"

make ARCH=arm CROSS_COMPILE=aarch64-linux-gnu- anbernic_rg35xx_h700_defconfig
make ARCH=arm CROSS_COMPILE=aarch64-linux-gnu- -j"$(nproc)"
echo "=== U-Boot build complete ==="
ls -la u-boot-sunxi-with-spl.bin


