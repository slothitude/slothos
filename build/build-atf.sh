#!/bin/bash
# Build ARM Trusted Firmware (BL31) for Allwinner H616/H700 — runs on Lappy.
# U-Boot sunxi64 needs this blob; mainline binman refuses to ship a working
# u-boot-sunxi-with-spl.bin without it.
set -euo pipefail
cd "$HOME/slothos-build"
if [ ! -d trusted-firmware-a/.git ]; then
  git clone --depth 1 https://review.trustedfirmware.org/TF-A/trusted-firmware-a.git
fi
cd trusted-firmware-a
make CROSS_COMPILE=aarch64-linux-gnu- PLAT=sun50i_h616 DEBUG=0 -j"$(nproc)" bl31
echo "=== ATF build complete ==="
ls -la build/sun50i_h616/release/bl31.bin
# Print the absolute path so callers can capture it.
realpath build/sun50i_h616/release/bl31.bin
