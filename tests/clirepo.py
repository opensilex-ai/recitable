"""A throwaway memsync checkout for CLI tests: the package copied into a git repo with records, a temporary HOME
whose config.env names an in-process fake embedding endpoint, and the fake memU venv on MEMSYNC_MEMU."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import fake_embed
import memsync
from memsync import embedding

ROOT = Path(__file__).resolve().parents[1]


def command_for(tool: Path) -> str:
    """What a test child running `sys.executable -m memsync` from the checkout at `tool` prints for `memsync.command()`.

    The child classifies its install from the interpreter, which it shares with the test. Under `uv run` in a
    checkout whose `.venv` has a `memsync` entry point, that is the bare name and not the source-tree form."""
    with mock.patch.object(memsync, "TOOL", Path(tool)):
        return memsync.command()


DROPPED = ("MEMU_CONFIG_ENV", "MEMSYNC_STATE", "MEMSYNC_MEMU", *embedding.PINNED_KEYS)


def doc(description="Favourite fruit", source="machine-a", body="Persimmon."):
    return f"---\ndescription: {description}\nsource: {source}\n---\n{body}\n"


class CliRepo:
    def __init__(self, records: dict[str, str] | None = None, rebuild: bool = True, remote: bool = False):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.repo = self.base / "repo"
        self.repo.mkdir()
        shutil.copytree(ROOT / "memsync", self.repo / "memsync", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "tests" / "fake_memu", self.repo / "tests" / "fake_memu")
        for name, body in ({"fruit": doc()} if records is None else records).items():
            self.write(name, body)
        self.home = self.base / "home"
        self.state = self.home / ".memu" / "silex"
        self.control = self.base / "embed"
        self.server = fake_embed.serve(self.control)
        (self.home / ".memu").mkdir(parents=True)
        self.config_env = self.home / ".memu" / "config.env"
        self.config_env.write_text(fake_embed.config_env_text(fake_embed.base_url(self.control), db=str(self.state / "current" / "memu.sqlite3")))
        self.memu = self.repo / "tests" / "fake_memu" / "bin" / "memu"
        self.env = {
            **{k: v for k, v in os.environ.items() if k not in DROPPED},
            "HOME": str(self.home),
            "MEMSYNC_MEMU": str(self.memu),
            "GIT_CONFIG_GLOBAL": str(self.base / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        (self.base / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
        self.state.mkdir(parents=True)
        (self.state / "store.json").write_text(json.dumps({"path": str(self.repo)}))
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "seed")
        if remote:
            self.remote = self.base / "remote.git"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True, env=self.env)
            self.git("remote", "add", "origin", str(self.remote))
            self.git("push", "-q", "origin", "main")
        if rebuild:
            result = self.memsync("rebuild")
            assert result.returncode == 0, result.stderr

    def stop_endpoint(self):
        """Stop the fake endpoint and close its port, so a client gets a refused connection, not a hang."""
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def close(self):
        self.stop_endpoint()
        self.tmp.cleanup()

    def write(self, name: str, body: str, track: str = "memory") -> Path:
        path = self.repo / track / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return path

    def git(self, *args, check=True):
        proc = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, env=self.env)
        if check and proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {proc.stderr or proc.stdout}")
        return proc

    def memsync(self, *args, stdin="", env=None, timeout=120):
        return subprocess.run([sys.executable, "-m", "memsync", *args], cwd=self.repo, env={**self.env, **(env or {})}, input=stdin, capture_output=True, text=True, timeout=timeout)

    def current(self) -> str:
        return os.readlink(self.state / "current")

    def generation(self) -> Path:
        return self.state / self.current()

    def manifest(self) -> dict:
        return json.loads((self.generation() / "manifest.json").read_text())
