"""SlothOS Bluetooth SPP (Serial Port Profile) server.

Phase A of the pen-test companion relay. Runs alongside the existing HID
stack (``bt_l2cap_v2.py``) on the RG35XX H, exposing an RFCOMM channel
that the Android companion app connects to. The wire protocol is
newline-delimited JSON (see module docstring in :mod:`main` for the
message catalogue).

Design notes:
  * Runs entirely in daemon threads — never touches the GLib main loop
    that ``bt_l2cap_v2.L2CAPHIDServer.serve`` owns on the main thread.
  * Reuses the same ``dbus.SystemBus`` instance as HID so the same
    pairing link key serves both profiles (single SSP flow, no re-pair).
  * Single-owner model: only one RFCOMM client at a time. A second
    ``accept()`` is rejected with an immediate disconnect so the
    companion app gets a clear "busy" signal.
  * ``PendingRequests`` lets on-device callers issue an ``http_get`` /
    ``gps_request`` and block (with timeout) for the phone's reply.

The SPP server does *not* execute HTTP requests itself — that happens on
the phone (the companion app is the network bridge). On-device tools
(Phase C) call :meth:`SppServer.request` with a dict and wait for the
matching reply keyed by ``id``.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import uuid as _uuid
from pathlib import Path
from typing import Optional

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop  # noqa: F401  (ensures mainloop attached)

log = logging.getLogger("bt_gamepad.spp")

# ---- constants ---------------------------------------------------------

# Standard SPP UUID (Bluetooth Core Spec, Vol 3, Part A).
SPP_UUID = "00001101-0000-1000-8000-00805f9b34fb"

# RFCOMM channel. 1 is frequently grabbed by sdptool/rfcomm; 3 is safe.
SPP_CHANNEL = 3

SPP_PROFILE_PATH = "/org/slothos/spp"

# Max size of any single JSON response (RFCOMM default MTU ~1018 bytes;
# reads are buffered until newline, but cap the total to avoid memory
# blow-up on a malformed peer).
MAX_MSG_BYTES = 64 * 1024

# Raw AF_BLUETOOTH constants (linux/rfcomm.h). Stdlib ``socket`` exposes
# AF_BLUETOOTH on Linux but not BTPROTO_RFCOMM, so we keep the int here.
AF_BLUETOOTH = 31
BTPROTO_RFCOMM = 3

HERE = Path(__file__).resolve().parent
DEFAULT_SDP_RECORD = str(HERE / "sdp_record_spp.xml")

# Default timeout for a caller waiting on a phone reply (GPS fix can take
# several seconds, HTTP over mobile data longer).
REQUEST_TIMEOUT_S = 30.0


class _SppProfile(dbus.service.Object):
    """Minimal org.bluez.Profile1 for SPP.

    BlueZ hands us a file descriptor on NewConnection; we wrap it as a
    Python socket and hand it off to :class:`SppServer`'s reader loop.
    This is the BlueZ-intended path for SPP — the alternative (binding
    our own RFCOMM socket) loses the race for the channel because
    registering Profile1 for the well-known SPP UUID causes BlueZ to
    intercept incoming connections itself.
    """

    def __init__(self, bus, path, spp: "SppServer") -> None:
        dbus.service.Object.__init__(self, bus, path)
        self.path = path
        self.spp = spp

    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Release(self) -> None:
        log.info("SPP Profile1.Release")

    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Cancel(self) -> None:
        log.info("SPP Profile1.Cancel")

    @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
    def NewConnection(self, path, fd, properties) -> None:
        log.info("SPP Profile1.NewConnection path=%s", path)
        try:
            raw_fd = fd.take()
        except Exception as exc:
            log.warning("SPP NewConnection fd.take() failed: %s", exc)
            return
        import os as _os
        try:
            # Dup the fd and wrap as a Python socket. fromfd takes its own
            # dup so we close raw_fd afterwards; the new socket owns its
            # independent fd and will be closed by SppServer on disconnect.
            conn = socket.fromfd(raw_fd, AF_BLUETOOTH, socket.SOCK_STREAM, BTPROTO_RFCOMM)
            _os.close(raw_fd)
        except OSError as exc:
            log.warning("SPP NewConnection fd->socket failed: %s", exc)
            try:
                _os.close(raw_fd)
            except OSError:
                pass
            return
        # Hand off to the SppServer. _accept_from_profile spawns its own
        # reader thread, so this method returns immediately and does not
        # block the BlueZ DBus main loop.
        if self.spp is not None:
            self.spp._accept_from_profile(conn, path)
        else:
            try:
                conn.close()
            except Exception:
                pass

    @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
    def RequestDisconnection(self, path) -> None:
        log.info("SPP Profile1.RequestDisconnection path=%s", path)
        # BlueZ signals the peer disconnected; the reader thread will see
        # recv() return b"" and tear down self._client on its own.
        if self.spp is not None:
            with self.spp._client_lock:
                client = self.spp._client
            if client is not None:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class PendingRequests:
    """Maps request id -> (Event, result_dict) for async response matching.

    On-device callers call :meth:`wait_for` with the id they stamped on an
    outbound request; the SPP reader thread calls :meth:`fulfil` when the
    matching reply arrives on the wire.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, Optional[dict]]] = {}

    def register(self, req_id: str) -> None:
        ev = threading.Event()
        with self._lock:
            self._pending[req_id] = (ev, None)

    def wait_for(self, req_id: str, timeout: float = REQUEST_TIMEOUT_S) -> Optional[dict]:
        with self._lock:
            entry = self._pending.get(req_id)
        if entry is None:
            return None
        ev, _ = entry
        if not ev.wait(timeout=timeout):
            log.warning("request %s timed out after %.1fs", req_id, timeout)
            with self._lock:
                self._pending.pop(req_id, None)
            return None
        with self._lock:
            entry = self._pending.pop(req_id, None)
        return entry[1] if entry else None

    def fulfil(self, req_id: str, result: dict) -> None:
        with self._lock:
            entry = self._pending.get(req_id)
            if entry is None:
                log.debug("reply for unknown id %s (dropped)", req_id)
                return
            ev, _ = entry
            self._pending[req_id] = (ev, result)
            ev.set()

    def cancel_all(self) -> None:
        """Wake every waiter with None on shutdown."""
        with self._lock:
            for req_id, (ev, _) in self._pending.items():
                self._pending[req_id] = (ev, None)
                ev.set()
            self._pending.clear()


