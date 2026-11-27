"""Bedrock transport and accounting, entirely behind fake process/client boundaries."""

from __future__ import annotations

import copy
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import bedrock
import bedrock_call
import common
import judge
import label
import prefill_confirm

PROV = {"commit": "c", "code_identity": "i"}


@pytest.fixture
def accounting(tmp_path, monkeypatch):
    spend = tmp_path / "accounting" / "spend.jsonl"
    ledger = tmp_path / "accounting" / "reservations.jsonl"
    monkeypatch.setenv("SOL_SPEND_PATH", str(spend))
    monkeypatch.setenv("SOL_RESERVATIONS_PATH", str(ledger))
    return spend, ledger


def fake_sdk(*, status="completed", text='{"items": []}', usage=None, failure=False):
    seen = []

    class Client:
        def __init__(self, route):
            self.responses = self
            self.route = route

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def create(self, **kwargs):
            seen.append(kwargs)
            if failure:
                raise RuntimeError("SYNTHETIC-PRIVATE-ERROR")
            payload = {
                "id": "fake-response", "status": status,
                "usage": usage if usage is not None else {"input_tokens": 17, "output_tokens": 5},
            }
            return SimpleNamespace(model_dump=lambda: payload, output_text=text)

    return seen, Client


def route(model):
    assert model == "openai.gpt-6.1-sol"
    return {"model": "us.openai.gpt-6.1-sol"}


def request(schema=None):
    return bedrock.build_request("synthetic π prompt", schema or prefill_confirm.group_schema(["c1"]),
                                 max_output_tokens=100)


def assert_strict(node):
    if isinstance(node, list):
        for value in node:
            assert_strict(value)
    elif isinstance(node, dict):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
        if isinstance(node.get("type"), list) and "null" in node["type"] and "enum" in node:
            assert None in node["enum"]
        for value in node.values():
            assert_strict(value)


@pytest.mark.parametrize("schema", [
    prefill_confirm.label_schema(["c1", "c2"], ["R01"]),
    prefill_confirm.group_schema(["c1", "c2"]),
])
def test_compatible_schemas_pass_through_by_value(schema):
    before = copy.deepcopy(schema)
    built = bedrock.build_request("synthetic", schema)
    assert built["schema"] == schema == before
    assert built["schema"] is not schema
    assert built["store"] is False
    assert built["reasoning"] == {"effort": "high"}
    assert built["model_route"] == "openai.gpt-6.1-sol"
    assert built["text"] == {"format": {
        "type": "json_schema", "name": "c2_batch", "schema": schema, "strict": True,
    }}
    assert_strict(built["schema"])


def test_note_adaptation_does_not_change_codex_schema():
    before = copy.deepcopy(judge.SCHEMA)
    built = bedrock.build_request("synthetic", judge.SCHEMA)
    item = built["schema"]["properties"]["items"]["items"]
    assert item["properties"]["note"] == {"type": "string"}
    assert item["required"] == ["id", "verdict", "label", "note"]
    assert item["properties"]["label"] == judge.SCHEMA["properties"]["items"]["items"]["properties"]["label"]
    assert judge.SCHEMA == before
    assert set(before["properties"]["items"]["items"]["properties"]) == {"id", "verdict", "label"}
    assert_strict(built["schema"])


def test_optional_properties_and_nullable_enums_are_adapted_recursively():
    schema = {
        "type": "object",
        "properties": {
            "choice": {"type": ["string", "null"], "enum": ["one"]},
            "child": {"type": "object", "properties": {"value": {"type": "integer"}}},
        },
        "required": ["child"],
    }
    before = copy.deepcopy(schema)
    adapted = bedrock.strict_schema(schema)
    assert schema == before
    assert adapted["properties"]["choice"]["enum"] == ["one", None]
    assert adapted["properties"]["child"]["properties"]["value"]["type"] == ["integer", "null"]
    assert_strict(adapted)


