"""C2's Bedrock process boundary; no SDK or credentials are loaded here.

The SDK is installed only in bedrock-tools' interpreter, a local install that
bedrock_call.py describes. Tests inject both that
interpreter path and the subprocess runner. Codex schemas remain untouched.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable

import common

HERE = Path(__file__).resolve().parent
MODEL_ROUTE = "openai.gpt-6.1-sol"
MAX_OUTPUT_TOKENS = 16384


def _nullable(schema: Any) -> Any:
    schema = copy.deepcopy(schema)
    if not isinstance(schema, dict):
        return {"anyOf": [schema, {"type": "null"}]}
    kind = schema.get("type")
    if isinstance(kind, str):
        schema["type"] = [kind, "null"] if kind != "null" else kind
    elif isinstance(kind, list):
        if "null" not in kind:
            schema["type"] = [*kind, "null"]
    else:
        return {"anyOf": [schema, {"type": "null"}]}
    if "enum" in schema and None not in schema["enum"]:
        schema["enum"].append(None)
    return schema


def _judge_schema(schema: dict) -> bool:
    item = schema.get("properties", {}).get("items", {}).get("items", {})
    props = item.get("properties", {})
    return (set(props) == {"id", "verdict", "label"}
            and props["verdict"].get("enum") == ["accept", "reject"])


def strict_schema(schema: dict) -> dict:
    """Copy a schema into Responses strict form, including the rubric's note.

    Optional properties become required nullable properties. Already-compatible
    schemas pass through by value. A nullable enum must explicitly admit null.
    """
    result = copy.deepcopy(schema)
    if _judge_schema(result):
        item = result["properties"]["items"]["items"]
        item["properties"]["note"] = {"type": "string"}
        item["required"] = [*item.get("required", []), "note"]

    def adapt(node: Any) -> Any:
        if isinstance(node, list):
            return [adapt(value) for value in node]
        if not isinstance(node, dict):
            return node
        node = {key: adapt(value) for key, value in node.items()}
        kind = node.get("type")
        if kind == "object" or (isinstance(kind, list) and "object" in kind) or "properties" in node:
            props = node.setdefault("properties", {})
            required = set(node.get("required", []))
            node["properties"] = {
                key: value if key in required else _nullable(value)
                for key, value in props.items()
            }
            node["required"] = list(props)
            node["additionalProperties"] = False
        kind = node.get("type")
        if isinstance(kind, list) and "null" in kind and "enum" in node and None not in node["enum"]:
            node["enum"].append(None)
        return node

    return adapt(result)


def build_request(prompt: str, schema: dict, *, schema_name: str = "c2_batch",
                  max_output_tokens: int = MAX_OUTPUT_TOKENS) -> dict:
    adapted = strict_schema(schema)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", schema_name)[:64] or "c2_batch"
    return {
        "id": "c2-" + uuid.uuid4().hex,
        "prompt": prompt,
        "schema": adapted,
        "schema_name": name,
        "model_route": MODEL_ROUTE,
        "max_output_tokens": max_output_tokens,
        "reasoning": {"effort": "high"},
        "store": False,
        "text": {"format": {"type": "json_schema", "name": name,
                            "schema": adapted, "strict": True}},
    }


def _child_env(batch_dir: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
    env.update({key: value for key, value in os.environ.items() if key.startswith("AWS_")})
    env["TMPDIR"] = str(batch_dir)
    return env


def run_batch(prompt: str, schema: Path, batch_dir: Path, output_path: Path, *,
              c2_root: Path, codex_home: Path | None = None, attempt: int = 1,
              interpreter: Path | str | None = None,
              subprocess_runner: Callable[..., Any] | None = None,
              timeout: float = 900, cap: float = 50.0,
              max_output_tokens: int = MAX_OUTPUT_TOKENS) -> Any:
    """Match judge.run_batch's result and failure contract."""
    del codex_home
    batch_dir = Path(batch_dir)
    output_path = Path(output_path)
    common.ensure_private_dir(batch_dir, Path(c2_root))
    try:
        output_path.unlink()
    except FileNotFoundError:
        pass
    original = common.read_json(schema)
    if not isinstance(original, dict):
        raise ValueError("judge-output")
    request_path = batch_dir / f"bedrock-request-{attempt}.json"
    common.write_json(request_path, build_request(
        prompt, original, schema_name=Path(schema).stem, max_output_tokens=max_output_tokens))
    python = interpreter or Path.home() / ".local/share/bedrock-tools/.venv/bin/python"
    argv = [str(python), "-I", str(HERE / "bedrock_call.py"),
            str(request_path.resolve()), str(output_path.resolve()), "--cap", str(cap)]
    runner = subprocess_runner or subprocess.run
    stdout_path = batch_dir / f"stdout-{attempt}.txt"
    stderr_path = batch_dir / f"stderr-{attempt}.txt"
    try:
        stdout_fd = os.open(stdout_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, common.FILE_MODE)
        with os.fdopen(stdout_fd, "wb") as stdout:
            stderr_fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, common.FILE_MODE)
            with os.fdopen(stderr_fd, "wb") as stderr:
                proc = runner(argv, stdout=stdout, stderr=stderr, cwd=str(batch_dir),
                              env=_child_env(batch_dir), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise common.JudgeTimeout("judge-timeout") from None
    except OSError:
        raise common.C2Error("judge-process") from None
    finally:
        for path in (stdout_path, stderr_path):
            if path.exists():
                os.chmod(path, common.FILE_MODE)
    if proc.returncode != 0:
        raise common.C2Error("judge-process")
    data = common.read_json(output_path)
    if data is None:
        raise ValueError("judge-output")
    os.chmod(output_path, common.FILE_MODE)
    if _judge_schema(original) and isinstance(data, dict) and isinstance(data.get("items"), list):
        # Only Bedrock asks for note. Preserve the old normaliser and stored verdicts.
        data = {**data, "items": [
            {key: value for key, value in item.items() if key != "note"}
            if isinstance(item, dict) else item
            for item in data["items"]
        ]}
    return data
