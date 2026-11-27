"""The Lark channel: the card JSON, the 27 KB fit, send and update through lark-oapi, and presses from the queue.

Every text on the card is a `plain_text` element, so model text cannot inject card markup. A button's value carries
lookup keys only (digest_id, action, cid); the press handler parses them at this boundary and nothing else is trusted.
lark-oapi is imported lazily, so rendering, fitting and parsing work without it (plan: Channel, The card, F5, F6, F15).
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import replace
from typing import Any, Iterator

from .. import EXIT_INVALID, MemsyncError, command
from . import Layout
from . import channel, state
from .channel import CardItem, CardView, ChannelError

SentWithoutRef = channel.SentWithoutRef

LARK_DOMAIN = "https://open.larksuite.com"
CARD_LIMIT = 27 * 1024
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
DIGEST_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[0-9a-f]{8}$")
CID_RE = re.compile(r"^[0-9a-f]{16}$")
OUTCOME_TEXT = {
    "accepted": "已写入本机",
    "rejected": "已丢弃",
    "already-decided": "已处理过",
    "needs-terminal": "需要在终端处理",
}


def _text(content: str) -> dict:
    return {"tag": "plain_text", "content": content}


def _div(content: str) -> dict:
    return {"tag": "div", "text": _text(content)}


def _button(label: str, value: dict, kind: str = "default") -> dict:
    return {"tag": "button", "text": _text(label), "type": kind, "value": value}


def _actions(*buttons: dict) -> dict:
    return {"tag": "action", "actions": list(buttons)}


def _value(digest_id: str, action: str, cid: str | None = None) -> dict:
    value = {"digest_id": digest_id, "action": action}
    if cid is not None:
        value["cid"] = cid
    return value


def _item_text(prefix: str, item: CardItem) -> str:
    lines = [f"{prefix}{item.description}", item.body]
    if item.reason:
        lines.append(f"理由：{item.reason}")
    if item.state:
        outcome = OUTCOME_TEXT.get(item.state, item.state)
        lines.append(f"{outcome}：{item.detail}" if item.detail else outcome)
    return "\n".join(lines)


def _footer(view: CardView) -> list[str]:
    lines = []
    if view.state == "new":
        if view.omitted:
            lines.append(f"{view.omitted} 条因卡片大小留到下次")
        if view.beyond_cap:
            lines.append(f"{view.beyond_cap} 条超出每张 8 条，留到下次")
        terminal = view.pending_kept - len(view.items) - view.omitted - view.beyond_cap
        if terminal > 0:
            lines.append(f"{terminal} 条需要在终端处理（memsync inbox）")
    if view.state != "merged":
        lines.append(f"待确认共 {view.pending_kept} 条（含往日）")
    lines.append(view.footer)
    return lines


def card(view: CardView, digest_id: str | None) -> dict:
    """The interactive card for a view; without a digest id the card has no buttons."""
    elements: list[dict] = []
    if view.state != "merged":
        elements.append(_div(f"模型保留 {view.kept} 条 · 丢弃 {view.dropped} 条 · 待判 {view.backlog} 条"))
        open_items = 0
        for number, item in enumerate(view.items, 1):
            elements.append({"tag": "hr"})
            elements.append(_div(_item_text(f"{number}  ", item)))
            if not item.state:
                open_items += 1
                if digest_id:
                    elements.append(_actions(_button("丢弃", _value(digest_id, "drop", item.cid))))
        if view.audit is not None:
            label = f"（{view.audit.label}）" if view.audit.label else ""
            elements.append({"tag": "hr"})
            elements.append(_div(_item_text(f"抽查一条被丢弃的{label}：", view.audit)))
            if not view.audit.state and digest_id:
                elements.append(_actions(_button("保留它", _value(digest_id, "keep_audit", view.audit.cid))))
        if open_items and digest_id:
            elements.append(_actions(_button(f"同意以上 {open_items} 条", _value(digest_id, "accept_shown"),
                                             "primary")))
        elements.append({"tag": "hr"})
    elements.append({"tag": "note", "elements": [_text(line) for line in _footer(view)]})
    title = f"silex-memory · {view.host} · {view.date[5:] or view.date}"
    return {"config": {"update_multi": True, "wide_screen_mode": True},
            "header": {"template": "blue", "title": _text(title)},
            "elements": elements}


def card_json(view: CardView, digest_id: str | None) -> str:
    return json.dumps(card(view, digest_id), ensure_ascii=False, separators=(",", ":"))


def _placeholder(view: CardView) -> str:
    """A digest id of the real id's length: the date, a dash and eight hex digits (state.new_digest)."""
    return f"{view.date}-00000000"


def card_size(view: CardView) -> int:
    return len(card_json(view, _placeholder(view)).encode("utf-8"))


def fit(view: CardView, limit: int = CARD_LIMIT) -> CardView:
    """Drop kept items from the end, then the audit item once no kept item remains, re-rendering each time."""
    while card_size(view) > limit:
        if view.items:
            view = replace(view, items=view.items[:-1], omitted=view.omitted + 1)
        elif view.audit is not None:
            view = replace(view, audit=None)
        else:
            break
    return view


