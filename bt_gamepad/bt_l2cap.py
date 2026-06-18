"""Raw L2CAP HID transport.

BlueZ 5.x's Profile1.NewConnection does not reliably fire for classic BR/EDR
HID — the disabled `input` plugin was the only thing that owned that path, and
Profile1 is meant for non-standard profiles. So we open L2CAP sockets directly
on the two HID PSMs and handle framing ourselves. The kernel routes incoming
connections to us because nothing else is listening (verified by bind() probe).

PSM 0x11 = HID Control (host→device transactions: GET_REPORT, SET_PROTOCOL, …)
PSM 0x13 = HID Interrupt (device→host DATA reports at our discretion)

Pairing/SDP/CoD advertisement stays with bluetoothd + our Profile1
registration (kept for the UUID broadcast) — we just don't rely on its
NewConnection callback.

Wire format on Interrupt channel (HID 1.1 §7.2):
    byte 0   : 0xA1 (DATA | Input | ReportID-in-low-nibble)
    bytes 1..: report body (no Report ID prefix in body because the type byte
               already encodes the low nibble; we set ReportID=1 in the descriptor)

Control channel receives class-specific transactions (high nibble of byte 0
identifies the type). We answer GET_REPORT with the current state and silently
accept SET_PROTOCOL / SET_REPORT; everything else is logged and dropped.
"""

import errno
import logging
import os
import socket
import threading
import time
from typing import Callable, Optional

import dbus
import dbus.service
from gi.repository import GLib

log = logging.getLogger("bt_gamepad.l2cap")

BLUEZ_NAME = "org.bluez"
BLUEZ_OBJ = "/org/bluez"
PROFILE_MANAGER_IFACE = "org.bluez.ProfileManager1"
PROFILE_IFACE = "org.bluez.Profile1"

PSM_HID_CONTROL = 0x11
PSM_HID_INTERRUPT = 0x13

# HID transaction types (high nibble of byte 0 on the control channel).
HID_GET_REPORT      = 0x40  # host requests a report
HID_SET_REPORT      = 0x50  # host writes a report (e.g., LED rumble config)
HID_GET_PROTOCOL    = 0x60  # host asks boot vs report protocol
HID_SET_PROTOCOL    = 0x70  # host switches protocol mode
HID_GET_IDLE        = 0x20
HID_SET_IDLE        = 0x30
HID_DATA            = 0xA0  # device → host (high nibble 0xA)
HID_HANDSHAKE       = 0x00  # ACK/NACK of a transaction

# Response codes for HANDSHAKE (low nibble) — HID 1.11 §7.3.2.
HANDSHAKE_SUCCESSFUL           = 0x00
HANDSHAKE_NOT_READY            = 0x01
HANDSHAKE_ERR_INVALID_REPORT   = 0x02
HANDSHAKE_ERR_UNSUPPORTED_REQ  = 0x03
HANDSHAKE_ERR_INVALID_PARAM    = 0x04


