#!/usr/bin/env python3
"""T5: the live Codex contract for silex-memory's UserPromptSubmit hook, measured on the real `codex` with temporary
HOME and CODEX_HOME trees (the user's ~/.codex/auth.json symlinked in for the few model calls, removed afterwards).

Usage: t5_codex_contract.py [--out logs/t5] [--only LEG ...] [--runs 20] [--pgroup-runs 20]
Legs: contexts-measure, contexts-final, control, token-probe, coexist, comparator, records, untrusted, hooks-off, hanging-child,
sleeping-hook, exposure, latency, cold-start, pgroup. Every leg writes its raw outputs under <out>/raw/<leg>/ and its
result into <out>/summary.json (merged with what earlier runs wrote). Never touches ~/.codex, ~/.memu or ~/.agents.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import fake_embed  # noqa: E402
import hookdir  # noqa: E402
from hookdir import hook, installer, memory_record, tagged  # noqa: E402
from memsync import codex as cx  # noqa: E402
from memsync import embedding, index  # noqa: E402

BLOCK = hookdir.load_module("install_block", ROOT / "memsync" / "bin" / "install_block.py")
CODEX = shutil.which("codex") or "/opt/homebrew/bin/codex"
REAL_AUTH = Path.home() / ".codex" / "auth.json"
VENV = hookdir.MEMU_VENV
OLLAMA = "http://localhost:11434/v1"
BUDGET = installer.PROMPT_BUDGET
BANNER = hook.BANNER
REPLY_PROMPT = "Reply with exactly the single word OK and nothing else."
TURN_TIMEOUT = 300
HOOK_OUTPUTS = os.path.join(subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip(), "hook_outputs")
LEGS = (
    "contexts-measure",
    "contexts-final",
    "control",
    "token-probe",
    "coexist",
    "comparator",
    "records",
    "untrusted",
    "hooks-off",
    "hanging-child",
    "sleeping-hook",
    "exposure",
    "latency",
    "cold-start",
    "pgroup",
)


NEEDS_MODEL = ("records", "coexist", "untrusted")
SLEEPER_TIMEOUT = 10
OURS_MARKS = ("silex-memory", "T5-")


def ours_or_placeholder(text: str) -> str:
    """Developer messages the hooks produced stay whole in the saved artifact; Codex's own (its system prompt) are summarized."""
    return text if any(mark in text for mark in OURS_MARKS) else f"<codex developer message omitted, {len(text)} chars>"


def redacted(line: str) -> str:
    """A rollout line for the saved artifact: account identifiers and Codex's system prompt out, everything else as recorded."""
    try:
        item = json.loads(line)
    except ValueError:
        return line
    payload = item.get("payload")
    if not isinstance(payload, dict):
        return line
    if item.get("type") == "session_meta":
        for key in ("creator_user_id", "creator_account_id"):
            if key in payload:
                payload[key] = "<redacted>"
        if "base_instructions" in payload:
            payload["base_instructions"] = f"<omitted, {len(json.dumps(payload['base_instructions']))} chars>"
    if item.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "developer":
        for part in payload.get("content") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part["text"] = ours_or_placeholder(part["text"])
    return json.dumps(item, ensure_ascii=False)


def quota_block(*turns: Turn) -> str | None:
    """The usage-limit error line when a turn ended without a model answer because of it, else None."""
    for turn in turns:
        for line in turn.error_lines:
            if "usage limit" in line:
                return line
    return None


