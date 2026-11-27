"""M1 and M2 signals: which sessions and turns count, the detector, quote verification, and the model questions.

Every model call goes to the private capture server through `capture.extract.ask` with its own Task. The model's
answers are stored as judgments (`model-*` evidence); code checks only what code can check (a verbatim quote, two
independent sessions, a verified repair).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .. import records
from ..capture import extract, state

AUTOMATED = (
    ("dispatch", re.compile(r"^Dispatch [a-z0-9-]+:")),
    ("follow-file", re.compile(r"^Read \S+ and follow it exactly")),
)
SKILL_BODY = "Base directory for this skill:"
# A reviewer seat's prompt: typed by a fleet, or pasted whole by the owner relaying it. Only that turn is dropped, because
# the owner's own turns in the same session still count.
_REVIEW = r"Review the plan at \S+ \(version [^)]+\) before any code is written"
REVIEW_PROMPT = re.compile(rf'^(?:{_REVIEW}|<pasted_content id="[^"]*">\s*{_REVIEW}[\s\S]*</pasted_content(?: id="[^"]*")?>\s*$)')
TURN_MAX = 2000
QUOTE_MAX = 300
QUOTE_MIN = 12
# A Chinese, Japanese or Korean rule is short in characters ("以后都用中文回复" is 8), so a quote with CJK text needs 4.
QUOTE_MIN_CJK = 4
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def long_enough(quote: str) -> bool:
    return len(quote) >= (QUOTE_MIN_CJK if _CJK.search(quote) else QUOTE_MIN)
DETECT_FORMS = ("preference", "convention", "fact", "reference")
LESSON_INPUT = {"command": 300, "output": 400, "user": 1000}
HERE = Path(__file__).resolve().parent


def normalise_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def turn_ref(text: str) -> str:
    """The evidence ref of a user turn: its normalised text alone, so a copied history repeats it (I2)."""
    return hashlib.sha256(normalise_text(text).encode()).hexdigest()[:16]


def screen(turns: list[state.Turn]) -> tuple[str | None, list[state.Turn], dict[str, int]]:
    """(why the session is automated, or None; the user turns that count; drops by reason).

    A session is excluded when any user turn is a fleet dispatch. A skill body or a pasted document drops only
    that turn, so a session that loaded a skill still counts."""
    for turn in turns:
        if turn.role != "user":
            continue
        for reason, pattern in AUTOMATED:
            if pattern.match(turn.text.lstrip()):
                return reason, [], {}
    kept: list[state.Turn] = []
    dropped: dict[str, int] = {}
    for turn in turns:
        if turn.role != "user":
            continue
        if turn.text.lstrip().startswith(SKILL_BODY):
            dropped["skill-body"] = dropped.get("skill-body", 0) + 1
        elif REVIEW_PROMPT.match(turn.text.lstrip()):
            dropped["review-prompt"] = dropped.get("review-prompt", 0) + 1
        elif len(turn.text) > TURN_MAX:
            dropped["long-turn"] = dropped.get("long-turn", 0) + 1
        else:
            kept.append(turn)
    return None, kept, dropped


@dataclass(frozen=True)
class Detected:
    form: str
    description: str
    body: str
    quote: str


@dataclass(frozen=True)
class Verified:
    detected: Detected
    ref: str


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > limit or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", value):
        return None
    return value


def _validate_detect(items: list) -> tuple[tuple, dict]:
    kept, dropped = [], {}
    for item in items:
        if not isinstance(item, dict):
            dropped["shape"] = dropped.get("shape", 0) + 1
            continue
        form = item.get("form")
        description = _text(item.get("description"), 200)
        body = _text(item.get("body"), 1200)
        quote = _text(item.get("quote"), QUOTE_MAX)
        if form not in DETECT_FORMS or not description or not body or not quote:
            dropped["shape"] = dropped.get("shape", 0) + 1
            continue
        if not long_enough(quote):
            dropped["quote-too-short"] = dropped.get("quote-too-short", 0) + 1
            continue
        if "\n" in description or records.SECRET_RE.search(description + body + quote):
            dropped["unsafe"] = dropped.get("unsafe", 0) + 1
            continue
        kept.append(Detected(form, description, body, quote))
    if len(kept) > 3:
        dropped["over-limit"] = len(kept) - 3
    return tuple(kept[:3]), dropped


def _validate_lesson(items: list) -> tuple[tuple, dict]:
    for item in items[:1]:
        if isinstance(item, dict):
            fields = [_text(item.get(k), 400) for k in ("when", "do", "avoid")]
            if all(fields) and not records.SECRET_RE.search(" ".join(fields)):  # type: ignore[arg-type]
                return (tuple(fields),), {}
    return (), ({"shape": 1} if items else {})


def _validate_same(items: list) -> tuple[tuple, dict]:
    for item in items[:1]:
        if isinstance(item, dict) and isinstance(item.get("same"), bool):
            return (item["same"],), {}
    return (), {"shape": 1}


def _items_schema(properties: dict) -> dict:
    return {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
        "type": "object", "required": list(properties), "properties": properties}}}}


def _prompt(name: str):
    return lambda: (HERE / name).read_text()


STRING = {"type": "string"}
DETECT = extract.Task("evolve-detect", _prompt("prompt-detect.txt"),
                      _items_schema({"form": STRING, "description": STRING, "body": STRING, "quote": STRING}),
                      "items", _validate_detect)
LESSON = extract.Task("evolve-lesson", _prompt("prompt-lesson.txt"),
                      _items_schema({"when": STRING, "do": STRING, "avoid": STRING}), "items", _validate_lesson)
SAME = extract.Task("evolve-same", _prompt("prompt-same.txt"), _items_schema({"same": {"type": "boolean"}}),
                    "items", _validate_same)


def verify(detected: tuple[Detected, ...], turns: list[state.Turn]) -> tuple[list[Verified], int]:
    """Keep each item whose quote is a verbatim substring of one counted user turn, after whitespace normalisation."""
    kept, dropped = [], 0
    normalised = [(normalise_text(t.text), t.text) for t in turns]
    for item in detected:
        quote = normalise_text(item.quote)
        source = next((raw for text, raw in normalised if quote and quote in text), None)
        if source is None:
            dropped += 1
        else:
            kept.append(Verified(item, turn_ref(source)))
    return kept, dropped


def detect_turns(turns: list[state.Turn]) -> list[state.Turn]:
    """What the detector reads: the counted user turns, in order."""
    return turns


def lesson_input(command: str, output_tail: str, paths: tuple[str, ...], user_text: str) -> list[state.Turn]:
    parts = [f"Command: {command[:LESSON_INPUT['command']]}",
             f"Failing output (end, secrets removed):\n{output_tail[-LESSON_INPUT['output']:]}",
             "Edited files: " + (", ".join(paths) or "none")]
    if user_text:
        parts.append(f"User words in between:\n{user_text[:LESSON_INPUT['user']]}")
    return [state.Turn("user", "\n\n".join(parts), "")]


def lesson_record(fields: tuple[str, str, str]) -> tuple[str, str]:
    """(description, body) of a lesson record from the model's when / do / avoid."""
    when, do, avoid = fields
    description = normalise_text(f"When {when[0].lower() + when[1:] if when else when}")[:200].rstrip(".")
    return description, f"When: {when}\nDo: {do}\nAvoid: {avoid}"


