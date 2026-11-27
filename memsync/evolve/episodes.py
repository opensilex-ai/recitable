"""Find locally repaired commands, redacting before constructing episodes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from memsync.capture.transcripts import ToolEvent
from memsync.evolve.redact import redact

COMMAND_CHARS = 300
OUTPUT_TAIL = 400
# Redact a margin wider than what is kept, so a secret cut at the margin's edge lies far outside the kept tail.
REDACT_MARGIN = 4000

# Possessive: a nested quantifier here backtracked exponentially on a long word with no `&&` after it.
_SHELL_WORD = r"""(?:[^\s"';&]|'[^']*'|"(?:\\.|[^"\\])*")++"""
_CD = re.compile(r"^cd\s+" + _SHELL_WORD + r"\s*(?:&&|;)\s*")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=" + _SHELL_WORD + r"(?:\s+|$)")
_ENV = re.compile(r"^env\s+")
_UV = re.compile(r"^uv\s+run(?:\s+|$)")


# Bash edits. A successful command that writes a file
# counts as an edit, with the paths it names. Writes to scratch locations are not edits.
SCRATCH = ("/dev/", "/tmp/", "/private/tmp/", "/private/var/folders/", "/var/folders/", "$TMPDIR", "${TMPDIR")
_REDIRECT = re.compile(r"""(?<![0-9&<>])>>?(?!&)\s*(?P<path>"[^"]+"|'[^']+'|[^\s;&|<>()]+)""")
_SED = re.compile(r"""\b(?:sed|gsed)\s+(?:-[A-Za-z]*\s+)*-i(?:\s*''|\s*""|\S*)\s+(?P<rest>[^\n;&|]+)""")
_PERL = re.compile(r"""\bperl\s+-[A-Za-z]*i[A-Za-z]*\S*\s+(?P<rest>[^\n;&|]+)""")
_TEE = re.compile(r"""\btee\s+(?:-a\s+)?(?P<path>"[^"]+"|'[^']+'|[^\s;&|<>]+)""")
_MOVE = re.compile(r"""(?:^|[;&|\n]\s*)(?:mv|cp)\s+(?:-[A-Za-z]+\s+)*(?P<rest>[^\n;&|]+)""")
_PATCH = re.compile(r"""\b(?:git\s+apply|patch\s+-p\d)\b""")
_PY_WRITE = re.compile(r"""\.write_(?:text|bytes)\(|\bopen\(\s*['"][^'"]+['"]\s*,\s*['"][wa]""")
_PY_PATH = re.compile(r"""\b(?:Path|open)\(\s*['"](?P<path>[^'"]+)['"]""")


def _clean(path: str) -> str:
    return path.strip().strip("'\"")


def _keep(path: str) -> bool:
    return bool(path) and not path.startswith(SCRATCH) and not path.startswith("-") and path not in ("/dev/null",)


def _quoted_heredocs(command: str) -> str:
    """The command without the bodies of here-documents, so text inside them is not read as shell syntax."""
    return re.sub(r"<<-?\s*['\"]?(\w+)['\"]?.*?\n\1\b", "<<HEREDOC", command, flags=re.S)


def bash_edit_paths(command: str) -> tuple[str, ...]:
    """The files a shell command writes, as far as its text shows; () when it writes none."""
    shell = _quoted_heredocs(command)
    found: list[str] = []
    for match in _REDIRECT.finditer(shell):
        found.append(_clean(match["path"]))
    for pattern in (_SED, _PERL):
        for match in pattern.finditer(shell):
            words = [w for w in match["rest"].split() if not w.startswith("-")]
            if words:
                found.append(_clean(words[-1]))
    for match in _TEE.finditer(shell):
        found.append(_clean(match["path"]))
    for match in _MOVE.finditer(shell):
        words = [w for w in match["rest"].split() if not w.startswith("-")]
        if len(words) >= 2:
            found.append(_clean(words[-1]))
    if _PATCH.search(shell):
        found.append("(patch)")
    if _PY_WRITE.search(command):
        found += [_clean(m["path"]) for m in _PY_PATH.finditer(command)]
    return tuple(dict.fromkeys(p for p in found if _keep(p)))


def normalise(command: str) -> str:
    command = command.strip()
    while True:
        before = command
        for pattern in (_CD, _ENV, _ASSIGNMENT, _UV):
            match = pattern.match(command)
            if match:
                command = command[match.end():].strip()
                break
        if command == before:
            return re.sub(r"\s+", " ", command).strip()


@dataclass(frozen=True)
class Episode:
    session: str
    command: str
    failure_call: str
    success_call: str
    failure_offset: int
    success_offset: int
    date: str
    output_tail: str
    paths: tuple[str, ...]
    redactions: tuple[str, ...]


@dataclass
class _Failure:
    event: ToolEvent
    edited: bool = False
    paths: list[str] = field(default_factory=list)


def find(session: str, events: list[ToolEvent]) -> list[Episode]:
    failures: dict[str, _Failure] = {}
    episodes: list[Episode] = []
    for event in events:
        if event.kind == "edit":
            for failure in failures.values():
                failure.edited = True
                for path in event.paths:
                    if path not in failure.paths:
                        failure.paths.append(path)
            continue
        if event.kind != "command" or event.command is None:
            continue
        command = normalise(event.command)
        if event.outcome == "failure":
            failures[command] = _Failure(event)
        elif event.outcome == "success":
            failure = failures.pop(command, None)
            written = bash_edit_paths(event.command)
            if written:
                for other in failures.values():
                    other.edited = True
                    other.paths += [path for path in written if path not in other.paths]
            if failure is None or not failure.edited:
                continue
            clean_command, command_shapes = redact(command[:REDACT_MARGIN])
            clean_output, output_shapes = redact(failure.event.output[-REDACT_MARGIN:])
            episodes.append(Episode(
                session=session,
                command=clean_command[:COMMAND_CHARS],
                failure_call=failure.event.call_id,
                success_call=event.call_id,
                failure_offset=failure.event.offset,
                success_offset=event.offset,
                date=event.date,
                output_tail=clean_output[-OUTPUT_TAIL:],
                paths=tuple(failure.paths),
                redactions=tuple(sorted(set(command_shapes) | set(output_shapes))),
            ))
    return episodes
