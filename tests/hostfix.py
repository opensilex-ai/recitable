"""A fully installed Codex host on temporary paths: the throwaway checkout of clirepo, a fixture memU venv, the fake
embedding endpoint, a Codex home with the block and the trusted hook entry, and helpers that corrupt generations."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import hookdir
from clirepo import ROOT, CliRepo, command_for, doc
from codexfix import CODEX, make_venv
from hookdir import installer

BLOCK = hookdir.load_module("install_block", ROOT / "memsync" / "bin" / "install_block.py")
PYTHON_SHIM = """#!/bin/sh
exec {python} "$@"
"""


class HostFixture:
    def __init__(self, test, records: dict[str, str] | None = None, install: bool = True, block: bool = True, hooks_json: dict | None = None, config_toml: str = "", venv_python: str = sys.executable):
        self.test = test
        self.r = CliRepo(records, rebuild=False)
        test.addCleanup(self.r.close)
        self.base, self.repo, self.home, self.state = self.r.base, self.r.repo, self.r.home, self.r.state
        self.control = self.r.control
        self.venv = make_venv(self.base / "uv-tools" / "memu-cli", python=venv_python)
        self.r.env["MEMSYNC_MEMU"] = str(self.venv / "bin" / "memu")
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir()
        if config_toml:
            (self.codex_home / "config.toml").write_text(config_toml)
        if hooks_json is not None:
            (self.codex_home / "hooks.json").write_text(json.dumps(hooks_json, indent=2) + "\n")
        self.hook_root = self.home / ".memu" / "codex-hook"
        result = self.r.memsync("rebuild")
        assert result.returncode == 0, result.stderr
        if block:
            BLOCK.main(str(self.repo / "memsync" / "config" / "codex-block.md"), str(self.codex_home / "AGENTS.md"), command_for(self.repo))
        if install:
            self.record = installer.install(self.home, self.codex_home, self.repo, CODEX, self.venv)
            self.version = Path(self.record["version_dir"])
        test.addCleanup(self.unlock)

    def unlock(self):
        for path in self.base.rglob("*"):
            if not path.is_symlink():
                try:
                    path.chmod(0o700 if path.is_dir() else 0o600)
                except OSError:
                    pass

    def status(self, env: dict | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
        return self.r.memsync("status", env=env, timeout=timeout)

    def memsync(self, *args, **kwargs):
        return self.r.memsync(*args, **kwargs)

    def codex_files(self) -> dict[str, bytes]:
        return {name: (self.codex_home / name).read_bytes() for name in ("config.toml", "hooks.json", "AGENTS.md") if (self.codex_home / name).exists()}

    def generation(self) -> Path:
        return self.r.generation()

    def db(self) -> Path:
        return self.generation() / "memu.sqlite3"

    def manifest(self) -> dict:
        return self.r.manifest()

    def write_manifest(self, data) -> None:
        (self.generation() / "manifest.json").write_text(data if isinstance(data, str) else json.dumps(data))

    def sql(self, *statements: tuple[str, tuple]) -> None:
        with sqlite3.connect(self.db()) as conn:
            for sql, params in statements:
                conn.execute(sql, params)

    def rows(self, sql: str, params=()) -> list:
        with sqlite3.connect(f"file:{self.db()}?mode=ro", uri=True) as conn:
            return conn.execute(sql, params).fetchall()

    def file_id(self, name: str) -> str:
        return self.rows("SELECT id FROM memu_recall_files WHERE name = ?", (name,))[0][0]

    def installed(self) -> dict:
        return json.loads((self.hook_root / "installed.json").read_text())

    def write_installed(self, data: dict) -> None:
        (self.hook_root / "installed.json").write_text(json.dumps(data))

    def codex_shim(self, script: str) -> Path:
        """A codex stand-in recorded in installed.json; `script` is the sh body, with the real codex as $REAL."""
        shim = self.base / "shims" / "codex"
        shim.parent.mkdir(exist_ok=True)
        shim.write_text(f"#!/bin/sh\nREAL={CODEX}\n{script}\n")
        shim.chmod(0o755)
        self.write_installed({**self.installed(), "codex": str(shim)})
        return shim

    def hook_run(self, prompt: str = "persimmon", session: str = "s1") -> dict | None:
        """One prompt event through the installed hook, returning the parsed hookSpecificOutput or None."""
        event = {"cwd": "/", "hook_event_name": "UserPromptSubmit", "model": "gpt", "permission_mode": "default", "prompt": prompt, "session_id": session, "transcript_path": "/t", "turn_id": "t"}
        proc = subprocess.run([str(self.venv / "bin" / "python"), "-I", str(self.version / "codex_prompt_hook.py"), "silex-memory-hook=1"], input=json.dumps(event).encode(), capture_output=True, env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}, timeout=60)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.decode("utf-8")) if proc.stdout else None

    def hook_context(self, **kwargs) -> str:
        out = self.hook_run(**kwargs)
        return out["hookSpecificOutput"]["additionalContext"] if out else ""


def skill_doc(description="A skill", body="# Skill body"):
    return doc(description=description, body=body)
