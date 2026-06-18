"""Classic BR/EDR Bluetooth HID device via hand-built SDP record + raw L2CAP.

This is the path that actually works on BlueZ 5.x for the HID *device* role:
  1. bluetoothd restarted with --compat (unlocks Profile1.RegisterProfile and
     the deprecated PSM-bindable L2CAP API).
  2. Register a Profile1 object + our hand-built HID SDP XML via
     ProfileManager1.RegisterProfile. The hand-built record is the missing
     ingredient — BlueZ's default HID device path publishes an SDP record
     lacking the HID-specific attributes (PSMs, descriptor, subclass) and
     Android refuses to open the HID channel.
  3. Open two raw L2CAP sockets via stdlib ``socket(AF_BLUETOOTH)``: PSM 17
     (control), PSM 19 (interrupt). Host connects once the SDP record
     advertises them. (We bypass PyBluez because its C extension raises
     ``PY_SSIZE_T_CLEAN`` errors on send/setsockopt with Python 3.10+.)
  4. Accept both, then pump HID reports on the interrupt socket.
"""

from __future__ import annotations

import errno
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import dbus
import dbus.service
# Attach the GLib main loop to dbus BEFORE any SystemBus object exports
# objects. Without this, dbus.service.Object.__init__ raises RuntimeError
# ("D-Bus connections must be attached to a main loop").
from dbus.mainloop.glib import DBusGMainLoop
DBusGMainLoop(set_as_default=True)
from gi.repository import GLib

# Raw AF_BLUETOOTH L2CAP constants (linux/l2cap.h, linux/socket.h).
# Using stdlib socket.socket avoids PyBluez's PY_SSIZE_T_CLEAN bugs.
AF_BLUETOOTH = 31
BTPROTO_L2CAP = 0
SOL_L2CAP = 6
L2CAP_LM = 3
L2CAP_LM_MASTER = 0x0001
L2CAP_LM_AUTH = 0x0002
L2CAP_LM_ENCRYPT = 0x0004
L2CAP_LM_TRUSTED = 0x0008
L2CAP_LM_SECURE = 0x0020

# L2CAP_OPTIONS (linux/l2cap.h) — legacy getsockopt/setsockopt for the
# struct l2cap_options. On kernel 4.9.x the listen socket inherits its
# pi->imtu/omtu/mode into accepted child sockets, so a single setsockopt
# on the listen socket governs every connection accepted from it.
#
#     struct l2cap_options {
#         __u16 omtu;
#         __u16 imtu;
#         __u16 flush_to;
#         __u8  mode;       // 0 = Basic, 1 = Retransmission, 2 = FlowCtl,
#                           // 3 = ERTM, 4 = Stream
#         __u8  fcs;
#         __u8  max_tx;
#         __u16 txwin;
#     };
L2CAP_OPTIONS = 0x01
L2CAP_MODE_BASIC = 0x00
# "<HHHBBBH" = omtu, imtu, flush_to, mode, fcs, max_tx, txwin (11 bytes)
L2CAP_OPTIONS_FMT = "<HHHBBBH"
# 672 is the Bluetooth HID Profile minimum MTU (HIDP_MIN_MTU in the spec).
L2CAP_HID_MTU = 672

# Type alias for readability — could be a PyBluez BluetoothSocket OR a raw
# socket.socket; we use the raw form below.
L2CAPSocket = socket.socket

from BluezAgent import register as register_agent
from BluezProfile import BluezProfile

log = logging.getLogger("bt_gamepad.l2cap")

# Fixed HID PSMs (Bluetooth Core Spec, Vol 3, Part A, Section 4.2).
PSM_CONTROL = 17   # 0x0011
PSM_INTERRUPT = 19  # 0x0013

