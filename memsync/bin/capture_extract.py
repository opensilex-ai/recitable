#!/usr/bin/env python3
"""The extraction child: one JSON envelope in, one JSON answer out, under the client sandbox.

stdin: {"url": ..., "body": ..., "timeout": ...}
stdout: {"status": <int>, "body": <parsed or null>} or {"error": "<kind>"}
With SILEX_CAPTURE_PROBE=1 and {"probe_connect": "<ip>:<port>"}: a plain TCP connect, {"probe": "connected"} or
{"probe": "<errno name>"}. The probe exists so tests can show the sandbox, not the URL check, refuses a non-loopback
address (plan: Test-only connect mode).

Standard library only, and `-I` does not put this file's directory on sys.path (plan F13), so the root goes first here.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from memsync.capture import confine  # noqa: E402


def write(value: dict) -> None:
    sys.stdout.write(json.dumps(value))
    sys.stdout.flush()


def probe(address: str) -> None:
    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=10):
            write({"probe": "connected"})
    except (OSError, ValueError) as error:
        name = errno.errorcode.get(getattr(error, "errno", None) or 0)
        write({"probe": name or type(error).__name__})


def main() -> int:
    try:
        envelope = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        write({"error": "envelope"})
        return 0
    if not isinstance(envelope, dict):
        write({"error": "envelope"})
        return 0
    address = envelope.get("probe_connect")
    if isinstance(address, str) and os.environ.get("SILEX_CAPTURE_PROBE") == "1":
        probe(address)
        return 0
    url = envelope.get("url")
    body = envelope.get("body")
    try:
        confine.loopback_url(url)
        timeout = float(envelope.get("timeout") or 170.0)
        status, parsed = confine.post_json(url, body, timeout)
    except ValueError:
        write({"error": "url"})
        return 0
    except confine.TransportError as error:
        write({"error": error.reason})
        return 0
    write({"status": status, "body": parsed})
    return 0


if __name__ == "__main__":
    sys.exit(main())
