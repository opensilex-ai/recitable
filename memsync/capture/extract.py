"""Chunks, pieces and the extraction call for one capture snapshot (plan: Chunks, pieces and the extraction call)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .. import MemsyncError, records
from . import confine, state

NUM_CTX = 16384
NUM_PREDICT = 2048
CHUNK_CHARS = 24000
BASE_CHARS = 1000
MAX_ITEMS = 3
DESC_MAX = 200
BODY_MAX = 1200
CHILD_CAP = 1 << 20
ALARM_S = 180
KILL_S = 185.0
RAW_MAX = 8192

# Chunks are sized by an estimate of qwen2.5's token count, since this Ollama has no tokenize endpoint and silently
# truncates an over-window prompt to half the window, dropping the system prompt (capture-gate/probe/ctx_window.out).
# Rates are upper bounds of the measured ones (tok_per_char.out): JSON 0.59 and code 0.42 per ASCII character, random CJK
# 1.60 per other character. PROMPT_TOKENS covers the system prompt and the chat template.
ASCII_TOKENS = 0.75
OTHER_TOKENS = 1.75
PROMPT_TOKENS = 600
CHUNK_TOKENS = 12000

SEED = 20261102
CLIENT_TIMEOUT = float(ALARM_S - 10)
PROMPT_PATH = Path(__file__).with_name("prompt.txt")

SCHEMA = {
    "type": "object",
    "properties": {
        "memories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["name", "description", "body"],
            },
        }
    },
    "required": ["memories"],
}

OPTIONS = {"num_ctx": NUM_CTX, "temperature": 0, "seed": SEED, "top_p": 1, "top_k": 1, "num_predict": NUM_PREDICT}


def prompt() -> str:
    return PROMPT_PATH.read_bytes().decode("utf-8")


def prompt_sha256() -> str:
    return hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest()


def chars(turns: Sequence[state.Turn]) -> int:
    return sum(len(turn.text) for turn in turns)


def _text_tokens(text: str) -> float:
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    return ASCII_TOKENS * ascii_chars + OTHER_TOKENS * (len(text) - ascii_chars)


def estimate(turns: Sequence[state.Turn]) -> int:
    """An upper estimate of the request's prompt tokens: the turns, their role labels and the prompt."""
    return PROMPT_TOKENS + int(sum(_text_tokens(t.text) + 4 for t in turns) + 0.999)


