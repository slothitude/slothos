# SlothOS Phase 1 — Dev Unlock Image

**Status:** BUILT, ready to flash
**Image:** `~/slothos/slothos-dev-v0.1.img` (51G, sha256 in .sha256)

## What this is
A modified stock Anbernic RG35XX H firmware image with:
1. Root password set to a known value (`slothitude2026`)
2. Rog's ed25519 SSH key injected into `/root/.ssh/authorized_keys`
3. SSH service already enabled (stock config had `PermitRootLogin yes`)

Boot chain is unchanged. Stock Anbernic UI still launches on boot —
the device behaves like a stock handheld, but you can SSH in over WiFi.

## Flash procedure

1. Put 64GB (or larger) microSD card in Ryan's reader. Confirm device:
   ```
   lsblk
   # typically /dev/mmcblk0
   ```
2. Run the flash script:
   ```
   cd ~/slothos
   sudo ./flash.sh /dev/mmcblk0
   ```
3. When prompted, type `WIPE` to confirm.
4. Wait for dd to finish (~5 min for 51G).
5. Eject card, insert into **TF1** slot on RG35XX H (NOT TF2).
6. Power on. Stock Anbernic logo should appear.

## First boot + getting SSH

1. On the RG35XX H, use the Anbernic UI to join WiFi `zapnet` (password: `Tobiano01`).
2. On the OpenWrt router (192.168.0.2), find the new DHCP lease.
   It will have a hostname like `ubuntu` or similar.
3. From Rog:
   ```
   ssh root@<device-ip>
   # Password: slothitude2026
   # OR key-based (automatic from Rog)
   ```
4. Verify Phase 1 success criteria:
   ```
   apt update && echo OK
   ```

## Phase 1 verification criteria (from the plan)
- [ ] `ssh root@<device-ip>` works with known password/key
- [ ] `apt update` returns 0
- [ ] Stock Anbernic UI still boots (no regression)

## Rollback
If anything goes wrong, reflash the verified stock backup:
```
# /dev/mmcblk0 must be re-formatted FAT32 first, same procedure
sudo cp ~/rocknix-flash/stock-anbernic-rg35xxh.img /tmp/restore.img
# then run flash.sh logic on /tmp/restore.img, or reuse the script
# by editing IMG path at the top.
```
The original stock image is preserved at:
`~/rocknix-flash/stock-anbernic-rg35xxh-backup-20260616-0515.img.gz`

## Known limitations (intentional, Phase 1 scope)
- SSH host keys are static (copied from stock). Production image must
  regenerate on first boot via `systemd-firstboot` or a one-shot unit.
- root login still accepts password. Phase 4 lockdown removes this.
- No SlothOS branding or UI yet (Phase 2).
- Anbernic launcher still runs stock UI on p6.
