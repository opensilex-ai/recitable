"""The `capture` and `inbox` commands (plan: One capture run; Review: inbox).

Repo operations (checks, store_record, rebuild, memsync.lock) come in through `Repo`, so this module never imports
memsync.__main__ and runs the same from the checkout and from the agent's bundle.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .. import EXIT_CONFLICT, EXIT_INVALID, EXIT_LOCKED, EXIT_OFFLINE, EXIT_OK, MemsyncError, command, records
from . import state

# extract, server and transcripts are imported where they are used, so parsing `memsync remember` never depends on them.

INTENT_STALE_SECONDS = 600
LOG_ROTATE_BYTES = 1 << 20
LOG_KEEP_BYTES = 64 << 10


@dataclass(frozen=True)
class Repo:
    """The repo-side operations `inbox accept` needs, supplied by memsync.__main__."""

    path: Path
    held_lock: Callable[[], AbstractContextManager]
    checks: Callable[[records.Record], None]
    store_record: Callable[[records.Record], bool]
    rebuild: Callable[[], None]


def crash_point(name: str) -> None:
    if os.environ.get("MEMSYNC_CRASH_AT") == name:
        os._exit(137)


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe(text: str, keep_newlines: bool = False) -> str:
    """Model-derived text with control and escape characters shown as \\xNN, so nothing reaches the terminal raw."""
    if not keep_newlines:
        text = text.replace("\n", "\\x0a").replace("\t", "\\x09")
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


_DURATION = re.compile(r"^(\d+)([smhd])$")


def duration(text: str) -> float | None:
    if text == "all":
        return None
    try:
        return bounded(text)
    except argparse.ArgumentTypeError:
        raise argparse.ArgumentTypeError(f"{text!r}: use <n>s, <n>m, <n>h, <n>d or all") from None


def bounded(text: str) -> float:
    """A duration that must be finite (--idle, --budget)."""
    match = _DURATION.match(text)
    if not match:
        raise argparse.ArgumentTypeError(f"{text!r}: use <n>s, <n>m, <n>h or <n>d")
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


class _Stop(Exception):
    """The run stops here: budget spent or a transport failure; the snapshot stays unfinished."""


class _Quarantined(Exception):
    pass


@dataclass
class Run:
    lay: state.Layout
    settings: state.Settings
    server: srv.Server | None
    deadline: float
    counts: dict

    def add(self, name: str, n: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + n


def _turns_from(data: list) -> tuple[state.Turn, ...]:
    return tuple(state.Turn(**t) for t in data)


def _answer(run: Run, sdir: Path, piece: str, turns: tuple[state.Turn, ...]) -> list[extract.Answer]:
    """The successful leaf answers for this piece, in order, asking the model only for pieces with no result."""
    from . import extract, server as srv, transcripts  # noqa: F401

    done = state.read_json(sdir / f"result-{piece}.json")
    if isinstance(done, dict):
        return [extract.Answer.from_json(done)]
    if not (sdir / f"failed-{piece}.json").exists():
        if time.monotonic() >= run.deadline:
            raise _Stop("budget")
        assert run.server is not None
        srv.check(run.server)
        offset = srv.log_size(run.server)
        answer = extract.ask(run.settings, run.lay, run.server.url(), run.server.model, turns)
        if answer.kind != "transport-failure" and srv.truncated_since(run.server, offset):
            answer = extract.Answer("answer-failure", "truncated", (), {}, answer.raw, answer.prompt_eval_count,
                                    answer.eval_count, answer.done_reason, answer.seconds)
        run.add("pieces")
        run.add("prompt_tokens", answer.prompt_eval_count)
        run.add("eval_tokens", answer.eval_count)
        run.add("model_seconds", int(round(answer.seconds)))
        peak = srv.peak_rss_mb(run.server)
        if peak is not None:
            run.counts["server_peak_mb"] = max(run.counts.get("server_peak_mb", 0), peak)
        if answer.kind == "transport-failure":
            raise _Stop(f"transport:{answer.reason}")
        with state.locked(run.lay):
            if answer.kind == "ok":
                state.write_json_exclusive(run.lay, sdir / f"result-{piece}.json",
                                           {**answer.to_json(), "model": run.server.model, "model_digest": run.server.model_digest,
                                            "prompt_sha256": extract.prompt_sha256()})
            else:
                state.write_json_exclusive(run.lay, sdir / f"failed-{piece}.json",
                                           {"reason": answer.reason, "model_digest": run.server.model_digest, "raw": answer.raw})
        crash_point("after-result")
        if answer.kind == "ok":
            return [answer]
    if extract.is_base(turns):
        with state.locked(run.lay):
            failed = state.read_json(sdir / f"failed-{piece}.json") or {}
            state.write_json_exclusive(run.lay, sdir / "quarantine.json", {"piece": piece, "reason": failed.get("reason", "")})
        raise _Quarantined(piece)
    run.add("split")
    left, right = extract.split(turns)
    return _answer(run, sdir, f"{piece}.0", left) + _answer(run, sdir, f"{piece}.1", right)


def _commit(run: Run, meta: state.SnapshotMeta) -> list[str]:
    from . import extract, server as srv, transcripts  # noqa: F401

    lay = run.lay
    sdir = lay.snapshot_dir(meta.tkey, meta.skey)
    made: list[str] = []
    with state.locked(lay):
        for chunk in meta.chunks:
            path = sdir / f"merged-{chunk.index}.json"
            if not path.exists():
                raise RuntimeError(f"commit before chunk {chunk.index} of {meta.skey} was merged")
        for chunk in meta.chunks:
            merged = state.read_json(sdir / f"merged-{chunk.index}.json")
            for item in merged["proposals"]:
                proposal = state.Proposal(**item)
                key = state.content_key(proposal.description, proposal.body)
                cid = state.candidate_id(key)
                if state.read_candidate(lay, cid) is not None:
                    run.add("duplicates")
                    continue
                candidate = state.Candidate(id=cid, key=key, name=proposal.name, description=proposal.description,
                                            body=proposal.body, source=extract.source(meta.host, meta.last_date),
                                            host=meta.host, session8=meta.session[:8], date=meta.last_date, skey=meta.skey)
                state.write_json_exclusive(lay, lay.candidate(cid), candidate.__dict__)
                made.append(cid)
                run.add("candidates")
                crash_point("after-candidate")
        old = state.read_cursor(lay, meta.tkey)
        kept = () if (old is None or meta.rewritten) else old.unreadable
        cursor = state.Cursor(host=meta.host, path=meta.path, size_at_end=meta.size, prefix_sha256=meta.prefix_sha256,
                              done_offset=meta.end, unreadable=tuple(kept) + tuple(meta.unreadable))
        state.replace_json(lay, lay.cursor(meta.tkey), cursor.to_json())
        crash_point("after-cursor")
        turns: list[str] = []
        for chunk in meta.chunks:
            turns.extend(t["hash"] for t in state.read_json(sdir / f"input-{chunk.index}.json"))
        state.write_json_exclusive(lay, sdir / "done.json", {"candidates": made, "turns": turns})
    return made


def _finish_snapshot(run: Run, tkey: str, skey: str) -> None:
    from . import extract, server as srv, transcripts  # noqa: F401

    lay = run.lay
    meta = state.read_snapshot(lay, tkey, skey)
    if meta is None:
        return
    sdir = lay.snapshot_dir(tkey, skey)
    for chunk in meta.chunks:
        if (sdir / f"merged-{chunk.index}.json").exists():
            continue
        turns = _turns_from(state.read_json(sdir / f"input-{chunk.index}.json"))
        try:
            answers = _answer(run, sdir, str(chunk.index), turns)
        except _Quarantined:
            run.add("quarantined")
            return
        proposals = [p.__dict__ for a in answers for p in a.proposals]
        dropped: dict = {}
        for a in answers:
            for reason, n in a.dropped.items():
                dropped[reason] = dropped.get(reason, 0) + n
        run.add("proposals", len(proposals))
        run.add("dropped", sum(dropped.values()))
        with state.locked(lay):
            state.write_json_exclusive(lay, sdir / f"merged-{chunk.index}.json", {"proposals": proposals, "dropped": dropped})
    _commit(run, meta)
    run.add("snapshots")


def _new_snapshot(run: Run, t: transcripts.Transcript) -> tuple[str, str] | None:
    from . import extract, server as srv, transcripts  # noqa: F401

    lay = run.lay
    cursor = state.read_cursor(lay, t.tkey)
    try:
        projection = transcripts.snapshot(t, cursor, state.ledger(lay, t.tkey))
    except FileNotFoundError:
        run.add("vanished")
        return None
    if projection is None:
        return None
    run.add("new_snapshots")
    run.add("projected_turns", len(projection.turns) + projection.counts.get("ledger", 0))
    if projection.rewritten:
        run.add("rewritten")
    run.add("unreadable", len(projection.unreadable))
    chunks = extract.chunks(projection.turns)
    meta = state.SnapshotMeta(
        host=t.host, session=t.session, tkey=t.tkey, path=str(t.path), size=t.size, start=projection.start,
        end=projection.end, prefix_sha256=projection.prefix_sha256, rewritten=projection.rewritten, created=time.time(),
        last_date=projection.last_date,
        chunks=tuple(state.ChunkMeta(index=i, sha256=state.sha256_bytes(state.dumps([t_.__dict__ for t_ in c])),
                                     chars=extract.chars(c), turns=len(c)) for i, c in enumerate(chunks)),
        unreadable=projection.unreadable, counts=dict(projection.counts), rule=transcripts.PROJECTION_RULE)
    sdir = lay.snapshot_dir(t.tkey, meta.skey)
    with state.locked(lay):
        if (sdir / "snapshot.json").exists():
            return t.tkey, meta.skey
        for i, chunk in enumerate(chunks):
            state.write_json_exclusive(lay, sdir / f"input-{i}.json", [t_.__dict__ for t_ in chunk])
        state.write_json_exclusive(lay, sdir / "snapshot.json", meta.to_json())
    run.add("chunks", len(chunks))
    crash_point("after-snapshot")
    return t.tkey, meta.skey


def _find_snapshot(lay: state.Layout, skey: str) -> Path:
    for tdir in lay.snapshots.iterdir() if lay.snapshots.is_dir() else ():
        if (tdir / skey / "snapshot.json").exists():
            return tdir / skey
    raise MemsyncError(EXIT_INVALID, f"no snapshot {skey}")


def _write_all(fd: int, data: bytes) -> None:
    """os.write can take fewer bytes than given; a log line is only complete when every byte was written."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _log(lay: state.Layout, line: str) -> None:
    """agent.log is a log, not state: one O_APPEND write per line, outside the lock (plan: Automation)."""
    try:
        lay.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lay.agent_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _write_all(fd, f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}\n".encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def _rotate_log(lay: state.Layout) -> None:
    try:
        if lay.agent_log.stat().st_size <= LOG_ROTATE_BYTES:
            return
        with state.locked(lay, wait=0):
            data = lay.agent_log.read_bytes()[-LOG_KEEP_BYTES:]
            state.replace(lay, lay.agent_log, data)
    except (OSError, MemsyncError):
        pass


