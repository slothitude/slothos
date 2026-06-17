# SlothOS — Anbernic RG35XX H

Single home for everything SlothOS-related on Rog. The RG35XX H custom firmware
project: Godot kiosk UI that runs on top of the stock Anbernic firmware, fetches
ROMs from the Lappy ROM server, and launches native emulators.

## Layout

| Path | Purpose |
|------|---------|
| `ui/` | Godot 4.5 UI project (project.godot, main.gd, main.tscn, assets/) — runs on the device |
| `test_scratch/` | Minimal Godot test project (3 files) — debugging only |
| `rom-server/` | FastAPI ROM catalog/streaming server (pulled from Lappy) — runs on `192.168.0.33:8444` |
| `build/` | Image build + flash scripts, manifests (pulled from Ryan — NOT the 53 GB image itself) |
| `docs/` | `boot-handoff.md` — RG35XX H CFW boot-debugging handoff |

## Where the big stuff lives (NOT in this folder)

- **ROM library (17.8 GB, 1918 ROMs)**: `aaron@192.168.0.33:/mnt/seagate/ROMs/`
  - arcade (411, 1.9G), gba (207, 1.8G), n64 (469, 7.3G), nes (407, 137M), psx (21, 6.1G), snes (403, 605M)
  - See `rom-server/config.yaml` for how the server scans this directory.
- **SlothOS v0.2 image (53 GB raw / 29 GB gz)**: `aaron@192.168.0.209:/home/aaron/slothos/`
  - `slothos-v0.2.img`, `slothos-v0.2.img.gz` (sha256: `58b25d5bc68bed509254c0ca6c5df8ccfdae42f6334c9006a0d0be6b0710d982`)
  - Build scripts in this folder's `build/` mirror what's on Ryan.
- **CFW boot-debugging artifacts**: `aaron@192.168.0.209:~/rocknix-flash/` (stock + ROCKNIX), `~/knulli-flash/` (Knulli)

## Running architecture (do not confuse)

- **Device (RG35XX H)**: runs stock firmware + SlothOS Godot launcher from TF1. Uses its
  *native* RetroArch cores to play ROMs. EmulatorJS does NOT run on the device.
- **Lappy `:8444`**: ROM catalog + download server for the device. Serves box art,
  catalog JSON, ROM bytes. Also serves EmulatorJS play pages for non-device clients
  (Rog browser, phone).
- **Phase 3.4 (done, supersedes 3.3 search)**: BM25-only search via SQLite FTS5 — Ollama dependency removed. `/api/search` works with Ollama stopped.

## Useful commands

```bash
# SSH to the RG35XX H (when on LAN)
ssh root@<device-ip>

# Restart ROM server on Lappy
ssh aaron@192.168.0.33 "systemctl restart slothos-roms"

# Browse the ROM library
ssh aaron@192.168.0.33 "ls /mnt/seagate/ROMs/"

# Pull a fresh copy of the v0.2 image from Ryan (53 GB — make sure you have space)
scp aaron@192.168.0.209:/home/aaron/slothos/slothos-v0.2.img.gz ./
```

## Status

See `C:\Users\aaron\.claude\projects\C--Users-aaron\memory\slothos.md` for full
status (Phase 1 + 2 done, Phase 3.0 done, Phase 3.2 in progress) and the hard-won
gotchas (Godot flags, FAT32 pre-format, UHS-I boot, etc.).
