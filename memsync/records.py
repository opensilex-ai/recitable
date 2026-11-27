"""Records: the files under memory/ and skill/, their strict format, and the tree digest."""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import EXIT_CONFLICT, EXIT_INVALID, MemsyncError

TRACKS = ("memory", "skill")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
KEYS = ("description", "source")
TAG_OPEN = "[silex-memory"
# Text written before the rename may carry the old tag, which is refused and redacted the same way.
TAG_OPENS = (TAG_OPEN, "[orca-memory")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
SOURCE_FORBIDDEN_RE = re.compile(r"[\[\]·]")
SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN"
    r"|xox[bp]-[A-Za-z0-9-]{10,}"
)
MARKER_PREFIXES = ("<<<<<<< ", ">>>>>>> ")


@dataclass(frozen=True)
class Record:
    track: str
    name: str
    description: str
    source: str
    body: str

    @property
    def key(self) -> str:
        return f"{self.track}/{self.name}"

    @property
    def relpath(self) -> str:
        return f"{self.track}/{self.name}.md"


@dataclass(frozen=True)
class Entry:
    """A record as found in the working tree, with the bytes and revision the digest covers."""

    record: Record
    raw: bytes
    rev: str

    def tagged_description(self) -> str:
        r = self.record
        return f"{r.description} [silex-memory {r.key} @ {self.rev} · source: {r.source}]"


def _invalid(where: str, why: str) -> MemsyncError:
    return MemsyncError(EXIT_INVALID, f"{where}: {why}")


def parse_key(key: str) -> tuple[str, str]:
    track, sep, name = key.partition("/")
    if not sep or track not in TRACKS:
        raise _invalid(key, f"expected <track>/<name> with track in {TRACKS}")
    if not NAME_RE.match(name):
        raise _invalid(key, f"name must match {NAME_RE.pattern}")
    return track, name


def segment_texts(track: str, name: str, description: str, body: str) -> list[str]:
    """The segment texts memU stores for a record (memU app/agentic.py _commit_segment_texts_for_file)."""
    if track == "skill":
        return [f"name: {name}\ndescription: {description.strip()}"]
    texts = []
    for line in body.strip().split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            texts.append(stripped)
    return list(dict.fromkeys(texts))


def validate_fields(track: str, name: str, description: str, source: str, body: str, where: str) -> Record:
    if track not in TRACKS:
        raise _invalid(where, f"track must be one of {TRACKS}")
    if not NAME_RE.match(name):
        raise _invalid(where, f"name must match {NAME_RE.pattern}")
    for key, value in (("description", description), ("source", source)):
        if not value:
            raise _invalid(where, f"{key} is empty")
        if CONTROL_RE.search(value):
            raise _invalid(where, f"{key} contains a control character or a line break")
    for tag in TAG_OPENS:
        if tag in description:
            raise _invalid(where, f"description may not contain {tag!r}")
    if SOURCE_FORBIDDEN_RE.search(source):
        raise _invalid(where, "source may not contain '[', ']' or '·'")
    for number, line in enumerate(body.split("\n"), 1):
        if line.startswith(MARKER_PREFIXES):
            raise _invalid(where, f"body line {number} is a merge conflict marker")
    if track == "memory" and not segment_texts(track, name, description, body):
        raise _invalid(where, "a memory body needs at least one line that is neither blank nor a heading")
    for key, value in (("description", description), ("source", source), ("body", body)):
        if SECRET_RE.search(value):
            raise _invalid(where, f"{key} looks like it contains a secret")
    return Record(track, name, description, source, body)


def parse(track: str, name: str, text: str, where: str) -> Record:
    lines = text.split("\n")
    if not lines or lines[0] != "---":
        raise _invalid(where, "must start with a '---' front matter line")
    try:
        end = lines.index("---", 1)
    except ValueError:
        raise _invalid(where, "front matter is not closed with '---'") from None
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if not sep:
            raise _invalid(where, f"front matter line is not 'key: value': {line!r}")
        key = key.strip()
        if key not in KEYS:
            raise _invalid(where, f"unknown front matter key {key!r}; allowed: {KEYS}")
        if key in fields:
            raise _invalid(where, f"duplicate front matter key {key!r}")
        fields[key] = value.strip()
    missing = [k for k in KEYS if k not in fields]
    if missing:
        raise _invalid(where, f"missing front matter key(s): {missing}")
    body = "\n".join(lines[end + 1 :]).strip()
    return validate_fields(track, name, fields["description"], fields["source"], body, where)


