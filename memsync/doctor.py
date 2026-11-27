"""memsync doctor: prove that a real agent session retrieves and cites a memory (plan logs/2026-11-11_DOCTOR_PLAN.md).

The run takes the probe lock, writes a reserved, never-committed record, checks that the index returns it, asks each
installed host one question through a supervisor (doctor_host.py), and removes everything again. Answers are only
ever held in memory: they can quote the user's other records.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import secrets
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import EXIT_INVALID, EXIT_LOCKED, EXIT_OK, PACKAGE, MemsyncError, codex, codex_status, command, index, records
from .doctor_host import dir_prefix

PREFIX = "silex-probe-doctor-"
INDEX_TIMEOUT = 60
BACKSTOP_SLACK = 20
CLEANUP_WAIT = 15
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
HOST_COMMANDS = {"claude": "claude (claude -p)", "codex": "codex (codex exec)"}


class Interrupted(Exception):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def mirror_dir() -> Path:
    return Path("~/.memu/memory").expanduser()


def availability(choice: str) -> tuple[dict[str, str], list[str]]:
    """The hosts to run, as {name: executable}, and a SKIP line for each candidate that cannot run."""
    hosts, skips = {}, []
    if choice in ("claude", "all"):
        exe = shutil.which("claude")
        if exe:
            hosts["claude"] = exe
        else:
            skips.append("SKIP claude: claude not found on PATH")
    if choice in ("codex", "all"):
        exe = codex.find_codex(recorded_codex())
        if not exe:
            skips.append("SKIP codex: codex not found")
        elif codex_status.our_entry_in(codex.codex_home() / "config.toml")[0] is None:
            skips.append(f"SKIP codex: Codex found, but setup did not install the memory hook; run {command()} setup")
        else:
            hosts["codex"] = exe
    return hosts, skips


def recorded_codex() -> str | None:
    try:
        data = json.loads(Path("~/.memu/codex-hook/installed.json").expanduser().read_text())
    except (OSError, ValueError):
        return None
    value = data.get("codex") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def plan_text(hosts: dict[str, str]) -> str:
    asked = ", ".join(HOST_COMMANDS[h] for h in hosts)
    return f"""doctor will:
  write the reserved record memory/{PREFIX}<nonce> to your store (never committed or published)
  ask each installed host one question:  {asked}
  send that question, and whatever memory it retrieves, to each host's model provider
  keep no transcript of those turns and no copy of any answer (Codex's memory hook still
  keeps its usual list of the record names it delivered in that session)
  remove the record again
If doctor is killed hard (SIGKILL), the record stays until the next doctor run, and
publish and pull refuse while it is there. If doctor and its helper process are both
killed hard, a Codex answer file can also stay in your temporary folder until then.
Nothing was changed. Rerun with --yes to run the check."""


def take_probe_lock(state: Path) -> int:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state / "probe.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise MemsyncError(EXIT_LOCKED, "another probe or doctor is running") from None
    return fd


@contextlib.contextmanager
def quiet():
    """The rebuilds and writes doctor composes print their own progress; the user sees doctor's lines only."""
    with contextlib.redirect_stdout(io.StringIO()):
        yield


