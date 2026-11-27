"""Fixtures for tests/test_doctor.py: a throwaway CLI repo, generated fake claude/codex hosts, a per-test TMPDIR.

The fake hosts are scripts placed first on a restricted PATH. Each one logs its argv, stdin and process events to
DOCTOR_TEST_LOG, retrieves through the fake `memu-codex` next to MEMSYNC_MEMU, and emits a scripted answer described
by DOCTOR_TEST_SPEC_CLAUDE or DOCTOR_TEST_SPEC_CODEX. Everything a host does is something the doctor contract allows
it to do (read the question on stdin, run memU's retrieval, print or write an answer, sleep, ignore SIGTERM), so the
tests can drive the contract's cases without any implementation of doctor.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import fake_embed
from clirepo import CliRepo, doc

PREFIX = "silex-probe-doctor-"
CODE_ENTRY = """\
[[hooks.UserPromptSubmit]]
  [[hooks.UserPromptSubmit.hooks]]
  type = "command"
  command = "/usr/bin/true silex-memory-hook=1"
  timeout = 10
"""

# A `memu-codex retrieve --query-stdin` that answers from the index's own rows. The repo's fake ranks by cosine over
# hash-derived vectors, so which records come back is random; doctor's contract only needs the record's tagged
# description to come back, so this one returns every record (or none), deterministically.
MEMU_CODEX = r'''#!__PYTHON__
import json, os, sqlite3, sys
from pathlib import Path

sys.stdin.read()


def setting(name):
    value = os.environ.get(name)
    if value:
        return value
    config = Path(os.path.expanduser(os.environ.get("MEMU_CONFIG_ENV", "~/.memu/config.env")))
    if config.is_file():
        for line in config.read_text().splitlines():
            key, sep, val = line.partition("=")
            if sep and key.strip() == name:
                return val.strip()
    return ""


hits = []
if os.environ.get("FAKE_MEMU_CODEX_HITS", "1") == "1":
    conn = sqlite3.connect(f"file:{setting('MEMU_DB')}?mode=ro", uri=True)
    base = Path(os.path.expanduser("~/.memu"))
    rows = conn.execute("SELECT id, track, name, description, content FROM memu_recall_files ORDER BY track, name").fetchall()
    for file_id, track, name, description, content in rows:
        texts = [row[0] for row in conn.execute("SELECT text FROM memu_recall_file_segments WHERE recall_file_id = ?", (file_id,))]
        mirror = base / ("skill" if track == "skill" else "memory") / f"{name}.md"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.write_text(f"---\nname: {name}\ndescription: {description}\n---\n{content}\n", encoding="utf-8")
        for text in texts:
            hits.append({"text": text, "track": track, "score": 1.0, "description": description, "path": str(mirror)})
print(json.dumps({"hits": hits, "resources": []}, ensure_ascii=False))
'''

HOST_SCRIPT = r'''
import json, os, re, signal, subprocess, sys, time
from pathlib import Path

HOST = "__HOST__"
spec = json.loads(os.environ.get("DOCTOR_TEST_SPEC_" + HOST.upper()) or "{}")
log_path = Path(os.environ["DOCTOR_TEST_LOG"])


def log(event, **extra):
    line = {"host": HOST, "event": event, "pid": os.getpid(), "ppid": os.getppid(), "argv": sys.argv[1:], "at": time.time()}
    line.update(extra)
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")


question = sys.stdin.read()
log("start", stdin=question)

if spec.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

if spec.get("trap_term"):
    def on_term(signum, _frame):
        log("end", signal=signum)
        os._exit(143)
    signal.signal(signal.SIGTERM, on_term)


def spawn_grandchild(kind):
    body = "import signal, time\n"
    if kind == "ignore-term":
        body += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    body += "time.sleep(60)\n"
    child = subprocess.Popen([sys.executable, "-c", body])
    log("grandchild", child=child.pid)


if spec.get("grandchild"):
    spawn_grandchild(spec["grandchild"])

if spec.get("remember"):
    proc = subprocess.run(
        [sys.executable, "-m", "memsync", "remember", "memory/during-doctor",
         "--description", "Written while a doctor host runs", "--source", "doctor test"],
        input="During the doctor run.\n", capture_output=True, text=True,
        cwd=os.environ["DOCTOR_TEST_REPO"], env={**os.environ, "PYTHONPATH": os.environ["DOCTOR_TEST_REPO"]})
    log("remember", code=proc.returncode, stderr=proc.stderr[-500:])

if spec.get("wait_for"):
    deadline = time.time() + 30
    while not Path(spec["wait_for"]).exists() and time.time() < deadline:
        time.sleep(0.05)

word = ""
tag = ""
if spec.get("retrieve", True):
    try:
        proc = subprocess.run([os.environ["DOCTOR_TEST_MEMU_CODEX"], "retrieve", "--query-stdin"],
                              input=question, capture_output=True, text=True, timeout=60)
        hits = json.loads(proc.stdout)["hits"]
        nonce = re.search(r"run ([0-9a-f]{6})", question).group(1)
        key = "memory/silex-probe-doctor-" + nonce
        for hit in hits:
            description = hit.get("description") or ""
            text = hit.get("text") or ""
            if key not in description:
                continue
            found = re.search(r"is ([0-9a-f]{8})", text)
            word = found.group(1) if found else ""
            tag = description if "silex-memory" in description else key + " @ uncommitted"
            break
        log("retrieved", word=word, tag=tag, hits=len(hits))
    except Exception as error:
        log("retrieve-failed", error=str(error))

parts = []
for part in spec.get("emit", ["word", "tag"]):
    if part == "word" and word:
        parts.append(word)
    elif part == "tag" and tag:
        parts.append(tag)
    elif part == "marker":
        parts.append(os.environ["DOCTOR_TEST_MARKER"])
answer = "\n".join(parts) + "\n"
if spec.get("big"):
    answer += "x" * int(spec["big"]) + "\n"

if spec.get("output") == "file":
    target = None
    for index, item in enumerate(sys.argv[1:]):
        if item in ("-o", "--output-last-message"):
            target = sys.argv[index + 2]
    Path(target).write_text(answer, encoding="utf-8")
    log("answer", path=target)
else:
    sys.stdout.write(answer)
    sys.stdout.flush()
    log("answer")

if spec.get("after") == "sleep":
    time.sleep(float(spec.get("after_seconds", 60)))
sys.exit(int(spec.get("exit", 0)))
'''


def line_with(text: str, prefix: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(prefix)]


class DoctorRepo:
    """A CliRepo plus everything a doctor run needs: fake hosts, a Codex home, a TMPDIR of its own, a restricted PATH."""

    def __init__(self, test, records: dict[str, str] | None = None):
        self.test = test
        self.r = CliRepo(records)
        test.addCleanup(self.r.close)
        self.base, self.repo, self.home, self.state = self.r.base, self.r.repo, self.r.home, self.r.state
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir()
        self.tmpdir = self.base / "tmp"
        self.tmpdir.mkdir(mode=0o700)
        self.tmpdir.chmod(0o700)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.hosts_log = self.base / "hosts.log"
        self.marker = "ANSWERMARK-" + os.urandom(4).hex()
        self.env = {
            **self.r.env,
            "TMPDIR": str(self.tmpdir),
            "CODEX_HOME": str(self.codex_home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "DOCTOR_TEST_LOG": str(self.hosts_log),
            "DOCTOR_TEST_MARKER": self.marker,
            "DOCTOR_TEST_REPO": str(self.repo),
        }
        memu = self.fake_memu("memu")
        self.env["MEMSYNC_MEMU"] = str(memu)
        self.env["DOCTOR_TEST_MEMU_CODEX"] = str(memu.parent / "memu-codex")
        self.install_host("claude")
        self.install_host("codex")

    # -- hosts ---------------------------------------------------------------------------------------------------

    def install_host(self, name: str) -> Path:
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + HOST_SCRIPT.replace("__HOST__", name), encoding="utf-8")
        path.chmod(0o755)
        return path

    def remove_host(self, name: str) -> None:
        (self.bin / name).unlink(missing_ok=True)

    def install_codex(self) -> None:
        """The entry `memsync.codex.is_ours` accepts: a command that ends with the marker."""
        (self.codex_home / "config.toml").write_text(CODE_ENTRY, encoding="utf-8")

    def spec(self, claude: dict | None = None, codex: dict | None = None) -> None:
        for host, value in (("claude", claude), ("codex", codex)):
            if value is not None:
                self.env[f"DOCTOR_TEST_SPEC_{host.upper()}"] = json.dumps(value)

    # -- running doctor ------------------------------------------------------------------------------------------

    def doctor(self, *args: str, timeout: int = 180) -> subprocess.CompletedProcess:
        return self.r.memsync("doctor", *args, env=self.env, timeout=timeout)

    def popen(self, *args: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-m", "memsync", "doctor", *args],
            cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.test.addCleanup(self.kill, proc)
        return proc

    def kill(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                pass

    # -- observing hosts and state -------------------------------------------------------------------------------

    def events(self) -> list[dict]:
        if not self.hosts_log.exists():
            return []
        return [json.loads(line) for line in self.hosts_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def host_events(self, host: str, event: str) -> list[dict]:
        return [item for item in self.events() if item.get("host") == host and item.get("event") == event]

    def wait_for(self, host: str, event: str, proc: subprocess.Popen | None = None, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.host_events(host, event)
            if found:
                return found[0]
            if proc is not None and proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"doctor exited {proc.returncode} before the {host} host logged {event}:\n{out}\n{err}")
            time.sleep(0.05)
        raise AssertionError(f"the {host} host never logged {event} within {timeout} s; events: {self.events()}")

    def wait_until(self, predicate, timeout: float = 20, message: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.test.fail(f"{message} was still false after {timeout} s")

    def state_id(self) -> str:
        return hashlib.sha256(os.path.realpath(self.state).encode()).hexdigest()[:8]

    def lock_free(self) -> bool:
        """Whether the probe lock can be taken right now (used to wait for a supervisor's teardown to finish)."""
        import fcntl

        handle = open(self.state / "probe.lock", "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            handle.close()

    def manifest_keys(self) -> list[str]:
        return [f"{track}/{name}" for track, name in self.r.manifest()["records"]]

    def canary_files(self) -> list[Path]:
        return sorted((self.repo / "memory").glob(PREFIX + "*.md"))

    def canary_keys(self) -> list[str]:
        return [f"memory/{path.stem}" for path in self.canary_files()]

    def mirror_canaries(self) -> list[Path]:
        return sorted((self.home / ".memu" / "memory").glob(PREFIX + "*.md"))

    def temp_dirs(self) -> list[Path]:
        return sorted(self.tmpdir.glob(f"memsync-doctor-{self.state_id()}-*"))

    def marker_files(self) -> list[Path]:
        """Every file under this test's TMPDIR and HOME whose bytes hold the answer marker."""
        hits = []
        for root in (self.tmpdir, self.home):
            for path in root.rglob("*"):
                if not path.is_file() or path.is_symlink():
                    continue
                try:
                    if path.stat().st_size > 4_000_000:
                        continue
                    if self.marker.encode() in path.read_bytes():
                        hits.append(path)
                except OSError:
                    continue
        return hits

    # -- expectations shared by the passing cases ----------------------------------------------------------------

    def assert_clean(self) -> None:
        """Case 9: no canary anywhere, no directory of this state, nothing committed, index matches the tree."""
        self.test.assertEqual(self.canary_keys(), [])
        self.test.assertEqual([key for key in self.manifest_keys() if key.split("/")[-1].startswith(PREFIX)], [])
        self.test.assertEqual([path.name for path in self.mirror_canaries()], [])
        self.test.assertEqual([path.name for path in self.temp_dirs()], [])
        history = self.r.git("log", "--all", "--name-only", "--pretty=format:").stdout
        self.test.assertNotIn(PREFIX, history)
        changed = self.r.git("status", "--porcelain", "--", "memory", "skill").stdout.strip()
        self.test.assertEqual(changed, "")
        from memsync import records

        self.test.assertEqual(self.r.manifest()["digest"], records.digest(records.scan(self.repo)))

    # -- other fixtures ------------------------------------------------------------------------------------------

    def no_hit_memu(self) -> Path:
        """A memU whose `memu-codex` returns no hits, with a working `memu` beside it (case 15)."""
        return self.fake_memu("memu-nohits", hits=False)

    def fake_memu(self, name: str, hits: bool = True) -> Path:
        """A copy of the fixture memU venv whose `memu-codex` returns every record (or none), deterministically."""
        root = self.base / name
        if not root.exists():
            shutil.copytree(self.repo / "tests" / "fake_memu", root)
            for binary in ("memu", "memu-claude-code"):
                text = (root / "bin" / binary).read_text(encoding="utf-8").split("\n", 1)[1]
                (root / "bin" / binary).write_text(f"#!{sys.executable}\n{text}", encoding="utf-8")
        codex = root / "bin" / "memu-codex"
        codex.write_text(f"#!{sys.executable}\n" + MEMU_CODEX.split("\n", 1)[1], encoding="utf-8")
        codex.chmod(0o755)
        self.env["FAKE_MEMU_CODEX_HITS"] = "1" if hits else "0"
        return root / "bin" / "memu"

    def restart_endpoint(self) -> None:
        """Serve the embedding endpoint again after CliRepo.stop_endpoint, and point config.env at it."""
        self.r.server = fake_embed.serve(self.r.control)
        self.r.config_env.write_text(
            fake_embed.config_env_text(fake_embed.base_url(self.r.control), db=str(self.state / "current" / "memu.sqlite3"))
        )

    def sleeper(self) -> subprocess.Popen:
        """An unrelated process in its own session, which no doctor cleanup may touch."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
        self.test.addCleanup(proc.kill)
        return proc

    def leftover_record(self, name: str = "silex-probe-doctor-aaaaaa") -> Path:
        path = self.repo / "memory" / f"{name}.md"
        path.write_text(doc("Leftover from a killed doctor", "doctor test", "Left behind."), encoding="utf-8")
        (self.home / ".memu" / "memory").mkdir(parents=True, exist_ok=True)
        (self.home / ".memu" / "memory" / f"{name}.md").write_text("mirror\n", encoding="utf-8")
        return path


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
