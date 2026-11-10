"""An HTTP(S) proxy that records every request's target host and refuses it.

Usage: python3 recording_proxy.py <log-file> <port-file>
Writes the port it listens on to <port-file>, then one "host:port" line per request to <log-file>.
"""

import socketserver
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

LOG, PORT_FILE = sys.argv[1], sys.argv[2]


class Recorder(BaseHTTPRequestHandler):
    def _record(self, target: str) -> None:
        with open(LOG, "a") as log:
            log.write(target + "\n")
        self.send_error(403, "recorded and refused by probes/recording_proxy.py")

    def do_CONNECT(self):
        self._record(self.path)

    def _plain(self):
        parts = urlsplit(self.path)
        self._record(f"{parts.hostname}:{parts.port or 80}")

    do_GET = do_POST = do_PUT = do_HEAD = _plain

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


with Server(("127.0.0.1", 0), Recorder) as server:
    with open(PORT_FILE, "w") as handle:
        handle.write(str(server.server_address[1]))
    server.serve_forever()
