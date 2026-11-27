"""Fixtures for the Codex hook tests: version directories built as the installer will build them, memU-shaped index
generations, a fake memu-codex that records its call, and a codex shim that must never be called."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK_SOURCE = ROOT / "memsync" / "bin" / "codex_prompt_hook.py"
HIT_FIXTURE = ROOT / "tests" / "fixtures" / "codex_hook_hit.json"
MEMU_VENV = Path("~/.local/share/uv/tools/memu-cli").expanduser()
HOOK_PYTHON = str(MEMU_VENV / "bin" / "python") if (MEMU_VENV / "bin" / "python").exists() else sys.executable
MEMU_COMMIT = "e84b6fa52446d4ca12af9e479e9e86a18235d34b"
PROVIDER, MODEL, BASE_URL = "openai", "nomic-embed-text", "http://localhost:11434/v1"
DIM = 768

DDL = """
CREATE TABLE memu_resources (id VARCHAR NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
  updated_at DATETIME NOT NULL, url VARCHAR NOT NULL, local_path VARCHAR NOT NULL, caption TEXT, embedding JSON,
  track VARCHAR, user_id VARCHAR, agent_id VARCHAR, PRIMARY KEY (id));
CREATE TABLE memu_recall_files (id VARCHAR NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
  updated_at DATETIME NOT NULL, name VARCHAR NOT NULL, track VARCHAR DEFAULT 'memory' NOT NULL,
  description TEXT NOT NULL, embedding JSON, content TEXT, user_id VARCHAR, agent_id VARCHAR, PRIMARY KEY (id));
CREATE TABLE memu_recall_file_segments (id VARCHAR NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
  updated_at DATETIME NOT NULL, recall_file_id VARCHAR NOT NULL, track VARCHAR DEFAULT 'memory' NOT NULL,
  text TEXT NOT NULL, embedding JSON, user_id VARCHAR, agent_id VARCHAR, PRIMARY KEY (id));
