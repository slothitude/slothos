# Phase 1 — UART serial console wiring (RG35XX H)

Phase 1 is **blind without serial console**. The display panel doesn't come up
until Phase 2, so every boot diagnostic — U-Boot banner, kernel log, systemd
messages, login prompt — is only visible on UART.

## ⚠️ Voltage warning — read first

The RG35XX H UART is **3.3 V logic**. Many cheap USB-TTL adapters (especially
older FTDI cables and "Arduino" boards) default to **5 V** or are switchable.
**5 V on the SoC's RX/TX pads will damage or kill the Allwinner H700.**

Before wiring anything:

1. Confirm the adapter is set to **3.3 V** (check jumper, switch, or datasheet).
2. If the adapter has a VCC/5V pin, **do not connect it to the device** — only
   connect GND, RX, TX. The device is self-powered; the adapter must not drive
   power into it.

## What to buy (if you don't have one)

- **FTDI FT232RL breakout** (SparkFun / Adafruit / clone) — gold standard.
- **CH340 USB-TTL** — $2, works fine, set to 3.3 V.
- Avoid CP2102 modules with a fixed 3.3 V/5 V solder jumper unless you've
  metered the output.

Adapter must present **3.3 V** logic levels on TX and RX. USB side is 5 V
tolerant; that's fine.

## Pad locations

**Pad layout reference:** [linux-sunxi.org/Anbernic_RG35XX_H](https://linux-sunxi.org/Anbernic_RG35XX_H)
(this page has the canonical photo). The UART pads are near the SD card slot.
**Verify against that page before soldering** — pad silkscreen varies by
hardware revision.

Three pads are needed:

| Pad | Adapter pin | Notes |
|-----|-------------|-------|
| GND | GND         | Reference ground. |
| TX  | RX          | Device transmits → adapter receives. |
| RX  | TX          | Device receives ← adapter transmits. |

**TX/RX are crossed**: device TX goes to adapter RX, device RX goes to adapter TX.
This is the #1 mistake — if you see nothing on the terminal, swap them.

<!-- TODO: add a photo of the wired adapter once taken. Drop into docs/img/. -->

## Terminal setup

Baud **115200**, 8 data bits, no parity, 1 stop bit, no flow control (8N1).

Linux (Lappy):

```bash
# install if missing
sudo apt install screen
# adapter usually shows up as /dev/ttyUSB0 (CH340, FTDI) or /dev/ttyACM0
sudo screen /dev/ttyUSB0 115200
# exit screen: Ctrl-A then K then y
```

Alternative — `picocom` (cleaner exit with Ctrl-A Ctrl-X):

```bash
sudo picocom -b 115200 /dev/ttyUSB0
```

Windows (Rog, if you prefer to read the UART there): use `putty` in Serial
mode at `COMx`, 115200. Device Manager shows which COM port the USB-TTL
adapter took.

## What you should see at power-on

In order:

1. **BROM** — usually silent (no banner), just a brief pause.
2. **U-Boot SPL** — usually silent, hands off quickly.
3. **U-Boot proper banner** — `U-Boot 2025.xx ...`, board name, then the
   auto-boot countdown. This is the first visible text and the first
   Phase 1 success criterion.
4. **Kernel boot log** — `Starting kernel ...` then the usual Linux boot
   spew, ending at the `ext4` mount of the rootfs.
5. **systemd** — unit-start lines, then the login prompt.

If you see #3, the boot chain is working. If you see #5, Phase 1 is done.

## Troubleshooting

| Symptom | Likely cause |
|---------|--------------|
| Nothing at all on terminal | TX/RX swapped, wrong baud, adapter at 5 V (re-check!), or adapter not at 3.3 V logic. |
| Garbage characters | Wrong baud rate. Try 115200 first, then 9600, then 57600. |
| U-Boot banner then nothing | Kernel config missing `CONFIG_SERIAL_8250_CONSOLE` or DT UART node disabled. |
| Kernel boots then panics on rootfs | `CONFIG_EXT4_FS` built as module instead of `=y`, or DT MMC node disabled, or wrong `root=` path. |

## Disconnecting

Power off the device before unplugging the UART adapter. Hot-plugging the
adapter's TX/RX while the device is running can glitch the SoC.
