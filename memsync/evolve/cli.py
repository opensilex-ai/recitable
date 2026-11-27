"""The evolve commands: `evolve scan|retire|run|candidates|accept|forget-host`, `digest`, `retract`, `restore`, and evolve status lines.

`lesson list|accept|reject` (in `lesson.py`) reviews pending lessons one at a time and is dispatched from here."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import EXIT_INVALID, EXIT_OK, MemsyncError, command, ontology, records
from . import buttons, cardindex, digest, policy, promote, retire, usage

ACTION_LABELS = {
    ("candidate", "active"): "promoted",
    ("candidate", "pending"): "pending",
    ("pending", "active"): "activated",
    ("active", "archived"): "archived",
    ("archived", "active"): "restored",
    ("retracted", "active"): "restored",
    ("retracted", "pending"): "restored",
}
OWNER_ACCEPT = "owner-accept"
RULE_NOTES = {"unused-60d": f"not retrieved for {policy.UNUSED_DAYS} days"}


@dataclass(frozen=True)
class Context:
    """What the evolve commands need from the CLI shell: the store, the state, a reindex and the store lock."""

    repo: Path
    state: Path
    home: Path
    reindex: Callable[[], None]
    lock: Callable[[], AbstractContextManager]
    today: str = ""
    signals_runner: Callable[[ontology.Store, "argparse.Namespace", bool], dict] | None = None
    lock_nowait: Callable[[], AbstractContextManager] | None = None

    def store(self, dry_run: bool = False) -> ontology.Store:
        return ontology.Store(self.repo, self.state, ontology.host_id(self.state, create=not dry_run),
                              today=self.today or datetime.date.today().isoformat(),
                              lessons_activate=policy.LESSONS_ACTIVATE)


def _digests(state: Path) -> Path:
    return ontology.local_for(state).root / "digests"


def _week(day: str) -> str:
    year, week, _ = datetime.date.fromisoformat(day).isocalendar()
    return f"{year}-W{week:02d}"


def _logs(repo: Path, local: ontology.Local) -> dict[str, str]:
    """Each action log's text by name; an unreadable one raises, so a digest never counts it as empty."""
    return {"local" if path == local.actions else str(path.relative_to(repo)): raw.decode()
            for path, raw in ontology.read_action_logs(repo, local)}


def _log_lengths(repo: Path, local: ontology.Local) -> dict[str, int]:
    return {name: len(text.splitlines()) for name, text in _logs(repo, local).items()}


def _actions(repo: Path, local: ontology.Local, seen: dict[str, int] | None = None) -> list[tuple[dict, bool]]:
    """Actions not yet in a digest, with whether each is local only (this Mac's log of pending lessons), oldest first.

    `seen` counts the lines of each append-only log the previous digest covered, so an action logged after it, even in
    the same second, is shown once. A line that is not JSON is skipped; the run that met it reports the failure."""
    lines = []
    for name, text in _logs(repo, local).items():
        for index, raw in enumerate(text.splitlines()):
            if index < (seen or {}).get(name, 0) or not raw.strip():
                continue
            try:
                action = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(action, dict):
                lines.append((action, name == "local"))
    return sorted(lines, key=lambda pair: str(pair[0].get("time", "")))


def _unpublished(repo: Path) -> int:
    has_main = subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", "origin/main"],
                              capture_output=True).returncode == 0
    span = "origin/main..HEAD" if has_main else "HEAD"
    proc = subprocess.run(["git", "-C", str(repo), "rev-list", "--count", span], capture_output=True, text=True)
    return int(proc.stdout.strip() or 0) if proc.returncode == 0 else 0


def _host_name(repo: Path) -> dict[str, str]:
    raw = repo / ontology.HOST_FILE
    if not raw.exists():
        return {}
    data = json.loads(raw.read_text())
    return {data["host"]: data["name"]}


def _stone(view: ontology.View, key: str, evidence: tuple[str, ...], repo: Path | None = None,
           local: ontology.Local | None = None) -> ontology.Tombstone | None:
    """The tombstone `restore` would choose (the latest retract names it), so the digest and a press agree."""
    stones = view.retracted.get(key, [])
    if repo is not None:
        latest = retire._latest_action(retire._actions(repo, local), key, "retracted")
        named = [s for s in stones if latest and s.name[:16] in latest.get("evidence", [])]
        if named:
            return named[0]
    named = [s for s in stones if s.name[:16] in evidence]
    return named[0] if named else (stones[0] if len(stones) == 1 else None)


