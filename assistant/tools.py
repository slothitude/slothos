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