"""


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


hook = load_module("codex_prompt_hook", HOOK_SOURCE)
installer = load_module("install_codex_hook", ROOT / "memsync" / "bin" / "install_codex_hook.py")
BuildError = installer.BuildError


def memu_env_text(db: str, provider: str = PROVIDER, model: str = MODEL, base_url: str = BASE_URL) -> str:
    return installer.memu_env_text(db, provider, model, base_url)


def build_version_dir(root: Path, script: bytes, memu_env: str, settings: dict, python: str = HOOK_PYTHON) -> Path:
    """The production build (memsync/bin/install_codex_hook.py), so fixture directories are built exactly as installed ones."""
    return installer.build_version_dir(root, script, memu_env, settings, python)


@dataclass
class Segment:
    text: str
    embedding: object = "ok"
    track: str | None = None
    recall_file_id: str | None = None


@dataclass
class Rec:
    track: str
    name: str
    description: str
    segments: list[Segment] = field(default_factory=list)
    content: str = ""
    in_manifest: bool = True
    in_db: bool = True


def tagged(track: str, name: str, description: str, rev: str = "uncommitted", source: str = "test") -> str:
    return f"{description} [silex-memory {track}/{name} @ {rev} · source: {source}]"


def memory_record(name: str, lines: list[str], description: str = "A memory", rev: str = "uncommitted") -> Rec:
    desc = tagged("memory", name, description, rev)
    return Rec("memory", name, desc, [Segment(line) for line in lines], "\n".join(lines))


def skill_record(name: str, description: str = "A skill", rev: str = "uncommitted", text: str | None = None) -> Rec:
    desc = tagged("skill", name, description, rev)
    return Rec("skill", name, desc, [Segment(text if text is not None else f"name: {name}\ndescription: {desc}")], "# body")


def vector(dim: int = DIM) -> str:
    return json.dumps([0.01] * dim)


def embedding_value(spec: object, dim: int) -> object:
    if spec == "ok":
        return vector(dim)
    if spec == "short":
        return vector(dim - 1)
    return spec


def fingerprint(dim: int = DIM, provider: str = PROVIDER, model: str = MODEL, base_url: str = BASE_URL) -> dict:
    return {"provider": provider, "model": model, "base_url": base_url, "dim": dim, "probe_sha256": "ab" * 32}


def write_generation(
    state: Path,
    name: str,
    records: list[Rec],
    dim: int = DIM,
    manifest: dict | None = None,
    manifest_patch: dict | None = None,
    drop: tuple[str, ...] = (),
    manifest_text: str | None = None,
    tables: bool = True,
    db_bytes: bytes | None = None,
    point: bool = True,
) -> Path:
    gen = state / "gen" / name
    gen.mkdir(parents=True)
    db = gen / "memu.sqlite3"
    if db_bytes is not None:
        db.write_bytes(db_bytes)
    else:
        conn = sqlite3.connect(db)
        if not tables:
            conn.execute("CREATE TABLE not_memu (x)")
            conn.commit()
        else:
            conn.executescript(DDL)
            stamp = "2026-11-01 00:00:00"
            for rec in records:
                if not rec.in_db:
                    continue
                file_id = uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO memu_recall_files (id, created_at, updated_at, name, track, description, embedding, content) VALUES (?,?,?,?,?,?,?,?)",
                    (file_id, stamp, stamp, rec.name, rec.track, rec.description, vector(dim), rec.content),
                )
                for seg in rec.segments:
                    conn.execute(
                        "INSERT INTO memu_recall_file_segments (id, created_at, updated_at, recall_file_id, track, text, embedding) VALUES (?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, stamp, stamp, seg.recall_file_id or file_id, seg.track or rec.track, seg.text, embedding_value(seg.embedding, dim)),
                    )
            conn.commit()
            conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()
    if manifest_text is not None:
        (gen / "manifest.json").write_text(manifest_text, encoding="utf-8")
    else:
        data = manifest if manifest is not None else {
            "digest": "0" * 64,
            "built_at": time.time(),
            "records": sorted([rec.track, rec.name] for rec in records if rec.in_manifest),
            "fingerprint": fingerprint(dim),
            "memu_commit": MEMU_COMMIT,
        }
        for key in drop:
            data.pop(key, None)
        if manifest_patch:
            data.update(manifest_patch)
        (gen / "manifest.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if point:
        point_current(state, gen)
    return gen


def stale_duplicate_first(db: Path, file_id: str) -> str:
    """Copy a record row and its segments under new ids, then make the original stale, so a scan meets the stale
    duplicate before the canonical row and every segment keeps its embedding. Returns the canonical copy's id."""
    canonical = f"{file_id}-canonical"
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        for table, key in (("memu_recall_files", "id"), ("memu_recall_file_segments", "recall_file_id")):
            for row in conn.execute(f"SELECT * FROM {table} WHERE {key} = ?", (file_id,)).fetchall():
                copy = dict(row)
                copy[key] = canonical
                if "id" in copy and key != "id":
                    copy["id"] = f"{copy['id']}-canonical"
                conn.execute(f"INSERT INTO {table} ({', '.join(copy)}) VALUES ({', '.join('?' * len(copy))})", tuple(copy.values()))
        conn.execute("UPDATE memu_recall_files SET description = description || ' (stale)', content = 'Stale.' WHERE id = ?", (file_id,))
        conn.execute("UPDATE memu_recall_file_segments SET text = 'Stale ' || text WHERE recall_file_id = ?", (file_id,))
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return canonical


def point_current(state: Path, gen: Path) -> None:
    link = state / "current"
    tmp = state / f"current.tmp-{os.getpid()}"
    tmp.unlink(missing_ok=True)
    os.symlink(os.path.join("gen", gen.name), tmp)
    os.replace(tmp, link)