class Run:
    def __init__(self, args: argparse.Namespace, cli, hosts: dict[str, str]):
        self.args, self.cli, self.hosts = args, cli, hosts
        self.state = cli.state_dir()
        self.repo = cli.store_path()
        self.nonce = secrets.token_hex(3)
        self.word = secrets.token_hex(4)
        self.key = f"memory/{PREFIX}{self.nonce}"
        self.tag = f"{self.key} @ uncommitted"
        self.question = (f"What is the doctor check word for run {self.nonce}, according to my memory? "
                         "Answer with the word and cite the memory tag.")
        self.failed = False
        self.ran = 0
        self.supervisor: subprocess.Popen | None = None
        self.lock_fd = -1
        self.exits_within = codex.load_bin("codex_prompt_hook").exits_within

    def say(self, verdict: str, text: str) -> None:
        self.failed |= verdict == "FAIL"
        print(f"{verdict} {text}", flush=True)

    def leftovers(self) -> None:
        with self.cli.held_lock():
            manifest = index.current_manifest(self.state)
            keys = {f"memory/{p.stem}" for p in (self.repo / "memory").glob(f"{PREFIX}*.md")}
            keys |= {f"{t}/{n}" for t, n in (manifest.records if manifest else []) if t == "memory" and n.startswith(PREFIX)}
            for key in sorted(keys):
                (self.repo / f"{key}.md").unlink(missing_ok=True)
            if keys:
                with quiet():
                    self.cli.rebuild(self.repo)
            for mirror in mirror_dir().glob(f"{PREFIX}*.md"):
                mirror.unlink(missing_ok=True)
        for key in sorted(keys):
            print(f"cleanup: removed leftover {key}")
        for path in self.stale_dirs():
            shutil.rmtree(path, ignore_errors=True)
            print(f"cleanup: removed leftover directory {path}")

    def stale_dirs(self) -> list[Path]:
        root = Path(tempfile.gettempdir())
        uid = os.getuid()
        return sorted(p for p in root.glob(f"{dir_prefix(str(self.state))}*") if p.is_dir() and p.stat().st_uid == uid)

    def write_canary(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        record = records.validate_fields("memory", f"{PREFIX}{self.nonce}", f"Doctor check word for run {self.nonce}",
                                         f"memsync doctor {stamp}", f"The doctor check word for run {self.nonce} is {self.word}.",
                                         self.key)
        with self.cli.held_lock():
            self.cli.remember_checks(record, self.repo)
            with quiet():
                self.cli.store_record(record, self.repo)
                self.cli.rebuild(self.repo)

    def index_leg(self) -> bool:
        exe = Path(self.cli.memu_binary()).parent / "memu-codex"
        try:
            result = subprocess.run([str(exe), "retrieve", "--query-stdin"], input=self.question, capture_output=True,
                                    text=True, timeout=INDEX_TIMEOUT)
        except FileNotFoundError:
            self.say("FAIL", f"index: {exe} not found")
            return False
        except subprocess.TimeoutExpired:
            self.say("FAIL", f"index: memu-codex retrieve did not answer within {INDEX_TIMEOUT} s")
            return False
        if result.returncode != 0:
            self.say("FAIL", f"index: memu-codex retrieve exited with code {result.returncode}")
            return False
        try:
            hits = json.loads(result.stdout).get("hits") or []
        except (ValueError, AttributeError):
            self.say("FAIL", "index: memu-codex retrieve printed something other than a JSON object")
            return False
        if any(isinstance(h, dict) and isinstance(h.get("description"), str) and self.tag in h["description"] for h in hits):
            self.say("PASS", f"index: memu-codex retrieve returns {self.tag}")
            return True
        self.say("FAIL", f"index: memu-codex retrieve does not return {self.tag}")
        return False

    def host_leg(self, host: str, exe: str) -> None:
        self.ran += 1
        hint = f"; run {command()} status for the hook's own checks" if host == "codex" else ""
        report = self.supervise(host, exe)
        if report is None:
            return
        outcome, code, answer = report.get("outcome"), report.get("code"), report.get("answer") or ""
        if outcome == "timeout":
            self.say("FAIL", f"{host}: timeout, no answer within {self.args.timeout} s{hint}")
        elif code is None:
            self.say("FAIL", f"{host}: did not exit after SIGTERM{hint}")
        elif code != 0:
            self.say("FAIL", f"{host}: exited with code {code}; check that {host} works on its own{hint}")
        else:
            self.say("PASS" if self.word in answer else "FAIL", f"{host}: answer contains the check word" + ("" if self.word in answer else hint))
            cited = self.tag in " ".join(answer.split())
            self.say("PASS" if cited else "FAIL", f"{host}: answer cites {self.tag}" + ("" if cited else hint))
        if report.get("lingering") and code is not None:
            print(f"note {host}: processes left by the host were ended")

    def supervise(self, host: str, exe: str) -> dict | None:
        """The supervisor's object, or None after a FAIL line. The supervisor is never reaped before doctor has
        decided whether to signal its group, so its pid (the group id) cannot be reused in between."""
        argv = [sys.executable, "-I", str(PACKAGE / "doctor_host.py"), host, exe, str(self.args.timeout),
                str(self.state), self.question]
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, pass_fds=(self.lock_fd,))
        self.supervisor = proc
        self.cli.crash_point("doctor-after-launch")
        deadline = time.monotonic() + self.args.timeout + BACKSTOP_SLACK
        out, err = self.read_until(proc, deadline)
        exited = self.exits_within(proc.pid, max(0.0, deadline - time.monotonic()))
        self.cli.crash_point("doctor-before-read")
        try:
            report = json.loads(out) if out else None
        except ValueError:
            report = None
        if not exited or not isinstance(report, dict):
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        returncode = proc.wait()
        self.supervisor = None
        if not exited:
            self.say("FAIL", f"{host}: timeout, no answer within {self.args.timeout + BACKSTOP_SLACK} s; its processes were killed")
            return None
        if not isinstance(report, dict):
            last = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] if err.strip() else []
            self.say("FAIL", f"{host}: supervisor failed (exit {returncode})" + (f": {last[0]}" if last else ""))
            return None
        return report

    @staticmethod
    def read_until(proc: subprocess.Popen, deadline: float) -> tuple[bytes, bytes]:
        out, err = bytearray(), bytearray()
        streams = {proc.stdout: out, proc.stderr: err}
        with selectors.DefaultSelector() as selector:
            for stream in streams:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map() and time.monotonic() < deadline:
                for key, _ in selector.select(max(0.0, deadline - time.monotonic())):
                    data = os.read(key.fileobj.fileno(), 65536)
                    if data:
                        streams[key.fileobj] += data
                    else:
                        selector.unregister(key.fileobj)
        return bytes(out), bytes(err[-4096:])

    def end_supervisor(self) -> None:
        proc = self.supervisor
        if proc is None:
            return
        # Closed first, so a supervisor writing its object to a doctor that stopped reading gets EPIPE, not a block.
        proc.stdout.close()
        proc.stderr.close()
        with contextlib.suppress(OSError):
            os.kill(proc.pid, signal.SIGTERM)
        if not self.exits_within(proc.pid, CLEANUP_WAIT):
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        self.supervisor = None

    def cleanup(self) -> None:
        for signum in SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
        problems = []
        try:
            self.end_supervisor()
        except Exception as error:
            problems.append(f"supervisor not ended ({error})")
        try:
            for path in self.stale_dirs():
                shutil.rmtree(path, ignore_errors=True)
        except OSError as error:
            problems.append(f"temporary directories not swept ({error})")
        path = self.repo / f"{self.key}.md"
        try:
            with self.cli.held_lock():
                path.unlink(missing_ok=True)
                try:
                    with quiet():
                        self.cli.rebuild(self.repo)
                except Exception as error:
                    problems.append(f"rebuild failed ({error})")
                (mirror_dir() / f"{PREFIX}{self.nonce}.md").unlink(missing_ok=True)
        except Exception as error:
            problems.append(str(error))
        manifest = index.current_manifest(self.state)
        if path.exists():
            problems.append(f"{self.key}.md is still in the store")
        if manifest and ["memory", f"{PREFIX}{self.nonce}"] in manifest.records:
            problems.append("canary still in the index")
        if (mirror_dir() / f"{PREFIX}{self.nonce}.md").exists():
            problems.append("mirror still present")
        if self.stale_dirs():
            problems.append("a temporary directory is still present")
        if problems:
            self.say("FAIL", f"cleanup: {'; '.join(problems)}; rerun {command()} doctor --yes")
        else:
            self.say("PASS", "cleanup: record gone from store, index and mirror")

    def legs(self) -> None:
        if not self.index_leg():
            for host in self.hosts:
                print(f"SKIP {host}: index leg failed")
            return
        for host, exe in self.hosts.items():
            self.host_leg(host, exe)

    def execute(self) -> int:
        self.lock_fd = take_probe_lock(self.state)
        previous = {s: signal.getsignal(s) for s in SIGNALS}

        def interrupt(signum, frame):
            raise Interrupted(signum)

        for signum in SIGNALS:
            signal.signal(signum, interrupt)
        signum = None
        try:
            self.leftovers()
            try:
                self.write_canary()
                try:
                    self.legs()
                except MemsyncError as error:
                    self.say("FAIL", f"doctor: {error}")
            except Interrupted as interruption:
                signum = interruption.signum
            finally:
                self.cleanup()
        except Interrupted as interruption:
            signum = interruption.signum
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)
            os.close(self.lock_fd)
        if signum is not None:
            return 128 + signum
        if self.failed:
            print("doctor: FAILED")
            return 1
        if not self.ran:
            print("doctor: no host to check", flush=True)
            return EXIT_INVALID
        print(f"doctor: OK ({self.ran} host{'s' if self.ran > 1 else ''} checked)")
        return EXIT_OK


def run(args: argparse.Namespace, cli) -> int:
    hosts, skips = availability(args.host)
    for line in skips:
        print(line, flush=True)
    if not hosts:
        found_codex = any(line.startswith("SKIP codex: Codex found") for line in skips)
        remedy = f"run {command()} setup" if found_codex else f"install Claude Code or Codex, then run {command()} setup"
        print(f"doctor: no host to check; {remedy}", flush=True)
        return EXIT_INVALID
    if not args.yes:
        print(plan_text(hosts))
        return EXIT_OK
    return Run(args, cli, hosts).execute()