def serialize(record: Record) -> str:
    return f"---\ndescription: {record.description}\nsource: {record.source}\n---\n{record.body}\n"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise MemsyncError(EXIT_INVALID, f"{repo}: git {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout


def _revisions(repo: Path, relpaths: list[str]) -> dict[str, str]:
    if not relpaths:
        return {}
    changed = {
        line[3:].split(" -> ")[-1]
        for line in _git(repo, "status", "--porcelain=v1", "--untracked-files=all", "--", *TRACKS).splitlines()
    }
    revs = {}
    for rel in relpaths:
        if rel in changed:
            revs[rel] = "uncommitted"
            continue
        sha = _git(repo, "log", "-1", "--format=%h", "--", rel).strip()
        revs[rel] = sha or "uncommitted"
    return revs


IGNORED_FILES = {".DS_Store"}


def scan(repo: Path, exclude: str | None = None) -> list[Entry]:
    """Every record in the working tree, validated, sorted by key. `exclude` skips one relpath (a record being replaced)."""
    found = []
    for track in TRACKS:
        directory = repo / track
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            rel = str(path.relative_to(repo))
            if path.name in IGNORED_FILES or rel == exclude:
                continue
            # Anything else here would be published by Git without being validated, so refuse it.
            if path.is_dir() or path.is_symlink() or path.name.startswith(".") or path.suffix != ".md":
                raise _invalid(rel, "only <name>.md files belong in a track directory (no subdirectories, hidden files or links)")
            found.append((track, path.stem, path))
    revs = _revisions(repo, [f"{t}/{n}.md" for t, n, _ in found])
    entries = []
    for track, name, path in found:
        rel = f"{track}/{name}.md"
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise _invalid(rel, f"unreadable ({error.strerror or error})") from None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _invalid(rel, "not valid UTF-8") from None
        entries.append(Entry(parse(track, name, text, rel), raw, revs[rel]))
    return entries


def digest(entries: list[Entry]) -> str:
    # The tag name is part of every indexed description, so an index built under another tag name is stale.
    h = hashlib.sha256(TAG_OPEN.encode())
    for entry in sorted(entries, key=lambda e: e.record.key):
        h.update(f"{entry.record.key}\0{entry.rev}\0{len(entry.raw)}\0".encode())
        h.update(entry.raw)
    return h.hexdigest()


def count_valid(count: int) -> str:
    return f"{count} record valid" if count == 1 else f"{count} records valid"


def interrupted_git(repo: Path) -> str | None:
    """Describe a merge in progress, unmerged paths or a leftover index.lock; None when the repo is clear."""
    git_dir = Path(_git(repo, "rev-parse", "--absolute-git-dir").strip())
    problems = []
    if (git_dir / "MERGE_HEAD").exists():
        problems.append("a merge is in progress")
    unmerged = sorted({line.split("\t", 1)[1] for line in _git(repo, "ls-files", "-u").splitlines()})
    if unmerged:
        ids = [p[:-3] if p.endswith(".md") else p for p in unmerged]
        problems.append("unmerged: " + ", ".join(ids))
    if (git_dir / "index.lock").exists():
        problems.append(f"leftover lock file {git_dir / 'index.lock'} (another git process, or one that was killed)")
    if not problems:
        return None
    return "; ".join(problems) + ". Finish resolving and run `git commit`, or run `git merge --abort`. memsync changes nothing until then."


def check_git_clear(repo: Path) -> None:
    problem = interrupted_git(repo)
    if problem:
        raise MemsyncError(EXIT_CONFLICT, problem)
