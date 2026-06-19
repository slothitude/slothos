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