def _fit_turn(turn: state.Turn) -> list[state.Turn]:
    """A turn whose estimate alone exceeds CHUNK_TOKENS, cut into equal character pieces that each fit."""
    if estimate((turn,)) <= CHUNK_TOKENS:
        return [turn]
    parts = 2
    while True:
        size = -(-len(turn.text) // parts)
        pieces = [state.Turn(turn.role, turn.text[i:i + size], turn.hash) for i in range(0, len(turn.text), size)]
        if all(estimate((p,)) <= CHUNK_TOKENS for p in pieces):
            return pieces
        parts += 1


def chunks(turns: Sequence[state.Turn]) -> list[tuple[state.Turn, ...]]:
    """Pack the turns in order into chunks of at most CHUNK_CHARS characters and CHUNK_TOKENS estimated tokens."""
    out: list[tuple[state.Turn, ...]] = []
    current: list[state.Turn] = []
    for whole in turns:
        for turn in _fit_turn(whole):
            candidate = [*current, turn]
            if current and (chars(candidate) > CHUNK_CHARS or estimate(candidate) > CHUNK_TOKENS):
                out.append(tuple(current))
                candidate = [turn]
            current = candidate
    if current:
        out.append(tuple(current))
    return out


def split(turns: tuple[state.Turn, ...]) -> tuple[tuple[state.Turn, ...], tuple[state.Turn, ...]]:
    """Two halves by turns; a single turn is cut at its character midpoint, keeping its role and hash."""
    if len(turns) == 1:
        turn = turns[0]
        middle = len(turn.text) // 2
        return ((state.Turn(turn.role, turn.text[:middle], turn.hash),),
                (state.Turn(turn.role, turn.text[middle:], turn.hash),))
    total = chars(turns)
    running = 0
    index = 1
    for number, turn in enumerate(turns[:-1], 1):
        running += len(turn.text)
        index = number
        if running >= total / 2:
            break
    return (tuple(turns[:index]), tuple(turns[index:]))


def is_base(turns: Sequence[state.Turn]) -> bool:
    return chars(turns) <= BASE_CHARS


def render(turns: Sequence[state.Turn]) -> str:
    return "\n".join(f"{turn.role}: {turn.text}" for turn in turns)


@dataclass(frozen=True)
class Task:
    """One kind of question to the private model: its system prompt, JSON schema, list key and validator.

    Capture's own call uses CAPTURE (the values it always had); evolve's detector, lesson and same-rule questions pass
    their own. A validator returns (items, dropped counts by reason)."""

    name: str
    system: Callable[[], str]
    schema: dict
    key: str
    validate: Callable[[list], tuple[tuple, dict]]


def request(model: str, turns: Sequence[state.Turn], task: "Task | None" = None) -> dict:
    task = task or CAPTURE
    return {
        "model": model,
        "stream": False,
        "format": task.schema,
        "options": dict(OPTIONS),
        "messages": [
            {"role": "system", "content": task.system()},
            {"role": "user", "content": render(turns)},
        ],
    }


@dataclass(frozen=True)
class Answer:
    kind: str  # "ok", "answer-failure", "transport-failure"
    reason: str = ""  # "" for ok; "http:500", "fit", "length", "not-json", "schema", "deadline", "output-cap", ...
    proposals: tuple[state.Proposal, ...] = ()
    dropped: dict = field(default_factory=dict)  # reason -> count, from validate()
    raw: str = ""  # the model's content, at most RAW_MAX characters
    prompt_eval_count: int = 0
    eval_count: int = 0
    done_reason: str = ""
    seconds: float = 0.0
    items: tuple = ()  # a non-capture task's validated items; capture keeps using `proposals`

    def to_json(self) -> dict:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "proposals": [asdict(proposal) for proposal in self.proposals],
            "dropped": dict(self.dropped),
            "raw": self.raw,
            "prompt_eval_count": self.prompt_eval_count,
            "eval_count": self.eval_count,
            "done_reason": self.done_reason,
            "seconds": self.seconds,
        }

    @classmethod
    def from_json(cls, data: dict) -> "Answer":
        return cls(
            kind=str(data.get("kind", "")),
            reason=str(data.get("reason", "")),
            proposals=tuple(state.Proposal(**item) for item in data.get("proposals", ())),
            dropped=dict(data.get("dropped") or {}),
            raw=str(data.get("raw", "")),
            prompt_eval_count=int(data.get("prompt_eval_count") or 0),
            eval_count=int(data.get("eval_count") or 0),
            done_reason=str(data.get("done_reason", "")),
            seconds=float(data.get("seconds") or 0.0),
        )


