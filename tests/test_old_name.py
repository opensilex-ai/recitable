"""The project was renamed from orca-memory to silex-memory on 2026-11-26. `orca` may appear in a tracked file outside
logs/ only where it names the Orca app, or where old installs and old transcripts are read on purpose."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Files whose subject is the old name.
WHOLE_FILES = {"memsync/legacy.py", "tests/test_legacy.py", "tests/test_old_name.py"}

# Readers of data written before the rename, and the upgrade note: one line each, matched by how it starts.
LEGACY_LINES = {
    "README.md": "**Upgrading a Mac that was set up as orca-memory.**",
    "memsync/capture/transcripts.py": '("<!-- orca-memory:begin -->", "<!-- orca-memory:end -->"))',
    "memsync/codex.py": 'LEGACY_MARKER = "orca-memory-hook=1"',
    "memsync/evolve/usage.py": r'_TAG = re.compile(r"\[(?:silex|orca)-memory (memory|skill)/([a-z0-9][a-z0-9-]{0,63}) @ ")',
    "memsync/records.py": 'TAG_OPENS = (TAG_OPEN, "[orca-memory")',
}

# Probes that drive the Orca app through its `orca` CLI say `orca` throughout; only the project's own tokens are refused.
ORCA_APP_FILES = {"probes/p_orca_claude.sh", "probes/p_orca_codex.sh", "tests/test_p_orca_codex.py"}
PROJECT_TOKENS = re.compile(r"orca[-_]memory|\.memu/orca|/ \"orca\"|orca-(probe|capture|verify|evolve-card|c1|c2)|ORCA_CAPTURE", re.IGNORECASE)

# The Orca app, its CLI, its fleet skill and the probes that drive it. Each alternative is removed from a line before
# the line is searched for what is left.
ORCA_APP = re.compile(
    r"p_orca_(claude|codex)|orca_call|ORCA_CALL_TIMEOUT|ORCA_STUB|ORCA_HOOKS_JSON|orca[-_]shaped|orca-agent-fleet|orca-fleet"
    r"|orca-cli|`orca repo add`|/usr/local/bin/orca|Resources/bin/orca|\bOrca\b(?![- ]?[Mm]emory)|\"ORCA_\"|\"ORCA_X\""
    r"|ORCA_MEMU_PLAN|/Users/x/\.orca/sec|-Users-x--orca-secret"
)


def test_the_old_project_name_is_gone_outside_the_places_that_read_it_on_purpose():
    names = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                           capture_output=True, check=True).stdout.decode().split("\0")
    left = []
    for name in filter(None, names):
        path = ROOT / name
        if name.startswith("logs/"):
            continue
        if re.search("orca", ORCA_APP.sub("", name), re.IGNORECASE):
            left.append(f"{name}: file name")
        if name in WHOLE_FILES or path.is_symlink() or not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(lines, 1):
            if name in LEGACY_LINES and line.strip().startswith(LEGACY_LINES[name]):
                continue
            pattern = PROJECT_TOKENS if name in ORCA_APP_FILES else re.compile("orca", re.IGNORECASE)
            if pattern.search(ORCA_APP.sub("", line)):
                left.append(f"{name}:{number}: {line.strip()[:160]}")
    assert left == []
