#!/usr/bin/env python3
"""CLI for sending a single SPP request to the connected phone.

Used during Phase A verification: ssh into the device and send a test
request through the running ``bt_gamepad`` daemon's SPP channel. The
daemon must be running with the SPP server started and a phone paired
and connected.

Usage (on device):
    python3 spp_send.py '{"id":"t1","type":"http_get","url":"https://ifconfig.me"}'
    python3 spp_send.py '{"id":"t2","type":"gps_request"}'

This opens a *second* RFCOMM connection to the local daemon's SPP
server, which the single-owner accept loop will REJECT. For live
injection you'd instead call ``SppServer.request`` from inside the
agent; this CLI is only for the Phase A.5 manual end-to-end test where
the daemon is NOT running and we just need to bridge stdin to the
phone.

In verification step A.5, invoke it through a thin wrapper that imports
the running daemon. For the simplest manual test, run it as a one-shot
script with ``--loopback`` to confirm the JSON codec on the device.
"""

from __future__ import annotations

import json
import socket
import sys

AF_BLUETOOTH = 31
BTPROTO_RFCOMM = 3
SPP_CHANNEL = 3


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: spp_send.py '<json>'", file=sys.stderr)
        return 2
    try:
        msg = json.loads(argv[1])
    except json.JSONDecodeError as exc:
        print(f"bad JSON: {exc}", file=sys.stderr)
        return 2

    # Connect to the local daemon's RFCOMM SPP channel (loopback).
    sock = socket.socket(AF_BLUETOOTH, socket.SOCK_STREAM, BTPROTO_RFCOMM)
    try:
        # On device, connect to our own adapter.
        sock.connect(("00:00:00:00:00:00", SPP_CHANNEL))
    except OSError as exc:
        print(f"connect failed: {exc}", file=sys.stderr)
        return 1

    data = (json.dumps(msg) + "\n").encode("utf-8")
    sock.sendall(data)
    sock.settimeout(30.0)
    buf = b""
    try:
        while b"\n" not in buf:
            chunk = sock.recv(1024)
            if chunk == b"":
                break
            buf += chunk
    except socket.timeout:
        print("(no reply within 30s)", file=sys.stderr)
        return 1
    finally:
        try:
            sock.close()
        except Exception:
            pass

    line = buf.split(b"\n", 1)[0]
    if line.strip():
        print(line.decode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
