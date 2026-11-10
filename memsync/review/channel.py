"""The channel seam: what a card says, and the four calls a chat service or the terminal provides.

Nothing here renders or sends; `LarkChannel` (T4) and `TerminalChannel` (T3) implement the protocol, and the builder
takes `shown` and `audit_cid` from the view `fit` returns (plan: Channel, The card).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterator, Protocol

FOOTER = "发布请在终端运行 memsync publish"


class ChannelError(RuntimeError):
    """A send, update or notice failed; the daily run retries sends and updates within its windows."""


class SentWithoutRef(ChannelError):
    """The message was delivered but the service returned no message id; a press supplies the ref later."""


@dataclass(frozen=True)
class CardItem:
    cid: str
    description: str
    body: str
    reason: str = ""
    label: str | None = None
    state: str = ""
    detail: str = ""


@dataclass(frozen=True)
class CardView:
    host: str
    date: str
    kept: int = 0
    dropped: int = 0
    backlog: int = 0
    pending_kept: int = 0
    items: tuple[CardItem, ...] = ()
    audit: CardItem | None = None
    omitted: int = 0
    beyond_cap: int = 0
    skipped: int = 0
    state: str = "new"
    merged_into: str | None = None
    footer: str = FOOTER

    def items_with_state(self, states: dict[str, tuple[str, str]]) -> "CardView":
        items = tuple(replace(item, state=states[item.cid][0], detail=states[item.cid][1])
                      if item.cid in states else item for item in self.items)
        return replace(self, items=items)


def merged_view(host: str, date: str, into: str) -> CardView:
    return CardView(host=host, date=date, state="merged", merged_into=into,
                    footer=f"已合并到 {into} 的卡片")


class Press(Protocol):
    event_id: str
    operator: str


class Channel(Protocol):
    name: str

    def send(self, digest, view: CardView) -> str | None: ...

    def update(self, ref: str, view: CardView) -> None: ...

    def notice(self, text: str) -> None: ...

    def presses(self) -> Iterator[Press]: ...

    def fit(self, view: CardView) -> CardView: ...


class FakeChannel:
    """A channel for tests: records every call, can fail a number of sends or updates first."""

    name = "fake"

    def __init__(self, *, max_items: int | None = None, fail_sends: int = 0, fail_updates: int = 0,
                 fail_notices: int = 0) -> None:
        self.max_items = max_items
        self.fail_sends = fail_sends
        self.fail_updates = fail_updates
        self.fail_notices = fail_notices
        self.sent: list[dict] = []
        self.updated: list[dict] = []
        self.notices: list[str] = []
        self.attempts: list[str] = []
        self.queued: list = []

    def fit(self, view: CardView) -> CardView:
        if self.max_items is None or len(view.items) <= self.max_items:
            return view
        kept = view.items[:self.max_items]
        return replace(view, items=kept, omitted=view.omitted + len(view.items) - len(kept))

    def send(self, digest, view: CardView) -> str | None:
        self.attempts.append(digest.send_uuid)
        if self.fail_sends > 0:
            self.fail_sends -= 1
            raise ChannelError("send-failed")
        self.sent.append({"digest": digest, "view": view})
        return f"ref-{len(self.sent)}"

    def update(self, ref: str, view: CardView) -> None:
        if self.fail_updates > 0:
            self.fail_updates -= 1
            raise ChannelError("update-failed")
        self.updated.append({"ref": ref, "view": view})

    def notice(self, text: str) -> None:
        if self.fail_notices > 0:
            self.fail_notices -= 1
            raise ChannelError("notice-failed")
        self.notices.append(text)

    def presses(self) -> Iterator:
        return iter(self.queued)
