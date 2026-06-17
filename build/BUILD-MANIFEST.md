# SlothOS Dev Unlock Image — Build Manifest (rev 2)

## Image
- **File**: `~/slothos/slothos-dev-v0.1.img`
- **Size**: 51G
- **SHA256 (rev 2)**: `3ca087ebd2ef4fdb8b0746422ecd9eb5418fb8d60b60595fa8cbcb5179d6c734`
- **SHA256 (rev 1, original)**: `b0cbfac5c85592d50c3cf8cf954a65850b5ad1c808ccb5ddb165e7ca4eac06af`
- **Base**: `~/rocknix-flash/stock-anbernic-rg35xxh.img` (untouched stock)

## What this is
A hybrid firmware image for the Anbernic RG35XX H (Allwinner H700). Built on the
signed stock boot0 + kernel (H700 BROM rejects unsigned boot0 — see
`../rg35xxh-boot-handoff.md` for the CFW debugging history). Only the rootfs
userspace is modified. Boots as stock, gives SSH dev access on first boot.

## Changes vs stock (rootfs p5, ext4 label `linuxrootfs`)

### 1. Root password
`/etc/shadow` — root entry set to SHA-512 crypt of `slothitude2026`:
```
root:$6$<salt>$<hash>:19032:0:99999:7:::
```
Original yescrypt hash backed up to `/etc/shadow.stock-bak` for diff/rollback.

### 2. SSH pubkey for root
`/root/.ssh/authorized_keys` — Rog's ed25519 pubkey:
```
ssh-ed25519 AAAA... aaron@Rog
```
`/root/.ssh` mode 700, authorized_keys mode 600, both owned root:root.

### 3. /root permissions fix
`/root` changed from stock `drwxrwxrwx` (777) to `drwxr-xr-x` (755). Stock ships
world-writable `/root`, which violates sshd StrictModes and silently breaks
pubkey auth. Fixing this is required for authorized_keys to be honored.

### 4. WiFi power_save off (NM dispatcher hook)
`/etc/NetworkManager/dispatcher.d/10-wifi-powersave-off`:
```bash
#!/bin/sh
[ "$1" = wlan0 ] && [ "$2" = up ] && iw dev wlan0 set power_save off
```
mode 755. Stock WiFi power_save kicks in ~10-15s after screen sleep and drops
the SSH session. This hook runs on every wlan0 up event.

### 5. NTP enabled (no RTC battery)
Symlinked `systemd-timesyncd.service` into `sysinit.target.wants` so the clock
syncs on boot. Without this, the device comes up at the stock build date
(2022-06-30) which breaks TLS cert validation on apt mirrors.

## sshd config
Stock ships sshd enabled via `multi-user.target.wants/ssh.service` and
`/etc/rc5.d/S01ssh`, with `PermitRootLogin yes` and `PasswordAuthentication yes`
in `/etc/ssh/sshd_config`. No changes needed — both password and pubkey auth
work out of the box once `/root` perms are fixed.

## First-boot behavior
1. Insert card in **TF1** (internal slot), power on.
2. Stock Anbernic UI boots normally (we did not touch the launcher).
3. User joins WiFi via Anbernic Settings (network `zapnet`).
4. Find the device's DHCP lease on the router (OpenWrt 192.168.0.2 →
   `/tmp/dhcp.leases`).
5. `ssh root@<device-ip>` with password `slothitude2026`, or the Rog ed25519 key.

## Flashing
Use `~/slothos/flash.sh`:
```bash
sudo ./flash.sh /dev/mmcblk0
```
Implements the proven FAT32-pre-format + dd procedure with boot0 verification.
See the script header for full details. FAT32 pre-format is ESSENTIAL — without
it, UHS-I cards fail BROM enumeration even with a valid image.

## Reproducible build
```bash
LOOP=$(sudo losetup -P -f --show ~/slothos/slothos-dev-v0.1.img)
sudo mount ${LOOP}p5 /mnt/slothos-root

# 1. Root password
HASH=$(openssl passwd -6 slothitude2026)
sudo sed -i "s|^root:[^:]*:|root:${HASH}:|" /mnt/slothos-root/etc/shadow

# 2. SSH pubkey
sudo mkdir -p /mnt/slothos-root/root/.ssh
echo 'ssh-ed25519 AAAA... aaron@Rog' | sudo tee /mnt/slothos-root/root/.ssh/authorized_keys
sudo chown -R root:root /mnt/slothos-root/root/.ssh
sudo chmod 700 /mnt/slothos-root/root/.ssh
sudo chmod 600 /mnt/slothos-root/root/.ssh/authorized_keys

# 3. /root perms
sudo chmod 755 /mnt/slothos-root/root

# 4. NM dispatcher hook
sudo tee /mnt/slothos-root/etc/NetworkManager/dispatcher.d/10-wifi-powersave-off > /dev/null <<'HOOK'
#!/bin/sh
[ "$1" = wlan0 ] && [ "$2" = up ] && iw dev wlan0 set power_save off
HOOK
sudo chmod 755 /mnt/slothos-root/etc/NetworkManager/dispatcher.d/10-wifi-powersave-off

# 5. NTP
sudo ln -sf /lib/systemd/system/systemd-timesyncd.service \
  /mnt/slothos-root/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service

sudo sync && sudo umount /mnt/slothos-root && sudo losetup -d $LOOP
```

## rev 1 → rev 2 delta
Added changes 3, 4, 5 — all discovered during first-boot verification on the
running device at 192.168.0.77. Without these, SSH is unreliable (WiFi drops,
pubkey auth rejected by StrictModes, TLS failures from wrong clock).

## Rollback
`/etc/shadow.stock-bak` preserves the original root hash. To revert to pure
stock, reflash with `~/rocknix-flash/stock-anbernic-rg35xxh.img`.