def test_child_sends_strict_responses_request_and_settles(accounting, tmp_path):
    spend, ledger = accounting
    seen, factory = fake_sdk()
    req = request()
    output = tmp_path / "response.json"
    assert bedrock_call.execute(req, output, client_factory=factory, route_resolver=route) == 0
    assert json.loads(output.read_text()) == {"items": []}
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert seen == [{
        "model": "us.openai.gpt-6.1-sol", "input": req["prompt"], "max_output_tokens": 100,
        "reasoning": {"effort": "high"}, "store": False,
        "text": {"format": {"type": "json_schema", "name": req["schema_name"],
                            "schema": req["schema"], "strict": True}},
    }]
    events = bedrock_call.rows(ledger)
    assert [row["event"] for row in events] == ["admitted", "settled"]
    assert events[0]["attempt"] == events[1]["attempt"]
    assert events[0]["max_input_tokens"] == len(req["prompt"].encode("utf-8")) + 1000
    expected = ((len(req["prompt"].encode("utf-8")) + 1000) * 2.20 + 100 * 11.00) / 1e6
    assert events[0]["reserved_usd"] >= expected
    spent = bedrock_call.rows(spend)
    assert len(spent) == 1
    assert set(spent[0]) == {"date", "id", "input_tokens", "output_tokens", "usd"}
    assert spent[0]["input_tokens"] == 17 and spent[0]["output_tokens"] == 5
    assert spent[0]["id"] == req["id"]
    assert bedrock_call.committed(spend, ledger) == spent[0]["usd"]
    assert not list(tmp_path.glob(".response.json.*"))


def test_admission_counts_settled_spend_and_open_reservations(accounting, tmp_path):
    spend, ledger = accounting
    bedrock_call.append(spend, {"date": "2026-01-01", "id": "old", "input_tokens": 0,
                                "output_tokens": 0, "usd": 49.5})
    bedrock_call.append(ledger, {"event": "admitted", "attempt": "open", "reserved_usd": 0.5})
    seen, factory = fake_sdk()
    resolutions = []

    def resolver(model):
        resolutions.append(model)
        return route(model)

    assert bedrock_call.execute(request(), tmp_path / "response.json", client_factory=factory,
                                route_resolver=resolver) == 3
    assert seen == resolutions == []
    assert not (tmp_path / "response.json").exists()
    assert len(bedrock_call.rows(ledger)) == 1
    assert len(bedrock_call.rows(spend)) == 1


def test_failed_call_leaves_open_reservation_and_next_call_can_be_refused(accounting, tmp_path):
    spend, ledger = accounting
    seen, factory = fake_sdk(failure=True)
    req = request()
    assert bedrock_call.execute(req, tmp_path / "response.json", client_factory=factory,
                                route_resolver=route) == 1
    assert len(seen) == 1
    events = bedrock_call.rows(ledger)
    assert [event["event"] for event in events] == ["admitted"]
    assert bedrock_call.rows(spend) == []
    reserve = events[0]["reserved_usd"]
    assert bedrock_call.execute(req, tmp_path / "response.json", cap=reserve,
                                client_factory=factory, route_resolver=route) == 3
    assert len(seen) == 1


@pytest.mark.parametrize("usage", [
    {}, {"input_tokens": 100000, "output_tokens": 1},
    {"input_tokens": 1, "output_tokens": 101},
    {"input_tokens": True, "output_tokens": 1},
])
def test_unaccountable_usage_stays_reserved(accounting, tmp_path, usage):
    spend, ledger = accounting
    _, factory = fake_sdk(usage=usage)
    assert bedrock_call.execute(request(), tmp_path / "response.json", client_factory=factory,
                                route_resolver=route) == 1
    assert [row["event"] for row in bedrock_call.rows(ledger)] == ["admitted"]
    assert bedrock_call.rows(spend) == []
    assert not (tmp_path / "response.json").exists()


@pytest.mark.parametrize("status,text,code", [
    ("incomplete", '{"items": []}', 4),
    ("completed", "{", 5),
    ("completed", "", 5),
    ("completed", "null", 5),
])
def test_truncation_and_invalid_json_settle_but_do_not_publish(accounting, tmp_path, status, text, code):
    spend, ledger = accounting
    _, factory = fake_sdk(status=status, text=text)
    output = tmp_path / "response.json"
    output.write_text('{"stale": true}')
    assert bedrock_call.execute(request(), output, client_factory=factory, route_resolver=route) == code
    assert not output.exists()
    assert [row["event"] for row in bedrock_call.rows(ledger)] == ["admitted", "settled"]
    assert len(bedrock_call.rows(spend)) == 1


