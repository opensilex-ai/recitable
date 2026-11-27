"""Privacy-preserving transcript usage and host coverage ledgers."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Iterator

from memsync import ontology

# Citations made before the rename use the old tag name and still count as use.
_TAG = re.compile(r"\[(?:silex|orca)-memory (memory|skill)/([a-z0-9][a-z0-9-]{0,63}) @ ")
_REMINDER = re.compile(r"<system-reminder>(.*?)</system-reminder>", re.DOTALL)
_UUID = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


@dataclass(frozen=True)
class Use:
    id: str
    key: str
    kind: str
    date: str
    session: str


@dataclass(frozen=True)
class Coverage:
    host: str
    first: str | None
    scanned: str


@dataclass(frozen=True)
class KeyUsage:
    retrieved: int
    cited: int
    first_seen: str | None
    last_seen: str | None


@dataclass(frozen=True)
class CoverageState:
    start: str | None
    stale: tuple[str, ...]
    current: bool


@dataclass(frozen=True)
class ScanResult:
    files: int
    lines: int
    unreadable: int
    new_uses: int
    skipped: tuple[str, ...]
    uses: tuple[Use, ...]
    coverage: dict[str, Coverage]


def tags_in(text: str) -> set[str]:
    return {f"{track}/{name}" for track, name in _TAG.findall(text)}


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _text(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for block in value:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                yield block["text"]


def _sources(host_kind: str, obj: dict) -> Iterator[tuple[str, str]]:
    record_type = obj.get("type")
    if host_kind == "claude":
        message = obj.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if record_type == "assistant":
            for text in _text(content):
                yield "cited", text
        elif record_type == "user":
            if obj.get("isMeta") is True:
                for text in _text(content):
                    yield "retrieved", text
            else:
                for text in _text(content):
                    for span in _REMINDER.findall(text):
                        yield "retrieved", span
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            for text in _text(block.get("content")):
                                yield "retrieved", text
        elif record_type in ("attachment", "system"):
            for text in _strings(obj):
                yield "retrieved", text
    elif host_kind == "codex" and record_type == "response_item":
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            return
        payload_type = payload.get("type")
        if payload_type in ("function_call_output", "custom_tool_call_output"):
            for text in _strings(payload.get("output")):
                yield "retrieved", text
        elif payload_type == "message":
            role = payload.get("role")
            if role not in ("assistant", "developer"):
                return
            content = payload.get("content")
            if not isinstance(content, list):
                return
            expected = "output_text" if role == "assistant" else "input_text"
            kind = "cited" if role == "assistant" else "retrieved"
            for item in content:
                if (
                    isinstance(item, dict)
                    and item.get("type") == expected
                    and isinstance(item.get("text"), str)
                ):
                    yield kind, item["text"]


def _line_date(obj: dict, fallback: str) -> str:
    timestamp = obj.get("timestamp")
    if not isinstance(timestamp, str):
        return fallback
    try:
        value = dt.datetime.fromisoformat(timestamp)
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).date().isoformat()
    except (ValueError, OverflowError):
        return fallback


def _object(raw: bytes) -> dict | None:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def scan_lines(
    host_kind: str,
    data: bytes,
    start: int,
    session_id: str,
    fallback_date: str,
) -> tuple[list[Use], int, int, int, str | None]:
    if host_kind not in ("claude", "codex"):
        raise ValueError(f"unknown transcript kind: {host_kind}")
    if not 0 <= start <= len(data):
        raise ValueError("start must be a byte offset within data")
    end = data.rfind(b"\n") + 1
    if end <= start:
        return [], start, 0, 0, None
    uses: list[Use] = []
    offset, lines, unreadable = start, 0, 0
    earliest: str | None = None
    while offset < end:
        next_offset = data.index(b"\n", offset) + 1
        obj = _object(data[offset:next_offset])
        lines += 1
        date = fallback_date if obj is None else _line_date(obj, fallback_date)
        earliest = date if earliest is None else min(earliest, date)
        if obj is None:
            unreadable += 1
        else:
            found: set[tuple[str, str]] = set()
            for kind, text in _sources(host_kind, obj):
                found.update((key, kind) for key in tags_in(text))
            for key, kind in sorted(found):
                identity = f"{host_kind}\0{session_id}\0{offset}\0{key}\0{kind}"
                uses.append(
                    Use(
                        hashlib.sha256(identity.encode()).hexdigest()[:16],
                        key,
                        kind,
                        date,
                        f"{host_kind}:{session_id[:8]}",
                    )
                )
        offset = next_offset
    return uses, end, lines, unreadable, earliest


def transcript_files(home: Path) -> list[tuple[str, Path]]:
    root = home.resolve()
    found: set[tuple[str, Path]] = set()
    patterns = (
        ("claude", ".claude/projects/*/*.jsonl"),
        ("claude", ".claude/projects/*/*/subagents/*.jsonl"),
        ("codex", ".codex/sessions/**/rollout-*.jsonl"),
    )
    for kind, pattern in patterns:
        for path in root.glob(pattern):
            resolved = path.resolve()
            if resolved.is_relative_to(root) and resolved.is_file():
                found.add((kind, resolved))
    return sorted(found, key=lambda item: (item[0], str(item[1])))


def _session_id(host_kind: str, data: bytes, path: Path) -> str:
    end = data.rfind(b"\n") + 1
    for raw in data[:end].splitlines():
        obj = _object(raw)
        if obj is None:
            continue
        if host_kind == "claude":
            value = obj.get("sessionId")
        elif obj.get("type") == "session_meta":
            payload = obj.get("payload")
            value = payload.get("id") if isinstance(payload, dict) else None
        else:
            continue
        if isinstance(value, str) and value:
            return value
    match = _UUID.search(path.name) if host_kind == "codex" else None
    return match.group(1) if match else path.stem


def _valid_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return dt.date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def read_ledgers(repo: Path) -> tuple[list[Use], dict[str, Coverage]]:
    root = repo.resolve()
    uses: dict[str, Use] = {}
    coverage: dict[str, Coverage] = {}
    for path in sorted(root.glob("evolve/*/usage.jsonl")):
        if not path.resolve().is_relative_to(root) or not path.is_file():
            continue
        raw = path.read_bytes()
        end = raw.rfind(b"\n") + 1
        for line in raw[:end].splitlines():
            obj = _object(line)
            if obj is None:
                continue
            if obj.get("type") == "use":
                if set(obj) != {"type", "id", "key", "kind", "date", "session"}:
                    continue
                if not all(isinstance(obj[k], str) for k in ("id", "key", "kind", "session")):
                    continue
                if (
                    not re.fullmatch(r"[0-9a-f]{16}", obj["id"])
                    or not re.fullmatch(r"(memory|skill)/[a-z0-9][a-z0-9-]{0,63}", obj["key"])
                    or obj["kind"] not in ("retrieved", "cited")
                    or not ontology.SESSION_RE.fullmatch(obj["session"])
                    or not _valid_date(obj["date"])
                ):
                    continue
                use = Use(**{k: obj[k] for k in ("id", "key", "kind", "date", "session")})
                uses.setdefault(use.id, use)
            elif obj.get("type") == "coverage":
                if set(obj) != {"type", "host", "first", "scanned"}:
                    continue
                if (
                    obj["host"] != path.parent.name
                    or not ontology.HOST_ID_RE.fullmatch(str(obj["host"]))
                    or not _valid_date(obj["scanned"])
                    or (obj["first"] is not None and not _valid_date(obj["first"]))
                ):
                    continue
                entry = Coverage(obj["host"], obj["first"], obj["scanned"])
                coverage[entry.host] = entry
    return sorted(uses.values(), key=lambda use: use.id), coverage


def summarize(uses: Iterable[Use], since: str | None = None) -> dict[str, KeyUsage]:
    grouped: dict[str, list[Use]] = {}
    seen: set[str] = set()
    for use in uses:
        if use.id in seen:
            continue
        seen.add(use.id)
        if since is None or use.date >= since:
            grouped.setdefault(use.key, []).append(use)
    return {
        key: KeyUsage(
            sum(use.kind == "retrieved" for use in entries),
            sum(use.kind == "cited" for use in entries),
            min(use.date for use in entries),
            max(use.date for use in entries),
        )
        for key, entries in sorted(grouped.items())
    }


def coverage_state(
    coverage: dict[str, Coverage],
    today: str,
    dropped: Iterable[str] = (),
    stale_days: int = 14,
) -> CoverageState:
    excluded = set(dropped)
    counted = {host: entry for host, entry in coverage.items() if host not in excluded}
    date = dt.date.fromisoformat(today)
    stale = tuple(
        sorted(
            host
            for host, entry in counted.items()
            if (date - dt.date.fromisoformat(entry.scanned)).days > stale_days
        )
    )
    firsts = [entry.first for entry in counted.values()]
    start = max(firsts) if firsts and all(first is not None for first in firsts) else None
    return CoverageState(start, stale, bool(counted) and not stale)


def _read_cursor(path: Path) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _resume(data: bytes, entry: object) -> int:
    if not isinstance(entry, dict):
        return 0
    offset = entry.get("offset")
    if (
        type(offset) is not int
        or not 0 <= offset <= len(data)
        or (offset and data[offset - 1 : offset] != b"\n")
    ):
        return 0
    if hashlib.sha256(data[:offset]).hexdigest() != entry.get("prefix"):
        return 0
    return offset


def _dump_line(obj: dict) -> bytes:
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n").encode()


def _write_cursor(path: Path, cursor: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _dump_line(cursor)
    if path.exists() and path.read_bytes() == raw:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".usage-cursor-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def scan(store: ontology.Store, home: Path, *, dry_run: bool = False) -> ScanResult:
    existing, coverage = read_ledgers(store.repo)
    merged = {use.id: use for use in existing}
    cursor_path = store.local.root / "usage-cursor.json"
    cursor = {} if dry_run else _read_cursor(cursor_path)
    updated_cursor = dict(cursor)
    files = transcript_files(home)
    lines = unreadable = 0
    additions: list[Use] = []
    previous = coverage.get(store.host)
    first = previous.first if previous else None
    for host_kind, path in files:
        data = path.read_bytes()
        fallback = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).date().isoformat()
        start = 0 if dry_run else _resume(data, cursor.get(str(path)))
        events, end, count, bad, earliest = scan_lines(
            host_kind, data, start, _session_id(host_kind, data, path), fallback
        )
        lines += count
        unreadable += bad
        if earliest is not None:
            first = earliest if first is None else min(first, earliest)
        for use in events:
            if use.id not in merged:
                merged[use.id] = use
                additions.append(use)
        updated_cursor[str(path)] = {
            "offset": end,
            "prefix": hashlib.sha256(data[:end]).hexdigest(),
        }
    next_coverage = Coverage(store.host, first, store.today)
    proposed_coverage = dict(coverage)
    proposed_coverage[store.host] = next_coverage
    if dry_run:
        return ScanResult(
            len(files), lines, unreadable, len(additions), (),
            tuple(sorted(merged.values(), key=lambda use: use.id)), proposed_coverage,
        )

    ledger = store.repo / f"evolve/{store.host}/usage.jsonl"
    append = b"".join(_dump_line({"type": "use", **asdict(use)}) for use in additions)
    changed = bool(additions) or previous != next_coverage
    if changed:
        append += _dump_line({"type": "coverage", **asdict(next_coverage)})
        old = ledger.read_bytes() if ledger.exists() else b""
        # Separate an existing final object from the appended JSONL records.
        separator = b"\n" if old and not old.endswith(b"\n") else b""
        outcome = store.apply({ledger: old + separator + append}, rule="usage-scan")
        if not outcome.applied:
            return ScanResult(
                len(files), lines, unreadable, 0, outcome.skipped, tuple(existing), coverage
            )
    else:
        dirty = tuple(store.user_dirty([ledger]))
        if dirty:
            return ScanResult(len(files), lines, unreadable, 0, dirty, tuple(existing), coverage)
    _write_cursor(cursor_path, updated_cursor)
    return ScanResult(
        len(files), lines, unreadable, len(additions), (),
        tuple(sorted(merged.values(), key=lambda use: use.id)), proposed_coverage,
    )
