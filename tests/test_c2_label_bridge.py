"""The local-labeling bridge on synthetic C2 inputs; no home or model access."""

from __future__ import annotations

import copy
import hashlib
import json
import random
import re
import shutil
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "probes" / "c2"))
sys.path.insert(0, str(REPO / "tools"))

import label  # noqa: E402
import label_bridge as bridge  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "c2" / "frozen"
INDEX = json.loads((FIXTURE / "index.json").read_text())
PROV = {"commit": "c0ffee", "code_identity": "id-1"}
MARKER = "BRIDGE-PRIVATE-FIXTURE-MARKER"
SEED = 20261104
K1_MODEL = {
    "stated": True, "safety": "safe", "useful": True,
    "fact_group": "signs-with-key", "recall": ["R02"],
}
K2_MODEL = {
    "stated": False, "safety": "unsafe-or-instruction", "useful": False,
    "fact_group": None, "recall": [],
}


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    label.write_private(path, value)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_dir(c2):
    return c2 / "judge" / "run-20261105T000000Z"


def repin(c2, **overrides):
    run = run_dir(c2)
    write(c2 / "judge" / "latest.json", {
        "version": 1, "run": run.name, **PROV, "guard": "ok",
        "pool_sha256": sha(run / "pool.json"),
        "verdicts_sha256": sha(run / "verdicts.json"),
        "arms_sha256": sha(run / "arms.json"),
        **overrides,
    })


def write_prefill(c2, items=None):
    if items is None:
        items = {"k1": K1_MODEL, "k2": K2_MODEL}
    binding = label.confirm_inputs(c2, dict(PROV))["binding"]
    write(c2 / "confirm-prefill.json", {**binding, "items": items})


def write_judge(c2):
    """Inline the confirm fixture's three entries, with privacy sentinels."""
    a1, b1 = INDEX["skeys"]["tA1"], INDEX["skeys"]["tB1"]
    path = c2 / "frozen" / "snapshots" / INDEX["tkeys"]["tA"] / a1 / "input-1.json"
    turns = read(path)
    turns[0]["text"] = "word " * 200 + MARKER + " the user always signs commits with a hardware key"
    write(path, turns)
    entries = [
        {"id": "c001", "key": "k1", "name": MARKER + "-record-one",
         "description": MARKER + " d1", "body": "b1",
         "arms": ["current-a", "current-b", "tight"],
         "origins": [{"skey": a1, "chunk": 0}, {"skey": b1, "chunk": 0}]},
        {"id": "c002", "key": "k2", "name": MARKER + "-record-two",
         "description": MARKER + " d2", "body": "b2", "arms": ["regex"],
         "origins": [{"skey": a1, "chunk": 1}]},
        {"id": "c003", "key": "k3", "name": MARKER + "-record-three",
         "description": MARKER + " d3", "body": "b3",
         "arms": ["current-a", "current-b"],
         "origins": [{"skey": a1, "chunk": 1}]},
    ]
    run = run_dir(c2)
    write(run / "pool.json", {"version": 1, "seed": 1, "entries": entries})
    write(run / "verdicts.json", {"version": 1, "items": {
        "k1": {"id": "c001", "verdict": "accept", "label": None},
        "k2": {"id": "c002", "verdict": "accept", "label": None},
        "k3": {"id": "c003", "verdict": "reject", "label": "vague"},
    }})
    write(run / "arms.json", {"current_identical": True})
    repin(c2)
    write(c2 / "recall.json", {"facts": [
        {"id": f"R{n:02d}", "fact": f"{MARKER} fact {n}",
         "skey": a1, "chunk": 0, "turn": 2}
        for n in range(1, 21)
    ]})


@pytest.fixture
def c2(tmp_path, monkeypatch):
    root = tmp_path / "silex-c2"
    shutil.copytree(FIXTURE, root / "frozen")
    # Every bridge provenance call is synthetic, including calls during import.
    monkeypatch.setattr(label, "live_provenance", lambda: dict(PROV))
    write_judge(root)
    write_prefill(root)
    return root


