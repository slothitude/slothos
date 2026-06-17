# SlothOS v0.2 — Build Manifest

**Build date:** 2026-06-17
**Base image:** slothos-dev-v0.1.img (Phase 1 dev-unlock image, baked onto stock Anbernic RG35XX H firmware)
**Target:** Anbernic RG35XX H (Allwinner H700 SoC, stock kernel 4.9.170)

## Phase 2 — What's Baked In

### A. X11 + software GL stack (apt-installed via chroot)

| Package | Purpose |
|---------|---------|
| `xserver-xorg-core` 2:21.1.4 | X server |
| `xserver-xorg-video-fbdev` 1:0.5.0 | Framebuffer video driver (only path — device has no DRM/KMS) |
| `xinit` 1.4.1 | `startx` launcher |
| `xauth` 1:1.1 | X auth cookie (pulled by xinit) |
| `libgl1-mesa-dri` 23.2.1 | llvmpipe software GL renderer (no Mali EGL on fbdev) |
| `libgl1-mesa-glx` 23.0.4 | Desktop GL wrapper |
| `libpulse0` 1:15.99.1 | Audio client lib (Godot dlopens for ALSA fallback) |
| `xserver-common`, `x11-xkb-utils`, `libxcvt0`, `libxfont2` | X runtime deps |

Upgraded in place: `libegl-mesa0`, `libgbm1`, `libgl1-amber-dri`, `libglapi-mesa`, `libglx-mesa0`, `libpulse0`, `libpulsedsp`, `libpulse-mainloop-glib0`, `libgbm-dev`.

**Not installed:** `matchbox-window-manager` — has a pango/fontconfig symbol mismatch (`FcWeightFromOpenTypeDouble`) on stock Ubuntu 22.04. Godot fullscreen doesn't need a WM, so it's skipped.

### B. SlothOS runtime files (dropped in via direct filesystem copy)

| Path | Source | Purpose |
|------|--------|---------|
| `/usr/local/slothos/godot` | Godot 4.5 stable ARM64 official (126 MB) | Godot binary, static link |
| `/usr/local/slothos/ui/project.godot` | Godot project config | GLES3 compat renderer, 640x480 viewport, ui_accept/cancel joypad bindings |
| `/usr/local/slothos/ui/main.tscn` | Scene tree | Control root + BG + Logo TextureRect + Header/Subhead/Menu/Footer |
| `/usr/local/slothos/ui/main.gd` | GDScript | Joystick detection, focus nav, button→action dispatch |
| `/usr/local/slothos/ui/assets/*.png` | Logo variants | bootlogo-640x480, icon-{64,128,256}, banner-640 |
| `/usr/local/slothos/ui/assets/*.import` + `.godot/imported/*.ctex` | Godot resource cache | Pre-imported textures (avoid runtime import) |
| `/usr/local/slothos/slothos-launch.sh` | Launcher script | Sets DISPLAY/HOME, runs godot, handles exit codes (42 → stock UI) |
| `/usr/local/slothos/startx-slothos.sh` | X init wrapper | Starts Xorg with fbdev config, then execs slothos-launch.sh |
| `/etc/X11/xorg.conf` | Minimal fbdev config | Screen 640x480 @ 24bpp on `/dev/fb0`, ShadowFB on |
| `/etc/init.d/launcher.sh` | Modified | `sed Load_app="/usr/local/slothos/startx-slothos.sh"` (was `/mnt/vendor/ctrl/loadapp.sh`); stock backup at `.stock-bak` |

### C. Boot logos (p2 boot-resource partition)

| File | Source | Format |
|------|--------|--------|
| `bootlogo.bmp` | `bootlogo-640x480.bmp` | 640x480 24bpp BMP, SlothOS logo letterboxed on black |
| `fastbootlogo.bmp` | `fastbootlogo-640x480.bmp` | same |
| `bootlogo.bmp.stock-bak` | Original Anbernic | Preserved |
| `fastbootlogo.bmp.stock-bak` | Original Anbernic | Preserved |

## Boot Chain (verified end-to-end)

1. BROM → signed boot0 (sector 16, untouched)
2. U-Boot → reads `bootlogo.bmp` from p2 (**now shows SlothOS logo**)
3. U-Boot → kernel (signed Android boot image, untouched)
4. `/init` → systemd
5. `launcher.sh` → `Load_app="/usr/local/slothos/startx-slothos.sh"`
6. `startx-slothos.sh` → starts `Xorg :0 -config /etc/X11/xorg.conf`
7. `slothos-launch.sh` → exports `LIBGL_ALWAYS_SOFTWARE=1`, runs `godot --path . --rendering-driver opengl3`
8. Godot UI on panel — **SlothOS logo + 3-button menu** (Resume Stock UI / Reboot / Power Off)

## Input Map

| Button | SDL/Godot btn | Action |
|--------|---------------|--------|
| D-pad Up/Down/Left/Right | 11/12/13/14 | `ui_up/down/left/right` (focus nav) |
| A (bottom face) | 0 | `ui_accept` (activate highlighted) |
| B (right face) | 1 | `ui_cancel` (quit SlothOS → stock UI) |
| X (left face) | 2 | (unused) |
| Y (top face) | 3 | (unused) |
| Start | 6 | (unused) |

## Phase 2 Success Criteria — ALL MET

- ✅ Device boots (cold-boot, no SD card pulling)
- ✅ Shows SlothOS splash (logo + UI on panel)
- ✅ Gamepad navigates UI (D-pad up/down cycles focus)
- ✅ "Reboot" button triggers `systemctl reboot` (verified by user)

## Image Artifacts (on Ryan 192.168.0.209)

| File | Size | Purpose |
|------|------|---------|
| `~/slothos/slothos-v0.2.img` | 53.7 GB (sparse, 43 GB on disk) | Raw image, write with `dd` |
| `~/slothos/slothos-v0.2.img.gz` | ~22 GB compressed | Gzipped for distribution |
| `~/slothos/slothos-v0.2.img.gz.sha256` | checksum | Integrity check |

## Flash Procedure

```
# On Ryan with SD card at /dev/mmcblk0 (or /dev/sdX):
sudo ~/slothos/flash.sh /dev/mmcblk0
# OR directly:
zcat ~/slothos/slothos-v0.2.img.gz | sudo dd of=/dev/mmcblk0 bs=4M conv=fsync status=progress
```

The flash.sh script does the proven FAT32-pre-format + dd procedure (required for UHS-I cards on this device's BROM).

## Reverting to Stock

Two paths back to factory Anbernic firmware:
1. **Revert launcher:** `sudo cp /etc/init.d/launcher.sh.stock-bak /etc/init.d/launcher.sh`
2. **Revert boot logos:** `sudo cp /mnt/p2/bootlogo.bmp.stock-bak /mnt/p2/bootlogo.bmp && sudo cp /mnt/p2/fastbootlogo.bmp.stock-bak /mnt/p2/fastbootlogo.bmp`
3. **Reflash stock:** Flash `~/rocknix-flash/stock-anbernic-rg35xxh-backup-20260616-0515.img.gz`

Or simpler — at the SlothOS UI, select **"Resume Stock UI"** → exec's `/mnt/vendor/ctrl/loadapp.sh` (no reflashing needed).