FAKE_MEMU_CODEX = '''#!{python}
import json, os, socket, sqlite3, subprocess, sys, time
from pathlib import Path
CONTROL = Path({control!r})
call = {{"argv": sys.argv, "stdin": sys.stdin.read(), "env": dict(os.environ), "pid": os.getpid(), "cwd": os.getcwd()}}
mode = (CONTROL / "mode").read_text().strip() if (CONTROL / "mode").exists() else "hits"
result = '{{"hits":[],"resources":[]}}'
query = call["stdin"]
candidates = [CONTROL / f"result-{{query}}.json"] if len(query) <= 32 and query.isalnum() else []
for candidate in [*candidates, CONTROL / "result.json"]:
    if candidate.exists():
        result = candidate.read_text(encoding="utf-8")
        break
def record():
    (CONTROL / "call.json").write_text(json.dumps(call, ensure_ascii=False), encoding="utf-8")
if mode == "exit":
    record(); sys.exit(int((CONTROL / "code").read_text()))
if mode == "sleep":
    record(); time.sleep(float((CONTROL / "seconds").read_text())); print(result); sys.exit(0)
if mode == "linger":
    record(); print(result); sys.stdout.flush(); os.close(1); time.sleep(float((CONTROL / "seconds").read_text()) if (CONTROL / "seconds").exists() else 0.3); sys.exit(0)
if mode == "garbage":
    record(); print("not json at all"); sys.exit(0)
if mode == "connect":
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=3):
            call["connect"] = "connected"
    except OSError as error:
        call["connect"] = f"refused: {{type(error).__name__}}"
    record(); print(result); sys.exit(0)
if mode == "write":
    gen = Path(os.environ["MEMU_DB"]).parent
    outcomes = {{}}
    try:
        (gen / "should-not-exist").write_text("x"); outcomes["touch"] = "wrote"
    except OSError as error:
        outcomes["touch"] = f"refused: {{type(error).__name__}}"
    try:
        conn = sqlite3.connect(os.environ["MEMU_DB"]); conn.execute("CREATE TABLE intruder (x)"); conn.commit(); conn.close()
        outcomes["table"] = "wrote"
    except sqlite3.Error as error:
        outcomes["table"] = f"refused: {{error}}"
    via_link = Path(os.environ["HOME"]) / ".memu" / "silex" / "current" / "should-not-exist-2"
    if via_link.parent.exists():
        try:
            via_link.write_text("x"); outcomes["via-link"] = "wrote"
        except OSError as error:
            outcomes["via-link"] = f"refused: {{type(error).__name__}}"
    mirror = Path(os.environ["HOME"]) / ".memu" / "memory" / "mirror.md"
    try:
        mirror.parent.mkdir(parents=True, exist_ok=True); mirror.write_text("mirror"); outcomes["mirror"] = str(mirror.resolve())
    except OSError as error:
        outcomes["mirror"] = f"refused: {{type(error).__name__}}"
    call["writes"] = outcomes
    record()
    if outcomes["touch"] == "wrote" or outcomes["table"] == "wrote":
        print(result); sys.exit(0)
    sys.exit(1)
if mode == "barrier":
    record()
    while (CONTROL / "barrier").exists():
        time.sleep(0.01)
    call["db_after_barrier"] = os.environ["MEMU_DB"]
    conn = sqlite3.connect("file:" + os.environ["MEMU_DB"] + "?mode=ro", uri=True)
    rows = conn.execute("SELECT s.text, f.track, f.description FROM memu_recall_file_segments s JOIN memu_recall_files f ON f.id = s.recall_file_id").fetchall()
    hits = [{{"text": text, "track": track, "score": 0.9, "description": description}} for text, track, description in rows]
    record(); print(json.dumps({{"hits": hits, "resources": []}}, ensure_ascii=False)); sys.exit(0)
if mode == "grandchild":
    child = subprocess.Popen(["/bin/sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    call["grandchild"] = child.pid
    record(); time.sleep(1); print(result); sys.exit(0)
record(); print(result); sys.exit(0)
'''


def fake_memu_codex(path: Path, control: Path, python: str = sys.executable) -> Path:
    control.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FAKE_MEMU_CODEX.format(python=python, control=str(control)))
    path.chmod(0o755)
    return path


def codex_shim(directory: Path, log: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    shim = directory / "codex"
    shim.write_text(f'#!/bin/sh\necho "codex $*" >> {str(log)!r}\nexit 0\n')
    shim.chmod(0o755)
    return shim


def fixture_hit(**overrides) -> dict:
    hit = dict(json.loads(HIT_FIXTURE.read_text(encoding="utf-8"))["hits"][0])
    hit.update(overrides)
    return hit


def hit_with_tag(track: str, name: str, text: str, rev: str = "b2a3a20", description: str = "A record", **overrides) -> dict:
    return fixture_hit(text=text, track=track, description=tagged(track, name, description, rev), **overrides)
