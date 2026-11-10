"""Synthetic review fixtures: a state directory, candidates, snapshots, a throwaway checkout and a fake accept Repo."""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from memsync import records
from memsync.capture import state as capture_state
from memsync.capture.cli import Repo
from memsync.review import judge as review_judge
from memsync.review import layout as review_layout
from memsync.review import write_json as review_write_json
from memsync.review import state as review_state


class Clock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Review:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.lay = review_layout(self.root)
        self.lay.root.mkdir(parents=True, exist_ok=True)
        self.lay.capture.mkdir(parents=True, exist_ok=True)
        self.repo_path = self.root / "checkout"
        (self.repo_path / "memory").mkdir(parents=True, exist_ok=True)
        self.rebuilds = 0

    # capture-side fixtures

    def candidate(self, description: str, body: str, *, name: str = "a-record", date: str = "2026-11-01",
                  mtime: float | None = None, skey: str = "s1") -> capture_state.Candidate:
        key = capture_state.content_key(description, body)
        candidate = capture_state.Candidate(id=capture_state.candidate_id(key), key=key, name=name,
                                            description=description, body=body, source=f"capture test {date}",
                                            host="test-host", session8="sess0001", date=date, skey=skey)
        path = self.lay.capture / "candidates" / f"{candidate.id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(candidate.__dict__), encoding="utf-8")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return candidate

    def snapshot(self, skey: str, chunks, *, tkey: str = "t1") -> None:
        sdir = self.lay.capture / "snapshots" / tkey / skey
        sdir.mkdir(parents=True, exist_ok=True)
        for index, (proposals, turns) in enumerate(chunks):
            (sdir / f"input-{index}.json").write_text(json.dumps(
                [{"role": role, "text": text, "hash": f"h{index}-{number}"}
                 for number, (role, text) in enumerate(turns)]), encoding="utf-8")
            (sdir / f"merged-{index}.json").write_text(json.dumps({"proposals": proposals}), encoding="utf-8")

    def snapshot_for(self, candidate: capture_state.Candidate, *, user: str = "the user said it") -> None:
        self.snapshot(candidate.skey, [([{"name": candidate.name, "description": candidate.description,
                                          "body": candidate.body}], [("user", user)])])

    # review-side fixtures

    def verdict(self, candidate: capture_state.Candidate, *, keep: bool = False, stated: bool = False,
                safety: str = "safe", useful: bool = False, label: str | None = "vague",
                reason: str = "not durable", at: float = 1_700_000_000.0, judge_id: str = "i") -> review_judge.Verdict:
        if keep:
            stated, useful, label = True, True, None
        record = review_judge.Verdict(candidate.key, candidate.id, keep, stated, safety, useful, label, reason,
                                      judge_id, at)
        review_write_json(self.lay.verdict(candidate.key), review_judge.to_json(record))
        return record

    def decision(self, candidate: capture_state.Candidate, decision: str = "accepted",
                 relpath: str | None = None, at: float = 1_700_000_000.0) -> None:
        target = self.lay.capture / "decisions" / f"{candidate.id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = capture_state.Decision(candidate.id, candidate.key, decision,
                                         relpath if relpath is not None else f"memory/{candidate.name}.md", at)
        target.write_text(json.dumps(payload.__dict__), encoding="utf-8")

    def intent(self, candidate: capture_state.Candidate, *, relpath: str | None = None,
               record_sha256: str | None = None, before: str = "absent") -> None:
        path = relpath or f"memory/{candidate.name}.md"
        sha = record_sha256
        if sha is None:
            record = records.validate_fields("memory", candidate.name, candidate.description, candidate.source,
                                             candidate.body, candidate.id)
            sha = capture_state.sha256_bytes(records.serialize(record).encode())
        target = self.lay.capture / "intents" / f"{candidate.id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = capture_state.Intent(candidate.id, path, sha, before, False)
        target.write_text(json.dumps(payload.__dict__), encoding="utf-8")

    def record(self, name: str, body: str = "Existing body.", description: str = "Existing") -> Path:
        path = self.repo_path / "memory" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = records.validate_fields("memory", name, description, "test", body, "memory/x")
        path.write_text(records.serialize(record), encoding="utf-8")
        return path

    def store_candidate(self, candidate: capture_state.Candidate) -> Path:
        """Write the record the candidate would accept, exactly as the CLI builds it."""
        record = records.validate_fields("memory", candidate.name, candidate.description, candidate.source,
                                         candidate.body, candidate.id)
        path = self.repo_path / record.relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(records.serialize(record), encoding="utf-8")
        return path

    def config(self, **values) -> None:
        base = {"channel": "fake", "host": "Mac", "repo": str(self.repo_path), "open_id": "ou_1", "judge": "fake"}
        base.update(values)
        (self.lay.root / "config.json").write_text(json.dumps(base), encoding="utf-8")

    def digest(self, *, shown=(), audit_cid: str | None = None, date: str = "2026-11-01",
               ref: str | None = None, merged_at: float | None = None) -> review_state.Digest:
        digest = review_state.new_digest(date, tuple(shown), audit_cid)
        digest = review_state.with_ref(digest, ref, 1_700_000_000.0) if ref else digest
        if merged_at is not None:
            digest = review_state.mark_merged(digest, merged_at)
        review_state.write_digest(self.lay, digest)
        review_state.write_open(self.lay, {cid: digest.id for cid in digest.shown}
                               | ({digest.audit_cid: digest.id} if digest.audit_cid else {}))
        return digest

    def repo(self) -> Repo:
        state_dir = self.root
        state_dir.mkdir(parents=True, exist_ok=True)

        @contextmanager
        def held_lock():
            fd = os.open(state_dir / "memsync.lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        def store_record(record):
            path = self.repo_path / record.relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(records.serialize(record), encoding="utf-8")
            return True

        def rebuild():
            self.rebuilds += 1

        return Repo(path=self.repo_path, held_lock=held_lock, checks=lambda record: None,
                    store_record=store_record, rebuild=rebuild)

    def records_on_disk(self) -> list[str]:
        return sorted(path.relative_to(self.repo_path).as_posix()
                      for path in (self.repo_path / "memory").glob("*.md"))


def candidate_body(number: int) -> tuple[str, str]:
    return f"Fact {number}.", f"The fact number {number}."
