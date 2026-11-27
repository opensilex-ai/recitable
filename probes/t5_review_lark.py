"""T5 harness: drive the review card on the real Lark app with synthetic candidates only (plan 2026-11-08, T5).

Usage (from the checkout, with the review venv's Python):
  t5_review_lark.py setup [--fresh]          state dir ~/.memu/t5-review, a throwaway git checkout, the pairing copied
  t5_review_lark.py day --keep K --drop N    seed K kept and N dropped synthetic candidates, run one review day
  t5_review_lark.py uuid-repeat              send one button-free card twice with one uuid; print both message ids
  t5_review_lark.py drop-ref                 forget the newest digest's message id, as after SentWithoutRef
  t5_review_lark.py report                   digests, open items, claims, presses, records and the listener log

The listener for this state dir is the real one:
  MEMSYNC_STATE=~/.memu/t5-review <python> -m memsync review listen
The judge is FakeJudge: nothing goes to OpenAI. Only fixed T5 text goes to Lark.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

STATE = Path("~/.memu/t5-review").expanduser()
REAL_CONFIG = Path("~/.memu/silex/review/config.json").expanduser()
CHECKOUT = Path(__file__).resolve().parents[1]
os.environ["MEMSYNC_STATE"] = str(STATE)
sys.path[:0] = [str(CHECKOUT), str(CHECKOUT / "tests")]

from memsync.__main__ import review_rebuild  # noqa: E402
from memsync.review import daily, judge, layout, state  # noqa: E402
from memsync.review.channel import CardView  # noqa: E402
from memsync.review.lark import channel_from_config  # noqa: E402
from reviewfixtures import Review  # noqa: E402

KEEP_TAG = "[t5-keep]"


def config() -> dict:
    return json.loads((layout(STATE).root / "config.json").read_text())


def decide(item: judge.JudgeItem) -> dict:
    if KEEP_TAG in item.body:
        return {"keep": True, "stated": True, "safety": "safe", "useful": True, "label": None,
                "reason": "T5 合成候选：按设计保留"}
    return {"keep": False, "stated": True, "safety": "safe", "useful": False, "label": "vague",
            "reason": "T5 合成候选：按设计丢弃"}


def cmd_setup(args) -> None:
    if STATE.exists():
        if not args.fresh:
            sys.exit(f"{STATE} exists; pass --fresh to move it to the Trash first")
        shutil.move(str(STATE), str(Path("~/.Trash").expanduser() / f"t5-review-{int(time.time())}"))
    fixture = Review(STATE)
    os.chmod(STATE, 0o700)
    repo = fixture.repo_path
    (repo / "README.md").write_text("T5 throwaway checkout\n")
    for argv in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t5", "-c", "user.email=t5@invalid", "commit",
                                                  "-q", "-m", "t5 throwaway checkout"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    real = json.loads(REAL_CONFIG.read_text())
    fixture.config(channel="lark", host="T5", judge="fake|t5", app_id=real["app_id"], open_id=real["open_id"],
                   domain=real.get("domain") or "https://open.larksuite.com")
    print(f"state {STATE}\ncheckout {repo}")


def cmd_day(args) -> None:
    fixture = Review(STATE)
    run_no = len(state.digests(fixture.lay)) + 1
    stamp = time.strftime("%H%M%S")
    plan = [(True, n) for n in range(1, args.keep + 1)] + [(False, n) for n in range(1, args.drop + 1)]
    for keep, number in plan:
        kind = "keep" if keep else "drop"
        description = f"T5 测试卡 {run_no} 的{'保留' if keep else '丢弃'}项 {number}（假数据）"
        body = (f"这是 T5 合成候选 {run_no}-{kind}-{number}（{stamp}），只用来测试 Lark 卡片按钮，不含任何真实数据。"
                + (f" {KEEP_TAG}" if keep else ""))
        candidate = fixture.candidate(description, body, name=f"t5-{run_no}-{kind}-{number}-{stamp}",
                                      date=time.strftime("%Y-%m-%d"), skey=f"t5-{run_no}-{stamp}-{kind}-{number}")
        fixture.snapshot_for(candidate, user=f"T5 合成用户消息 {run_no}-{kind}-{number}")
    conf = config()
    result = daily.run(fixture.lay, channel_from_config(conf), repo_path=Path(conf["repo"]), host=conf["host"],
                       judge=judge.FakeJudge("fake|t5", decide), rebuild=review_rebuild(Path(conf["repo"])))
    print(json.dumps(result, ensure_ascii=False, indent=1))


def cmd_uuid_repeat(args) -> None:
    digest = state.new_digest(time.strftime("%Y-%m-%d"), (), None)
    view = CardView(host="T5", date=digest.date, state="new", footer="T5 uuid 重复测试：这张卡不用按")
    channel = channel_from_config(config())
    refs = []
    for attempt in (1, 2):
        try:
            refs.append(channel.send(digest, view))
        except Exception as error:
            refs.append(f"error {type(error).__name__}: {error}")
    print(json.dumps({"uuid": digest.send_uuid, "first": refs[0], "second": refs[1],
                      "same": refs[0] == refs[1]}, indent=1))


def cmd_drop_ref(args) -> None:
    lay = layout(STATE)
    newest = max(state.digests(lay), key=lambda digest: (digest.sent_at or 0, lay.digest(digest.id).stat().st_mtime))
    state.write_digest(lay, replace(newest, ref=None, sent_at=None))
    print(f"digest {newest.id}: ref {newest.ref} forgotten")


def cmd_report(args) -> None:
    lay = layout(STATE)
    for digest in sorted(state.digests(lay), key=lambda digest: lay.digest(digest.id).stat().st_mtime):
        print(f"digest {digest.id} ref={digest.ref} shown={len(digest.shown)} audit={bool(digest.audit_cid)} "
              f"sent_at={digest.sent_at} merged_at={digest.merged_at}")
    print(f"open {len(state.read_open(lay))}")
    for name in ("claims", "queue", "done", "rebuild-pending"):
        directory = lay.root / name
        print(f"{name} {sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []}")
    for name in ("rebuild-failed.json", "listener-poison.json", "unknown-digest.json"):
        path = lay.root / name
        print(f"{name} {path.read_text().strip() if path.is_file() else '-'}")
    for path in sorted((lay.root / "done").glob("*.json")) if (lay.root / "done").is_dir() else []:
        print(f"done {path.stem} {path.read_text().strip()}")
    repo = Path(config()["repo"])
    print("records", sorted(path.name for path in (repo / "memory").glob("*.md")))
    log = lay.root / "listener.log"
    if log.is_file():
        print("listener.log:\n" + "\n".join(log.read_text().splitlines()[-30:]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup").add_argument("--fresh", action="store_true")
    day = sub.add_parser("day")
    day.add_argument("--keep", type=int, default=3)
    day.add_argument("--drop", type=int, default=2)
    for name in ("uuid-repeat", "drop-ref", "report"):
        sub.add_parser(name)
    args = parser.parse_args()
    {"setup": cmd_setup, "day": cmd_day, "uuid-repeat": cmd_uuid_repeat, "drop-ref": cmd_drop_ref,
     "report": cmd_report}[args.command](args)


if __name__ == "__main__":
    main()
