# RG35XX H (Allwinner H700) — Boot Debugging Handoff

## Goal
Boot a custom firmware (CFW — ROCKNIX or Knulli) on an Anbernic RG35XX H handheld
(Allwinner H700 SoC) so the user can proceed to a streaming-from-handheld project.

## Device
- Anbernic RG35XX **H** (horizontal variant)
- SoC: Allwinner **H700**
- Two SD card slots: **TF1** (internal, OS) and **TF2** (external, ROMs)
- CFW MUST go in **TF1** to boot

## THE CRITICAL FINDING
**Only the STOCK Anbernic firmware boots.** Both CFW images (ROCKNIX and Knulli)
fail to boot on BOTH cards we have. This is NOT a card-format issue and NOT a
boot-signature-placement issue — it is something deeper.

## All Tests Run (in order)

| # | Image | Card | FAT32 pre-format? | boot0 at sector 16? | Booted? |
|---|-------|------|-------------------|---------------------|---------|
| 1 | Stock (dd backup) | 64GB UHS-I | NO | YES | NO |
| 2 | Stock (dd backup) | 64GB UHS-I | **YES** | YES | **YES — BOOTS** |
| 3 | Knulli gladiator-ii | 128GB | YES | NO (at sector 512) | NO |
| 4 | Knulli (boot0 patched to sector 16) | 128GB | YES | YES (copied from sector 512) | NO |
| 5 | ROCKNIX 20260601 | 128GB | YES | YES (native) | NO |
| 6 | ROCKNIX 20260601 | 64GB UHS-I | YES | YES (native) | NO |

## What Each Result Means
- **Test 2 passing** proves: the 64GB card is NOT BROM-incompatible, the device
  hardware works, the FAT32 pre-format step is ESSENTIAL (without it, even stock
  fails — likely a UHS-I controller-init timing issue).
- **Tests 5 & 6 failing** prove: the problem is NOT the card. ROCKNIX has a
  valid eGON.BT0 at sector 16 (verified byte-for-byte) on BOTH cards, applied
  with the proven FAT32 pre-format, yet does not boot. Stock on the same 64GB
  card boots fine.
- **Conclusion:** something about the CFW boot0 is being rejected by this
  device's BROM, even though it has a valid eGON.BT0 header.

## Leading Hypothesis — Secure Boot / boot0 Verification

The H700 BROM in this specific unit may enforce a signature/hash check on the
boot0 blob at sector 16. Stock boot0 (Anbernic-signed) passes; CFW boot0
(ROCKNIX/Knulli mainline U-Boot SPL) fails verification and is silently dropped.

Evidence supporting this:
- Stock boot0 and CFW boot0 have DIFFERENT branch instructions and code:
  - Stock sector 16: be04 00ea (branch far) + Anbernic stamp e629ba08
  - ROCKNIX sector 16: 16 00 ea (branch short) + stamp f181ec31 + "SPL" string
- Both are valid eGON.BT0 format, both placed correctly, yet only stock runs.

## Secondary Hypothesis — Wrong Hardware Revision / SoC Variant

The RG35XX family has multiple SoC variants:
- H313 (original RG35XX 2024)
- H700 (RG35XX H, RG35XX Plus, RG35XX 2024 newer)

CFW images are SoC-specific. The "gladiator-ii" Knulli and this ROCKNIX build
may target a slightly different board/PMIC config than this exact unit. The
stock image boots because it came FROM this unit.

## What the User Has (Verified Working Stock)

Files on Ryan (192.168.0.209, SSH aaron/7243, NOPASSWD sudo):

- ~/rocknix-flash/stock-anbernic-rg35xxh-backup-20260616-0515.img.gz — 29.27 GB, VERIFIED, boots on 64GB
- ~/rocknix-flash/stock-anbernic-rg35xxh.img — 53.7 GB decompressed
- ~/rocknix-flash/ROCKNIX-H700.aarch64-20260601.img — 2.2 GB — does NOT boot
- ~/rocknix-flash/ROCKNIX-H700.aarch64-20250517.img — 2.18 GB — untested (likely same result)
- ~/knulli-flash/knulli-h700-rg35xx-h-gladiator-ii-20250813.img — 5.6 GB — does NOT boot

## Current Card States (as of last operation)
- **64GB card in Ryan now**: has ROCKNIX flashed (Test 6). Does NOT boot.
  To restore booting stock: re-flash stock-anbernic-rg35xxh.img with FAT32 pre-format.
- **128GB card**: has ROCKNIX flashed (Test 5). Does NOT boot.
- **Stock backup is SAFE** — never overwritten, still in rocknix-flash/.

