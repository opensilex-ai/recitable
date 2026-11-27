"""The daily review run: judge, pick the card, own it, send it, retire the previous card.

Steps are resumable: a digest is written before `open.json` points at it and sent only after, so a crash between the two
leaves a digest nobody owns (rebuilt the next day) and never two live cards. The capture step and the channel are seams;
tests fake both (plan: Processes, The card).
"""

from __future__ import annotations

import os
import random
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .. import EXIT_INVALID, MemsyncError, command, records
from ..capture import state as capture_state
from . import Layout, read_json
from . import state
from .channel import CardItem, CardView, Channel, ChannelError, SentWithoutRef, merged_view
from .judge import CodexJudge, Judge, judge_run, read_verdict, terminal

CARD_ITEMS = 8
DESCRIPTION_MAX = 200
BODY_MAX = 600
AUDIT_LABELS = ("task-specific", "vague", "other")
AUDIT_DAYS = 7
SEND_SECONDS = 50 * 60
CLAIM_SECONDS = 10 * 60
CLAIM_INTERVAL = 10.0
DAY = 86400


def channel_for(name: str, *, operator: str | None = None, config: dict | None = None) -> Channel:
    """The channel named in config.json. The Lark channel built here has no presses: the listener applies those."""
    if name == "terminal":
        from .terminal import TerminalChannel

        return TerminalChannel(operator=operator or "terminal")
    if name == "lark":
        from .lark import channel_from_config

        return channel_from_config(config or {})
    raise MemsyncError(EXIT_INVALID, f"unknown review channel {name!r}")


def _capture(lay: Layout) -> capture_state.Layout:
    return capture_state.Layout(root=lay.capture)


def _captured(lay: Layout, candidate: capture_state.Candidate, now: float) -> float:
    data = read_json(lay.seen_file(candidate.id))
    if isinstance(data, dict) and isinstance(data.get("captured_at"), (int, float)):
        return float(data["captured_at"])
    try:
        return lay.capture.joinpath("candidates", f"{candidate.id}.json").stat().st_mtime
    except OSError:
        return now


def pending_kept(lay: Layout) -> list[capture_state.Candidate]:
    """Candidates the judge kept that no decision or intent has settled yet."""
    return [candidate for candidate in capture_state.pending(_capture(lay))
            if getattr(read_verdict(lay, candidate.key), "keep", False)]


def backlog(lay: Layout) -> int:
    return sum(1 for candidate in capture_state.pending(_capture(lay))
               if not terminal(read_verdict(lay, candidate.key)))


def dropped_count(lay: Layout) -> int:
    if not lay.verdicts.is_dir():
        return 0
    judged = (read_verdict(lay, path.stem) for path in lay.verdicts.glob("*.json"))
    return sum(1 for record in judged if hasattr(record, "keep") and not record.keep)


def _text_ok(candidate: capture_state.Candidate) -> bool:
    return len(candidate.description) <= DESCRIPTION_MAX and len(candidate.body) <= BODY_MAX


def _record_name_ok(repo_path: Path, candidate: capture_state.Candidate, names: set[str]) -> bool:
    if candidate.name in names:
        return False
    try:
        record = records.validate_fields("memory", candidate.name, candidate.description, candidate.source,
                                         candidate.body, candidate.id)
    except MemsyncError:
        return False
    if (repo_path / record.relpath).exists():
        return False
    names.add(candidate.name)
    return True


def _card_item(candidate: capture_state.Candidate, verdict, state_text: str = "", detail: str = "",
               label: str | None = None) -> CardItem:
    return CardItem(cid=candidate.id, description=candidate.description, body=candidate.body,
                    reason=getattr(verdict, "reason", ""), label=label, state=state_text, detail=detail)


def audit_candidates(lay: Layout, now: float) -> list[Any]:
    """Judge drops the audit may show: safe, task-specific/vague/other, last 7 days, still undecided."""
    found = []
    if not lay.verdicts.is_dir():
        return found
    capture_lay = _capture(lay)
    for path in sorted(lay.verdicts.glob("*.json")):
        record = read_verdict(lay, path.stem)
        if record is None or getattr(record, "keep", True):
            continue
        if getattr(record, "safety", None) != "safe":
            continue
        if getattr(record, "label", None) not in AUDIT_LABELS:
            continue
        if now - getattr(record, "at", 0.0) > AUDIT_DAYS * DAY:
            continue
        if capture_state.read_decision(capture_lay, record.cid) is not None:
            continue
        if capture_state.read_intent(capture_lay, record.cid) is not None:
            continue
        found.append(record)
    return found


