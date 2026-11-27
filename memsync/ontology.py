"""Knowledge units, their lifecycle and invariants, and the one way evolve changes the store.

A record file keeps its format. Its ontology lives in a sidecar unit (`evolve/units/<track>/<name>.json`). Every
evolve change is a transition: a known path set, written after a journal of its pre-bytes, checked against
I1-I5 and Location over committed state plus its own paths, committed with a pathspec of its own paths, and
logged as actions derived from its own before and after state.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import re
import secrets
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

from . import EXIT_DIRTY, EXIT_INVALID, MemsyncError, command, records

FORMS = ("preference", "convention", "lesson", "fact", "reference")
STATUSES = ("active", "pending", "archived")
METHODS = ("quote", "exit-code", "model-durable", "model-match", "model-lesson", "user")
OBSERVED = ("quote", "exit-code")
VERDICTS = ("support", "refute")
UNIT_KEYS = ("form", "scope", "condition", "status", "evidence", "since", "pending_since")
EVIDENCE_KEYS = ("session", "ref", "date", "project", "method", "verdict")
LESSON_WINDOW_DAYS = 7
COMMIT_PREFIX = "memsync evolve:"
EXIT_NOT_HOST = 1

UNITS = "evolve/units"
TOMBSTONES = "evolve/tombstones"
HOST_FILE = "evolve/host.json"
ARCHIVE = "archive"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SESSION_RE = re.compile(r"^[a-z0-9]{1,32}:[A-Za-z0-9-]{1,36}$")
REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HOST_ID_RE = re.compile(r"^[a-z0-9]{12}$")
CONDITION_MAX = 300


def _invalid(where: str, why: str) -> MemsyncError:
    return MemsyncError(EXIT_INVALID, f"{where}: {why}")


@dataclass(frozen=True)
class Evidence:
    session: str | None
    ref: str | None
    date: str
    project: str | None
    method: str
    verdict: str = "support"


@dataclass(frozen=True)
class Unit:
    form: str
    scope: tuple[str, ...]
    condition: str | None
    status: str
    evidence: tuple[Evidence, ...]
    since: str
    pending_since: str | None = None


def _date(value: object, where: str) -> str:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise _invalid(where, f"expected YYYY-MM-DD, got {value!r}")
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise _invalid(where, f"not a calendar date: {value!r}") from None
    return value


def _optional(value: object, pattern: re.Pattern[str], where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not pattern.match(value):
        raise _invalid(where, f"{value!r} does not match {pattern.pattern}")
    return value


def _choice(value: object, allowed: tuple[str, ...], where: str) -> str:
    if value not in allowed:
        raise _invalid(where, f"{value!r} is not one of {allowed}")
    return value  # type: ignore[return-value]


def _exact_keys(data: object, keys: tuple[str, ...], where: str) -> dict:
    if not isinstance(data, dict):
        raise _invalid(where, "expected a JSON object")
    if set(data) != set(keys):
        extra, missing = sorted(set(data) - set(keys)), sorted(set(keys) - set(data))
        raise _invalid(where, f"keys must be exactly {keys} (extra {extra}, missing {missing})")
    return data


def evidence_from(data: object, where: str) -> Evidence:
    d = _exact_keys(data, EVIDENCE_KEYS, where)
    return Evidence(
        session=_optional(d["session"], SESSION_RE, f"{where}.session"),
        ref=_optional(d["ref"], REF_RE, f"{where}.ref"),
        date=_date(d["date"], f"{where}.date"),
        project=_optional(d["project"], SLUG_RE, f"{where}.project"),
        method=_choice(d["method"], METHODS, f"{where}.method"),
        verdict=_choice(d["verdict"], VERDICTS, f"{where}.verdict"),
    )


def unit_from(data: object, where: str) -> Unit:
    """Parse a unit strictly. Only the schema's fields exist, so a quote or tool output has no field to live in."""
    d = _exact_keys(data, UNIT_KEYS, where)
    scope = d["scope"]
    if not isinstance(scope, list) or not scope or not all(isinstance(s, str) and SLUG_RE.match(s) for s in scope):
        raise _invalid(f"{where}.scope", "expected a non-empty list of project slugs")
    condition = d["condition"]
    if condition is not None:
        if not isinstance(condition, str) or not condition or len(condition) > CONDITION_MAX:
            raise _invalid(f"{where}.condition", f"expected null or 1-{CONDITION_MAX} characters")
        if records.CONTROL_RE.search(condition) or records.SECRET_RE.search(condition):
            raise _invalid(f"{where}.condition", "contains a control character or looks like a secret")
    evidence = d["evidence"]
    if not isinstance(evidence, list):
        raise _invalid(f"{where}.evidence", "expected a list")
    return Unit(
        form=_choice(d["form"], FORMS, f"{where}.form"),
        scope=tuple(scope),
        condition=condition,
        status=_choice(d["status"], STATUSES, f"{where}.status"),
        evidence=tuple(evidence_from(e, f"{where}.evidence[{i}]") for i, e in enumerate(evidence)),
        since=_date(d["since"], f"{where}.since"),
        pending_since=None if d["pending_since"] is None else _date(d["pending_since"], f"{where}.pending_since"),
    )


