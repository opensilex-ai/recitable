"""What the installer and `status` share about Codex: where it is, how to talk to its app-server, and how to
recognise our hook entry and the skills it offers."""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import PACKAGE

HOOK_SOURCE = PACKAGE / "bin" / "codex_prompt_hook.py"
MARKER = "silex-memory-hook=1"
# An entry installed before the rename is still ours, so setup replaces it in place and uninstall removes it.
LEGACY_MARKER = "orca-memory-hook=1"
REQUEST_DEADLINE = 10.0
CLOSE_GRACE = 2.0
CODEX_FALLBACKS = ("/opt/homebrew/bin/codex", "/usr/local/bin/codex", "~/.local/bin/codex")
MEMU_RESIDUE = ("memu-codex prompt-hook", "memu-codex memorize-hook")
MEMU_BLOCK_BEGIN = "<!-- memu:begin"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


def load_bin(name: str):
    """A script under memsync/bin/ as a module; memsync/bin/ is not a package because setup runs its files directly."""
    return load_module(name, PACKAGE / "bin" / f"{name}.py")


def hook_module():
    """The tool's memsync/bin/codex_prompt_hook.py: the one copy of the warning table and the structure checks."""
    return load_bin("codex_prompt_hook")


def context_limit(prompt_budget: int, allowance: int) -> int:
    """Codex counts additionalContext in 4-byte units of its UTF-8 (C29), so the plan's byte formula 4×B + 2048 is B + 512 units."""
    return prompt_budget + allowance + 512


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()


def find_codex(recorded: str | None = None) -> str | None:
    if recorded and os.access(recorded, os.X_OK):
        return recorded
    found = shutil.which("codex")
    if found:
        return found
    for candidate in CODEX_FALLBACKS:
        path = os.path.expanduser(candidate)
        if os.access(path, os.X_OK):
            return path
    return None


class AppServerError(Exception):
    def __init__(self, method: str, error: object):
        super().__init__(f"{method}: {error}")
        self.method = method
        self.error = error if isinstance(error, dict) else {"message": str(error)}

    @property
    def conflict(self) -> bool:
        data = self.error.get("data")
        return isinstance(data, dict) and data.get("config_write_error_code") == "configVersionConflict"


