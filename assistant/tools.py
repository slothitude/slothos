"""SlothOS assistant — tool registry.

Each tool is a plain Python function decorated with @tool. The decorator
captures (name, description, parameter schema) derived from the function's
docstring + type hints so agent.py can hand them to Ollama as the `tools`
field without duplicating signatures.

Tools execute ON THE DEVICE. This module runs as root. There is no sandbox.
The safety net lives in agent.py:
  - max_tool_calls_per_conv cap
  - audit log line per call
  - results truncated to 4 KB before going back to the model
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import typing
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List

# Max bytes returned to the model from any tool. Larger results are head + tail
# with a truncation marker. Ollama context is small; we can't feed it 50 KB of
# /etc/something.
RESULT_CAP = 4096
SHELL_TIMEOUT = 30  # matches run_shell's subprocess timeout


def _cap(text: str, limit: int = RESULT_CAP) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - len("\n...[truncated %d bytes]\n")
    return "%s\n...[truncated %d bytes]\n%s" % (
        text[:head],
        len(text) - limit,
        text[-tail:],
    )


# --- Phase C: embedded OUI vendor table -------------------------------------
# ~100 common prefixes covering ~95% of what wifi_scan / bt_scan surfaces on
# a typical SOHO + enterprise recon. Unknown prefixes return
# "unknown vendor (OUI: XX:XX:XX)". Pure dict lookup; no I/O, no refresh.
# Multiple OUIs map to the same vendor — companies own many prefixes.
_OUI_TABLE: Dict[str, str] = {
    # Cisco (and Cisco-owned Linksys)
    "00:1B:0D": "Cisco", "00:1F:9E": "Cisco", "00:22:55": "Cisco",
    "00:25:84": "Cisco", "00:26:0B": "Cisco", "00:1A:A1": "Cisco",
    # Aruba / HPE
    "00:0B:86": "Aruba", "00:24:6C": "Aruba", "20:4C:03": "Aruba",
    "24:DE:C6": "Aruba", "D8:C7:C8": "Aruba", "94:B4:0F": "Aruba",
    # Ubiquiti
    "00:27:22": "Ubiquiti", "04:18:D6": "Ubiquiti", "00:15:6D": "Ubiquiti",
    "24:A4:3C": "Ubiquiti", "44:D9:E7": "Ubiquiti", "74:83:C2": "Ubiquiti",
    "80:2A:A8": "Ubiquiti", "18:E8:29": "Ubiquiti", "78:8A:20": "Ubiquiti",
    "B4:FB:E4": "Ubiquiti", "FC:EC:DA": "Ubiquiti",
    # TP-Link
    "00:0A:EB": "TP-Link", "00:1D:0F": "TP-Link", "00:23:54": "TP-Link",
    "50:C7:BF": "TP-Link", "60:32:B1": "TP-Link", "AC:84:C6": "TP-Link",
    "E8:DE:27": "TP-Link", "B0:BE:76": "TP-Link", "F4:C7:14": "TP-Link",
    "14:CC:20": "TP-Link", "18:A6:F7": "TP-Link", "A8:F8:48": "TP-Link",
    # Netgear
    "00:09:5B": "Netgear", "00:0F:B5": "Netgear", "00:1B:2F": "Netgear",
    "00:1F:33": "Netgear", "00:24:B2": "Netgear", "00:26:F2": "Netgear",
    "08:BD:43": "Netgear", "10:0C:6B": "Netgear", "20:4E:7F": "Netgear",
    "28:C6:8E": "Netgear", "44:94:FC": "Netgear", "9C:3D:CF": "Netgear",
    "B0:7F:B9": "Netgear", "C0:3F:0E": "Netgear", "C4:3D:C7": "Netgear",
    "E0:46:9A": "Netgear", "E0:91:F5": "Netgear",
    # Apple
    "00:03:93": "Apple", "00:0A:95": "Apple", "00:0D:93": "Apple",
    "00:11:24": "Apple", "00:16:CB": "Apple", "00:17:F2": "Apple",
    "00:1B:63": "Apple", "00:1C:B3": "Apple", "00:1E:C2": "Apple",
    "00:1F:F3": "Apple", "00:21:CC": "Apple", "00:22:41": "Apple",
    "AC:DE:48": "Apple", "B0:CA:68": "Apple", "C0:63:00": "Apple",
    "C4:2C:03": "Apple", "C8:1E:E7": "Apple", "D0:23:DB": "Apple",
    "DC:41:5F": "Apple", "E0:B5:5F": "Apple", "F0:18:98": "Apple",
    "F4:5C:89": "Apple", "FC:25:3F": "Apple",
    # Samsung
    "00:09:18": "Samsung", "00:12:47": "Samsung", "00:15:99": "Samsung",
    "00:16:6B": "Samsung", "00:17:C9": "Samsung", "00:1B:98": "Samsung",
    "00:21:19": "Samsung", "00:24:54": "Samsung", "00:24:90": "Samsung",
    "00:26:37": "Samsung", "00:37:6D": "Samsung", "08:FC:88": "Samsung",
    "10:E1:EA": "Samsung", "14:1F:BA": "Samsung", "30:AB:28": "Samsung",
    "40:B8:9A": "Samsung", "5C:0A:5B": "Samsung", "78:25:AD": "Samsung",
    "84:38:35": "Samsung", "8C:77:12": "Samsung", "B0:65:BD": "Samsung",
    "B4:52:F7": "Samsung", "B8:C7:5D": "Samsung", "E0:43:DB": "Samsung",
    "E8:50:8B": "Samsung", "FC:8F:90": "Samsung",
    # Huawei
    "00:25:9E": "Huawei", "00:46:4B": "Huawei", "00:E0:FC": "Huawei",
    "04:4F:4C": "Huawei", "08:52:69": "Huawei", "0C:1F:B4": "Huawei",
    "00:9A:CD": "Huawei", "0C:96:98": "Huawei", "AC:9E:17": "Huawei",
    # Intel (NICs + WiFi)
    "00:02:B3": "Intel", "00:03:47": "Intel", "00:04:23": "Intel",
    "00:07:0E": "Intel", "00:08:CA": "Intel", "00:0B:23": "Intel",
    "00:0C:F1": "Intel", "00:0E:35": "Intel", "00:13:CE": "Intel",
    "AC:7F:3E": "Intel",
    # Realtek / virtual
    "00:E0:4C": "Realtek", "52:54:00": "QEMU/KVM (virtual)",
    "00:13:74": "Realtek",
    # Raspberry Pi
    "B8:27:EB": "Raspberry Pi", "E4:5F:01": "Raspberry Pi",
    "28:CD:C1": "Raspberry Pi", "D8:3A:DD": "Raspberry Pi",
    # VMware
    "00:0C:29": "VMware", "00:50:56": "VMware",
    # Google (Pixel, Nest, etc.)
    "00:1A:11": "Google", "F8:8A:5E": "Google", "FC:F1:36": "Google",
    "64:16:66": "Google",
    # Espressif (ESP8266/ESP32 IoT)
    "24:0A:C4": "Espressif", "5C:CF:7F": "Espressif", "60:01:94": "Espressif",
    "A4:CF:12": "Espressif", "EC:FA:BC": "Espressif", "BC:DD:C2": "Espressif",
    "30:AE:A4": "Espressif",
    # Tuya IoT
    "10:6F:3F": "Tuya", "18:9B:A5": "Tuya", "D8:F1:5B": "Tuya",
    "7C:F0:97": "Tuya",
    # Amazon (Echo, Ring, etc.)
    "44:65:0D": "Amazon", "FC:65:DE": "Amazon", "F0:27:2D": "Amazon",
    "0C:47:C9": "Amazon", "A0:02:DC": "Amazon",
    # DJI drones
    "00:0D:E0": "DJI", "60:60:1F": "DJI",
    # Sonos
    "00:0E:58": "Sonos", "78:28:CA": "Sonos",
    # Belkin
    "00:11:50": "Belkin", "00:17:3F": "Belkin", "00:1B:8F": "Belkin",
    "EC:1B:BD": "Belkin",
    # D-Link
    "00:05:5D": "D-Link", "00:0D:88": "D-Link", "00:0F:3D": "D-Link",
    "00:11:95": "D-Link", "00:80:C8": "D-Link",
    # Linksys
    "00:04:5A": "Linksys", "00:06:25": "Linksys", "00:0C:41": "Linksys",
    "00:14:6C": "Linksys",
    # Xiaomi
    "00:24:2C": "Xiaomi", "04:69:F8": "Xiaomi", "0C:4B:54": "Xiaomi",
    "28:6C:07": "Xiaomi", "64:09:80": "Xiaomi", "C4:0B:CB": "Xiaomi",
    "FC:64:BA": "Xiaomi",
    # Mikrotik
    "00:0C:42": "Mikrotik", "00:1B:70": "Mikrotik", "00:23:EB": "Mikrotik",
    "48:8F:5A": "Mikrotik", "D4:5F:25": "Mikrotik", "E4:8D:8C": "Mikrotik",
    # Juniper
    "00:05:85": "Juniper", "00:90:69": "Juniper", "00:1F:12": "Juniper",
    "2C:6B:7C": "Juniper",
    # ASUS
    "00:0C:6E": "ASUS", "00:11:2F": "ASUS", "00:13:8F": "ASUS",
    "00:E0:22": "ASUS",
    # MSI
    "00:01:6C": "MSI", "00:30:1F": "MSI",
    # Nintendo (Switch, etc.)
    "00:1D:BC": "Nintendo", "00:1E:35": "Nintendo", "00:1F:32": "Nintendo",
    "00:21:BD": "Nintendo", "00:24:1E": "Nintendo", "00:24:F3": "Nintendo",
    "00:25:A0": "Nintendo", "00:26:CC": "Nintendo", "40:D2:8A": "Nintendo",
    "60:6B:8C": "Nintendo", "B8:AE:6E": "Nintendo", "DC:68:EB": "Nintendo",
    # Sony (PS, etc.)
    "00:01:5C": "Sony", "00:04:1F": "Sony", "00:06:F1": "Sony",
    "00:07:47": "Sony", "00:0D:4E": "Sony", "00:0E:36": "Sony",
    "00:11:90": "Sony", "00:16:FE": "Sony", "00:1D:BA": "Sony",
    "00:1F:E3": "Sony", "00:23:06": "Sony", "00:25:06": "Sony",
    "00:29:C8": "Sony", "00:2A:B2": "Sony", "AC:9F:12": "Sony",
    # Microsoft (Surface, Xbox)
    "00:0D:3A": "Microsoft", "00:11:F5": "Microsoft", "00:12:F0": "Microsoft",
    "00:13:02": "Microsoft", "00:13:72": "Microsoft", "00:14:38": "Microsoft",
    "00:15:5D": "Microsoft-HyperV", "00:17:FA": "Microsoft", "00:18:83": "Microsoft",
    "00:1C:C1": "Microsoft", "00:1D:60": "Microsoft", "00:1D:D8": "Microsoft",
    "00:1E:FD": "Microsoft", "00:21:5B": "Microsoft", "00:22:30": "Microsoft",
    "00:24:8C": "Microsoft", "00:25:9C": "Microsoft", "00:50:F2": "Microsoft",
    "28:18:78": "Microsoft", "40:45:DA": "Microsoft", "4C:0B:BE": "Microsoft",
    "5C:F3:70": "Microsoft", "68:F1:91": "Microsoft", "7C:1C:4E": "Microsoft",
    "90:4C:32": "Microsoft",
}


# --- @tool decorator + schema emission --------------------------------------

_TOOLS: Dict[str, "Tool"] = {}


class Tool:
    def __init__(
        self,
        func: Callable[..., Any],
        description: str,
        params: Dict[str, Dict[str, Any]],
        required: List[str],
    ) -> None:
        self.func = func
        self.name = func.__name__
        self.description = description
        self.params = params
        self.required = required

    def call(self, **kwargs: Any) -> str:
        result = self.func(**kwargs)
        if isinstance(result, (dict, list)):
            return _cap(json.dumps(result, default=str))
        return _cap(str(result))

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": self.params,
                    "required": self.required,
                },
            },
        }


_PY_TO_JSON: Dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


def _parse_hints(hints: Dict[str, Any]) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
    props: Dict[str, Dict[str, Any]] = {}
    required: List[str] = []
    for name, hint in hints.items():
        if name == "return":
            continue
        # typing.Optional / typing.get_origin handles Optional[T] → T
        origin = typing.get_origin(hint)
        args = typing.get_args(hint)
        is_optional = origin is typing.Union and type(None) in args
        json_type = "string"
        effective = hint
        if is_optional:
            # Pick the non-None type.
            effective = next(a for a in args if a is not type(None))  # noqa: E721
        jt = _PY_TO_JSON.get(typing.get_origin(effective) or effective)
        if jt:
            json_type = jt
        props[name] = {"type": json_type}
        if not is_optional:
            required.append(name)
    return props, required


def tool(description: str) -> Callable[[Callable[..., Any]], Tool]:
    def wrap(func: Callable[..., Any]) -> Tool:
        hints = typing.get_type_hints(func)
        # Strip any 'return' hint; we don't use it for schema.
        params, required = _parse_hints(hints)
        # Respect defaults: a parameter with a default value is not required.
        # inspect.signature is used here (rather than threading the func
        # through _parse_hints) to keep _parse_hints focused on hints.
        import inspect
        try:
            sig_defaults = {
                n: p.default
                for n, p in inspect.signature(func).parameters.items()
                if p.default is not inspect.Parameter.empty
            }
            required = [n for n in required if n not in sig_defaults]
        except (TypeError, ValueError):
            pass
        t = Tool(func, description, params, required)
        _TOOLS[t.name] = t
        return t

    return wrap


# --- The four v1 tools ------------------------------------------------------


@tool("Run a shell command on the device. Returns stdout+stderr. Runs as root; 30s timeout.")
def run_shell(cmd: str) -> str:
    proc = subprocess.run(
        cmd,
        shell=True,
        capture_output=True,
        timeout=SHELL_TIMEOUT,
        text=True,
    )
    combined = ""
    if proc.stdout:
        combined += proc.stdout
    if proc.stderr:
        combined += ("\n[stderr]\n" if combined else "") + proc.stderr
    combined += "\n[rc=%d]" % proc.returncode
    return combined.strip() or "(no output)"


@tool("Read a file from the device filesystem. First 8 KB. Runs as root.")
def read_file(path: str) -> str:
    try:
        with open(path, "r", errors="replace") as f:
            data = f.read(8192)
    except OSError as e:
        return "error: %s" % e
    total = os.path.getsize(path) if os.path.exists(path) else len(data)
    suffix = "" if len(data) < 8192 else "\n...[truncated at 8 KB, file is %d bytes]" % total
    return data + suffix


@tool("Write content to a file on the device. Overwrites. Runs as root.")
def write_file(path: str, content: str) -> str:
    try:
        # Ensure parent dir exists; don't fail if path has no parent (e.g. bare name).
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return "wrote %d bytes to %s" % (len(content), path)
    except OSError as e:
        return "error: %s" % e


@tool("Return current device state: battery, temperature, disk usage, IP, uptime, BT pair count, Godot PID.")
def system_info() -> Dict[str, Any]:
    info: Dict[str, Any] = {}

    # Battery — RG35XX H exposes BAT0 or bat0 depending on kernel.
    bat_paths = [
        "/sys/class/power_supply/battery/capacity",
        "/sys/class/power_supply/BAT0/capacity",
        "/sys/class/power_supply/bat0/capacity",
    ]
    for p in bat_paths:
        if os.path.exists(p):
            try:
                with open(p) as f:
                    info["battery_pct"] = int(f.read().strip())
            except (OSError, ValueError):
                pass
            break

    # Charger state.
    for p in [
        "/sys/class/power_supply/battery/status",
        "/sys/class/power_supply/BAT0/status",
    ]:
        if os.path.exists(p):
            try:
                with open(p) as f:
                    info["power_status"] = f.read().strip()
            except OSError:
                pass
            break

    # SoC temperature.
    for p in ["/sys/class/thermal/thermal_zone0/temp", "/sys/class/hwmon/hwmon0/temp1_input"]:
        if os.path.exists(p):
            try:
                with open(p) as f:
                    raw = int(f.read().strip())
                # thermal_zone reports millidegrees; hwmon can vary — assume mC.
                info["temp_c"] = round(raw / 1000.0, 1)
            except (OSError, ValueError):
                pass
            break

    # Disk free on root.
    st = os.statvfs("/")
    info["disk_free_mb"] = int((st.f_bavail * st.f_frsize) / (1024 * 1024))

    # IP via hostname -I (fast, no external dep).
    try:
        ip_out = subprocess.run(
            "hostname -I", shell=True, capture_output=True, text=True, timeout=5
        ).stdout.strip()
        info["ip"] = (ip_out.split()[0] if ip_out else "unknown")
    except Exception:
        info["ip"] = "unknown"

    # Uptime.
    try:
        with open("/proc/uptime") as f:
            info["uptime_s"] = int(float(f.read().split()[0]))
    except OSError:
        pass

    # Bluetooth paired count (BlueZ pairs live in /var/lib/bluetooth/<hci>/<addr>).
    bt_root = "/var/lib/bluetooth"
    paired = 0
    try:
        if os.path.isdir(bt_root):
            for hci in os.listdir(bt_root):
                hci_dir = os.path.join(bt_root, hci)
                if os.path.isdir(hci_dir):
                    for entry in os.listdir(hci_dir):
                        # Each entry with a ':' is a paired device address.
                        if ":" in entry:
                            paired += 1
    except OSError:
        # Permission denied when not root — not fatal, just unknown.
        pass
    info["bt_paired_count"] = paired

    # Godot PID — the launcher process.
    try:
        out = subprocess.run(
            "pgrep -a godot", shell=True, capture_output=True, text=True, timeout=5
        ).stdout.strip()
        info["godot_pid"] = int(out.split()[0]) if out else 0
    except Exception:
        info["godot_pid"] = 0

    info["timestamp"] = int(time.time())
    return info


# --- send_telegram (proactive push) ---------------------------------------

# Module-level state, set by server.py at startup. Kept here (not threaded
# through the @tool interface) so the existing dispatch signature is
# unchanged. Empty token / zero chat_id = tool returns a soft error.
_telegram_token: str = ""
_telegram_notify_chat_id: int = 0


def configure_telegram(token: str, notify_chat_id: int) -> None:
    """Called from server.py at startup. Empty token disables the tool."""
    global _telegram_token, _telegram_notify_chat_id
    _telegram_token = (token or "").strip()
    _telegram_notify_chat_id = int(notify_chat_id or 0)


@tool(
    "Send a push notification to the owner's Telegram. Use for proactive alerts "
    "— 'download finished', 'error occurred', etc. Keep messages short. Do NOT "
    "use for normal replies — those go through the conversation."
)
def send_telegram(message: str) -> str:
    if not _telegram_token or not _telegram_notify_chat_id:
        return "telegram not configured (no token or notify_chat_id)"
    payload = json.dumps(
        {"chat_id": _telegram_notify_chat_id, "text": message[:4096]}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % _telegram_token,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return "sent"
    except urllib.error.HTTPError as e:
        return "telegram HTTP %d" % e.code
    except urllib.error.URLError as e:
        return "telegram error: %s" % e.reason


# --- escalate_to_lappy (Phase B on-device deferral) ------------------------

# Module-level config, set by agent.py at startup via configure_escalation().
# Empty values disable the corresponding path: no lappy_url = LAN disabled,
# no spp_bridge_url = phone relay disabled.
_lappy_url: str = ""
_lappy_model: str = ""
_spp_bridge_url: str = ""
_relay_timeout: float = 30.0


def configure_escalation(
    lappy_url: str,
    lappy_model: str,
    spp_bridge_url: str,
    relay_timeout: float = 30.0,
) -> None:
    """Called from agent.build_agent_from_config at startup. Mirrors the
    configure_telegram(...) pattern — kept here (not threaded through the
    @tool dispatch signature) so dispatch() stays unchanged."""
    global _lappy_url, _lappy_model, _spp_bridge_url, _relay_timeout
    _lappy_url = (lappy_url or "").strip()
    _lappy_model = (lappy_model or "").strip()
    _spp_bridge_url = (spp_bridge_url or "").strip()
    _relay_timeout = float(relay_timeout or 30.0)


def _extract_text(raw_body) -> str:
    """Pull the assistant message text out of an Ollama /api/chat response.

    Ollama returns either a JSON string or an already-parsed dict (the SPP
    relay path may hand us either). Defensive against partial bodies —
    never raises.
    """
    if isinstance(raw_body, str):
        try:
            raw_body = json.loads(raw_body)
        except json.JSONDecodeError:
            return raw_body[:RESULT_CAP]
    msg = raw_body.get("message", {}) if isinstance(raw_body, dict) else {}
    text = (msg.get("content") or "").strip()
    if not text:
        # /api/generate shape (used as a fallback if /api/chat misbehaves).
        if isinstance(raw_body, dict):
            text = (raw_body.get("response") or "").strip()
    return text[:RESULT_CAP] or "(empty reply)"


@tool(
    "Escalate a question to Lappy's larger model (qwen3:8b) for complex "
    "reasoning — CVE analysis, payload crafting, multi-step planning, or "
    "anything where you feel uncertain. The answer comes back as text you "
    "can summarise or relay to the user. Routes via the phone SPP relay "
    "first (works when Wi-Fi is busy in monitor mode); falls back to "
    "direct LAN if the relay is unavailable."
)
def escalate_to_lappy(prompt: str) -> str:
    if not _lappy_url and not _spp_bridge_url:
        return "escalation not configured (no lappy_url or spp_bridge_url)"
    payload = {
        "model": _lappy_model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    # Path 1: phone SPP relay (preferred — survives Wi-Fi monitor mode).
    # The bridge returns 503 fast when no phone is connected, so this adds
    # only ~10 ms of overhead when the phone is absent.
    if _spp_bridge_url:
        relay_req = {
            "type": "lappy_relay",
            "path": "/api/chat",
            "payload": payload,
        }
        try:
            req = urllib.request.Request(
                _spp_bridge_url + "/spp/request",
                data=json.dumps(relay_req).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=_relay_timeout) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    reply = data.get("reply") or {}
                    body = reply.get("body")
                    status = reply.get("status")
                    if status == 200 and body is not None:
                        return _extract_text(body)
                    return "relay error: %s" % reply.get("error", "?")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
            # Bridge down or phone timeout — fall through to LAN.
            pass

    # Path 2: direct LAN to Lappy.
    if not _lappy_url:
        return "escalation failed: no lappy_url and relay unavailable"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        _lappy_url + "/api/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
            return _extract_text(raw)
    except urllib.error.HTTPError as e:
        return "escalation HTTP %d: %s" % (e.code, e.reason)
    except urllib.error.URLError as e:
        return "escalation failed (LAN): %s" % e.reason
    except (TimeoutError, OSError) as e:
        return "escalation failed (LAN): %s" % e


# --- Phase C: pen-test recon tools (local execution) -----------------------

@tool(
    "Passive Wi-Fi scan on the given interface (default wlan0). Returns "
    "a compact table of visible SSIDs with BSSID, signal (dBm), channel, "
    "and encryption. Runs `iw dev IFACE scan`; does NOT put the radio in "
    "monitor mode. Brief (100–300 ms) latency spike on the associated link "
    "is expected."
)
def wifi_scan(iface: str = "wlan0") -> str:
    if not iface or any(c in iface for c in " \t;|&"):
        return "error: invalid interface name"

    def _parse_iw(out: str) -> List[str]:
        rows: List[str] = []
        bssid = ssid = signal = freq = chan = enc = ""
        for line in out.splitlines():
            stripped = line.strip()
            if line.startswith("BSS ") and ":" in line:
                if bssid and (ssid or bssid):
                    rows.append(
                        "%s  %s  %s  ch%s  %s"
                        % (
                            bssid,
                            ssid or "(hidden)",
                            signal or "?dBm",
                            chan or "?",
                            enc or "unknown",
                        )
                    )
                bssid = line.split()[1]
                ssid = signal = freq = chan = enc = ""
            elif stripped.startswith("SSID:"):
                ssid = stripped[5:].strip()
            elif stripped.startswith("signal:"):
                signal = stripped.split(":", 1)[1].strip().split()[0]
            elif stripped.startswith("freq:"):
                freq = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("* primary channel:"):
                chan = stripped.split(":", 1)[1].strip()
            elif "WPA" in stripped or "RSN" in stripped:
                # Mark anything with WPA/RSN suite info as encrypted; precise
                # suite parsing adds complexity without much recon value.
                if not enc:
                    enc = "wpa2/wpa3"
        if bssid:
            rows.append(
                "%s  %s  %s  ch%s  %s"
                % (
                    bssid,
                    ssid or "(hidden)",
                    signal or "?dBm",
                    chan or "?",
                    enc or "open",
                )
            )
        return rows[:20]

    # Primary path: iw (mac80211 netlink).
    try:
        proc = subprocess.run(
            ["iw", "dev", iface, "scan"],
            capture_output=True,
            text=True,
            timeout=SHELL_TIMEOUT,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            rows = _parse_iw(proc.stdout)
            if rows:
                return "bssid              ssid  signal  ch  encryption\n" + "\n".join(rows)
    except (OSError, subprocess.TimeoutExpired):
        pass

    # Fallback: iwlist (older ioctl path — some drivers respond only here).
    try:
        proc = subprocess.run(
            ["iwlist", iface, "scan"],
            capture_output=True,
            text=True,
            timeout=SHELL_TIMEOUT,
        )
        rows: List[str] = []
        cur_addr = cur_essid = cur_q = cur_ch = cur_enc = ""
        for line in proc.stdout.splitlines() if proc.stdout else []:
            s = line.strip()
            if "Address:" in s:
                if cur_addr:
                    rows.append(
                        "%s  %s  %s  ch%s  %s"
                        % (cur_addr, cur_essid or "(hidden)", cur_q or "?dBm",
                           cur_ch or "?", cur_enc or "open")
                    )
                cur_addr = s.split("Address:", 1)[1].strip()
                cur_essid = cur_q = cur_ch = cur_enc = ""
            elif "ESSID:" in s:
                cur_essid = s.split("ESSID:", 1)[1].strip().strip('"')
            elif "Quality=" in s or "Signal level=" in s:
                if "Signal level=" in s:
                    cur_q = s.split("Signal level=", 1)[1].split()[0]
            elif "Channel:" in s:
                cur_ch = s.split("Channel:", 1)[1].split()[0]
            elif "Encryption key:" in s:
                if "on" in s:
                    cur_enc = cur_enc or "wpa2/wpa3"
            elif "no associations" in proc.stdout and not rows:
                break
        if cur_addr:
            rows.append(
                "%s  %s  %s  ch%s  %s"
                % (cur_addr, cur_essid or "(hidden)", cur_q or "?dBm",
                   cur_ch or "?", cur_enc or "open")
            )
        if rows:
            return "bssid              ssid  signal  ch  encryption\n" + "\n".join(rows[:20])
        return "wifi_scan: no APs seen on %s" % iface
    except (OSError, subprocess.TimeoutExpired) as e:
        return "wifi_scan error: %s" % e


@tool(
    "Discover Bluetooth devices nearby. Runs `hcitool scan` (classic "
    "BR/EDR inquiry) for up to duration_s seconds, then briefly tries "
    "`hcitool lescan` for BLE devices. Returns MAC + name pairs, one per "
    "line. Use oui_lookup to enrich with vendor names. The HID + SPP stack "
    "in bt_gamepad keeps running during the scan."
)
def bt_scan(duration_s: int = 8) -> str:
    if duration_s < 1 or duration_s > 60:
        return "error: duration_s must be between 1 and 60"

    found: Dict[str, str] = {}  # mac -> name (dedup)

    # Classic BR/EDR inquiry — primary.
    try:
        proc = subprocess.run(
            ["timeout", str(duration_s), "hcitool", "scan"],
            capture_output=True,
            text=True,
            timeout=duration_s + 5,
        )
        for line in (proc.stdout or "").splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and ":" in parts[0]:
                found[parts[0]] = parts[1].strip()
    except (OSError, subprocess.TimeoutExpired):
        pass

    # BLE scan — optional second pass. Some kernels reject concurrent LE
    # scan while the SPP profile is registered; treat as soft failure.
    try:
        proc = subprocess.run(
            ["timeout", "5", "hcitool", "lescan"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for line in (proc.stdout or "").splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and ":" in parts[0]:
                found.setdefault(parts[0], parts[1].strip() or "(unknown)")
    except (OSError, subprocess.TimeoutExpired):
        pass

    if not found:
        return "bt_scan: no devices found"
    return "\n".join("%s  %s" % (mac, name) for mac, name in found.items())


@tool(
    "Run nmap against a target (IP, CIDR, or hostname). Flags are passed "
    "verbatim; prefer -T3 or lower to avoid rate-limited or fragile "
    "targets. Default flags: -sV -T3 --top-ports 50. Returns a compact "
    "port/service/version table — raw nmap output is trimmed to fit."
)
def nmap_wrap(target: str, flags: str = "-sV -T3 --top-ports 50") -> str:
    if not target or not shutil.which("nmap"):
        return "error: nmap not installed (apt-get install nmap)" if not shutil.which("nmap") else "error: empty target"

    cmd = ["nmap"] + flags.split() + [target]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(SHELL_TIMEOUT, 120),
        )
    except subprocess.TimeoutExpired:
        return "nmap_wrap: timeout (target may be filtering)"
    except OSError as e:
        return "nmap_wrap error: %s" % e

    out = proc.stdout or ""
    keep: List[str] = []
    in_port_table = False
    for line in out.splitlines():
        if line.startswith("Nmap scan report"):
            keep.append(line)
        elif line.startswith("PORT") and "STATE" in line and "SERVICE" in line:
            in_port_table = True
            keep.append(line)
        elif in_port_table:
            parts = line.split()
            if parts and "/" in parts[0]:
                keep.append(line)
            else:
                in_port_table = False
    if not keep:
        return "nmap_wrap: no parseable output (rc=%d)" % proc.returncode
    return "\n".join(keep)


@tool(
    "Look up the vendor name for a MAC address. Checks a hard-coded ~100-"
    "entry table of common vendors (Cisco, Aruba, Ubiquiti, TP-Link, "
    "Netgear, Apple, Samsung, Huawei, Intel, Realtek, Raspberry Pi, etc.). "
    "Returns 'unknown vendor (OUI: XX:XX:XX)' for prefixes not in the "
    "table. Works fully offline — no internet needed."
)
def oui_lookup(mac: str) -> str:
    cleaned = mac.strip().upper().replace("-", ":")
    # Also handle MACs without separators (12 hex digits).
    if len(cleaned) == 12 and ":" not in cleaned:
        cleaned = ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))
    parts = cleaned.split(":")
    if len(parts) < 3 or any(len(p) != 2 for p in parts[:3]):
        return "error: invalid MAC '%s'" % mac
    oui = ":".join(parts[:3])
    vendor = _OUI_TABLE.get(oui)
    if vendor:
        return "%s -> %s" % (mac.strip(), vendor)
    return "%s -> unknown vendor (OUI: %s)" % (mac.strip(), oui)


# --- Phase C: internet-dependent tools via SPP-or-LAN cascade --------------

_lappy_cve_proxy_url: str = ""
_lappy_shodan_proxy_url: str = ""


def configure_internet_tools(
    lappy_cve_proxy_url: str,
    lappy_shodan_proxy_url: str,
) -> None:
    """Called from agent.build_agent_from_config alongside configure_escalation."""
    global _lappy_cve_proxy_url, _lappy_shodan_proxy_url
    _lappy_cve_proxy_url = (lappy_cve_proxy_url or "").strip()
    _lappy_shodan_proxy_url = (lappy_shodan_proxy_url or "").strip()


def _spp_or_lan_get(
    upstream_url: str,
    lan_proxy_url: str,
    timeout: float = 30.0,
) -> str:
    """Fetch `upstream_url` via phone SPP relay first, fall back to `lan_proxy_url`.

    SPP path: POST to _spp_bridge_url with {"type": "http_get", "url": upstream_url}.
    Phone companion's HttpRelay.gd executes the request and replies with
    {"reply": {"status": <code>, "body": "<text>"}}.

    LAN path: GET lan_proxy_url directly (the Lappy rom-server proxy).

    Returns the response body text or an 'error: ...' / '... unavailable'
    string. Never raises — all failures are soft error strings.
    """
    if upstream_url and _spp_bridge_url:
        relay_req = {"type": "http_get", "url": upstream_url}
        try:
            req = urllib.request.Request(
                _spp_bridge_url + "/spp/request",
                data=json.dumps(relay_req).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    reply = data.get("reply") or {}
                    body = reply.get("body")
                    status = reply.get("status")
                    if status == 200 and body is not None:
                        return body
                    return "relay upstream status %s: %s" % (status, str(body)[:200])
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
            pass  # Fall through to LAN.

    if not lan_proxy_url:
        return "relay unavailable and LAN proxy not configured"
    try:
        with urllib.request.urlopen(lan_proxy_url, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except OSError:
            pass
        return "LAN HTTP %d: %s" % (e.code, body)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return "LAN error: %s" % e


def _vl_record_to_compact(item: dict) -> dict:
    """Normalize a CVE-RECORD 5.1 from Vulnerability-Lookup into the
    compact {id, cvss, summary} shape. Mirrors rom-server's helper."""
    cve_meta = item.get("cveMetadata") if isinstance(item.get("cveMetadata"), dict) else {}
    cid = cve_meta.get("cveId") or item.get("id") or ""

    cna = (item.get("containers") or {}).get("cna") or {}
    descs = cna.get("descriptions") or []
    summary = ""
    if descs and isinstance(descs[0], dict):
        summary = descs[0].get("value") or ""
    summary = (summary or "").strip().split("\n", 1)[0][:200]

    cvss = None
    for m in cna.get("metrics") or []:
        if not isinstance(m, dict):
            continue
        for vk in ("cvssV4_0", "cvssV3_1", "cvssV3_0", "cvssV2"):
            v = m.get(vk) or {}
            bs = v.get("baseScore") if isinstance(v, dict) else None
            if isinstance(bs, (int, float)) and (cvss is None or bs > cvss):
                cvss = bs
    return {"id": cid, "cvss": cvss, "summary": summary}