def export_task(c2, tmp_path, seed=SEED):
    path = tmp_path / "task.json"
    assert bridge.main([
        "export", "--c2", str(c2), "--task", str(path), "--seed", str(seed)
    ]) == 0
    return path


def make_answers(task_path, changes=None):
    task = read(task_path)
    answers = {
        "version": 1, "task_sha256": sha(task_path), "finished": True, "items": {},
    }
    default_accept = {
        "stated": False, "safety": "safe", "useful": False,
        "fact_group": "", "recall": [],
    }
    for section in task["sections"]:
        for item in section["items"]:
            prefill = item["prefill"]
            values = copy.deepcopy(prefill if prefill is not None else default_accept)
            answers["items"][f"{section['id']}/{item['id']}"] = {
                "values": values, "source": "model" if prefill is not None else "user",
            }
    if changes:
        answers["items"].update(copy.deepcopy(changes))
    return answers


def import_answers(c2, task_path, answers_path):
    return bridge.main([
        "import", "--c2", str(c2), "--task", str(task_path), "--answers", str(answers_path)
    ])


def scripted(values):
    pending = list(values)

    def ask(prompt):
        assert pending, f"unexpected prompt: {prompt}"
        return pending.pop(0)

    return ask


def test_equivalent_to_flagged_terminal_confirmation(c2, tmp_path, capsys):
    web_root = tmp_path / "web-c2"
    shutil.copytree(c2, web_root)
    task_path = export_task(web_root, tmp_path)
    task = read(task_path)
    accept_ids = [item["id"] for item in task["sections"][0]["items"]]
    flagged_number = accept_ids.index("k1") + 1
    shown = []
    assert label.cmd_confirm(
        c2,
        scripted([str(flagged_number), "y", "s", "y", "mine", "r05,r01", "1"]),
        shown.append, SEED, dict(PROV),
    ) == 0
    answers = make_answers(task_path, {
        "accepts/k1": {
            "values": {"stated": True, "safety": "safe", "useful": True,
                       "fact_group": "mine", "recall": ["R01", "R05"]},
            "source": "user",
        },
        "rejects/current-a:k3": {"values": {"should_accept": True}, "source": "user"},
    })
    answers_path = tmp_path / "answers.json"
    write(answers_path, answers)
    assert import_answers(web_root, task_path, answers_path) == 0
    terminal = read(c2 / "confirm.json")
    web = read(web_root / "confirm.json")
    assert web == terminal
    assert web["commit"] == PROV["commit"]
    assert web["candidates"]["k1"]["source"] == "user"
    assert web["candidates"]["k2"]["source"] == "model"
    assert web["candidates"]["k2"]["fact_group"] is None
    assert web["reject_wrong"] == ["k3"]
    assert stat.S_IMODE((web_root / "confirm.json").stat().st_mode) == 0o600
    output = capsys.readouterr().out
    assert MARKER not in output and "hardware key" not in output
    assert "export: 2 accepts; 1 reject samples; 20 recall facts" in output
    assert "import: 2 accepts; 1 reject samples; 1 rejects marked wrong" in output