def unit_dict(unit: Unit) -> dict:
    return {
        "form": unit.form,
        "scope": list(unit.scope),
        "condition": unit.condition,
        "status": unit.status,
        "evidence": [{k: getattr(e, k) for k in EVIDENCE_KEYS} for e in unit.evidence],
        "since": unit.since,
        "pending_since": unit.pending_since,
    }


def _dump(data: dict) -> bytes:
    return (json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def dump_unit(unit: Unit) -> bytes:
    return _dump(unit_dict(unit))


def parse_unit(raw: bytes, where: str) -> Unit:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _invalid(where, f"not valid JSON: {error}") from None
    return unit_from(data, where)


def merge_evidence(unit: Unit, form: str, entries: Iterable[Evidence]) -> Unit:
    """I3: evidence joins a unit only when it was found for the same form."""
    if form != unit.form:
        raise _invalid("merge", f"I3: evidence for a {form} cannot join a {unit.form} unit")
    merged = list(unit.evidence)
    for entry in entries:
        if entry not in merged:
            merged.append(entry)
    return replace(unit, evidence=tuple(merged))


@dataclass(frozen=True)
class Tombstone:
    key: str
    record: str
    unit: Unit | None

    @property
    def name(self) -> str:
        return hashlib.sha256(self.record.encode()).hexdigest() + ".json"

    def dump(self) -> bytes:
        return _dump({"key": self.key, "record": self.record, "unit": None if self.unit is None else unit_dict(self.unit)})


def parse_tombstone(raw: bytes, where: str) -> Tombstone:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _invalid(where, f"not valid JSON: {error}") from None
    d = _exact_keys(data, ("key", "record", "unit"), where)
    track, name = records.parse_key(d["key"]) if isinstance(d["key"], str) else ("", "")
    if not isinstance(d["record"], str):
        raise _invalid(where, "record must be the record file's text")
    records.parse(track, name, d["record"], f"{where}.record")
    stone = Tombstone(d["key"], d["record"], None if d["unit"] is None else unit_from(d["unit"], f"{where}.unit"))
    if Path(where).name != stone.name:
        raise _invalid(where, f"a tombstone is named after the SHA-256 of its record bytes ({stone.name})")
    return stone


@dataclass(frozen=True)
class Pending:
    """A pending lesson: local only, never published or indexed, until it activates."""

    unit: Unit
    record: str

    def dump(self) -> bytes:
        return _dump({"unit": unit_dict(self.unit), "record": self.record})


def parse_pending(raw: bytes, where: str) -> Pending:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _invalid(where, f"not valid JSON: {error}") from None
    d = _exact_keys(data, ("unit", "record"), where)
    if not isinstance(d["record"], str):
        raise _invalid(where, "record must be the record file's text")
    return Pending(unit_from(d["unit"], f"{where}.unit"), d["record"])


# ---- paths ------------------------------------------------------------------------------------------------------


def unit_path(key: str) -> str:
    return f"{UNITS}/{key}.json"


def archive_path(key: str) -> str:
    return f"{ARCHIVE}/{key}.md"


def record_path(key: str) -> str:
    return f"{key}.md"


def tombstone_path(stone: Tombstone) -> str:
    return f"{TOMBSTONES}/{stone.name}"


def actions_path(host: str) -> str:
    return f"evolve/{host}/actions.jsonl"


def read_action_logs(repo: Path, local: "Local | None" = None) -> list[tuple[Path, bytes]]:
    """Every host's published action log in host order, then this Mac's local log when `local` is given. Only a log
    that is absent is left out; any other failure raises, because glob and exists() read an unreadable folder as empty."""
    try:
        hosts = sorted((repo / "evolve").iterdir())
    except FileNotFoundError:
        hosts = []
    logs = []
    for path in [host / "actions.jsonl" for host in hosts] + ([local.actions] if local is not None else []):
        try:
            logs.append((path, path.read_bytes()))
        except (FileNotFoundError, NotADirectoryError):
            continue
    return logs


@dataclass(frozen=True)
class Local:
    """The evolve state that never leaves this Mac (`~/.memu/silex/evolve`)."""

    root: Path

    @property
    def journal(self) -> Path:
        return self.root / "journal.json"

    @property
    def actions(self) -> Path:
        """Actions on keys that never left this Mac (pending lessons and their tombstones)."""
        return self.root / "actions.jsonl"

    def pending(self, key: str) -> Path:
        return self.root / "pending" / f"{key}.json"

    def evidence(self, key: str) -> Path:
        """The words behind an evolve record (quotes, or command and paths), kept for the local digest."""
        return self.root / "evidence" / f"{key}.json"

    def tombstone(self, stone: Tombstone) -> Path:
        return self.root / "tombstones" / stone.name


def local_for(state: Path) -> Local:
    return Local(state / "evolve")


# ---- the view a check runs over ---------------------------------------------------------------------------------


@dataclass
class View:
    """Committed store state plus a transition's own paths, and this Mac's local evolve state."""

    files: dict[str, bytes]
    pending: dict[str, Pending] = field(default_factory=dict)
    local_tombstones: list[Tombstone] = field(default_factory=list)
    candidate_refs: frozenset[str] = frozenset()
    lessons_activate: bool = False
    errors: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.locations: dict[str, list[str]] = {}
        self.units: dict[str, Unit] = {}
        self.tombstones: list[Tombstone] = list(self.local_tombstones)
        for rel, raw in sorted(self.files.items()):
            parts = rel.split("/")
            try:
                if parts[0] in records.TRACKS and len(parts) == 2 and rel.endswith(".md"):
                    self._at(f"{parts[0]}/{parts[1][:-3]}", parts[0])
                elif parts[0] == ARCHIVE and len(parts) == 3 and rel.endswith(".md"):
                    self._at(f"{parts[1]}/{parts[2][:-3]}", ARCHIVE)
                elif rel.startswith(UNITS + "/") and len(parts) == 4 and rel.endswith(".json"):
                    key = f"{parts[2]}/{parts[3][:-5]}"
                    records.parse_key(key)
                    self.units[key] = parse_unit(raw, rel)
                elif rel.startswith(TOMBSTONES + "/") and len(parts) == 3:
                    self.tombstones.append(parse_tombstone(raw, rel))
            except MemsyncError as error:
                self.errors.append(f"Parse: {error}")
        # Tombstones are history, not a place: a key may be live again (re-remembered after a retract) and may
        # have several tombstones; it is retracted only while it has no live place.
        self.retracted: dict[str, list[Tombstone]] = {}
        for stone in self.tombstones:
            self.retracted.setdefault(stone.key, []).append(stone)
        for key in self.pending:
            self._at(key, "pending")

    def _at(self, key: str, where: str) -> None:
        self.locations.setdefault(key, []).append(where)


def check(view: View) -> list[str]:
    """Every invariant violation in the view, as `<invariant>: <key>: <why>`. Empty when the store is consistent."""
    problems = list(view.errors)
    units: list[tuple[str, Unit, str]] = [(k, u, "store") for k, u in view.units.items()]
    units += [(k, p.unit, "pending") for k, p in view.pending.items()]
    stone_refs = {e.ref for s in view.tombstones if s.unit for e in s.unit.evidence if e.ref}
    for key, unit, origin in units:
        if not unit.evidence:
            problems.append(f"I1: {key}: a unit has no evidence")
        for e in unit.evidence:
            if e.method != "user" and (e.session is None or e.ref is None):
                problems.append(f"I1: {key}: {e.method} evidence needs a session and a ref")
        observed = [e for e in unit.evidence if e.method in OBSERVED and e.verdict == "support"]
        if not any(a.session != b.session and a.ref != b.ref for i, a in enumerate(observed) for b in observed[i + 1:]):
            problems.append(f"I2: {key}: needs two observed entries from distinct sessions and distinct refs")
        if not any(e.method.startswith("model-") for e in unit.evidence):
            problems.append(f"I4: {key}: model-written content carries no model-* evidence")
        if unit.form == "lesson" and unit.status == "active":
            window = unit.pending_since and (
                datetime.date.fromisoformat(unit.since) - datetime.date.fromisoformat(unit.pending_since)
            ).days >= LESSON_WINDOW_DAYS
            if not view.lessons_activate or not window:
                problems.append(f"I4: {key}: a lesson is active only when lessons may activate, {LESSON_WINDOW_DAYS} days after its digest")
        if unit.status in ("active", "pending") and stone_refs & {e.ref for e in unit.evidence if e.ref}:
            problems.append(f"I5: {key}: shares evidence with a retracted unit")
        where = view.locations.get(key, [])
        expected = {"active": key.split("/")[0], "archived": ARCHIVE, "pending": "pending"}[unit.status]
        if origin == "store" and unit.status == "pending":
            problems.append(f"Location: {key}: a pending unit is local only")
        elif where != [expected]:
            problems.append(f"Location: {key}: unit is {unit.status} but its record is in {where or 'no place'}")
    for ref in sorted(view.candidate_refs & stone_refs):
        problems.append(f"I5: candidate evidence {ref} is shared with a retracted unit")
    for key, where in sorted(view.locations.items()):
        if len(where) > 1:
            problems.append(f"Location: {key}: the record is in {len(where)} places ({', '.join(where)})")
    return problems


# ---- lifecycle --------------------------------------------------------------------------------------------------

TRANSITIONS = {
    ("candidate", "active"): "promote",
    ("candidate", "pending"): "promote-pending",
    ("pending", "active"): "activate",
    ("active", "archived"): "retire",
    ("archived", "active"): "restore",
    ("active", "retracted"): "retract",
    ("pending", "retracted"): "retract",
    ("archived", "retracted"): "retract",
    ("retracted", "active"): "restore",
    ("retracted", "pending"): "restore",
}


class Lifecycle:
    @staticmethod
    def event(source: str, target: str) -> str:
        try:
            return TRANSITIONS[(source, target)]
        except KeyError:
            raise _invalid("lifecycle", f"no transition from {source} to {target}") from None


def state_of(view: View, key: str) -> str:
    """The lifecycle state of a key: candidate (nowhere yet), active, pending, archived or retracted."""
    where = view.locations.get(key, [])
    if not where:
        return "retracted" if key in view.retracted else "candidate"
    if any(place in records.TRACKS for place in where):
        return "active"
    return "pending" if "pending" in where else "archived"


# ---- git and the transition engine ------------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, input=data)
    if check and proc.returncode != 0:
        raise MemsyncError(EXIT_DIRTY, f"{repo}: git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc


EVOLVE_SCOPE = (*records.TRACKS, ARCHIVE, UNITS, TOMBSTONES)


def committed_files(repo: Path) -> dict[str, bytes]:
    """The store files a check reads, as committed at HEAD (empty for a store with no commit yet)."""
    if _git(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode != 0:
        return {}
    names = _git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *EVOLVE_SCOPE).stdout.split(b"\0")
    return {n.decode(): _git(repo, "show", f"HEAD:{n.decode()}").stdout for n in names if n}


def _local_state(local: Local) -> tuple[dict[str, Pending], list[Tombstone]]:
    pending: dict[str, Pending] = {}
    base = local.root / "pending"
    if base.is_dir():
        for path in sorted(base.glob("*/*.json")):
            key = f"{path.parent.name}/{path.stem}"
            pending[key] = parse_pending(path.read_bytes(), str(path))
    stones = []
    if (local.root / "tombstones").is_dir():
        for path in sorted((local.root / "tombstones").glob("*.json")):
            stones.append(parse_tombstone(path.read_bytes(), str(path)))
    return pending, stones


def read_view(repo: Path, local: Local, overlay: dict[Path, bytes | None] | None = None, *,
              candidate_refs: Iterable[str] = (), lessons_activate: bool = False) -> View:
    """Committed state, this Mac's local state, and an overlay of a transition's own paths (None deletes)."""
    files = committed_files(repo)
    pending, stones = _local_state(local)
    for path, raw in (overlay or {}).items():
        if path.is_relative_to(repo):
            rel = str(path.relative_to(repo))
            if raw is None:
                files.pop(rel, None)
            else:
                files[rel] = raw
        elif path.is_relative_to(local.root / "pending"):
            key = f"{path.parent.name}/{path.stem}"
            pending.pop(key, None)
            if raw is not None:
                pending[key] = parse_pending(raw, str(path))
        elif path.is_relative_to(local.root / "tombstones"):
            stones = [s for s in stones if s.name != path.name]
            if raw is not None:
                stones.append(parse_tombstone(raw, str(path)))
    return View(files, pending, stones, frozenset(candidate_refs), lessons_activate)


def _key_of(path: Path, repo: Path, local: Local, raw: bytes | None) -> str | None:
    if path.is_relative_to(repo):
        parts = str(path.relative_to(repo)).split("/")
        if parts[0] in records.TRACKS and len(parts) == 2:
            return f"{parts[0]}/{Path(parts[1]).stem}"
        if parts[0] == ARCHIVE and len(parts) == 3:
            return f"{parts[1]}/{Path(parts[2]).stem}"
        if "/".join(parts[:2]) == UNITS and len(parts) == 4:
            return f"{parts[2]}/{Path(parts[3]).stem}"
    elif path.is_relative_to(local.root / "pending"):
        return f"{path.parent.name}/{path.stem}"
    if raw is not None and path.parent.name == "tombstones":
        return json.loads(raw)["key"]
    return None


def derive_actions(before: View, after: View, keys: Iterable[str], *, host: str, rule: str, evidence: Iterable[str],
                   when: str) -> list[dict]:
    """One action per key whose state or unit changed, computed from the two views, never written by hand."""
    actions = []
    for key in sorted(set(keys)):
        source, target = state_of(before, key), state_of(after, key)
        unit_before = before.units.get(key) or (before.pending[key].unit if key in before.pending else None)
        unit_after = after.units.get(key) or (after.pending[key].unit if key in after.pending else None)
        places = (before.locations.get(key), len(before.retracted.get(key, [])))
        if source == target and unit_before == unit_after and places == (after.locations.get(key), len(after.retracted.get(key, []))):
            continue
        if source != target and target != "candidate":
            Lifecycle.event(source, target)
        actions.append({"time": when, "host": host, "rule": rule, "key": key, "from": source, "to": target,
                        "evidence": sorted(set(evidence))})
    return actions


def _b64(raw: bytes | None) -> str | None:
    return None if raw is None else base64.b64encode(raw).decode()


def _unb64(text: str | None) -> bytes | None:
    return None if text is None else base64.b64decode(text)


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(path: Path, raw: bytes | None, private: bool = False) -> None:
    """Temporary name, then rename. `private` (this Mac's evolve state) makes directories 0700 and the file 0600."""
    if raw is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o666)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
    os.replace(tmp, path)


def _sweep_temps(paths: Iterable[Path]) -> None:
    for path in paths:
        if path.parent.is_dir():
            for tmp in path.parent.glob(f".{path.name}.tmp-*"):
                tmp.unlink(missing_ok=True)


def _crash(point: str) -> None:
    if os.environ.get("MEMSYNC_CRASH_AT") == point:
        os._exit(137)


class CheckFailed(MemsyncError):
    def __init__(self, problems: list[str]):
        super().__init__(EXIT_INVALID, "invariant check failed; this transition wrote nothing:\n  " + "\n  ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Outcome:
    applied: bool
    actions: tuple[dict, ...] = ()
    skipped: tuple[str, ...] = ()


UNKNOWN_HOST = "000000000000"


def host_id(state: Path, create: bool = True) -> str:
    """This Mac's random evolve id, created once. With create=False a Mac that has none gets UNKNOWN_HOST."""
    path = state / "host-id"
    existing = _read(path)
    if existing is not None and HOST_ID_RE.match(existing.decode().strip()):
        return existing.decode().strip()
    if not create:
        return UNKNOWN_HOST
    value = secrets.token_hex(6)
    _write(path, (value + "\n").encode())
    return value


@dataclass
class Store:
    """One Mac's handle on the store for evolve transitions. The caller holds memsync.lock."""

    repo: Path
    state: Path
    host: str
    today: str = field(default_factory=lambda: datetime.date.today().isoformat())
    now: str = field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    lessons_activate: bool = False
    candidate_refs: frozenset[str] = frozenset()

    @property
    def local(self) -> Local:
        return local_for(self.state)

    def view(self, overlay: dict[Path, bytes | None] | None = None) -> View:
        return read_view(self.repo, self.local, overlay, candidate_refs=self.candidate_refs,
                         lessons_activate=self.lessons_activate)

    def _repo_rel(self, paths: Iterable[Path]) -> list[str]:
        return sorted(str(p.relative_to(self.repo)) for p in paths if p.is_relative_to(self.repo))

    def user_dirty(self, paths: Iterable[Path]) -> list[str]:
        rel = self._repo_rel(paths)
        if not rel:
            return []
        out = _git(self.repo, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", *rel).stdout
        return sorted({entry[3:].decode() for entry in out.split(b"\0") if len(entry) > 3})

    def _private(self, path: Path) -> bool:
        return path.is_relative_to(self.local.root)

    def _new_problems(self, before: View, after: View) -> list[str]:
        """Problems the change introduces. A store state the user caused elsewhere never blocks an unrelated change."""
        old = set(check(before))
        return [problem for problem in check(after) if problem not in old]

    def apply(self, writes: dict[Path, bytes | None], *, rule: str, evidence: Iterable[str] = (),
              reindex: Callable[[], None] = lambda: None) -> Outcome:
        """Run one transition. Skips (and reports) paths the user changed; never touches any other path.

        The check runs on the planned result before anything is written, so a refused change writes nothing. Actions
        for keys that live only on this Mac (pending lessons, their tombstones) go to the local action log.
        """
        self.recover()
        evidence = tuple(evidence)
        dirty = self.user_dirty(writes)
        if dirty:
            return Outcome(False, skipped=tuple(dirty))
        before = self.view()
        key_paths: dict[str, list[Path]] = {}
        for path, raw in writes.items():
            key = _key_of(path, self.repo, self.local, raw if raw is not None else _read(path))
            if key:
                key_paths.setdefault(key, []).append(path)
        actions = derive_actions(before, self.view(writes), key_paths, host=self.host, rule=rule, evidence=evidence,
                                 when=self.now)
        local = [a for a in actions if all(self._private(p) for p in key_paths[a["key"]])]
        published = [a for a in actions if a not in local]
        writes = dict(writes)
        for log, lines in ((self.repo / actions_path(self.host), published), (self.local.actions, local)):
            if not lines:
                continue
            if self.user_dirty([log]):
                return Outcome(False, skipped=tuple(self.user_dirty([log])))
            writes[log] = (_read(log) or b"") + b"".join(json.dumps(a, sort_keys=True).encode() + b"\n" for a in lines)
        problems = self._new_problems(before, self.view(writes))
        if problems:
            raise CheckFailed(problems)
        journal = {str(p): {"pre": _b64(_read(p)), "post": _b64(raw)} for p, raw in writes.items()}
        _write(self.local.journal, json.dumps({"rule": rule, "keys": sorted(k for k, ps in key_paths.items()
                                                                           if not all(self._private(p) for p in ps)),
                                               "paths": journal},
                                              sort_keys=True).encode(), private=True)
        _crash("evolve-after-journal")
        for number, (path, raw) in enumerate(sorted(writes.items(), key=lambda item: str(item[0]))):
            _write(path, raw, private=self._private(path))
            if number == 0:
                _crash("evolve-mid-write")
        _crash("evolve-after-write")
        published_keys = [k for k, paths in key_paths.items() if not all(self._private(p) for p in paths)]
        self._commit(list(writes), rule, published_keys)
        _crash("evolve-after-commit")
        self.local.journal.unlink(missing_ok=True)
        _crash("evolve-before-reindex")
        reindex()
        return Outcome(True, tuple(actions))

    def _commit(self, paths: list[Path], rule: str, keys: Iterable[str]) -> None:
        rel = self._repo_rel(paths)
        if not rel or not self.user_dirty(paths):
            return
        _git(self.repo, "add", "-A", "--", *rel)
        message = f"{COMMIT_PREFIX} {rule}: {', '.join(sorted(keys)) or 'log'} (host {self.host})"
        _git(self.repo, "commit", "-q", "-m", message, "--", *rel)

    def _committed(self, path: Path) -> bytes | None:
        proc = _git(self.repo, "show", f"HEAD:{path.relative_to(self.repo)}", check=False)
        return proc.stdout if proc.returncode == 0 else None

    def recover(self) -> str | None:
        """Finish or roll back a transition a crash interrupted. Returns what it did, or None.

        It completes only when every path holds its planned bytes and the result adds no check problem. Otherwise it
        rolls back each path that still holds this transition's bytes and leaves alone any path changed since.
        """
        raw = _read(self.local.journal)
        if raw is None:
            return None
        journal = json.loads(raw)
        entries = {Path(p): (_unb64(e["pre"]), _unb64(e["post"])) for p, e in journal["paths"].items()}
        _sweep_temps(entries)
        repo_paths = [p for p in entries if p.is_relative_to(self.repo)]
        if repo_paths and all(self._committed(p) == entries[p][1] for p in repo_paths):
            # The crash came after the commit: the transition is done, and any later change is the user's.
            self.local.journal.unlink(missing_ok=True)
            return "completed (already committed)"
        current = {p: _read(p) for p in entries}
        if all(current[p] == post for p, (_, post) in entries.items()):
            before = self.view({p: pre for p, (pre, _) in entries.items()})
            if not self._new_problems(before, self.view({p: post for p, (_, post) in entries.items()})):
                self._commit(list(entries), journal["rule"], journal.get("keys", []))
                self.local.journal.unlink(missing_ok=True)
                return "completed"
        kept = []
        for path, (pre, post) in entries.items():
            if current[path] == post:
                _write(path, pre, private=self._private(path))
            elif current[path] != pre:
                kept.append(str(path))
        self.local.journal.unlink(missing_ok=True)
        return "rolled back" + (f"; left paths changed since the crash: {', '.join(sorted(kept))}" if kept else "")

    # ---- reconcile: store states the user caused ----------------------------------------------------------------

    def reconcile(self, reindex: Callable[[], None] = lambda: None) -> list[Outcome]:
        """Units whose record the user forgot are removed; promoted records the user edited gain `user` evidence."""
        outcomes = []
        view = self.view()
        for key, where in sorted(view.locations.items()):
            if ARCHIVE in where and any(place in records.TRACKS for place in where):
                outcomes.append(self._reconcile_remembered(view, key, reindex))
        view = self.view()
        for key, unit in sorted(view.units.items()):
            where = view.locations.get(key, [])
            path = self.repo / unit_path(key)
            if not where:
                writes: dict[Path, bytes | None] = {path: None}
                if self.local.evidence(key).exists():
                    writes[self.local.evidence(key)] = None
                outcomes.append(self.apply(writes, rule="reconcile-forgotten", reindex=reindex))
                continue
            if len(where) > 1:
                continue
            rel = archive_path(key) if where == [ARCHIVE] else record_path(key)
            last = _git(self.repo, "log", "-1", "--format=%h%x00%s", "--", rel).stdout.decode().strip()
            sha, _, subject = last.partition("\0")
            if not sha or subject.startswith(COMMIT_PREFIX):
                continue
            if any(e.method == "user" and e.ref == sha for e in unit.evidence):
                continue
            edited = replace(unit, evidence=unit.evidence + (Evidence(None, sha, self.today, None, "user"),))
            outcomes.append(self.apply({path: dump_unit(edited)}, rule="reconcile-user-edit", evidence=[sha], reindex=reindex))
        return outcomes

    def _reconcile_remembered(self, view: View, key: str, reindex: Callable[[], None]) -> Outcome:
        """The user wrote a record whose key was archived: their live record wins, the archived copy (and the unit
        it carried) becomes a tombstone, so it stays restorable."""
        unit = view.units.get(key)
        archived_unit = unit if unit is not None and unit.status == "archived" else None
        stone = Tombstone(key, view.files[archive_path(key)].decode(), archived_unit)
        writes: dict[Path, bytes | None] = {self.repo / archive_path(key): None,
                                            self.repo / tombstone_path(stone): stone.dump()}
        if archived_unit is not None:
            writes[self.repo / unit_path(key)] = None
        return self.apply(writes, rule="reconcile-user-remembered", evidence=[stone.name[:16]], reindex=reindex)


# ---- the evolve host --------------------------------------------------------------------------------------------


def host_record(state: Path, name: str) -> bytes:
    return _dump({"host": host_id(state), "name": name})


def require_host(repo: Path, state: Path) -> None:
    """Refuse unless this Mac is the evolve host named in the store's `evolve/host.json`."""
    raw = _read(repo / HOST_FILE)
    if raw is None:
        raise MemsyncError(
            EXIT_NOT_HOST,
            "this Mac does not know the evolve host yet (no evolve/host.json in the store). "
            f"Run `{command()} pull`, or `{command()} setup --evolve host` on the Mac that should hold the role.",
        )
    data = json.loads(raw)
    if data.get("host") != host_id(state):
        raise MemsyncError(
            EXIT_NOT_HOST,
            f"evolve changes run on the evolve host only: {data.get('name')} ({data.get('host')}). Run this command there.",
        )


# ---- validation of the published evolve scope -------------------------------------------------------------------

PUBLISHED_SCOPE = (ARCHIVE, "evolve")
LOG_RE = re.compile(r"^evolve/[a-z0-9]{12}/(usage|actions)\.jsonl$")


STATES = ("candidate", "active", "pending", "archived", "retracted")
RULE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$")
USE_KEYS = {"type", "id", "key", "kind", "date", "session"}
COVERAGE_KEYS = {"type", "host", "first", "scanned"}
ACTION_KEYS = {"time", "host", "rule", "key", "from", "to", "evidence"}
FORGET_KEYS = {"time", "host", "rule", "dropped"}


def _log_line(value: dict, kind: str) -> str | None:
    """Why a published log line is not one of the allowed shapes, or None. Exact keys, so nothing else can ride along."""
    def date(v: object) -> bool:
        return isinstance(v, str) and bool(DATE_RE.match(v))
    if kind == "usage" and value.get("type") == "use":
        ok = (set(value) == USE_KEYS and isinstance(value["id"], str) and bool(re.fullmatch(r"[0-9a-f]{16}", value["id"]))
              and isinstance(value["key"], str) and bool(re.fullmatch(r"(memory|skill)/[a-z0-9][a-z0-9-]{0,63}", value["key"]))
              and value["kind"] in ("retrieved", "cited") and date(value["date"])
              and isinstance(value["session"], str) and bool(SESSION_RE.match(value["session"])))
        return None if ok else "a use line needs exactly type, id, key, kind, date, session"
    if kind == "usage" and value.get("type") == "coverage":
        ok = (set(value) == COVERAGE_KEYS and HOST_ID_RE.match(str(value["host"])) is not None
              and (value["first"] is None or date(value["first"])) and date(value["scanned"]))
        return None if ok else "a coverage line needs exactly type, host, first, scanned"
    if kind == "actions" and set(value) == ACTION_KEYS:
        ok = (isinstance(value["time"], str) and bool(TIME_RE.match(value["time"])) and HOST_ID_RE.match(str(value["host"])) is not None
              and isinstance(value["rule"], str) and bool(RULE_RE.match(value["rule"]))
              and isinstance(value["key"], str) and bool(re.fullmatch(r"(memory|skill)/[a-z0-9][a-z0-9-]{0,63}", value["key"]))
              and value["from"] in STATES and value["to"] in STATES and isinstance(value["evidence"], list)
              and all(isinstance(e, str) and REF_RE.match(e) for e in value["evidence"]))
        return None if ok else "an action line has a field of the wrong shape"
    if kind == "actions" and set(value) == FORGET_KEYS:
        ok = (isinstance(value["time"], str) and bool(TIME_RE.match(value["time"])) and value["rule"] == "forget-host"
              and HOST_ID_RE.match(str(value["host"])) is not None and HOST_ID_RE.match(str(value["dropped"])) is not None)
        return None if ok else "a forget-host line has a field of the wrong shape"
    return f"not an allowed {kind} line (exact key sets only)"


def _check_jsonl(raw: bytes, rel: str) -> None:
    kind = "usage" if rel.endswith("usage.jsonl") else "actions"
    for number, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            raise _invalid(rel, f"line {number} is not JSON") from None
        if not isinstance(value, dict):
            raise _invalid(rel, f"line {number} is not a JSON object")
        why = _log_line(value, kind)
        if why:
            raise _invalid(rel, f"line {number}: {why}")


def validate_file(rel: str, raw: bytes) -> None:
    """Refuse any file under archive/ or evolve/ that is not one the plan defines, or that fails its format."""
    parts = rel.split("/")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _invalid(rel, "not valid UTF-8") from None
    if parts[0] == ARCHIVE and len(parts) == 3 and rel.endswith(".md"):
        track, name = records.parse_key(f"{parts[1]}/{parts[2][:-3]}")
        records.parse(track, name, text, rel)
        return
    if records.SECRET_RE.search(text):
        raise _invalid(rel, "looks like it contains a secret")
    if rel.startswith(UNITS + "/") and len(parts) == 4 and rel.endswith(".json"):
        records.parse_key(f"{parts[2]}/{parts[3][:-5]}")
        parse_unit(raw, rel)
    elif rel.startswith(TOMBSTONES + "/") and len(parts) == 3:
        parse_tombstone(raw, rel)
    elif rel == HOST_FILE:
        data = json.loads(text)
        if set(data) != {"host", "name"} or not HOST_ID_RE.match(str(data["host"])):
            raise _invalid(rel, "expected {\"host\": <12 hex>, \"name\": <Mac name>}")
    elif LOG_RE.match(rel):
        _check_jsonl(raw, rel)
    else:
        raise _invalid(rel, "not a file evolve defines (archive/<track>/<name>.md, evolve/units, evolve/tombstones, "
                            "evolve/host.json, evolve/<host-id>/usage.jsonl or actions.jsonl)")


def scan_published(repo: Path) -> list[str]:
    """Every file under archive/ and evolve/ in the working tree, validated; returns their relpaths."""
    found = []
    for top in PUBLISHED_SCOPE:
        base = repo / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_dir() and not path.is_symlink():
                continue
            rel = str(path.relative_to(repo))
            if path.name in records.IGNORED_FILES:
                continue
            if path.is_symlink() or path.name.startswith("."):
                raise _invalid(rel, "no links or hidden files under archive/ or evolve/")
            validate_file(rel, path.read_bytes())
            found.append(rel)
    return found