def _parse_cve_body(body: str, query: str) -> str:
    """Parse Vulnerability-Lookup raw OR Lappy proxy JSON into a compact summary.

    - VL raw (SPP path): {"metadata":..., "data":[<CVE-RECORD>]} OR a bare
      list of CVE-RECORDs (legacy circl.lu shape, defensive).
    - Lappy proxy (LAN path): {"q": "...", "hits": [{id, cvss, summary}]}.
    """
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return "cve_lookup: bad response (first 200 bytes):\n%s" % body[:200]

    # Shape 1: Lappy compact proxy.
    if isinstance(data, dict) and isinstance(data.get("hits"), list):
        hits = data["hits"]
    # Shape 2: VL raw upstream.
    elif isinstance(data, dict) and isinstance(data.get("data"), list):
        hits = [_vl_record_to_compact(r) for r in data["data"] if isinstance(r, dict)]
    # Shape 3: legacy list-of-records.
    elif isinstance(data, list):
        hits = [_vl_record_to_compact(r) if isinstance(r, dict) and "cveMetadata" in r
                else r for r in data]
    else:
        return "cve_lookup: no hits for '%s'" % query

    if not isinstance(hits, list):
        return "cve_lookup: no hits for '%s'" % query

    lines: List[str] = []
    for h in hits[:10]:
        if not isinstance(h, dict):
            continue
        cid = h.get("id") or "?"
        cvss = h.get("cvss")
        cvss_s = ("%.1f" % cvss) if isinstance(cvss, (int, float)) else str(cvss or "n/a")
        summary = (h.get("summary") or "").strip().split("\n", 1)[0][:200]
        lines.append("%s  CVSS %s  %s" % (cid, cvss_s, summary))
    if not lines:
        return "cve_lookup: no hits for '%s'" % query
    return "\n".join(lines)