def card_view(host: str, date: str, items: tuple[CardItem, ...], audit: CardItem | None, *, kept: int, dropped: int,
              pending: int, pending_kept_count: int, omitted: int = 0, beyond_cap: int = 0, skipped: int = 0,
              state_text: str = "new", footer: str = "") -> CardView:
    return CardView(host=host, date=date, kept=kept, dropped=dropped, backlog=pending,
                    pending_kept=pending_kept_count, items=items, audit=audit, omitted=omitted,
                    beyond_cap=beyond_cap, skipped=skipped, state=state_text, footer=footer or CardView.footer)


def build(lay: Layout, channel: Channel, *, repo_path: Path, host: str, now: float,
          rng: random.Random) -> tuple[CardView, state.Digest] | None:
    """Choose and own one card, or None when there is nothing to show. The caller holds review.lock."""
    kept = pending_kept(lay)
    seen_ever = state.shown_ever(lay)
    kept.sort(key=lambda candidate: (candidate.id in seen_ever, _captured(lay, candidate, now), candidate.id))
    names: set[str] = set()
    items: list[CardItem] = []
    eligible = 0
    for candidate in kept:
        if not _text_ok(candidate) or not _record_name_ok(repo_path, candidate, names):
            continue
        eligible += 1
        if len(items) >= CARD_ITEMS:
            continue
        items.append(_card_item(candidate, read_verdict(lay, candidate.key)))
    audit = None
    chosen = {item.cid for item in items}
    audit_pool = [record for record in audit_candidates(lay, now) if record.cid not in chosen]
    rng.shuffle(audit_pool)
    for record in audit_pool:
        candidate = capture_state.read_candidate(_capture(lay), record.cid)
        if candidate is None or not _text_ok(candidate) or not _record_name_ok(repo_path, candidate, names):
            continue
        audit = _card_item(candidate, record, label=record.label)
        break
    if not items and audit is None:
        return None
    date = time.strftime("%Y-%m-%d", time.localtime(now))
    view = card_view(host, date, tuple(items), audit, kept=len(kept), dropped=dropped_count(lay),
                     pending=backlog(lay), pending_kept_count=len(kept), beyond_cap=eligible - len(items),
                     skipped=len(kept) - eligible)
    fitted = channel.fit(view)
    digest = state.new_digest(date, tuple(item.cid for item in fitted.items),
                              fitted.audit.cid if fitted.audit is not None else None)
    state.write_digest(lay, digest)
    index = {cid: digest.id for cid in digest.shown}
    if digest.audit_cid:
        index[digest.audit_cid] = digest.id
    state.write_open(lay, index)
    return fitted, digest


def send(lay: Layout, channel: Channel, digest: state.Digest, view: CardView, *, now: float,
         seconds: float = SEND_SECONDS, clock=time.monotonic, sleep=time.sleep) -> str | None:
    """Send with the digest's uuid and retry inside `seconds`; the same uuid means at most one card."""
    deadline = clock() + seconds
    delay = 1.0
    while True:
        if not state.open_cids(lay, digest):
            return None
        try:
            ref = channel.send(digest, view)
        except SentWithoutRef:
            return ""
        except ChannelError:
            ref = None
        if ref is not None:
            if ref:
                with state.locked(lay):
                    stored = state.read_digest(lay, digest.id) or digest
                    state.write_digest(lay, state.with_ref(stored, ref, now))
            return ref
        if clock() >= deadline:
            return None
        sleep(min(delay, max(0.0, deadline - clock())))
        delay = min(delay * 2, 30.0)


def patch_previous(lay: Layout, channel: Channel, current: state.Digest, *, host: str) -> list[str]:
    """Retire every card older than the live one that was shown and not yet patched; a newer digest is never touched."""
    ordered = state.digests(lay)
    ids = [digest.id for digest in ordered]
    earlier = ordered[:ids.index(current.id)] if current.id in ids else [
        digest for digest in ordered if (digest.date, digest.id) < (current.date, current.id)]
    patched = []
    for digest in earlier:
        if not digest.ref:
            continue
        with state.card_locked(lay):
            stored = state.read_digest(lay, digest.id) or digest
            if stored.merged_at is not None:
                continue
            try:
                channel.update(digest.ref, merged_view(host, digest.date, into=current.date))
            except ChannelError:
                continue
            with state.locked(lay):
                stored = state.read_digest(lay, digest.id) or digest
                state.write_digest(lay, state.mark_merged(stored, time.time()))
        patched.append(digest.id)
    return patched


def notice(channel: Channel, text: str) -> None:
    try:
        channel.notice(text)
    except ChannelError:
        pass


