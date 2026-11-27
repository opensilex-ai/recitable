"""On-demand review views of raw typed candidates.

Only syntax rules 1 and 2 of the provenance filter are checked here. Scope and
quote provenance belong to the local filter, not to the review rendering.
"""

from __future__ import annotations

import re

LABELS = ("Kind", "Scope", "Applies when", "User wants", "User rejects", "User said")
KINDS = frozenset(("correction", "preference", "decision", "dead-end", "fact"))


def parse(body: str) -> dict[str, str] | None:
    """Return the six labelled values, or None for a syntax/kind failure.

    The first five values occupy one line each. The quote starts on the sixth
    line and may continue to the end, as specified by the quote-extraction rule.
    Labels are case-sensitive and must start at column zero.
    """
    if not isinstance(body, str):
        return None
    lines = body.splitlines()
    if len(lines) < len(LABELS):
        return None
    values = {}
    for index, label in enumerate(LABELS):
        prefix = label + ":"
        if not lines[index].startswith(prefix):
            return None
        values[label] = lines[index][len(prefix):].strip()
    if values["Kind"] not in KINDS:
        return None
    values["User said"] = " ".join([values["User said"], *lines[6:]]).strip()
    return values


# The parse-failure view is an allow-list: only lines positively recognised as
# Applies when / User wants / User rejects (and their continuations) survive, so a
# label shape nobody anticipated is dropped instead of sent.
_EDGE = "\\s>#*_`\\-\u2022\"'(\\[{"
_LABEL = re.compile(
    r"^[" + _EDGE + r"]*(?:\d+[.)]\s*)?[" + _EDGE + r"]*"
    r"(kind|scope|applies[\s_-]*when|user[\s_-]*wants|user[\s_-]*rejects|user[\s_-]*said)"
    r"[\s\"'*_`)\]]*[:\uff1a]", re.IGNORECASE)
_INLINE = re.compile(r"\b(kind|scope|user[\s_-]*said)\b[\s\"'*_`)\]]*[:\uff1a]", re.IGNORECASE)
_SAID = re.compile(r"user[\s_-]*said", re.IGNORECASE)
_KEEP = {"applies when", "user wants", "user rejects"}
_BARE = re.compile(r"[" + _EDGE + r"\d.)]*")


def _label_name(text: str) -> str:
    return re.sub(r"[\s_-]+", " ", text.lower())


def _strip_metadata(body: str) -> str:
    said = _SAID.search(body)
    if said is not None:
        body = body[:said.start()]
    kept = []
    keeping = False
    for line in body.splitlines():
        label = _LABEL.match(line)
        if label is not None:
            keeping = _label_name(label.group(1)) in _KEEP
        if not keeping:
            continue
        inline = _INLINE.search(line, label.end() if label is not None else 0)
        line = line[:inline.start()] if inline is not None else line
        if _BARE.fullmatch(line) is None:
            kept.append(line)
    return "\n".join(kept).strip()


def view(entry: dict) -> dict:
    """Keep identity/provenance raw; replace only review text for typed entries."""
    if "typed" not in entry.get("arms", []):
        return entry
    result = dict(entry)
    parsed = parse(entry["body"])
    if parsed is None:
        result["body"] = _strip_metadata(entry["body"])
    else:
        body = f"When {parsed['Applies when']}, the user wants {parsed['User wants']}."
        if parsed["User rejects"].casefold() != "none":
            body += f" The user rejects {parsed['User rejects']}."
        result["body"] = body
    return result
