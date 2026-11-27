"""Supervisor for one `memsync doctor` host leg (plan logs/2026-11-11_DOCTOR_PLAN.md, step 6). Standard library only.

argv: <host> <executable> <timeout seconds> <state dir> <question>

Doctor starts this as the leader of a new session, with the probe lock on an inherited descriptor and a pipe on stdin
whose write end only doctor holds. It owns the host's temporary directory, ends its whole process group before it
deletes that directory, and only then writes one JSON object to stdout. Every signal it sends goes to its own live
group, whose id cannot be reused while it runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ANSWER_LIMIT = 65536
TEARDOWN_SECONDS = 5.0
POLL_SECONDS = 0.1


def dir_prefix(state: str) -> str:
    return f"memsync-doctor-{hashlib.sha256(os.path.realpath(state).encode()).hexdigest()[:8]}-"


def host_argv(host: str, exe: str, workdir: str) -> list[str]:
    if host == "claude":
        return [exe, "-p", "--no-session-persistence", "--tools", "Bash", "Skill",
                "--allowedTools", "Skill", "Bash(memu-claude-code retrieve:*)"]
    return [exe, "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "-C", workdir,
            "-o", os.path.join(workdir, "answer.txt"), "-"]


def others_in_group() -> bool:
    """Whether a live (non-zombie) process other than this one is in this process group. Detection only."""
    group = os.getpgrp()
    ps = subprocess.Popen(["ps", "-axo", "pid=,pgid=,stat="], stdout=subprocess.PIPE, text=True)
    listing = ps.communicate()[0]
    # ps runs in this group too, so it and this process are not members to wait for.
    ignored = {str(os.getpid()), str(ps.pid)}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] == str(group) and fields[0] not in ignored and not fields[2].startswith("Z"):
            return True
    return False


class Leg:
    def __init__(self, host: str, exe: str, timeout: float, state: str, question: str):
        self.host, self.exe, self.timeout, self.question = host, exe, timeout, question
        self.prefix = dir_prefix(state)
        self.workdir: str | None = None
        self.proc: subprocess.Popen | None = None
        self.stdout = bytearray()
        self.terminated = False

    def on_sigterm(self, signum, frame) -> None:
        self.terminated = True

    def drain(self, timeout: float) -> bool:
        """Read whatever the host wrote within timeout; False at EOF. Keeps the first ANSWER_LIMIT bytes."""
        assert self.proc is not None and self.proc.stdout is not None
        if self.proc.stdout.closed:
            return False
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            if not selector.select(timeout):
                return True
        data = os.read(self.proc.stdout.fileno(), 65536)
        if not data:
            self.proc.stdout.close()
            return False
        if len(self.stdout) < ANSWER_LIMIT:
            self.stdout += data[:ANSWER_LIMIT - len(self.stdout)]
        return True

    def drain_available(self) -> None:
        """Read until EOF or until nothing more is waiting in the pipe."""
        assert self.proc is not None and self.proc.stdout is not None
        while not self.proc.stdout.closed:
            with selectors.DefaultSelector() as selector:
                selector.register(self.proc.stdout, selectors.EVENT_READ)
                if not selector.select(0):
                    return
            self.drain(0)

    def start(self) -> None:
        self.workdir = tempfile.mkdtemp(prefix=self.prefix)
        question = os.path.join(self.workdir, "question.txt")
        fd = os.open(question, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(self.question)
        with open(question, "rb") as stdin:
            self.proc = subprocess.Popen(host_argv(self.host, self.exe, self.workdir), cwd=self.workdir, stdin=stdin,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True)

    def wait(self) -> str:
        """Until the host exits, the timeout passes, doctor goes away (EOF on stdin) or doctor sends SIGTERM."""
        assert self.proc is not None
        deadline = time.monotonic() + self.timeout
        with selectors.DefaultSelector() as doctor:
            doctor.register(sys.stdin, selectors.EVENT_READ)
            while True:
                if self.terminated:
                    return "abandoned"
                if doctor.select(0) and not os.read(sys.stdin.fileno(), 1):
                    return "abandoned"
                # The host's exit decides, not EOF: a descendant can keep the stdout pipe open.
                if not self.drain(POLL_SECONDS):
                    time.sleep(POLL_SECONDS)
                if self.proc.poll() is not None:
                    self.drain_available()
                    return "exited"
                if time.monotonic() >= deadline:
                    return "timeout"

    def teardown(self) -> bool:
        """End every other member of this group; True when some outlived TEARDOWN_SECONDS of SIGTERM."""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.killpg(os.getpgrp(), signal.SIGTERM)
        deadline = time.monotonic() + TEARDOWN_SECONDS
        while True:
            if self.proc is not None:
                if self.proc.stdout is not None:
                    self.drain_available()
                self.proc.poll()
            if not others_in_group():
                return False
            if time.monotonic() >= deadline:
                return True
            time.sleep(POLL_SECONDS)

    def answer(self) -> str:
        if self.host == "claude":
            data = bytes(self.stdout)
        else:
            try:
                with open(os.path.join(self.workdir or "", "answer.txt"), "rb") as handle:
                    data = handle.read(ANSWER_LIMIT)
            except OSError:
                data = b""
        return data.decode("utf-8", errors="replace")

    def remove_workdir(self) -> None:
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)


def main(argv: list[str]) -> int:
    host, exe, timeout, state, question = argv[1:6]
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    leg = Leg(host, exe, float(timeout), state, question)
    signal.signal(signal.SIGTERM, leg.on_sigterm)
    lingering = False
    try:
        leg.start()
        outcome = leg.wait()
        lingering = leg.teardown()
        answer = leg.answer()
    except BaseException:
        lingering = leg.teardown()
        leg.remove_workdir()
        if lingering:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        raise
    leg.remove_workdir()
    code = leg.proc.returncode if leg.proc is not None else None
    message = json.dumps({"outcome": outcome, "code": code, "lingering": lingering, "answer": answer})
    try:
        sys.stdout.write(message)
        sys.stdout.flush()
        sys.stdout.close()
    except OSError:
        pass
    if lingering:
        os.killpg(os.getpgrp(), signal.SIGKILL)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