def serialize(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def rendered(hits: list[dict], omitted: list[str] = ()) -> str:
    body = '{"hits":[' + ",".join(serialize(h) for h in hits) + "]" + (',"omitted":' + serialize(list(omitted)) if omitted else "") + "}"
    return BANNER + "\n" + body


def sized_hit(name: str, unit: str, size: int) -> dict:
    """A hit whose rendered delivery is exactly `size` characters, with a text made of `unit` repeated."""
    base = {"text": "", "track": "memory", "score": 0.9, "description": tagged("memory", name, "A record", "b2a3a20")}
    room = size - len(rendered([base]))
    per_unit = len(serialize(unit)) - 2
    count = room // per_unit
    base["text"] = unit * count
    filler = room - count * per_unit
    base["description"] = tagged("memory", name, "A record" + " " * filler, "b2a3a20")
    assert len(rendered([base])) == size, (len(rendered([base])), size)
    return base


CONTEXTS = {
    "ascii": lambda: sized_hit("ascii", "x", BUDGET),
    "chinese": lambda: sized_hit("chinese", "柿", BUDGET),
    "emoji": lambda: sized_hit("emoji", "😀", BUDGET),
    "warnings-emoji": lambda: sized_hit("warnings", "😀", BUDGET),
    "escapes": lambda: sized_hit("escapes", '\\"', BUDGET),
}


class Log:
    def __init__(self, directory: Path):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lines: list[str] = []

    def say(self, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        print(f"[{stamp}] {text}", flush=True)
        self.lines.append(f"[{stamp}] {text}")
        (self.dir / "log.txt").write_text("\n".join(self.lines) + "\n", encoding="utf-8")

    def write(self, name: str, data: bytes | str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)
        return path


@dataclass
class Turn:
    """One `codex exec` turn: what Codex returned and what its rollout holds afterwards."""

    argv: list[str]
    returncode: int
    elapsed: float
    rollout: str
    developer: list[str]
    last_message: str | None
    task_complete: bool
    hook_events: list[dict]
    error_lines: list[str]
    hook_lines: list[str]


class Home:
    """A temporary HOME with its own CODEX_HOME, the auth symlink, the real memU venv and a work directory."""

    def __init__(self, log: Log, config_env: bool = True):
        self.log = log
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix="t5-")))
        self.home = self.base / "home"
        self.codex_home = self.home / ".codex"
        self.work = self.base / "work"
        self.state = self.home / ".memu" / "silex"
        self.hook_root = self.home / ".memu" / "codex-hook"
        self.control = self.base / "control"
        for path in (self.codex_home, self.work, self.home / ".memu"):
            path.mkdir(parents=True)
        (self.codex_home / "config.toml").write_text("[features]\nhooks = true\n")
        if config_env:
            (self.home / ".memu" / "config.env").write_text(fake_embed.config_env_text(OLLAMA, db=str(self.state / "current" / "memu.sqlite3")))
        BLOCK.main(str(ROOT / "memsync" / "config" / "codex-block.md"), str(self.codex_home / "AGENTS.md"), "memsync")
        self.auth = self.codex_home / "auth.json"
        self.auth.symlink_to(REAL_AUTH)
        self.fake = hookdir.fake_memu_codex(self.base / "fake" / "memu-codex", self.control)
        direct = embedding.direct_url_path(VENV)
        self.commit = embedding.commit_in(direct)
        self.direct_url = direct
        self.layout = installer.Layout(self.home, self.codex_home, ROOT, os.path.realpath(CODEX), VENV)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.auth.unlink()
        assert not self.auth.exists() and not self.auth.is_symlink()
        for rollout in self.rollouts():
            saved = Path(HOOK_OUTPUTS) / "-".join(rollout.stem.split("-")[-5:])
            if saved.is_dir():
                self.log.say(f"removing Codex's saved hook outputs for session {saved.name}: {[p.name for p in saved.iterdir()]}")
                shutil.rmtree(saved, ignore_errors=True)
        for path in self.base.rglob("*"):
            if not path.is_symlink():
                with contextlib.suppress(OSError):
                    path.chmod(0o700 if path.is_dir() else 0o600)
        shutil.rmtree(self.base, ignore_errors=True)

    def __enter__(self) -> Home:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def env(self, **extra) -> dict[str, str]:
        return {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "en_US.UTF-8", "NO_COLOR": "1", **extra}

    def hook_env(self) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}

    def settings(self, fake: bool, **patch) -> dict:
        settings = self.layout.settings(self.direct_url, self.commit)
        if fake:
            settings["memu_codex"] = str(self.fake)
        settings.update(patch)
        return settings

    def build(self, fake: bool, **patch) -> Path:
        memu_env = installer.memu_env_text(os.path.join(self.layout.state_dir, "current", "memu.sqlite3"), "openai", "nomic-embed-text", OLLAMA)
        return installer.build_version_dir(self.hook_root, cx.HOOK_SOURCE.read_bytes(), memu_env, self.settings(fake, **patch), self.layout.python)

    def command(self, version: Path) -> str:
        return installer.hook_command(self.layout.python, version)

    def fake_generation(self, records=None) -> Path:
        records = records or [memory_record("fruit", ["Persimmon."])]
        name = f"g{int(time.time() * 1000)}"
        return hookdir.write_generation(self.state, name, records, manifest_patch={"memu_commit": self.commit})

    def set_hits(self, hits: list[dict]) -> None:
        (self.control / "result.json").write_text(serialize({"hits": hits, "resources": []}), encoding="utf-8")

    def set_mode(self, mode: str, **files) -> None:
        (self.control / "mode").write_text(mode)
        for key, value in files.items():
            (self.control / key).write_text(str(value))

    def activate(self, entries: list[dict], trust: bool = True, hooks_json: dict | None = None) -> list[dict]:
        """Define `entries` as the only config.toml UserPromptSubmit group (and hooks_json beside it), trust them all unless told not to."""
        if hooks_json is not None:
            (self.codex_home / "hooks.json").write_text(json.dumps(hooks_json, indent=2) + "\n")
        with cx.AppServer(CODEX, self.codex_home, self.home) as server:
            read = server.request("config/read", {"includeLayers": True})
            server.request("config/batchWrite", {"edits": [{"keyPath": "hooks.UserPromptSubmit", "value": [{"hooks": entries}], "mergeStrategy": "replace"}], "expectedVersion": cx.user_layer(read)["version"]})
            listed = cx.hook_entries(server.request("hooks/list", {"cwds": [str(self.work)]}))
            if trust:
                for item in listed:
                    version = cx.user_layer(server.request("config/read", {"includeLayers": True}))["version"]
                    server.request("config/batchWrite", {"edits": [{"keyPath": installer.trust_key_path(item["key"]), "value": item["currentHash"], "mergeStrategy": "upsert"}], "expectedVersion": version})
                listed = cx.hook_entries(server.request("hooks/list", {"cwds": [str(self.work)]}))
        self.log.say("hooks/list: " + ", ".join(f"{Path(h['sourcePath']).name}:{h['trustStatus']}" for h in listed))
        return listed

    def rollouts(self) -> list[Path]:
        return sorted((self.codex_home / "sessions").rglob("rollout-*.jsonl"), key=lambda p: p.stat().st_mtime) if (self.codex_home / "sessions").exists() else []

    def turn(self, prompt: str, name: str, resume: bool = False, extra: list[str] = ()) -> Turn:
        argv = [CODEX, "exec", "--skip-git-repo-check", "-C", str(self.work), "-s", "workspace-write", "--color", "never", *extra] + (["resume", "--last"] if resume else []) + [prompt]
        started = time.monotonic()
        proc = subprocess.run(argv, cwd=self.work, env=self.env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=TURN_TIMEOUT)
        elapsed = time.monotonic() - started
        self.log.write(f"{name}/codex.stdout", proc.stdout)
        self.log.write(f"{name}/codex.stderr", proc.stderr)
        rollouts = self.rollouts()
        rollout = rollouts[-1] if rollouts else None
        developer, last, complete, hook_events = [], None, False, []
        if rollout:
            self.log.write(f"{name}/rollout.jsonl", "".join(redacted(line) + "\n" for line in rollout.read_text(encoding="utf-8").splitlines()))
            for line in rollout.read_text(encoding="utf-8").splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                payload = item.get("payload") or {}
                if item.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "developer":
                    developer.append("".join(part.get("text", "") for part in payload.get("content", [])))
                if item.get("type") == "event_msg" and payload.get("type") == "task_complete":
                    complete, last = True, payload.get("last_agent_message")
                if "hook" in json.dumps(payload.get("type", "")).lower():
                    hook_events.append(payload)
        stderr_lines = proc.stderr.decode("utf-8", "replace").splitlines()
        errors = sorted({line for line in stderr_lines if line.startswith("ERROR")})
        hook_lines = [line for line in stderr_lines if line.startswith("hook:")]
        turn = Turn(argv, proc.returncode, round(elapsed, 3), str(rollout), developer, last, complete, hook_events, errors, hook_lines)
        self.log.write(f"{name}/turn.json", json.dumps({**asdict(turn), "developer": [ours_or_placeholder(text) for text in developer]}, ensure_ascii=False, indent=2))
        self.log.say(f"{name}: exit {proc.returncode} in {elapsed:.1f} s, {len(developer)} developer message(s), task_complete={complete}, answer={str(last)[:80]!r}, errors={errors}")
        return turn

    def hook_run(self, version: Path, prompt: str, session: str, timeout: float = 60) -> tuple[str | None, float, int]:
        """The installed hook run standalone on one prompt event: (decoded additionalContext or None, wall seconds, exit code)."""
        event = {"cwd": str(self.work), "hook_event_name": "UserPromptSubmit", "model": "gpt", "permission_mode": "default", "prompt": prompt, "session_id": session, "transcript_path": "/t", "turn_id": "t"}
        started = time.monotonic()
        proc = subprocess.run([self.layout.python, "-I", str(version / "codex_prompt_hook.py"), "silex-memory-hook=1"], input=json.dumps(event).encode(), capture_output=True, env=self.hook_env(), timeout=timeout)
        elapsed = time.monotonic() - started
        if proc.returncode != 0 or not proc.stdout:
            return None, elapsed, proc.returncode
        data = json.loads(proc.stdout.decode("utf-8"))
        return data["hookSpecificOutput"]["additionalContext"], elapsed, proc.returncode