def _record_text(view: ontology.View, key: str, evidence: tuple[str, ...] = (), repo: Path | None = None,
                 local: ontology.Local | None = None) -> str | None:
    where = view.locations.get(key, [])
    if where == ["pending"]:
        return view.pending[key].record
    if where:
        rel = ontology.archive_path(key) if where == [ontology.ARCHIVE] else ontology.record_path(key)
        raw = view.files.get(rel)
        return raw.decode() if raw is not None else None
    stone = _stone(view, key, evidence, repo, local)
    return stone.record if stone else None


def _item(view: ontology.View, key: str, action: str, rule: str, evidence: tuple[str, ...],
          local_only: bool = False, local_words: dict | None = None, repo: Path | None = None,
          local: ontology.Local | None = None, text: str | None = None) -> digest.Item:
    text = text or _record_text(view, key, evidence, repo, local)
    description, body = "(record removed)", ""
    if text is not None:
        track, name = records.parse_key(key)
        record = records.parse(track, name, text, key)
        description, body = record.description, record.body
    unit = view.units.get(key) or (view.pending[key].unit if key in view.pending else None)
    if unit is None:
        stone = _stone(view, key, evidence, repo, local)
        unit = stone.unit if stone else None
    methods = tuple(dict.fromkeys(e.method for e in unit.evidence)) if unit else ()
    words = local_words.get(key, {}) if local_words else {}
    return digest.Item(key, action, rule, description, body, unit.form if unit else None,
                       unit.scope if unit else (), methods, evidence, quotes=tuple(words.get("quotes", ())),
                       command=words.get("command") or None, paths=tuple(words.get("paths", ())),
                       note=RULE_NOTES.get(rule), local_only=local_only)


def pending_item(view: ontology.View, key: str, words: dict, repo: Path, local: ontology.Local) -> digest.Item:
    """A pending lesson as the local digest and `lesson list` show it: its own text, even if a record took its name."""
    pending = view.pending[key]
    refs = tuple(dict.fromkeys(e.ref for e in pending.unit.evidence if e.ref))
    return _item(view, key, "pending", "m2-recurrence", refs, local_only=True, local_words=words, repo=repo, local=local,
                 text=pending.record)


def _label(action: dict) -> str:
    source, target, rule = action["from"], action["to"], action["rule"]
    if target == "retracted":
        return "retracted"
    if source == "pending" and target == "candidate":
        return "dropped"
    if target == "candidate":
        return "forgotten"
    if rule.startswith("reconcile"):
        return "reconciled"
    if rule == OWNER_ACCEPT:
        return "accepted"
    return ACTION_LABELS.get((source, target), "reconciled")


def _shown(state: Path) -> Path:
    return ontology.local_for(state).root / "candidates-shown.json"


def stated_batch(store: ontology.Store, week: str, record: bool) -> tuple[tuple[promote.Candidate, ...], int]:
    """The week's rules stated once (m1), chosen once per week, and how many no week has listed yet.

    A new week's choice (ids in no earlier batch, oldest first) is written only with `record`, before the digest files,
    so a second digest that week, or one after a crash between the two writes, lists the same batch."""
    shown = _read_json(_shown(store.state))
    stated = {c.id: c for c in promote.load_candidates(store).values() if c.kind == "m1"}
    if week not in shown:
        listed = {cid for ids in shown.values() for cid in ids}
        fresh = sorted((c for c in stated.values() if c.id not in listed), key=lambda c: (c.date, c.id))
        shown[week] = [c.id for c in fresh[:policy.STATED_PER_WEEK]]
        if record:
            _write_private(_shown(store.state), json.dumps(shown, sort_keys=True) + "\n")
    listed = {cid for ids in shown.values() for cid in ids}
    return tuple(stated[cid] for cid in shown[week] if cid in stated), sum(1 for cid in stated if cid not in listed)


def local_words(state: Path) -> dict[str, dict]:
    """The words behind each evolve record (quotes, or command and paths), by key; they never leave this Mac."""
    root = ontology.local_for(state).root / "evidence"
    return {f"{p.parent.name}/{p.stem}": json.loads(p.read_text()) for p in root.glob("*/*.json")} if root.is_dir() else {}