@tool(
    "Search for Common Vulnerabilities and Exposures (CVEs) matching a "
    "keyword or product name (e.g. 'log4j', 'apache struts', 'vsftpd "
    "2.3.4'). Routes via the phone SPP relay first, falls back to Lappy's "
    "LAN proxy. Returns up to 10 hits with CVE-ID, CVSS score, and a "
    "one-line summary."
)
def cve_lookup(query: str) -> str:
    q = (query or "").strip()
    if not q:
        return "error: empty query"
    if not _lappy_cve_proxy_url and not _spp_bridge_url:
        return "cve_lookup not configured (no LAN proxy and no SPP bridge)"

    # SPP upstream URL (phone hits Vulnerability-Lookup directly).
    # cve.circl.lu/api/search was retired 2026-06-20; the new API is at
    # vulnerability.circl.lu/api/vulnerability/fulltext?q=<q>.
    upstream = "https://vulnerability.circl.lu/api/vulnerability/fulltext?q=" + urllib.parse.quote(q) + "&per_page=10"
    # LAN proxy URL (Lappy parses circl.lu server-side).
    if _lappy_cve_proxy_url:
        sep = "&" if "?" in _lappy_cve_proxy_url else "?"
        lan = _lappy_cve_proxy_url + sep + "q=" + urllib.parse.quote(q)
    else:
        lan = ""

    body = _spp_or_lan_get(upstream, lan)
    if body.startswith(("error:", "relay", "LAN ")):
        return "cve_lookup: %s" % body
    return _parse_cve_body(body, q)


