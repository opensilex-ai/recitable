"""Transcript discovery and projection (plan: Data shape, Eligibility and snapshots, Projection).

Only text turns leave this module: tool calls, tool results, thinking, images, harness context and injected
reminders never reach the extractor. Discovery reads only paths under the given home; projection is a pure
function of the file's bytes plus the cursor and the ledger, so a test needs no filesystem beyond fixtures.

The two hosts differ in where a turn sits, not in what counts as one:

- Claude Code: a `user` or `assistant` record that is neither `isMeta` nor `isSidechain`; its string content,
  or each `text` block of its list content.
- Codex: a `response_item` whose payload is a `message` for role `user` or `assistant`; each `input_text` or
  `output_text` item separately.

Both then drop harness text, cut injected spans inside kept text, collapse repeats, cap by role and remove
turns the ledger already holds.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import state

HOSTS = ("claude", "codex")

USER_CAP = 8_000
ASSISTANT_CAP = 600

# Record shapes the projection knows; everything else in a complete line is `unreadable`.
CLAUDE_KNOWN = frozenset(
    {
        "user",
        "assistant",
        "attachment",
        "api-request",
        "api-request-blob",
        "last-prompt",
        "mode",
        "atis-latch",
        "ai-title",
        "permission-mode",
        "queue-operation",
        "system",
        "file-history-snapshot",
        "file-history-delta",
        "tools-used",
        "api-request-shape",
        "cost-state",
        "frame-link",
        "artifact-autoreact-ledger",
        "artifact-comment-monitor",
        "summary",
    }
)
CODEX_KNOWN = frozenset(
    {
        "response_item",
        "event_msg",
        "token_usage_record",
        "world_state",
        "inter_agent_communication_metadata",
        "turn_context",
        "session_meta",
        "compacted",
    }
)

CODEX_SOURCES = frozenset({"cli", "vscode"})

# A text item that starts with one of these (after leading whitespace) is harness context, not a turn.
HARNESS_MARKERS = (
    ("<environment_context>", "environment-context"),
    ("# AGENTS.md instructions for", "agents-md"),
    ("<turn_aborted>", "turn-aborted"),
    ("<user_instructions>", "user-instructions"),
    ("<command-name>", "command-name"),
    ("<command-message>", "command-message"),
    ("<command-args>", "command-args"),
    ("<local-command-stdout>", "local-command-stdout"),
    ("<local-command-caveat>", "local-command-caveat"),
    ("Caveat:", "caveat"),
    ("<task-notification>", "task-notification"),
    ("<heartbeat>", "heartbeat"),
    ("<bash-input>", "bash-input"),
    ("<bash-stdout>", "bash-stdout"),
    ("<bash-stderr>", "bash-stderr"),
    ("<user_shell_command>", "user-shell-command"),
    ("[Request interrupted by user", "request-interrupted"),
)

REMINDER = ("<system-reminder>", "</system-reminder>")
ORCA = ("<!-- orca-memory:begin -->", "<!-- orca-memory:end -->")

_UUID_AT_END = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class Transcript:
    host: str  # "claude" or "codex"
    path: Path  # resolved real path
    tkey: str  # state.tkey(host, str(path))
    session: str  # Claude: sessionId of the first user/assistant line, else the file stem;
    # Codex: session_meta payload "id", else the uuid at the end of the file name
    mtime: float
    size: int


@dataclass(frozen=True)
class Projection:
    start: int  # byte offset the projection starts at (cursor.done_offset, or 0 when rewritten/new)
    end: int  # offset just after the last newline; an incomplete last line is never read
    prefix_sha256: str  # sha256 of bytes [0, end)
    turns: tuple[state.Turn, ...]  # file order, after caps, cuts and collapse, minus ledger hashes
    unreadable: tuple[state.Unreadable, ...]  # complete lines in [start, end) that are not JSON or of unknown shape
    last_date: str  # YYYY-MM-DD (UTC) of the last projected turn's timestamp; else of the file mtime
    rewritten: bool  # the cursor's prefix no longer matched, so start is 0
    counts: dict[str, int]  # every drop, cut, cap and known-but-not-projected record, by a stable name


class _HeadError(Exception):
    """The first line (or first message line) cannot establish eligibility; reason is a skip reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _count(counts: dict[str, int], name: str, amount: int = 1) -> None:
    counts[name] = counts.get(name, 0) + amount


def _resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _stat(path: Path):
    try:
        return path.stat()
    except OSError:
        return None