OLD_RULE = "made before the private-tag rule"


def _stale(meta: state.SnapshotMeta, exclusions) -> str | None:
    """Why an open snapshot must not reach the model: its cached text predates a rule that would have cut or
    skipped it. None when it may be finished."""
    from . import transcripts

    if meta.rule < transcripts.PROJECTION_RULE:
        return OLD_RULE
    reason = transcripts.excluded_path(meta.host, Path(meta.path), exclusions)
    return {"excluded-project": "excluded project", "no-cwd": "no starting directory to check"}.get(reason)


def _discard(lay: state.Layout, sdir: Path, meta: state.SnapshotMeta, reason: str) -> None:
    """Close a snapshot without extracting it: its range becomes unreadable in the cursor, then done.json says so.
    Rerunning after a crash between the two writes converges."""
    old = state.read_cursor(lay, meta.tkey)
    kept = () if (old is None or meta.rewritten) else old.unreadable
    if old is not None and old.done_offset >= meta.end and any(u.reason == reason for u in old.unreadable):
        cursor = old
    else:
        gone = state.Unreadable(meta.start, meta.end, meta.prefix_sha256, reason)
        cursor = state.Cursor(meta.host, meta.path, meta.size, meta.prefix_sha256, meta.end, tuple(kept) + (gone,))
    state.replace_json(lay, lay.cursor(meta.tkey), cursor.to_json())
    crash_point("after-discard-cursor")
    turns: list[str] = []
    for chunk in meta.chunks:
        turns.extend(t["hash"] for t in state.read_json(sdir / f"input-{chunk.index}.json") or ())
    state.write_json_exclusive(lay, sdir / "done.json", {"candidates": [], "turns": turns, "discarded": True})


