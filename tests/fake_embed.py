#!/usr/bin/env python3
"""A loopback OpenAI-compatible embedding endpoint for tests.

Usage: fake_embed.py <control-dir>   (writes its port to <control>/port, then serves until killed)
Or in-process: serve(control) returns the server; call shutdown() when done.

Files in the control directory steer it, read on every request:
  dim        vector length (default 8)
  seed       any text; a different seed is a different model under the same name
  mode       normal (default) | jitter (a random component) | redirect (307/308 to <control>/redirect)
  status     307 or 308 for mode redirect (default 307)
  forward    a base URL to forward the request to, whose response is passed through unchanged
Every request appends one JSON line to <control>/requests.log: method, path, headers, body.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def vector(seed: str, text: str, dim: int) -> list[float]:
    values = []
    for i in range(dim):
        digest = hashlib.sha256(f"{seed}\0{text}\0{i}".encode("utf-8")).digest()
        values.append(round(int.from_bytes(digest[:4], "big") / 2**31 - 1.0, 6))
    return values


def handler_for(control: Path):
    def read(name: str, default: str = "") -> str:
        path = control / name
        return path.read_text(encoding="utf-8").strip() if path.exists() else default

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            with open(control / "requests.log", "a", encoding="utf-8") as log:
                log.write(json.dumps({"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body.decode("utf-8", "replace")}) + "\n")
            mode = read("mode", "normal")
            if mode == "redirect":
                self.send_response(int(read("status", "307")))
                self.send_header("Location", read("redirect"))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            forward = read("forward")
            if forward:
                request = urllib.request.Request(forward.rstrip("/") + "/embeddings", data=body, headers={"Content-Type": "application/json"}, method="POST")
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(request, timeout=60) as response:
                    payload = response.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            data = json.loads(body.decode("utf-8"))
            inputs = data["input"] if isinstance(data["input"], list) else [data["input"]]
            dim, seed = int(read("dim", "8")), read("seed", "seed-1")
            vectors = [vector(seed, text, dim) for text in inputs]
            if mode == "jitter":
                vectors = [[v + random.uniform(0.001, 0.01) for v in vec] for vec in vectors]
            payload = json.dumps({"object": "list", "data": [{"object": "embedding", "index": i, "embedding": vec} for i, vec in enumerate(vectors)], "model": data.get("model"), "usage": {"prompt_tokens": 0, "total_tokens": 0}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def serve(control: Path) -> ThreadingHTTPServer:
    control.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(control))
    server.daemon_threads = True
    (control / "port").write_text(str(server.server_address[1]))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def base_url(control: Path) -> str:
    return f"http://127.0.0.1:{(control / 'port').read_text().strip()}/v1"


def config_env_text(base_url: str, db: str = "", model: str = "nomic-embed-text", provider: str = "openai") -> str:
    values = {"MEMU_MEMORY_MODE": "local", "MEMU_DB": db, "MEMU_EMBED_PROVIDER": provider, "MEMU_EMBED_MODEL": model, "MEMU_API_KEY": "local", "MEMU_BASE_URL": base_url, "MEMU_TELEMETRY": "0"}
    return "".join(f"{key}={value}\n" for key, value in values.items())


def requests(control: Path) -> list[dict]:
    log = control / "requests.log"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


if __name__ == "__main__":
    server = serve(Path(sys.argv[1]))
    threading.Event().wait()
