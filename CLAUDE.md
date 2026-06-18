# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

SlothOS — custom firmware overlay for the Anbernic RG35XX H handheld. A Godot 4.5 kiosk UI replaces the stock `loadapp.sh` launcher, fetches ROMs from a FastAPI server on Lappy, and hands off to the device's native RetroArch cores. `README.md` has the canonical layout; this file captures what's not obvious from reading the files.

## Architecture (the parts that span files)

**Three-node system, do not confuse the roles:**

1. **Device (RG35XX H, ARM64, Allwinner H700)** — runs stock firmware + SlothOS launcher from TF1. Boots: BROM → signed boot0 → U-Boot (reads `bootlogo.bmp` from p2) → signed kernel → systemd → `/etc/init.d/launcher.sh` → `startx-slothos.sh` → Xorg on fbdev → `slothos-launch.sh` → Godot (`opengl3`, `LIBGL_ALWAYS_SOFTWARE=1`, llvmpipe). Exit code `42` from Godot = "Resume Stock UI" → exec `/mnt/vendor/ctrl/loadapp.sh`. Any other non-zero exit also falls back to stock.
2. **Lappy `192.168.0.33:8444`** — FastAPI ROM server (`rom-server/`). Scans `/mnt/seagate/ROMs/` into SQLite at `/var/lib/slothos-roms/catalog.db`, serves box art (cached at `/var/cache/slothos-roms/boxart`), serves EmulatorJS play pages for non-device clients, and hosts the netplay signaling server on `:8445`. The device downloads ROM bytes from here and launches them with its own native cores — EmulatorJS does **not** run on the device.
3. **Ryan `192.168.0.209`** — holds the 53 GB v0.2 image (`~/slothos/slothos-v0.2.img[.gz]`) and CFW boot-debugging artifacts under `~/rocknix-flash/`, `~/knulli-flash/`. The image itself is intentionally not in this repo.

**Phase 3.2 (WIP):** Godot kiosk on device will browse the Lappy catalog, download ROM, then hand off to the native emulator. Until that lands, the device UI is just the three-button menu in `ui/main.gd`.

## Commands

```bash
# ROM server (on Lappy) — restart after editing server.py/config.yaml
ssh aaron@192.168.0.33 "systemctl restart slothos-roms"

# Force a ROM rescan after adding files to /mnt/seagate/ROMs/
ssh aaron@192.168.0.33 "curl -X POST http://localhost:8444/api/scan"

# Run the ROM server locally (Lappy dev loop)
ssh aaron@192.168.0.33 "cd ~/slothos/rom-server && .venv/bin/python3 -m uvicorn server:app --host 0.0.0.0 --port 8444"

# Test the Godot UI on desktop (no device needed) — from ui/
godot --path . --rendering-driver opengl3

# Inspect the catalog DB
ssh aaron@192.168.0.33 "sqlite3 /var/lib/slothos-roms/catalog.db '.tables'"

# Flash the v0.2 image to an SD card (on Ryan, card at /dev/mmcblk0)
ssh aaron@192.168.0.209 "sudo ~/slothos/flash.sh /dev/mmcblk0"
```

No test suite exists. `test_scratch/` is a throwaway Godot project for debugging the device, not a test harness.

## Gotchas that cost real time

- **Device has no DRM/KMS** — only `xserver-xorg-video-fbdev` works. GLES/EGL via Mali is unavailable; Godot must run with `LIBGL_ALWAYS_SOFTWARE=1` (llvmpipe) and `--rendering-driver opengl3`. `MESA_GL_VERSION_OVERRIDE="3.3"` is pinned in `slothos-launch.sh`.
- **Matchbox WM was skipped** — pango/fontconfig symbol mismatch (`FcWeightFromOpenTypeDouble`) on stock Ubuntu 22.04. Godot runs fullscreen without a WM. The launch scripts still try to start it if present (no-op on device).
- **UHS-I SD cards need FAT32 pre-format** before `dd` or the device's BROM won't boot them. `build/flash.sh` does this; don't shortcut with raw `dd`.
- **All boot-critical files have `.stock-bak` siblings** — `bootlogo.bmp`, `fastbootlogo.bmp`, `/etc/init.d/launcher.sh`. Reverting any single layer is a `cp .stock-bak` away. Don't delete the backups.
- **Godot exports**: textures must be pre-imported (`.import` + `.godot/imported/*.ctex` shipped in the image). The device has no asset pipeline at runtime.
- **EmulatorJS bundle lives at `/opt/slothos-roms/emujs/` (v2) and `/opt/slothos-roms/emujs-3.1.5/` (v3)** on Lappy. `scripts/fetch-emujs.sh` installs them; needs sudo for `/opt`. Templates `play.html` (v2) and `play_v3.html` (v3) coexist.
- **ROM server config** — `rom-server/config.yaml` paths are absolute and Lappy-specific (`/mnt/seagate/ROMs`, `/var/lib/slothos-roms`, `/opt/slothos-roms`). Override with the `SLOTHOS_CONFIG` env var, not by editing the file for local dev.

## Input map (device)

`project.godot` only binds `ui_accept` (joypad btn 0 = A) and `ui_cancel` (btn 1 = B). D-pad generates `ui_up/down/left/right` via the default SDL mapping (hat 11–14). `main.gd` logs every input event while `_log_all_inputs = true` — flip to false once a mapping is confirmed.

## Where status lives

Full phase-by-phase status and historical gotchas: `C:\Users\aaron\.claude\projects\C--Users-aaron-slothos\memory\slothos.md` (auto-memory; create if missing). Build details: `build/BUILD-MANIFEST-v0.2.md`. Boot-debugging handoff: `docs/boot-handoff.md`.