def build_digest(ctx: Context, store: ontology.Store, result: retire.RetireResult, previous: dict | None,
                 problems: tuple[str, ...] = (), record_stated: bool = False) -> digest.Digest:
    """`previous` is the last digest's record: when it was written and how much of each action log it covered."""
    view = store.view()
    problems = tuple(problems) + tuple(f"store check: {problem}" for problem in ontology.check(view))
    words = local_words(ctx.state)
    since = previous["time"] if previous else None
    items: list[digest.Item] = []
    latest: dict[str, tuple[dict, bool]] = {}
    for action, local in _actions(ctx.repo, store.local, previous["seen"] if previous else None):
        if "key" in action:
            latest[action["key"]] = (action, local)
    for key, (action, local) in sorted(latest.items()):
        label = _label(action)
        if label == "pending":
            continue
        items.append(_item(view, key, label, action["rule"], tuple(action.get("evidence", ())), local_only=local, local_words=words, repo=ctx.repo, local=store.local))
    for key in sorted(view.pending):
        items.append(pending_item(view, key, words, ctx.repo, store.local))
    uses, coverage = usage.read_ledgers(ctx.repo)
    names = _host_name(ctx.repo)
    hosts = tuple((h, names.get(h, ""), c.scanned) for h, c in sorted(coverage.items()))
    stale = tuple(h for h in hosts if h[0] in result.stale)
    active = sum(1 for where in view.locations.values() if where in (["memory"], ["skill"]))
    week = _read_json(_week_counts(ctx.state))
    if week:
        excluded = {k.split(":", 1)[1]: v for k, v in week.items() if k.startswith("sessions_excluded:")}
        counts = digest.Counts(week.get("sessions_read", 0) + sum(excluded.values()), excluded, week.get("candidates", 0),
                               week.get("quotes_dropped", 0), week.get("episodes", 0), week.get("model_failures", 0),
                               _unpublished(ctx.repo), active)
    else:
        counts = digest.Counts(None, None, None, None, None, None, _unpublished(ctx.repo), active)
    retirement = digest.Retirement(result.ran, len(result.archived), policy.UNUSED_DAYS, stale, result.all_retrieved)
    live = {key for key, where in view.locations.items() if where in (["memory"], ["skill"])}
    never = tuple((key, n) for key, n in retire.never_cited(uses, store.today) if key in live)
    stated, more = stated_batch(store, _week(store.today), record_stated)
    return digest.Digest(_week(store.today), since, store.today, tuple(items), counts, retirement, hosts, never, command(),
                         problems, stated, more)


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.replace(tmp, path)


def _previous(state: Path) -> dict | None:
    last = _digests(state) / "last.json"
    return json.loads(last.read_text()) if last.exists() else None


def _card_state(state: Path) -> Path:
    return ontology.local_for(state).root / "card.json"


CARD_TIMEOUT = 120


def _card_with_buttons(ctx: Context, d: digest.Digest) -> tuple[dict, dict, dict]:
    """The fitted payload, its buttons (each key's current state) and each key's record-text hash for the index."""
    from . import buttons as buttons_mod, card as card_mod

    store = ctx.store(dry_run=True)
    view = store.view()
    payload = digest.card_payload(d)
    states = {item["key"]: ontology.state_of(view, item["key"]) for item in payload["items"]}
    buttons = {"week": d.week, "states": states}
    # Fit for the largest state line and button any item can later show, so a PATCH never has to drop an item.
    payload = card_mod.fit(payload, {"week": d.week, "states": {k: card_mod.WORST_STATE for k in states}})
    hashes = {}
    for item in payload["items"]:
        text = buttons_mod.target_text(store, view, item["key"])
        if text is not None:
            hashes[item["key"]] = cardindex.text_hash(text)
    return payload, buttons, hashes


def send_card(ctx: Context, d: digest.Digest, buttons: bool | None = None) -> str:
    """Send the read-only card through the review venv when Lark is paired; the outcome is kept for `status`.

    A card that cannot be sent never fails the run: the local digest, written before this, is the record."""
    import subprocess
    import tempfile

    # The review installer keeps one venv per requirements and interpreter (`venv/v-<key>/`); the newest is current.
    pythons = sorted((ctx.state / "review" / "venv").glob("v-*/bin/python"), key=lambda p: p.stat().st_mtime)
    config = ctx.state / "review" / "config.json"
    try:
        paired = config.exists() and all(json.loads(config.read_text()).get(k) for k in ("app_id", "open_id"))
        with_buttons = cardindex.listener_ready(ctx.home) if buttons is None else buttons
        if with_buttons:
            payload_data, button_data, hashes = _card_with_buttons(ctx, d)
        else:
            from . import card as card_mod
            payload_data, button_data, hashes = card_mod.fit(digest.card_payload(d)), None, {}
        if not pythons or not paired:
            outcome = {"ok": False, "detail": "not configured: the review venv and a Lark pairing are needed (setup --review, review pair)"}
        else:
            with tempfile.TemporaryDirectory(prefix="silex-evolve-card-") as tmp:
                payload = Path(tmp) / "payload.json"
                _write_private(payload, json.dumps({"payload": payload_data, "buttons": button_data}, ensure_ascii=False))
                proc = subprocess.run([str(pythons[-1]), "-I", str(Path(__file__).resolve().parents[1] / "bin" / "evolve_card_send.py"),
                                       str(ctx.state), str(payload)], capture_output=True, text=True, timeout=CARD_TIMEOUT)
            detail = (proc.stdout if proc.returncode == 0 else proc.stderr).strip().splitlines()
            outcome = {"ok": proc.returncode == 0, "detail": detail[-1] if detail else f"exit {proc.returncode}"}
            if outcome["ok"] and button_data is not None:
                cardindex.write_index(ctx.state, cardindex.CardIndex(
                    d.week, outcome["detail"], tuple(i["key"] for i in payload_data["items"]), hashes, time.time(), payload_data))
                outcome["detail"] += " (with buttons)"
    except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError) as error:
        outcome = {"ok": False, "detail": f"{type(error).__name__}: {error}"}
    _write_private(_card_state(ctx.state), json.dumps({"week": d.week, **outcome}) + "\n")
    return ("card sent: " if outcome["ok"] else "card not sent: ") + outcome["detail"]


