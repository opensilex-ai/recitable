"""A fake Ollama HTTP server on 127.0.0.1 for the extraction tests (tests/test_capture_extract.py).

Used in-process by the test: `FakeOllama` binds a free loopback port, answers /api/version, /api/tags, /api/show and
/api/chat, records every request, and can be scripted per chat call. Nothing here touches a real Ollama service.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIGEST = "sha256:" + "0" * 64
OK_CONTENT = json.dumps({"memories": []})


class FakeOllama:
    def __init__(self, chat=None, tags=None, show=None, cloud=None, redirect=None):
        self.chat = chat if chat is not None else [{"content": OK_CONTENT}]
        self.tags = tags if tags is not None else [{"name": "qwen2.5:14b", "model": "qwen2.5:14b", "digest": DIGEST}]
        self.show = show if show is not None else {"status": 200, "body": {"details": {"format": "gguf"}, "modelfile": ""}}
        self.cloud = cloud if cloud is not None else {"status": 403, "body": {"error": "ollama cloud is disabled: fake"}}
        self.redirect = redirect  # (status, location)
        self.requests: list[tuple[str, dict]] = []
        self.server = None
        self.thread = None

    # scripting

    def next_chat(self, body: dict) -> dict:
        if callable(self.chat):
            return self.chat(body)
        if not isinstance(self.chat, list):
            return self.chat
        if len(self.chat) > 1:
            return self.chat.pop(0)
        return self.chat[0] if self.chat else {"content": OK_CONTENT}

    # lifecycle

    def __enter__(self) -> "FakeOllama":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # keep the test output clean
                pass

            def _send(self, status: int, body=None, raw: bytes | None = None) -> None:
                data = raw if raw is not None else json.dumps(body if body is not None else {}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length) if length else b""
                try:
                    parsed = json.loads(data or b"{}")
                except ValueError:
                    parsed = {}
                return parsed if isinstance(parsed, dict) else {}

            def _redirect(self) -> bool:
                if not fake.redirect:
                    return False
                status, location = fake.redirect
                self.send_response(status)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True

            def do_GET(self):
                if self._redirect():
                    return
                if self.path == "/api/version":
                    return self._send(200, {"version": "0.0.0-fake"})
                if self.path == "/api/tags":
                    return self._send(200, {"models": fake.tags})
                self._send(404, {"error": "not found"})

            def do_POST(self):
                body = self._read()
                fake.requests.append((self.path, body))
                if self._redirect():
                    return
                if self.path == "/api/show":
                    if str(body.get("model", "")).endswith("-cloud"):
                        answer = fake.cloud
                    else:
                        answer = fake.show
                    return self._send(int(answer.get("status", 200)), answer.get("body"))
                if self.path == "/api/chat":
                    answer = fake.next_chat(body)
                    if answer.get("hang"):
                        time.sleep(float(answer["hang"]))
                    if answer.get("raw") is not None:
                        return self._send(int(answer.get("status", 200)), raw=answer["raw"])
                    if answer.get("body") is not None:
                        return self._send(int(answer.get("status", 200)), answer["body"])
                    status = int(answer.get("status", 200))
                    if status != 200:
                        return self._send(status, {"error": answer.get("error", "fake error")})
                    response = {
                        "message": {"role": "assistant", "content": answer.get("content", OK_CONTENT)},
                        "done": answer.get("done", True),
                        "done_reason": answer.get("done_reason", "stop"),
                        "prompt_eval_count": int(answer.get("prompt_eval_count", 12)),
                        "eval_count": int(answer.get("eval_count", 6)),
                    }
                    return self._send(200, response)
                self._send(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def chats(self) -> list[dict]:
        return [body for path, body in self.requests if path == "/api/chat"]