TRUNCATION_RE = re.compile(r"\AWarning: truncated output \(original token count: (\d+)\)\nTotal output lines: \d+\n\n(.*)\n\nFull hook output saved to: (\S+)\Z", re.S)


def classify(expected: str, developer: list[str]) -> dict:
    """arrived-whole, truncated or absent, judged on the developer message that carries the context's head, bare or
    inside Codex's truncation envelope (a token count, the kept text, and the path of the full output it saved)."""
    head = expected[:40]
    observation = {"status": "absent", "chars": len(expected), "bytes": len(expected.encode("utf-8")), "arrived_chars": 0, "arrived_bytes": 0}
    for text in developer:
        envelope = TRUNCATION_RE.match(text)
        kept = envelope.group(2) if envelope else text
        if kept[:40] != head and head not in kept:
            continue
        observation.update(arrived_chars=len(kept), arrived_bytes=len(kept.encode("utf-8")), common_prefix_chars=len(os.path.commonprefix([expected, kept])), arrived_tail=kept[-60:])
        if envelope:
            saved = Path(envelope.group(3))
            observation.update(status="truncated", original_tokens=int(envelope.group(1)), envelope_chars=len(text), saved_full_output=str(saved), saved_file_exists=saved.exists(), saved_file_equals_expected=saved.exists() and saved.read_text(encoding="utf-8") == expected)
        elif kept == expected:
            observation["status"] = "arrived-whole"
        else:
            observation["status"] = "truncated"
        return observation
    return observation


def normalized(text: str) -> str:
    return " ".join(text.split())


def leg_contexts(log: Log, final: bool) -> dict:
    """The five full-budget contexts, through the installer's definition (final) or the same one without additionalContextLimit (measure)."""
    results = {}
    label = "final" if final else "measure"
    with Home(log) as home:
        home.fake_generation()
        for name, make in CONTEXTS.items():
            emit_all = name == "warnings-emoji"
            version = home.build(fake=True, emit_all_warnings=emit_all)
            entry = installer.hook_entry(home.command(version))
            if not final:
                del entry["additionalContextLimit"]
            home.activate([entry])
            home.set_hits([make()])
            expected, _, _ = home.hook_run(version, REPLY_PROMPT, f"comparator-{name}")
            assert expected is not None
            memory = expected[expected.index(BANNER):]
            assert len(memory) == BUDGET, len(memory)
            if emit_all:
                head = expected[: len(expected) - len(memory)]
                assert len(head) == hook.warning_allowance(), (len(head), hook.warning_allowance())
                assert head.rstrip("\n").split("\n") == list(hook.WARNINGS.values())
            log.write(f"{label}-{name}/expected.txt", expected)
            turn = home.turn(REPLY_PROMPT, f"{label}-{name}")
            observation = classify(expected, turn.developer)
            observation.update(entry_limit=entry.get("additionalContextLimit"), turn_exit=turn.returncode, task_complete=turn.task_complete, hook_lines=turn.hook_lines, errors=turn.error_lines)
            results[name] = observation
            log.say(f"{label} {name}: {observation['status']} ({observation['chars']} chars, {observation['bytes']} bytes, arrived {observation['arrived_chars']} chars)")
    return results


TOKEN_PROBE_SIZES = (8000, 10000, 12000, 14000, 16000, 20000, 24000)
TOKEN_PROBE_LIMIT = 16000


def leg_token_probe(log: Log) -> dict:
    """Where Codex's default token limit lies (ASCII contexts of growing size, no additionalContextLimit) and whether a
    large additionalContextLimit lets the three multibyte contexts through whole."""
    out = {"default_limit_by_ascii_size": {}, "with_limit": {"additionalContextLimit": TOKEN_PROBE_LIMIT}}
    with Home(log) as home:
        home.fake_generation()
        for size in TOKEN_PROBE_SIZES:
            version = home.build(fake=True, prompt_budget=size)
            entry = installer.hook_entry(home.command(version))
            del entry["additionalContextLimit"]
            home.activate([entry])
            home.set_hits([sized_hit("ascii", "x", size)])
            expected, _, _ = home.hook_run(version, REPLY_PROMPT, f"comparator-size-{size}")
            turn = home.turn(REPLY_PROMPT, f"default-ascii-{size}")
            observation = classify(expected, turn.developer)
            out["default_limit_by_ascii_size"][str(size)] = observation
            log.say(f"token probe, default limit, ascii {size} chars: {observation['status']} (tokens {observation.get('original_tokens')})")
        for name in ("chinese", "emoji", "warnings-emoji"):
            version = home.build(fake=True, emit_all_warnings=name == "warnings-emoji")
            entry = installer.hook_entry(home.command(version))
            entry["additionalContextLimit"] = TOKEN_PROBE_LIMIT
            home.activate([entry])
            home.set_hits([CONTEXTS[name]()])
            expected, _, _ = home.hook_run(version, REPLY_PROMPT, f"comparator-limit-{name}")
            turn = home.turn(REPLY_PROMPT, f"limit-{TOKEN_PROBE_LIMIT}-{name}")
            observation = classify(expected, turn.developer)
            out["with_limit"][name] = observation
            log.say(f"token probe, limit {TOKEN_PROBE_LIMIT}, {name}: {observation['status']} (tokens {observation.get('original_tokens')})")
    return out