def write_digest(ctx: Context, store: ontology.Store, result: retire.RetireResult, problems: tuple[str, ...] = ()) -> Path:
    d = build_digest(ctx, store, result, _previous(ctx.state), problems, record_stated=True)
    base = _digests(ctx.state)
    path = base / digest.file_name(d.week)
    _write_private(path, digest.markdown(d))
    _write_private(path.with_suffix(".txt"), digest.terminal(d))
    record = {"time": store.now, "week": d.week, "seen": _log_lengths(ctx.repo, store.local)}
    _write_private(base / "last.json", json.dumps(record) + "\n")
    print(send_card(ctx, d))
    return path


def _last_run(state: Path) -> Path:
    return ontology.local_for(state).root / "last-run.json"


def _week_counts(state: Path) -> Path:
    """Signal counts summed over the runs since the last digest; the weekly digest shows and resets them."""
    return ontology.local_for(state).root / "signals-week.json"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def _add_week(state: Path, counts: dict) -> None:
    week = _read_json(_week_counts(state))
    for name, value in counts.items():
        if isinstance(value, int):
            week[name] = week.get(name, 0) + value
    _write_private(_week_counts(state), json.dumps(week, sort_keys=True) + "\n")


def prepare(ctx: Context, store: ontology.Store) -> list[str]:
    """Before any transition: finish or roll back a crashed one, and on the evolve host reconcile what the user did."""
    said = []
    done = store.recover()
    if done:
        said.append(f"recovered an interrupted transition: {done}")
    try:
        ontology.require_host(ctx.repo, ctx.state)
    except MemsyncError:
        return said
    for outcome in store.reconcile(reindex=ctx.reindex):
        said += [f"{a['rule']}: {a['key']}" for a in outcome.actions]
        said += [f"reconcile skipped {path}: uncommitted changes" for path in outcome.skipped]
    return said


def cmd_scan(ctx: Context, args: argparse.Namespace) -> int:
    store = ctx.store(args.dry_run)
    if args.dry_run:
        result = usage.scan(store, ctx.home, dry_run=True)
    else:
        with ctx.lock():
            for line in prepare(ctx, store):
                print(line)
            result = usage.scan(store, ctx.home)
    if result.skipped:
        print(f"skipped: uncommitted changes in {', '.join(result.skipped)}; commit or revert them, then rerun")
    print(f"transcripts: {result.files} files, {result.lines} lines, {result.unreadable} unreadable; {result.new_uses} new uses")
    state = usage.coverage_state(result.coverage, store.today, retire.dropped_hosts(ctx.repo), policy.STALE_DAYS)
    print(f"coverage start: {state.start or 'unknown'}; current: {'yes' if state.current else 'no'}"
          + (f" (stale: {', '.join(state.stale)})" if state.stale else ""))
    if args.dry_run:
        print("key retrieved cited first-seen last-seen")
        for key, u in usage.summarize(result.uses).items():
            print(f"{key} {u.retrieved} {u.cited} {u.first_seen} {u.last_seen}")
    return EXIT_OK


def _retire(ctx: Context, store: ontology.Store, dry_run: bool) -> retire.RetireResult:
    """A dry run also counts this Mac's transcripts as a scan would, without writing, so it answers what a run would do."""
    if dry_run:
        scanned = usage.scan(store, ctx.home, dry_run=True)
        uses, coverage = list(scanned.uses), scanned.coverage
    else:
        uses, coverage = usage.read_ledgers(ctx.repo)
    return retire.retire(store, uses, coverage, store.today, ctx.reindex, dry_run=dry_run)