# BluezGP pattern: register Profile1 under a custom UUID, NOT 0x1124.
# BlueZ's core recognises 0x1124 and installs its own internal L2CAP
# listener on PSM 17/19 (even with --noplugin=input). When Windows
# connects, the kernel may hand the connection to BlueZ's listener
# first; with the input plugin disabled BlueZ can't handle it and
# RSTs the link inside ~10 ms — manifesting as cond=25 (IN|ERR|HUP)
# on our raw socket with zero HIDP bytes received. The SDP record
# still advertises 0x1124 in ServiceClassIDList, so Windows discovers
# the HID service via SDP; only the Profile1 registration UUID differs.
HID_PROFILE_UUID = "1f16e7c0-b59b-11e3-95d2-0002a5d5c51b"
PNP_PROFILE_UUID = "00001200-0000-1000-8000-00805f9b34fb"

# The UUID we register Profile1 under. May be any unique UUID; this is the
# one BluezGP uses. The host sees only the HID UUID from the SDP record.
PROFILE_UUID = "1f16e7c0-b59b-11e3-95d2-0002a5d5c51b"

PROFILE_PATH = "/bluez/bluezgp/bt_profile"

# CoD: 0x002504 = Peripheral / Joystick / (no services).
#   major service bits = 0x20 (Limited Discoverable Mode) | 0x04 (Capturing)
#   Actually: 0x002504 -> major device class 0x05 (Peripheral),
#             minor 0x04 (Joystick). See Bluetooth Assigned Numbers.
DEVICE_CLASS = "002504"


def _hciconfig_up() -> None:
    """Bring hci0 up. With bluetoothd --noplugin=* the adapter is not
    auto-powered, so this is required before Adapter1.Powered works.
    """
    try:
        subprocess.run(
            ["hciconfig", "hci0", "up"],
            check=True, capture_output=True, text=True, timeout=5,
        )
    except subprocess.CalledProcessError as exc:
        log.warning(
            "hciconfig hci0 up failed (rc=%d): %s",
            exc.returncode, (exc.stderr or "").strip(),
        )
    except Exception as exc:
        log.warning("hciconfig hci0 up failed: %s", exc)


def _set_class_of_device() -> None:
    """Force Class of Device to 0x000508 (Peripheral/Joystick).

    Matches the working RPi Zero W HID gamepad projects (HIDpi et al.) —
    Major Device Class = Peripheral (0x05), Minor Device Class = Joystick
    (0x04 << 2 = 0x10... actually the spec layout puts Joystick at
    minor=0x01 in bits 2-5, encoded as 0x04 in the byte; total minor+major
    comes to 0x0508).

    We deliberately do NOT set the "Capturing" service-class bit (bit 13)
    that older code used (0x002508) — no working RPi HID project sets it,
    and Windows' HID stack is conservative about extra service-class bits.

    BlueZ's external Profile1.RegisterProfile path does NOT update CoD
    from the profile's subclass; the Realtek firmware silently ignores
    ``btmgmt class`` and main.conf ``Class =``. The only thing that works
    is a direct ``HCI_Write_Class_Of_Device`` (ogf=0x03 ocf=0x0024) with
    the 3-byte CoD payload in little-endian.
    """
    # 0x000508 → little-endian bytes: 0x08, 0x05, 0x00
    try:
        subprocess.run(
            ["hcitool", "-i", "hci0", "cmd", "0x03", "0x0024",
             "0x08", "0x05", "0x00"],
            check=True, capture_output=True, text=True, timeout=5,
        )
        log.info("CoD set to 0x000508 (Peripheral/Joystick)")
    except Exception as exc:
        log.warning("HCI Write Class of Device failed: %s", exc)


