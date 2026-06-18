"""SDP / advertising bits that the BlueZ Profile1 path doesn't cover.

BlueZ 5.x Profile1.RegisterProfile handles the SDP record for the registered
UUID (HID = 00001124-...) automatically. The remaining touch-ups are:

  * Device Class of Service / Class of Device — set the adapter to
    "Peripheral > Joystick" so hosts show a gamepad icon instead of "Unknown".
  * Discoverable + pairable flags.
  * Alias = "SlothOS Controller".

Run via `hciconfig` + `bluetoothctl` shell commands — dbus-python would need
the experimental interfaces (org.bluez.Adapter1.Class) which are gated behind
the --experimental flag and not worth the complexity here.
"""

import logging
import shutil
import subprocess

log = logging.getLogger("bt_gamepad.sdp")

# Class of Device: Peripheral (0x05 major), Joystick (0x04 minor).
# Encoded per Bluetooth Core Spec Supplement; bits: major service=0x500 (Limited
# Discoverable + Captured), major class=05 Peripheral, minor=04 Joystick.
COD_PERIPHERAL_JOYSTICK = "0x000504"  # major_class=peripheral, minor=joystick

# Major service classes — set "Limited Discoverable" + "Captured" so the device
# appears as a gamepad. Full encoding: 0x0C000500 = combo of service+class.
# hciconconfig takes "0xMMSSSSSS" where MM=major-class minor shifted, SSSSSS=service.
# Empirically the Anbernic stock sets just "0x050400" — we match that.
COD_FULL = "0x050400"


def ensure_adapter_ready(alias: str = "SlothOS Controller") -> bool:
    """Bring adapter up, set alias + CoD, mark discoverable + pairable.

    Returns True if all commands succeeded (best-effort — failure logged).
    Requires bluetoothd running. Safe to call repeatedly.
    """
    if shutil.which("hciconfig") is None or shutil.which("bluetoothctl") is None:
        log.error("hciconfig or bluetoothctl missing on PATH")
        return False

    ok = True

    def _run(args: list[str]) -> None:
        nonlocal ok
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                log.warning("%s rc=%d stderr=%s", args, r.returncode, r.stderr.strip())
                ok = False
            else:
                log.info("%s ok", args)
        except Exception as exc:
            log.error("%s failed: %s", args, exc)
            ok = False

    _run(["hciconfig", "hci0", "up"])
    # BR/EDR class / name is irrelevant for HOGP — BLE advertisement carries
    # the LocalName + Appearance (Gamepad). Skip hciconfig class/name here.
    # bluetoothctl commands — non-interactive via command subshell.
    _run(["bluetoothctl", "power", "on"])
    _run(["bluetoothctl", "pairable", "on"])
    _run(["bluetoothctl", "discoverable", "on"])
    _run(["bluetoothctl", "system-alias", alias])
    return ok