def _print_retire(result: retire.RetireResult, dry_run: bool) -> None:
    verb = "would archive" if dry_run else "archived"
    if not result.ran and not result.stale:
        print(f"retirement skipped: no usage ledger in the store yet; run `{command()} evolve scan`")
        return
    if not result.ran:
        print(f"retirement skipped: stale hosts {', '.join(result.stale)}; "
              f"run `{command()} publish --yes` on that Mac, then `{command()} pull` on the evolve host")
        return
    print(f"retirement allowed; {result.records_active} active records")
    for a in result.archived:
        print(f"{verb} {a.key}: last retrieval or clock start {a.last} (clock started {a.clock_start})")
    for key in result.skipped:
        print(f"skipped {key}: uncommitted changes")
    if not result.archived:
        print(f"{verb} nothing")


def cmd_retire(ctx: Context, args: argparse.Namespace) -> int:
    store = ctx.store(args.dry_run)
    if args.dry_run:
        _print_retire(_retire(ctx, store, True), True)
        return EXIT_OK
    with ctx.lock():
        for line in prepare(ctx, store):
            print(line)
        _print_retire(_retire(ctx, store, False), False)
    return EXIT_OK


def _guards(counts: dict) -> list[str]:
    """The wave-2 dry run's two failure rules (plan, Verification)."""
    problems = []
    for host in ("claude", "codex"):
        if counts.get(f"tool_events:{host}", 0) == 0:
            problems.append(f"no {host} tool events in the window")
    excluded = sum(v for k, v in counts.items() if k.startswith("sessions_excluded:"))
    if excluded > counts.get("sessions_read", 0):
        problems.append(f"{excluded} of {excluded + counts.get('sessions_read', 0)} sessions excluded as automated, more than half")
    return problems


def _print_counts(counts: dict) -> None:
    for name in sorted(counts):
        print(f"  {name}: {counts[name]}")


