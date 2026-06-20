#!/usr/bin/env python3
"""SlothOS on-device EmulatorJS static HTTP server.

Replaces busybox httpd (we have no room to apt-install busybox alongside
the 296 MB EmulatorJS bundle on the device's 7 GB rootfs). Python 3 is
already on the device for the assistant service, so this adds zero deps.

Adds the custom MIME types EmulatorJS needs (.wasm) and the ROM formats
(.pbp, .chd, .7z) that the stdlib's mimetypes module doesn't know.
"""

import http.server
import socketserver
import sys
from pathlib import Path

# Extra MIME types (same content as httpd.conf in the original plan).
EXTRA_MIME = {
    ".wasm": "application/wasm",
    ".pbp":  "application/octet-stream",
    ".chd":  "application/octet-stream",
    ".7z":   "application/x-7z-compressed",
    ".cue":  "text/plain",
    ".bin":  "application/octet-stream",
    ".iso":  "application/octet-stream",
    ".smc":  "application/octet-stream",
    ".sfc":  "application/octet-stream",
    ".nes":  "application/octet-stream",
    ".gba":  "application/octet-stream",
    ".z64":  "application/octet-stream",
    ".v64":  "application/octet-stream",
    ".n64":  "application/octet-stream",
    ".rom":  "application/octet-stream",
}

DIRECTORY = sys.argv[1] if len(sys.argv) > 1 else "/usr/local/slothos/emujs-server"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 80


class SlothOSHandler(http.server.SimpleHTTPRequestHandler):
    """Static handler with extra MIME types and correct .wasm serving."""

    def __init__(self, *args, **kwargs):
        # SimpleHTTPRequestHandler in 3.9+ supports directory=.
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def guess_type(self, path):
        # Check our extra map first, then fall through to the stdlib.
        suffix = Path(path).suffix.lower()
        if suffix in EXTRA_MIME:
            return EXTRA_MIME[suffix]
        return super().guess_type(path)

    def log_message(self, fmt, *args):
        # Quieter logging — just emit to stderr, httpd-style.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    print(f"slothos-emujs-server: serving {DIRECTORY} on :{PORT}", file=sys.stderr)
    with ReusableTCPServer(("", PORT), SlothOSHandler) as httpd:
        httpd.serve_forever()