class L2CAPTransport:
    """Owns the two L2CAP server sockets + accepted connections.

    Calling code (main.py) supplies:
      - get_state_snapshot() -> bytes : current report body, called for GET_REPORT
      - on_host_connected() / on_host_disconnected() : connection lifecycle hooks
    """

    def __init__(
        self,
        adapter_bdaddr: str,
        get_state_snapshot: Callable[[], bytes],
        on_host_connected: Optional[Callable[[], None]] = None,
        on_host_disconnected: Optional[Callable[[], None]] = None,
    ) -> None:
        self._adapter = adapter_bdaddr
        self._get_snapshot = get_state_snapshot
        self._on_connected = on_host_connected
        self._on_disconnected = on_host_disconnected

        # Listening server sockets (one per PSM).
        self._ctrl_listener: Optional[socket.socket] = None
        self._intr_listener: Optional[socket.socket] = None

        # Currently-accepted connection sockets. Guarded by _lock.
        self._ctrl_sock: Optional[socket.socket] = None
        self._intr_sock: Optional[socket.socket] = None
        self._lock = threading.Lock()

        self._stop = threading.Event()
        self._accept_threads: list[threading.Thread] = []
        self._ctrl_reader: Optional[threading.Thread] = None

    # ---- lifecycle ----
    def start(self) -> None:
        self._ctrl_listener = self._make_listener(PSM_HID_CONTROL)
        self._intr_listener = self._make_listener(PSM_HID_INTERRUPT)
        log.info("L2CAP listeners up: ctrl=PSM 0x%02x intr=PSM 0x%02x",
                 PSM_HID_CONTROL, PSM_HID_INTERRUPT)
        for psm, listener, name in (
            (PSM_HID_CONTROL, self._ctrl_listener, "ctrl-accept"),
            (PSM_HID_INTERRUPT, self._intr_listener, "intr-accept"),
        ):
            t = threading.Thread(
                target=self._accept_loop,
                args=(psm, listener, name),
                name=name,
                daemon=True,
            )
            t.start()
            self._accept_threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for s in (self._ctrl_sock, self._intr_sock,
                      self._ctrl_listener, self._intr_listener):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            self._ctrl_sock = None
            self._intr_sock = None
            self._ctrl_listener = None
            self._intr_listener = None

    def _make_listener(self, psm: int) -> socket.socket:
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self._adapter, psm))
        s.listen(1)
        return s

    # ---- accept loops ----
    def _accept_loop(self, psm: int, listener: socket.socket, name: str) -> None:
        while not self._stop.is_set():
            try:
                conn, peer = listener.accept()
            except OSError as exc:
                if self._stop.is_set():
                    return
                log.warning("%s accept failed: %s — retrying", name, exc)
                time.sleep(0.5)
                continue
            log.info("%s ACCEPTED peer=%s fd=%d", name, peer, conn.fileno())
            with self._lock:
                if psm == PSM_HID_CONTROL:
                    if self._ctrl_sock is not None:
                        try:
                            self._ctrl_sock.close()
                        except OSError:
                            pass
                    self._ctrl_sock = conn
                    # Reader thread lives for the lifetime of this control connection.
                    if self._ctrl_reader is not None and self._ctrl_reader.is_alive():
                        # The old thread will exit on its own when its socket closes.
                        pass
                    self._ctrl_reader = threading.Thread(
                        target=self._ctrl_read_loop,
                        args=(conn, peer),
                        name="ctrl-read",
                        daemon=True,
                    )
                    self._ctrl_reader.start()
                else:  # PSM_HID_INTERRUPT
                    if self._intr_sock is not None:
                        try:
                            self._intr_sock.close()
                        except OSError:
                            pass
                    self._intr_sock = conn
            # If both channels are now open, the host is "connected".
            if self.is_connected() and self._on_connected is not None:
                try:
                    self._on_connected()
                except Exception:
                    log.exception("on_connected callback raised")

    def _ctrl_read_loop(self, conn: socket.socket, peer: tuple) -> None:
        """Read control-channel transactions; respond to GET_REPORT etc."""
        try:
            while not self._stop.is_set():
                try:
                    data = conn.recv(64)
                except OSError as exc:
                    if exc.errno in (errno.EBADF, errno.ECONNRESET, errno.ESHUTDOWN):
                        log.info("ctrl peer=%s closed: %s", peer, exc)
                        return
                    log.warning("ctrl recv err: %s", exc)
                    return
                if not data:
                    log.info("ctrl peer=%s EOF", peer)
                    return
                if len(data) < 1:
                    continue
                log.debug("ctrl recv %d bytes: %s", len(data), data.hex())
                self._handle_control_txn(conn, data)
        finally:
            # Control channel closed → treat as full disconnect.
            self._handle_disconnect()

    def _handle_control_txn(self, conn: socket.socket, data: bytes) -> None:
        txn_type = data[0] & 0xF0
        if txn_type == HID_GET_REPORT:
            # Reply with current input report. Format:
            #   byte 0: DATA | Input | ReportID-nibble = 0xA1
            #   bytes 1..: report body
            body = self._get_snapshot()
            reply = bytes([HID_DATA | 0x01]) + body
            try:
                conn.send(reply)
            except OSError as exc:
                log.warning("GET_REPORT reply failed: %s", exc)
        elif txn_type == HID_SET_PROTOCOL:
            # Boot (0) or Report (1) protocol. We're report-only — ACK OK.
            self._send_handshake(conn, HANDSHAKE_SUCCESSFUL)
        elif txn_type == HID_GET_PROTOCOL:
            # Reply: byte 0 = 0x00 (DATA is wrong here; the spec says the
            # GET_PROTOCOL response is byte0=protocol byte itself, padded).
            try:
                conn.send(bytes([0x01]))  # report protocol
            except OSError:
                pass
        elif txn_type == HID_SET_IDLE:
            self._send_handshake(conn, HANDSHAKE_SUCCESSFUL)
        elif txn_type == HID_GET_IDLE:
            try:
                conn.send(bytes([0x00]))  # idle rate 0 = infinite
            except OSError:
                pass
        elif txn_type == HID_SET_REPORT:
            # Host writing a feature/output report — accept and ignore.
            self._send_handshake(conn, HANDSHAKE_SUCCESSFUL)
        else:
            log.info("ctrl unknown txn 0x%02x — NACK", data[0])
            self._send_handshake(conn, HANDSHAKE_ERR_UNSUPPORTED_REQ)

    def _send_handshake(self, conn: socket.socket, code: int) -> None:
        try:
            conn.send(bytes([HID_HANDSHAKE | (code & 0x0F)]))
        except OSError as exc:
            log.debug("handshake send failed: %s", exc)

    def _handle_disconnect(self) -> None:
        with self._lock:
            self._ctrl_sock = None
            self._intr_sock = None
        if self._on_disconnected is not None:
            try:
                self._on_disconnected()
            except Exception:
                log.exception("on_disconnected callback raised")

    # ---- public send API ----
    def send_report(self, body: bytes) -> bool:
        """Send a 9-byte input report body on the interrupt channel.

        Returns False if no host is connected or write failed.
        """
        with self._lock:
            sock = self._intr_sock
        if sock is None:
            return False
        # Interrupt frame: 0xA1 (DATA | Input | RptID-low) + body
        frame = bytes([HID_DATA | 0x01]) + body
        try:
            sock.send(frame)
            return True
        except OSError as exc:
            log.warning("intr write failed: %s — closing", exc)
            self._handle_disconnect()
            return False

    def is_connected(self) -> bool:
        with self._lock:
            return self._intr_sock is not None


