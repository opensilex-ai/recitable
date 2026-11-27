"""push_hook.py under a fake shim: raw prompt, banner, cell log and output shape."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_dir(tmp_path: Path) -> Path:
    run = tmp_path / "run-testnonce"
    (run / "bin").mkdir(parents=True)
    shutil.copy2(ROOT / "probes" / "c1" / "push_hook.py", run / "push_hook.py")
    block = (ROOT / "memsync" / "config" / "claude-block.md").read_text().replace("memu-claude-code retrieve", f"{run / 'bin' / 'memu-claude-code'} retrieve")
    (run / "block.md").write_text(block)
    (run / "hook.log").write_text("")
    shim = run / "bin" / "memu-claude-code"
    shim.write_text(
        '#!/bin/bash\n'
        'printf \'%s %s\\n\' "${C1_CELL:-}" "$*" >> "$(cd "$(dirname "$0")/.." && pwd)/shim.log"\n'
        'printf \'{"hits": [{"description": "memory/silex-probe-c1-testnonce-r01 @ abc · source: c1"}]}\\n\'\n')
    shim.chmod(0o755)
    return run


def test_hook_uses_raw_prompt_and_emits_banner_plus_retrieve(tmp_path):
    run = _run_dir(tmp_path)
    prompt = "what is my NAS?\nkeep this exact text"
    event = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": prompt})
    env = {**os.environ, "C1_CELL": "t01-H-0"}
    proc = subprocess.run([sys.executable, str(run / "push_hook.py")], input=event, text=True,
                          capture_output=True, env=env, check=True)
    data = json.loads(proc.stdout)
    out = data["hookSpecificOutput"]
    assert set(data) == {"hookSpecificOutput"}
    assert out["hookEventName"] == "UserPromptSubmit"
    banner = next(line.strip() for line in (run / "block.md").read_text().splitlines()
                  if line.strip() and not line.startswith("#"))
    assert out["additionalContext"] == banner + "\n" + (
        '{"hits": [{"description": "memory/silex-probe-c1-testnonce-r01 @ abc · source: c1"}]}\n')
    assert (run / "hook.log").read_text() == "t01-H-0 a1\nt01-H-0 a1 OK\n"
    log = (run / "shim.log").read_text()
    assert log.startswith("t01-H-0 retrieve ")
    assert prompt in log


def test_hook_retrieve_failure_logs_fail_and_has_no_success_context(tmp_path):
    import json as _json
    run = _run_dir(tmp_path)
    (run / "bin" / "memu-claude-code").write_text("#!/bin/bash\nexit 1\n")
    (run / "bin" / "memu-claude-code").chmod(0o755)
    event = _json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "x"})
    env = {**os.environ, "C1_CELL": "t01-H-0"}
    proc = subprocess.run([sys.executable, str(run / "push_hook.py")], input=event, text=True,
                          capture_output=True, env=env)
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "t01-H-0 a1 FAIL" in (run / "hook.log").read_text()


def test_hook_empty_stdout_is_a_failure(tmp_path):
    run = _run_dir(tmp_path)
    (run / "bin" / "memu-claude-code").write_text("#!/bin/bash\nexit 0\n")
    (run / "bin" / "memu-claude-code").chmod(0o755)
    event = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "x"})
    env = {**os.environ, "C1_CELL": "t01-H-0"}
    proc = subprocess.run([sys.executable, str(run / "push_hook.py")], input=event, text=True,
                          capture_output=True, env=env)
    assert proc.returncode != 0 and proc.stdout == ""
    assert "t01-H-0 a1 FAIL" in (run / "hook.log").read_text()