## Proven Working Procedure (for STOCK only)
```
sudo wipefs -a /dev/mmcblk0
sudo sgdisk --zap-all /dev/mmcblk0
sudo parted -s /dev/mmcblk0 mklabel gpt
sudo parted -s /dev/mmcblk0 mkpart primary fat32 0% 100%
sudo partprobe /dev/mmcblk0        # IMPORTANT — kernel does not auto-reread after parted
sleep 1
sudo mkfs.vfat -F 32 /dev/mmcblk0p1
sudo dd if=stock-anbernic-rg35xxh.img of=/dev/mmcblk0 bs=4M conv=fsync status=progress
sync
sudo blockdev --rereadpt /dev/mmcblk0
# Verify boot0:
sudo dd if=/dev/mmcblk0 bs=512 count=1 skip=16 2>/dev/null | head -c 8 | xxd
# Expect: eGON.BT0
```
Insert into TF1, power on. Boots.

## Next Steps for the Picking-Up Agent

### 1. CONFIRM the hardware revision (highest priority, free)
Have the user read the label on the back of the RG35XX H. The exact model string
matters. Also check the Anbernic firmware version on the device (Settings >
System > About) when stock is booted.

### 2. RESEARCH the actual install method for THIS revision
The user's stock firmware filename and version should drive which CFW build is
correct. Cross-reference:
- https://rocknix.org/ (supported devices list — confirm RG35XX H is supported)
- https://knulli.org/ (same)
- Reddit r/ANBERNIC, r/RG35XX — search for the EXACT firmware version + H700
- The Knulli "gladiator-ii" codename may map to a different SoC variant

### 3. TEST the "stock boot0 + CFW payload" hybrid approach
If secure boot is the issue: keep the STOCK boot0 at sector 16 (it passes BROM
verification), then overwrite only the U-Boot/kernel partitions with CFW content.
This requires understanding stock's boot chain:
```
sudo dd if=stock-anbernic-rg35xxh.img bs=512 count=128 skip=16 of=stock-boot0.bin   # extract stock boot0 (64KB)
# Flash CFW image, then overlay stock boot0:
sudo dd if=stock-boot0.bin of=/dev/mmcblk0 bs=512 seek=16 count=128 conv=fsync
```
Risk: stock boot0 expects stock partition layout (7 partitions) and a specific
U-Boot location. CFW partition layout differs. Stock boot0 may fail to find its
next stage. Test empirically.

### 4. TRY the STOCK boot0 swap on TOP of the STOCK image first (sanity check)
Flash stock image, but replace its boot0 with its own boot0. If that still
boots, the extraction/overlay technique works. Then try swapping a CFW boot0
into a stock image to see if THAT boots — narrowing whether the issue is the
boot0 itself or the partition layout.

### 5. CHECK whether the device boots from internal NAND/eMMC
If the RG35XX H has internal NAND with boot0, the SD card may be chain-loaded
from NAND, not BROM-direct. In that case, the SD card's boot0 at sector 16
doesn't even matter — the NAND boot0 reads SD partitions directly. Investigate
by booting with NO card in TF1 — does the device show anything? That
proves/disproves internal NAND presence.

### 6. FALLBACK — Source a fresh, known-correct CFW image
If all the above fails, the images we have may be wrong/corrupt/wrong-revision.
Re-download from official sources:
- ROCKNIX: https://github.com/ROCKNIX/distribution/releases
- Knulli: https://github.com/knulli-cfw/distribution/releases
Verify SHA256 after download.

## Machines
- **Ryan** (workstation with SD card reader): 192.168.0.209, SSH aaron/7243, NOPASSWD sudo
- Card mounts as /dev/mmcblk0 (either 50G=64GB or 117G=128GB)

## Hard-Won Gotchas
1. **FAT32 pre-format is ESSENTIAL** before dd, even for stock. Without it, UHS-I cards fail BROM enumeration.
2. **partprobe is required** after parted mkpart — kernel does NOT auto-reread the partition table. mkfs.vfat /dev/mmcblk0p1 will fail with "No such file or directory" without it.
3. **Knulli's boot0 lives at sector 512 (256KB)**, not sector 16. The image is GPT-layout-first. Copying it to sector 16 does NOT make it boot.
4. **SSH long-running dd** exits with code 255 when the connection closes — this is NOT a dd failure. Check actual progress via sudo kill -USR1 <dd_pid> and sudo cat /proc/<pid>/io.
5. **All 6 tests were physically verified** by the user inserting cards into TF1 and powering on. "Did not boot" = no logo, no light, no sign of life.