def _parse_shodan_body(body: str, target: str) -> str:
    """Parse either raw Shodan API JSON OR Lappy proxy compact JSON."""
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return "shodan_query: bad response (first 200 bytes):\n%s" % body[:200]
    if isinstance(data, dict) and data.get("detail") and not data.get("ip"):
        # Shodan error message (e.g. "No information available").
        return "shodan: %s" % data["detail"]

    ip = data.get("ip_str") or data.get("ip") or target
    org = data.get("org") or data.get("org", "") or "?"
    osname = data.get("os") or "?"
    ports_raw = data.get("ports") or []
    if isinstance(ports_raw, list) and ports_raw and isinstance(ports_raw[0], dict):
        # Lappy proxy shape: [{port, service, product}, ...].
        port_lines = [
            "%s/%s %s %s" % (p.get("port", "?"), p.get("transport", "?"),
                              p.get("service", "?"), p.get("product", ""))
            for p in ports_raw[:30]
        ]
    else:
        # Raw Shodan shape: [21, 22, 80, ...] numeric.
        port_lines = [str(p) for p in ports_raw[:30]]
    vulns = data.get("vulns") or []
    if isinstance(vulns, dict):
        vulns = list(vulns.keys())

    out = ["ip=%s  org=%s  os=%s" % (ip, org, osname)]
    if port_lines:
        out.append("ports: " + ", ".join(port_lines))
    if vulns:
        out.append("vulns: " + ", ".join(str(v) for v in vulns[:10]))
    return "\n".join(out)


