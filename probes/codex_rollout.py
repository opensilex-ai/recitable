"""Find the Codex rollout of the session whose first prompt is exactly <question>, and read that turn from it.

Usage: codex_rollout.py <sessions dir> <marker file> <question> <out dir>
The probe puts a per-run nonce in <question>, so another session asking the same thing is never taken for it.
Considers rollout-*.jsonl files under <sessions dir> modified after <marker file>, skipping subagent rollouts (they
copy their parent's history), and takes the newest match. The first rollout selected is kept in
<out dir>/rollout.path and is the only one read on later calls. Prints `none`, or `pending <rollout>` /
`complete <rollout>`, and writes <out dir>/developer.txt (the developer messages that mention silex-memory) and,
once the turn's task_complete event is there, <out dir>/answer.txt (its last_agent_message).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

WRAPPER_PREFIXES = ("# AGENTS.md instructions", "<")


def events(path: Path):
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            yield json.loads(line)
        except ValueError:
            continue


def write_private(path: Path, text: str) -> None:
    """The turn can hold retrieved memory, so only the owner may read what is written from it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def text_of(payload: dict) -> str:
    return "".join(part.get("text", "") for part in payload.get("content") or [] if isinstance(part, dict))


def read_turn(path: Path, question: str) -> dict | None:
    turn, question_turn, developer, answer = None, None, [], None
    for index, item in enumerate(events(path)):
        kind, payload = item.get("type"), item.get("payload") or {}
        if index == 0 and kind == "session_meta" and isinstance(payload.get("source"), dict) and "subagent" in payload["source"]:
            return None
        if kind == "event_msg" and payload.get("type") == "task_started":
            turn = payload.get("turn_id")
        elif kind == "response_item" and payload.get("type") == "message":
            text = text_of(payload)
            if payload.get("role") == "user" and question_turn is None and not text.startswith(WRAPPER_PREFIXES):
                if text.strip() != question:
                    return None
                question_turn = turn
            elif payload.get("role") == "developer" and "silex-memory" in text:
                developer.append(text)
        elif kind == "event_msg" and payload.get("type") == "task_complete" and question_turn is not None and payload.get("turn_id") == question_turn:
            answer = payload.get("last_agent_message") or ""
            break
    if question_turn is None:
        return None
    return {"developer": developer, "answer": answer}


def main(sessions: str, marker: str, question: str, out: str) -> int:
    out_dir = Path(out)
    selected = out_dir / "rollout.path"
    if selected.exists():
        candidates = [Path(selected.read_text(encoding="utf-8"))]
    else:
        since = Path(marker).stat().st_mtime_ns
        candidates = sorted(
            (p for p in Path(sessions).rglob("rollout-*.jsonl") if p.stat().st_mtime_ns > since),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
    for path in candidates:
        found = read_turn(path, question)
        if found is None:
            continue
        write_private(selected, str(path))
        write_private(out_dir / "developer.txt", "\n\n".join(found["developer"]))
        if found["answer"] is None:
            print(f"pending {path}")
        else:
            write_private(out_dir / "answer.txt", found["answer"])
            print(f"complete {path}")
        return 0
    print("none")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print(__doc__.strip(), file=sys.stderr)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
