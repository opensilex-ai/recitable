#!/usr/bin/env python3
"""Guard around the private model server: argv[1:] is the server command (plan: The private model server, step 2).

The guard ignores SIGTERM for itself, starts the server with SIGTERM reset to the default disposition, and waits on
end of file on stdin (any death of the capture process) or the server's exit. On either it sends SIGTERM to its own
process group, waits up to 10 s for the server, and ends with SIGKILL to the group, which also ends the guard. So a
server cannot outlive the run that started it unless the guard alone is killed from outside, which the token in
daemon.json covers once the server listens.

Standard library only. The guard leads the group (the capture process starts it with start_new_session=True).
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time

STOP_WAIT = 10.0


def _reset_term() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _killpg(sig: int) -> None:
    try:
        os.killpg(os.getpid(), sig)
    except OSError:
        pass


def main(argv: list[str]) -> int:
    if os.getpgid(0) != os.getpid():
        # Every stop signals this process's group; started any other way that group would be the caller's.
        print("capture_server_guard: must lead its own process group", file=sys.stderr)
        return 2
    if not argv:
        return 2
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(argv, preexec_fn=_reset_term)
    stdin = sys.stdin.fileno()
    while child.poll() is None:
        try:
            ready, _, _ = select.select([stdin], [], [], 0.2)
        except InterruptedError:
            continue
        if not ready:
            continue
        try:
            data = os.read(stdin, 65536)
        except OSError:
            data = b""
        if not data:
            break
    _killpg(signal.SIGTERM)
    deadline = time.monotonic() + STOP_WAIT
    while time.monotonic() < deadline:
        if child.poll() is not None:
            break
        time.sleep(0.05)
    _killpg(signal.SIGKILL)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
