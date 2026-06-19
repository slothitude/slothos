#!/usr/bin/env python3
"""Desktop CLI for testing the SlothOS SPP channel without a phone.

Usage:
    python3 spp_client.py <device_bdaddr> ping
    python3 spp_client.py <device_bdaddr> register
    python3 spp_client.py <device_bdaddr> raw '{"id":"r1","type":"http_get","url":"https://example.com"}'

The device must already be paired (use ``bluetoothctl pair <bdaddr>``).

This is a verification tool, not part of the deployed system. Phase A's
real client is the Android companion app.
"""

from __future__ import annotations

import json
import socket
import struct
import sys
from typing import Optional

AF_BLUETOOTH = 31
BTPROTO_RFCOMM = 3
SPP_CHANNEL = 3


def open_rfcomm(bdaddr: str, channel: int = SPP_CHANNEL) -> socket.socket:
    sock = socket.socket(AF_BLUETOOTH, socket.SOCK_STREAM, BTPROTO_RFCOMM)
    sock.connect((bdaddr, channel))
    return sock


def send_and_recv(sock: socket.socket, obj: dict,
                  timeout: float = 5.0) -> Optional[dict]:
    data = (json.dumps(obj) + "\n").encode("utf-8")
    sock.sendall(data)
    sock.settimeout(timeout)
    buf = b""
    try:
        while b"\n" not in buf:
            chunk = sock.recv(1024)
            if chunk == b"":
                break
            buf += chunk
    except socket.timeout:
        print("(no reply within %.0fs)" % timeout, file=sys.stderr)
        return None
    line = buf.split(b"\n", 1)[0]
    if not line.strip():
        return None
    return json.loads(line.decode("utf-8"))


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    bdaddr = argv[1]
    cmd = argv[2]
    if cmd == "ping":
        req = {"type": "ping"}
    elif cmd == "register":
        req = {"type": "register", "client": "spp_client", "version": 1}
    elif cmd == "raw":
        if len(argv) < 4:
            print("raw command requires a JSON argument", file=sys.stderr)
            return 2
        req = json.loads(argv[3])
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2

    print(f"connecting to {bdaddr} channel {SPP_CHANNEL}...", file=sys.stderr)
    sock = open_rfcomm(bdaddr)
    try:
        print(f"-> {json.dumps(req)}", file=sys.stderr)
        reply = send_and_recv(sock, req)
        if reply is None:
            return 1
        print(json.dumps(reply, indent=2))
        return 0
    finally:
        try:
            sock.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main(sys.argv))