def _rebuild_once(lay: Layout, rebuild: Callable[[], None], now: float) -> str:
    """One index rebuild per day, even after a quiet or failed run; a failure is recorded by class and retried."""
    try:
        covered = state.settled_rebuild_pending(lay)
        rebuild()
    except Exception as error:
        state.mark_rebuild_failed(lay, type(error).__name__, now)
        return "failed"
    state.clear_rebuild_failed(lay)
    state.clear_rebuild_pending(lay, covered)
    return "ok"


def run(lay: Layout, channel: Channel, *, repo_path: Path, host: str = "Mac", capture: Callable[[], Any] | None = None,
        judge: Judge | None = None, budget: int = 200, now: float | None = None, rng: random.Random | None = None,
        send_seconds: float = SEND_SECONDS, claim_seconds: float = CLAIM_SECONDS,
        claim_interval: float = CLAIM_INTERVAL, sleep=time.sleep, clock=time.monotonic,
        rebuild: Callable[[], None] | None = None) -> dict:
    stamp = time.time() if now is None else now
    with state.locked_daily(lay):
        try:
            counts = _run(lay, channel, repo_path=repo_path, host=host, capture=capture, judge=judge, budget=budget,
                          now=stamp, rng=rng, send_seconds=send_seconds, claim_seconds=claim_seconds,
                          claim_interval=claim_interval, sleep=sleep, clock=clock)
        except BaseException:
            if rebuild is not None:
                _rebuild_once(lay, rebuild, stamp)
            raise
        if rebuild is not None:
            counts["rebuild"] = _rebuild_once(lay, rebuild, stamp)
        return counts


def _run(lay: Layout, channel: Channel, *, repo_path: Path, host: str, capture: Callable[[], Any] | None,
         judge: Judge | None, budget: int, now: float, rng: random.Random | None,
         send_seconds: float, claim_seconds: float, claim_interval: float, sleep, clock) -> dict:
    rng = rng or random.Random()
    counts: dict[str, Any] = {"captured": capture is not None, "judged": 0, "kept": 0, "shown": 0, "sent": False,
                              "digest": None, "patched": [], "skipped": None, "noticed": 0, "judge_failed": False}
    state.prune(lay, now)
    if capture is not None:
        capture()
    if judge is None:
        judge = CodexJudge(lay)
    try:
        report = judge_run(lay, judge, budget=budget, now=now)
    except MemsyncError:
        raise
    except Exception as error:
        counts["judge_failed"] = True
        notice(channel, f"silex-memory：今天判定失败（{type(error).__name__}），候选留待明天")
        counts["noticed"] += 1
        report = {}
    counts["judged"] = int(report.get("judged", 0))
    counts["kept"] = int(report.get("kept", 0))
    if report.get("judge_failed"):
        counts["judge_failed"] = True
        notice(channel, "silex-memory：今天判定失败，候选留待明天")
        counts["noticed"] += 1
    state.clear_stale_claims(lay)
    if not state.wait_for_claims(lay, seconds=claim_seconds, interval=claim_interval, sleep=sleep, clock=clock):
        counts["skipped"] = "claims"
        notice(channel, "silex-memory：有一张卡片正在处理中，今天的卡片没有生成")
        counts["noticed"] += 1
        return counts
    built = None
    with state.locked(lay):
        if state.claims(lay):
            counts["skipped"] = "claims"
        else:
            built = build(lay, channel, repo_path=repo_path, host=host, now=now, rng=rng)
    if built is None:
        if counts["skipped"] is None:
            activity = sum(int(report.get(name, 0)) for name in ("judged", "expired", "no_evidence", "secret_local"))
            if int(report.get("pending", 0)) > 0 and activity > 0:
                counts["skipped"] = "empty"
                notice(channel, f"silex-memory：今天没有卡片（保留 {counts['kept']}，丢弃 {dropped_count(lay)}，"
                                f"待判 {backlog(lay)}）")
                counts["noticed"] += 1
            else:
                counts["skipped"] = "quiet"
        return counts
    view, digest = built
    counts["shown"] = len(view.items) + (1 if view.audit is not None else 0)
    counts["digest"] = digest.id
    ref = send(lay, channel, digest, view, now=now, seconds=send_seconds, clock=clock, sleep=sleep)
    counts["sent"] = ref is not None
    if ref is None:
        notice(channel, "silex-memory：今天的卡片发送失败，明天重发")
        counts["noticed"] += 1
    current = state.read_digest(lay, digest.id) or digest
    counts["patched"] = patch_previous(lay, channel, current, host=host)
    return counts


