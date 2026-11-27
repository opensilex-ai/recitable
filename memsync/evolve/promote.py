"""M1 and M2 promotion: local candidates, matching, and the transitions that promote, merge, restore or drop.

Candidates hold quotes or commands and never leave this Mac (`~/.memu/silex/evolve/candidates/`, 0600). A match is an
embedding prefilter (code) followed by one "same rule?" question (local model), recorded as `model-match` evidence.
Promotion needs two independent sessions with distinct refs (I2). Every store change goes through `Store.apply`.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import subprocess
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

from .. import ontology, records
from . import policy, signals

Ask = Callable[[object, list], tuple]          # (task, turns) -> validated items; () when the model gave none
Embed = Callable[[str], list[float]]

CANDIDATE_KEYS = ("id", "kind", "form", "description", "body", "session", "ref", "date", "project", "method",
                  "quote", "command", "paths", "created")


@dataclass(frozen=True)
class Candidate:
    id: str
    kind: str                    # "m1" (a user rule) or "m2" (a lesson)
    form: str
    description: str
    body: str
    session: str                 # "<host-kind>:<session8>"
    ref: str                     # quote: the turn ref; exit-code: the failing call id
    date: str
    project: str
    method: str                  # "quote" or "exit-code"
    quote: str = ""              # local only
    command: str = ""            # local only
    paths: tuple[str, ...] = ()  # local only
    created: str = ""

    @property
    def text(self) -> str:
        return f"{self.description}\n{self.body}"

    def dump(self) -> bytes:
        data = asdict(self)
        data["paths"] = list(self.paths)
        return (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode()


def candidate_id(kind: str, session: str, ref: str, description: str) -> str:
    return hashlib.sha256(f"{kind}\0{session}\0{ref}\0{description}".encode()).hexdigest()[:16]


def candidates_dir(store: ontology.Store) -> Path:
    return store.local.root / "candidates"


def evidence_path(store: ontology.Store, key: str) -> Path:
    return store.local.evidence(key)


def read_evidence(store: ontology.Store, key: str) -> dict:
    path = evidence_path(store, key)
    return json.loads(path.read_text()) if path.exists() else {"quotes": [], "command": "", "paths": []}


def _with_evidence(store: ontology.Store, key: str, *cands: Candidate) -> bytes:
    data = read_evidence(store, key)
    for c in cands:
        if c.quote and c.quote not in data["quotes"]:
            data["quotes"].append(c.quote)
        if c.command and not data["command"]:
            data["command"] = c.command
        data["paths"] += [p for p in c.paths if p not in data["paths"]]
    return (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode()


def load_candidates(store: ontology.Store) -> dict[Path, Candidate]:
    found = {}
    base = candidates_dir(store)
    if base.is_dir():
        for path in sorted(base.glob("*.json")):
            data = json.loads(path.read_text())
            data["paths"] = tuple(data.get("paths", ()))
            found[path] = Candidate(**{k: data[k] for k in CANDIDATE_KEYS if k in data})
    return found


def project_slug(cwd: str | None) -> str:
    """The Git top-level name of a session's working directory, else its last component, as a slug."""
    if not cwd:
        return "unknown"
    top = cwd
    if Path(cwd).is_dir():
        try:
            proc = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                                  timeout=10)
        except subprocess.TimeoutExpired:
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            top = proc.stdout.strip()
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", Path(top).name)[:64].strip("-")
    return slug or "unknown"


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def slug(description: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", description.lower()).strip("-")[:56].strip("-") or "rule"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


@dataclass(frozen=True)
class Target:
    """Something a candidate can match: an active or archived record, a pending lesson, a tombstone, a candidate."""

    kind: str                    # "active", "archived", "pending", "tombstone", "candidate"
    key: str                     # record key, or the candidate id
    text: str
    form: str | None
    path: Path | None = None     # the candidate file, for kind "candidate"
    candidate: Candidate | None = None


@dataclass
class Report:
    new: int = 0
    stored: int = 0
    promoted: list[str] = field(default_factory=list)
    pended: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    dropped_retracted: int = 0
    expired: int = 0
    skipped: list[str] = field(default_factory=list)
    copies: int = 0
    already_recorded: int = 0
    duplicates: int = 0


def _record_parts(key: str, text: str) -> tuple[str, str]:
    track, name = records.parse_key(key)
    record = records.parse(track, name, text, key)
    return record.description, record.body


def targets(store: ontology.Store, view: ontology.View, pending_candidates: dict[Path, Candidate]) -> list[Target]:
    found: list[Target] = []
    for key, where in sorted(view.locations.items()):
        unit = view.units.get(key)
        if where in (["memory"], ["skill"]):
            found.append(Target("active", key, "\n".join(_record_parts(key, view.files[ontology.record_path(key)].decode())),
                                unit.form if unit else None))
        elif where == [ontology.ARCHIVE]:
            found.append(Target("archived", key, "\n".join(_record_parts(key, view.files[ontology.archive_path(key)].decode())),
                                unit.form if unit else None))
        elif where == ["pending"]:
            found.append(Target("pending", key, "\n".join(_record_parts(key, view.pending[key].record)), "lesson"))
    for key, stones in sorted(view.retracted.items()):
        if key not in view.locations:
            for stone in stones:
                found.append(Target("tombstone", key, "\n".join(_record_parts(key, stone.record)),
                                    stone.unit.form if stone.unit else None))
    for path, cand in pending_candidates.items():
        found.append(Target("candidate", cand.id, cand.text, cand.form, path, cand))
    return found


class Matcher:
    def __init__(self, ask: Ask, embed: Embed):
        self.ask, self.embed = ask, embed
        self.vectors: dict[str, list[float]] = {}

    def vector(self, text: str) -> list[float]:
        if text not in self.vectors:
            self.vectors[text] = self.embed(text)
        return self.vectors[text]

    def same(self, a: str, b: str) -> bool:
        if cosine(self.vector(a), self.vector(b)) < policy.SIMILARITY:
            return False
        split = lambda t: tuple((t.split("\n", 1) + [""])[:2])  # noqa: E731
        answer = self.ask(signals.SAME, signals.same_input(split(a), split(b)))
        return bool(answer) and answer[0] is True


def _evidence(c: Candidate, method: str | None = None) -> ontology.Evidence:
    return ontology.Evidence(c.session, c.ref, c.date, c.project, method or c.method)


def _taken(view: ontology.View) -> set[str]:
    keys = set(view.locations) | set(view.retracted)
    return {key.split("/", 1)[1] for key in keys}


def _source(c: Candidate) -> str:
    return f"evolve {c.kind}, {c.date}"


def expire(store: ontology.Store, existing: dict[Path, Candidate], stone_refs: set[str], report: Report,
           dry_run: bool) -> dict[Path, Candidate]:
    cutoff = (datetime.date.fromisoformat(store.today) - datetime.timedelta(days=policy.CANDIDATE_EXPIRY_DAYS)).isoformat()
    kept = {}
    for path, cand in existing.items():
        if cand.created < cutoff:
            report.expired += 1
        elif cand.ref in stone_refs:
            report.dropped_retracted += 1
        else:
            kept[path] = cand
            continue
        if not dry_run:
            path.unlink(missing_ok=True)
    return kept


def promote(store: ontology.Store, new: Iterable[Candidate], matcher: Matcher, reindex: Callable[[], None],
            dry_run: bool = False) -> Report:
    """Match each new candidate and act on it (plan M1 step 5, M2 step 5)."""
    report = Report()
    view = store.view()
    stone_refs = {e.ref for s in view.tombstones if s.unit for e in s.unit.evidence if e.ref}
    existing = expire(store, load_candidates(store), stone_refs, report, dry_run)
    base = candidates_dir(store)
    known_refs = {e.ref for u in [*view.units.values(), *(p.unit for p in view.pending.values())] for e in u.evidence if e.ref}
    for cand in new:
        if any(c.session == cand.session and c.ref == cand.ref and c.kind == cand.kind for c in existing.values()):
            report.duplicates += 1
            continue
        if cand.ref in known_refs or any(c.ref == cand.ref for c in existing.values()):
            # The same turn or call seen in another session is a copied history (resume, fork), not a second source.
            report.copies += 1
            continue
        report.new += 1
        if cand.ref in stone_refs:
            report.dropped_retracted += 1
            continue
        view = store.view()
        live = replace(store, candidate_refs=frozenset(c.ref for c in existing.values()))
        outcome_key = None
        for target in targets(store, view, existing):
            if target.kind == "candidate":
                other = target.candidate
                if (other.kind != cand.kind or other.session == cand.session or other.ref == cand.ref
                        or other.form != cand.form or not matcher.same(cand.text, other.text)):
                    continue
                outcome_key = _promote_pair(live, view, cand, other, target.path, report, reindex, dry_run)
                if outcome_key:
                    existing.pop(target.path, None)
                    known_refs.update((other.ref, cand.ref))
                break
            if target.kind in ("active", "archived", "pending") and target.form is not None and target.form != cand.form:
                continue  # I3: evidence never joins a unit of another form, so the model is not asked
            if target.kind in ("active", "archived", "pending", "tombstone") and matcher.same(cand.text, target.text):
                outcome_key = _act_on(live, view, cand, target, report, reindex, dry_run)
                if outcome_key:
                    known_refs.add(cand.ref)
                break
        if outcome_key is None:
            path = base / f"{cand.id}.json"
            report.stored += 1
            if not dry_run:
                ontology._write(path, cand.dump(), private=True)
            existing[path] = cand
    return report


def _promote_pair(store, view, cand, other, other_path, report, reindex, dry_run) -> str | None:
    first, second = sorted((cand, other), key=lambda c: (c.date, c.id))
    name = slug(first.description, _taken(view))
    if cand.kind == "m1":
        key = f"memory/{name}"
        unit = ontology.Unit(first.form, tuple(sorted({first.project, second.project})), None, "active",
                             (_evidence(first), _evidence(second), _evidence(first, "model-durable"),
                              _evidence(second, "model-match")), store.today)
        record = records.validate_fields("memory", name, first.description, _source(first), first.body, key)
        writes = {store.repo / ontology.record_path(key): records.serialize(record).encode(),
                  store.repo / ontology.unit_path(key): ontology.dump_unit(unit),
                  evidence_path(store, key): _with_evidence(store, key, first, second)}
        bucket, rule = report.promoted, "m1-recurrence"
    else:
        key = f"memory/{name}"
        unit = ontology.Unit("lesson", tuple(sorted({first.project, second.project})), first.description, "pending",
                             (_evidence(first), _evidence(second), _evidence(first, "model-lesson"),
                              _evidence(second, "model-match")), store.today)
        record = records.validate_fields("memory", name, first.description, _source(first), first.body, key)
        writes = {store.local.pending(key): ontology.Pending(unit, records.serialize(record)).dump(),
                  evidence_path(store, key): _with_evidence(store, key, first, second)}
        bucket, rule = report.pended, "m2-recurrence"
    if other_path is not None:
        writes[other_path] = None
    if dry_run:
        bucket.append(key)
        return key
    outcome = store.apply(writes, rule=rule, evidence=[first.ref, second.ref], reindex=reindex)
    if not outcome.applied:
        report.skipped += list(outcome.skipped)
        return None
    bucket.append(key)
    return key


def _act_on(store, view, cand, target, report, reindex, dry_run) -> str | None:
    if target.kind == "tombstone":
        report.dropped_retracted += 1
        return target.key
    unit = view.units.get(target.key) or (view.pending[target.key].unit if target.key in view.pending else None)
    if unit is None:
        # A record the user wrote by hand already states this rule: nothing to promote, and no unit to extend.
        report.already_recorded += 1
        return target.key
    if unit.form != cand.form:
        return None
    form = unit.form
    merged = ontology.merge_evidence(unit, form, [_evidence(cand), _evidence(cand, "model-match")])
    if merged == unit:
        return target.key
    if target.kind == "pending":
        writes = {store.local.pending(target.key): ontology.Pending(merged, view.pending[target.key].record).dump()}
        bucket, rule = report.merged, "m2-evidence"
    elif target.kind == "active":
        writes = {store.repo / ontology.unit_path(target.key): ontology.dump_unit(merged)}
        bucket, rule = report.merged, f"{cand.kind}-evidence"
    else:
        raw = view.files[ontology.archive_path(target.key)]
        writes = {store.repo / ontology.archive_path(target.key): None,
                  store.repo / ontology.record_path(target.key): raw,
                  store.repo / ontology.unit_path(target.key): ontology.dump_unit(replace(merged, status="active", since=store.today))}
        bucket, rule = report.restored, f"{cand.kind}-recurs"
    writes[evidence_path(store, target.key)] = _with_evidence(store, target.key, cand)
    if dry_run:
        bucket.append(target.key)
        return target.key
    outcome = store.apply(writes, rule=rule, evidence=[cand.ref], reindex=reindex)
    if not outcome.applied:
        report.skipped += list(outcome.skipped)
        return None
    bucket.append(target.key)
    return target.key


def mark_shown(store: ontology.Store, reindex: Callable[[], None]) -> list[str]:
    """The digest showed these pending lessons: set pending_since once, which starts their 7-day window."""
    shown = []
    for key, pending in sorted(store.view().pending.items()):
        if pending.unit.pending_since is None:
            unit = replace(pending.unit, pending_since=store.today)
            store.apply({store.local.pending(key): ontology.Pending(unit, pending.record).dump()},
                        rule="digest-shown", reindex=reindex)
            shown.append(key)
    return shown


def activate_due(store: ontology.Store, reindex: Callable[[], None]) -> tuple[list[str], list[str]]:
    """Pending lessons whose window passed become active, only when the user allowed it (policy.LESSONS_ACTIVATE, U3).

    A lesson keeps the name the digest printed; if a record took that name meanwhile, activation is refused and
    reported, never renamed."""
    if not policy.LESSONS_ACTIVATE:
        return [], []
    activated, refused = [], []
    today = datetime.date.fromisoformat(store.today)
    view = store.view()
    for key, pending in sorted(view.pending.items()):
        since = pending.unit.pending_since
        if since is None or (today - datetime.date.fromisoformat(since)).days < policy.LESSON_WINDOW_DAYS:
            continue
        if any(place != "pending" for place in view.locations.get(key, [])):
            refused.append(key)
            continue
        unit = replace(pending.unit, status="active", since=store.today)
        outcome = store.apply({store.local.pending(key): None,
                               store.repo / ontology.record_path(key): pending.record.encode(),
                               store.repo / ontology.unit_path(key): ontology.dump_unit(unit)},
                              rule="lesson-window", reindex=reindex)
        (activated if outcome.applied else refused).append(key)
    return activated, refused
