"""SlothOS SPP HTTP bridge.

Lets other on-device processes (the assistant daemon) call into the
``bt_gamepad`` process to send a request to the phone over the SPP
server. ``bt_gamepad`` and the assistant are separate processes; the
SppServer instance lives in ``bt_gamepad``'s address space, so the
cleanest IPC is a tiny localhost HTTP endpoint here that wraps
:meth:`SppServer.request`.

Endpoint:
    POST /spp/request
        body: JSON dict — whatever the caller wants stamped on the SPP
              wire as the ``req`` payload (must include a ``type``).
        200: {"ok": true, "reply": <phone's reply dict>}
        503: {"ok": false, "error": "<reason>"} — no phone connected,
              the SppServer returned None (timeout / not connected), or
              the request body was malformed.

Runs on 127.0.0.1:8447 only (loopback, no LAN exposure). Uses
``ThreadingHTTPServer`` so multiple assistant workers can call
concurrently. Failure to start the bridge is non-fatal to HID —
:meth:`Controller.start` wraps ``start()`` in try/except.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

log = logging.getLogger("bt_gamepad.spp_http")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8447
# Mirrors SppServer.REQUEST_TIMEOUT_S — keep the HTTP server from blocking
# longer than the underlying SppServer.request() will.
DEFAULT_REQUEST_TIMEOUT = 30.0


class SppHttpBridge:
    """Owns the localhost HTTP server that wraps an SppServer instance.

    Usage:
        bridge = SppHttpBridge(spp=server, port=8447)
        bridge.start()   # daemon thread
    """

    def __init__(
        self,
        spp,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        self._spp = spp
        self._host = host
        self._port = port
        self._request_timeout = request_timeout
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        # Build a handler subclass that closes over `self` so it can
        # reach the SppServer. BaseHTTPRequestHandler is per-request, so
        # the closure pattern is cleaner than module globals.
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A002 — stdlib name
                # Quiet — bt_gamepad stderr is already line-buffered.
                pass

            def do_POST(self):  # noqa: N802 — stdlib name
                if self.path != "/spp/request":
                    self._send(404, {"ok": False, "error": "not found"})
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length == 0 or length > 64 * 1024:
                    self._send(400, {"ok": False,
                                     "error": "body must be 1..65536 bytes"})
                    return
                raw = self.rfile.read(length)
                try:
                    req = json.loads(raw.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._send(400, {"ok": False, "error": "bad json: %s" % exc})
                    return
                if not isinstance(req, dict):
                    self._send(400, {"ok": False, "error": "body must be a JSON object"})
                    return

                # Fast path: SppServer.request returns None immediately if
                # no phone is connected — no SPP timeout wait. Keeps the
                # HTTP call responsive when the phone is absent.
                try:
                    reply = bridge._spp.request(
                        req, timeout=bridge._request_timeout
                    )
                except Exception as exc:
                    log.warning("spp bridge request raised: %s", exc)
                    self._send(503, {"ok": False, "error": "spp error: %s" % exc})
                    return
                if reply is None:
                    self._send(503, {"ok": False,
                                     "error": "no phone connected or timeout"})
                    return
                self._send(200, {"ok": True, "reply": reply})

            def _send(self, status: int, body: dict) -> None:
                payload = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="spp-http-bridge",
            daemon=True,
        )
        self._thread.start()
        log.info("[main] spp http bridge listening on %s:%d", self._host, self._port)

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception as exc:
                log.warning("spp http bridge stop failed: %s", exc)
