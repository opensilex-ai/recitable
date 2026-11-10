"""Forward embedding requests to Ollama after a delay, so a retrieval sits with its database open.

Usage: python3 slow_embed_proxy.py <port-file> <delay-seconds> [upstream, default http://localhost:11434]
"""

import socketserver
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler

PORT_FILE, DELAY = sys.argv[1], float(sys.argv[2])
UPSTREAM = sys.argv[3] if len(sys.argv) > 3 else "http://localhost:11434"


class Slow(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        time.sleep(DELAY)
        request = urllib.request.Request(UPSTREAM + self.path, data=body, method="POST",
                                         headers={"Content-Type": self.headers.get("Content-Type", "application/json")})
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = response.read()
            self.send_response(response.status)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True


with Server(("127.0.0.1", 0), Slow) as server:
    with open(PORT_FILE, "w") as handle:
        handle.write(str(server.server_address[1]))
    server.serve_forever()
