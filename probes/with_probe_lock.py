"""Run a command while holding the probe lock, so two probes never clean up each other's records.

Usage: with_probe_lock.py <command> [args...]
Blocks until <home>/.memu/silex/probe.lock (MEMSYNC_STATE/probe.lock when set) is free, runs the command with the
lock held for its whole life (the command inherits the locked descriptor, so killing this wrapper does not free
the lock), and exits with its status. macOS has no flock(1), hence this helper.
Ctrl-C reaches the command too, and the wrapper waits for its cleanup. A second Ctrl-C within 5 s sends the
command SIGTERM, then SIGKILL 5 s later, and exits 130.
"""

import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

SECOND_INTERRUPT_WINDOW = 5
KILL_AFTER = 5


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    state = Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "probe.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        command = subprocess.Popen(argv, pass_fds=(handle.fileno(),))
        interrupted = None
        while True:
            # Not subprocess.call: it kills the command 0.25 s after the first Ctrl-C, before its cleanup trap ends.
            try:
                return command.wait()
            except KeyboardInterrupt:
                if interrupted is not None and time.monotonic() - interrupted <= SECOND_INTERRUPT_WINDOW:
                    break
                interrupted = time.monotonic()
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        command.terminate()
        try:
            command.wait(timeout=KILL_AFTER)
        except subprocess.TimeoutExpired:
            command.kill()
            command.wait()
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
