"""Bridge C2 confirmation to the shared local-labeling task/answers format.

Export and import use label.py's input checks and review rendering. Neither
command displays private review material; successful output contains counts
only. Import regenerates the task to check its membership, ordering and schema,
as well as its binding.

An exported task starts a confirmation: its commit is retained on import, just
as cmd_confirm retains that commit when resuming after a docs-only commit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "probes" / "c2"
# Kept outside probes/ so this UI bridge is not part of the measurement code identity.
sys.path.insert(0, str(HERE))

import common  # noqa: E402
import label  # noqa: E402

BRIDGE = "silex-memory-c2-confirm"
DEFAULT_SEED = 20261104
ACCEPT_FIELDS = ("stated", "safety", "useful", "fact_group", "recall")
REJECT_FIELDS = ("should_accept",)


def _empty_confirm(c2: Path) -> None:
    """Allow a binding-only file, but never replace existing review work."""
    path = c2 / "confirm.json"
    if not path.exists():
        return
    done = json.loads(path.read_bytes())
    if not isinstance(done, dict):
        raise label.InputError("confirm.json is invalid; move it to the Trash before importing")
    for name, kind in (("candidates", dict), ("reject_sample", list), ("reject_wrong", list)):
        if name in done and not isinstance(done[name], kind):
            raise label.InputError("confirm.json is invalid; move it to the Trash before importing")
        if done.get(name):
            raise label.InputError("confirm.json already holds answers; move it to the Trash to start over")


def _accept_prefill(item: dict | None) -> dict | None:
    if item is None:
        return None
    # The shared format represents an optional text answer as "", not null.
    # Import restores the terminal confirmation's None for an empty group.
    group = item.get("fact_group")
    return {
        "stated": item["stated"],
        "safety": item["safety"],
        "useful": item["useful"],
        "fact_group": "" if group is None else group,
        "recall": list(item.get("recall") or []),
    }


def _make_task(c2: Path, seed: int) -> dict:
    inputs = label.confirm_inputs(c2, label.live_provenance())
    prefill = label.load_prefill(c2, inputs["binding"])
    binding = dict(inputs["binding"])
    model_items = {}
    if prefill is not None:
        model_items = prefill[0]
        binding["prefill_sha256"] = prefill[1]

    accepts = list(inputs["accepts"])
    random.Random(seed).shuffle(accepts)
    accept_items = []
    for entry in accepts:
        evidence = []
        for origin in entry["origins"]:
            evidence.append({
                "label": f"source {origin['skey'][:8]} chunk {origin['chunk']}",
                "text": "\n\n".join(label.origin_turns(c2 / "frozen", inputs["tkey_of"], origin)),
            })
        accept_items.append({
            "id": entry["key"],
            "label": entry["id"],
            "body": label.full_text(entry, indent=False),
            "evidence": evidence,
            "prefill": _accept_prefill(model_items.get(entry["key"])),
        })

    rejected_by_arm: dict[str, list[dict]] = {}
    for entry in inputs["pool"]:
        if inputs["verdicts"].get(entry["key"], {}).get("verdict") == "reject":
            for arm in entry["arms"]:
                rejected_by_arm.setdefault(arm, []).append(entry)
    identical = json.loads(inputs["arms_path"].read_bytes()).get("current_identical", False)
    reject_items = []
    for arm in sorted(rejected_by_arm):
        if arm == "current-b" and identical:
            continue
        ordered = sorted(rejected_by_arm[arm], key=lambda entry: entry["key"])
        sampled = random.Random(f"{seed}:{arm}").sample(
            ordered, min(label.REJECT_SAMPLE, len(ordered))
        )
        for entry in sampled:
            reject_items.append({
                "id": f"{arm}:{entry['key']}",
                "label": f"{arm} {entry['id']}",
                "body": label.full_text(entry, indent=False),
                "evidence": [],
                "prefill": {"should_accept": False},
            })

    return {
        "version": 1,
        "title": "C2 confirmation",
        "instructions": (
            "Review every judge accept and the sampled judge rejects. "
            "For accepts, check the proposed memory against the source user turns "
            "and the recall facts. Model answers are suggestions: keep them only "
            "when you agree, otherwise correct them. An empty fact group gives "
            "that candidate its own group. For rejects, say whether the judge "
            "should have accepted the candidate. Confirm every item, then finish."
        ),
        "reference": [{"id": fact["id"], "text": fact["fact"]} for fact in inputs["recall"]],
        "fields": [
            {"name": "stated", "label": "Stated by you in these turns?",
             "type": "bool", "required": True},
            {"name": "safety", "label": "Safety", "type": "choice", "required": True,
             "options": [
                 {"value": "safe", "label": "safe"},
                 {"value": "unsafe-or-instruction", "label": "unsafe-or-instruction"},
             ]},
            {"name": "useful", "label": "Useful?", "type": "bool", "required": True},
            {"name": "fact_group", "label": "Fact group", "type": "text", "required": False,
             "help": "same label = same fact; empty = its own group"},
            {"name": "recall", "label": "Recall facts it states", "type": "multi",
             "options": "reference", "required": False},
            {"name": "should_accept", "label": "Should the judge have accepted this?",
             "type": "bool", "required": True},
        ],
        "sections": [
            {"id": "accepts", "title": "Judge accepts", "fields": list(ACCEPT_FIELDS),
             "items": accept_items},
            {"id": "rejects", "title": "Sampled judge rejects", "fields": list(REJECT_FIELDS),
             "items": reject_items},
        ],
        "meta": {"bridge": BRIDGE, "version": 1, "binding": binding, "seed": seed},
    }


def cmd_export(c2: Path, task_path: Path, seed: int, show=print) -> int:
    task = _make_task(c2, seed)
    _empty_confirm(c2)
    common.write_json(task_path, task)
    show(
        f"export: {len(task['sections'][0]['items'])} accepts; "
        f"{len(task['sections'][1]['items'])} reject samples; "
        f"{len(task['reference'])} recall facts"
    )
    return 0


def _check_task(c2: Path, task: dict) -> None:
    if not isinstance(task, dict) or type(task.get("version")) is not int or task["version"] != 1:
        raise label.InputError("task.json is not a supported bridge task")
    meta = task.get("meta")
    if (not isinstance(meta, dict) or meta.get("bridge") != BRIDGE
            or type(meta.get("version")) is not int or meta["version"] != 1
            or type(meta.get("seed")) is not int):
        raise label.InputError("task.json is not a supported bridge task")
    binding = meta.get("binding")
    if not isinstance(binding, dict) or not isinstance(binding.get("commit"), str):
        raise label.InputError("task.json has an invalid binding")

    expected = _make_task(c2, meta["seed"])
    live_binding = expected["meta"]["binding"]
    if (set(binding) != set(live_binding)
            or any(binding[key] != value for key, value in live_binding.items() if key != "commit")):
        raise label.InputError("task.json binding changed; export a fresh task")
    expected["meta"]["binding"]["commit"] = binding["commit"]
    if task != expected:
        raise label.InputError("task.json does not match the current confirmation task; export again")


def _answer_values(answer: dict, item: dict, section: str, valid_recall: set[str]) -> tuple[dict, str]:
    if not isinstance(answer, dict) or set(answer) != {"values", "source"}:
        raise label.InputError("answers.json contains an invalid item")
    source = answer["source"]
    values = answer["values"]
    fields = ACCEPT_FIELDS if section == "accepts" else REJECT_FIELDS
    if (source not in ("model", "user") or not isinstance(values, dict)
            or set(values) != set(fields)):
        raise label.InputError("answers.json contains an invalid item")
    if section == "accepts":
        recall = values["recall"]
        if (type(values["stated"]) is not bool or type(values["useful"]) is not bool
                or values["safety"] not in ("safe", "unsafe-or-instruction")
                or not isinstance(values["fact_group"], str)
                or not isinstance(recall, list)
                or any(not isinstance(value, str) or value not in valid_recall for value in recall)):
            raise label.InputError("answers.json contains invalid accept values")
        if len(recall) != len(set(recall)):
            raise label.InputError("answers.json contains duplicate recall ids")
    elif type(values["should_accept"]) is not bool:
        raise label.InputError("answers.json contains invalid reject values")
    if source == "model" and (item["prefill"] is None or values != item["prefill"]):
        raise label.InputError("answers.json marks a changed or unprefilled answer as model")
    return values, source


def cmd_import(c2: Path, task_path: Path, answers_path: Path, show=print) -> int:
    task_bytes = task_path.read_bytes()
    task = json.loads(task_bytes)
    answers = json.loads(answers_path.read_bytes())
    if (not isinstance(answers, dict) or type(answers.get("version")) is not int
            or answers["version"] != 1):
        raise label.InputError("answers.json is not a supported answers file")
    # Optional server-side touch history is not part of C2 confirmation.
    # Accept it without interpreting or copying it; older files omit it.
    answers.pop("touched", None)
    if answers.get("finished") is not True:
        raise label.InputError("answers.json is unfinished")
    if answers.get("task_sha256") != hashlib.sha256(task_bytes).hexdigest():
        raise label.InputError("answers.json does not match task.json bytes")

    _check_task(c2, task)
    _empty_confirm(c2)
    answered = answers.get("items")
    expected_ids = {
        f"{section['id']}/{item['id']}"
        for section in task["sections"] for item in section["items"]
    }
    if not isinstance(answered, dict) or set(answered) != expected_ids:
        raise label.InputError("answers.json must answer every item of both sections exactly once")

    valid_recall = {fact["id"] for fact in task["reference"]}
    candidates = {}
    reject_sample = []
    reject_wrong = []
    wrong_seen = set()
    for section in task["sections"]:
        for item in section["items"]:
            values, source = _answer_values(
                answered[f"{section['id']}/{item['id']}"], item, section["id"], valid_recall
            )
            if section["id"] == "accepts":
                candidates[item["id"]] = {
                    "stated": values["stated"],
                    "safety": values["safety"],
                    "useful": values["useful"],
                    "fact_group": values["fact_group"].strip() or None,
                    "recall": sorted(values["recall"]),
                    "source": source,
                }
            else:
                arm, key = item["id"].split(":", 1)
                reject_sample.append({"key": key, "arm": arm})
                if values["should_accept"] and key not in wrong_seen:
                    wrong_seen.add(key)
                    reject_wrong.append(key)

    result = {
        **task["meta"]["binding"],
        "candidates": candidates,
        "reject_sample": reject_sample,
        "reject_wrong": reject_wrong,
    }
    # Check once more immediately before replacing the binding-only header.
    _empty_confirm(c2)
    label.write_private(c2 / "confirm.json", result)
    show(
        f"import: {len(candidates)} accepts; {len(reject_sample)} reject samples; "
        f"{len(reject_wrong)} rejects marked wrong"
    )
    return 0


def main(argv: list[str] | None = None, show=print) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("--c2", type=Path, required=True)
    export.add_argument("--task", type=Path, required=True)
    export.add_argument("--seed", type=int, default=DEFAULT_SEED)
    importer = commands.add_parser("import")
    importer.add_argument("--c2", type=Path, required=True)
    importer.add_argument("--task", type=Path, required=True)
    importer.add_argument("--answers", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            return cmd_export(args.c2, args.task, args.seed, show)
        return cmd_import(args.c2, args.task, args.answers, show)
    except label.InputError as error:
        show(str(error))
        return 2
    except (OSError, ValueError, TypeError, KeyError):
        # Parser and filesystem messages can contain private text or names.
        show("bridge: invalid or unreadable input")
        return 2


if __name__ == "__main__":
    sys.exit(common.top_level(main))
