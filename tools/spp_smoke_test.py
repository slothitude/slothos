#!/usr/bin/env python3
"""SlothOS SPP smoke test — run FROM Rog (Windows) against the RG35XX H.

Pairs the rg35xx h exposes an RFCOMM SPP server on channel 3 (UUID
00001101-0000-1000-8000-00805f9b34fb). After Windows pairs the device, it
assigns an outgoing COM port (visible under
Settings → Bluetooth & devices → More Bluetooth settings → COM Ports).

This script opens that COM port via pyserial and exercises the on-device
SPP wire protocol as documented in bt_gamepad/bt_spp.py:

    {"type":"ping"}                     -> {"type":"pong"}
    {"type":"register",...}             -> {"type":"registered","channel":3}
    <bad json>                          -> {"type":"error","code":"bad_json"}
    {"type":"<unknown>"}                -> {"type":"error","code":"unknown_type"}

Exit code 0 = all assertions passed, non-zero = at least one failed.

INTEGRATION MODE (--integration) holds the link open and acts as the
"phone" the device believes is connected. It satisfies outbound requests
the device sends when an on-device tool needs internet access:

    device -> Rog: {"id":"r...","type":"http_get","url":"https://..."}
    Rog fetches the URL over LAN, then replies:
    Rog   -> device: {"id":"r...","type":"http_response","status":200,"body":"..."}

    device -> Rog: {"id":"r...","type":"lappy_relay","path":"/api/chat","payload":{...}}
    Rog POSTs payload to Lappy, then replies:
    Rog   -> device: {"id":"r...","type":"lappy_response","status":200,"body":"..."}

This is what happens end-to-end when you trigger cve_lookup / escalate_to_lappy
on the device and the phone SPP relay path is selected.

USAGE
    # List COM ports to find the right one:
    python spp_smoke_test.py --list

    # Run the smoke test against the paired SPP COM port:
    python spp_smoke_test.py --port COM5

    # Smoke + integration (10 min listen loop):
    python spp_smoke_test.py --port COM4 --integration

    # Integration only, hold link for 30 min, verbose:
    python spp_smoke_test.py --port COM4 --integration-only --max-wait 1800 -v

REQUIRES
    pip install pyserial
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Optional, Tuple

try:
    import serial  # type: ignore
    from serial.tools import list_ports  # type: ignore
except ImportError:
    sys.stderr.write(
        "pyserial not installed. Install with:  pip install pyserial\n"
    )
    sys.exit(2)


# --- wire protocol constants (mirror bt_gamepad/bt_spp.py) -----------------

SPP_UUID = "00001101-0000-1000-8000-00805f9b34fb"
SPP_CHANNEL = 3
LINE_TIMEOUT_S = 8.0     # generous; RFCOMM can stall briefly on the device
CONNECT_TIMEOUT_S = 5.0


@dataclass
class TestResult:
    name: str
    passed: bool
    detail: str = ""
    sent: str = ""
    got: str = ""


@dataclass
class TestReport:
    results: list = field(default_factory=list)

    def add(self, r: TestResult) -> None:
        self.results.append(r)
        marker = "PASS" if r.passed else "FAIL"
        print(f"[{marker}] {r.name}")
        if r.sent:
            print(f"   sent: {r.sent}")
        if r.got:
            print(f"   got : {r.got}")
        if r.detail and not r.passed:
            print(f"   -->  {r.detail}")

    @property
    def all_passed(self) -> bool:
        return all(r.passed for r in self.results)

    def summary(self) -> str:
        n = len(self.results)
        ok = sum(1 for r in self.results if r.passed)
        return f"{ok}/{n} checks passed"


def _send_line(s: serial.Serial, obj: dict) -> str:
    payload = json.dumps(obj, separators=(",", ":")) + "\n"
    s.write(payload.encode("utf-8"))
    s.flush()
    return payload.strip()


def _send_raw(s: serial.Serial, raw: str) -> str:
    payload = raw + "\n"
    s.write(payload.encode("utf-8"))
    s.flush()
    return payload.strip()


def _read_line(s: serial.Serial, timeout: float = LINE_TIMEOUT_S) -> Optional[str]:
    """Read one '\\n'-terminated line. Returns None on timeout."""
    prev_timeout = s.timeout
    s.timeout = timeout
    try:
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            byte = s.read(1)
            if not byte:
                continue
            if byte == b"\n":
                return buf.decode("utf-8", errors="replace").strip()
            buf.extend(byte)
        return None
    finally:
        s.timeout = prev_timeout


def _flush_rx(s: serial.Serial) -> None:
    """Drain anything sitting in the receive buffer."""
    try:
        s.reset_input_buffer()
    except Exception:
        pass


def _drain(s: serial.Serial, max_lines: int = 5) -> list:
    """Best-effort drain of any pending lines. Returns them."""
    out = []
    for _ in range(max_lines):
        line = _read_line(s, timeout=0.5)
        if line is None:
            break
        out.append(line)
    return out


def _expect_json(
    s: serial.Serial,
    expected: dict,
    *,
    name: str,
    sent_label: str,
    required_keys: Optional[dict] = None,
) -> TestResult:
    """Read one line and assert it's JSON containing `required_keys` (subset match).

    `expected` is the ideal full match for the success message; `required_keys`
    is what we actually assert on (use this when the reply contains
    non-deterministic fields like timestamps or echoed ids).
    """
    raw = _read_line(s)
    if raw is None:
        return TestResult(
            name=name, passed=False,
            sent=sent_label, got="(no reply within timeout)",
            detail="device did not respond",
        )
    try:
        got = json.loads(raw)
    except json.JSONDecodeError as exc:
        return TestResult(
            name=name, passed=False,
            sent=sent_label, got=raw,
            detail=f"reply was not valid JSON: {exc}",
        )
    check = required_keys if required_keys is not None else expected
    missing = [k for k, v in check.items() if got.get(k) != v]
    if missing:
        return TestResult(
            name=name, passed=False,
            sent=sent_label, got=raw,
            detail=f"fields did not match expected: {missing} (full reply: {got})",
        )
    return TestResult(name=name, passed=True, sent=sent_label, got=raw)


def run_smoke(s: serial.Serial, verbose: bool = False) -> TestReport:
    report = TestReport()

    # 0. Drain anything stale from a previous run.
    stale = _drain(s, max_lines=3)
    if verbose and stale:
        print(f"(drained {len(stale)} stale line(s) before starting)")

    # 1. ping -> pong
    report.add(_expect_json(
        s,
        expected={"type": "pong"},
        name="ping -> pong",
        sent_label=_send_line(s, {"type": "ping"}),
    ))

    # 2. register -> registered(channel=3)
    report.add(_expect_json(
        s,
        expected={"type": "registered", "channel": SPP_CHANNEL},
        required_keys={"type": "registered", "channel": SPP_CHANNEL},
        name=f"register -> registered(channel={SPP_CHANNEL})",
        sent_label=_send_line(s, {
            "type": "register",
            "client": "rog-smoke-test",
            "version": "1.0",
        }),
    ))

    # 3. bad JSON -> error code=bad_json
    bad_sent = _send_raw(s, "not-valid-json{")
    bad = _read_line(s)
    if bad is None:
        report.add(TestResult(
            name="bad JSON -> error/bad_json", passed=False,
            sent=bad_sent, got="(no reply)",
            detail="device should reject malformed JSON",
        ))
    else:
        try:
            bad_parsed = json.loads(bad)
            ok = (
                bad_parsed.get("type") == "error"
                and bad_parsed.get("code") == "bad_json"
            )
            report.add(TestResult(
                name="bad JSON -> error/bad_json", passed=ok,
                sent=bad_sent, got=bad,
                detail="" if ok else f"expected error/bad_json, got {bad_parsed}",
            ))
        except json.JSONDecodeError:
            report.add(TestResult(
                name="bad JSON -> error/bad_json", passed=False,
                sent=bad_sent, got=bad,
                detail="reply was not JSON",
            ))

    # 4. unknown type -> error code=unknown_type
    unk_sent = _send_line(s, {"type": "frobnicate"})
    unk = _read_line(s)
    if unk is None:
        report.add(TestResult(
            name="unknown type -> error/unknown_type", passed=False,
            sent=unk_sent, got="(no reply)",
            detail="device should reject unknown message types",
        ))
    else:
        try:
            unk_parsed = json.loads(unk)
            ok = (
                unk_parsed.get("type") == "error"
                and unk_parsed.get("code") == "unknown_type"
            )
            report.add(TestResult(
                name="unknown type -> error/unknown_type", passed=ok,
                sent=unk_sent, got=unk,
                detail="" if ok else f"expected error/unknown_type, got {unk_parsed}",
            ))
        except json.JSONDecodeError:
            report.add(TestResult(
                name="unknown type -> error/unknown_type", passed=False,
                sent=unk_sent, got=unk,
                detail="reply was not JSON",
            ))

    # 5. Final ping to confirm the link survived the error paths.
    report.add(_expect_json(
        s,
        expected={"type": "pong"},
        name="ping (post-error) -> pong",
        sent_label=_send_line(s, {"type": "ping"}),
    ))

    return report


# --- integration mode: act as the "phone" the device thinks is connected ---


# Conservative body cap. bt_spp.py:MAX_MSG_BYTES = 64 * 1024; JSON wrapping +
# UTF-8 inflation eats ~5%, so keep payload under 60 KB.
INTEGRATION_BODY_CAP = 60_000
# Device-side request timeout is REQUEST_TIMEOUT_S = 30s (bt_spp.py:74). Rog's
# fetch must complete well under that or the device gives up and falls through
# to LAN. Leave 5s of slack for SPP round-trip.
INTEGRATION_FETCH_TIMEOUT = 25.0


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def _log(msg: str) -> None:
    print(f"[{_ts()}] {msg}")


def _fetch_http(url: str, timeout: float) -> Tuple[int, str, str]:
    """Fetch a URL with urllib. Returns (status, body_text, error_str).

    On any failure, status=0 and error_str describes the problem; body_text
    is empty. Never raises.
    """
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        body = raw.decode("utf-8", errors="replace")
        if len(body) > INTEGRATION_BODY_CAP:
            body = (
                body[:INTEGRATION_BODY_CAP]
                + f"\n...[truncated by Rog smoke test at {INTEGRATION_BODY_CAP} bytes]"
            )
        return resp.status, body, ""
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")[:512]
        except OSError:
            body = ""
        return e.code, body, f"HTTP {e.code}: {e.reason}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return 0, "", f"{type(e).__name__}: {e}"


def _post_json(url: str, payload: dict, timeout: float) -> Tuple[int, str, str]:
    """POST JSON to Lappy. Same return contract as _fetch_http."""
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if len(body) > INTEGRATION_BODY_CAP:
                body = (
                    body[:INTEGRATION_BODY_CAP]
                    + f"\n...[truncated by Rog smoke test at {INTEGRATION_BODY_CAP} bytes]"
                )
            return resp.status, body, ""
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")[:512]
        except OSError:
            body = ""
        return e.code, body, f"HTTP {e.code}: {e.reason}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return 0, "", f"{type(e).__name__}: {e}"


def _send_obj(s: serial.Serial, obj: dict) -> str:
    """One-shot send. Returns the JSON-compact line we wrote."""
    line = json.dumps(obj, separators=(",", ":"))
    s.write((line + "\n").encode("utf-8"))
    s.flush()
    return line


def _truncate_for_log(text: str, n: int = 120) -> str:
    text = text.replace("\n", "\\n")
    return text if len(text) <= n else text[:n] + "...(+%d bytes)" % (len(text) - n)


def run_integration(
    s: serial.Serial,
    *,
    max_wait_s: float,
    lappy_url: str,
    verbose: bool,
) -> int:
    """Listen on the SPP link and fulfil outbound device requests.

    Returns process exit code: 0 if it exited cleanly (timeout / Ctrl-C
    after at least one handled request), non-zero if the link dropped.
    """
    _log("Integration mode: acting as phone for the device's outbound requests.")
    _log(f"Holding link for up to {int(max_wait_s)}s. Ctrl-C to stop early.")
    _log("")
    _log("Trigger from the device with, e.g.:")
    _log(
        '  ssh root@192.168.0.77 \'curl -s -X POST http://127.0.0.1:8446/api/chat '
        '-H "Content-Type: application/json" '
        '-d \'\'\'{"message":"What CVEs are linked to log4j? Use cve_lookup."}\'\'\'\''
    )
    _log("")

    deadline = time.monotonic() + max_wait_s
    handled = 0
    errors = 0

    # Long per-read timeout so we idle quietly while waiting for the device.
    s.timeout = 5.0
    buf = bytearray()

    try:
        while time.monotonic() < deadline:
            try:
                chunk = s.read(64)
            except serial.SerialException as exc:
                _log(f"LINK DROPPED: {exc}")
                return 4
            if chunk:
                buf.extend(chunk)
                while b"\n" in buf:
                    raw, _, buf = buf.partition(b"\n")
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        _log(f"<- (bad json, ignored): {line[:120]}")
                        continue
                    if not isinstance(msg, dict):
                        _log(f"<- (non-object, ignored): {line[:120]}")
                        continue
                    handled += 1
                    mtype = msg.get("type", "?")
                    mid = msg.get("id")
                    if verbose:
                        _log(f"<- {mtype} id={mid}")
                    else:
                        _log(f"<- {mtype}")
                    rc = _handle_outbound(s, msg, lappy_url=lappy_url, verbose=verbose)
                    if rc == 0:
                        pass
                    else:
                        errors += 1
                        if rc == 2:
                            # Unknown type — log and continue.
                            pass
            # No chunk: idle, loop again until deadline.
    except KeyboardInterrupt:
        _log("Interrupted by user.")

    _log(f"Done. Handled {handled} request(s); {errors} error(s).")
    return 0 if handled > 0 else 0  # 0 even with no traffic — that's not a failure


def _handle_outbound(
    s: serial.Serial,
    msg: dict,
    *,
    lappy_url: str,
    verbose: bool,
) -> int:
    """Dispatch one inbound device message. Returns 0 OK, 1 fetch-failed, 2 ignored."""
    mtype = msg.get("type")
    mid = msg.get("id", "*")

    if mtype == "http_get":
        url = msg.get("url") or ""
        if not url:
            _send_obj(s, {"type": "error", "id": mid, "code": "bad_request",
                          "msg": "http_get missing url"})
            return 1
        _log(f"   http_get -> {url[:100]}")
        status, body, err = _fetch_http(url, INTEGRATION_FETCH_TIMEOUT)
        if err:
            _log(f"   FETCH FAILED: {err}")
            _send_obj(s, {"type": "http_response", "id": mid,
                          "status": status or 0, "body": body,
                          "error": err})
            return 1
        if verbose:
            _log(f"   -> HTTP {status}, {len(body)} bytes: {_truncate_for_log(body)}")
        else:
            _log(f"   -> HTTP {status}, {len(body)} bytes")
        _send_obj(s, {"type": "http_response", "id": mid,
                      "status": status, "body": body})
        return 0

    if mtype == "lappy_relay":
        path = msg.get("path") or "/api/chat"
        payload = msg.get("payload") or {}
        # Default to the on-device Lappy Ollama URL.
        target = lappy_url.rstrip("/") + "/" + path.lstrip("/")
        _log(f"   lappy_relay -> POST {target}")
        status, body, err = _post_json(target, payload, INTEGRATION_FETCH_TIMEOUT)
        if err:
            _log(f"   RELAY FAILED: {err}")
            _send_obj(s, {"type": "lappy_response", "id": mid,
                          "status": status or 0, "body": body,
                          "error": err})
            return 1
        if verbose:
            _log(f"   -> HTTP {status}, {len(body)} bytes: {_truncate_for_log(body)}")
        else:
            _log(f"   -> HTTP {status}, {len(body)} bytes")
        _send_obj(s, {"type": "lappy_response", "id": mid,
                      "status": status, "body": body})
        return 0

    if mtype == "gps_request":
        # Rog has no GPS. Reply with an explicit no-fix so the device can
        # degrade gracefully instead of timing out.
        _log("   gps_request -> no fix (Rog has no GPS)")
        _send_obj(s, {"type": "gps_response", "id": mid,
                      "lat": None, "lon": None, "fix": False})
        return 0

    # Anything we don't recognise: log and reply with error so the device's
    # PendingRequests slot is unblocked rather than waiting out the timeout.
    _log(f"   (no handler for {mtype!r}, replying error/unknown_type)")
    _send_obj(s, {"type": "error", "id": mid, "code": "unknown_type",
                  "msg": f"rog smoke test has no handler for {mtype!r}"})
    return 2


def list_com_ports() -> int:
    """Print paired-Bluetooth-looking COM ports. Returns process exit code."""
    ports = list(list_ports.comports())
    if not ports:
        print("(no COM ports found)")
        return 1
    print(f"Found {len(ports)} COM port(s):\n")
    for p in sorted(ports, key=lambda x: x.device):
        # Bluetooth-assigned COM ports on Windows typically have
        # "Bluetooth" or the BTHENUM enumerator in their hwid.
        hwid = (p.hwid or "").lower()
        bt = ("bluetooth" in hwid) or ("bthenum" in hwid) or ("bth" in hwid)
        flag = " [likely Bluetooth]" if bt else ""
        print(f"  {p.device:8}  {p.description}{flag}")
        print(f"             hwid: {p.hwid}")
    print("\nPick the outgoing SPP port for the RG35XX H and pass it as --port.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", "-p", help="COM port (e.g. COM5). Use --list to discover.")
    ap.add_argument("--baud", type=int, default=115200,
                    help="Baud for the COM port (RFCOMM ignores this for throughput, "
                         "but Windows still requires a value; 115200 is safe).")
    ap.add_argument("--list", "-l", action="store_true",
                    help="List available COM ports and exit.")
    ap.add_argument("--integration", action="store_true",
                    help="After the smoke test, hold the link open and act as the "
                         "phone: fulfil device->Rog http_get/lappy_relay requests.")
    ap.add_argument("--integration-only", action="store_true",
                    help="Skip the smoke test, go straight to integration mode.")
    ap.add_argument("--max-wait", type=int, default=600,
                    help="Integration-mode listen duration in seconds (default 600).")
    ap.add_argument("--lappy-url",
                    default="http://192.168.0.33:11434",
                    help="Base URL for forwarding lappy_relay requests. "
                         "Default is Lappy's Ollama on the LAN.")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    if args.list:
        return list_com_ports()

    if not args.port:
        ap.error("--port is required (or use --list to discover it)")

    if args.integration_only:
        args.integration = True

    print(f"Opening {args.port} (baud={args.baud})...")
    try:
        s = serial.Serial(
            port=args.port,
            baudrate=args.baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=CONNECT_TIMEOUT_S,
            write_timeout=CONNECT_TIMEOUT_S,
        )
    except serial.SerialException as exc:
        sys.stderr.write(f"Failed to open {args.port}: {exc}\n")
        sys.stderr.write(
            "Hints:\n"
            "  - Make sure the RG35XX H is paired in Windows Settings.\n"
            "  - Confirm the COM port is the OUTGOING one for the SPP service.\n"
            "  - Close any other app holding the port (PuTTY, Tera Term).\n"
        )
        return 3

    with s:
        # The first write sometimes stalls briefly while Windows completes
        # the RFCOMM channel setup. Flush RX so we don't misread stale data.
        _flush_rx(s)

        # RFCOMM link warm-up: ping once and discard. The first packet after
        # connect occasionally gets eaten by the device's recv() loop init.
        if args.verbose:
            print("(warm-up ping)")
        try:
            _send_line(s, {"type": "ping"})
            _drain(s, max_lines=2)
        except serial.SerialException:
            pass

        smoke_exit = 0
        if not args.integration_only:
            print()
            report = run_smoke(s, verbose=args.verbose)
            print()
            print(report.summary())
            smoke_exit = 0 if report.all_passed else 1
            if not report.all_passed and args.integration:
                print("\nSmoke checks failed; continuing to integration mode anyway "
                      "because the link is still up.")

        if args.integration:
            print()
            return run_integration(
                s,
                max_wait_s=float(args.max_wait),
                lappy_url=args.lappy_url,
                verbose=args.verbose,
            ) or smoke_exit

        return smoke_exit


if __name__ == "__main__":
    sys.exit(main())
