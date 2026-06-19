"""SlothOS assistant — agent loop.

ReAct-style loop driven by Ollama's native tool-calling. The model decides
when to call tools; we execute them locally and feed results back until the
model produces a final text response (no tool_calls) or hits the step cap.

Stdlib only. Mirrors bt_gamepad's dependency stance.

The loop itself is synchronous (blocking). server.py runs it in a worker
thread per conversation job; multiple conversations can be in flight.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

import llm
import tools

# Cap on result text passed back to the model. tools.py already caps, but we
# double-check here so a future tool can't accidentally blow context.
TOOL_RESULT_CAP = 4096


class Agent:
    def __init__(
        self,
        client: llm.OllamaClient,
        system_prompt: str,
        max_steps: int = 8,
        max_tool_calls_per_conv: int = 50,
        history_max_messages: int = 16,
        state_dir: Optional[str] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.client = client
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.max_tool_calls_per_conv = max_tool_calls_per_conv
        self.history_max_messages = history_max_messages
        self.state_dir = state_dir
        self._log = log_fn or (lambda _msg: None)

    # --- Conversation state -------------------------------------------------

    def load_history(self, conversation_id: str) -> List[Dict[str, Any]]:
        if not self.state_dir:
            return []
        path = os.path.join(self.state_dir, "%s.json" % conversation_id)
        if not os.path.exists(path):
            return []
        try:
            with open(path) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (OSError, json.JSONDecodeError) as e:
            self._log("state load failed for %s: %s" % (conversation_id, e))
        return []

    def save_history(self, conversation_id: str, history: List[Dict[str, Any]]) -> None:
        if not self.state_dir:
            return
        os.makedirs(self.state_dir, exist_ok=True)
        path = os.path.join(self.state_dir, "%s.json" % conversation_id)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(history, f)
            os.replace(tmp, path)
        except OSError as e:
            self._log("state save failed for %s: %s" % (conversation_id, e))

    def _trim(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Keep the most recent N messages, but never drop the tool→assistant
        # pairing mid-sequence (Ollama rejects orphan tool messages).
        if len(history) <= self.history_max_messages:
            return history
        trimmed = history[-self.history_max_messages:]
        # If the oldest message is a tool result with no preceding assistant
        # tool_calls request, drop leading tool messages until stable.
        while trimmed and trimmed[0].get("role") == "tool":
            trimmed = trimmed[1:]
        return trimmed

    # --- The loop -----------------------------------------------------------

    def run(
        self,
        message: str,
        conversation_id: Optional[str],
        emit: Callable[[Dict[str, Any]], None],
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Run one user turn. emit() receives every event for streaming.

        Returns the final assistant text.
        """
        conversation_id = conversation_id or "t-%d" % int(time.time())
        history = self.load_history(conversation_id)

        messages: List[Dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": message})

        tool_call_count = 0
        final_text = ""

        for step in range(self.max_steps):
            if cancel_flag and cancel_flag():
                final_text = "(cancelled)"
                emit({"t": "done", "v": final_text})
                break

            try:
                resp = self.client.chat(messages=messages, tools=tools.all_schemas())
            except llm.LLMError as e:
                self._log("LLM error step %d: %s" % (step, e))
                emit({"t": "error", "v": "Ollama error: %s" % e})
                return "Ollama error: %s" % e

            msg = resp.get("message", {})
            # Re-serialize the assistant message with ONLY the fields Ollama's
            # chat format expects. qwen3 adds a `thinking` field that, when fed
            # back in the next turn, causes the model to re-emit the same
            # tool_call indefinitely. Stripping it breaks the loop.
            clean_msg: Dict[str, Any] = {"role": "assistant"}
            if msg.get("content"):
                clean_msg["content"] = msg["content"]
            if msg.get("tool_calls"):
                clean_msg["tool_calls"] = msg["tool_calls"]
            messages.append(clean_msg)

            tool_calls = msg.get("tool_calls") or []
            content = msg.get("content") or ""

            if not tool_calls:
                # Final answer.
                final_text = content.strip() or "(no response)"
                emit({"t": "done", "v": final_text})
                break

            # Emit any inline assistant text before tool calls as a token stream.
            if content.strip():
                emit({"t": "token", "v": content})

            for call in tool_calls:
                if tool_call_count >= self.max_tool_calls_per_conv:
                    cap_msg = (
                        "Tool-call cap (%d) reached for this conversation."
                        % self.max_tool_calls_per_conv
                    )
                    emit({"t": "error", "v": cap_msg})
                    final_text = cap_msg
                    messages.append({"role": "assistant", "content": cap_msg})
                    break

                fn = call.get("function", call)  # Ollama format: {name, arguments}
                name = fn.get("name", "")
                raw_args = fn.get("arguments", {})
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        args = {}
                else:
                    args = raw_args or {}

                if name not in tools.names():
                    result = "error: unknown tool '%s'" % name
                else:
                    try:
                        result = tools.dispatch(name, **args)
                    except TypeError as e:
                        result = "error: bad arguments to %s: %s" % (name, e)
                    except Exception as e:
                        result = "error: %s raised %s" % (name, e)

                if len(result) > TOOL_RESULT_CAP:
                    result = result[:TOOL_RESULT_CAP] + "...[truncated]"

                tool_call_count += 1
                self._log(
                    "tool %s args=%s -> %s"
                    % (name, json.dumps(args, default=str)[:200], result[:200])
                )
                emit(
                    {
                        "t": "tool",
                        "name": name,
                        "args": args,
                        "result": result,
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "name": name,
                        "content": result,
                    }
                )
            else:
                # No break → continue the loop to let the model process results.
                continue
            # Break-out from tool cap above.
            if final_text:
                emit({"t": "done", "v": final_text})
                break
        else:
            # Step cap exhausted without a final message.
            final_text = "Hit step cap (%d) — try a simpler request." % self.max_steps
            emit({"t": "done", "v": final_text})

        # Persist conversation. We keep system message out of the saved
        # history (it's re-injected each turn) and include assistant+user turns.
        saved = [m for m in messages if m.get("role") in ("user", "assistant", "tool")]
        # Drop trailing tool messages if we aborted mid-loop.
        self.save_history(conversation_id, self._trim(saved[-self.history_max_messages:]))
        return final_text


# --- Config loading + self-test --------------------------------------------


def _load_config(path: Optional[str]) -> Dict[str, Any]:
    """Load config from a flat YAML file (key: value, comments with #).

    The on-device config is intentionally simple — flat top-level keys, no
    nesting, no quoting tricks — so we avoid the pyyaml dependency. Stdlib only.
    """
    cfg_path = path or os.environ.get(
        "SLOTHOS_ASSISTANT_CONFIG",
        "/usr/local/slothos/assistant/config.yaml",
    )
    out: Dict[str, Any] = {}
    with open(cfg_path) as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, _, val = line.partition(":")
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            out[key] = _coerce(val)
    return out


def _coerce(val: str) -> Any:
    """Best-effort scalar coercion: int, float, bool, else string."""
    low = val.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    # int
    try:
        return int(val)
    except ValueError:
        pass
    # float
    try:
        return float(val)
    except ValueError:
        pass
    return val


def build_agent_from_config(cfg: Dict[str, Any], log_fn: Optional[Callable[[str], None]] = None) -> Agent:
    system_prompt_path = cfg.get(
        "system_prompt_path", "/usr/local/slothos/assistant/system_prompt.md"
    )
    try:
        with open(system_prompt_path) as f:
            system_prompt = f.read()
    except OSError:
        system_prompt = "You are the SlothOS assistant."

    client = llm.OllamaClient(
        base_url=cfg["ollama_url"],
        model=cfg["model"],
        timeout=float(cfg.get("llm_timeout", 90)),
    )

    # Phase B: pass escalation config (Lappy LAN + phone SPP relay bridge)
    # to the tool registry. Empty values disable escalate_to_lappy's
    # corresponding paths. Mirrors the configure_telegram(...) pattern.
    tools.configure_escalation(
        lappy_url=str(cfg.get("lappy_ollama_url", "") or ""),
        lappy_model=str(cfg.get("lappy_model", "") or ""),
        spp_bridge_url=str(cfg.get("spp_bridge_url", "") or ""),
        relay_timeout=float(cfg.get("escalate_relay_timeout_s", 30) or 30),
    )

    # Phase C: internet-dependent tool endpoints (LAN fallback for cve_lookup
    # and shodan_query when the phone SPP relay is unavailable).
    tools.configure_internet_tools(
        lappy_cve_proxy_url=str(cfg.get("lappy_cve_proxy_url", "") or ""),
        lappy_shodan_proxy_url=str(cfg.get("lappy_shodan_proxy_url", "") or ""),
    )

    return Agent(
        client=client,
        system_prompt=system_prompt,
        max_steps=int(cfg.get("max_steps", 8)),
        max_tool_calls_per_conv=int(cfg.get("max_tool_calls_per_conv", 50)),
        history_max_messages=int(cfg.get("history_max_messages", 16)),
        state_dir=cfg.get("state_dir"),
        log_fn=log_fn,
    )


def _self_test() -> int:
    """Run 3 canned turns against a real Ollama. Returns process exit code."""
    import sys

    cfg_path = sys.argv[3] if len(sys.argv) >= 4 else None
    cfg = _load_config(cfg_path)

    log_lines: List[str] = []

    def log_fn(msg: str) -> None:
        log_lines.append(msg)
        print("[agent]", msg)

    agent = build_agent_from_config(cfg, log_fn=log_fn)

    test_cases = [
        ("no_tools", "What is 2+2? Answer with just the number."),
        ("one_tool", "Run the shell command 'echo hello-from-shell' and tell me the output."),
        ("chain_tools", "Get the system info, then write the battery percentage to /tmp/slothos-bat-test.txt using write_file."),
    ]

    failures = 0
    for label, prompt in test_cases:
        print("\n=== test: %s ===" % label)
        events: List[Dict[str, Any]] = []
        conv_id = "selftest-%s-%s" % (label, uuid.uuid4().hex[:6])
        try:
            final = agent.run(
                prompt,
                conversation_id=conv_id,
                emit=events.append,
            )
        except Exception as e:
            print("  EXCEPTION:", e)
            failures += 1
            continue
        # Assert: every run ends with a 'done' event.
        done = [e for e in events if e.get("t") == "done"]
        if not done:
            print("  FAIL: no done event")
            failures += 1
            continue
        # Tool-using cases must emit at least one tool event.
        if label != "no_tools":
            tool_events = [e for e in events if e.get("t") == "tool"]
            if not tool_events:
                print("  FAIL: expected tool events, got none. Final: %s" % done[0].get("v"))
                failures += 1
                continue
        print("  OK: final='%s'" % str(done[0].get("v"))[:120])

    if failures:
        print("\n%d/%d tests failed" % (failures, len(test_cases)))
        return 1
    print("\nAll self-tests passed.")
    return 0


if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test":
        sys.exit(_self_test())
    print("agent.py: use --self-test to run canned turns, or import from server.py")