def press_of(data: Any) -> state.Press | None:
    """A Press from a card.action.trigger event, or None when any lookup key is missing or malformed."""
    event = getattr(data, "event", None)
    event_id = getattr(getattr(data, "header", None), "event_id", None)
    operator = getattr(getattr(event, "operator", None), "open_id", None)
    ref = getattr(getattr(event, "context", None), "open_message_id", None)
    value = getattr(getattr(event, "action", None), "value", None)
    if not isinstance(value, dict) or not isinstance(event_id, str) or not EVENT_ID_RE.match(event_id):
        return None
    digest_id, action, cid = value.get("digest_id"), value.get("action"), value.get("cid")
    if not isinstance(operator, str) or not operator:
        return None
    if not isinstance(digest_id, str) or not DIGEST_ID_RE.match(digest_id) or action not in state.ACTIONS:
        return None
    if cid is not None and (not isinstance(cid, str) or not CID_RE.match(cid)):
        return None
    if (action == "accept_shown") != (cid is None):
        return None
    return state.Press(event_id=event_id, operator=operator, ref=ref if isinstance(ref, str) and ref else None,
                       digest_id=digest_id, action=action, cid=cid)


def client_for(app_id: str, app_secret: str, domain: str = LARK_DOMAIN):
    import lark_oapi as lark

    return (lark.Client.builder().app_id(app_id).app_secret(app_secret).domain(domain)
            .log_level(lark.LogLevel.WARNING).build())


def _checked(response: Any, what: str) -> Any:
    if not response.success():
        raise ChannelError(f"{what}-failed: code {response.code}")
    return response


class LarkChannel:
    """One paired user's direct chat with the app bot. With `lay`, `presses()` yields queued presses oldest first
    (waiting for new ones when given a wake event) and `update` finds the digest behind a ref; without `lay` there are
    no presses, so the daily run's channel can never apply a press beside the listener's worker."""

    name = "lark"

    def __init__(self, client: Any, open_id: str, *, lay: Layout | None = None,
                 wake: threading.Event | None = None, poll: float = 30.0) -> None:
        self.client = client
        self.open_id = open_id
        self.lay = lay
        self.wake = wake
        self.poll = poll

    def fit(self, view: CardView) -> CardView:
        return fit(view)

    def _create(self, msg_type: str, content: str, uuid: str | None) -> Any:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        body = CreateMessageRequestBody.builder().receive_id(self.open_id).msg_type(msg_type).content(content)
        if uuid is not None:
            body = body.uuid(uuid)
        request = CreateMessageRequest.builder().receive_id_type("open_id").request_body(body.build()).build()
        try:
            response = self.client.im.v1.message.create(request)
        except Exception as error:
            raise ChannelError(f"{msg_type}-failed: {type(error).__name__}") from None
        return _checked(response, msg_type)

    def send(self, digest: state.Digest, view: CardView) -> str:
        response = self._create("interactive", card_json(view, digest.id), digest.send_uuid)
        ref = getattr(response.data, "message_id", None)
        if not isinstance(ref, str) or not ref:
            raise SentWithoutRef("interactive-sent-without-message-id")
        return ref

    def update(self, ref: str, view: CardView) -> None:
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        body = PatchMessageRequestBody.builder().content(card_json(view, self._digest_for(ref))).build()
        request = PatchMessageRequest.builder().message_id(ref).request_body(body).build()
        try:
            response = self.client.im.v1.message.patch(request)
        except Exception as error:
            raise ChannelError(f"update-failed: {type(error).__name__}") from None
        _checked(response, "update")

    def send_card(self, card: str, uuid: str | None = None) -> str:
        """Send ready card JSON (another card type than the review card, such as the evolve card); its message id."""
        response = self._create("interactive", card, uuid)
        ref = getattr(response.data, "message_id", None)
        if not isinstance(ref, str) or not ref:
            raise SentWithoutRef("interactive-sent-without-message-id")
        return ref

    def update_card(self, ref: str, card: str) -> None:
        """Replace a sent card's content with ready card JSON (the card must set update_multi)."""
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        body = PatchMessageRequestBody.builder().content(card).build()
        request = PatchMessageRequest.builder().message_id(ref).request_body(body).build()
        try:
            response = self.client.im.v1.message.patch(request)
        except Exception as error:
            raise ChannelError(f"update-failed: {type(error).__name__}") from None
        _checked(response, "update")

    def notice(self, text: str) -> None:
        self._create("text", json.dumps({"text": text}, ensure_ascii=False), None)

    def _digest_for(self, ref: str) -> str | None:
        if self.lay is None:
            return None
        return next((digest.id for digest in state.digests(self.lay) if digest.ref == ref), None)

    def presses(self) -> Iterator[state.Press]:
        if self.lay is None:
            return
        while True:
            pending = state.pending_presses(self.lay)
            if pending:
                yield pending[0]
                continue
            if self.wake is None:
                return
            self.wake.wait(self.poll)
            self.wake.clear()


def paired_app(config: dict, secret_reader=None) -> tuple[str, str, str, str]:
    """(app id, paired open_id, app secret, domain) from config.json and the keychain; fails closed."""
    from .secret import app_secret

    app_id, open_id = config.get("app_id"), config.get("open_id")
    if not app_id or not open_id:
        raise MemsyncError(EXIT_INVALID, f"review is not paired with Lark; run {command()} review pair")
    return app_id, open_id, (secret_reader or app_secret)(app_id), config.get("domain") or LARK_DOMAIN


def channel_from_config(config: dict, *, lay: Layout | None = None, wake: threading.Event | None = None,
                        secret_reader=None) -> LarkChannel:
    """The paired user's channel. Only the listener passes `lay`, which makes it the one consumer of presses."""
    app_id, open_id, secret, domain = paired_app(config, secret_reader)
    return LarkChannel(client_for(app_id, secret, domain), open_id, lay=lay, wake=wake)
