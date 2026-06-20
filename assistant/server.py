"""SlothOS assistant — localhost daemon.

http.server.BaseHTTPRequestHandler on 127.0.0.1:8446. Stdlib only — the
device has no fastapi/uvicorn/httpx, and we want zero new deps.

Endpoints:
    GET  /api/health                       → {"ok": true, "model": ..., "tools": [...]}
    POST /api/chat                         → {"job_id", "conversation_id"}
        Body: {"message": str, "conversation_id"?: str}
    GET  /api/chat/jobs/{id}/events?since=N
        → newline-delimited JSON events (see streaming protocol below)
    POST /api/chat/jobs/{id}/cancel        → {"ok": true}

Streaming protocol (one JSON object per line in the response body):
    {"t":"token","v":"Hello"}
    {"t":"tool","name":"system_info","args":{},"result":"..."}
    {"t":"done","v":"final text"}
    {"t":"error","v":"Ollama unreachable: ..."}
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import agent as agent_mod
import llm
import tools


# Per-job state. Worker thread appends events; UI polls the ring buffer.
class Job:
    def __init__(
        self,
        job_id: str,
        conversation_id: str,
        message: str,
    ) -> None:
        self.id = job_id
        self.conversation_id = conversation_id
        self.message = message
        self.events: List[Dict[str, Any]] = []
        self.done = False
        self.cancel_requested = False
        self.lock = threading.Lock()

    def emit(self, event: Dict[str, Any]) -> None:
        with self.lock:
            self.events.append(event)
            if event.get("t") in ("done", "error"):
                self.done = True

    def events_since(self, since: int) -> List[Dict[str, Any]]:
        with self.lock:
            return list(self.events[since:])


class AssistantDaemon:
    def __init__(self, ag: agent_mod.Agent, host: str, port: int) -> None:
        self.agent = ag
        self.host = host
        self.port = port
        self.jobs: Dict[str, Job] = {}
        self.jobs_lock = threading.Lock()

    def submit(self, message: str, conversation_id: Optional[str]) -> Dict[str, str]:
        job_id = "j-%s" % uuid.uuid4().hex[:10]
        conversation_id = conversation_id or "c-%s" % uuid.uuid4().hex[:10]
        job = Job(job_id, conversation_id, message)
        with self.jobs_lock:
            self.jobs[job_id] = job
        t = threading.Thread(target=self._worker, args=(job,), daemon=True)
        t.start()
        return {"job_id": job_id, "conversation_id": conversation_id}

    def _worker(self, job: Job) -> None:
        try:
            self.agent.run(
                job.message,
                conversation_id=job.conversation_id,
                emit=job.emit,
                cancel_flag=lambda: job.cancel_requested,
            )
        except Exception as e:
            # Any uncaught error in the loop surfaces as a terminal event.
            job.emit({"t": "error", "v": "agent crash: %s" % e})
        finally:
            job.done = True

    def cancel(self, job_id: str) -> bool:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
        if job is None:
            return False
        job.cancel_requested = True
        return True


DAEMON: Optional[AssistantDaemon] = None  # set in main()


def _json_response(handler: BaseHTTPRequestHandler, status: int, body: Any) -> None:
    payload = json.dumps(body).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def _ndjson_response(
    handler: BaseHTTPRequestHandler, events: List[Dict[str, Any]]
) -> None:
    body = "".join(json.dumps(e) + "\n" for e in events).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    # Quiet logging — the device's /var/log is small.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _read_json(self) -> Optional[Dict[str, Any]]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length == 0:
            return None
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def do_GET(self) -> None:  # noqa: N802 — stdlib name
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/health":
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "tools": tools.names(),
                    "jobs": len(DAEMON.jobs),
                    "ts": int(time.time()),
                },
            )
            return

        if path.startswith("/api/chat/jobs/") and path.endswith("/events"):
            parts = path.split("/")
            # /api/chat/jobs/{id}/events → ['', 'api','chat','jobs', ID, 'events']
            if len(parts) != 6:
                _json_response(self, 404, {"error": "not found"})
                return
            job_id = parts[4]
            with DAEMON.jobs_lock:
                job = DAEMON.jobs.get(job_id)
            if job is None:
                _json_response(self, 404, {"error": "unknown job"})
                return
            qs = parsed.query
            since = 0
            if qs:
                # Minimal query parse — just `since=N`.
                for kv in qs.split("&"):
                    if kv.startswith("since="):
                        try:
                            since = int(kv[6:])
                        except ValueError:
                            pass
            _ndjson_response(self, job.events_since(since))
            return

        _json_response(self, 404, {"error": "not found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/chat":
            body = self._read_json()
            if not body or "message" not in body:
                _json_response(self, 400, {"error": "missing 'message'"})
                return
            message = str(body["message"])
            conversation_id = body.get("conversation_id")
            if conversation_id is not None:
                conversation_id = str(conversation_id)
            result = DAEMON.submit(message, conversation_id)
            _json_response(self, 202, result)
            return

        if path.startswith("/api/chat/jobs/") and path.endswith("/cancel"):
            parts = path.split("/")
            if len(parts) != 6:
                _json_response(self, 404, {"error": "not found"})
                return
            job_id = parts[4]
            ok = DAEMON.cancel(job_id)
            _json_response(self, 200 if ok else 404, {"ok": ok})
            return

        _json_response(self, 404, {"error": "not found", "path": path})


def main() -> int:
    global DAEMON
    import sys

    cfg_path = None
    if "--config" in sys.argv:
        i = sys.argv.index("--config")
        cfg_path = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
    cfg = agent_mod._load_config(cfg_path)

    # Audit logger — every tool call gets a line in /var/log/slothos-assistant.log.
    log_path = cfg.get("log_path", "/var/log/slothos-assistant.log")
    try:
        # Open in append mode; create if missing. If /var/log isn't writable,
        # fall back to a sidecar in state_dir.
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        log_file = open(log_path, "a", buffering=1)  # line-buffered
    except OSError:
        fallback = os.path.join(cfg.get("state_dir", "/tmp"), "slothos-assistant.log")
        try:
            log_file = open(fallback, "a", buffering=1)
        except OSError:
            log_file = None

    def log_fn(msg: str) -> None:
        line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        if log_file:
            try:
                log_file.write(line + "\n")
            except OSError:
                pass
        print("[audit]", line)

    agent = agent_mod.build_agent_from_config(cfg, log_fn=log_fn)

    if cfg.get("warm_on_start", True):
        print("[server] warming model %s…" % cfg["model"])
        threading.Thread(target=agent.client.warm, daemon=True).start()

    DAEMON = AssistantDaemon(
        agent, host=cfg.get("host", "127.0.0.1"), port=int(cfg.get("port", 8446))
    )

    # Telegram bot — optional. Thread lives inside the daemon process and
    # submits jobs via DAEMON.submit, sharing the agent loop + state with
    # the HTTP API. No token = disabled.
    tg_token = str(cfg.get("telegram_bot_token", "") or "").strip()
    if not tg_token:
        secret = str(cfg.get("telegram_secret_file", "") or "").strip()
        if secret:
            try:
                with open(secret) as f:
                    tg_token = f.read().strip()
            except OSError:
                tg_token = ""
    if tg_token:
        # Configure the send_telegram tool with the same token + notify chat.
        notify_id = int(cfg.get("telegram_notify_chat_id", 0) or 0)
        tools.configure_telegram(tg_token, notify_id)

        allowed = set()
        for id_str in str(cfg.get("telegram_allowed_chat_ids", "")).split(","):
            id_str = id_str.strip()
            if id_str:
                try:
                    allowed.add(int(id_str))
                except ValueError:
                    pass
        try:
            from telegram_bot import TelegramBot
        except ImportError as e:
            print("[server] telegram_bot import failed: %s" % e)
            tg_token = ""

        if tg_token:
            bot = TelegramBot(
                token=tg_token,
                allowed_chat_ids=allowed,
                daemon=DAEMON,
                poll_timeout=int(cfg.get("telegram_poll_timeout", 30)),
                log_fn=log_fn,
            )
            bot.start()
            print(
                "[server] telegram bot started, allowed chats: %s, notify: %d"
                % (allowed or "(none)", notify_id)
            )
    else:
        print("[server] telegram bot disabled (no token in config)")

    server = ThreadingHTTPServer((DAEMON.host, DAEMON.port), Handler)
    print("[server] listening on %s:%d" % (DAEMON.host, DAEMON.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[server] shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