class L2CAPHIDServer:
    """Owns the Profile1 registration + raw L2CAP sockets + accept loop."""

    ADAPTER_PATH = "/org/bluez/hci0"

    def __init__(self, sdp_record_path: str, alias: str) -> None:
        self.sdp_record_path = Path(sdp_record_path)
        self.alias = alias
        self.bus: Optional[dbus.Bus] = None
        self.profile: Optional[BluezProfile] = None
        self.profile_pnp: Optional[BluezProfile] = None
        self.agent = None
        self.sock_ctrl: Optional[L2CAPSocket] = None
        self.sock_intr: Optional[L2CAPSocket] = None
        # Connected client sockets (set on accept, cleared on disconnect).
        self.client_intr: Optional[L2CAPSocket] = None
        self.client_ctrl: Optional[L2CAPSocket] = None
        self._client_lock = threading.Lock()
        self._accept_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._loop: Optional[GLib.MainLoop] = None
        # GLib source IDs for io_add_watch on ctrl/intr client sockets — kept
        # so we can remove them on disconnect. Replaces the threaded drainer
        # (Python thread startup is ~5–10 ms, longer than Windows 11's PSM 17
        # handshake window; the event-driven callback fires in <1 ms).
        self._ctrl_watch: Optional[int] = None
        self._intr_watch: Optional[int] = None
        # Hook fired right after both channels come up — lets the caller mark
        # the state dirty so a baseline INPUT report is emitted immediately.
        self.on_connect: Optional[callable] = None

    # ---------- adapter + SDP registration ----------

    def _setup_adapter(self) -> None:
        # Bring hci0 up at the kernel level first.
        _hciconfig_up()
        # Then drive Adapter1 properties via D-Bus (BlueZ 5.x ignores the
        # legacy hciconfig class/name/scan on most distros).
        self.bus = dbus.SystemBus()
        adapter = dbus.Interface(
            self.bus.get_object("org.bluez", self.ADAPTER_PATH),
            "org.freedesktop.DBus.Properties",
        )
        try:
            adapter.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True, variant_level=1))
            log.info("adapter Powered=true")
        except Exception as exc:
            log.warning("Adapter1.Powered=true failed: %s", exc)
        try:
            adapter.Set("org.bluez.Adapter1", "Alias",
                        dbus.String(self.alias, variant_level=1))
            log.info("adapter Alias=%r", self.alias)
        except Exception as exc:
            log.warning("Adapter1.Alias failed: %s", exc)
        try:
            adapter.Set("org.bluez.Adapter1", "Pairable",
                        dbus.Boolean(True, variant_level=1))
        except Exception as exc:
            log.warning("Adapter1.Pairable failed: %s", exc)
        try:
            adapter.Set("org.bluez.Adapter1", "Discoverable",
                        dbus.Boolean(True, variant_level=1))
        except Exception as exc:
            log.warning("Adapter1.Discoverable failed: %s", exc)
        # auth+encrypt on the adapter (kernel-enforced for all links).
        for flag in ("auth", "encrypt"):
            try:
                subprocess.run(["hciconfig", "hci0", flag],
                               check=True, capture_output=True, timeout=5)
            except Exception as exc:
                log.warning("hciconfig hci0 %s failed: %s", flag, exc)
        log.info("adapter ready: alias=%r pairable discoverable, AUTH+ENCRYPT set",
                 self.alias)

    def _force_cod_after_profile(self) -> None:
        """Re-apply CoD after Profile1 registration. BlueZ clears CoD when an
        external profile is registered (because the external-profile path
        doesn't propagate the profile's subclass to the kernel like built-in
        plugins do). Must be called AFTER ``RegisterProfile``.
        """
        _set_class_of_device()

    def _register_profile(self) -> None:
        # Register the SSP Agent FIRST — its existence with DisplayYesNo
        # capability makes BlueZ request MITM-protected SSP, producing a
        # Type 5 (Authenticated Combination) link key. Windows 11 HID
        # requires Type 5; with no agent registered BlueZ falls back to
        # Type 4 (Unauthenticated) and Windows refuses to enumerate.
        self.bus = dbus.SystemBus()
        try:
            self.agent = register_agent(self.bus)
        except Exception as exc:
            log.warning("Agent registration failed: %s — Type 5 keys unavailable", exc)

        manager = dbus.Interface(
            self.bus.get_object("org.bluez", "/org/bluez"),
            "org.bluez.ProfileManager1",
        )

        # HID profile (UUID 0x1124) — primary service.
        record_xml = self.sdp_record_path.read_text(encoding="utf-8")
        opts = {
            "ServiceRecord": record_xml,
            "Role": "server",
            # Windows 11 / Android require authenticated+encrypted L2CAP for
            # HID. With False the host connects, BlueZ rejects the security
            # request (HCI status 0x0E = "rejected due to security reasons"),
            # and the host disconnects within ~25 ms.
            "RequireAuthentication": dbus.Boolean(True),
            "RequireAuthorization": dbus.Boolean(False),
        }
        self.profile = BluezProfile(self.bus, PROFILE_PATH)
        manager.RegisterProfile(PROFILE_PATH, HID_PROFILE_UUID, opts)
        log.info("Profile1 registered (UUID %s) with hand-built SDP record",
                 HID_PROFILE_UUID)

        # PnP profile (UUID 0x1200) — override BlueZ's auto-generated record
        # which has bogus VendorIDSource/VID/PID. Windows looks up driver
        # matches by VID/PID; Linux Foundation / 0x0246 has no driver so
        # HidBth fails to start. We masquerade as Xbox 360 controller.
        pnp_path = self.sdp_record_path.parent / "sdp_record_pnp.xml"
        if pnp_path.exists():
            try:
                pnp_xml = pnp_path.read_text(encoding="utf-8")
                pnp_opts = {
                    "ServiceRecord": pnp_xml,
                    "Role": "server",
                    "RequireAuthentication": dbus.Boolean(False),
                    "RequireAuthorization": dbus.Boolean(False),
                }
                self.profile_pnp = BluezProfile(self.bus, PROFILE_PATH + "_pnp")
                manager.RegisterProfile(PROFILE_PATH + "_pnp", PNP_PROFILE_UUID, pnp_opts)
                log.info("PNP Profile1 registered (UUID %s) — VID/PID overridden",
                         PNP_PROFILE_UUID)
            except Exception as exc:
                log.warning("PNP profile registration failed: %s", exc)

        # BlueZ clears CoD when an external profile is registered — re-apply.
        self._force_cod_after_profile()
        # NOTE: an earlier version of this code called ``sdptool del 0x10000``
        # here, believing that handle held BlueZ's auto-generated PNP. It does
        # not — 0x10000 is the FIRST free handle, which is exactly where our
        # own HID record (registered above) lands. Calling ``sdptool del
        # 0x10000`` therefore deleted our own HID service from SDP. Windows
        # then had nothing to discover during pairing → no HID enumeration →
        # no PSM 17 connection. We rely on ``--noplugin=deviceinfo`` to keep
        # BlueZ from auto-generating a PNP record in the first place; our
        # PNP Profile1 registration above is the sole PNP source.

    # ---------- L2CAP sockets ----------

    def _adapter_bdaddr(self) -> str:
        """Read hci0's BD_ADDR so we bind L2CAP listeners to the exact
        adapter that's advertising the SDP record. Binding to wildcard
        ``00:00:00:00:00:00`` works on Broadcom-based chips but on Realtek
        the kernel can route the listen socket to the wrong interface —
        matches the pattern used by every working RPi Zero W HID project
        (HIDpi, mitxela, Douglas6).
        """
        try:
            out = subprocess.run(
                ["hciconfig", "hci0"], capture_output=True, text=True, timeout=5,
            ).stdout
            # Line looks like: "hci0:   Type: Primary  Bus: UART"
            # followed by "BD Address: AA:BB:CC:DD:EE:FF  ..."
            for line in out.splitlines():
                if "BD Address:" in line:
                    return line.split("BD Address:")[1].split()[0]
        except Exception as exc:
            log.warning("hciconfig hci0 parse failed: %s — using wildcard", exc)
        return "00:00:00:00:00:00"

    def _bind_l2cap(self, psm: int) -> L2CAPSocket:
        """Bind a raw AF_BLUETOOTH L2CAP STREAM socket pinned to Basic mode.

        The Bluetooth HID Profile spec mandates L2CAP Basic mode on PSM
        0x11/0x13. On Linux 4.9.x the listen socket's L2CAP mode defaults
        to ERTM (0x03) for SOCK_STREAM — the kernel auto-sends an ERTM
        Configure Request as soon as a remote connects. Windows 11's
        HidBth class driver rejects ERTM on the HID PSMs with
        "Configuration failed - unacceptable parameters" and, even after
        we fall back to Basic mode, refuses to enumerate the device
        (observed via btmon: PSM 17 connect → our ERTM offer → Windows
        rejects → we retry Basic → Windows accepts then immediately
        sends L2CAP Disconnection Request). The fix is to set
        L2CAP_OPTIONS with mode=Basic on the listen socket before
        listen(); the kernel inherits those options into accepted child
        sockets and advertises Basic from the first frame.

        IMTU/OMTU = 672 is the HID Profile minimum (HIDP_MIN_MTU).
        Flush timeout = 0xFFFF (infinite) is the BR/EDR default.

        Uses stdlib ``socket.socket`` so ``setsockopt`` actually works
        (PyBluez's wrapper raises PY_SSIZE_T_CLEAN on Python 3.10+).

        We deliberately do **not** set ``L2CAP_LM`` (auth|encrypt|trusted)
        — every working RPi Zero W HID gamepad project (HIDpi, mitxela,
        Douglas6) binds raw with no L2CAP_LM at all. Encryption still
        comes up correctly because the link key (Type 5, MITM) is already
        established at pairing time; the kernel enforces encryption at
        the HCI layer regardless of L2CAP_LM.
        """
        sock = socket.socket(AF_BLUETOOTH, socket.SOCK_STREAM, BTPROTO_L2CAP)
        # Pin to Basic mode BEFORE bind/listen so the kernel applies it
        # to every accepted child socket. Set on the listen socket;
        # setting after accept() is too late — the kernel has already
        # emitted the (ERTM) Configure Request by the time accept()
        # returns the child fd.
        opts = struct.pack(
            L2CAP_OPTIONS_FMT,
            L2CAP_HID_MTU,     # omtu
            L2CAP_HID_MTU,     # imtu
            0xFFFF,            # flush_to (infinite)
            L2CAP_MODE_BASIC,  # mode
            0,                 # fcs (default)
            0,                 # max_tx (default)
            0,                 # txwin (default)
        )
        sock.setsockopt(SOL_L2CAP, L2CAP_OPTIONS, opts)
        # Verify the kernel actually accepted Basic mode.
        got = sock.getsockopt(SOL_L2CAP, L2CAP_OPTIONS, struct.calcsize(L2CAP_OPTIONS_FMT))
        parsed = struct.unpack(L2CAP_OPTIONS_FMT, got)
        if parsed[3] != L2CAP_MODE_BASIC:
            raise RuntimeError(
                "kernel refused L2CAP_OPTIONS mode=Basic on PSM %d "
                "(got mode=0x%02x) — Windows HidBth will reject this socket"
                % (psm, parsed[3]))
        log.info("L2CAP PSM %d pinned: omtu=%d imtu=%d mode=Basic flush=0x%04x",
                 psm, parsed[0], parsed[1], parsed[2])
        # Bind to the exact adapter BD_ADDR (HIDpi/mitxela pattern).
        bdaddr = self._adapter_bdaddr()
        sock.bind((bdaddr, psm))
        sock.listen(1)
        log.info("listening on PSM %d bound to %s (Basic mode, no L2CAP_LM)",
                 psm, bdaddr)
        return sock

    # ---------- accept loop ----------

    def _accept_loop(self) -> None:
        """Accept control + interrupt connections, in that order.

        Host connects control first (handshake), then interrupt (data). We
        block-accept control, then interrupt, then mark connected. On either
        side disconnecting, we reset and re-accept.
        """
        assert self.sock_ctrl is not None and self.sock_intr is not None
        while not self._stop.is_set():
            c_ctrl = None
            c_intr = None
            try:
                log.info("waiting for control channel...")
                c_ctrl, cinfo_ctrl = self.sock_ctrl.accept()
                log.info("control channel connected from %s", cinfo_ctrl)
                # Attach a GLib io_add_watch on the control socket so the
                # HIDP handshake handler fires in <1 ms when Windows sends
                # SET_PROTOCOL / GET_REPORT — much faster than spinning a
                # Python thread (which was ~5–10 ms, longer than Windows'
                # PSM 17 handshake window).
                self._attach_ctrl_watch(c_ctrl)
                log.info("waiting for interrupt channel...")
                c_intr, cinfo_intr = self.sock_intr.accept()
                log.info("interrupt channel connected from %s", cinfo_intr)
                with self._client_lock:
                    self.client_intr = c_intr
                    self.client_ctrl = c_ctrl
                self._connected.set()
                # Let the caller push a baseline INPUT report so the host
                # enumerates the device (Android won't show a gamepad until
                # it sees at least one).
                if self.on_connect is not None:
                    try:
                        self.on_connect()
                    except Exception as exc:
                        log.warning("on_connect callback raised: %s", exc)
                # Block until either side disconnects. We poll the connected
                # flag from a GLib timeout (cheaper than a thread per
                # channel) — the io_watch handlers below clear it.
                while self._connected.is_set() and not self._stop.is_set():
                    time.sleep(0.5)
                # Interrupt gone — close the control peer so the watch exits.
                try:
                    c_ctrl.close()
                except Exception:
                    pass
            except OSError as exc:
                if not self._stop.is_set():
                    log.warning("accept loop error: %s — retrying", exc)
                    time.sleep(1.0)
            finally:
                self._detach_ctrl_watch()
                with self._client_lock:
                    if self.client_intr is not None:
                        try:
                            self.client_intr.close()
                        except Exception:
                            pass
                        self.client_intr = None
                self._connected.clear()
                try:
                    if 'c_ctrl' in dir() and c_ctrl is not None:
                        c_ctrl.close()
                except Exception:
                    pass
                if not self._stop.is_set():
                    log.info("connection closed; re-listening")

    # ---------- GLib io_add_watch handlers (run on main loop) ----------

    def _attach_ctrl_watch(self, ctrl: L2CAPSocket) -> None:
        """Attach a GLib io_add_watch on the control-channel socket.

        The watch fires on the main loop's thread within <1 ms of data
        arriving — no thread startup. We pass the socket via closure.
        """
        self._detach_ctrl_watch()
        fd = ctrl.fileno()
        # GLib GIOCondition bitmask (GIOCondition enum):
        #   IO_IN=1, IO_PRI=2, IO_OUT=4, IO_ERR=8, IO_HUP=16, IO_NVAL=32
        # We watch for: data ready (IN) + hang up (HUP) + error (ERR).
        watch_cond = GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR  # = 25
        self._ctrl_watch = GLib.io_add_watch(
            fd, watch_cond,
            lambda src, cond: self._on_ctrl_ready(ctrl, cond),
        )
        log.debug("attached ctrl io_watch fd=%d id=%s cond=%d", fd, self._ctrl_watch, watch_cond)

    def _detach_ctrl_watch(self) -> None:
        if self._ctrl_watch is not None:
            try:
                GLib.source_remove(self._ctrl_watch)
            except Exception:
                pass
            self._ctrl_watch = None

    def _on_ctrl_ready(self, ctrl: L2CAPSocket, cond: int) -> bool:
        """Called by main loop when control socket has data or hung up.

        Returns True to keep the watch alive, False to remove it.
        """
        if cond & (GLib.IO_HUP | GLib.IO_ERR):
            log.info("control socket HUP/ERR (cond=%d) — disconnecting", cond)
            self._connected.clear()
            return False
        try:
            data = ctrl.recv(64)
        except (socket.timeout, TimeoutError):
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            log.info("control socket closed: %s", exc)
            self._connected.clear()
            return False
        if data == b"":
            log.info("control socket orderly disconnect")
            self._connected.clear()
            return False
        log.debug("ctrl recv %d bytes: %s", len(data), data.hex())
        # Respond HANDSHAKE_SUCCESSFUL (0x00) to any host->device HIDP
        # message that expects a response (SET_PROTOCOL, GET_REPORT, etc.).
        # See HIDP spec §5.3.1 message types.
        try:
            ctrl.send(b"\x00")
            log.debug("ctrl sent HANDSHAKE 0x00")
        except OSError as exc:
            log.info("ctrl send failed: %s", exc)
            self._connected.clear()
            return False
        return True

    def _drain_ctrl(self, ctrl: L2CAPSocket) -> None:
        """Consume host->device HIDP messages on the control channel.

        Per HIDP spec the high nibble of byte 0 is the message type:
          0x0n = HANDSHAKE       (device->host response)
          0x1n = HID_CONTROL
          0x3n = DATA
          0x4n = (host -> device): GET_REPORT (n=report-type)
          0x5n = SET_REPORT
          0x6n = GET_PROTOCOL / 0x7n = SET_PROTOCOL
        The right answer for nearly every host->device probe is
        HANDSHAKE_SUCCESSFUL = 0x00 — we don't actually implement GET/SET
        semantics, we just stop the host from declaring us non-conforming.
        """
        ctrl.settimeout(1.0)
        while not self._stop.is_set():
            try:
                data = ctrl.recv(64)
            except (socket.timeout, TimeoutError):
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                if "timed out" in str(exc).lower():
                    continue
                log.info("control socket closed: %s", exc)
                return
            if data == b"":
                log.info("control socket orderly disconnect")
                return
            if data:
                log.debug("ctrl recv %d bytes: %s", len(data), data.hex())
                # Respond HANDSHAKE_SUCCESSFUL to any message that expects one.
                try:
                    if len(data) >= 1:
                        ctrl.send(b"\x00")
                        log.debug("ctrl sent HANDSHAKE 0x00")
                except OSError as exc:
                    log.info("ctrl send failed: %s", exc)
                    return

    def _drain_until_closed(self, intr: L2CAPSocket, ctrl: L2CAPSocket) -> None:
        """Block while the connection is up; consume any HANDOFF messages.

        PyBluez's L2CAP recv() can raise either ``socket.timeout`` or a plain
        ``OSError('timed out')`` — match on the message text to be robust.
        EAGAIN/EWOULDBLOCK also means "no data, retry" on a timeout-configured
        SEQPACKET socket — do not treat as disconnect.
        """
        intr.settimeout(1.0)
        while not self._stop.is_set():
            try:
                data = intr.recv(64)
            except (socket.timeout, TimeoutError):
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                if "timed out" in str(exc).lower():
                    continue
                log.info("interrupt socket closed: %s", exc)
                return
            if data == b"":
                log.info("interrupt socket orderly disconnect")
                return
            # Host -> device messages on the interrupt channel are rare;
            # most host traffic (SET_REPORT etc.) lands on control. Log only.
            if data:
                log.debug("intr recv %d bytes: %s", len(data), data.hex())

    # ---------- public API ----------

    def start(self) -> None:
        self._setup_adapter()
        self._register_profile()
        self.sock_ctrl = self._bind_l2cap(PSM_CONTROL)
        self.sock_intr = self._bind_l2cap(PSM_INTERRUPT)
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="l2cap-accept", daemon=True,
        )
        self._accept_thread.start()

    def serve(self) -> None:
        """Run the GLib main loop on the calling thread. Blocks until stop()."""
        self._loop = GLib.MainLoop()
        try:
            self._loop.run()
        except KeyboardInterrupt:
            self.stop()

    def stop(self) -> None:
        log.info("stopping L2CAP HID server")
        self._stop.set()
        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass
        for sock in (self.sock_ctrl, self.sock_intr):
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        with self._client_lock:
            if self.client_intr is not None:
                try:
                    self.client_intr.close()
                except Exception:
                    pass
                self.client_intr = None
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
        # Unregister profile so a restart is clean.
        if self.bus is not None:
            try:
                manager = dbus.Interface(
                    self.bus.get_object("org.bluez", "/org/bluez"),
                    "org.bluez.ProfileManager1",
                )
                manager.UnregisterProfile(PROFILE_PATH)
                log.info("Profile1 unregistered")
            except Exception as exc:
                log.warning("UnregisterProfile failed: %s", exc)

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def send_report(self, report: bytes) -> bool:
        """Send a HID report (already prefixed with 0xA1, report-id, ...) on
        the interrupt channel. Returns False if no host is connected.

        Raw ``socket.send`` on a SOCK_STREAM (basic L2CAP) socket writes
        one HIDP INPUT report per call.
        """
        with self._client_lock:
            sock = self.client_intr
        if sock is None:
            return False
        try:
            sock.send(bytes(report))
            return True
        except OSError as exc:
            log.warning("send_report failed: %s — marking disconnected", exc)
            self._connected.clear()
            return False
        except Exception as exc:
            log.warning("send_report non-OSError: %s", exc)
            return False