def _discard_stale(run: Run, exclusions) -> None:
    lay = run.lay
    with state.locked(lay):
        for wanted in ("unfinished", "quarantined"):
            for tkey, skey in state.snapshots_in(lay, wanted):
                meta = state.read_snapshot(lay, tkey, skey)
                if meta is None:
                    run.add("unreadable_snapshots")
                    continue
                why = _stale(meta, exclusions)
                if why:
                    _discard(lay, lay.snapshot_dir(tkey, skey), meta, f"discarded snapshot {skey}: {why}")
                    run.add("stale_snapshots")


def run_capture(settings: state.Settings, home: Path, since: float | None, idle: float, budget: float,
                out: Callable[[str], None]) -> int:
    from . import exclude, extract, server as srv, transcripts  # noqa: F401

    lay = state.layout(settings.state, settings.repo)
    counts: dict = {}
    started = time.time()
    outcome = "ok"
    import memsync

    with state.run_lock(lay):
        with state.locked(lay):
            state.replace_json(lay, lay.last_run, {"started": started, "outcome": "running", "memsync_file": memsync.__file__})
        run = Run(lay, settings, None, time.monotonic() + budget, counts)
        try:
            exclusions = exclude.for_state(settings.state, home)
            _discard_stale(run, exclusions)
            with srv.running(lay, settings) as server:
                run.server = server
                for tkey, skey in state.snapshots_in(lay, "unfinished"):
                    _finish_snapshot(run, tkey, skey)
                eligible, skipped = transcripts.discover(home, time.time(), since, idle, exclusions)
                counts["eligible"] = len(eligible)
                counts["skipped"] = sum(skipped.values())
                for t in eligible:
                    if time.monotonic() >= run.deadline:
                        raise _Stop("budget")
                    if state.has_open_snapshot(lay, t.tkey):
                        continue
                    made = _new_snapshot(run, t)
                    if made:
                        _finish_snapshot(run, *made)
        except _Stop as stop:
            outcome = f"FAIL {stop}" if str(stop).startswith("transport") else str(stop)
        except srv.ServerError as error:
            outcome = f"FAIL {error}"
        except MemsyncError as error:
            outcome = "busy" if error.code == EXIT_LOCKED else f"FAIL {error}"
            raise
        except BaseException as error:
            # The class only: an exception's message can quote transcript text.
            outcome = f"FAIL error:{type(error).__name__}"
            raise
        finally:
            record = {"started": started, "ended": time.time(), "outcome": outcome, "memsync_file": memsync.__file__,
                      "model": settings.model, "counts": counts, "wall_seconds": int(time.time() - started)}
            with state.locked(lay):
                # runs.jsonl first: it is what a measurement sums, and last-run.json left "running" is a WARN.
                state.append_line(lay, lay.runs, record)
                state.replace_json(lay, lay.last_run, record)
    _rotate_log(lay)
    out(f"capture: {outcome}; " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return EXIT_OFFLINE if outcome.startswith("FAIL") else EXIT_OK


def check(settings: state.Settings, out: Callable[[str], None]) -> int:
    from . import extract, server as srv, transcripts  # noqa: F401

    lay = state.layout(settings.state, settings.repo)
    with state.run_lock(lay):
        with srv.running(lay, settings) as server:
            out(f"capture check: ok (model {server.model} {server.model_digest[:12]}, private server on port {server.port})")
    return EXIT_OK


def retry(settings: state.Settings, skey: str, out: Callable[[str], None]) -> int:
    from . import transcripts

    lay = state.layout(settings.state, settings.repo)
    with state.run_lock(lay), state.locked(lay):
        sdir = _find_snapshot(lay, skey)
        if not (sdir / "quarantine.json").exists():
            raise MemsyncError(EXIT_INVALID, f"snapshot {skey} is not quarantined")
        meta = state.read_snapshot(lay, sdir.parent.name, skey)
        if meta is None or meta.rule < transcripts.PROJECTION_RULE:
            raise MemsyncError(EXIT_INVALID, f"snapshot {skey} was {OLD_RULE}; the next capture run discards it")
        for path in [sdir / "quarantine.json", *sdir.glob("failed-*.json")]:
            state.remove(lay, path)
    out(f"snapshot {skey} will be retried by the next capture run")
    return EXIT_OK


def discard(settings: state.Settings, skey: str, out: Callable[[str], None]) -> int:
    lay = state.layout(settings.state, settings.repo)
    with state.run_lock(lay), state.locked(lay):
        sdir = _find_snapshot(lay, skey)
        if not (sdir / "quarantine.json").exists():
            raise MemsyncError(EXIT_INVALID, f"snapshot {skey} is not quarantined")
        _discard(lay, sdir, state.read_snapshot(lay, sdir.parent.name, skey), f"discarded snapshot {skey}")
    out(f"snapshot {skey} discarded; its range is recorded as unreadable")
    return EXIT_OK


# inbox


def _record(candidate: state.Candidate, name: str) -> records.Record:
    return records.validate_fields("memory", name, candidate.description, candidate.source, candidate.body, f"memory/{name}")


def _record_sha(record: records.Record) -> str:
    return state.sha256_bytes(records.serialize(record).encode())


def _record_keys(repo: Path) -> dict[str, str]:
    """Content key → record key of every record in the repo; empty when the tree does not scan (a mid-merge repo)."""
    try:
        return {state.content_key(e.record.description, e.record.body): f"{e.record.track}/{e.record.name}" for e in records.scan(repo)}
    except MemsyncError:
        return {}


def _need_candidate(lay: state.Layout, cid: str) -> state.Candidate:
    candidate = state.read_candidate(lay, cid)
    if candidate is None:
        raise MemsyncError(EXIT_INVALID, f"no candidate {cid}")
    return candidate


def _resolve_commands(intent: state.Intent) -> list[str]:
    key = intent.relpath[: -len(".md")]
    return [f"{command()} inbox accept {intent.id}", f"{command()} forget {key}, then {command()} inbox abandon {intent.id}"]


def _review_record(lay: state.Layout, key: str):
    """The review verdict entry for a candidate key, or None (the review package is optional for capture)."""
    from ..review import judge as review_judge
    from ..review import layout as review_layout

    return review_judge.read_verdict(review_layout(lay.root.parent), key)


def describe_verdict(record) -> str:
    from ..review import judge as review_judge

    if isinstance(record, review_judge.Verdict):
        if record.keep:
            return f"keep ({record.reason})"
        return f"drop {record.label}: {record.reason}"
    if isinstance(record, review_judge.Unjudgeable):
        if record.failures >= review_judge.TERMINAL_FAILURES:
            return f"unjudgeable after {record.failures} run(s)"
        return f"unjudgeable after {record.failures} run(s); will retry"
    if isinstance(record, review_judge.NoEvidence):
        return "no source chunk"
    if isinstance(record, review_judge.Expired):
        return "expired before judging"
    return "unknown verdict"


def inbox_list(lay: state.Layout, repo: Path, out: Callable[[str], None], dropped: bool = False) -> int:
    keys = _record_keys(repo)
    pending = state.pending(lay)
    listed = 0
    hidden = 0
    for c in pending:
        record = _review_record(lay, c.key)
        if dropped:
            if record is None or getattr(record, "keep", None) is True:
                continue
            out(f"{c.id}  memory/{safe(c.name)}  {c.host} {c.date}  {describe_verdict(record)}")
            listed += 1
            continue
        if record is not None:
            hidden += 1
            continue
        flags = []
        if (repo / c.relpath).exists():
            flags.append("EXISTS")
        if c.key in keys:
            flags.append("SAME-AS-RECORD")
        out(f"{c.id}  memory/{safe(c.name)}  {c.host} {c.date}  {safe(c.description)}{'  ' + ' '.join(flags) if flags else ''}")
        listed += 1
    intents = sorted(lay.intents.glob("*.json")) if lay.intents.is_dir() else []
    for path in intents:
        intent = state.read_intent(lay, path.stem)
        if intent:
            out(f"{intent.id}  accept in progress for {intent.relpath}; resolve with: " + " | ".join(_resolve_commands(intent)))
    if hidden:
        out(f"{hidden} candidate(s) have a judge verdict; see {command()} inbox list --dropped")
    if not listed and not intents and not hidden:
        out("inbox empty")
    return EXIT_OK


def inbox_show(lay: state.Layout, repo: Path, cid: str, out: Callable[[str], None]) -> int:
    c = _need_candidate(lay, cid)
    out(f"candidate {c.id}  memory/{safe(c.name)}  ({safe(c.host)} {safe(c.date)}, session {safe(c.session8)})")
    out(f"description: {safe(c.description)}")
    out(f"source: {safe(c.source)}")
    out(safe(c.body, keep_newlines=True))
    target = repo / c.relpath
    if target.exists():
        out(f"--- existing {c.relpath} ---")
        out(safe(target.read_text(errors="replace"), keep_newlines=True))
    decision = state.read_decision(lay, cid)
    if decision:
        out(f"decided: {decision.decision}")
    record = _review_record(lay, c.key)
    if record is not None:
        out(f"judge: {describe_verdict(record)}")
    return EXIT_OK


def _replay(lay: state.Layout, repo: Repo, candidate: state.Candidate, intent: state.Intent, out: Callable[[str], None],
            rebuild: bool = True) -> None:
    name = intent.relpath[len("memory/"): -len(".md")]
    record = _record(candidate, name)
    target = repo.path / intent.relpath
    current = state.sha256_file(target)
    if current == intent.record_sha256:
        pass
    elif current == (None if intent.before == "absent" else intent.before):
        # The repo may have changed since the intent was written (a merge started, a record broke): the same checks
        # remember runs, before any write. The intent stays, so a refusal here loses nothing.
        repo.checks(record)
        repo.store_record(record)
    else:
        raise MemsyncError(EXIT_CONFLICT, f"{intent.relpath} changed after you decided; see {command()} inbox show {intent.id}, "
                                          f"then {command()} inbox abandon {intent.id}")
    crash_point("after-record")
    if rebuild:
        repo.rebuild()
    state.write_json_exclusive(lay, lay.decision(intent.id), state.Decision(intent.id, candidate.key, "accepted", intent.relpath, time.time()).__dict__)
    crash_point("after-decision")
    state.remove(lay, lay.intent(intent.id))
    out(f"accepted {intent.id} as {intent.relpath}")


def inbox_accept(lay: state.Layout, repo: Repo, cid: str, name: str | None, overwrite: bool, out: Callable[[str], None],
                 rebuild: bool = True) -> int:
    with state.locked(lay):
        candidate = _need_candidate(lay, cid)
        intent = state.read_intent(lay, cid)
        with repo.held_lock():
            if intent is not None:
                if (name and _record(candidate, name).relpath != intent.relpath) or (overwrite and not intent.overwrite):
                    raise MemsyncError(EXIT_INVALID, f"an accept of {cid} is in progress with other options; finish it with "
                                                     f"{command()} inbox accept {cid}, or run {command()} inbox abandon {cid}")
                _replay(lay, repo, candidate, intent, out, rebuild=rebuild)
                return EXIT_OK
            if state.read_decision(lay, cid) is not None:
                raise MemsyncError(EXIT_INVALID, f"candidate {cid} is already decided")
            record = _record(candidate, name or candidate.name)
            repo.checks(record)
            target = repo.path / record.relpath
            sha = _record_sha(record)
            current = state.sha256_file(target)
            if current == sha:
                if rebuild:
                    repo.rebuild()
                state.write_json_exclusive(lay, lay.decision(cid), state.Decision(cid, candidate.key, "accepted", record.relpath, time.time()).__dict__)
                out(f"accepted {cid}; {record.relpath} already holds it")
                return EXIT_OK
            if current is not None and not overwrite:
                raise MemsyncError(EXIT_CONFLICT, f"{record.relpath} exists with other content; see {command()} inbox show {cid}, "
                                                  f"then accept with --overwrite or --name <other>")
            intent = state.Intent(cid, record.relpath, sha, current or "absent", overwrite)
            state.write_json_exclusive(lay, lay.intent(cid), intent.__dict__)
            crash_point("after-intent")
            _replay(lay, repo, candidate, intent, out, rebuild=rebuild)
    return EXIT_OK


def inbox_abandon(lay: state.Layout, repo: Repo, cid: str, out: Callable[[str], None]) -> int:
    with state.locked(lay), repo.held_lock():
        intent = state.read_intent(lay, cid)
        if intent is None:
            raise MemsyncError(EXIT_INVALID, f"no accept in progress for {cid}")
        current = state.sha256_file(repo.path / intent.relpath)
        if current == intent.record_sha256:
            lines = [f"the accept already wrote {intent.relpath}; finish it with {command()} inbox accept {cid}, "
                     f"or run {command()} forget {intent.relpath[:-len('.md')]} and then {command()} inbox abandon {cid}"]
            committed = subprocess.run(["git", "-C", str(repo.path), "cat-file", "-e", f"HEAD:{intent.relpath}"],
                                       capture_output=True).returncode == 0
            if intent.before != "absent":
                lines.append(f"the bytes it replaced are recoverable only from Git (git show HEAD:{intent.relpath}); forget "
                             f"alone does not restore them" if committed else
                             "the bytes it replaced were never committed, so nothing can restore them; forget alone does not")
            raise MemsyncError(EXIT_CONFLICT, "; ".join(lines))
        state.remove(lay, lay.intent(cid))
        if current != (None if intent.before == "absent" else intent.before):
            out(f"abandoned the accept of {cid}; {intent.relpath} now holds other bytes, which you wrote")
        else:
            out(f"abandoned the accept of {cid}; the candidate is pending again")
    return EXIT_OK


def inbox_reject(lay: state.Layout, repo: Path, cid: str, out: Callable[[str], None]) -> int:
    with state.locked(lay):
        candidate = _need_candidate(lay, cid)
        if state.read_intent(lay, cid) is not None:
            raise MemsyncError(EXIT_INVALID, f"an accept of {cid} is in progress; run {command()} inbox abandon {cid} first")
        if state.read_decision(lay, cid) is not None:
            raise MemsyncError(EXIT_INVALID, f"candidate {cid} is already decided")
        record = _record(candidate, candidate.name)
        if state.sha256_file(repo / record.relpath) == _record_sha(record):
            raise MemsyncError(EXIT_CONFLICT, f"{record.relpath} holds this candidate's record; run {command()} forget "
                                              f"memory/{candidate.name} first")
        state.write_json_exclusive(lay, lay.decision(cid), state.Decision(cid, candidate.key, "rejected", "", time.time()).__dict__)
    out(f"rejected {cid}")
    return EXIT_OK


def add_parsers(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("capture", help="propose memories from finished Claude Code and Codex sessions (local model only)")
    p.add_argument("--since", type=duration, default=3 * 86400, help="only sessions modified within this window (default 3d; all)")
    p.add_argument("--idle", type=bounded, default=30 * 60, help="only sessions idle this long (default 30m)")
    p.add_argument("--budget", type=bounded, default=900, help="stop starting model calls after this long (default 900s)")
    p.add_argument("--model", choices=state.ALLOWED_MODELS)
    p.add_argument("--settings", type=Path, help="settings.json of an installed bundle")
    p.add_argument("--check", action="store_true", help="start the private model server, prove it local, stop it")
    p.add_argument("--quiet", action="store_true", help="print nothing on success; failures go to agent.log")
    p.add_argument("--retry", metavar="SNAPSHOT", help="clear a quarantined snapshot so the next run retries it")
    p.add_argument("--discard", metavar="SNAPSHOT", help="give up on a quarantined snapshot, recording its range as unreadable")
    p = sub.add_parser("inbox", help="review captured candidates")
    isub = p.add_subparsers(dest="inbox_command")
    p = isub.add_parser("list", help="pending candidates and accepts in progress (the default)")
    p.add_argument("--dropped", action="store_true",
                   help="the candidates a judge verdict settled: drops, unjudgeable, expired, no evidence")
    q = isub.add_parser("show", help="a candidate and any record it would replace")
    q.add_argument("id")
    q = isub.add_parser("accept", help="turn a candidate into a record")
    q.add_argument("id")
    q.add_argument("--name", help="record name to use instead of the candidate's")
    q.add_argument("--overwrite", action="store_true", help="replace an existing record with other content")
    q = isub.add_parser("reject", help="never propose this content again")
    q.add_argument("id")
    q = isub.add_parser("abandon", help="drop an accept that did not finish")
    q.add_argument("id")


def capture_command(args: argparse.Namespace, settings: state.Settings) -> int:
    if args.model:
        settings = state.Settings(**{**settings.__dict__, "model": args.model})
    lay = state.layout(settings.state, settings.repo)
    quiet = args.quiet
    out: Callable[[str], None] = (lambda _line: None) if quiet else print
    try:
        if args.retry:
            return retry(settings, args.retry, out)
        if args.discard:
            return discard(settings, args.discard, out)
        if args.check:
            return check(settings, out)
        code = run_capture(settings, Path.home(), args.since, args.idle, args.budget, out)
        if code and quiet:
            last = state.read_json(lay.last_run) or {}
            _log(lay, f"capture: {last.get('outcome', 'failed')}")
        return code
    except MemsyncError as error:
        if quiet:
            if error.code != EXIT_LOCKED:
                _log(lay, f"capture: {error}")
            elif "already running" not in str(error):
                _log(lay, "busy")
            return error.code
        raise
    except Exception as error:
        if quiet:
            _log(lay, f"capture: FAIL error:{type(error).__name__}")
            return 1
        raise


def inbox_command(args: argparse.Namespace, settings: state.Settings, repo: Repo) -> int:
    lay = state.layout(settings.state, settings.repo)
    command = args.inbox_command or "list"
    if command == "list":
        return inbox_list(lay, repo.path, print, dropped=getattr(args, "dropped", False))
    if command == "show":
        return inbox_show(lay, repo.path, args.id, print)
    if command == "accept":
        return inbox_accept(lay, repo, args.id, args.name, args.overwrite, print)
    if command == "reject":
        return inbox_reject(lay, repo.path, args.id, print)
    return inbox_abandon(lay, repo, args.id, print)


def stale_intents(lay: state.Layout, now: float) -> Iterable[state.Intent]:
    if lay.intents.is_dir():
        for path in lay.intents.glob("*.json"):
            intent = state.read_intent(lay, path.stem)
            if intent and now - path.stat().st_mtime > INTENT_STALE_SECONDS:
                yield intent