@tool(
    "Look up Shodan's view of a public IP (open ports, services, org, OS, "
    "vulns). Routes via the phone SPP relay first, falls back to Lappy's "
    "LAN proxy which holds the API key. Returns a compact summary; "
    "Shodan API key is NEVER present on the device."
)
def shodan_query(target: str) -> str:
    t = (target or "").strip()
    if not t:
        return "error: empty target"
    if not _lappy_shodan_proxy_url and not _spp_bridge_url:
        return "shodan_query not configured (no LAN proxy and no SPP bridge)"

    # SPP path: phone holds its own key in the future APK build. Today the
    # device doesn't know the key, so we leave upstream empty and the cascade
    # falls straight through to Lappy's proxy. Pass target via the LAN query.
    upstream = ""  # phone key not provisioned yet (Phase A APK concern)
    if _lappy_shodan_proxy_url:
        sep = "&" if "?" in _lappy_shodan_proxy_url else "?"
        lan = _lappy_shodan_proxy_url + sep + "target=" + urllib.parse.quote(t)
    else:
        lan = ""

    body = _spp_or_lan_get(upstream, lan)
    if body.startswith(("error:", "relay", "LAN ")):
        return "shodan_query: %s" % body
    return _parse_shodan_body(body, t)


def all_schemas() -> List[Dict[str, Any]]:
    return [t.schema() for t in _TOOLS.values()]


def dispatch(name: str, **args: Any) -> str:
    """Invoke a registered tool by name. Raises KeyError if unknown.

    Called as dispatch("run_shell", cmd="echo hi") — kwargs become the
    tool's parameters.
    """
    return _TOOLS[name].call(**args)


def names() -> List[str]:
    return list(_TOOLS.keys())