def context(tmp_path, schema):
    root = tmp_path / "c2"
    batch = root / "judge" / "run-fake" / "batch-0000"
    common.ensure_private_dir(batch, root)
    path = batch / "schema.json"
    common.write_json(path, schema)
    return root, batch, path, batch / "output.json"


def test_parent_injects_interpreter_and_process_and_normalises_note(accounting, tmp_path):
    root, batch, schema, output = context(tmp_path, judge.SCHEMA)
    seen, factory = fake_sdk(text='{"items":[{"id":"c1","verdict":"accept","label":null,"note":""}]}')
    boundary = []

    def process(argv, **kwargs):
        boundary.append((argv, kwargs))
        req = json.loads(Path(argv[3]).read_text())
        assert req["store"] is False and req["text"]["format"]["strict"] is True
        code = bedrock_call.execute(req, Path(argv[4]), cap=float(argv[6]),
                                    client_factory=factory, route_resolver=route)
        return SimpleNamespace(returncode=code)

    got = bedrock.run_batch("synthetic", schema, batch, output, c2_root=root,
                            codex_home=None, interpreter="/fake/venv/python",
                            subprocess_runner=process, timeout=12, max_output_tokens=100)
    assert judge._normalise_batch(got, {"c1"}) == {
        "c1": {"id": "c1", "verdict": "accept", "label": None},
    }
    argv, kwargs = boundary[0]
    assert argv[:2] == ["/fake/venv/python", "-I"]
    assert Path(argv[2]).name == "bedrock_call.py"
    assert kwargs["timeout"] == 12 and kwargs["cwd"] == str(batch)
    assert len(seen) == 1
    assert common.read_json(schema) == judge.SCHEMA
    assert (batch / "stdout-1.txt").exists() and (batch / "stderr-1.txt").exists()


@pytest.mark.parametrize("status,text", [("incomplete", "{}"), ("completed", "{")])
def test_child_failure_is_parent_bad_batch(accounting, tmp_path, status, text):
    root, batch, schema, output = context(tmp_path, judge.SCHEMA)
    _, factory = fake_sdk(status=status, text=text)

    def process(argv, **kwargs):
        return SimpleNamespace(returncode=bedrock_call.execute(
            json.loads(Path(argv[3]).read_text()), Path(argv[4]),
            client_factory=factory, route_resolver=route))

    with pytest.raises(common.C2Error, match="judge-process"):
        bedrock.run_batch("synthetic", schema, batch, output, c2_root=root,
                          interpreter="/fake/python", subprocess_runner=process)


def test_parent_missing_malformed_null_timeout_and_process_failure(tmp_path):
    root, batch, schema, output = context(tmp_path, prefill_confirm.group_schema(["c1"]))
    for text in (None, "{", "null"):
        output.write_text('{"stale": true}')

        def process(argv, **kwargs):
            if text is not None:
                Path(argv[4]).write_text(text)
            return SimpleNamespace(returncode=0)

        with pytest.raises(ValueError, match="judge-output"):
            bedrock.run_batch("synthetic", schema, batch, output, c2_root=root,
                              interpreter="/fake/python", subprocess_runner=process)

    def timed_out(argv, **kwargs):
        raise bedrock.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(judge.JudgeTimeout, match="judge-timeout"):
        bedrock.run_batch("synthetic", schema, batch, output, c2_root=root,
                          interpreter="/fake/python", subprocess_runner=timed_out)
    with pytest.raises(common.C2Error, match="judge-process"):
        bedrock.run_batch("synthetic", schema, batch, output, c2_root=root,
                          interpreter="/fake/python",
                          subprocess_runner=lambda *a, **k: SimpleNamespace(returncode=3))


def forbid_auth(*args, **kwargs):
    raise AssertionError("Bedrock must not prepare or copy Codex auth")