class SppServer:
    """Owns the SPP Profile1 registration and serves each connection BlueZ
    hands us via :class:`_SppProfile`. ``NewConnection`` runs on the BlueZ
    DBus thread; the reader loop runs on a per-connection daemon thread."""

    def __init__(
        self,
        bus: Optional[dbus.Bus] = None,
        log_fn=None,
        sdp_record_path: str = DEFAULT_SDP_RECORD,
        channel: int = SPP_CHANNEL,
    ) -> None:
        self._bus = bus
        self._log_fn = log_fn
        self.sdp_record_path = Path(sdp_record_path)
        self.channel = channel
        self.profile: Optional[_SppProfile] = None
        self._client: Optional[socket.socket] = None
        self._client_lock = threading.Lock()
        self._stop = threading.Event()
        self.pending = PendingRequests()
        # Outbound handler registry: phone-originated request types we
        # know how to handle locally (e.g. ``ping``). Phase A only
        # implements ping/register; Phase C adds more.
        self._handlers: dict[str, callable] = {
            "ping": self._handle_ping,
            "register": self._handle_register,
        }
        # Latest registered client identity (for the UI to display).
        self.client_info: Optional[dict] = None

    # ---------- logging helper ----------

    def _log(self, level: int, msg: str, *args) -> None:
        if self._log_fn is not None:
            try:
                self._log_fn(msg % args if args else msg)
                return
            except Exception:
                pass
        log.log(level, msg, *args)

    # ---------- BlueZ profile registration ----------

    def _register_profile(self) -> None:
        if self._bus is None:
            self._bus = dbus.SystemBus()
        manager = dbus.Interface(
            self._bus.get_object("org.bluez", "/org/bluez"),
            "org.bluez.ProfileManager1",
        )
        record_xml = self.sdp_record_path.read_text(encoding="utf-8")
        opts = {
            "ServiceRecord": record_xml,
            "Role": "server",
            # Match HID's auth pattern so a single SSP pairing serves both
            # profiles. RequireAuthorization=False avoids a re-pair prompt
            # that would invalidate the HID link key.
            "RequireAuthentication": dbus.Boolean(True),
            "RequireAuthorization": dbus.Boolean(False),
        }
        self.profile = _SppProfile(self._bus, SPP_PROFILE_PATH, spp=self)
        manager.RegisterProfile(SPP_PROFILE_PATH, SPP_UUID, opts)
        self._log(logging.INFO, "SPP Profile1 registered (UUID %s)", SPP_UUID)

    # ---------- connection hand-off (BlueZ NewConnection) ----------

    def _accept_from_profile(self, conn: socket.socket, cinfo) -> None:
        """Called by :class:`_SppProfile` on the BlueZ DBus thread when a
        peer connects. Spawns a reader thread and returns immediately so
        the main loop is not blocked. Single-owner: a second connection
        while one is active is rejected with an immediate close.
        """
        with self._client_lock:
            if self._client is not None:
                self._log(logging.INFO,
                          "SPP second connection from %s rejected (busy)", cinfo)
                try:
                    conn.close()
                except Exception:
                    pass
                return
            self._client = conn
        self._log(logging.INFO, "SPP client connected from %s", cinfo)
        thread = threading.Thread(
            target=self._serve_client, args=(conn, cinfo),
            name="spp-client", daemon=True,
        )
        thread.start()

    def _serve_client(self, conn: socket.socket, cinfo) -> None:
        """Reader-loop wrapper. Clears ``self._client`` when the peer goes away."""
        try:
            self._client_thread(conn, cinfo)
        finally:
            with self._client_lock:
                if self._client is conn:
                    self._client = None
                    self.client_info = None
            self._log(logging.INFO, "SPP client disconnected; ready for next")

    def _client_thread(self, conn: socket.socket, cinfo) -> None:
        """Read newline-delimited JSON; dispatch; write replies."""
        buf = b""
        conn.settimeout(1.0)
        while not self._stop.is_set():
            try:
                chunk = conn.recv(1024)
            except (socket.timeout, TimeoutError):
                continue
            except OSError as exc:
                if "timed out" in str(exc).lower():
                    continue
                self._log(logging.INFO, "SPP read closed: %s", exc)
                return
            if chunk == b"":
                self._log(logging.INFO, "SPP orderly disconnect")
                return
            buf += chunk
            if len(buf) > MAX_MSG_BYTES:
                self._log(logging.WARNING, "SPP message overflow (%d bytes) — dropping client",
                         len(buf))
                return
            # Process complete lines.
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                self._handle_line(conn, line)

    def _handle_line(self, conn: socket.socket, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._log(logging.WARNING, "SPP bad JSON: %s — %r", exc, line[:120])
            self._send(conn, {"type": "error", "code": "bad_json",
                              "msg": str(exc)})
            return
        if not isinstance(msg, dict) or "type" not in msg:
            self._send(conn, {"type": "error", "code": "bad_request",
                              "msg": "expected object with 'type'"})
            return
        msg_type = msg.get("type")
        # Is this a reply to one of our outbound requests?
        if "id" in msg and msg_type.endswith("_response") or msg_type in (
            "http_response", "gps_response", "lappy_response", "error"
        ):
            req_id = msg.get("id")
            if req_id is not None:
                self.pending.fulfil(str(req_id), msg)
                return
        handler = self._handlers.get(msg_type)
        if handler is None:
            self._send(conn, {"id": msg.get("id", "*"),
                              "type": "error",
                              "code": "unknown_type",
                              "msg": f"no handler for {msg_type!r}"})
            return
        try:
            reply = handler(msg)
        except Exception as exc:
            self._log(logging.WARNING, "SPP handler %s raised: %s", msg_type, exc)
            reply = {"id": msg.get("id", "*"), "type": "error",
                     "code": "handler_error", "msg": str(exc)}
        if reply is not None:
            self._send(conn, reply)

    # ---------- handlers (phone -> device) ----------

    def _handle_ping(self, msg: dict) -> dict:
        return {"type": "pong"}

    def _handle_register(self, msg: dict) -> dict:
        self.client_info = {
            "client": msg.get("client"),
            "version": msg.get("version"),
        }
        self._log(logging.INFO, "SPP client registered: %s", self.client_info)
        return {"type": "registered", "channel": self.channel}

    # ---------- public API ----------

    def start(self) -> None:
        """Register the SPP Profile1. Connection hand-off happens via
        :class:`_SppProfile`.\\ ``NewConnection`` on the BlueZ DBus thread.

        Wrapped in try/except by :func:`main` callers so that a failure
        here never takes down the HID stack.
        """
        try:
            self._register_profile()
        except Exception as exc:
            self._log(logging.ERROR, "SPP profile registration failed: %s", exc)
            raise

    def stop(self) -> None:
        self._stop.set()
        self.pending.cancel_all()
        with self._client_lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
        # Unregister the BlueZ profile so a restart is clean.
        if self._bus is not None and self.profile is not None:
            try:
                manager = dbus.Interface(
                    self._bus.get_object("org.bluez", "/org/bluez"),
                    "org.bluez.ProfileManager1",
                )
                manager.UnregisterProfile(SPP_PROFILE_PATH)
                self._log(logging.INFO, "SPP Profile1 unregistered")
            except Exception as exc:
                self._log(logging.WARNING, "SPP UnregisterProfile failed: %s", exc)

    # ---------- outbound (device -> phone) ----------

    def _send(self, conn: socket.socket, obj: dict) -> bool:
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > MAX_MSG_BYTES:
            self._log(logging.WARNING, "SPP reply truncated: %d > %d bytes",
                     len(data), MAX_MSG_BYTES)
            return False
        try:
            conn.sendall(data)
            return True
        except OSError as exc:
            self._log(logging.WARNING, "SPP send failed: %s", exc)
            return False

    def send(self, obj: dict) -> bool:
        """Send a message to the currently connected phone. Returns False if
        no phone is connected."""
        with self._client_lock:
            conn = self._client
        if conn is None:
            return False
        return self._send(conn, obj)

    def request(self, req: dict, timeout: float = REQUEST_TIMEOUT_S) -> Optional[dict]:
        """Send a request to the phone and block for the matching reply.

        Caller must populate ``req["id"]`` (or we generate one). Returns
        the reply dict, or None on timeout / no-connection.
        """
        if "id" not in req or not req["id"]:
            req["id"] = "r" + _uuid.uuid4().hex[:8]
        req_id = str(req["id"])
        with self._client_lock:
            conn = self._client
        if conn is None:
            return None
        self.pending.register(req_id)
        if not self._send(conn, req):
            self.pending.fulfil(req_id, None)
            return None
        return self.pending.wait_for(req_id, timeout=timeout)

    def is_connected(self) -> bool:
        with self._client_lock:
            return self._client is not None
