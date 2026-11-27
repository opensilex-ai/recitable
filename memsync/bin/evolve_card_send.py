#!/usr/bin/env python3
"""Send the weekly evolve card to the paired Lark user. Run with the review venv's Python (lark-oapi lives only there):

    <review venv>/bin/python -I evolve_card_send.py <state dir> <payload.json>

The payload is `digest.card_payload` output (an allow-list: no quotes, commands or paths). Prints the message id.
Exits 3 when lark-oapi is not importable (the base interpreter), 1 when the send fails."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main(argv: list[str]) -> int:
    state, payload_path = Path(argv[0]), Path(argv[1])
    try:
        import lark_oapi  # noqa: F401
    except ImportError:
        print("evolve card: WARN lark-oapi is not importable here; run this with the review venv's Python", file=sys.stderr)
        return 3
    from memsync.evolve import card
    from memsync.review import lark

    config = json.loads((state / "review" / "config.json").read_text())
    app_id, open_id, secret, domain = lark.paired_app(config)
    channel = lark.LarkChannel(lark.client_for(app_id, secret, domain), open_id)
    data = json.loads(payload_path.read_text())
    payload, buttons = (data["payload"], data.get("buttons")) if "payload" in data else (data, None)
    try:
        ref = channel.send_card(card.card_json(payload, buttons))
    except Exception as error:  # the channel's own errors and the SDK's
        print(f"evolve card: FAIL {error}", file=sys.stderr)
        return 1
    print(ref)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
