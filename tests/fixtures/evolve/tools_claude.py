"""Synthetic Claude tool records, containing no real credentials."""

from __future__ import annotations

import json

STAMP = "2026-11-13T10:00:00Z"


def call(call_id: str, name: str, inputs: dict[str, object]) -> dict[str, object]:
    return {
        "type": "assistant",
        "timestamp": STAMP,
        "sessionId": "fake-session",
        "uuid": f"fake-{call_id}-call",
        "message": {
            "role": "assistant",
            "content": [{
                "type": "tool_use",
                "id": call_id,
                "name": name,
                "input": inputs,
                "caller": {"type": "direct"},
            }],
        },
    }


def result(
    call_id: str,
    content: str | list[dict[str, str]],
    is_error: bool | None = None,
    interrupted: bool = False,
) -> dict[str, object]:
    block: dict[str, object] = {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": content,
    }
    if is_error is not None:
        block["is_error"] = is_error
    record: dict[str, object] = {
        "type": "user",
        "timestamp": STAMP,
        "sessionId": "fake-session",
        "uuid": f"fake-{call_id}-result",
        "message": {"role": "user", "content": [block]},
    }
    if interrupted:
        record["toolUseResult"] = {
            "stdout": "",
            "stderr": "",
            "interrupted": True,
            "isImage": False,
            "noOutputExpected": False,
        }
    return record


def encode(records: list[dict[str, object]]) -> tuple[bytes, list[int]]:
    lines = [json.dumps(record).encode("utf-8") + b"\n" for record in records]
    offsets: list[int] = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line)
    return b"".join(lines), offsets


def fixture() -> tuple[bytes, list[int]]:
    records = [
        call("fail", "Bash", {"command": "pytest -q", "description": "fake tests", "timeout": 1000}),
        result("fail", "Exit code 2\nfake failure", True),
        call("denied", "Bash", {"command": "pytest -q", "description": "fake tests"}),
        result("denied", "Permission denied", True),
        call("ok", "Bash", {"command": "pytest -q", "description": "fake tests"}),
        result("ok", [{"type": "text", "text": "fake pass"}]),
        call("edit", "Edit", {"file_path": "/fake/a.py", "old_string": "a", "new_string": "b"}),
        result("edit", "Updated", False),
        call("write", "Write", {"file_path": "/fake/b.py", "content": "fake"}),
        result("write", "Written"),
        call("bad-edit", "Edit", {"file_path": "/fake/c.py", "old_string": "a", "new_string": "b"}),
        result("bad-edit", "Denied", True),
        call("orphan", "Bash", {"command": "unpaired", "description": "fake"}),
    ]
    data, offsets = encode(records)
    return data + b"not JSON\n" + b'{"type":"assistant"', offsets
