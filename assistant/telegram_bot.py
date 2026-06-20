"""SlothOS assistant — Telegram Bot API polling thread.

Long-polls getUpdates and forwards inbound messages to the AssistantDaemon
under conversation_id "tg-{chat_id}". When the agent job finishes, the
final text is sent back via sendMessage.

Stdlib only (urllib.request) — matches the rest of the assistant. No new
deps on the device.

Auth: allowed_chat_ids whitelist. Empty set = deny ALL messages. There is
no allow-all mode.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Set

# Telegram caps sendMessage at 4096 chars and getUpdates long-poll at 50s.
MSG_CAP = 4096
TYPING_REFRESH_S = 2.0  # how often we re-send the typing indicator while waiting
ERROR_BACKOFF_S = 5.0   # sleep after a poll-loop exception


class TelegramBot:
    def __init__(
        self,
        token: str,
        allowed_chat_ids: Set[int],
        daemon: Any,  # AssistantDaemon — typed loosely to avoid import cycle
        poll_timeout: int = 30,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.token = token.strip()
        self.allowed = set(allowed_chat_ids)
        self.daemon = daemon
        self.poll_timeout = max(1, min(int(poll_timeout), 50))
        self.log_fn = log_fn or (lambda _msg: None)
        self._base = "https://api.telegram.org/bot%s" % self.token
        # Offset for getUpdates — only fetch updates newer than this id.
        self._offset = 0
        self._thread: Optional[threading.Thread] = None

    # --- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._poll_loop, name="tg-poll", daemon=True
        )
        self._thread.start()
        self.log_fn("[telegram] poll thread started")

    # --- polling ---------------------------------------------------------

    def _poll_loop(self) -> None:
        while True:
            try:
                resp = self._api_call(
                    "getUpdates",
                    {"timeout": self.poll_timeout, "offset": self._offset},
                    timeout=self.poll_timeout + 10,
                )
                for update in resp.get("result", []):
                    try:
                        self._handle_update(update)
                    finally:
                        # Advance offset regardless of handler success —
                        # a broken update must not starve the queue.
                        self._offset = update.get("update_id", self._offset) + 1
            except Exception as e:
                self.log_fn("[telegram] poll error: %s" % e)
                time.sleep(ERROR_BACKOFF_S)

    def _handle_update(self, update: Dict[str, Any]) -> None:
        msg = update.get("message")
        if not msg:
            return  # edits, channel posts, callbacks etc. — ignored in v1
        chat_id = msg.get("chat", {}).get("id")
        text = (msg.get("text") or "").strip()
        if chat_id is None or not text:
            return

        if chat_id not in self.allowed:
            self._send(chat_id, "Unauthorized.")
            self.log_fn("[telegram] denied chat_id=%s" % chat_id)
            return

        # /start, /help — lightweight built-ins that skip the agent.
        if text in ("/start", "/help"):
            self._send(
                chat_id,
                "SlothOS assistant bot. Send any text — it runs on the "
                "device with full tool access (shell, files, system_info).",
            )
            return

        self.log_fn("[telegram] inbound chat_id=%s text=%r" % (chat_id, text[:80]))
        conv_id = "tg-%s" % chat_id
        result = self.daemon.submit(text, conversation_id=conv_id)
        job_id = result["job_id"]
        # Don't block the poll loop — wait for the job in a worker thread.
        threading.Thread(
            target=self._wait_and_reply,
            args=(job_id, chat_id),
            name="tg-wait-%s" % job_id,
            daemon=True,
        ).start()

    def _wait_and_reply(self, job_id: str, chat_id: int) -> None:
        job = self.daemon.jobs.get(job_id)
        if job is None:
            self._send(chat_id, "(internal error: job vanished)")
            return

        self._send_typing(chat_id)
        last_typing = time.monotonic()
        while not job.done:
            time.sleep(0.5)
            now = time.monotonic()
            if now - last_typing >= TYPING_REFRESH_S:
                self._send_typing(chat_id)
                last_typing = now

        # Scan events in reverse for the terminal text.
        reply_text: Optional[str] = None
        with job.lock:
            for ev in reversed(job.events):
                t = ev.get("t")
                if t == "done":
                    reply_text = ev.get("v")
                    break
                if t == "error":
                    reply_text = "error: %s" % ev.get("v")
                    break

        if reply_text is None:
            reply_text = "(no reply from agent)"
        if len(reply_text) > MSG_CAP:
            reply_text = reply_text[: MSG_CAP - 14] + "…[truncated]"
        self._send(chat_id, reply_text)

    # --- API helpers -----------------------------------------------------

    def _api_call(
        self, method: str, params: Dict[str, Any], timeout: int = 30
    ) -> Dict[str, Any]:
        url = "%s/%s" % (self._base, method)
        data = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            # Telegram returns JSON error bodies even on HTTP errors.
            try:
                payload = json.loads(e.read().decode("utf-8"))
                self.log_fn("[telegram] %s → HTTP %d: %s" % (method, e.code, payload))
            except Exception:
                self.log_fn("[telegram] %s → HTTP %d" % (method, e.code))
            return {}
        except urllib.error.URLError as e:
            raise  # surfaced to the poll loop's backoff

    def _send(self, chat_id: int, text: str) -> None:
        self._api_call("sendMessage", {"chat_id": chat_id, "text": text[:MSG_CAP]})

    def _send_typing(self, chat_id: int) -> None:
        self._api_call(
            "sendChatAction",
            {"chat_id": chat_id, "action": "typing"},
            timeout=10,
        )
