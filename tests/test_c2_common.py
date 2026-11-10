"""Preconditions, provenance, private modes and the fixed failure label."""

from __future__ import annotations

import fcntl
import io
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import common  # noqa: E402

SENTINEL = "SENTINEL-c2-7f3a9e"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "tracked.txt").write_text("one\n")
    for name in ("probes", "memsync", "config", "bin"):
        (repo / name).mkdir()
        (repo / name / "marker").write_text(name + "\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "realhome_guard.py").write_text("guard\n")
    git = ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "one"], check=True)
    return repo


def test_top_level_never_prints_the_exception_message():
    def explode():
        raise RuntimeError(f"the turn said {SENTINEL} and must not be printed")

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = common.top_level(explode)
    assert code == 1
    assert SENTINEL not in out.getvalue() + err.getvalue()
    assert "FAIL RuntimeError" in out.getvalue()


def test_count_only_printer_drops_failure_message_and_prints_fixed_label():
    out = io.StringIO()
    with redirect_stdout(out):
        common.out(f"capture: FAIL the turn said {SENTINEL}")
        common.out("capture: ok; candidates 1")
    text = out.getvalue()
    assert SENTINEL not in text
    assert "capture: FAIL\n" in text
    assert "capture: ok;" in text


def test_preconditions_record_commit_and_refuse_dirty_tracked_and_untracked(tmp_path):
    repo = _repo(tmp_path)
    c2, cap = tmp_path / "c2", tmp_path / "capture"
    prov = common.preconditions(c2, cap, launchctl_list=lambda: "", repo=repo)
    assert len(prov["commit"]) == 40 and prov["dirty"] is False
    (repo / "tracked.txt").write_text("two\n")
    with pytest.raises(common.C2Error):
        common.preconditions(c2, cap, launchctl_list=lambda: "", repo=repo)
    (repo / "tracked.txt").write_text("one\n")
    (repo / "untracked.txt").write_text("x\n")
    with pytest.raises(common.C2Error):
        common.preconditions(c2, cap, launchctl_list=lambda: "", repo=repo)


def test_preconditions_refuse_loaded_agent_and_busy_lock(tmp_path):
    repo = _repo(tmp_path)
    c2, cap = tmp_path / "c2", tmp_path / "capture"
    with pytest.raises(common.C2Error):
        common.preconditions(c2, cap, launchctl_list=lambda: common.LABEL, repo=repo)
    cap.mkdir()
    lock = cap / "run.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(common.C2Error):
            common.preconditions(c2, cap, launchctl_list=lambda: "", repo=repo)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_preconditions_refuse_a_busy_arm_lock(tmp_path):
    repo = _repo(tmp_path)
    c2, cap = tmp_path / "c2", tmp_path / "capture"
    arm = c2 / "arm-current-a" / "capture"
    arm.mkdir(parents=True)
    lock = arm / "run.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(common.C2Error):
            common.preconditions(c2, cap, launchctl_list=lambda: "", repo=repo)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_arm_settings_are_under_the_c2_root_and_fixed_port(tmp_path):
    c2 = tmp_path / "c2"
    settings = common.arm_settings(c2, "tight")
    common.assert_arm(settings, c2)
    assert settings.port == common.PORT
    assert Path(settings.state).resolve().is_relative_to(c2.resolve())


def test_private_write_modes(tmp_path):
    path = tmp_path / "nested" / "x.json"
    common.write_json(path, {"a": 1})
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_realhome_guard_difference_fails_without_printing_values():
    with pytest.raises(common.C2Error):
        common.assert_realhome_unchanged({"a": "one"}, {"a": "two"})


def test_ensure_private_dir_creates_and_chmods_every_level(tmp_path):
    c2 = tmp_path / "orca-c2"
    common.ensure_private_dir(c2, c2)
    deep = c2 / "a" / "b" / "c"
    common.ensure_private_dir(deep, c2)
    for level in (c2, c2 / "a", c2 / "a" / "b", deep):
        assert level.is_dir() and level.stat().st_mode & 0o777 == 0o700


def test_code_identity_ignores_docs_but_changes_with_probes(tmp_path):
    repo = _repo(tmp_path)
    first = common.code_identity(repo)
    (repo / "logs").mkdir()
    (repo / "logs" / "report.md").write_text("report\n")
    git = ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "docs"], check=True)
    assert common.code_identity(repo) == first
    (repo / "probes" / "new.py").write_text("x = 1\n")
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "probes"], check=True)
    assert common.code_identity(repo) != first
    assert common.git_provenance(repo)["code_identity"] == common.code_identity(repo)


def test_ensure_private_dir_does_not_chmod_a_preexisting_root(tmp_path):
    root = tmp_path / "home" / ".memu"
    root.mkdir(parents=True)
    root.chmod(0o755)
    child = root / "orca-c2-pilot-x"
    common.ensure_private_dir(child, root)
    assert root.stat().st_mode & 0o777 == 0o755
    assert child.stat().st_mode & 0o777 == 0o700
