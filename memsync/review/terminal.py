"""The terminal channel: the card view printed to stdout, and keys read for presses.

It is the test channel and the open-source default: `send` prints the card and returns a local ref, `update` reprints it
after a press, and `presses` turns one key into one `Press` with a fresh event id and the digest's ref. All model text
goes through `cli.safe`, so a candidate cannot drive the terminal.
"""

from __future__ import annotations

import secrets
import sys
import time
from dataclasses import replace
from typing import Callable, Iterator, TextIO

from ..capture import cli as capture_cli
from . import state
from .channel import CardView, Channel, FOOTER
from .daily import CARD_ITEMS

ACCEPT = "a"
DROP = "d"
KEEP_AUDIT = "k"
QUIT = "q"
HINT = "keys: a accept the shown items, d<N> drop item N, k keep the audit item, q quit"
MARKS = {"accepted": "[written]", "rejected": "[dropped]", "needs-terminal": "[needs the terminal]"}


def _markup(view: CardView) -> list[str]:
    lines = [f"silex-memory · {capture_cli.safe(view.host)} · {capture_cli.safe(view.date)}"]
    if view.state == "merged":
        lines.append(f"merged into {capture_cli.safe(view.merged_into or '')}")
        if view.footer:
            lines.append(capture_cli.safe(view.footer))
        return lines
    lines.append(f"kept {view.kept} · dropped {view.dropped} · unjudged {view.backlog} · kept pending {view.pending_kept}")
    for number, item in enumerate(view.items, 1):
        mark = MARKS.get(item.state, "[drop]")
        lines.append("")
        lines.append(f"{number}  {capture_cli.safe(item.description)}  {mark}")
        for line in capture_cli.safe(item.body, keep_newlines=True).rstrip("\n").split("\n"):
            lines.append(f"   {line}")
        if item.reason:
            lines.append(f"   reason: {capture_cli.safe(item.reason)}")
        if item.detail:
            lines.append(f"   {capture_cli.safe(item.detail)}")
    if view.audit is not None:
        audit = view.audit
        lines.append("")
        lines.append(f"audit, dropped with label {capture_cli.safe(audit.label or '')}: {capture_cli.safe(audit.description)}"
                     f"  {MARKS.get(audit.state, '[keep it]')}")
        for line in capture_cli.safe(audit.body, keep_newlines=True).rstrip("\n").split("\n"):
            lines.append(f"   {line}")
        if audit.reason:
            lines.append(f"   reason: {capture_cli.safe(audit.reason)}")
    if view.omitted or view.beyond_cap or view.skipped:
        lines.append("")
        lines.append(f"{view.omitted} left out by size, {view.beyond_cap} beyond this card's cap,"
                     f" {view.skipped} need the terminal (name or length)")
    lines.append("")
    if view.items:
        lines.append(f"[ a ] accept the {len(view.items)} shown")
    if view.audit is not None:
        lines.append("[ k ] keep the audit item")
    lines.append("[ q ] quit")
    if view.footer and view.footer != FOOTER:
        lines.append(capture_cli.safe(view.footer))
    return lines


class TerminalChannel:
    name = "terminal"

    def __init__(self, *, operator: str = "terminal", out: TextIO | None = None,
                 read: Callable[[str], str] | None = None, max_items: int | None = CARD_ITEMS,
                 now: Callable[[], float] = time.time) -> None:
        self.operator = operator
        self.out = out if out is not None else sys.stdout
        self.read = read if read is not None else self._stdin
        self.max_items = max_items
        self.now = now
        self.digest: state.Digest | None = None
        self.ref: str | None = None
        self.view: CardView | None = None

    @staticmethod
    def _stdin(prompt: str) -> str:
        return input(prompt)

    def _say(self, line: str) -> None:
        print(line, file=self.out)

    def send(self, digest, view: CardView) -> str | None:
        self.digest, self.view = digest, view
        self.ref = f"terminal-{digest.id}"
        for line in _markup(view):
            self._say(line)
        return self.ref

    def update(self, ref: str, view: CardView) -> None:
        self.view = view
        self._say("")
        for line in _markup(view):
            self._say(line)

    def notice(self, text: str) -> None:
        self._say(f"silex-memory: {capture_cli.safe(text)}")

    def fit(self, view: CardView) -> CardView:
        limit = self.max_items
        if limit is None or len(view.items) <= limit:
            return view
        kept = view.items[:limit]
        return replace(view, items=kept, omitted=view.omitted + len(view.items) - len(kept))

    def presses(self) -> Iterator[state.Press]:
        if self.digest is None or self.view is None:
            return
        while True:
            try:
                answer = self.read("> ")
            except (EOFError, StopIteration):
                return
            key = (answer or "").strip().lower()
            if key == QUIT:
                return
            press = self._press(key)
            if press is not None:
                yield press

    def _press(self, key: str) -> state.Press | None:
        assert self.digest is not None and self.view is not None
        if key == ACCEPT and self.view.items:
            return self._new("accept_shown", None)
        if key == KEEP_AUDIT and self.view.audit is not None:
            return self._new("keep_audit", self.view.audit.cid)
        if key.startswith(DROP) and key[1:].isdigit():
            number = int(key[1:])
            if 1 <= number <= len(self.view.items):
                return self._new("drop", self.view.items[number - 1].cid)
        self._say(HINT)
        return None

    def _new(self, action: str, cid: str | None) -> state.Press:
        assert self.digest is not None
        return state.Press(event_id=secrets.token_hex(8), operator=self.operator, ref=self.ref,
                           digest_id=self.digest.id, action=action, cid=cid)
