"""Fixtures for the installer, status and setup tests: a temporary home with its own Codex home, a fixture memU venv
(a real interpreter, the fake memu binaries and a direct_url.json), and the real `codex` on a temporary CODEX_HOME."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import fake_embed
import hookdir
from hookdir import installer
from memsync import codex as cx

ROOT = Path(__file__).resolve().parents[1]
FAKE_BIN = ROOT / "tests" / "fake_memu" / "bin"
MEMU_COMMIT = hookdir.MEMU_COMMIT
CODEX = shutil.which("codex") or "/opt/homebrew/bin/codex"
ORCA_HOOKS_JSON = {
    "hooks": {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/usr/bin/true orca-shaped-entry", "timeout": 5}]}]
    }
}


def make_venv(path: Path, commit: str | None = MEMU_COMMIT, python: str = sys.executable) -> Path:
    """A real venv (so `-I` keeps its site-packages and purelib lies inside it) holding the fake memU binaries."""
    subprocess.run([python, "-m", "venv", "--without-pip", str(path)], check=True, capture_output=True)
    interpreter = str(path / "bin" / "python")
    for name in ("memu", "memu-codex", "memu-claude-code"):
        text = (FAKE_BIN / name).read_text(encoding="utf-8").split("\n", 1)[1]
        target = path / "bin" / name
        target.write_text(f"#!{interpreter}\n{text}", encoding="utf-8")
        target.chmod(0o755)
    purelib = subprocess.run([interpreter, "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"], capture_output=True, text=True, check=True).stdout.strip()
    dist = Path(purelib) / "memu_cli-0.0.dist-info"
    dist.mkdir(parents=True)
    data = {"url": "https://github.com/NevaMind-AI/memU"}
    if commit:
        data["vcs_info"] = {"vcs": "git", "commit_id": commit}
    (dist / "direct_url.json").write_text(json.dumps(data))
    return path


class CodexFixture:
    def __init__(self, test, config_toml: str | None = "", hooks_json: dict | None = None, config_env: str | None = None, embed: bool = False, commit: str | None = MEMU_COMMIT, home_name: str = "home"):
        self.test = test
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.cleanup)
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / home_name
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        (self.home / ".memu").mkdir()
        self.state = self.home / ".memu" / "silex"
        self.hook_root = self.home / ".memu" / "codex-hook"
        self.venv = make_venv(self.base / "uv-tools" / "memu-cli", commit)
        self.control = self.base / "embed"
        self.server = fake_embed.serve(self.control) if embed else None
        self.base_url = fake_embed.base_url(self.control) if embed else "http://localhost:11434/v1"
        self.config_env = self.home / ".memu" / "config.env"
        if config_env is None:
            config_env = fake_embed.config_env_text(self.base_url, db=str(self.state / "current" / "memu.sqlite3"))
        if config_env:
            self.config_env.write_text(config_env)
        if config_toml is not None:
            (self.codex_home / "config.toml").write_text(config_toml)
        if hooks_json is not None:
            (self.codex_home / "hooks.json").write_text(json.dumps(hooks_json, indent=2) + "\n")
        self.repo = ROOT

    def cleanup(self):
        if self.server:
            self.server.shutdown()
        for path in self.base.rglob("*"):
            if not path.is_symlink():
                try:
                    path.chmod(0o700 if path.is_dir() else 0o600)
                except OSError:
                    pass
        self.tmp.cleanup()

    def install(self, checkpoint=None, codex_home=None, home=None, repo=None):
        return installer.install(home or self.home, codex_home or self.codex_home, repo or self.repo, CODEX, self.venv, checkpoint)

    def config(self) -> dict:
        path = self.codex_home / "config.toml"
        return tomllib.loads(path.read_text()) if path.exists() else {}

    def app_server(self) -> cx.AppServer:
        return cx.AppServer(CODEX, self.codex_home, self.home)

    def hooks_list(self) -> list[dict]:
        with self.app_server() as server:
            return cx.hook_entries(server.request("hooks/list", {"cwds": [str(self.home)]}))

    def ours(self) -> list[dict]:
        return [h for h in self.hooks_list() if cx.is_ours(h.get("command"))]

    def installed(self) -> dict:
        return json.loads((self.hook_root / "installed.json").read_text())

    def versions(self) -> list[Path]:
        return sorted(self.hook_root.glob("v-*")) if self.hook_root.exists() else []

    def files(self) -> dict[str, bytes]:
        """The bytes of every file under the Codex home that an installer or status run must not change."""
        return {name: (self.codex_home / name).read_bytes() for name in ("config.toml", "hooks.json", "AGENTS.md") if (self.codex_home / name).exists()}


def user_version(server: cx.AppServer) -> str:
    return cx.user_layer(server.request("config/read", {"includeLayers": True}))["version"]


def write_key(server: cx.AppServer, key_path: str, value, strategy: str = "upsert") -> dict:
    return server.request("config/batchWrite", {"edits": [{"keyPath": key_path, "value": value, "mergeStrategy": strategy}], "expectedVersion": user_version(server)})
