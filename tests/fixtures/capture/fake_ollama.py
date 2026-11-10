"""A fake "ollama" executable for the private-server tests (tests/test_capture_extract.py).

The test copies this template, prepends a shebang naming a real interpreter and chmods it 0755. The fake reads
<its directory>/fake-ollama.json on every request and appends JSON lines to <its directory>/fake-ollama.log:

    {"event": "start", "pid": .., "pgid": .., "ppid": ..}
    {"event": "sigterm"}
    {"event": "child", "pid": ..}
    {"event": "chat", "request": ..}

Config keys: delay (seconds before binding), fork (start a stand-in runner child), tags, show, cloud, chat
(each {"status": .., "body": ..}). It exits on SIGTERM by itself, and it binds only 127.0.0.1 from OLLAMA_HOST.
"""

import json
import os
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "fake-ollama.json")
LOG = os.path.join(HERE, "fake-ollama.log")
INHERITED_TERM = signal.getsignal(signal.SIGTERM)  # before main installs its own handler


def config():
    try:
        with open(CONFIG) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def log(event, **fields):
    line = json.dumps({"event": event, **fields}) + "\n"
    with open(LOG, "a") as handle:
        handle.write(line)


def on_term(*_args):
    log("sigterm", pid=os.getpid())
    os._exit(0)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body=None):
        data = json.dumps(body if body is not None else {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read(self):
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else b""
        try:
            parsed = json.loads(data or b"{}")
        except ValueError:
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    def do_GET(self):
        cfg = config()
        if self.path == "/api/version":
            return self._send(200, {"version": "0.0.0-fake"})
        if self.path == "/api/tags":
            return self._send(200, {"models": cfg.get("tags", [])})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        cfg = config()
        body = self._read()
        if self.path == "/api/show":
            if str(body.get("model", "")).endswith("-cloud"):
                answer = cfg.get("cloud", {"status": 403, "body": {"error": "ollama cloud is disabled: fake"}})
            else:
                answer = cfg.get("show", {"status": 200, "body": {"details": {"format": "gguf"}, "modelfile": ""}})
            return self._send(int(answer.get("status", 200)), answer.get("body"))
        if self.path == "/api/chat":
            log("chat", request=body)
            answer = cfg.get("chat", {"status": 200, "body": {"message": {"content": "{\"memories\": []}"},
                                                             "done": True, "done_reason": "stop", "prompt_eval_count": 10,
                                                             "eval_count": 5}})
            return self._send(int(answer.get("status", 200)), answer.get("body"))
        self._send(404, {"error": "not found"})


def main(argv):
    signal.signal(signal.SIGTERM, on_term)
    if not argv or argv[0] != "serve":
        log("bad-argv", argv=argv)
        return 2
    cfg = config()
    log("start", pid=os.getpid(), pgid=os.getpgid(0), ppid=os.getppid(),
        term="default" if INHERITED_TERM == signal.SIG_DFL else
        "ignored" if INHERITED_TERM == signal.SIG_IGN else "handler")
    if cfg.get("fork"):
        pid = os.fork()
        if pid == 0:
            time.sleep(300)
            os._exit(0)
        log("child", pid=pid)
    delay = float(cfg.get("delay") or 0)
    if delay:
        time.sleep(delay)
    host, _, port = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434").rpartition(":")
    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.daemon_threads = True
    log("listening", pid=os.getpid(), port=int(port))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
