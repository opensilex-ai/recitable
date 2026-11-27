"""The weekly digest's Lark card, built from `digest.card_payload` (an allow-list), every text plain_text.

Read-only by default. With `buttons` (only while the evolve Lark listener can answer) each item gets its current state
and at most one button, 撤回 or 恢复, whose value holds lookup keys only. The card is cut to Lark's 27 KB limit by
dropping whole items from the end, so a fitted card and its index always hold the same keys."""

from __future__ import annotations

import json

CARD_LIMIT = 27 * 1024
BUTTON_TEXT = {"retract": "撤回", "restore": "恢复"}
STATE_TEXT = {"active": "状态: 有效", "archived": "状态: 已归档", "retracted": "状态: 已撤回"}
# The longest state line with the longest button (恢复, type primary): a card fitted for it fits any later state.
WORST_STATE = "archived"


def _text(content: str) -> dict:
    return {"tag": "plain_text", "content": content}


def _div(content: str) -> dict:
    return {"tag": "div", "text": _text(content)}


def _button(week: str, key: str, action: str) -> dict:
    value = {"kind": "evolve", "week": week, "key": key, "action": action}
    return {"tag": "action", "actions": [{"tag": "button", "text": _text(BUTTON_TEXT[action]),
                                          "type": "danger" if action == "retract" else "primary", "value": value}]}


def offer(state: str) -> str | None:
    """The one button a key's current state allows: live records can be retracted, archived or retracted ones restored."""
    return {"active": "retract", "archived": "restore", "retracted": "restore"}.get(state)


def card(payload: dict, buttons: dict | None = None) -> dict:
    """`buttons` is {"week": <week>, "states": {key: lifecycle state}} or None for a read-only card."""
    elements: list[dict] = []
    items = payload.get("items")
    for section in payload["sections"]:
        if items is not None and section["heading"].startswith("What changed"):
            continue
        elements.append({"tag": "hr"})
        elements.append(_div(section["heading"]))
        if section["lines"]:
            elements.append(_div("\n".join(section["lines"])))
    if items is not None:
        changed: list[dict] = [{"tag": "hr"}, _div("What changed")] if items or payload.get("left_out") else []
        for item in items:
            changed.append({"tag": "hr"})
            changed.append(_div("\n".join([item["heading"], *item["lines"]])))
            if buttons is not None:
                state = buttons["states"].get(item["key"], "")
                if state in STATE_TEXT:
                    changed.append(_div(STATE_TEXT[state]))
                action = offer(state)
                if action:
                    changed.append(_button(buttons["week"], item["key"], action))
        if payload.get("left_out"):
            changed.append(_div(f"{payload['left_out']} more items are left out to fit Lark's card limit; see the local digest"))
        if not items and not payload.get("left_out"):
            changed = [{"tag": "hr"}, _div("What changed"), _div("None.")]
        elements = changed + elements
    note = ("Press 撤回 or 恢复 to retract or restore a record on the evolve host; nothing is published until you run "
            "publish." if buttons is not None else
            "Read-only. Run the commands shown on the evolve host; the local digest (memsync digest) also shows the "
            "words behind each record.")
    elements.append({"tag": "note", "elements": [_text(note)]})
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"template": "blue", "title": _text(payload["title"])}, "elements": elements}


def card_json(payload: dict, buttons: dict | None = None) -> str:
    return json.dumps(card(payload, buttons), ensure_ascii=False, separators=(",", ":"))


def fit(payload: dict, buttons: dict | None = None, limit: int = CARD_LIMIT) -> dict:
    """The payload with whole items dropped from the end until the card fits."""
    trimmed = json.loads(json.dumps(payload))
    while len(card_json(trimmed, buttons).encode()) > limit and trimmed["items"]:
        trimmed["items"].pop()
        trimmed["left_out"] = trimmed.get("left_out", 0) + 1
    return trimmed