class AppServer:
    """`codex app-server --stdio` on one CODEX_HOME; every request has a deadline and a timeout is a named failure."""

    def __init__(self, codex: str, codex_home: Path, home: Path, deadline: float = REQUEST_DEADLINE):
        self.deadline = deadline
        env = {**os.environ, "CODEX_HOME": str(codex_home), "HOME": str(home)}
        self.process = subprocess.Popen(
            [codex, "app-server", "--stdio"],
            cwd=home,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        os.set_blocking(self.process.stdin.fileno(), False)
        self.lines: queue.Queue[bytes | None] = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.request("initialize", {"clientInfo": {"name": "silex-memory", "version": "1"}, "capabilities": {"experimentalApi": True}})
            self._send({"method": "initialized", "params": {}}, time.monotonic() + self.deadline)
        except BaseException:
            self.close()
            raise

    def _read(self) -> None:
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _send(self, message: dict, deadline: float) -> None:
        """Write to the non-blocking descriptor directly, never through stdin's buffer, so a server that stops reading
        costs at most the deadline and close() has nothing to flush."""
        method = message.get("method", "?")
        data = (json.dumps(message) + "\n").encode("utf-8")
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppServerError(method, f"no answer within {self.deadline:g} s (the request was not fully read)")
            try:
                select.select([], [self.process.stdin], [], remaining)
                data = data[os.write(self.process.stdin.fileno(), data) :]
            except BlockingIOError:
                continue
            except (OSError, ValueError) as error:
                raise AppServerError(method, f"app-server stdin closed: {error}") from None

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        request_id = self.next_id
        deadline = time.monotonic() + self.deadline
        self._send({"id": request_id, "method": method, "params": params or {}}, deadline)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppServerError(method, f"no answer within {self.deadline:g} s")
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                raise AppServerError(method, f"no answer within {self.deadline:g} s") from None
            if line is None:
                raise AppServerError(method, "app-server exited")
            try:
                response = json.loads(line)
            except ValueError:
                continue
            if not isinstance(response, dict) or response.get("id") != request_id:
                continue
            if "error" in response:
                raise AppServerError(method, response["error"])
            result = response.get("result")
            return result if isinstance(result, dict) else {}

    def close(self) -> None:
        try:
            self.process.stdin.close()
        except OSError:
            pass
        for stop in (None, self.process.terminate, self.process.kill):
            if self.process.poll() is not None:
                return
            if stop:
                stop()
            try:
                self.process.wait(timeout=CLOSE_GRACE)
            except subprocess.TimeoutExpired:
                continue

    def __enter__(self) -> AppServer:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def user_layer(read: dict) -> dict:
    for layer in read.get("layers", []):
        name = layer.get("name") or {}
        if name.get("type") == "user" and not name.get("profile"):
            return layer
    raise AppServerError("config/read", "no user layer in the response")


def foreign_hook_layers(read: dict) -> list[str]:
    """Layers other than the user layer that define a UserPromptSubmit group."""
    seen = []
    for key, origin in (read.get("origins") or {}).items():
        if key.startswith("hooks.UserPromptSubmit"):
            name = (origin or {}).get("name") or {}
            if name.get("type") != "user" or name.get("profile"):
                label = f"{name.get('type')} ({name.get('file') or name.get('profile')})"
                if label not in seen:
                    seen.append(label)
    return seen


def flatten(value: object, prefix: str = "") -> dict[str, str]:
    """Leaf keys of a parsed config as dotted paths with their JSON values; two reads compare key by key."""
    if isinstance(value, dict) and (value or not prefix):
        out: dict[str, str] = {}
        for key, child in value.items():
            out.update(flatten(child, f"{prefix}{key}."))
        return out
    return {prefix.rstrip("."): json.dumps(value, sort_keys=True)}


def hook_entries(listing: dict) -> list[dict]:
    return [hook for item in listing.get("data", []) for hook in item.get("hooks", [])]


def our_entries(listing: dict) -> list[dict]:
    return [hook for hook in hook_entries(listing) if is_ours(hook.get("command"))]


def is_ours(command: object) -> bool:
    return isinstance(command, str) and command.endswith((" " + MARKER, " " + LEGACY_MARKER))


def listing_errors(listing: dict) -> list[str]:
    return [str(e) for item in listing.get("data", []) for e in item.get("errors") or []]


def listing_warnings(listing: dict) -> list[str]:
    """Layer-level warnings. Codex 0.164.0 always emits one when hooks.json and config.toml both define hooks
    (measured in T4), so a warning counts against our entry only when it names it."""
    return [str(w) for item in listing.get("data", []) for w in item.get("warnings") or []]


def version_dir_of(command: str) -> Path | None:
    parts = command.split(" ")
    if len(parts) != 4 or parts[1] != "-I" or parts[3] != MARKER or not parts[2].endswith("/codex_prompt_hook.py"):
        return None
    return Path(parts[2]).parent


def interpreter_of(command: str) -> str:
    return command.split(" ")[0]


SKILL_ROOT_RE = re.compile(r"^- `(r\d+)` = `(.*)`$", re.M)
SKILL_ENTRY_RE = re.compile(r"\(file: (r\d+)/(.+?)\)$", re.M)


def offered_skills(render: list[dict]) -> list[tuple[str, str]] | None:
    """(root, relative SKILL.md path) for every skill a `codex debug prompt-input` render lists; None when no skills section."""
    for item in render:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            text = part.get("text") if isinstance(part, dict) else None
            if isinstance(text, str) and "<skills_instructions>" in text:
                section = text.split("<skills_instructions>", 1)[1].split("</skills_instructions>", 1)[0]
                roots = dict(SKILL_ROOT_RE.findall(section))
                return [(roots.get(root, root), rel) for root, rel in SKILL_ENTRY_RE.findall(section)]
    return None


def prompt_input(codex: str, codex_home: Path, home: Path, deadline: float = REQUEST_DEADLINE) -> list[dict] | None:
    """The render of `codex debug prompt-input --disable hooks` (C7), or None when it fails, hangs or is not a JSON list of objects."""
    try:
        proc = subprocess.run(
            [codex, "debug", "prompt-input", "--disable", "hooks"],
            cwd=home,
            env={**os.environ, "CODEX_HOME": str(codex_home), "HOME": str(home)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=deadline,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        render = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        return None
    return render if isinstance(render, list) and all(isinstance(item, dict) for item in render) else None


def skill_dirs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())


def residue(codex_home: Path) -> tuple[list[str], list[tuple[Path, str]]]:
    """memU's own Codex integration, which this design never installs (C10), and the files that could not be read to check for it."""
    found, unreadable = [], []
    for name, markers in (("AGENTS.md", (MEMU_BLOCK_BEGIN,)), ("hooks.json", MEMU_RESIDUE), ("config.toml", MEMU_RESIDUE)):
        path = codex_home / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        except OSError as error:
            unreadable.append((path, error.strerror or str(error)))
            continue
        for marker in markers:
            if marker in text:
                found.append(f"{path}: memU instruction block" if name == "AGENTS.md" else f"{path}: {marker}")
    return found, unreadable


def codex_version(codex: str) -> str | None:
    try:
        proc = subprocess.run([codex, "--version"], capture_output=True, text=True, timeout=REQUEST_DEADLINE)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def hooks_feature_enabled(codex: str, codex_home: Path, home: Path) -> bool | None:
    try:
        proc = subprocess.run([codex, "features", "list"], capture_output=True, text=True, timeout=REQUEST_DEADLINE, env={**os.environ, "CODEX_HOME": str(codex_home), "HOME": str(home)})
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and parts[0] == "hooks":
            return parts[-1] == "true"
    return None


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