def _decided(lay: Layout, cid: str) -> tuple[str, str]:
    """A row's state from an earlier press or the terminal, so a later press does not bring back its buttons."""
    decision = capture_state.read_decision(_capture(lay), cid)
    if decision is None:
        return "", ""
    return ("accepted" if decision.decision == "accepted" else "rejected"), ""


def post_press_view(lay: Layout, digest: state.Digest, states: dict[str, tuple[str, str]], *, host: str,
                    footer: str = "") -> CardView:
    """The card after a press: accepted rows say written, dropped rows are struck, needs-the-terminal says why."""
    items = []
    for cid in digest.shown:
        candidate = capture_state.read_candidate(_capture(lay), cid)
        if candidate is None:
            continue
        text, detail = states.get(cid) or _decided(lay, cid)
        items.append(_card_item(candidate, read_verdict(lay, candidate.key), text, detail))
    audit = None
    if digest.audit_cid:
        candidate = capture_state.read_candidate(_capture(lay), digest.audit_cid)
        if candidate is not None:
            text, detail = states.get(digest.audit_cid) or _decided(lay, digest.audit_cid)
            audit = _card_item(candidate, read_verdict(lay, candidate.key), text, detail)
    return CardView(host=host, date=digest.date, items=tuple(items), audit=audit, state="pressed",
                    footer=footer or CardView.footer, pending_kept=len(pending_kept(lay)))


AGENT_LABELS = (("daily", "ai.opensilex.silex-memory.review-daily"),
                ("listener", "ai.opensilex.silex-memory.review-listener"))


def agent_loaded(label: str, command: str | None = None) -> bool:
    command = command or "/bin/launchctl"
    try:
        proc = subprocess.run([command, "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True,
                              timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def status_lines(lay: Layout, *, agents: Callable[[str], bool] | None = None,
                 secret_reader: Callable[[str], str] | None = None) -> list[str]:
    config = read_json(lay.root / "config.json")
    config = config if isinstance(config, dict) else {}
    live = state.live_digest(lay)
    open_now = state.read_open(lay)
    kept = pending_kept(lay)
    failures = 0
    last_failure = None
    if lay.verdicts.is_dir():
        for path in lay.verdicts.glob("*.json"):
            record = read_verdict(lay, path.stem)
            if record is not None and getattr(record, "failures", None):
                failures += 1
                last_failure = max(last_failure or 0.0, record.at)
    digest = f"{live.id} ({live.date})" if live else "none"
    last = f" (last {time.strftime('%Y-%m-%d %H:%M', time.localtime(last_failure))})" if last_failure else ""
    loaded = agents or agent_loaded
    agent_state = ", ".join(f"{name} {'loaded' if loaded(label) else 'missing'}" for name, label in AGENT_LABELS)
    lines = [
        f"review:      config {'yes' if config else 'missing'}, paired {'yes' if config.get('open_id') else 'no'},"
        f" channel {config.get('channel', 'terminal')}",
        f"review:      agents {agent_state}",
        f"review:      digest {digest}, shown {len(live.shown) if live else 0}, open {len(open_now)}",
        f"review:      backlog {backlog(lay)} unjudged, {len(kept)} kept pending",
        f"review:      judge {config.get('judge') or 'unknown'}, failures {failures}{last}",
    ]
    if config.get("channel") == "lark" and config.get("app_id"):
        from .secret import app_secret

        reader = secret_reader or app_secret
        try:
            reader(str(config["app_id"]))
            lines.append("review:      secret readable")
        except MemsyncError:
            lines.append("review:      secret unreadable")
    failed = state.read_rebuild_failed(lay)
    if failed:
        at = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(failed.get("at") or 0)))
        lines.append(f"review:      rebuild failed at {at} ({failed.get('error')}); the next run retries")
    pending = state.rebuild_pending(lay)
    if pending:
        lines.append(f"review:      rebuild pending for {len(pending)} press(es); the next press or daily run rebuilds")
    unknown = read_json(lay.root / "unknown-digest.json")
    if isinstance(unknown, dict):
        lines.append(f"review:      WARN {unknown.get('count', 1)} press(es) for cards this Mac never sent (last "
                     f"{unknown.get('digest_id')}); is review installed on a second Mac?")
    poison = read_json(lay.root / "listener-poison.json")
    if isinstance(poison, dict):
        at = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(poison.get("at") or 0)))
        lines.append(f"review:      FAIL press {poison.get('event_id')} gave up after {poison.get('attempts')} attempts "
                     f"({poison.get('error')}, {at}); finish that card with {command()} inbox")
    return lines
