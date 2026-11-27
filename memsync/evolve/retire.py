"""Host-gated retirement, retraction and restoration transitions."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from memsync import EXIT_INVALID, MemsyncError, ontology, records
from memsync.evolve import policy, usage


@dataclass(frozen=True)
class Archived:
    key: str
    last: str
    clock_start: str


@dataclass(frozen=True)
class RetireResult:
    ran: bool
    archived: tuple[Archived, ...]
    skipped: tuple[str, ...]
    stale: tuple[str, ...]
    records_active: int
    all_retrieved: bool


def _error(message: str) -> MemsyncError:
    return MemsyncError(EXIT_INVALID, message)


def _actions(repo: Path, local: ontology.Local | None = None) -> list[dict]:
    """Read complete action lines in deterministic file and line order: every host's published log, then this
    Mac's local log (actions on pending lessons) when `local` is given."""
    result: list[dict] = []
    for path, raw in ontology.read_action_logs(repo, local):
        end = raw.rfind(b"\n") + 1
        for number, line in enumerate(raw[:end].splitlines(), 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except (ValueError, UnicodeDecodeError) as error:
                raise _error(f"{path}:{number}: invalid action JSON: {error}") from None
            if not isinstance(value, dict):
                raise _error(f"{path}:{number}: action must be a JSON object")
            result.append(value)
    return result


def _latest_action(actions: Iterable[dict], key: str, target: str) -> dict | None:
    matches = [
        action for action in actions
        if action.get("key") == key and action.get("to") == target
    ]
    if not matches:
        return None
    return max(
        enumerate(matches),
        key=lambda item: (str(item[1].get("time", "")), item[0]),
    )[1]


def dropped_hosts(repo: Path) -> set[str]:
    return {
        action["dropped"]
        for action in _actions(repo)
        if action.get("rule") == "forget-host"
        and isinstance(action.get("dropped"), str)
    }


def forget_host(
    store: ontology.Store,
    host_id: str,
    reindex: Callable[[], None],
) -> ontology.Outcome:
    ontology.require_host(store.repo, store.state)
    designated = json.loads((store.repo / ontology.HOST_FILE).read_bytes())["host"]
    if host_id == designated:
        raise _error(f"cannot forget the evolve host itself ({host_id})")
    if not ontology.HOST_ID_RE.fullmatch(host_id):
        raise _error(f"invalid host id: {host_id!r}")
    log = store.repo / ontology.actions_path(store.host)
    old = log.read_bytes() if log.exists() else b""
    separator = b"\n" if old and not old.endswith(b"\n") else b""
    line = {
        "time": store.today,
        "host": store.host,
        "rule": "forget-host",
        "dropped": host_id,
    }
    return store.apply(
        {log: old + separator + json.dumps(line, sort_keys=True).encode() + b"\n"},
        rule="forget-host",
        reindex=reindex,
    )


def retract(
    store: ontology.Store,
    key: str,
    reindex: Callable[[], None],
    candidates: Mapping[Path, set[str]] | None = None,
    rule: str = "user-retract",
    marker: str | None = None,
) -> ontology.Outcome:
    ontology.require_host(store.repo, store.state)
    records.parse_key(key)
    if candidates is None:
        # I5 for every caller (the terminal and the Lark button): candidates sharing a ref go with the record.
        from .promote import load_candidates
        candidates = {path: {cand.ref} for path, cand in load_candidates(store).items()}
    view = store.view()
    source = ontology.state_of(view, key)
    if source not in ("active", "pending", "archived"):
        raise _error(f"cannot retract {key}: it is {source} (not a retractable record)")

    if source == "pending":
        pending = view.pending[key]
        unit = pending.unit
        text = pending.record
        source_path = store.local.pending(key)
    else:
        unit = view.units.get(key)
        rel = (
            ontology.archive_path(key)
            if source == "archived"
            else ontology.record_path(key)
        )
        text = view.files[rel].decode("utf-8")
        source_path = store.repo / rel

    stone = ontology.Tombstone(key, text, unit)
    stone_path = (
        store.local.tombstone(stone)
        if source == "pending"
        else store.repo / ontology.tombstone_path(stone)
    )
    writes: dict[Path, bytes | None] = {
        source_path: None,
        stone_path: stone.dump(),
    }
    from .promote import evidence_path
    if evidence_path(store, key).exists():
        # The user said this rule is wrong: its quotes or command leave this Mac's evolve state with it.
        writes[evidence_path(store, key)] = None
    if key in view.units:
        writes[store.repo / ontology.unit_path(key)] = None

    refs = {entry.ref for entry in unit.evidence if entry.ref} if unit else set()
    for pending_key, pending in view.pending.items():
        pending_refs = {entry.ref for entry in pending.unit.evidence if entry.ref}
        if pending_refs & refs:
            writes[store.local.pending(pending_key)] = None

    dropped_refs: set[str] = set()
    surviving_refs: set[str] = set()
    for path, candidate_refs in candidates.items():
        if not candidate_refs & refs:
            surviving_refs.update(candidate_refs)
            continue
        if not path.is_relative_to(store.local.root):
            raise _error(f"candidate deletion must be local: {path}")
        dropped_refs.update(candidate_refs)
        if path.exists():
            writes[path] = None

    transition_store = replace(
        store,
        candidate_refs=frozenset((store.candidate_refs - dropped_refs) | surviving_refs),
    )
    return transition_store.apply(
        writes,
        rule=rule,
        evidence=[stone.name[:16], *([marker] if marker else [])],
        reindex=reindex,
    )


def _choose_stone(
    store: ontology.Store,
    view: ontology.View,
    key: str,
) -> tuple[Path, ontology.Tombstone]:
    candidates: list[tuple[Path, ontology.Tombstone]] = []
    for rel, raw in sorted(view.files.items()):
        if rel.startswith(ontology.TOMBSTONES + "/") and rel.endswith(".json"):
            stone = ontology.parse_tombstone(raw, rel)
            if stone.key == key:
                candidates.append((store.repo / rel, stone))
    for stone in view.local_tombstones:
        if stone.key == key:
            candidates.append((store.local.tombstone(stone), stone))

    action = _latest_action(_actions(store.repo, store.local), key, "retracted")
    evidence = action.get("evidence", []) if action else []
    matched = [
        candidate for candidate in candidates
        if candidate[1].name[:16] in evidence
    ]
    if len(matched) == 1:
        return matched[0]
    names = ", ".join(str(path) for path, _ in candidates) or "(none)"
    raise _error(
        f"cannot restore {key}: latest retract action does not uniquely identify "
        f"a tombstone; candidates: {names}"
    )


def restore(
    store: ontology.Store,
    key: str,
    reindex: Callable[[], None],
    rule: str = "user-restore",
    marker: str | None = None,
) -> ontology.Outcome:
    ontology.require_host(store.repo, store.state)
    records.parse_key(key)
    view = store.view()
    source = ontology.state_of(view, key)
    writes: dict[Path, bytes | None]
    if source == "archived":
        rel = ontology.archive_path(key)
        writes = {
            store.repo / rel: None,
            store.repo / ontology.record_path(key): view.files[rel],
        }
        unit = view.units.get(key)
        if unit:
            writes[store.repo / ontology.unit_path(key)] = ontology.dump_unit(
                replace(unit, status="active", since=store.today)
            )
    elif source == "retracted":
        path, stone = _choose_stone(store, view, key)
        writes = {path: None}
        if stone.unit is not None and stone.unit.status == "pending":
            writes[store.local.pending(key)] = ontology.Pending(
                stone.unit, stone.record
            ).dump()
        else:
            writes[store.repo / ontology.record_path(key)] = stone.record.encode("utf-8")
            if stone.unit is not None:
                writes[store.repo / ontology.unit_path(key)] = ontology.dump_unit(
                    replace(stone.unit, status="active", since=store.today)
                )
    else:
        raise _error(f"cannot restore {key}: it is {source}")
    return store.apply(writes, rule=rule, evidence=[marker] if marker else (), reindex=reindex)


def _manual_since(store: ontology.Store, key: str) -> str | None:
    """The newest commit that added the record file. A restore re-adds it, so it also resets the clock."""
    rel = ontology.record_path(key)
    proc = subprocess.run(
        [
            "git", "-C", str(store.repo), "log", "--diff-filter=A",
            "--format=%as", "--", rel,
        ],
        capture_output=True,
        check=True,
    )
    dates = proc.stdout.decode().splitlines()
    if not dates:
        return None
    return dates[0]


def _date(value: str | dt.date) -> dt.date:
    return dt.date.fromisoformat(value) if isinstance(value, str) else value


def never_cited(
    uses: Iterable[usage.Use],
    today: str | dt.date,
) -> list[tuple[str, int]]:
    date = _date(today)
    start = (date - dt.timedelta(days=policy.UNUSED_DAYS)).isoformat()
    end = date.isoformat()
    counts = usage.summarize(
        (use for use in uses if start <= use.date <= end)
    )
    return [
        (key, count.retrieved)
        for key, count in sorted(counts.items())
        if count.retrieved >= policy.NEVER_CITED_MIN and count.cited == 0
    ]


def retire(
    store: ontology.Store,
    uses: Iterable[usage.Use],
    coverage: dict[str, usage.Coverage],
    today: str | dt.date,
    reindex: Callable[[], None],
    dry_run: bool = False,
) -> RetireResult:
    if not dry_run:
        ontology.require_host(store.repo, store.state)
    date = _date(today)
    day = date.isoformat()
    view = store.view()
    active = sorted(
        key for key, locations in view.locations.items()
        if locations in (["memory"], ["skill"])
    )
    events = tuple(uses)
    window_start = (date - dt.timedelta(days=policy.UNUSED_DAYS)).isoformat()
    retrieved_in_window = {
        use.key for use in events
        if use.kind == "retrieved" and window_start <= use.date <= day
    }
    all_retrieved = all(key in retrieved_in_window for key in active)

    observed = dict(coverage)
    for ledger in store.repo.glob("evolve/*/usage.jsonl"):
        host = ledger.parent.name
        if ontology.HOST_ID_RE.fullmatch(host) and host not in observed:
            observed[host] = usage.Coverage(host, None, "0001-01-01")
    state = usage.coverage_state(
        observed, day, dropped_hosts(store.repo), policy.STALE_DAYS
    )
    if not state.current:
        return RetireResult(
            False, (), (), state.stale, len(active), all_retrieved
        )
    if state.start is None:
        return RetireResult(True, (), (), (), len(active), all_retrieved)

    latest: dict[str, str] = {}
    for use in events:
        if use.kind == "retrieved" and use.date <= day:
            latest[use.key] = max(latest.get(use.key, use.date), use.date)

    archived: list[Archived] = []
    skipped: list[str] = []
    transition_store = replace(store, today=day)
    for key in active:
        unit = view.units.get(key)
        since = unit.since if unit else _manual_since(store, key)
        if since is None:
            continue
        clock_start = max(since, state.start)
        last = max(clock_start, latest.get(key, clock_start))
        if (date - dt.date.fromisoformat(last)).days < policy.UNUSED_DAYS:
            continue
        note = Archived(key, last, clock_start)
        if dry_run:
            archived.append(note)
            continue
        rel = ontology.record_path(key)
        writes: dict[Path, bytes | None] = {
            store.repo / rel: None,
            store.repo / ontology.archive_path(key): view.files[rel],
        }
        if unit:
            writes[store.repo / ontology.unit_path(key)] = ontology.dump_unit(
                replace(unit, status="archived")
            )
        outcome = transition_store.apply(
            writes, rule="unused-60d", reindex=reindex
        )
        if outcome.applied:
            archived.append(note)
        else:
            skipped.append(key)
    return RetireResult(
        True, tuple(archived), tuple(skipped), (), len(active), all_retrieved
    )