def ask(settings: state.Settings, lay: state.Layout, url: str, model: str, turns: Sequence[state.Turn],
        env_extra: dict | None = None, task: "Task | None" = None) -> Answer:
    """Run memsync/bin/capture_extract.py under the client sandbox and classify its answer (plan: Outcomes)."""
    target = confine.loopback_url(url.rstrip("/") + "/api/chat")
    tmpdir = Path(tempfile.mkdtemp(prefix="silex-capture-client-"))
    started = time.monotonic()
    try:
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmpdir), "TMPDIR": str(tmpdir), "LANG": "en_US.UTF-8"}
        if env_extra:
            env.update({key: str(value) for key, value in env_extra.items()})
        envelope = {"url": target, "body": request(model, turns, task), "timeout": CLIENT_TIMEOUT}
        argv = [
            "/usr/bin/sandbox-exec", "-p", confine.client_profile(lay.root, settings.protected),
            settings.interpreter, "-I", "-B", str(Path(settings.root) / state.RUNNER_DIR / "capture_extract.py"),
        ]
        result = confine.run_child(argv, json.dumps(envelope).encode("utf-8"), env, CHILD_CAP, ALARM_S, KILL_S)
    finally:
        seconds = time.monotonic() - started
        shutil.rmtree(tmpdir, ignore_errors=True)

    if not result.ok:
        return Answer("transport-failure", result.reason, seconds=seconds)
    try:
        data = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Answer("transport-failure", "child", seconds=seconds)
    if not isinstance(data, dict):
        return Answer("transport-failure", "child", seconds=seconds)
    if "error" in data:
        reason = data.get("error")
        return Answer("transport-failure", reason if isinstance(reason, str) and reason else "connect", seconds=seconds)
    status = data.get("status")
    body = data.get("body")
    if not isinstance(status, int):
        return Answer("transport-failure", "child", seconds=seconds)
    if status != 200:
        raw = ""
        if isinstance(body, dict) and isinstance(body.get("error"), str):
            raw = body["error"].encode("utf-8")[:RAW_MAX].decode("utf-8", errors="ignore")
        return Answer("answer-failure", f"http:{status}", raw=raw, seconds=seconds)
    if not isinstance(body, dict):
        return Answer("answer-failure", "not-json", seconds=seconds)
    if body.get("done") is not True:
        # The server stopped mid-answer (measured: out of GPU memory gives 200, done false, a partial message).
        return Answer("transport-failure", "incomplete", seconds=seconds)
    message = body.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return Answer("answer-failure", "not-json", seconds=seconds)
    done = body.get("done_reason")
    done = done if isinstance(done, str) else ""
    prompt_eval_count = _count(body.get("prompt_eval_count"))
    eval_count = _count(body.get("eval_count"))
    raw = content.encode("utf-8")[:RAW_MAX].decode("utf-8", errors="ignore")
    if done != "stop" or prompt_eval_count >= NUM_CTX - NUM_PREDICT or prompt_eval_count + eval_count >= NUM_CTX:
        reason = "length" if done == "length" else "fit"
        return Answer("answer-failure", reason, raw=raw, prompt_eval_count=prompt_eval_count, eval_count=eval_count,
                      done_reason=done, seconds=seconds)
    try:
        parsed = json.loads(content)
    except ValueError:
        return Answer("answer-failure", "not-json", raw=raw, prompt_eval_count=prompt_eval_count,
                      eval_count=eval_count, done_reason=done, seconds=seconds)
    task = task or CAPTURE
    if not isinstance(parsed, dict) or not isinstance(parsed.get(task.key), list):
        return Answer("answer-failure", "schema", raw=raw, prompt_eval_count=prompt_eval_count,
                      eval_count=eval_count, done_reason=done, seconds=seconds)
    items, dropped = task.validate(parsed[task.key])
    if task is CAPTURE:
        return Answer("ok", "", tuple(items), dropped, raw, prompt_eval_count, eval_count, done, seconds)
    return Answer("ok", "", (), dropped, raw, prompt_eval_count, eval_count, done, seconds, tuple(items))


def _count(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class _Drop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


_BODY_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_DESC_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _proposal(item: object, key_prefix_ok: bool) -> state.Proposal:
    if not isinstance(item, dict):
        raise _Drop("not-object")
    for key in ("name", "description", "body"):
        if not isinstance(item.get(key), str):
            raise _Drop("type")
    description = item["description"]
    body = item["body"]
    if not 1 <= len(description) <= DESC_MAX:
        raise _Drop("description")
    if not 1 <= len(body) <= BODY_MAX:
        raise _Drop("body")
    if _DESC_CONTROL.search(description):
        raise _Drop("description")
    if _BODY_CONTROL.search(body):
        raise _Drop("body")
    key = state.content_key(description, body)
    name = _slug(item["name"])
    if not name:
        name = f"cap-{key[:8]}"
    elif key_prefix_ok and name.startswith("silex-probe-"):
        name = "cap-" + name
    name = name[:64].strip("-")
    if not name:
        raise _Drop("name")
    try:
        records.validate_fields("memory", name, description, "capture", body, f"proposal {name}")
    except MemsyncError:
        raise _Drop("fields") from None
    return state.Proposal(name=name, description=description, body=body)


def validate(items: list, *, key_prefix_ok: bool = True) -> tuple[tuple[state.Proposal, ...], dict]:
    """Slug names and bound fields; keep the good proposals and count the dropped ones by reason."""
    proposals: list[state.Proposal] = []
    dropped: dict[str, int] = {}
    for item in items:
        try:
            proposal = _proposal(item, key_prefix_ok)
        except _Drop as drop:
            dropped[drop.reason] = dropped.get(drop.reason, 0) + 1
            continue
        if len(proposals) >= MAX_ITEMS:
            dropped["max-items"] = dropped.get("max-items", 0) + 1
            continue
        proposals.append(proposal)
    return tuple(proposals), dropped


def source(host: str, date: str) -> str:
    return f"capture {host} {date}"


CAPTURE = Task("capture", prompt, SCHEMA, "memories", validate)
