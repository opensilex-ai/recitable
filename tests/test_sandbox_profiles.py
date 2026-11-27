"""The C1 and C2 sandbox profiles deny reads and writes across $HOME and the temp roots, and allow back only their own dirs (plan 2026-11-04)."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sandbox-exec"), reason="macOS sandbox-exec only")

REPO = Path(__file__).resolve().parents[1]
HOME = Path(os.path.realpath(Path.home()))
MEMU = HOME / ".memu"


def run(profile: str, params: dict[str, Path], *argv: str) -> subprocess.CompletedProcess:
    args = ["sandbox-exec"]
    for key, value in params.items():
        args += ["-D", f"{key}={value}"]
    return subprocess.run([*args, "-f", str(REPO / profile), *argv], capture_output=True, text=True, timeout=30)


@pytest.fixture
def scratch_dirs():
    made: list[Path] = []
    parents: list[Path] = []

    def make(parent: Path) -> Path:
        if not parent.exists():
            parents.append(parent)
        parent.mkdir(parents=True, exist_ok=True)
        path = parent / f"sbtest-{secrets.token_hex(6)}"
        path.mkdir()
        made.append(path)
        (path / "sentinel.txt").write_text("SENTINEL\n")
        return path

    yield make
    for path in made:
        shutil.rmtree(path, ignore_errors=True)
    for parent in reversed(parents):
        shutil.rmtree(parent, ignore_errors=True)


def c1_params(c1: Path) -> dict[str, Path]:
    return {"HOME_DIR": HOME, "MEMU_DIR": MEMU, "C1_DIR": c1}


def test_claude_profile(scratch_dirs):
    c1 = scratch_dirs(MEMU / "silex-c1-test")
    params = c1_params(c1)
    assert run("probes/c1/claude.sb", params, "/bin/cat", str(c1 / "sentinel.txt")).stdout == "SENTINEL\n"
    assert run("probes/c1/claude.sb", params, "/usr/bin/touch", str(c1 / "written")).returncode == 0
    for parent in (HOME / ".claude", HOME / ".codex", HOME / ".local/share/opencode", HOME / ".config", HOME / "Library/Caches",
                   MEMU, HOME / "workplace", Path("/private/tmp")):
        denied = scratch_dirs(parent)
        result = run("probes/c1/claude.sb", params, "/bin/cat", str(denied / "sentinel.txt"))
        assert result.returncode != 0 and "SENTINEL" not in result.stdout, parent
        assert run("probes/c1/claude.sb", params, "/usr/bin/touch", str(denied / "w")).returncode != 0, parent
    if (HOME / ".ssh").is_dir():
        assert run("probes/c1/claude.sb", params, "/bin/ls", str(HOME / ".ssh")).returncode != 0
    assert run("probes/c1/claude.sb", params, "/usr/bin/touch", str(HOME / ".local/share/claude" / f"x-{secrets.token_hex(4)}")).returncode != 0
    login_keychain = HOME / "Library/Keychains/login.keychain-db"
    if login_keychain.exists():
        assert str(login_keychain) in run("probes/c1/claude.sb", params, "/usr/bin/security", "list-keychains").stdout
    assert run("probes/c1/claude.sb", params, "/bin/ls", str(HOME / "Library/Preferences")).returncode != 0
    claude = HOME / ".local/bin/claude"
    if claude.exists():
        assert run("probes/c1/claude.sb", params, str(claude), "--version").returncode == 0


def test_judge_profile(scratch_dirs):
    c2 = MEMU / "silex-c2-test"
    codex_home = scratch_dirs(c2)
    run_dir = scratch_dirs(c2 / "judge")
    batch = scratch_dirs(run_dir)
    old_batch = scratch_dirs(run_dir)
    params = {"HOME_DIR": HOME, "MEMU_DIR": MEMU, "C2_DIR": c2, "CODEX_HOME_DIR": codex_home, "RUN_DIR": run_dir,
              "BATCH_DIR": batch}
    assert run("probes/c2/judge.sb", params, "/bin/sh", "-c", f"cd '{batch}' && /bin/pwd").stdout.strip() == str(batch)
    assert run("probes/c2/judge.sb", params, "/bin/cat", str(batch / "sentinel.txt")).stdout == "SENTINEL\n"
    assert run("probes/c2/judge.sb", params, "/bin/cat", str(codex_home / "sentinel.txt")).stdout == "SENTINEL\n"
    assert run("probes/c2/judge.sb", params, "/usr/bin/touch", str(batch / "written")).returncode == 0
    for denied in (old_batch, scratch_dirs(MEMU), scratch_dirs(HOME / ".codex"), scratch_dirs(Path("/private/tmp"))):
        result = run("probes/c2/judge.sb", params, "/bin/cat", str(denied / "sentinel.txt"))
        assert result.returncode != 0 and "SENTINEL" not in result.stdout, denied
        assert run("probes/c2/judge.sb", params, "/usr/bin/touch", str(denied / "w")).returncode != 0, denied
