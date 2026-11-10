"""setup.sh on a clean tmp checkout: seeding, nonce, shim, smoke and config."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "probes" / "c1" / "setup.sh"
NONCE = "testnonce"


def _clean_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy2(ROOT / ".gitignore", repo / ".gitignore")
    shutil.copytree(ROOT / "memsync", repo / "memsync")
    shutil.copytree(ROOT / "bin", repo / "bin")
    for cache in repo.rglob("__pycache__"):
        shutil.rmtree(cache)
    (repo / "config").mkdir()
    for name in ("memu_schema.json", "claude-block.md"):
        shutil.copy2(ROOT / "config" / name, repo / "config" / name)
    (repo / "probes" / "c1").mkdir(parents=True)
    for name in ("tasks.json", "distractors.json", "instructions-S.md", "instructions-H.md",
                 "push_hook.py", "claude.sb"):
        shutil.copy2(ROOT / "probes" / "c1" / name, repo / "probes" / "c1" / name)
    (repo / "probes" / "c2").mkdir()
    shutil.copy2(ROOT / "probes" / "c2" / "common.py", repo / "probes" / "c2" / "common.py")
    (repo / "tests").mkdir()
    shutil.copy2(ROOT / "tests" / "realhome_guard.py", repo / "tests" / "realhome_guard.py")
    git = ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "seed"], check=True)
    return repo


def _fake_memu(tmp_path: Path) -> Path:
    keys = [f"r{i:02d}" for i in range(1, 37)]
    fake = tmp_path / "real-memu"
    tags = ",".join('{"description": "[orca-memory memory/orca-probe-c1-%s-%s @ abc · source: probe]"}' % (NONCE, key)
                   for key in keys)
    fake.write_text('#!/bin/bash\nprintf \'{"hits": [' + tags + ']}\\n\'\n')
    fake.chmod(0o755)
    return fake


def _fake_rebuild(tmp_path: Path) -> Path:
    fake = tmp_path / "rebuild"
    fake.write_text('''#!/bin/bash
set -eu
mkdir -p "$RUN/state/current"
/usr/bin/python3 - "$RUN/state/current/manifest.json" <<'PYX'
import json, sys
records = [["memory", f"orca-probe-c1-x-r{j:02d}"] for j in range(1, 101)]
json.dump({"records": records}, open(sys.argv[1], "w"))
PYX
''')
    fake.chmod(0o755)
    return fake


def _fake_claude(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    claude = home / ".local" / "share" / "claude" / "versions" / "2.1.318"
    claude.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\nprintf '%s\\n' '2.1.318'\nexit 0\n")
    claude.chmod(0o755)
    return home, claude


def _run_setup(tmp_path: Path, *, fake_mode: bool) -> Path:
    root = tmp_path / "orca-c1"
    config = tmp_path / "config.env"
    config.write_text("MEMU_MEMORY_MODE=local\n")
    skill = tmp_path / "SKILL.md"
    skill.write_text("# real skill\n\nRun `memu-claude-code retrieve \"x\"` now.\nKeep this line.\n")
    (root / "claude-config").mkdir(parents=True)
    (root / "claude-config" / ".claude.json").write_text('{"logged_in": true}\n')
    home, claude = _fake_claude(tmp_path)
    env = {**os.environ, "HOME": str(home), "C1_ROOT": str(root),
           "C1_SETUP_FAKE": "1" if fake_mode else "0",
           "C1_CLAUDE_BIN": str(claude),
           "C1_MEMU_CLAUDE_CODE": str(_fake_memu(tmp_path)),
           "C1_CONFIG_ENV_SOURCE": str(config), "C1_SKILL_SOURCE": str(skill),
           "C1_REPO": str(_clean_repo(tmp_path))}
    if not fake_mode:
        env["C1_MEMSYNC_REBUILD"] = str(_fake_rebuild(tmp_path))
    subprocess.run(["bash", str(SETUP), NONCE], env=env, check=True, capture_output=True, text=True)
    return root / f"run-{NONCE}"


def test_setup_seeds_nonce_records_instructions_shim_and_config(tmp_path):
    run = _run_setup(tmp_path, fake_mode=True)
    c1 = run.parent
    records = sorted((run / "records" / "memory").glob("*.md"))
    assert len(records) == 100
    assert all(path.name.startswith(f"orca-probe-c1-{NONCE}-") for path in records)
    r01 = (run / "records" / "memory" / f"orca-probe-c1-{NONCE}-r01.md").read_text()
    assert "description: The name of the user's home-lab NAS." in r01
    assert "source: c1-probe-testnonce" in r01
    assert f"nas-heather-{NONCE}" in r01
    assert "{nonce}" not in r01
    r09 = (run / "records" / "memory" / f"orca-probe-c1-{NONCE}-r09.md").read_text()
    assert f"Archive-Orchid-{NONCE}" in r09
    log = subprocess.run(["git", "-C", str(run / "records"), "log", "-1", "--format=%h"], capture_output=True, text=True, check=True)
    assert log.stdout.strip()
    provenance = json.loads((run / "provenance.json").read_text())
    assert provenance["commit"] and provenance["code_identity"]
    assert (run / "claude-bin").read_text().strip()

    source = (run / "instructions-S.md").read_text()
    target = (run / "instructions-H.md").read_text()
    shim = str(run / "bin" / "memu-claude-code")
    assert str(run / "records") in source and shim in source
    assert f"{shim} retrieve" in source
    assert "`memu-claude-code retrieve`" not in source
    assert "Before answering, use the `memu-retrieve` skill" in source
    assert "Before answering, use the `memu-retrieve` skill" not in target

    skill = (c1 / "claude-config" / "skills" / "memu-retrieve" / "SKILL.md").read_text()
    assert "`memu-claude-code retrieve`" not in skill and f"{shim} retrieve" in skill and "Keep this line." in skill
    settings = json.loads((c1 / "claude-config" / "settings.json").read_text())
    assert settings["hooks"] == {} and settings["plugins"] == [] and settings["autoMemoryEnabled"] is False
    assert json.loads((c1 / "claude-config" / ".claude.json").read_text()) == {"logged_in": True}
    hooks = json.loads((run / "hook-settings.json").read_text())
    command = hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert command.startswith("/usr/bin/python3 ") and str(run / "push_hook.py") in command
    block = (run / "block.md").read_text()
    assert f"{shim} retrieve" in block

    shim_path = run / "bin" / "memu-claude-code"
    assert os.access(shim_path, os.X_OK)
    env = {**os.environ, "C1_CELL": "abc"}
    proc = subprocess.run([str(shim_path), "retrieve", "hello world"], env=env, capture_output=True, text=True, check=True)
    log = (run / "shim.log").read_text()
    assert "abc a1 retrieve hello world" in log and "abc a1 rc=0" in log
    assert list((run / "retrieve").glob("abc-a1-*-1.json"))
    assert next((run / "retrieve").glob("abc-a1-*-1.json")).read_text() == proc.stdout
    assert (run / "home" / ".memu" / "config.env").read_text() == "MEMU_MEMORY_MODE=local\n"


def test_non_fake_setup_runs_rebuild_and_smoke(tmp_path):
    run = _run_setup(tmp_path, fake_mode=False)
    assert (run / "state" / "current" / "manifest.json").is_file()
    assert len(list((run / "retrieve").glob("smoke-*.json"))) == 36


def test_setup_refuses_a_skill_without_the_shim_or_with_a_bare_command(tmp_path):
    root = tmp_path / "orca-c1"
    root.mkdir()
    config = tmp_path / "config.env"
    config.write_text("MEMU_MEMORY_MODE=local\n")
    skill = tmp_path / "SKILL.md"
    skill.write_text("Run `memu-claude-code retrieve \"x\"` and then memu-claude-code directly.\n")
    home, claude = _fake_claude(tmp_path)
    env = {**os.environ, "HOME": str(home), "C1_ROOT": str(root), "C1_SETUP_FAKE": "1",
           "C1_CLAUDE_BIN": str(claude),
           "C1_MEMU_CLAUDE_CODE": str(_fake_memu(tmp_path)),
           "C1_CONFIG_ENV_SOURCE": str(config), "C1_SKILL_SOURCE": str(skill),
           "C1_REPO": str(_clean_repo(tmp_path))}
    proc = subprocess.run(["bash", str(SETUP), NONCE], env=env, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "bare memu-claude-code" in proc.stderr or "bare memu-claude-code" in proc.stdout


def test_setup_refuses_dirty_tracked_and_untracked_checkouts(tmp_path):
    repo = _clean_repo(tmp_path)
    root = tmp_path / "orca-c1"
    config = tmp_path / "config.env"
    config.write_text("MEMU_MEMORY_MODE=local\n")
    skill = tmp_path / "SKILL.md"
    skill.write_text("Run `memu-claude-code retrieve \"x\"` now.\n")
    env = {**os.environ, "C1_ROOT": str(root), "C1_SETUP_FAKE": "1",
           "C1_MEMU_CLAUDE_CODE": str(_fake_memu(tmp_path)),
           "C1_CONFIG_ENV_SOURCE": str(config), "C1_SKILL_SOURCE": str(skill),
           "C1_REPO": str(repo)}
    for name, content in (("tracked.txt", "dirty\n"), ("untracked.txt", "new\n")):
        target = repo / name
        target.write_text(content)
        proc = subprocess.run(["bash", str(SETUP), NONCE], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        target.unlink()


def test_setup_refuses_a_claude_binary_the_profile_does_not_allow(tmp_path):
    root = tmp_path / "orca-c1"
    root.mkdir()
    config = tmp_path / "config.env"
    config.write_text("MEMU_MEMORY_MODE=local\n")
    skill = tmp_path / "SKILL.md"
    skill.write_text("Run `memu-claude-code retrieve \"x\"` now.\n")
    fake = tmp_path / "not-allowed-claude"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    home, _allowed = _fake_claude(tmp_path)
    env = {**os.environ, "HOME": str(home), "C1_ROOT": str(root), "C1_SETUP_FAKE": "1",
           "C1_CLAUDE_BIN": str(fake), "C1_MEMU_CLAUDE_CODE": str(_fake_memu(tmp_path)),
           "C1_CONFIG_ENV_SOURCE": str(config), "C1_SKILL_SOURCE": str(skill),
           "C1_REPO": str(_clean_repo(tmp_path))}
    proc = subprocess.run(["bash", str(SETUP), NONCE], env=env, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "claude.sb does not allow" in proc.stderr


def test_skip_claude_exec_is_ignored_outside_fake_mode(tmp_path):
    root = tmp_path / "orca-c1"
    root.mkdir()
    config = tmp_path / "config.env"
    config.write_text("MEMU_MEMORY_MODE=local\n")
    skill = tmp_path / "SKILL.md"
    skill.write_text("Run `memu-claude-code retrieve \"x\"` now.\n")
    fake = tmp_path / "not-allowed-claude"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    home, _allowed = _fake_claude(tmp_path)
    env = {**os.environ, "HOME": str(home), "C1_ROOT": str(root), "C1_SETUP_FAKE": "0",
           "C1_SKIP_CLAUDE_EXEC": "1", "C1_CLAUDE_BIN": str(fake),
           "C1_MEMU_CLAUDE_CODE": str(_fake_memu(tmp_path)),
           "C1_CONFIG_ENV_SOURCE": str(config), "C1_SKILL_SOURCE": str(skill),
           "C1_REPO": str(_clean_repo(tmp_path))}
    proc = subprocess.run(["bash", str(SETUP), NONCE], env=env, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "claude.sb does not allow" in proc.stderr
