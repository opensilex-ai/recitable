"""guard.py's before/after diff on tmp homes; no real fingerprint and no content."""

from __future__ import annotations

import io
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c1"))

import guard  # noqa: E402


def _home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    claude = home / ".claude"
    (claude / "skills" / "memu-retrieve" / "nested").mkdir(parents=True)
    (claude / "settings.json").write_text('{"setting": true}\n')
    (claude / "CLAUDE.md").write_text("CLAUDE-SECRET\n")
    (claude / "skills" / "memu-retrieve" / "SKILL.md").write_text("skill text\n")
    (claude / "skills" / "memu-retrieve" / "nested" / "extra.txt").write_text("extra\n")
    return home, claude


def test_guard_same_and_changed_names_without_content(tmp_path):
    home, claude = _home(tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    real = lambda: {"real": "same"}
    first = guard.before(run, home, claude, realhome_fn=real)
    assert "claude/settings.json" in first
    assert "claude/skills/memu-retrieve/nested/extra.txt" in first
    assert os.stat(run / "guard.json").st_mode & 0o777 == 0o600
    out = io.StringIO()
    with redirect_stdout(out):
        assert guard.after(run, home, claude, realhome_fn=real) == 0
    assert out.getvalue().strip() == ""

    (claude / "CLAUDE.md").write_text("CHANGED-CONTENT\n")
    out = io.StringIO()
    with redirect_stdout(out):
        assert guard.after(run, home, claude, realhome_fn=real) == 1
    text = out.getvalue()
    assert "claude/CLAUDE.md" in text
    assert "CHANGED-CONTENT" not in text
    assert "CLAUDE-SECRET" not in text


def test_guard_detects_a_realhome_change(tmp_path):
    home, claude = _home(tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    state = {"real": "a"}
    guard.before(run, home, claude, realhome_fn=lambda: dict(state))
    state["real"] = "b"
    out = io.StringIO()
    with redirect_stdout(out):
        assert guard.after(run, home, claude, realhome_fn=lambda: dict(state)) == 1
    assert "real" in out.getvalue()
