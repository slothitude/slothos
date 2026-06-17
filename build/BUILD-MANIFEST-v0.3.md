# SlothOS v0.3 — Build Manifest

**Build date:** 2026-06-18
**Base image:** `slothos-v0.2.img` (Phase 2 — X11/llvmpipe stack + SlothOS launcher)
**Target:** Anbernic RG35XX H (Allwinner H700 SoC, stock kernel 4.9.170)

## Phase 3.5 — What's Baked In

v0.3 is an **overlay over v0.2** — no apt changes, no kernel changes, no partition layout changes. It refreshes files under `/usr/local/slothos/` and adds the search scene split.

### A. UI source refresh (replaces files under `/usr/local/slothos/ui/`)

| Path | Change |
|------|--------|
| `library.gd` | **Rewritten** — drops ~200 lines of slot-wheel search code; ⌕ tab now `change_scene_to_file("res://search.tscn")`. Adds responsive layout (`_apply_responsive_layout`), DetailPanel update on focus change, dynamic `PAGE_SIZE` based on viewport. |
| `library.tscn` | Adds `DetailPanel` + `DetailLabel` nodes above `Footer`. Grid bottom offset adjusted to `-120`. |
| `search.gd` | **NEW** — QWERTY grid builder (3 rows × 10 cells: Q–P, A–L+⌫, Z–M+`.`/`_`+`↵`), `_apply_key` types into `_query`, `_submit_search` POSTs `/api/search`. Hidden LineEdit captures physical keyboard input on desktop. B → `change_scene_to_file("res://library.tscn")`. |
| `search.tscn` | **NEW** — TopBar (QueryLabel + Go button) + hidden LineEdit + Keyboard GridContainer + PageHeader + results Grid + Footer. |
| `rom_cell.gd` | **NEW** — `class_name RomCell` shared helper. Static methods: `build_cell`, `populate_cell`, `clear_cell`, `format_size`, `get_texture_rect`, `set_boxart`, `apply_responsive`. Used by both library.gd and search.gd. |
| `settings.cfg` | Adds `catalog.auto_search = false` (debounced auto-submit; off by default for slow device networks). |
| `main.gd` / `main.tscn` / `project.godot` | Unchanged from v0.2 (Browse menu item still calls `change_scene_to_file("res://library.tscn")`). |

### B. Launcher refresh (`/usr/local/slothos/`)

| Path | Change |
|------|--------|
| `slothos-launch.sh` | **Updated** — restores the `rc=43` case that execs `/tmp/slothos-launch-game.sh`. v0.2's shipped copy was missing this; library.gd writes the one-shot launcher on download-then-launch, so without rc=43 the launch path silently falls through to stock UI. |

### C. No changes from v0.2

- X11 + fbdev + llvmpipe stack (apt layer untouched)
- `/etc/X11/xorg.conf` (640×480 fbdev)
- `/etc/init.d/launcher.sh` (already points at `startx-slothos.sh`)
- p2 boot-resource partition (SlothOS bootlogos carry over from v0.2; no art change)
- Boot chain (BROM → boot0 → U-Boot → kernel → systemd → launcher.sh → startx-slothos.sh → slothos-launch.sh → Godot)

## Server-side prerequisite

`rom-server/server.py:_build_catalog_snapshot` now includes `description` in the `/api/catalog.json` payload. The detail panel reads this field — **deploy the updated server.py to Lappy before booting v0.3**, otherwise the DetailPanel will only show title/system/size.

```bash
ssh aaron@192.168.0.33 "systemctl restart slothos-roms"
ssh aaron@192.168.0.33 "curl -s http://localhost:8444/api/catalog.json | head -c 200"
```

## Boot Chain (unchanged from v0.2)

