"""Synthetic current and older Codex tool records."""

from __future__ import annotations

import json

STAMP = "2026-11-13T10:00:00Z"
PATCH = (
    "*** Begin Patch\n"
    "*** Update File: fake/a.py\n"
    "@@\n-old\n+new\n"
    "*** Add File: fake/b.py\n"
    "+fake\n"
    "*** End Patch"
)


def record(payload: dict[str, object]) -> dict[str, object]:
    return {
        "type": "response_item",
        "timestamp": STAMP,
        "payload": payload,
        "ordinal": 1,
        "metadata": {},
    }


def call(call_id: str, source: str, name: str = "exec") -> dict[str, object]:
    return record({
        "type": "custom_tool_call",
        "name": name,
        "call_id": call_id,
        "input": source,
        "status": "completed",
        "id": f"fake-{call_id}",
    })


def result(call_id: str, text: str) -> dict[str, object]:
    return record({
        "type": "custom_tool_call_output",
        "call_id": call_id,
        "output": [{"type": "input_text", "text": text}],
    })


def encode(records: list[dict[str, object]]) -> tuple[bytes, list[int]]:
    lines = [json.dumps(item).encode("utf-8") + b"\n" for item in records]
    offsets: list[int] = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line)
    return b"".join(lines), offsets


def fixture() -> tuple[bytes, list[int]]:
    records = [
        call("fail", 'const raw = await tools.exec_command({cmd: "pytest -q", workdir: "/fake", max_output_tokens: 4000}); text(raw)'),
        result("fail", "fake failure\nexit_code: 1"),
        call("ok", "const raw = await tools.exec_command({cmd: 'pytest -q'}); text(raw)"),
        result("ok", 'fake pass\n"exit_code": 0'),
        call("multi", 'await tools.exec_command({cmd: "a"}); await tools.exec_command({cmd: "b"});'),
        result("multi", "exit_code: 0"),
        call("template", "await tools.exec_command({cmd: `pytest ${flags}`});"),
        result("template", "exit_code: 0"),
        call("patch", f"await tools.apply_patch(`{PATCH}`);"),
        result("patch", "fake patch applied"),
        record({
            "type": "function_call",
            "name": "shell",
            "call_id": "legacy",
            "arguments": json.dumps({"command": ["bash", "-lc", "unittest -q"]}),
        }),
        record({
            "type": "function_call_output",
            "call_id": "legacy",
            "output": json.dumps({"output": "fake legacy failure", "metadata": {"exit_code": 3}}),
        }),
        call("orphan", 'await tools.exec_command({cmd: "unpaired"});'),
        {
            "type": "event_msg",
            "timestamp": STAMP,
            "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "duplicate", "input": 'tools.exec_command({cmd: "ignored"})'},
            "ordinal": 2,
            "metadata": {},
        },
    ]
    data, offsets = encode(records)
    return data + b"not JSON\n" + b'{"type":"response_item"', offsets
