"""Index generations: build a memU store from the records, verify it, swap it in, prune old ones."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import EXIT_INDEX, MemsyncError, embedding, records

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "config" / "memu_schema.json"
KEEP_INCOMPLETE_SECONDS = 3600


@dataclass(frozen=True)
class Manifest:
    digest: str
    built_at: float
    records: list[list[str]]
    fingerprint: embedding.Fingerprint | None = None
    memu_commit: str | None = None


@dataclass(frozen=True)
class Identity:
    """What a generation records about the model and the memU version that built it."""

    fingerprint: embedding.Fingerprint
    memu_commit: str


def live_identity(memu: str, config: dict[str, str]) -> Identity:
    commit = embedding.commit_in(embedding.direct_url_path(embedding.venv_of(memu)))
    if commit is None:
        raise MemsyncError(EXIT_INDEX, f"memU at {memu} records no git commit in its direct_url.json; {embedding.SETUP_HINT}")
    return Identity(embedding.fingerprint(config), commit)


@dataclass(frozen=True)
class BuildResult:
    skipped: bool
    generation: Path | None
    digest: str


def _utc(stamp: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(stamp))


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _detail(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stderr or proc.stdout).strip() or f"exited {proc.returncode}"


def _brief(value: str, limit: int = 80) -> str:
    return value if len(value) <= limit else value[:limit] + "…"


def _link_target(state: Path) -> Path | None:
    link = state / "current"
    if not link.is_symlink():
        return None
    target = Path(os.readlink(link))
    return target if target.is_absolute() else state / target


def current_manifest(state: Path) -> Manifest | None:
    target = _link_target(state)
    if target is None or not target.is_dir():
        return None
    try:
        data = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        commit = data.get("memu_commit")
        return Manifest(
            str(data["digest"]),
            float(data["built_at"]),
            [list(item) for item in data["records"]],
            embedding.parse_fingerprint(data.get("fingerprint")),
            commit if isinstance(commit, str) else None,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _open_ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def _recall_file_rows(db: Path) -> int:
    if not db.is_file():
        return 0
    table = _schema()["recall_files"]["table"]
    with _open_ro(db) as conn:
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


SIDECARS = {"memu.sqlite3-wal", "memu.sqlite3-shm", "memu.sqlite3-journal"}


def _recover_current(state: Path, stamp: float) -> None:
    current = state / "current"
    if current.is_symlink() or not current.exists():
        return
    if not current.is_dir():
        return
    siblings = sorted(current.iterdir())
    only_db_files = all(p.name == "memu.sqlite3" or p.name in SIDECARS for p in siblings)
    rows = 0
    if only_db_files:
        try:
            rows = _recall_file_rows(current / "memu.sqlite3")
        except sqlite3.Error as error:
            raise MemsyncError(
                EXIT_INDEX, f"current is a real directory and its memu.sqlite3 cannot be read ({error}); move it aside by hand: {current}"
            ) from None
    if only_db_files and rows == 0:
        stray = state / f"current.stray-{_utc(stamp)}"
        attempt = 1
        while stray.exists():
            attempt += 1
            stray = state / f"current.stray-{_utc(stamp)}-{attempt}"
        os.rename(current, stray)
        return
    raise MemsyncError(EXIT_INDEX, f"current is a real directory with data; move it aside by hand: {current}")


def _crash(point: str) -> None:
    if os.environ.get("MEMSYNC_CRASH_AT") == point:
        os._exit(137)


def _run(argv: list[str], env: dict, stage: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, env=env, capture_output=True, text=True)
    except OSError as error:
        raise MemsyncError(EXIT_INDEX, f"{stage}: cannot run {argv[0]}: {error}") from None


def _commit(memu: str, env: dict, gen: Path, entries: list[records.Entry]) -> None:
    payload = gen / "payload.json"
    if entries:
        files = [
            {
                "name": entry.record.name,
                "track": entry.record.track,
                "description": entry.tagged_description(),
                "content": entry.record.body,
            }
            for entry in entries
        ]
        payload.write_text(json.dumps({"recall_files": files}, ensure_ascii=False), encoding="utf-8")
        try:
            proc = _run([memu, "commit", str(payload)], env, "commit")
        finally:
            payload.unlink(missing_ok=True)
        if proc.returncode != 0:
            raise MemsyncError(EXIT_INDEX, f"commit: memu commit failed: {_detail(proc)}")
        return
    # memU creates the schema on first use; an empty generation still has to be a real store.
    proc = _run([memu, "list-files", "--json"], env, "list-files")
    if proc.returncode != 0:
        raise MemsyncError(EXIT_INDEX, f"list-files: cannot create an empty index: {_detail(proc)}")


def _list_files(memu: str, env: dict) -> list[dict]:
    proc = _run([memu, "list-files", "--json"], env, "list-files")
    if proc.returncode != 0:
        raise MemsyncError(EXIT_INDEX, f"list-files: memu list-files failed: {_detail(proc)}")
    try:
        return list(json.loads(proc.stdout).get("recall_files") or [])
    except (ValueError, AttributeError) as error:
        raise MemsyncError(EXIT_INDEX, f"list-files: cannot parse memu's output: {error}") from None


def _verify(memu: str, env: dict, gen: Path, entries: list[records.Entry]) -> None:
    listed = _list_files(memu, env)
    got = {(item.get("track"), item.get("name")) for item in listed}
    want = {(entry.record.track, entry.record.name) for entry in entries}
    if got != want:
        missing = sorted(f"{track}/{name}" for track, name in want - got)
        extra = sorted(f"{track}/{name}" for track, name in got - want)
        raise MemsyncError(EXIT_INDEX, f"list-files: index holds the wrong records; missing {missing} extra {extra}")

    schema = _schema()
    files = schema["recall_files"]
    segments = schema["segments"]
    for part, needed in ((files, {"id", "track", "name", "description", "content"}), (segments, {"recall_file_id", "text"})):
        lacked = needed - set(part.get("columns") or [])
        if lacked:
            raise MemsyncError(EXIT_INDEX, f"sqlite read: {SCHEMA_PATH} lacks {sorted(lacked)} for {part.get('table')}")
    try:
        with _open_ro(gen / "memu.sqlite3") as conn:
            rows = conn.execute(f'SELECT {", ".join(files["columns"])} FROM "{files["table"]}"').fetchall()
            segment_rows = conn.execute(
                f'SELECT {", ".join(segments["columns"])} FROM "{segments["table"]}"'
            ).fetchall()
    except sqlite3.Error as error:
        raise MemsyncError(EXIT_INDEX, f"sqlite read: cannot read {gen / 'memu.sqlite3'}: {error}") from None

    names = files["columns"]
    track_at, name_at = names.index("track"), names.index("name")
    id_at, description_at, content_at = names.index("id"), names.index("description"), names.index("content")
    counts = Counter((row[track_at], row[name_at]) for row in rows)
    repeated = sorted(f"{track}/{name} ({count} rows)" for (track, name), count in counts.items() if count > 1)
    if repeated:
        raise MemsyncError(EXIT_INDEX, f"sqlite read: index holds more than one row for {', '.join(repeated)}")
    stored = {(row[track_at], row[name_at]): row for row in rows}
    segment_names = segments["columns"]
    by_file: dict[str, list[str]] = {}
    for row in segment_rows:
        by_file.setdefault(row[segment_names.index("recall_file_id")], []).append(row[segment_names.index("text")])

    for entry in entries:
        key = (entry.record.track, entry.record.name)
        row = stored.get(key)
        if row is None:
            raise MemsyncError(EXIT_INDEX, f"description/content compare: {key[0]}/{key[1]} is missing from the index")
        expected_description = entry.tagged_description().strip()
        expected_content = entry.record.body.strip()
        if row[description_at] != expected_description or row[content_at] != expected_content:
            raise MemsyncError(
                EXIT_INDEX,
                f"description/content compare: {key[0]}/{key[1]} stored {_brief(repr(row[description_at]))} / "
                f"{_brief(repr(row[content_at]))}, expected {_brief(repr(expected_description))} / "
                f"{_brief(repr(expected_content))}",
            )
        expected_segments = sorted(records.segment_texts(key[0], key[1], expected_description, entry.record.body))
        actual_segments = sorted(by_file.get(row[id_at], []))
        if actual_segments != expected_segments:
            raise MemsyncError(
                EXIT_INDEX,
                f"segment compare: {key[0]}/{key[1]} has {len(actual_segments)} segment(s), expected "
                f"{len(expected_segments)}; first difference "
                f"{_brief(repr(next((t for t in actual_segments if t not in expected_segments), None)))} vs "
                f"{_brief(repr(next((t for t in expected_segments if t not in actual_segments), None)))}",
            )


def _single_file(gen: Path) -> None:
    try:
        with sqlite3.connect(gen / "memu.sqlite3") as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as error:
        raise MemsyncError(EXIT_INDEX, f"sqlite read: cannot set journal_mode=DELETE: {error}") from None


def _manifest(gen: Path, digest: str, stamp: float, entries: list[records.Entry], identity: Identity) -> None:
    data = {
        "digest": digest,
        "built_at": stamp,
        "records": sorted([entry.record.track, entry.record.name] for entry in entries),
        "fingerprint": identity.fingerprint.as_dict(),
        "memu_commit": identity.memu_commit,
    }
    temporary = gen / "manifest.json.tmp"
    try:
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, gen / "manifest.json")
    except OSError as error:
        raise MemsyncError(EXIT_INDEX, f"swap: cannot write {gen / 'manifest.json'}: {error}") from None


def _swap(state: Path, gen: Path) -> None:
    temporary = state / f"current.tmp-{os.getpid()}"
    try:
        temporary.unlink(missing_ok=True)
        os.symlink(os.path.join("gen", gen.name), temporary)
        _crash("before-swap")
        os.replace(temporary, state / "current")
    except OSError as error:
        temporary.unlink(missing_ok=True)
        raise MemsyncError(EXIT_INDEX, f"swap: cannot point current at {gen}: {error}") from None


def _prune(state: Path, stamp: float) -> None:
    # A crash before the swap leaves its temp symlink behind; no reader ever opens one, and the
    # CLI's lock means no other memsync is mid-swap.
    for leftover in state.glob("current.tmp-*"):
        if leftover.is_symlink():
            leftover.unlink(missing_ok=True)
    root = state / "gen"
    if not root.is_dir():
        return
    target = _link_target(state)
    for path in sorted(root.iterdir()):
        if not path.is_dir() or (path / "manifest.json").is_file():
            continue
        if target is not None and path.resolve() == target.resolve():
            continue
        try:
            if path.stat().st_mtime < stamp - KEEP_INCOMPLETE_SECONDS:
                shutil.rmtree(path)
        except OSError:
            continue


def _new_generation(state: Path, stamp: float) -> Path:
    """`gen/<utc>-<pid>`, plus a counter when that name is taken (same process, same second)."""
    base = f"{_utc(stamp)}-{os.getpid()}"
    for attempt in range(100):
        gen = state / "gen" / (base if attempt == 0 else f"{base}-{attempt}")
        try:
            gen.mkdir(parents=True)
            return gen
        except FileExistsError:
            continue
        except OSError as error:
            raise MemsyncError(EXIT_INDEX, f"commit: cannot create {gen}: {error}") from None
    raise MemsyncError(EXIT_INDEX, f"commit: cannot find a free generation name under {state / 'gen'}")


def rebuild(
    repo: Path,
    state: Path,
    memu: str,
    now: Callable[[], float] = time.time,
    force: bool = False,
    identity: Callable[[str, dict[str, str]], Identity] = live_identity,
) -> BuildResult:
    records.check_git_clear(repo)
    config = embedding.check_ambient()
    embedding.check_local_only(config, "rebuild")
    entries = records.scan(repo)
    digest = records.digest(entries)
    state.mkdir(parents=True, exist_ok=True)
    _recover_current(state, now())
    live = current_manifest(state)
    if not force and live is not None and live.digest == digest:
        return BuildResult(skipped=True, generation=None, digest=digest)

    built_by = identity(memu, config)
    gen = _new_generation(state, now())
    env = {**embedding.memu_environment(), "MEMU_DB": str(gen / "memu.sqlite3")}
    _commit(memu, env, gen, entries)
    _crash("after-build")
    _verify(memu, env, gen, entries)
    _single_file(gen)
    _manifest(gen, digest, now(), entries, built_by)
    _crash("after-manifest")
    _swap(state, gen)
    _prune(state, now())
    return BuildResult(skipped=False, generation=gen, digest=digest)


def _bytes(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


def status(state: Path) -> dict:
    target = _link_target(state)
    live = target if target is not None and target.is_dir() else None
    root = state / "gen"
    generations = [
        path for path in (root.iterdir() if root.is_dir() else []) if path.is_dir() and (path / "manifest.json").is_file()
    ]
    strays = []
    for path in sorted(state.glob("current.stray-*")):
        if path.is_dir():
            age = time.time() - path.stat().st_mtime
            strays.append({"path": str(path), "bytes": _bytes(path), "age": age, "age_hours": age / 3600})
    return {
        "current": str(live) if live is not None else None,
        "generations": len(generations),
        "bytes": sum(_bytes(path) for path in generations),
        "strays": strays,
    }