def cmd_run(ctx: Context, args: argparse.Namespace) -> int:
    """One scheduled run: recover and reconcile, the usage scan (every Mac), M1 and M2 (host), and weekly
    retirement and digest (host). `--dry-run` runs M1 and M2 on a fresh read and prints counts only, writing nothing.

    A failure is recorded for `status` and, on a weekly run, written into the digest, so it is never silent."""
    if args.dry_run:
        store = ctx.store(dry_run=True)
        if ctx.signals_runner is None:
            raise MemsyncError(1, "the signals runner is not available")
        counts = ctx.signals_runner(store, args, True)
        print("evolve run --dry-run (counts only; nothing written):")
        _print_counts(counts)
        problems = _guards(counts)
        for problem in problems:
            print(f"FAIL: {problem}")
        return 1 if problems else EXIT_OK
    store = ctx.store()
    problems: list[str] = []
    retired = retire.RetireResult(False, (), (), (), 0, False)
    with ctx.lock():
        try:
            ontology.require_host(ctx.repo, ctx.state)
            is_host = True
        except MemsyncError:
            is_host = False
        try:
            for line in prepare(ctx, store):
                print(line)
            result = usage.scan(store, ctx.home)
            print(f"usage scan: {result.new_uses} new uses" + (f"; skipped {', '.join(result.skipped)}" if result.skipped else ""))
            if is_host and ctx.signals_runner is not None and not args.no_signals:
                counts = ctx.signals_runner(store, args, False)
                _add_week(ctx.state, counts)
                print("signals: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()) if isinstance(v, int)))
                activated, refused = promote.activate_due(store, ctx.reindex)
                for key in activated:
                    print(f"activated lesson {key}")
                for key in refused:
                    problems.append(f"lesson {key} not activated: its name is taken")
            if is_host and args.weekly:
                retired = _retire(ctx, store, False)
                _print_retire(retired, False)
        except MemsyncError as error:
            problems.append(str(error))
        except Exception as error:  # an unexpected failure is still recorded, so the digest and status show it
            problems.append(f"unexpected {type(error).__name__}: {error}")
        if is_host and args.weekly:
            print(f"digest: {write_digest(ctx, store, retired, tuple(problems))}")
            promote.mark_shown(store, ctx.reindex)
            _week_counts(ctx.state).unlink(missing_ok=True)
        _write_private(_last_run(ctx.state), json.dumps({"time": store.now, "ok": not problems, "problems": problems}) + "\n")
        ctx.reindex()
    if problems:
        raise MemsyncError(1, "evolve run failed: " + "; ".join(problems))
    return EXIT_OK


def run_signals(ctx: Context, store: ontology.Store, ask, embed, *, since: float | None, budget: float,
                dry_run: bool) -> dict:
    """Collect M1 and M2 candidates and promote them. The cursor and candidates stay on this Mac."""
    import time

    from ..capture import exclude
    from . import signals

    exclusions = exclude.for_state(ctx.state, ctx.home)
    cursor_path = ontology.local_for(ctx.state).root / "signals-cursor.json"
    cursor = {} if dry_run else _read_json(cursor_path)
    collected = signals.collect(ctx.home, cursor, ask, now=time.time(), since=since, deadline=time.monotonic() + budget,
                                exclude=exclusions)
    report = promote.promote(store, collected.candidates, promote.Matcher(ask, embed), ctx.reindex, dry_run=dry_run)
    if not dry_run:
        _write_private(cursor_path, json.dumps(collected.cursor, sort_keys=True) + "\n")
    counts = dict(collected.counts)
    counts.update({"stored": report.stored, "copies": report.copies, "expired": report.expired,
                   "already_recorded": report.already_recorded, "duplicates": report.duplicates,
                   "dropped_retracted": report.dropped_retracted,
                   ("would_promote" if dry_run else "promoted"): len(report.promoted),
                   ("would_pend" if dry_run else "pended"): len(report.pended),
                   ("would_merge" if dry_run else "merged"): len(report.merged),
                   ("would_restore" if dry_run else "restored"): len(report.restored)})
    return counts


def cmd_set_host(ctx: Context, args: argparse.Namespace) -> int:
    """Record this Mac as the evolve host in the store (`evolve/host.json`), committed locally; publish shares it."""
    store = ctx.store()
    path = ctx.repo / ontology.HOST_FILE
    previous = _host_name(ctx.repo)
    with ctx.lock():
        outcome = store.apply({path: ontology.host_record(ctx.state, args.name)}, rule="host-set", reindex=ctx.reindex)
    if not outcome.applied:
        print(f"skipped: uncommitted changes in {', '.join(outcome.skipped)}; publish or revert them first")
        return 1
    moved = [f"{name} ({host})" for host, name in previous.items() if host != store.host]
    print(f"this Mac ({args.name}, {store.host}) is the evolve host" + (f"; it was {moved[0]}" if moved else ""))
    print(f"share it with `{command()} publish --yes`" + (f"; on the old host run `{command()} setup --evolve scan`" if moved else ""))
    return EXIT_OK


def cmd_forget_host(ctx: Context, args: argparse.Namespace) -> int:
    with ctx.lock():
        retire.forget_host(ctx.store(), args.host, ctx.reindex)
    print(f"dropped host {args.host} from the coverage rule")
    return EXIT_OK


def cmd_retract(ctx: Context, args: argparse.Namespace) -> int:
    with ctx.lock():
        store = ctx.store()
        prepare(ctx, store)
        outcome = retire.retract(store, args.key, ctx.reindex)
    if not outcome.applied:
        print(f"skipped: uncommitted changes in {', '.join(outcome.skipped)}; publish or revert them first")
        return 1
    print(f"retracted {args.key}; undo with `{command()} restore {args.key}`")
    return EXIT_OK


def cmd_restore(ctx: Context, args: argparse.Namespace) -> int:
    with ctx.lock():
        store = ctx.store()
        prepare(ctx, store)
        outcome = retire.restore(store, args.key, ctx.reindex)
    if not outcome.applied:
        print(f"skipped: uncommitted changes in {', '.join(outcome.skipped)}; publish or revert them first")
        return 1
    print(f"restored {args.key}")
    return EXIT_OK


def cmd_candidates(ctx: Context, args: argparse.Namespace) -> int:
    """Every rule stated once (m1), newest first, with its exact body and quote. Read only."""
    found = sorted((c for c in promote.load_candidates(ctx.store(dry_run=True)).values() if c.kind == "m1"),
                   key=lambda c: (c.date, c.id), reverse=True)
    if not found:
        print("no rules stated once")
    for index, c in enumerate(found):
        print(("\n" if index else "") + "\n".join(digest.stated_entry(c, False, command())))
    return EXIT_OK


def _resolve(store: ontology.Store, cid: str) -> tuple[Path, promote.Candidate] | None:
    found = next(((path, c) for path, c in promote.load_candidates(store).items() if c.id == cid), None)
    if found is not None and found[1].kind != "m1":
        raise MemsyncError(EXIT_INVALID, f"candidate {cid} is a lesson ({found[1].kind}); only rules stated once (m1) can "
                                         "be accepted")
    return found


def _accepted(ctx: Context, store: ontology.Store, cid: str) -> str | None:
    """The key an earlier accept of this id wrote; its action carries the candidate id."""
    for action, _ in _actions(ctx.repo, store.local):
        if action.get("rule") == OWNER_ACCEPT and cid in action.get("evidence", ()):
            return action.get("key")
    return None


def _repeats(quote: str, *texts: str) -> bool:
    words = " ".join(quote.split())
    return bool(words) and any(words in " ".join(text.split()) for text in texts)


def cmd_accept(ctx: Context, args: argparse.Namespace) -> int:
    """Turn one rule stated once into a manual record the owner has read. Without --yes it shows it and changes nothing.

    The record write, the candidate's deletion and the action are one `Store.apply`. Recovery runs before the id is
    looked up, and a rerun whose candidate is gone but whose action is logged repairs the index, so any crash converges.
    A candidate whose content a record already holds is left alone and every run says so."""
    from ..capture import state as capture_state

    if not re.fullmatch(r"[0-9a-f]{16}", args.id):
        raise MemsyncError(EXIT_INVALID, f"{args.id!r} is not a full candidate id; give all 16 characters as "
                                         f"`{command()} evolve candidates` prints them")
    with ctx.lock():
        ontology.require_host(ctx.repo, ctx.state)
        store = ctx.store()
        done = store.recover()
        if done:
            print(f"recovered an interrupted transition: {done}")
        found = _resolve(store, args.id)
        if found is None:
            key = _accepted(ctx, store, args.id)
            if key is None:
                raise MemsyncError(EXIT_INVALID, f"no candidate {args.id}; `{command()} evolve candidates` lists them")
            ctx.reindex()
            print(f"already accepted: {key}")
            return EXIT_OK
        path, cand = found
        view = store.view()
        name = args.name or promote.slug(cand.description, promote._taken(view))
        record = records.validate_fields("memory", name, cand.description,
                                         f"owner accepted an evolve candidate, {cand.date}, {cand.project}", cand.body,
                                         f"memory/{name}")
        # Scanned here, not through a helper that hides a failed scan: an unreadable record must stop the accept, or the
        # duplicate check would pass and a second record with the same content would be written.
        content = capture_state.content_key(record.description, record.body)
        held = next((f"{e.record.track}/{e.record.name}" for e in records.scan(ctx.repo)
                     if capture_state.content_key(e.record.description, e.record.body) == content), None)
        if held:
            print(f"{held} already holds this content; nothing to accept")
            return EXIT_OK
        if record.key in view.locations:
            raise MemsyncError(EXIT_INVALID, f"{record.relpath} exists with other content; accept it as another name "
                                             "with --name")
        if not args.yes:
            print(f"would write {record.relpath}:")
            print(records.serialize(record), end="")
            print(f"project: {cand.project}; the record is global: a manual record is not limited to this project")
            print("your words (not stored):")
            print("\n".join("  " + line for line in cand.quote.split("\n")))
            if _repeats(cand.quote, record.description, record.body):
                print("the stored text repeats your words")
            print(f"to write it: {command()} evolve accept {cand.id} --yes" + (f" --name {name}" if args.name else ""))
            return EXIT_OK
        outcome = store.apply({path: None, ctx.repo / record.relpath: records.serialize(record).encode()},
                              rule=OWNER_ACCEPT, evidence=[cand.id], reindex=ctx.reindex)
    if not outcome.applied:
        print(f"skipped: uncommitted changes in {', '.join(outcome.skipped)}; publish or revert them first")
        return 1
    print(f"accepted {cand.id} as {record.key}; share it with `{command()} publish --yes`")
    return EXIT_OK


def cmd_digest(ctx: Context, args: argparse.Namespace) -> int:
    """Print the latest weekly digest, or with --dry-run build one now without writing anything."""
    if args.dry_run:
        store = ctx.store(dry_run=True)
        print(digest.terminal(build_digest(ctx, store, _retire(ctx, store, True), _previous(ctx.state))), end="")
        return EXIT_OK
    texts = sorted(_digests(ctx.state).glob("*.txt"))
    if not texts:
        print(f"no digest yet; the evolve host writes one each week, or run `{command()} digest --dry-run`")
        return EXIT_OK
    print(texts[-1].read_text(), end="")
    return EXIT_OK


def status_lines(repo: Path, state: Path, home: Path | None = None) -> list[str]:
    names = _host_name(repo)
    path = state / "host-id"
    me = path.read_text().strip() if path.exists() else None
    if not names:
        role = f"no evolve host yet (run `{command()} setup --evolve host` on one Mac)"
    else:
        host, name = next(iter(names.items()))
        role = f"this Mac is the evolve host ({name})" if host == me else f"scan only; the evolve host is {name} ({host})"
    lines = [f"evolve:      {role}"]
    _, coverage = usage.read_ledgers(repo)
    mine = coverage.get(me)
    lines.append(f"usage scan:  {'last ' + mine.scanned if mine else 'never on this Mac'}")
    last = _last_run(state)
    if last.exists():
        run = json.loads(last.read_text())
        if not run["ok"]:
            lines.append(f"evolve run:  FAIL at {run['time']}: {'; '.join(run['problems'])}")
    view = ontology.read_view(repo, ontology.local_for(state))
    for problem in ontology.check(view):
        lines.append(f"evolve check: FAIL {problem}")
    card_state = _card_state(state)
    if card_state.exists():
        card = json.loads(card_state.read_text())
        lines.append(f"evolve card: {'sent' if card['ok'] else 'WARN not sent'} for {card['week']}: {card['detail']}")
    pending = len(view.pending)
    if pending:
        lines.append(f"pending:     {pending} lesson(s), not active; review with `{command()} lesson list`")
    return lines + buttons.status_lines(state, Path.home() if home is None else home)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("evolve", help="auto-evolve: the usage scan, retirement and the weekly run")
    esub = p.add_subparsers(dest="evolve_command", required=True)
    q = esub.add_parser("scan", help="count retrievals and citations of each record from transcripts")
    q.add_argument("--dry-run", action="store_true", help="read every transcript, print the counts, write nothing")
    q = esub.add_parser("retire", help="archive records unused for 60 days (evolve host)")
    q.add_argument("--dry-run", action="store_true", help="list what would be archived and why, change nothing")
    q = esub.add_parser("run", help="one scheduled run; --weekly also retires and writes the digest")
    q.add_argument("--weekly", action="store_true")
    q.add_argument("--dry-run", action="store_true", help="run M1 and M2 on a fresh read, print counts only, write nothing")
    q.add_argument("--no-signals", action="store_true", help="skip M1 and M2 (no local model): reconcile, scan, retire, digest")
    q.add_argument("--since", default="14d", help="dry run: only sessions modified within this window (default 14d)")
    q.add_argument("--budget", type=float, default=900, help="stop starting model calls after this many seconds")
    esub.add_parser("candidates", help="list the rules you stated once (not active), newest first, with your words")
    q = esub.add_parser("accept", help="turn one rule stated once into a record; without --yes only show it (evolve host)")
    q.add_argument("id", help="the full 16-character candidate id, as `evolve candidates` prints it")
    q.add_argument("--name", help="the record name (default: from the description)")
    q.add_argument("--yes", action="store_true", help="write the record shown by the preview")
    esub.add_parser("listen", help="run the Lark listener for the card's retract and restore buttons (its LaunchAgent runs this)")
    q = esub.add_parser("set-host", help="record this Mac as the evolve host in the store (setup --evolve host runs it)")
    q.add_argument("--name", required=True, help="the Mac's name, shown in the digest and in refusals")
    q = esub.add_parser("forget-host", help="drop a Mac that is gone from the coverage rule (evolve host)")
    q.add_argument("host")
    q = sub.add_parser("digest", help="show the latest weekly evolve digest")
    q.add_argument("--dry-run", action="store_true", help="build this week's digest now, write nothing")
    q = sub.add_parser("retract", help="retract an evolve-managed or manual record to a restorable tombstone (evolve host)")
    q.add_argument("key")
    q = sub.add_parser("restore", help="restore an archived or retracted record (evolve host)")
    q.add_argument("key")
    from . import lesson

    lesson.add_parsers(sub)


def cmd_listen(ctx: Context, args: argparse.Namespace) -> int:
    """Run the Lark listener until its connection ends; its LaunchAgent runs this with the review venv's Python."""
    from ..review import layout as review_layout, read_json
    from . import listener

    try:
        import lark_oapi  # noqa: F401
    except ImportError:
        raise MemsyncError(EXIT_INVALID, "lark-oapi does not import here; the evolve listener runs from its LaunchAgent "
                                         f"with the review venv's Python ({command()} setup --evolve host --lark)") from None
    config = read_json(review_layout(ctx.state).root / "config.json")
    listener.serve(ctx, config if isinstance(config, dict) else {})
    return EXIT_OK


HANDLERS = {"scan": cmd_scan, "retire": cmd_retire, "run": cmd_run, "forget-host": cmd_forget_host, "set-host": cmd_set_host,
            "listen": cmd_listen, "candidates": cmd_candidates, "accept": cmd_accept}


def dispatch(ctx: Context, args: argparse.Namespace) -> int:
    try:
        if args.command == "evolve":
            return HANDLERS[args.evolve_command](ctx, args)
        if args.command == "lesson":
            from . import lesson

            return lesson.HANDLERS[args.lesson_command](ctx, args)
        return {"digest": cmd_digest, "retract": cmd_retract, "restore": cmd_restore}[args.command](ctx, args)
    except PermissionError as error:
        raise MemsyncError(EXIT_INVALID, f"cannot access {error.filename or 'a file'} ({error.strerror}); "
                                         "fix its permissions, then rerun") from None

