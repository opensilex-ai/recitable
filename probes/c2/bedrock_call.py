"""Isolated Responses child, runnable with bedrock-tools' python -I.

bedrock-tools is not part of this repository. This probe expects it at
`~/.local/share/bedrock-tools`: a virtualenv holding the OpenAI SDK, a `client_config.py` that exports
`resolve_model`, and a `models.json` of Bedrock routes. Without it the probe cannot run.

The two accounting files default to `~/.local/state/agent-fleet/`, a spend ledger the author shares between
tools so that one cap covers them all. SOL_SPEND_PATH and SOL_RESERVATIONS_PATH override the two paths.
Admission and settlement share an advisory lock beside the spend file. Unknown
usage, process death, or API failure leaves the reservation open, fail-closed.

Exit codes: 0 response written; 3 cap refused (nothing sent); 4 incomplete;
5 invalid JSON; 1 failed/unaccountable. No exception or candidate text is printed.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import math
import os
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

MODEL_ROUTE = "openai.gpt-6.1-sol"
PRICE_IN, PRICE_OUT = 2.20, 11.00
MAX_INPUT_BYTES = 800_000
TEMPLATE_TOKENS = 1000


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _private_parent(path: Path) -> None:
    missing = []
    current = path.parent
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def append(path: Path, row: dict) -> None:
    _private_parent(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as handle:
        os.chmod(path, 0o600)
        handle.write((json.dumps(row, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())


def rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _money(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("accounting")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("accounting")
    return value


def committed(spend: Path, ledger: Path) -> float:
    open_reservations = {}
    for row in rows(ledger):
        if row["event"] == "admitted":
            open_reservations[row["attempt"]] = _money(row["reserved_usd"])
        elif row["event"] == "settled":
            open_reservations.pop(row["attempt"], None)
        else:
            raise ValueError("accounting")
    return sum(_money(row["usd"]) for row in rows(spend)) + sum(open_reservations.values())


@contextmanager
def accounting_lock(spend: Path):
    path = spend.with_name(spend.name + ".lock")
    _private_parent(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.chmod(path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_atomic(path: Path, data: Any) -> None:
    _private_parent(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write((json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def resolve_route(model_route: str) -> dict:
    tools = Path.home() / ".local/share/bedrock-tools"
    sys.path.insert(0, str(tools))
    from client_config import resolve_model
    config = json.loads((tools / "models.json").read_text(encoding="utf-8"))
    return resolve_model(config, model_route, "responses")


def make_client(route: dict):
    from openai import OpenAI
    from openai.providers import bedrock
    return OpenAI(
        provider=bedrock(endpoint=route["endpoint"], region=route["region"],
                         profile=route["profile"], base_url=route["base_url"], api_key=None),
        max_retries=0, timeout=900,
    )


def _invalid_constant(value: str):
    raise ValueError("json-output")


def execute(request: dict, response_path: Path, *, cap: float = 50.0,
            spend_path: Path | None = None, ledger_path: Path | None = None,
            route_resolver: Callable[[str], dict] | None = None,
            client_factory: Callable[[dict], Any] | None = None) -> int:
    """One admitted call; injection points never require an SDK or real home."""
    response_path = Path(response_path)
    try:
        response_path.unlink()
    except FileNotFoundError:
        pass
    spend = Path(spend_path) if spend_path is not None else Path(os.environ.get(
        "SOL_SPEND_PATH", str(Path.home() / ".local/state/agent-fleet/sol-spend.jsonl")))
    ledger = Path(ledger_path) if ledger_path is not None else Path(os.environ.get(
        "SOL_RESERVATIONS_PATH", str(Path.home() / ".local/state/agent-fleet/sol-reservations.jsonl")))
    try:
        cap = _money(cap)
        prompt = request["prompt"]
        maximum = request["max_output_tokens"]
        if (not isinstance(prompt, str) or type(maximum) is not int or maximum <= 0
                or request["model_route"] != MODEL_ROUTE
                or request["reasoning"] != {"effort": "high"}
                or not isinstance(request["schema"], dict)
                or not isinstance(request["schema_name"], str)
                or spend.resolve() == ledger.resolve()):
            return 1
        data = prompt.encode("utf-8")
        if len(data) > MAX_INPUT_BYTES:
            return 1
        max_input = len(data) + TEMPLATE_TOKENS
        # Round upward: even a sub-micro-dollar reservation must not be understated.
        reserve = math.ceil((max_input * PRICE_IN + maximum * PRICE_OUT)) / 1e6
        call_id = request.get("id") or "c2-" + uuid.uuid4().hex
        attempt = f"{call_id}-{uuid.uuid4().hex}"
        digest = hashlib.sha256(data).hexdigest()
        with accounting_lock(spend):
            if committed(spend, ledger) + reserve > cap:
                return 3
            append(ledger, {
                "event": "admitted", "attempt": attempt, "id": call_id, "ts": now(),
                "prompt_sha256": digest, "max_input_tokens": max_input,
                "max_output_tokens": maximum, "reserved_usd": reserve,
            })

        route = (route_resolver or resolve_route)(MODEL_ROUTE)
        with (client_factory or make_client)(route) as client:
            response = client.responses.create(
                model=route["model"], input=prompt, max_output_tokens=maximum,
                reasoning={"effort": "high"}, store=False,
                text={"format": {"type": "json_schema", "name": request["schema_name"],
                                 "schema": request["schema"], "strict": True}},
            )
        payload = response.model_dump()
        usage = payload.get("usage") or {}
        tin, tout = usage.get("input_tokens"), usage.get("output_tokens")
        if (type(tin) is not int or type(tout) is not int
                or tin < 0 or tout < 0 or tin > max_input or tout > maximum):
            return 1
        cost = round((tin * PRICE_IN + tout * PRICE_OUT) / 1e6, 6)
        with accounting_lock(spend):
            # Spend first: a crash between these durable writes double-counts,
            # rather than releasing an unrecorded charge.
            append(spend, {"date": datetime.date.today().isoformat(), "id": call_id,
                           "input_tokens": tin, "output_tokens": tout, "usd": cost})
            append(ledger, {"event": "settled", "attempt": attempt, "id": call_id,
                            "ts": now(), "settled_usd": cost})
        if payload.get("status") == "incomplete":
            return 4
        if payload.get("status") != "completed":
            return 1
        try:
            parsed = json.loads(response.output_text or "", parse_constant=_invalid_constant)
            if parsed is None:
                return 5
        except (ValueError, TypeError):
            return 5
        write_atomic(response_path, parsed)
        return 0
    except Exception:
        # Fail closed; never print exceptions that can contain a private prompt.
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="isolated C2 Bedrock Responses call")
    parser.add_argument("request", type=Path)
    parser.add_argument("response", type=Path)
    parser.add_argument("--cap", type=float, default=50.0)
    args = parser.parse_args(argv)
    try:
        request = json.loads(args.request.read_text(encoding="utf-8"))
        return execute(request, args.response, cap=args.cap)
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