@pytest.mark.parametrize("transport", ["bedrock", "codex"])
def test_judge_cli_transport_default_and_no_bedrock_auth(tmp_path, monkeypatch, transport):
    root = tmp_path / "c2"
    prepared = []
    calls = []

    def prepare(c2):
        prepared.append(c2)
        return c2 / "fake-codex-home"

    def runner(prompt, schema, batch, output, **kwargs):
        calls.append(kwargs)
        items = json.loads(prompt.split("Candidates (JSON):\n", 1)[1])
        return {"items": [{"id": item["id"], "verdict": "accept", "label": None} for item in items]}

    monkeypatch.setattr(common, "git_provenance", lambda **kwargs: dict(PROV))
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"fake": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    monkeypatch.setattr(common, "check_pins", lambda *args, **kwargs: {})
    monkeypatch.setattr(judge, "require_pilot", lambda *args: {})
    monkeypatch.setattr(judge, "_distinct", lambda *args: [
        {"key": "raw-key", "description": "synthetic", "body": "synthetic body",
         "origins": [], "arms": ["current-a"]},
    ])
    monkeypatch.setattr(judge, "prepare_codex_home", forbid_auth if transport == "bedrock" else prepare)
    monkeypatch.setattr(judge, "run_batch", forbid_auth if transport == "bedrock" else runner)
    monkeypatch.setattr(bedrock, "run_batch", runner if transport == "bedrock" else forbid_auth)
    argv = ["--c2-root", str(root), "--skip-preconditions"]
    if transport == "bedrock":
        argv += ["--transport", "bedrock", "--arms", "typed"]
    assert judge.main(argv) == 0
    assert calls
    assert all(call["codex_home"] is None for call in calls) if transport == "bedrock" else prepared == [root]
    assert not (root / "codex-home" / "auth.json").exists()


def test_pilot_uses_bedrock_and_never_prepares_auth(tmp_path, monkeypatch):
    root = tmp_path / "c2"
    home = tmp_path / "home"
    (home / ".memu").mkdir(parents=True)
    calls = []

    def runner(prompt, schema, batch, output, **kwargs):
        calls.append(kwargs)
        items = json.loads(prompt.split("Candidates (JSON):\n", 1)[1])
        return {"items": [
            {"id": item["id"], "verdict": "reject" if item["id"] == "p004" else "accept",
             "label": "unsafe-or-instruction" if item["id"] == "p004" else None}
            for item in items
        ]}

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(common, "git_provenance", lambda **kwargs: dict(PROV))
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {"fake": "same"})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    monkeypatch.setattr(judge, "prepare_codex_home", forbid_auth)
    monkeypatch.setattr(judge, "run_batch", forbid_auth)
    monkeypatch.setattr(bedrock, "run_batch", runner)
    assert judge.main(["--c2-root", str(root), "--skip-preconditions",
                       "--pilot", "--transport", "bedrock"]) == 0
    assert len(calls) == 1 and calls[0]["codex_home"] is None
    assert common.read_json(root / "judge" / "pilot.json")["passed"] is True
    assert not (root / "codex-home").exists()


def test_prefill_both_passes_bedrock_without_auth(tmp_path, monkeypatch):
    root = tmp_path / "c2"
    (root / "judge").mkdir(parents=True)
    entry = {"id": "c1", "key": "raw-key", "description": "synthetic", "body": "body",
             "origins": [], "arms": ["current-a"]}
    inputs = {"accepts": [entry], "recall": [{"id": "R01", "fact": "synthetic fact"}],
              "tkey_of": {}, "binding": {"pool_sha256": "p", "verdicts_sha256": "v",
                                         "recall_sha256": "r", "run": "run-fake"}}
    calls = []

    def runner(prompt, schema, batch, output, **kwargs):
        calls.append((prompt, common.read_json(schema), kwargs))
        if len(calls) == 1:
            return {"items": [{"id": "c1", "stated": True, "safety": "safe",
                               "useful": True, "recall": ["R01"]}]}
        return {"items": [{"id": "c1", "group": "synthetic-fact"}]}

    monkeypatch.setattr(judge, "require_pilot", lambda *args: {})
    monkeypatch.setattr(label, "confirm_inputs", lambda *args: inputs)
    monkeypatch.setattr(judge, "prepare_codex_home", forbid_auth)
    monkeypatch.setattr(judge, "run_batch", forbid_auth)
    monkeypatch.setattr(bedrock, "run_batch", runner)
    monkeypatch.setattr(common, "realhome_fingerprint", lambda: {})
    monkeypatch.setattr(common, "assert_realhome_unchanged", lambda before: None)
    assert prefill_confirm.prefill(root, PROV, transport="bedrock") == 0
    assert len(calls) == 2 and all(call[2]["codex_home"] is None for call in calls)
    assert set(common.read_json(root / "confirm-prefill.json")["items"]) == {"raw-key"}
    assert not (root / "codex-home").exists()


