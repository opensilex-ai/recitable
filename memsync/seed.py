"""`memsync seed`: the auto memory files Claude Code writes under ~/.claude/projects, as records the owner accepts.

Nothing here writes into the capture inbox or calls a model: the listing comes from disk on every run, and a file
becomes a record only through `seed accept`.
"""

from __future__ import annotations

import argparse
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import EXIT_INVALID, EXIT_OK, MemsyncError, records
from .capture import cli as capture_cli
from .capture import exclude as capture_exclude
from .capture import state

DEFAULT_TYPES = ("user", "feedback", "reference")
INDEX_FILE = "MEMORY.md"
_NOT_NAME = re.compile(r"[^a-z0-9]+")
_BLOCK_SCALAR = re.compile(r"[>|][-+]?")


@dataclass(frozen=True)
class Parsed:
    name: str
    description: str
    type: str
    body: str


@dataclass(frozen=True)
class Seed:
    key: str
    path: Path
    projects: tuple[str, ...]
    name: str
    description: str
    type: str
    body: str
    source: str
    invalid: str

    @property
    def id(self) -> str:
        return state.candidate_id(self.key)


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def parse(text: str) -> Parsed | None:
    """Front matter (name, description, type at the top or under metadata) and the body; None if it does not parse."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    try:
        end = lines.index("---", 1)
    except ValueError:
        return None
    fields: dict[str, str] = {}
    nested: dict[str, str] = {}
    in_metadata = False
    head = lines[1:end]
    at = 0
    while at < len(head):
        raw = head[at]
        at += 1
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            return None
        indent = _indent(raw)
        if _BLOCK_SCALAR.fullmatch(value):
            # Every field read here is one line, so a literal block (|) is joined like a folded one (>).
            block: list[str] = []
            while at < len(head) and (not head[at].strip() or _indent(head[at]) > indent):
                block.append(head[at].strip())
                at += 1
            value = " ".join(part for part in block if part)
        else:
            value = _unquote(value)
        if indent:
            if in_metadata:
                nested[key] = value
            continue
        in_metadata = key == "metadata" and not value
        if not in_metadata:
            fields[key] = value
    name, description, type_ = (fields.get(key) or nested.get(key, "") for key in ("name", "description", "type"))
    body = "\n".join(lines[end + 1 :]).strip()
    return Parsed(name, description, type_, body)


def _seed(path: Path, projects: tuple[str, ...], parsed: Parsed) -> Seed:
    name = parsed.name if records.NAME_RE.match(parsed.name) else _NOT_NAME.sub("-", path.stem.lower()).strip("-")
    stamp = time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))
    source = f"claude auto-memory {path.stem} {stamp}"
    where = f"memory/{name}.md"
    invalid = ""
    try:
        records.validate_fields("memory", name, parsed.description, source, parsed.body, where)
    except MemsyncError as error:
        invalid = str(error).removeprefix(f"{where}: ")
    return Seed(key=state.content_key(parsed.description, parsed.body), path=path, projects=projects, name=name,
                description=parsed.description, type=parsed.type, body=parsed.body, source=source, invalid=invalid)


def discover(home: Path, state_dir: Path) -> tuple[tuple[Seed, ...], dict[str, int]]:
    """Every auto memory file under home, read once per physical file, and the counts of the ones it did not use.

    A file that any excluded project directory reaches is counted and never opened."""
    counts = {"excluded-project": 0, "unparsed": 0, "unreadable": 0, "duplicate": 0}
    projects = Path(home) / ".claude" / "projects"
    if not projects.is_dir():
        return (), counts
    exclusions = capture_exclude.for_state(state_dir, home)
    reached: dict[str, list[tuple[Path, str]]] = {}
    for project in sorted(projects.iterdir()):
        memory = project / "memory"
        if not memory.is_dir():
            continue
        for path in sorted(memory.glob("*.md")):
            if path.name == INDEX_FILE or path.is_symlink() or not path.is_file():
                continue
            reached.setdefault(os.path.realpath(path), []).append((path, project.name))
    seeds: list[Seed] = []
    seen: set[str] = set()
    for paths in reached.values():
        counts["duplicate"] += len(paths) - 1
        path = paths[0][0]
        names = tuple(name for _, name in paths)
        if any(exclusions.matches_project_dir(name) for name in names):
            counts["excluded-project"] += 1
            continue
        try:
            parsed = parse(path.read_text(encoding="utf-8"))
            if parsed is None:
                counts["unparsed"] += 1
                continue
            seed = _seed(path, names, parsed)
        except (OSError, UnicodeDecodeError):
            counts["unreadable"] += 1
            continue
        if seed.id in seen:
            counts["duplicate"] += 1
            continue
        seen.add(seed.id)
        seeds.append(seed)
    return tuple(seeds), counts


def _types(args: argparse.Namespace) -> tuple[str, ...]:
    text = getattr(args, "types", None)
    if not text:
        return DEFAULT_TYPES
    chosen = tuple(part.strip() for part in text.split(",") if part.strip())
    if not chosen:
        raise MemsyncError(EXIT_INVALID, "--types needs at least one type")
    return chosen


def _need(home: Path, state_dir: Path, cid: str) -> Seed:
    seeds, counts = discover(home, state_dir)
    seed = next((s for s in seeds if s.id == cid), None)
    if seed is None:
        raise _unknown(cid, counts)
    return seed


def _unknown(cid: str, counts: dict[str, int]) -> MemsyncError:
    unread = counts["excluded-project"]
    if not unread:
        return MemsyncError(EXIT_INVALID, f"no seed {cid}")
    files = "1 file in a project" if unread == 1 else f"{unread} files in projects"
    return MemsyncError(EXIT_INVALID, f"no seed {cid}; {files} excluded by capture-exclude were never read")


def list_seeds(home: Path, state_dir: Path, repo: capture_cli.Repo, types: tuple[str, ...], all_types: bool,
               out: Callable[[str], None]) -> int:
    seeds, found = discover(home, state_dir)
    counts = {"other type": 0, "already imported": 0, "rejected": 0, **found}
    keys = capture_cli._record_keys(Path(repo.path))
    rejected = Path(state_dir) / "seed" / "rejected"
    listed = 0
    for seed in seeds:
        if not all_types and seed.type not in types:
            counts["other type"] += 1
            continue
        if (rejected / seed.id).exists():
            counts["rejected"] += 1
            continue
        if seed.key in keys:
            counts["already imported"] += 1
            continue
        flags: list[str] = []
        if seed.invalid:
            flags.append(f"INVALID {capture_cli.safe(seed.invalid)}")
        elif (Path(repo.path) / f"memory/{seed.name}.md").exists():
            flags.append("EXISTS")
        line = (f"{seed.id}  memory/{capture_cli.safe(seed.name)}  {capture_cli.safe(seed.type or '-')}  "
                f"{capture_cli.safe(seed.projects[0])}  {capture_cli.safe(seed.description)}")
        out(f"{line}  {' '.join(flags)}" if flags else line)
        listed += 1
    hidden = [f"{n} {reason}" for reason, n in counts.items() if n]
    if hidden:
        out("hidden: " + ", ".join(hidden))
    if not listed and not hidden:
        out("no auto-memory files to import")
    return EXIT_OK


def show_seed(home: Path, state_dir: Path, repo: capture_cli.Repo, cid: str, out: Callable[[str], None]) -> int:
    seed = _need(home, state_dir, cid)
    out(f"seed {cid}  memory/{capture_cli.safe(seed.name)}")
    out(f"path: {capture_cli.safe(str(seed.path))}")
    out(f"project: {capture_cli.safe(', '.join(seed.projects))}")
    out(f"type: {capture_cli.safe(seed.type or 'none')}")
    out(f"source: {capture_cli.safe(seed.source)}")
    if (Path(state_dir) / "seed" / "rejected" / cid).exists():
        out("rejected: yes")
    if seed.invalid:
        out(f"INVALID {capture_cli.safe(seed.invalid)}")
    elif (Path(repo.path) / f"memory/{seed.name}.md").exists():
        out(f"EXISTS memory/{capture_cli.safe(seed.name)}.md")
    out(f"description: {capture_cli.safe(seed.description)}")
    out(capture_cli.safe(seed.body, keep_newlines=True))
    return EXIT_OK


def accept_seeds(home: Path, state_dir: Path, repo: capture_cli.Repo, ids: list[str], name: str | None,
                 out: Callable[[str], None]) -> int:
    ids = list(dict.fromkeys(ids))
    if name and len(ids) != 1:
        raise MemsyncError(EXIT_INVALID, "--name takes exactly one id")
    seeds, counts = discover(home, state_dir)
    by_id = {seed.id: seed for seed in seeds}
    chosen: list[tuple[str, records.Record]] = []
    for cid in ids:
        seed = by_id.get(cid)
        if seed is None:
            raise _unknown(cid, counts)
        where = f"memory/{name or seed.name}.md"
        try:
            record = records.validate_fields("memory", name or seed.name, seed.description, seed.source, seed.body,
                                             where)
        except MemsyncError as error:
            reason = str(error).removeprefix(f"{where}: ")
            raise MemsyncError(EXIT_INVALID, f"seed {cid}: INVALID {reason}") from None
        chosen.append((cid, record))
    relpaths = [record.relpath for _, record in chosen]
    if len(set(relpaths)) != len(relpaths):
        raise MemsyncError(EXIT_INVALID, "two ids would write the same record; give one a different --name")
    with repo.held_lock():
        keys = capture_cli._record_keys(Path(repo.path))
        plan: list[tuple[str, records.Record, bool]] = []
        for cid, record in chosen:
            if state.content_key(record.description, record.body) in keys:
                plan.append((cid, record, True))
                continue
            if (Path(repo.path) / record.relpath).exists():
                raise MemsyncError(EXIT_INVALID, f"{record.relpath} exists with other content; accept it as another "
                                                 f"name with --name")
            plan.append((cid, record, False))
        for _, record, held in plan:
            if not held:
                repo.checks(record)
        for cid, record, held in plan:
            if held:
                out(f"accepted {cid}; a record already holds this content")
                continue
            repo.store_record(record)
            out(f"accepted {cid} as {record.relpath}")
        repo.rebuild()
    return EXIT_OK


def reject_seeds(home: Path, state_dir: Path, ids: list[str], out: Callable[[str], None]) -> int:
    ids = list(dict.fromkeys(ids))
    seeds, _ = discover(home, state_dir)
    known = {seed.id for seed in seeds}
    missing = [cid for cid in ids if cid not in known]
    if missing:
        raise MemsyncError(EXIT_INVALID, f"no seed {', '.join(missing)}")
    folder = Path(state_dir) / "seed" / "rejected"
    state._private_dir(folder.parent)
    state._private_dir(folder)
    for cid in ids:
        fd = os.open(folder / cid, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        out(f"rejected {cid}")
    return EXIT_OK


def seed_command(args: argparse.Namespace, home: Path, state_dir: Path, repo: capture_cli.Repo,
                 out: Callable[[str], None]) -> int:
    command = getattr(args, "seed_command", None) or "list"
    if command == "list":
        return list_seeds(home, state_dir, repo, _types(args), getattr(args, "all_types", False), out)
    if command == "show":
        return show_seed(home, state_dir, repo, args.id, out)
    if command == "accept":
        return accept_seeds(home, state_dir, repo, args.ids, args.name, out)
    return reject_seeds(home, state_dir, args.ids, out)