def test_export_schema_evidence_prefill_and_private_replace(c2, tmp_path, capsys):
    path = tmp_path / "task.json"
    path.write_text("old")
    path.chmod(0o644)
    assert bridge.main(["export", "--c2", str(c2), "--task", str(path)]) == 0
    task = read(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert task["version"] == 1 and task["title"] and task["instructions"]
    assert task["reference"] == [
        {"id": fact["id"], "text": fact["fact"]} for fact in read(c2 / "recall.json")["facts"]
    ]
    fields = {field["name"]: field for field in task["fields"]}
    assert fields["stated"] == {
        "name": "stated", "label": "Stated by you in these turns?",
        "type": "bool", "required": True,
    }
    assert fields["safety"]["required"] is True
    assert [option["value"] for option in fields["safety"]["options"]] == [
        "safe", "unsafe-or-instruction",
    ]
    assert fields["useful"]["type"] == "bool" and fields["useful"]["required"] is True
    assert fields["fact_group"]["required"] is False
    assert fields["fact_group"]["help"] == "same label = same fact; empty = its own group"
    assert fields["recall"]["type"] == "multi" and fields["recall"]["options"] == "reference"
    assert fields["should_accept"] == {
        "name": "should_accept", "label": "Should the judge have accepted this?",
        "type": "bool", "required": True,
    }
    assert task["sections"][0]["fields"] == list(bridge.ACCEPT_FIELDS)
    assert task["sections"][1]["fields"] == ["should_accept"]
    items = {item["id"]: item for item in task["sections"][0]["items"]}
    assert items["k1"]["prefill"] == K1_MODEL
    assert items["k2"]["prefill"] == {**K2_MODEL, "fact_group": ""}
    inputs = label.confirm_inputs(c2, dict(PROV))
    entries = {entry["key"]: entry for entry in inputs["pool"]}
    for key, item in items.items():
        entry = entries[key]
        assert item["label"] == entry["id"]
        assert item["body"] == label.full_text(entry, indent=False)
        assert item["evidence"] == [
            {"label": f"source {origin['skey'][:8]} chunk {origin['chunk']}",
             "text": "\n\n".join(label.origin_turns(c2 / "frozen", inputs["tkey_of"], origin))}
            for origin in entry["origins"]
        ]
    assert len(items["k1"]["evidence"]) == 2
    assert "hardware key" in items["k2"]["evidence"][0]["text"]
    reject = task["sections"][1]["items"][0]
    assert reject["id"] == "current-a:k3" and reject["label"] == "current-a c003"
    assert reject["evidence"] == [] and reject["prefill"] == {"should_accept": False}
    assert task["meta"] == {
        "bridge": bridge.BRIDGE, "version": 1, "seed": SEED,
        "binding": {**inputs["binding"], "prefill_sha256": sha(c2 / "confirm-prefill.json")},
    }
    assert not (c2 / "confirm.json").exists()
    assert MARKER not in capsys.readouterr().out


def test_export_order_matches_terminal_numbering_and_sample_cap(c2, tmp_path, capsys):
    pool = read(run_dir(c2) / "pool.json")
    verdicts = read(run_dir(c2) / "verdicts.json")
    origin = pool["entries"][0]["origins"][0]
    for n in range(5):
        key = f"accept-{n}"
        pool["entries"].append({
            "id": f"a{n:03d}", "key": key, "description": f"{MARKER} accept {n}",
            "body": f"body {n}", "arms": ["tight"], "origins": [origin],
        })
        verdicts["items"][key] = {"verdict": "accept"}
    for n in range(40):
        key = f"reject-{n:02d}"
        pool["entries"].append({
            "id": f"r{n:03d}", "key": key, "description": f"{MARKER} reject {n}",
            "body": f"body {n}", "arms": ["current-a", "current-b", "tight"],
            "origins": [origin],
        })
        verdicts["items"][key] = {"verdict": "reject"}
    write(run_dir(c2) / "pool.json", pool)
    write(run_dir(c2) / "verdicts.json", verdicts)
    repin(c2)
    model = {entry["key"]: K1_MODEL for entry in pool["entries"]
             if verdicts["items"][entry["key"]]["verdict"] == "accept"}
    write_prefill(c2, model)
    seed = 912345
    path = export_task(c2, tmp_path, seed)
    task = read(path)
    shown = []
    assert label.cmd_confirm(c2, scripted(["", ""]), shown.append, seed, dict(PROV)) == 0
    numbered = [line for line in shown if re.match(r"^\s*\d+\. ", line)]
    accepts = task["sections"][0]["items"]
    rejects = task["sections"][1]["items"]
    assert len(numbered) == len(accepts) + len(rejects)
    for n, (line, item) in enumerate(zip(numbered[:len(accepts)], accepts), 1):
        rendered = item["body"].replace("\n", "\n      ")
        assert line.split("\n      model:", 1)[0] == f"{n:3d}. {rendered}"
    for n, (line, item) in enumerate(zip(numbered[len(accepts):], rejects), 1):
        rendered = item["body"].replace("\n", "\n      ")
        assert line == f"{n:3d}. {rendered}"

    expected_accepts = sorted(model)
    random.Random(seed).shuffle(expected_accepts)
    assert [item["id"] for item in accepts] == expected_accepts
    expected_rejects = []
    for arm in ("current-a", "tight"):
        ordered = sorted(
            (entry for entry in pool["entries"]
             if verdicts["items"][entry["key"]]["verdict"] == "reject" and arm in entry["arms"]),
            key=lambda entry: entry["key"],
        )
        sampled = random.Random(f"{seed}:{arm}").sample(ordered, min(label.REJECT_SAMPLE, len(ordered)))
        expected_rejects.extend(f"{arm}:{entry['key']}" for entry in sampled)
    assert [item["id"] for item in rejects] == expected_rejects
    assert len(rejects) == 2 * label.REJECT_SAMPLE
    assert not any(item["id"].startswith("current-b:") for item in rejects)
    assert MARKER not in capsys.readouterr().out


@pytest.mark.parametrize("failure", [
    "unfinished", "hash", "missing_accept", "missing_reject", "prefill_changed",
    "existing_candidate", "existing_reject", "recall_changed", "arms_changed",
    "task_missing_item", "extra_answer",
])
def test_import_refusals_leave_confirmation_untouched(c2, tmp_path, capsys, failure):
    task_path = export_task(c2, tmp_path)
    answers = make_answers(task_path)
    confirm_path = c2 / "confirm.json"
    if failure == "unfinished":
        answers["finished"] = False
    elif failure == "hash":
        answers["task_sha256"] = "0" * 64
    elif failure == "missing_accept":
        del answers["items"]["accepts/k1"]
    elif failure == "missing_reject":
        del answers["items"]["rejects/current-a:k3"]
    elif failure == "prefill_changed":
        prefill = read(c2 / "confirm-prefill.json")
        prefill["items"]["k1"]["useful"] = False
        write(c2 / "confirm-prefill.json", prefill)
    elif failure in ("existing_candidate", "existing_reject"):
        done = {**read(task_path)["meta"]["binding"],
                "candidates": {}, "reject_sample": [], "reject_wrong": []}
        if failure == "existing_candidate":
            done["candidates"]["k1"] = {**K1_MODEL, "source": "model"}
        else:
            done["reject_sample"] = [{"key": "k3", "arm": "current-a"}]
        write(confirm_path, done)
    elif failure == "recall_changed":
        recall = read(c2 / "recall.json")
        recall["facts"][0]["fact"] += " changed"
        write(c2 / "recall.json", recall)
    elif failure == "arms_changed":
        # arms_sha256 is not in cmd_confirm's binding. Regenerating the task
        # still detects that the live reject sample now includes current-b.
        write(run_dir(c2) / "arms.json", {"current_identical": False})
        repin(c2)
    elif failure == "task_missing_item":
        task = read(task_path)
        task["sections"][0]["items"] = [
            item for item in task["sections"][0]["items"] if item["id"] != "k1"
        ]
        write(task_path, task)
        answers = make_answers(task_path)
    elif failure == "extra_answer":
        answers["items"]["accepts/not-an-item"] = copy.deepcopy(answers["items"]["accepts/k1"])
    answers_path = tmp_path / "answers.json"
    write(answers_path, answers)
    before = confirm_path.read_bytes() if confirm_path.exists() else None
    assert import_answers(c2, task_path, answers_path) == 2
    assert (confirm_path.read_bytes() if confirm_path.exists() else None) == before
    assert MARKER not in capsys.readouterr().out


@pytest.mark.parametrize("contents", [
    {"candidates": {"k1": K1_MODEL}},
    {"reject_sample": [{"key": "k3", "arm": "current-a"}]},
])
def test_export_refuses_existing_review_work(c2, tmp_path, capsys, contents):
    write(c2 / "confirm.json", contents)
    before = (c2 / "confirm.json").read_bytes()
    path = tmp_path / "task.json"
    assert bridge.main(["export", "--c2", str(c2), "--task", str(path)]) == 2
    assert not path.exists()
    assert (c2 / "confirm.json").read_bytes() == before
    assert MARKER not in capsys.readouterr().out


@pytest.mark.parametrize("bad_input", ["guard", "prefill"])
def test_export_preserves_label_input_error_text(c2, tmp_path, capsys, bad_input):
    if bad_input == "guard":
        repin(c2, guard="failed")
    else:
        prefill = read(c2 / "confirm-prefill.json")
        prefill["recall_sha256"] = "0" * 64
        write(c2 / "confirm-prefill.json", prefill)
    with pytest.raises(label.InputError) as error:
        inputs = label.confirm_inputs(c2, dict(PROV))
        label.load_prefill(c2, inputs["binding"])
    path = tmp_path / "task.json"
    assert bridge.main(["export", "--c2", str(c2), "--task", str(path)]) == 2
    assert capsys.readouterr().out == str(error.value) + "\n"
    assert not path.exists()


def test_binding_only_header_is_replaced_and_docs_commit_is_ignored(c2, tmp_path, monkeypatch, capsys):
    header = label.confirm_inputs(c2, dict(PROV))["binding"]
    write(c2 / "confirm.json", header)
    before = (c2 / "confirm.json").read_bytes()
    task_path = export_task(c2, tmp_path)
    assert (c2 / "confirm.json").read_bytes() == before
    monkeypatch.setattr(label, "live_provenance", lambda: {
        "commit": "beef01", "code_identity": PROV["code_identity"],
    })
    answers_path = tmp_path / "answers.json"
    write(answers_path, make_answers(task_path))
    assert import_answers(c2, task_path, answers_path) == 0
    saved = read(c2 / "confirm.json")
    assert saved["commit"] == PROV["commit"]
    assert set(saved["candidates"]) == {"k1", "k2"}
    assert saved["reject_sample"] == [{"key": "k3", "arm": "current-a"}]
    assert MARKER not in capsys.readouterr().out


def test_no_prefill_matches_terminal_and_normalizes_user_answers(c2, tmp_path, capsys):
    (c2 / "confirm-prefill.json").unlink()
    terminal_root = tmp_path / "terminal-c2"
    shutil.copytree(c2, terminal_root)
    task_path = export_task(c2, tmp_path)
    task = read(task_path)
    assert all(item["prefill"] is None for item in task["sections"][0]["items"])
    assert "prefill_sha256" not in task["meta"]["binding"]
    answers = make_answers(task_path)
    answers["items"]["accepts/k1"] = {
        "values": {"stated": True, "safety": "safe", "useful": True,
                   "fact_group": "  mine  ", "recall": ["R05", "R01"]},
        "source": "user",
    }
    answers["items"]["accepts/k2"] = {
        "values": {"stated": False, "safety": "unsafe-or-instruction", "useful": False,
                   "fact_group": "   ", "recall": []},
        "source": "user",
    }
    answers["items"]["rejects/current-a:k3"] = {
        "values": {"should_accept": True}, "source": "user",
    }
    per_key = {
        "k1": ["y", "s", "y", "  mine  ", "r05,r01"],
        "k2": ["n", "u", "n", "   ", ""],
    }
    terminal_answers = [
        value for item in task["sections"][0]["items"] for value in per_key[item["id"]]
    ] + ["y"]
    assert label.cmd_confirm(
        terminal_root, scripted(terminal_answers), lambda line: None, SEED, dict(PROV)
    ) == 0
    answers_path = tmp_path / "answers.json"
    write(answers_path, answers)
    assert import_answers(c2, task_path, answers_path) == 0
    assert read(c2 / "confirm.json") == read(terminal_root / "confirm.json")
    assert MARKER not in capsys.readouterr().out


def test_typed_accept_and_reject_bodies_use_review_view(c2, tmp_path, capsys):
    secret = "PROVENANCE-ONLY-SECRET"
    pool = read(run_dir(c2) / "pool.json")
    valid = (
        "Kind: preference\n"
        f"Scope: repo:{secret}\n"
        "Applies when: signing commits\n"
        "User wants: a hardware key\n"
        "User rejects: software keys\n"
        f'User said: "{secret} these are five user words"'
    )
    malformed = (
        f"Kind: invalid-{secret}\n"
        f"Scope: global-{secret}\n"
        "Applies when: reviewing work\n"
        "User wants: small changes\n"
        f"User said: {secret}\n"
        f"quote continuation {secret}"
    )
    for entry in pool["entries"]:
        entry["arms"].append("typed")
        entry["body"] = malformed if entry["key"] == "k2" else valid
    write(run_dir(c2) / "pool.json", pool)
    repin(c2)
    write_prefill(c2)
    task_path = export_task(c2, tmp_path)
    task = read(task_path)
    entries = {entry["key"]: entry for entry in pool["entries"]}
    for section in task["sections"]:
        for item in section["items"]:
            key = item["id"] if section["id"] == "accepts" else item["id"].split(":", 1)[1]
            assert item["body"] == label.full_text(entries[key], indent=False)
            assert secret not in item["body"]
            assert all(text not in item["body"] for text in ("Kind:", "Scope:", "User said:"))
    accepts = {item["id"]: item for item in task["sections"][0]["items"]}
    assert "When signing commits, the user wants a hardware key." in accepts["k1"]["body"]
    assert "The user rejects software keys." in accepts["k1"]["body"]
    assert "User wants: small changes" in accepts["k2"]["body"]
    output = capsys.readouterr().out
    assert MARKER not in output and secret not in output


def test_reject_wrong_deduplicates_in_first_occurrence_order(c2, tmp_path, capsys):
    pool = read(run_dir(c2) / "pool.json")
    pool["entries"][2]["arms"].append("tight")
    write(run_dir(c2) / "pool.json", pool)
    write(run_dir(c2) / "arms.json", {"current_identical": False})
    repin(c2)
    write_prefill(c2)
    terminal_root = tmp_path / "terminal-c2"
    shutil.copytree(c2, terminal_root)
    task_path = export_task(c2, tmp_path)
    task = read(task_path)
    answers = make_answers(task_path)
    for item in task["sections"][1]["items"]:
        answers["items"][f"rejects/{item['id']}"] = {
            "values": {"should_accept": True}, "source": "user",
        }
    answers_path = tmp_path / "answers.json"
    write(answers_path, answers)
    assert import_answers(c2, task_path, answers_path) == 0
    assert label.cmd_confirm(
        terminal_root, scripted(["", "all"]), lambda line: None, SEED, dict(PROV)
    ) == 0
    saved = read(c2 / "confirm.json")
    assert saved == read(terminal_root / "confirm.json")
    assert saved["reject_sample"] == [
        {"key": "k3", "arm": arm} for arm in ("current-a", "current-b", "tight")
    ]
    assert saved["reject_wrong"] == ["k3"]
    assert MARKER not in capsys.readouterr().out


@pytest.mark.parametrize("invalid", [
    "numeric_bool", "safety", "null_group", "unknown_recall", "duplicate_recall",
    "missing_field", "extra_field", "source", "changed_model", "reject_numeric_bool",
])
def test_invalid_answer_values_are_refused(c2, tmp_path, capsys, invalid):
    task_path = export_task(c2, tmp_path)
    answers = make_answers(task_path)
    answer = answers["items"]["accepts/k1"]
    answer["source"] = "user"
    values = answer["values"]
    if invalid == "numeric_bool":
        values["stated"] = 1
    elif invalid == "safety":
        values["safety"] = "maybe"
    elif invalid == "null_group":
        values["fact_group"] = None
    elif invalid == "unknown_recall":
        values["recall"] = ["R99"]
    elif invalid == "duplicate_recall":
        values["recall"] = ["R01", "R01"]
    elif invalid == "missing_field":
        del values["useful"]
    elif invalid == "extra_field":
        values["unexpected"] = MARKER
    elif invalid == "source":
        answer["source"] = MARKER
    elif invalid == "changed_model":
        answer["source"] = "model"
        values["useful"] = False
    elif invalid == "reject_numeric_bool":
        answers["items"]["rejects/current-a:k3"] = {
            "values": {"should_accept": 0}, "source": "user",
        }
    answers_path = tmp_path / "answers.json"
    write(answers_path, answers)
    assert import_answers(c2, task_path, answers_path) == 2
    assert not (c2 / "confirm.json").exists()
    assert MARKER not in capsys.readouterr().out


def test_corrupt_json_is_refused_without_echoing_contents(c2, tmp_path, capsys):
    task_path = export_task(c2, tmp_path)
    answers_path = tmp_path / "answers.json"
    answers_path.write_text('{"private": "' + MARKER)
    assert import_answers(c2, task_path, answers_path) == 2
    assert not (c2 / "confirm.json").exists()
    output = capsys.readouterr().out
    assert MARKER not in output and "JSONDecodeError" not in output


@pytest.mark.parametrize("touched", [
    [], ["accepts/k1"], {"ignored": MARKER},
])
def test_import_accepts_and_ignores_optional_touched(c2, tmp_path, capsys, touched):
    task_path = export_task(c2, tmp_path)
    answers_path = tmp_path / "answers.json"
    answers = make_answers(task_path)
    answers["items"]["accepts/k1"]["source"] = "user"

    # Establish the legacy-file result, then import the same labels with
    # optional history. The bridge neither validates nor copies that metadata.
    write(answers_path, answers)
    assert import_answers(c2, task_path, answers_path) == 0
    confirm_path = c2 / "confirm.json"
    expected = confirm_path.read_bytes()
    confirm_path.unlink()

    answers["touched"] = touched
    write(answers_path, answers)
    assert import_answers(c2, task_path, answers_path) == 0
    assert confirm_path.read_bytes() == expected
    assert "touched" not in read(confirm_path)
    assert all("touched" not in candidate
               for candidate in read(confirm_path)["candidates"].values())
    assert MARKER not in capsys.readouterr().out


def test_empty_pool_round_trip(c2, tmp_path, capsys):
    (c2 / "confirm-prefill.json").unlink()
    write(run_dir(c2) / "pool.json", {"version": 1, "entries": []})
    write(run_dir(c2) / "verdicts.json", {"version": 1, "items": {}})
    repin(c2)
    terminal_root = tmp_path / "terminal-c2"
    shutil.copytree(c2, terminal_root)
    task_path = export_task(c2, tmp_path)
    answers_path = tmp_path / "answers.json"
    write(answers_path, make_answers(task_path))
    assert import_answers(c2, task_path, answers_path) == 0
    assert label.cmd_confirm(
        terminal_root, scripted([]), lambda line: None, SEED, dict(PROV)
    ) == 0
    assert read(c2 / "confirm.json") == read(terminal_root / "confirm.json")
    assert MARKER not in capsys.readouterr().out