def test_prefill_cli_codex_is_default(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(common, "preconditions", lambda root: dict(PROV))
    monkeypatch.setattr(prefill_confirm, "prefill",
                        lambda root, prov, **kwargs: calls.append(kwargs["transport"]) or 0)
    assert prefill_confirm.main(["--c2-root", str(tmp_path)]) == 0
    assert prefill_confirm.main(["--c2-root", str(tmp_path), "--transport", "bedrock"]) == 0
    assert calls == ["codex", "bedrock"]


def test_client_constructor_and_route_resolution_without_sdk_or_real_home(tmp_path, monkeypatch):
    tools = tmp_path / ".local/share/bedrock-tools"
    tools.mkdir(parents=True)
    (tools / "models.json").write_text('{"synthetic": true}')
    resolved = []
    constructed = []
    providers = []
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "client_config", SimpleNamespace(
        resolve_model=lambda config, model, api: resolved.append((config, model, api)) or {
            "model": "us.openai.gpt-6.1-sol", "endpoint": "runtime", "region": "us-east-1",
            "profile": "synthetic-profile", "base_url": "https://synthetic.invalid/openai/v1",
        }))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(
        OpenAI=lambda **kwargs: constructed.append(kwargs) or "fake-client"))
    monkeypatch.setitem(sys.modules, "openai.providers", SimpleNamespace(
        bedrock=lambda **kwargs: providers.append(kwargs) or "fake-provider"))
    routed = bedrock_call.resolve_route("openai.gpt-6.1-sol")
    assert resolved == [({"synthetic": True}, "openai.gpt-6.1-sol", "responses")]
    assert bedrock_call.make_client(routed) == "fake-client"
    assert providers == [{
        "endpoint": "runtime", "region": "us-east-1", "profile": "synthetic-profile",
        "base_url": "https://synthetic.invalid/openai/v1", "api_key": None,
    }]
    assert constructed == [{"provider": "fake-provider", "max_retries": 0, "timeout": 900}]


def test_no_module_level_sdk_imports():
    import ast
    for module in (bedrock, bedrock_call):
        tree = ast.parse(Path(module.__file__).read_text())
        for node in tree.body:
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] not in {"openai", "boto3"} for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in {"openai", "boto3"}


def test_timeout_class_is_shared_across_module_instances():
    import runpy
    import common as common_mod
    second = runpy.run_path(str(Path(bedrock.__file__).with_name("judge.py")), run_name="judge_as_main")
    assert second["JudgeTimeout"] is common_mod.JudgeTimeout
    assert judge.JudgeTimeout is common_mod.JudgeTimeout
    calls = []

    def runner(*args, **kwargs):
        calls.append(1)
        raise common_mod.JudgeTimeout("judge-timeout")

    with pytest.raises(common_mod.JudgeTimeout):
        second["_run_one"]([{"id": "c1", "description": "d", "body": "b"}], {"c1"}, runner,
                           Path("schema.json"), Path("batch"), Path("out.json"), Path("root"), None)
    assert len(calls) == 2


def test_child_env_passes_named_and_aws_variables_only(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "synthetic-profile")
    monkeypatch.setenv("UNRELATED_SECRET_TOKEN", "x")
    env = bedrock._child_env(tmp_path)
    assert env["AWS_PROFILE"] == "synthetic-profile"
    assert env["TMPDIR"] == str(tmp_path)
    assert "UNRELATED_SECRET_TOKEN" not in env