def same_input(a: tuple[str, str], b: tuple[str, str]) -> list[state.Turn]:
    return [state.Turn("user", f"A: {a[0]}\n{a[1]}\n\nB: {b[0]}\n{b[1]}", "")]


# ---- collection over transcripts --------------------------------------------------------------------------------


@dataclass
class Collected:
    candidates: list = None  # type: ignore[assignment]
    counts: dict = None      # type: ignore[assignment]
    cursor: dict = None      # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.candidates = self.candidates or []
        self.counts = self.counts or {}
        self.cursor = self.cursor or {}


def _bump(counts: dict, name: str, by: int = 1) -> None:
    counts[name] = counts.get(name, 0) + by


def session_start(path: Path) -> str:
    """The first timestamp in a transcript's head, or "" when it has none."""
    import json
    with path.open("rb") as handle:
        for _, line in zip(range(50), handle):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            stamp = obj.get("timestamp") if isinstance(obj, dict) else None
            if isinstance(stamp, str) and stamp:
                return stamp
    return ""


def session_cwd(data: bytes) -> str | None:
    import json
    for line in data[:200_000].splitlines()[:200]:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            cwd = obj.get("cwd") or payload.get("cwd")
            if isinstance(cwd, str) and cwd:
                return cwd
    return None


def collect(home: Path, cursor: dict, ask, *, now: float, since: float | None, deadline: float, exclude,
            clock=None) -> Collected:
    """New M1 and M2 candidates from eligible transcripts, with counts only for the run log and the digest.

    `cursor` maps a transcript key to what was already read: the text-turn cursor, the session's automated reason,
    and the failing call ids whose episodes were already turned into lessons. `ask(task, turns)` returns validated
    items, () when the model gave none, or raises ModelFailure. Model calls stop at `deadline` (monotonic)."""
    import time
    from ..capture import transcripts
    from . import episodes as episodes_mod
    from .promote import Candidate, candidate_id, project_slug

    clock = clock or time.monotonic
    out = Collected(cursor=dict(cursor))
    # Which transcript owns each user-turn ref: a turn copied into a resumed or forked transcript belongs to the one
    # that was read first, so a copy never reaches the detector as a second session (I2).
    owners: dict[str, str] = dict(out.cursor.get("_owners", {}))
    eligible, skipped = transcripts.discover(home, now, since, 30 * 60, exclude)
    # Oldest session first, so a turn copied into a fork or a resumed session is owned by the original.
    eligible.sort(key=lambda t: (session_start(t.path), str(t.path)))
    out.counts["sessions_eligible"] = len(eligible)
    for t in eligible:
        entry = dict(out.cursor.get(t.tkey) or {})
        data = t.path.read_bytes()
        fingerprint = [len(data), hashlib.sha256(data).hexdigest()]
        if entry.get("complete") == fingerprint:
            continue
        stopped = False
        session8 = f"{t.host}:{t.session[:8]}"
        project = project_slug(session_cwd(data))
        full = transcripts.snapshot(t, None, set())
        if full is None:
            _bump(out.counts, "sessions_unreadable")
            continue
        reason, kept, dropped = screen(list(full.turns))
        events, _ = transcripts.tool_events(t.host, data)
        found = episodes_mod.find(session8, events)
        first_read = "complete" not in entry and "turns" not in entry and "episodes" not in entry
        if first_read:
            for name, n in dropped.items():
                _bump(out.counts, f"turns_dropped:{name}", n)
        _bump(out.counts, f"tool_events:{t.host}", len(events) - entry.get("events", 0))
        entry["events"] = len(events)
        seen_before = set(entry.get("episodes", []))
        new_episodes = [ep for ep in found if ep.failure_call not in seen_before]
        _bump(out.counts, "episodes", len(new_episodes))
        if new_episodes:
            _bump(out.counts, "sessions_with_episodes")
        if reason:
            if first_read:
                _bump(out.counts, f"sessions_excluded:{reason}")
            entry["automated"] = reason
        else:
            if first_read:
                _bump(out.counts, "sessions_read")
            done = set(entry.get("turns", []))
            fresh = []
            for turn in kept:
                ref = turn_ref(turn.text)
                if ref in done:
                    continue
                if owners.setdefault(ref, t.tkey) != t.tkey:
                    _bump(out.counts, "turns_dropped:copied")
                    done.add(ref)
                    continue
                fresh.append(turn)
            for chunk in extract.chunks(fresh) if fresh else []:
                if clock() >= deadline:
                    _bump(out.counts, "budget_stopped_chunks")
                    stopped = True
                    break
                try:
                    items = ask(DETECT, list(chunk))
                except ModelFailure:
                    _bump(out.counts, "model_failures")
                    stopped = True
                    continue
                verified, lost = verify(items, list(chunk))
                _bump(out.counts, "quotes_dropped", lost)
                for v in verified:
                    d = v.detected
                    out.candidates.append(Candidate(candidate_id("m1", session8, v.ref, d.description), "m1", d.form,
                                                    d.description, d.body, session8, v.ref, full.last_date, project,
                                                    "quote", quote=d.quote, created=full.last_date or _today()))
                done.update(turn_ref(turn.text) for turn in chunk)
            entry["turns"] = sorted(done)
        seen = set(entry.get("episodes", []))
        for ep in found:
            if ep.failure_call in seen or not ontology_ref(ep.failure_call):
                continue
            if clock() >= deadline:
                _bump(out.counts, "budget_stopped_episodes")
                stopped = True
                break
            try:
                items = ask(LESSON, lesson_input(ep.command, ep.output_tail, ep.paths, ""))
            except ModelFailure:
                _bump(out.counts, "model_failures")
                stopped = True
                continue
            seen.add(ep.failure_call)
            if not items:
                continue
            description, body = lesson_record(items[0])
            out.candidates.append(Candidate(candidate_id("m2", session8, ep.failure_call, description), "m2", "lesson",
                                            description, body, session8, ep.failure_call, ep.date or full.last_date,
                                            project, "exit-code", command=ep.command, paths=ep.paths,
                                            created=ep.date or full.last_date or _today()))
        entry["episodes"] = sorted(seen)
        if not stopped:
            entry["complete"] = fingerprint
        out.cursor[t.tkey] = entry
    out.cursor["_owners"] = owners
    out.counts["candidates"] = len(out.candidates)
    return out


def _today() -> str:
    import datetime
    return datetime.date.today().isoformat()


class ModelFailure(Exception):
    """The private model gave no usable answer (transport or answer failure)."""


def ontology_ref(value: str) -> bool:
    from .. import ontology
    return bool(ontology.REF_RE.match(value))