# --------------------------------------------------------------------- Profile1
# We still register Profile1 against the HID UUID purely so bluetoothd publishes
# the HID service record in its SDP database — that's what makes the phone
# classify us as a controller. We never expect NewConnection to fire (and that's
# fine because raw L2CAP above handles the actual connection).

class _DummyProfile(dbus.service.Object):
    @dbus.service.method(PROFILE_IFACE, in_signature="oha{sv}", out_signature="")
    def NewConnection(self, path, fd, properties):
        log.info("Profile1.NewConnection path=%s fd=%d (unexpected — closing)", path, fd)
        try:
            os.close(int(fd))
        except OSError:
            pass

    @dbus.service.method(PROFILE_IFACE, in_signature="o", out_signature="")
    def RequestDisconnection(self, path):
        log.info("Profile1.RequestDisconnection path=%s", path)

    @dbus.service.method(PROFILE_IFACE, in_signature="", out_signature="")
    def Release(self):
        log.info("Profile1.Release")

    @dbus.service.method(PROFILE_IFACE, in_signature="", out_signature="")
    def Cancel(self):
        log.info("Profile1.Cancel")


def register_profile(
    bus: dbus.Bus,
    object_path: str,
    uuid: str = "00001124-0000-1000-8000-00805f9b34fb",  # HID
    name: str = "SlothOS Controller",
):
    """Register a no-op Profile1 so bluetoothd publishes our HID SDP record."""
    manager = dbus.Interface(
        bus.get_object(BLUEZ_NAME, BLUEZ_OBJ), PROFILE_MANAGER_IFACE
    )
    profile = _DummyProfile(bus, object_path)
    options = {
        "Name": dbus.String(name),
        "Service": dbus.String(uuid),
        "Role": dbus.String("server"),
        "RequireAuthentication": dbus.Boolean(True),
        "RequireAuthorization": dbus.Boolean(False),
        "AutoConnect": dbus.Boolean(True),
    }
    try:
        manager.RegisterProfile(object_path, uuid, options)
        log.info("Profile1 SDP record registered at %s uuid=%s", object_path, uuid)
    except dbus.exceptions.DBusException as exc:
        if "already registered" in str(exc).lower():
            log.info("Profile1 UUID already registered — assuming ours from previous start")
        else:
            raise
    return profile
