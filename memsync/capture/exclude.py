"""Projects that capture, evolve and seed never read: `<state>/capture-exclude`, one absolute path or glob per line.

Every comparison is casefolded and every pattern is normalised here, so the matchers stay pure. A literal pattern
also keeps its realpath, because the hosts record the physical cwd.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from .. import EXIT_INVALID, MemsyncError

FILE_NAME = "capture-exclude"

_GLOB = re.compile(r"[*?\[]")
_NOT_ENCODED = re.compile(r"[^A-Za-z0-9*?\[\]]")
_NOT_ALNUM = re.compile(r"[^A-Za-z0-9]")


def _invalid(path: Path, why: str) -> MemsyncError:
    return MemsyncError(EXIT_INVALID, f"{path}: {why}")


@dataclass(frozen=True)
class Exclusions:
    patterns: tuple[str, ...] = ()  # as written, for status
    forms: tuple[str, ...] = ()  # normalised and casefolded; a literal pattern's realpath form is among them
    encoded: tuple[str, ...] = ()  # each form as Claude Code would name its project directory, casefolded

    def __bool__(self) -> bool:
        return bool(self.forms)

    def matches(self, cwd: str) -> bool:
        """True when cwd or one of its parents is excluded. No filesystem access."""
        here = os.path.normpath(cwd).casefold()
        while True:
            if any(here == form or fnmatchcase(here, form) for form in self.forms):
                return True
            parent = os.path.dirname(here)
            if parent == here:
                return False
            here = parent

    def matches_project_dir(self, name: str) -> bool:
        """True for a `~/.claude/projects` directory name whose project is excluded.

        Claude Code names the directory after the cwd with every character outside [A-Za-z0-9] turned into `-`.
        That loses information, so this can also match a sibling such as `client-b` for `client`.
        """
        name = _NOT_ALNUM.sub("-", name).casefold()
        return any(fnmatchcase(name, encoded) or fnmatchcase(name, encoded + "-*") for encoded in self.encoded)

    def missing(self) -> tuple[str, ...]:
        """Literal patterns that name nothing on disk: likely typos, for status only."""
        return tuple(p for p, literal in zip(self.patterns, self._literals()) if literal and not os.path.exists(literal))

    def _literals(self) -> tuple[str, ...]:
        return tuple("" if _GLOB.search(p) else p for p in self.patterns)


def load(path: Path, home: Path) -> Exclusions:
    """The exclusions in `path`; none when it does not exist. An unreadable or malformed file is EXIT_INVALID."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise _invalid(path, "is a link to nothing") from None
        return Exclusions()
    except (OSError, UnicodeDecodeError) as error:
        raise _invalid(path, f"cannot be read ({type(error).__name__})") from None
    patterns: list[str] = []
    forms: list[str] = []
    encoded: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "~" or line.startswith("~/"):
            line = str(home) + line[1:]
        if not os.path.isabs(line):
            raise _invalid(path, f"line {number}: a pattern must be an absolute path")
        if "[!" in line:
            raise _invalid(path, f"line {number}: a negated class ([!...]) is not supported")
        pattern = os.path.normpath(line)
        patterns.append(pattern)
        # Encode before casefolding: casefold can change a character Claude Code turned into one `-` (ß to ss).
        for form in dict.fromkeys((pattern,) if _GLOB.search(pattern) else (pattern, os.path.realpath(pattern))):
            forms.append(form.casefold())
            encoded.append(_NOT_ENCODED.sub("-", form).casefold())
    return Exclusions(tuple(patterns), tuple(forms), tuple(encoded))


def for_state(state_dir: Path, home: Path) -> Exclusions:
    return load(Path(state_dir) / FILE_NAME, home)
