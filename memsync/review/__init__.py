"""Review state under <state>/review: the layout, private writes, and the verdict records.

The review tree is a sibling of capture's (<state>/capture), so capture's lock, sweep and mode pass never walk it.
Writes here are atomic and private; the caller decides when the shared `review.lock` is needed (plan: Locks).
Each verdict file carries `kind`, because `Expired` and `NoEvidence` have the same fields.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DIR_MODE = 0o700
FILE_MODE = 0o600
TMP_MARK = ".tmp-"


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def verdicts(self) -> Path:
        return self.root / "verdicts"

    @property
    def seen(self) -> Path:
        return self.root / "seen"

    @property
    def digests(self) -> Path:
        return self.root / "digests"

    @property
    def claims(self) -> Path:
        return self.root / "claims"

    @property
    def queue(self) -> Path:
        return self.root / "queue"

    @property
    def done(self) -> Path:
        return self.root / "done"

    @property
    def judge_runs(self) -> Path:
        return self.root / "judge"

    @property
    def codex_home(self) -> Path:
        return self.root / "codex-home"

    @property
    def open_index(self) -> Path:
        return self.root / "open.json"

    @property
    def lock(self) -> Path:
        return self.root / "review.lock"

    @property
    def daily_lock(self) -> Path:
        return self.root / "daily.lock"

    @property
    def rebuild_failed(self) -> Path:
        return self.root / "rebuild-failed.json"

    @property
    def rebuild_pending(self) -> Path:
        return self.root / "rebuild-pending"

    @property
    def card_lock(self) -> Path:
        return self.root / "card.lock"

    @property
    def capture(self) -> Path:
        return self.root.parent / "capture"

    def verdict(self, key: str) -> Path:
        return self.verdicts / f"{key}.json"

    def seen_file(self, cid: str) -> Path:
        return self.seen / f"{cid}.json"

    def digest(self, identifier: str) -> Path:
        return self.digests / f"{identifier}.json"

    def claim(self, event_id: str) -> Path:
        return self.claims / f"{event_id}.json"

    def queue_file(self, event_id: str) -> Path:
        return self.queue / f"{event_id}.json"

    def done_file(self, event_id: str) -> Path:
        return self.done / f"{event_id}.json"


def layout(state_dir: Path) -> Layout:
    """The review layout under a memsync state directory (the one that holds capture/)."""
    return Layout(root=Path(state_dir) / "review")


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o777 != DIR_MODE:
        path.chmod(DIR_MODE)
    return path


def dumps(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode()


def read_json(path: Path) -> Any | None:
    """The parsed file, or None when it is missing or does not parse (a torn or foreign file is not state)."""
    try:
        return json.loads(Path(path).read_bytes())
    except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def write_all(fd: int, data: bytes) -> None:
    """os.write can take fewer bytes than given; a file is only whole when every byte was written."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _temp_for(path: Path) -> Path:
    return path.with_name(f".{path.name}{TMP_MARK}{os.getpid()}-{secrets.token_hex(4)}")


def _write_temp(path: Path, data: bytes) -> Path:
    ensure_private_dir(path.parent)
    temp = _temp_for(path)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    return temp


def write_json(path: Path, value: Any) -> None:
    """Replace the file atomically with 0600 bytes."""
    path = Path(path)
    temp = _write_temp(path, dumps(value))
    try:
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_json_once(path: Path, value: Any) -> bool:
    """Create the file atomically and only once; False when it already exists."""
    path = Path(path)
    temp = _write_temp(path, dumps(value))
    try:
        os.link(temp, path)
        return True
    except FileExistsError:
        return False
    finally:
        temp.unlink(missing_ok=True)