1. BROM → signed boot0 (sector 16)
2. U-Boot → reads `bootlogo.bmp` from p2 (SlothOS logo)
3. U-Boot → signed kernel
4. `/init` → systemd
5. `launcher.sh` → `Load_app="/usr/local/slothos/startx-slothos.sh"`
6. `startx-slothos.sh` → `Xorg :0 -config /etc/X11/xorg.conf`
7. `slothos-launch.sh` → `LIBGL_ALWAYS_SOFTWARE=1` + `godot --path . --rendering-driver opengl3`
8. Godot UI on panel — Browse ROMs menu → library.tscn → ⌕ tab → search.tscn

## Input Map (unchanged from v0.2)

| Button | SDL/Godot btn | Action |
|--------|---------------|--------|
| D-pad Up/Down/Left/Right | 11/12/13/14 | `ui_up/down/left/right` |
| A (bottom face) | 0 | `ui_accept` (type letter / activate cell / Go) |
| B (right face) | 1 | `ui_cancel` (back to library / main) |
| L shoulder | 9 / axis 4 + | `ui_page_up` (prev page in library) |
| R shoulder | 10 / axis 5 + | `ui_page_down` (next page in library) |

## Phase 3.5 Success Criteria

To verify on device after flashing:

- [ ] Cold boot reaches SlothOS UI (no regression from v0.2)
- [ ] Browse ROMs → grid renders with cache-first load
- [ ] DetailPanel updates as D-pad moves between cells (shows description where backfilled)
- [ ] ⌕ tab transitions to search scene
- [ ] QWERTY grid navigable via D-pad; A types letters into QueryLabel
- [ ] ⌫ deletes; ↵ cell submits POST `/api/search`
- [ ] Search results render in grid; boxart lazy-loads
- [ ] B from search returns to library (cache-first = instant)
- [ ] Download ROM in browse → progress bar → completes → writes `/tmp/slothos-launch-game.sh` → Godot exits 43 → `slothos-launch.sh` execs the launcher → RetroArch runs
- [ ] Resize window on desktop Rog test: 640×480 → 3 columns, 1920×1080 → 6 columns

## Image Artifacts (on Ryan 192.168.0.209)

| File | Size | Purpose |
|------|------|---------|
| `~/slothos/slothos-v0.3.img` | ~53 GB (sparse) | Raw image, write with `dd` / `zcat` |
| `~/slothos/slothos-v0.3.img.gz` | ~22 GB compressed | Gzipped for distribution |
| `~/slothos/slothos-v0.3.img.gz.sha256` | checksum | Integrity check |

## Build Procedure

```bash
# On Ryan (192.168.0.209):
cd ~/slothos
# 1. Pull latest ui/ + build/ from Forgejo/git (after pushing from Rog)
# 2. Build v0.3 from v0.2 base:
sudo ./build/build-v0.3.sh
# 3. Patch p2 + gzip:
sudo ./build/finalize-v0.3.sh
# 4. Flash to SD card:
sudo ./build/flash-v0.3.sh /dev/mmcblk0
```

The `flash-v0.3.sh` script does the proven FAT32-pre-format + dd procedure (required for UHS-I cards on this device's BROM) and verifies the eGON.BT0 magic at sector 16.

## Reverting to v0.2

```bash
sudo ~/slothos/build/flash-v0.2.sh /dev/mmcblk0
```

Or simpler — on a running v0.3 device, the launcher chain is identical to v0.2; the only diff is UI scripts. A `git checkout v0.2` of the `ui/` directory + `cp` to `/usr/local/slothos/ui/` + reboot restores v0.2 behaviour without reflashing.

## Reverting to stock

Same as v0.2:
1. `sudo cp /etc/init.d/launcher.sh.stock-bak /etc/init.d/launcher.sh`
2. `sudo cp /mnt/p2/bootlogo.bmp.stock-bak /mnt/p2/bootlogo.bmp`
3. `sudo cp /mnt/p2/fastbootlogo.bmp.stock-bak /mnt/p2/fastbootlogo.bmp`
4. Reboot

Or from SlothOS UI: **Resume Stock UI** (exit code 42 → exec `/mnt/vendor/ctrl/loadapp.sh`).