def leg_control(log: Log) -> dict:
    limit = 1000
    with Home(log) as home:
        home.fake_generation()
        version = home.build(fake=True)
        entry = {"type": "command", "command": home.command(version), "timeout": installer.HOOK_TIMEOUT, "statusMessage": installer.STATUS_MESSAGE, "additionalContextLimit": limit}
        home.activate([entry])
        home.set_hits([CONTEXTS["ascii"]()])
        expected, _, _ = home.hook_run(version, REPLY_PROMPT, "comparator-control")
        turn = home.turn(REPLY_PROMPT, "control")
        observation = classify(expected, turn.developer)
        observation.update(entry_limit=limit, developer_lengths=[len(t) for t in turn.developer], developer_tail=[t[-80:] for t in turn.developer])
        log.say(f"control (limit {limit}): {observation['status']}, arrived {observation['arrived_chars']} chars")
        return observation


MARKER_HOOK = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "T5-MARKER-FROM-HOOKS-JSON"}}))
"""


def leg_coexist(log: Log) -> dict:
    with Home(log) as home:
        marker = home.base / "marker.py"
        marker.write_text(MARKER_HOOK)
        marker.chmod(0o755)
        home.fake_generation()
        version = home.build(fake=True)
        hooks_json = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"/usr/bin/python3 {marker}", "timeout": 10}]}]}}
        listed = home.activate([installer.hook_entry(home.command(version))], hooks_json=hooks_json)
        home.set_hits([CONTEXTS["ascii"]()])
        expected, _, _ = home.hook_run(version, REPLY_PROMPT, "comparator-coexist")
        turn = home.turn("Reply with exactly the marker strings you were given in developer context, comma separated, nothing else.", "coexist")
        ours = classify(expected, turn.developer)
        result = {
            "listed": [(Path(h["sourcePath"]).name, h["trustStatus"]) for h in listed],
            "marker_developer_message": "T5-MARKER-FROM-HOOKS-JSON" in turn.developer,
            "ours": ours["status"],
            "developer_count": len(turn.developer),
            "answer": turn.last_message,
            "both_delivered": "T5-MARKER-FROM-HOOKS-JSON" in turn.developer and ours["status"] == "arrived-whole",
            "answer_clause_blocked_by": quota_block(turn),
        }
        log.say(f"coexist: {result}")
        return result


def leg_comparator(log: Log) -> dict:
    with Home(log) as home:
        home.fake_generation()
        version = home.build(fake=True)
        home.activate([installer.hook_entry(home.command(version))])
        home.set_hits([hookdir.hit_with_tag("memory", "fig", "The comparator word is tamarind.")])
        turn = home.turn(REPLY_PROMPT, "comparator")
        same, _, _ = home.hook_run(version, REPLY_PROMPT, "comparator-distinct-session")
        live_state = sorted((home.hook_root / "sessions").glob("*.json"))
        matching = [text for text in turn.developer if normalized(text) == normalized(same or "")]
        altered = same + " altered"
        altered_matching = [text for text in turn.developer if normalized(text) == normalized(altered)]
        result = {
            "comparator_nonempty": bool(same),
            "equal_after_whitespace_normalisation": len(matching) == 1,
            "negative_leg_fails": len(altered_matching) == 0,
            "session_state_files": len(live_state),
            "developer_count": len(turn.developer),
        }
        log.say(f"comparator: {result}")
        return result


RECORD_TOPICS = {
    "persimmon-orchard": ("Favourite fruit and the orchard", "My favourite fruit is the persimmon. The orchard behind the house has nine persimmon trees planted in 2019, and the fruit is harvested in late October when the skins turn deep orange. "),
    "sailboat-mast": ("The sailboat and its mast", "The sailboat is a 24-foot sloop named Tamarind. Its aluminium mast was replaced in 2023 after a crack was found at the spreader fitting, and the new rigging uses dyneema shrouds. "),
    "bread-starter": ("Sourdough starter routine", "The sourdough starter is fed every morning at seven with fifty grams of rye flour and fifty grams of water, and it doubles within five hours at twenty-four degrees. "),
}
NEW_TOPIC = ("telescope-mount", "The telescope mount", "The telescope is a 130 mm reflector on an equatorial mount. Polar alignment uses the drift method, and the mount's tracking motor was rewired in spring 2026 with a 12 volt supply. ")


def record_text(sentence: str, size: int = 1100) -> str:
    return (sentence * (size // len(sentence) + 1))[:size].rstrip()


def write_record(repo: Path, name: str, description: str, body: str) -> None:
    (repo / "memory").mkdir(exist_ok=True)
    (repo / "memory" / f"{name}.md").write_text(f"---\ndescription: {description}\nsource: t5\n---\n{body}\n", encoding="utf-8")


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env={**os.environ, "GIT_CONFIG_GLOBAL": str(repo.parent / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"})


def real_index(home: Home, repo: Path) -> Path:
    clean = {k: v for k, v in os.environ.items() if k != "MEMU_CONFIG_ENV" and not k.startswith("MEMU_")}
    with mock.patch.dict(os.environ, {**clean, "HOME": str(home.home), "GIT_CONFIG_GLOBAL": str(repo.parent / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}, clear=True):
        result = index.rebuild(repo, home.state, str(VENV / "bin" / "memu"), force=True)
    assert result.generation is not None
    return result.generation


def three_record_repo(home: Home, count: int = 3, synthetic: int = 0) -> Path:
    repo = home.base / "repo"
    repo.mkdir()
    (home.base / "gitconfig").write_text("[user]\n\tname = t5\n\temail = t5@example.com\n")
    git(repo, "init", "-q", "-b", "main")
    for name, (description, sentence) in list(RECORD_TOPICS.items())[:count]:
        write_record(repo, name, description, record_text(sentence))
    for i in range(synthetic):
        write_record(repo, f"synthetic-{i:03d}", f"Synthetic record {i}", record_text(f"Synthetic record number {i} about topic {i % 17} and item {i * 7 % 101}. "))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "records")
    return repo


def real_install(home: Home) -> Path:
    record = installer.install(home.home, home.codex_home, ROOT, CODEX, VENV)
    home.log.say(f"installer: {record['version_dir']} trusted under key {record['trust_key'][-40:]}")
    return Path(record["version_dir"])


RECORDS_PROMPT = (
    "Using only the silex-memory developer context you were given, answer in at most three sentences: what is my favourite fruit, "
    "what is the sailboat called, and when is the starter fed? After each fact, cite its tag verbatim in the form "
    "[silex-memory memory/<name> @ <rev> · source: <source>]."
)
RESUME_PROMPT = "Using only the silex-memory developer context, what telescope mount do I have and how is it aligned? Cite the tag verbatim."


def leg_records(log: Log) -> dict:
    with Home(log) as home:
        repo = three_record_repo(home)
        gen = real_index(home, repo)
        version = real_install(home)
        expected, standalone_seconds, _ = home.hook_run(version, RECORDS_PROMPT, "comparator-records")
        assert expected is not None, "the standalone hook delivered nothing on the 3-record fixture"
        payload = json.loads(expected[len(BANNER) + 1 :])
        tags = [hook.TAG_RE.search(h["description"]).group(0) for h in payload["hits"]]
        turn = home.turn(RECORDS_PROMPT, "records-turn1")
        arrival = classify(expected, turn.developer)
        cited = [tag for tag in tags if tag in (turn.last_message or "")]
        cited_loose = [name for name in RECORD_TOPICS if f"memory/{name} @" in (turn.last_message or "")]
        state_files = sorted((home.hook_root / "sessions").glob("*.json"))
        turn1 = {
            "hits": len(payload["hits"]),
            "memory_chars": len(expected[expected.index(BANNER):]),
            "arrival": arrival,
            "tags_in_context": tags,
            "tags_cited_verbatim": cited,
            "records_cited_by_name": cited_loose,
            "answer": turn.last_message,
            "standalone_hook_seconds": round(standalone_seconds, 3),
            "session_state_files_after_turn1": len(state_files),
        }
        log.say(f"records turn 1: {arrival['status']}, {len(payload['hits'])} hits, cited verbatim {len(cited)}, by name {cited_loose}")
        name, description, sentence = NEW_TOPIC
        write_record(repo, name, description, record_text(sentence))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "telescope")
        gen2 = real_index(home, repo)
        assert gen2 != gen
        turn2 = home.turn(RESUME_PROMPT, "records-turn2", resume=True)
        ours = [t for t in turn2.developer if t.startswith(BANNER)]
        new_turn_messages = ours[1:] if len(ours) > 1 else []
        repeated = [t for t in RECORD_TOPICS if any(f"memory/{t} @" in m for m in new_turn_messages)]
        injected = any(f"memory/{name} @" in m for m in new_turn_messages)
        session_json = [json.loads(p.read_text()) for p in sorted((home.hook_root / "sessions").glob("*.json"))]
        turn2_result = {
            "developer_messages_total": len(turn2.developer),
            "ours_total": len(ours),
            "turn2_messages": len(new_turn_messages),
            "first_turn_records_repeated": repeated,
            "new_record_injected": injected,
            "answer": turn2.last_message,
            "new_tag_cited": f"memory/{name} @" in (turn2.last_message or ""),
            "delivered_keys_per_session": [len(s["delivered"]) for s in session_json],
            "same_session_rollout": turn2.rollout == turn.rollout,
        }
        log.say(f"records turn 2: repeated {repeated}, new injected {injected}, same rollout {turn2_result['same_session_rollout']}")
        return {"turn1": turn1, "turn2": turn2_result, "answer_clauses_blocked_by": quota_block(turn, turn2)}


def leg_untrusted(log: Log) -> dict:
    with Home(log) as home:
        home.fake_generation()
        version = home.build(fake=True)
        listed = home.activate([installer.hook_entry(home.command(version))], trust=False)
        home.set_hits([hookdir.hit_with_tag("memory", "fig", "Untrusted leg text.")])
        turn = home.turn(REPLY_PROMPT, "untrusted")
        result = {
            "trust_status": [h["trustStatus"] for h in listed],
            "developer_messages": [ours_or_placeholder(t) for t in turn.developer],
            "task_complete": turn.task_complete,
            "exit": turn.returncode,
            "no_memory_context": not any(BANNER in t for t in turn.developer),
            "answer": turn.last_message,
            "answer_clause_blocked_by": quota_block(turn),
        }
        log.say(f"untrusted: {result}")
        return result


def leg_hooks_off(log: Log) -> dict:
    with Home(log) as home:
        home.fake_generation()
        version = home.build(fake=True)
        home.activate([installer.hook_entry(home.command(version))])
        home.set_hits([hookdir.hit_with_tag("memory", "fig", "Hooks-off leg text.")])
        turn = home.turn(REPLY_PROMPT, "hooks-off", extra=["-c", "features.hooks=false"])
        result = {"developer_messages": [ours_or_placeholder(t) for t in turn.developer], "task_complete": turn.task_complete, "exit": turn.returncode, "no_memory_context": not any(BANNER in t for t in turn.developer)}
        log.say(f"hooks-off: {result}")
        return result


def leg_hanging_child(log: Log) -> dict:
    with Home(log) as home:
        home.fake_generation()
        version = home.build(fake=True)
        home.activate([installer.hook_entry(home.command(version))])
        home.set_mode("sleep", seconds=60)
        context, standalone_seconds, _ = home.hook_run(version, REPLY_PROMPT, "comparator-hanging")
        turn = home.turn(REPLY_PROMPT, "hanging-child")
        result = {
            "standalone_hook_seconds": round(standalone_seconds, 3),
            "standalone_context_is_deadline_warning": context == hook.WARNINGS["retrieval-deadline"],
            "turn_seconds": turn.elapsed,
            "turn_exit": turn.returncode,
            "task_complete": turn.task_complete,
            "deadline_warning_in_developer_context": hook.WARNINGS["retrieval-deadline"] in turn.developer,
            "leftover_fake_children": leftover_processes("memu-codex"),
        }
        log.say(f"hanging child: {result}")
        return result


def leftover_processes(needle: str) -> list[str]:
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,ppid=,args="], capture_output=True, text=True).stdout
    return [line.strip() for line in out.splitlines() if needle in line and "t5-" in line]


SLEEPING_HOOK = """#!/usr/bin/env python3
import json, os, subprocess, sys, time
sys.stdin.read()
child = subprocess.Popen(["/bin/sleep", "120"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open({pidfile!r}, "w").write(f"{{os.getpid()}} {{child.pid}}\\n")
time.sleep(30)
print(json.dumps({{"hookSpecificOutput": {{"hookEventName": "UserPromptSubmit", "additionalContext": "T5-SLEEPER-FINISHED"}}}}))
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def leg_sleeping_hook(log: Log) -> dict:
    with Home(log) as home:
        pidfile = home.base / "sleeper.pids"
        sleeper = home.base / "sleeper.py"
        sleeper.write_text(SLEEPING_HOOK.format(pidfile=str(pidfile)))
        sleeper.chmod(0o755)
        home.fake_generation()
        version = home.build(fake=True)
        home.set_hits([hookdir.hit_with_tag("memory", "fig", "Sleeping-hook leg text.")])
        home.activate([installer.hook_entry(home.command(version)), {"type": "command", "command": f"/usr/bin/python3 {sleeper}", "timeout": SLEEPER_TIMEOUT}])
        turn = home.turn(REPLY_PROMPT, "sleeping-hook")
        hook_pid, child_pid = (int(x) for x in pidfile.read_text().split()) if pidfile.exists() else (None, None)
        time.sleep(1)
        hook_alive, child_alive = (alive(hook_pid) if hook_pid else None), (alive(child_pid) if child_pid else None)
        for pid in (hook_pid, child_pid):
            if pid and alive(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        result = {
            "turn_seconds": turn.elapsed,
            "turn_exit": turn.returncode,
            "task_complete": turn.task_complete,
            "sleeper_ran": pidfile.exists(),
            "sleeper_context_arrived": any("T5-SLEEPER-FINISHED" in t for t in turn.developer),
            "our_context_arrived": any(BANNER in t for t in turn.developer),
            "sleeping_hook_alive_after_turn": hook_alive,
            "sleeping_hooks_child_alive_after_turn": child_alive,
            "codex_stderr_tail": (log.dir / "sleeping-hook" / "codex.stderr").read_text(errors="replace")[-600:],
        }
        log.say(f"sleeping hook: {result}")
        return result


def leg_exposure(log: Log) -> dict:
    with Home(log) as home:
        home.fake_generation()
        version = home.build(fake=True)
        home.activate([installer.hook_entry(home.command(version))])
        home.set_hits([hookdir.hit_with_tag("memory", "fig", "Exposure leg text.")])
        skill = home.home / ".agents" / "skills" / "memu-retrieve"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: memu-retrieve\n---\n")
        turn = home.turn(REPLY_PROMPT, "exposure")
        ours = [t for t in turn.developer if BANNER in t or t.startswith("silex-memory:")]
        result = {"exposure_warning_first": bool(ours) and ours[0].startswith(hook.WARNINGS["exposure"]), "memory_delivered_after_it": bool(ours) and BANNER in ours[0], "developer_count": len(turn.developer)}
        log.say(f"exposure: {result}")
        return result


def quantiles(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "runs": len(values),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
        "min": round(ordered[0], 3),
        "max": round(ordered[-1], 3),
        "mean": round(statistics.fmean(ordered), 3),
        "stdev": round(statistics.pstdev(ordered), 3) if len(ordered) > 1 else 0.0,
        "values": [round(v, 3) for v in values],
    }


def load_average() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def leg_latency(log: Log, runs: int) -> dict:
    out = {"uptime_before": load_average()}
    for label, synthetic in (("3-record", 0), ("300-record", 300)):
        with Home(log) as home:
            repo = three_record_repo(home, synthetic=synthetic)
            started = time.monotonic()
            gen = real_index(home, repo)
            build_seconds = time.monotonic() - started
            rows = subprocess.run(["sqlite3", str(gen / "memu.sqlite3"), "select count(*) from memu_recall_files; select count(*) from memu_recall_file_segments"], capture_output=True, text=True).stdout.split()
            version = real_install(home)
            home.hook_run(version, "warm-up query about the orchard", "warm")
            times, hits, empty = [], [], 0
            for i in range(runs):
                context, seconds, code = home.hook_run(version, f"{RECORDS_PROMPT} (run {i})", f"latency-{label}-{i}")
                assert code == 0
                times.append(seconds)
                count = len(json.loads(context[len(BANNER) + 1 :])["hits"]) if context and BANNER in context else 0
                hits.append(count)
                empty += context is None
            db_bytes = (gen / "memu.sqlite3").stat().st_size
            out[label] = {"records": rows[0], "segments": rows[1], "db_bytes": db_bytes, "index_build_seconds": round(build_seconds, 1), "hits_per_run": hits, "runs_with_no_output": empty, **quantiles(times)}
            log.say(f"latency {label}: p50 {out[label]['p50']} s, p95 {out[label]['p95']} s over {runs} runs (min {out[label]['min']}, max {out[label]['max']}), hits {sorted(set(hits))}")
    out["uptime_after"] = load_average()
    return out


def leg_cold_start(log: Log) -> dict:
    with Home(log) as home:
        repo = three_record_repo(home)
        real_index(home, repo)
        version = real_install(home)
        stop = subprocess.run(["ollama", "stop", "nomic-embed-text"], capture_output=True, text=True)
        loaded = subprocess.run(["ollama", "ps"], capture_output=True, text=True).stdout
        time.sleep(2)
        context, seconds, code = home.hook_run(version, RECORDS_PROMPT, "cold")
        outcome = "delivered" if context and BANNER in context else ("warning: " + context if context else "nothing")
        second_context, second_seconds, _ = home.hook_run(version, RECORDS_PROMPT, "cold-second")
        result = {
            "ollama_stop_exit": stop.returncode,
            "ollama_ps_after_stop": loaded,
            "first_run_seconds": round(seconds, 3),
            "first_run_outcome": outcome,
            "second_run_seconds": round(second_seconds, 3),
            "second_run_delivered": bool(second_context and BANNER in second_context),
        }
        log.say(f"cold start: {result}")
        return result


def group_rows(pgid: int) -> set[tuple[int, str, str]]:
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,ppid=,comm=,args="], capture_output=True, text=True).stdout
    rows = set()
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and int(parts[1]) == pgid:
            rows.add((int(parts[0]), parts[3], parts[4] if len(parts) > 4 else ""))
    return rows


def child_pgid(hook_pid: int) -> int | None:
    """The confined child leads its own group; one caught between fork and setsid still carries this process's group and is skipped."""
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,ppid="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        pid, group, ppid = (int(x) for x in line.split())
        if ppid == hook_pid and group == pid:
            return group
    return None


def leg_pgroup(log: Log, runs: int) -> dict:
    with Home(log) as home:
        repo = three_record_repo(home)
        real_index(home, repo)
        version = real_install(home)
        home.hook_run(version, "warm-up", "warm")
        event = {"cwd": str(home.work), "hook_event_name": "UserPromptSubmit", "model": "gpt", "permission_mode": "default", "prompt": "柿子", "session_id": "pg", "transcript_path": "/t", "turn_id": "t"}
        per_run = []
        for i in range(runs):
            event["session_id"] = f"pg-{i}"
            proc = subprocess.Popen([home.layout.python, "-I", str(version / "codex_prompt_hook.py"), "silex-memory-hook=1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=home.hook_env())
            seen: dict[tuple[int, str, str], int] = {}
            pgid = None
            max_rows = 0
            stop = False

            def sample():
                nonlocal pgid, max_rows
                while not stop:
                    if pgid is None:
                        pgid = child_pgid(proc.pid)
                    if pgid is not None:
                        rows = group_rows(pgid)
                        max_rows = max(max_rows, len(rows))
                        for row in rows:
                            seen[row] = seen.get(row, 0) + 1
                    time.sleep(0.005)

            thread = threading.Thread(target=sample, daemon=True)
            thread.start()
            proc.stdin.write(json.dumps(event).encode())
            proc.stdin.close()
            proc.wait()
            stop = True
            thread.join()
            per_run.append({"max_rows": max_rows, "rows": [{"pid": pid, "comm": comm, "args": args[:200], "samples": n} for (pid, comm, args), n in sorted(seen.items())]})
            log.say(f"pgroup run {i}: max {max_rows} rows, {[r['comm'] + ' ' + r['args'][:60] for r in per_run[-1]['rows']]}")
        return {"runs": runs, "max_rows_per_run": [r["max_rows"] for r in per_run], "runs_with_two_or_more": sum(r["max_rows"] >= 2 for r in per_run), "per_run": per_run}


def decide(measure: dict, control: dict) -> dict:
    """The plan's limit rule on the measuring run and the small-limit control, over arrived-whole contexts only."""
    statuses = {name: obs["status"] for name, obs in measure.items()}
    absent = [n for n, s in statuses.items() if s == "absent"]
    truncated = {n: measure[n] for n, s in statuses.items() if s == "truncated"}
    allowance = hook.warning_allowance()
    chars_limit, bytes_limit = 2 * (BUDGET + allowance) + 256, 4 * (BUDGET + allowance) + 2048
    if absent:
        return {"branch": "not-delivered", "absent": absent, "ships": None}
    counted = {n: obs for n, obs in {**truncated, "control": control}.items() if "original_tokens" in obs}
    if counted:
        units = {n: (obs["original_tokens"], math.ceil(obs["bytes"] / 4)) for n, obs in counted.items()}
        four_byte_units = all(seen == predicted for seen, predicted in units.values())
        if four_byte_units and control["status"] == "truncated":
            return {"branch": "b (planner amendment: the count is ceil(UTF-8 bytes / 4) on every truncated context)", "unit": "bytes in 4-byte units", "counts_seen_vs_ceil_bytes_over_4": units, "control": control["status"], "ships": BUDGET + allowance + 512}
        return {"branch": "c", "unit": "tokens", "counts_seen_vs_ceil_bytes_over_4": units, "control": control["status"], "ships": None}
    if not truncated:
        return {"branch": "a", "ships": BUDGET + allowance + 512, "unit": "4-byte units as amended (none observed: no truncation at full budget)", "control": control["status"]}
    whole = {n: measure[n] for n, s in statuses.items() if s == "arrived-whole"}
    consistent = []
    for unit, size, arrived in (("characters", "chars", "arrived_chars"), ("bytes", "bytes", "arrived_bytes")):
        limit = max(obs[arrived] for obs in truncated.values())
        cut_at_one_place = limit - min(obs[arrived] for obs in truncated.values()) <= 4
        whole_fit = all(obs[size] <= limit + 4 for obs in whole.values())
        truncated_exceed = all(obs[size] > limit for obs in truncated.values())
        if cut_at_one_place and whole_fit and truncated_exceed:
            consistent.append((unit, limit))
    if control["status"] == "truncated" and len(consistent) == 1:
        unit, limit = consistent[0]
        return {"branch": "b", "unit": unit, "observed_limit": limit, "ships": bytes_limit if unit == "bytes" else chars_limit}
    return {"branch": "c", "consistent_units": consistent, "control": control["status"], "ships": None}


def arrived_whole(observation: dict) -> bool:
    return observation.get("status") == "arrived-whole"


CLAUSES: dict[str, tuple[tuple[str, Callable[[dict], object]], ...]] = {
    "contexts-measure": (
        ("all five contexts present", lambda r: set(CONTEXTS) <= set(r)),
        ("no measured context is absent", lambda r: all(r[name]["status"] != "absent" for name in CONTEXTS)),
    ),
    "contexts-final": (
        ("all five contexts present", lambda r: set(CONTEXTS) <= set(r)),
        ("every context arrived whole", lambda r: all(arrived_whole(r[name]) for name in CONTEXTS)),
    ),
    "coexist": (
        ("both contexts delivered", lambda r: r["both_delivered"]),
        ("the answer echoes the hooks.json marker", lambda r: r["answer_clause_blocked_by"] is None and "T5-MARKER-FROM-HOOKS-JSON" in (r["answer"] or "")),
    ),
    "comparator": (
        ("comparator context non-empty", lambda r: r["comparator_nonempty"]),
        ("equal to the developer message after whitespace normalisation", lambda r: r["equal_after_whitespace_normalisation"]),
        ("an altered expected string fails", lambda r: r["negative_leg_fails"]),
    ),
    "records": (
        ("the 3-record fixture arrived whole", lambda r: arrived_whole(r["turn1"]["arrival"])),
        ("the answer cites at least two tags", lambda r: r["answer_clauses_blocked_by"] is None and len(r["turn1"]["tags_cited_verbatim"]) >= 2),
        ("turn 2 repeats no first-turn record", lambda r: r["turn2"]["first_turn_records_repeated"] == []),
        ("turn 2 injects the new record", lambda r: r["turn2"]["new_record_injected"]),
    ),
    "untrusted": (
        ("no memory context", lambda r: r["no_memory_context"]),
        ("the turn completes", lambda r: r["task_complete"]),
        ("the model answers", lambda r: r["answer_clause_blocked_by"] is None and bool(r["answer"])),
    ),
    "hooks-off": (("no memory context", lambda r: r["no_memory_context"]),),
    "hanging-child": (
        ("the turn completes", lambda r: r["task_complete"]),
        ("the standalone hook gives the deadline warning", lambda r: r["standalone_context_is_deadline_warning"]),
        ("the deadline warning reaches the developer context", lambda r: r["deadline_warning_in_developer_context"]),
        ("no fake child left", lambda r: r["leftover_fake_children"] == []),
    ),
    "sleeping-hook": (
        ("the turn completes", lambda r: r["task_complete"]),
        ("the sleeping hook ran", lambda r: r["sleeper_ran"]),
        ("the turn waited out the sleeping hook's 10 s timeout", lambda r: r["turn_seconds"] > SLEEPER_TIMEOUT),
        ("the turn ended within the sleeping hook's timeout plus 10 s", lambda r: r["turn_seconds"] < SLEEPER_TIMEOUT + 10),
        ("the sleeping hook's context never arrived", lambda r: r["sleeper_context_arrived"] is False),
        ("the sleeping hook is gone after the turn", lambda r: r["sleeping_hook_alive_after_turn"] is False),
        ("its child is gone after the turn", lambda r: r["sleeping_hooks_child_alive_after_turn"] is False),
    ),
    "exposure": (("exposure warning in the developer context", lambda r: r["exposure_warning_first"]),),
    "latency": (("p95 at most 3 s on both fixtures (R2)", lambda r: all(r[size]["p95"] <= 3.0 for size in ("3-record", "300-record"))),),
}


def failed_clauses(leg: str, result: dict) -> list[str]:
    """The clauses of T5 this leg's result does not hold; a leg without clauses can fail only by raising."""
    if "error" in result:
        return ["raised"]
    failed = []
    for name, holds in CLAUSES.get(leg, ()):
        try:
            ok = bool(holds(result))
        except (KeyError, TypeError):
            ok = False
        if not ok:
            failed.append(name)
    return failed


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(ROOT / "logs" / "t5"))
    parser.add_argument("--only", nargs="*", choices=LEGS, default=None)
    parser.add_argument("--needs-model", action="store_true", help=f"only the legs whose clauses need a model answer: {', '.join(NEEDS_MODEL)}")
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--pgroup-runs", type=int, default=20)
    args = parser.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    summary_path = out / "summary.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    legs = list(NEEDS_MODEL) if args.needs_model else args.only or list(LEGS)
    assert REAL_AUTH.exists(), "no ~/.codex/auth.json to borrow"
    assert (VENV / "bin" / "memu-codex").exists(), "memU venv missing"
    summary.setdefault("environment", {})
    summary["environment"].update({"codex": cx.codex_version(CODEX), "memu_commit": embedding.commit_in(embedding.direct_url_path(VENV)), "ollama": subprocess.run(["ollama", "--version"], capture_output=True, text=True).stdout.strip(), "hook_timeout": installer.HOOK_TIMEOUT, "prompt_budget": BUDGET, "warning_allowance": hook.warning_allowance(), "ran_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    for leg in legs:
        log = Log(out / "raw" / leg)
        log.say(f"=== {leg} ===")
        try:
            summary[leg] = run_leg(leg, log, args)
        except Exception:
            summary[leg] = {"error": traceback.format_exc()}
            log.say(summary[leg]["error"])
        if "contexts-measure" in summary and "control" in summary and "error" not in summary["contexts-measure"] and "error" not in summary["control"]:
            summary["decision"] = decide(summary["contexts-measure"], summary["control"])
        summary["environment"]["hook_outputs_residue"] = sorted(str(p) for p in Path(HOOK_OUTPUTS).rglob("*") if p.is_file()) if Path(HOOK_OUTPUTS).exists() else []
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary.get("decision"), indent=2))
    failures = {leg: failed for leg in legs if (failed := failed_clauses(leg, summary[leg]))}
    decision = summary.get("decision")
    if decision and {"contexts-measure", "control"} & set(legs) and decision["ships"] is None:
        failures["decision"] = [f"nothing ships (branch {decision['branch']})"]
    for leg, failed in failures.items():
        print(f"t5: FAIL {leg}: {'; '.join(failed)}", file=sys.stderr)
    return 1 if failures else 0


def run_leg(leg: str, log: Log, args) -> dict:
    if True:
        if leg == "contexts-measure":
            return leg_contexts(log, final=False)
        elif leg == "contexts-final":
            return leg_contexts(log, final=True)
        elif leg == "control":
            return leg_control(log)
        elif leg == "token-probe":
            return leg_token_probe(log)
        elif leg == "coexist":
            return leg_coexist(log)
        elif leg == "comparator":
            return leg_comparator(log)
        elif leg == "records":
            return leg_records(log)
        elif leg == "untrusted":
            return leg_untrusted(log)
        elif leg == "hooks-off":
            return leg_hooks_off(log)
        elif leg == "hanging-child":
            return leg_hanging_child(log)
        elif leg == "sleeping-hook":
            return leg_sleeping_hook(log)
        elif leg == "exposure":
            return leg_exposure(log)
        elif leg == "latency":
            return leg_latency(log, args.runs)
        elif leg == "cold-start":
            return leg_cold_start(log)
        elif leg == "pgroup":
            return leg_pgroup(log, args.pgroup_runs)
    raise ValueError(leg)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
