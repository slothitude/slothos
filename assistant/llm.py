"""SlothOS assistant — thin Ollama client.

Stdlib-only. Wraps Ollama's /api/chat with native tool-calling. The agent
loop in agent.py consumes the parsed response; this module owns transport.

Design notes:
- Non-streaming. The daemon streams *events* to the UI by emitting a final
  chunk after the model returns, not token-by-token from Ollama. This keeps
  the transport layer dead simple and matches the SSE-via-polling contract
  in server.py. Perceived latency cost is acceptable on a 30 fps handheld.
- urllib.request because the device has no httpx/fastapi. Mirrors the
  bt_gamepad daemon's stdlib-only stance.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional


class LLMError(Exception):
    """Raised when Ollama is unreachable or returns a non-200 / malformed body."""


class OllamaClient:
    def __init__(self, base_url: str, model: str, timeout: float = 90.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Call /api/chat with the message history + tool schemas.

        Returns the full response dict. Callers should pull .message.content
        and .message.tool_calls from the nested structure.
        """
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools

        body = json.dumps(payload).encode("utf-8")
        url = "%s/api/chat" % self.base_url
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    raise LLMError("Ollama returned HTTP %d" % resp.status)
                raw = resp.read().decode("utf-8")
        except urllib.error.URLError as e:
            raise LLMError("Ollama unreachable at %s: %s" % (url, e)) from e
        except urllib.error.HTTPError as e:
            raise LLMError("Ollama HTTP %d: %s" % (e.code, e.reason)) from e

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            raise LLMError("Ollama returned non-JSON body: %s" % e) from e

        if "message" not in parsed:
            raise LLMError("Ollama response missing 'message' field: %s" % raw[:200])
        return parsed

    def warm(self) -> None:
        """Poke the model with a 1-token prompt so the first real turn is fast."""
        try:
            self.chat(messages=[{"role": "user", "content": "hi"}])
        except LLMError:
            # Warm failure is non-fatal — the daemon still starts.
            pass