def _claude_files(home: Path) -> list[Path]:
    root = home / ".claude" / "projects"
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*/*.jsonl") if p.is_file()) + sorted(
        p for p in root.glob("*/*/subagents/*.jsonl") if p.is_file()
    )


def _codex_files(home: Path) -> list[Path]:
    root = home / ".codex" / "sessions"
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("rollout-*.jsonl") if p.is_file())


def _json_line(raw: bytes):
    """The parsed line, or raise _HeadError('unreadable-head') when it is not JSON."""
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise _HeadError("unreadable-head") from None


def _claude_head(path: Path) -> dict:
    """The first record whose type is user or assistant (plan: Eligibility)."""
    seen = False
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                seen = True
                obj = _json_line(raw)
                if not isinstance(obj, dict):
                    raise _HeadError("unreadable-head")
                if obj.get("type") in ("user", "assistant"):
                    return obj
    except OSError:
        raise _HeadError("unreadable-head") from None
    raise _HeadError("empty" if not seen else "entrypoint")


def _codex_head(path: Path) -> dict:
    """The session_meta record on the first line (plan: Eligibility)."""
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                obj = _json_line(raw)
                if not isinstance(obj, dict) or obj.get("type") != "session_meta":
                    raise _HeadError("source")
                return obj
    except OSError:
        raise _HeadError("unreadable-head") from None
    raise _HeadError("empty")


def _fresh(mtime: float, now: float, since: float | None, idle: float, skipped: dict[str, int]) -> bool:
    if mtime > now - idle:
        _count(skipped, "not-idle")
        return False
    if since is not None and mtime < now - since:
        _count(skipped, "too-old")
        return False
    return True


def _codex_source(obj: dict) -> str | None:
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return None
    source = payload.get("source")
    return source if isinstance(source, str) else None


def discover(
    home: Path, now: float, since: float | None, idle: float
) -> tuple[list[Transcript], dict[str, int]]:
    """Eligible transcripts oldest first by mtime, plus skipped counts by reason (fail closed)."""
    home = Path(home)
    skipped: dict[str, int] = {}
    found: list[Transcript] = []

    for path in _claude_files(home):
        if "subagents" in path.parts:
            _count(skipped, "subagent-file")
            continue
        real = _resolve(path)
        st = _stat(real) if real is not None else None
        if real is None or st is None:
            _count(skipped, "unreadable-head")
            continue
        try:
            head = _claude_head(real)
        except _HeadError as err:
            _count(skipped, err.reason)
            continue
        if head.get("isSidechain") is True:
            _count(skipped, "sidechain")
            continue
        if head.get("entrypoint") != "cli":
            _count(skipped, "entrypoint")
            continue
        if not _fresh(st.st_mtime, now, since, idle, skipped):
            continue
        session = head.get("sessionId")
        if not isinstance(session, str) or not session:
            session = path.stem
        found.append(
            Transcript("claude", real, state.tkey("claude", str(real)), session, st.st_mtime, st.st_size)
        )

    for path in _codex_files(home):
        real = _resolve(path)
        st = _stat(real) if real is not None else None
        if real is None or st is None:
            _count(skipped, "unreadable-head")
            continue
        try:
            head = _codex_head(real)
        except _HeadError as err:
            _count(skipped, err.reason)
            continue
        if _codex_source(head) not in CODEX_SOURCES:
            _count(skipped, "source")
            continue
        if not _fresh(st.st_mtime, now, since, idle, skipped):
            continue
        payload = head.get("payload")
        session = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(session, str) or not session:
            match = _UUID_AT_END.search(path.stem)
            session = match.group(1) if match else path.stem
        found.append(
            Transcript("codex", real, state.tkey("codex", str(real)), session, st.st_mtime, st.st_size)
        )

    found.sort(key=lambda t: (t.mtime, str(t.path)))
    return found, skipped


def _lines(data: bytes, start: int, end: int):
    """(offset, line bytes without the newline, offset after the newline) for every complete line."""
    pos = start
    while pos < end:
        newline = data.find(b"\n", pos, end)
        if newline < 0:
            return
        yield pos, data[pos:newline], newline + 1
        pos = newline + 1


def _unknown_reason(obj: object) -> str:
    kind = obj.get("type") if isinstance(obj, dict) else None
    return f"unknown-type:{kind}" if isinstance(kind, str) else "unknown-type:null"


def _claude_items(obj: dict, counts: dict[str, int]) -> list[tuple[str, str]]:
    kind = obj["type"]
    if kind not in ("user", "assistant"):
        _count(counts, kind)
        return []
    if obj.get("isMeta") is True:
        _count(counts, "drop/meta")
        return []
    if obj.get("isSidechain") is True:
        _count(counts, "drop/sidechain")
        return []
    origin = obj.get("origin")
    if isinstance(origin, dict) and origin.get("kind") != "human":
        _count(counts, f"drop/origin:{origin.get('kind')}")
        return []
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    items: list[tuple[str, str]] = []
    if isinstance(content, str):
        items.append((kind, content))
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                items.append((kind, block))
            elif isinstance(block, dict):
                block_type = block.get("type")
                if block_type == "text" and isinstance(block.get("text"), str):
                    items.append((kind, block["text"]))
                else:
                    _count(counts, "block/" + (block_type if isinstance(block_type, str) else "unknown"))
            else:
                _count(counts, "block/unknown")
    else:
        _count(counts, "drop/no-content")
    return items


def _codex_items(obj: dict, counts: dict[str, int]) -> list[tuple[str, str]]:
    kind = obj["type"]
    if kind != "response_item":
        payload = obj.get("payload")
        subtype = payload.get("type") if isinstance(payload, dict) else None
        if kind == "event_msg" and isinstance(subtype, str):
            _count(counts, "event_msg/" + subtype)
        else:
            _count(counts, kind)
        return []
    payload = obj.get("payload")
    payload_type = payload.get("type") if isinstance(payload, dict) else None
    if payload_type != "message":
        _count(counts, "response_item/" + (payload_type if isinstance(payload_type, str) else "unknown"))
        return []
    role = payload.get("role")
    if role not in ("user", "assistant"):
        _count(counts, "drop/developer" if role == "developer" else "drop/other-role")
        return []
    content = payload.get("content")
    items: list[tuple[str, str]] = []
    if isinstance(content, str):
        items.append((role, content))
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type in ("input_text", "output_text") and isinstance(item.get("text"), str):
                    items.append((role, item["text"]))
                else:
                    _count(counts, "block/" + (item_type if isinstance(item_type, str) else "unknown"))
            else:
                _count(counts, "block/unknown")
    else:
        _count(counts, "drop/no-content")
    return items


def _cut_spans(text: str, begin: str, end: str, name: str, counts: dict[str, int]) -> str:
    """Cut every begin...end span; an unterminated begin is cut to the end of the item."""
    while True:
        first = text.find(begin)
        if first < 0:
            return text
        last = text.find(end, first + len(begin))
        _count(counts, name)
        if last < 0:
            return text[:first]
        text = text[:first] + text[last + len(end) :]


def _harness(text: str, counts: dict[str, int]) -> str | None:
    """Harness text is dropped; injected spans are cut from kept text; empty items are dropped."""
    lead = text.lstrip()
    for marker, name in HARNESS_MARKERS:
        if lead.startswith(marker):
            _count(counts, "harness/" + name)
            return None
    text = _cut_spans(text, *REMINDER, "cut/system-reminder", counts)
    text = _cut_spans(text, *ORCA, "cut/orca-memory", counts)
    text = text.strip()
    if not text:
        _count(counts, "drop/empty")
        return None
    return text


def _utc_date(stamp: object) -> str | None:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc).date().isoformat()
    except ValueError:
        return stamp[:10] if _ISO_DATE.match(stamp) else None


def _mtime_date(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, timezone.utc).date().isoformat()


def snapshot(t: Transcript, cursor: state.Cursor | None, ledger: set[str]) -> Projection | None:
    """Project [done_offset, end) of t; None when no complete line is new. Pure over the file's bytes."""
    data = t.path.read_bytes()
    end = data.rfind(b"\n") + 1  # never read an incomplete last line
    start = cursor.done_offset if cursor is not None else 0
    rewritten = False
    if cursor is not None and state.sha256_bytes(data[: cursor.done_offset]) != cursor.prefix_sha256:
        rewritten = True
        start = 0
    if end <= start:
        return None

    counts: dict[str, int] = {}
    unreadable: list[state.Unreadable] = []
    kept: list[tuple[str, str]] = []
    last_stamp: object = None

    known = CLAUDE_KNOWN if t.host == "claude" else CODEX_KNOWN
    for offset, raw, line_end in _lines(data, start, end):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            _count(counts, "invalid-utf8")
            text = raw.decode("utf-8", errors="replace")
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, ValueError, RecursionError):
            unreadable.append(state.Unreadable(offset, line_end, state.sha256_bytes(raw), "not-json"))
            continue
        if not isinstance(obj, dict):
            unreadable.append(state.Unreadable(offset, line_end, state.sha256_bytes(raw), _unknown_reason(obj)))
            continue
        kind = obj.get("type")
        if not isinstance(kind, str) or kind not in known:
            unreadable.append(state.Unreadable(offset, line_end, state.sha256_bytes(raw), _unknown_reason(obj)))
            continue

        items = _claude_items(obj, counts) if t.host == "claude" else _codex_items(obj, counts)
        stamp = obj.get("timestamp")
        for role, item in items:
            cleaned = _harness(item, counts)
            if cleaned is None:
                continue
            last_stamp = stamp
            if kept and kept[-1] == (role, cleaned):
                _count(counts, "collapse")
                continue
            kept.append((role, cleaned))

    turns: list[state.Turn] = []
    for role, text in kept:
        if role == "user" and len(text) > USER_CAP:
            _count(counts, "cap/user-chars", len(text) - USER_CAP)
            text = text[:USER_CAP]
        elif role == "assistant" and len(text) > ASSISTANT_CAP:
            _count(counts, "cap/assistant-chars", len(text) - ASSISTANT_CAP)
            text = text[-ASSISTANT_CAP:]
        digest = state.turn_hash(t.tkey, role, text)
        if digest in ledger:
            _count(counts, "ledger")
            continue
        turns.append(state.Turn(role, text, digest))

    return Projection(
        start=start,
        end=end,
        prefix_sha256=state.sha256_bytes(data[:end]),
        turns=tuple(turns),
        unreadable=tuple(unreadable),
        last_date=_utc_date(last_stamp) or _mtime_date(t.mtime),
        rewritten=rewritten,
        counts=counts,
    )
