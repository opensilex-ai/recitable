#!/usr/bin/env python3
"""Verify a pinned evolve bundle, then run its own memsync in process."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

REFUSED = "evolve: FAIL modified-bundle"
EXIT_REFUSED = 2
UNSIGNED = ("files", "digest", "root")


def weekly(now: datetime, last_digest: datetime | None = None) -> bool:
    """The daily job also does the weekly work on Monday, or on any day once the last digest is 7 days old (a Mac that
    was off all Monday still gets its digest)."""
    return now.weekday() == 0 or last_digest is None or (now - last_digest).days >= 7


def last_digest(state_dir: Path) -> datetime | None:
    try:
        stamp = json.loads((state_dir / "evolve" / "digests" / "last.json").read_text())["time"]
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
    except (OSError, ValueError, KeyError, TypeError):
        return None


def bundle_digest(files: dict[str, bytes], settings: dict) -> str:
    """Use the capture bundle's digest recipe."""
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update(files[rel])
    signed = {key: value for key, value in settings.items() if key not in UNSIGNED}
    digest.update(
        b"settings\0"
        + json.dumps(signed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return digest.hexdigest()


def _safe_relpath(rel: object) -> bool:
    if not isinstance(rel, str) or not rel or "\0" in rel:
        return False
    path = Path(rel)
    return not path.is_absolute() and ".." not in path.parts and rel == path.as_posix()


def _tree(root: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        for name in filenames + [
            name for name in dirnames if (here / name).is_symlink()
        ]:
            found.append((here / name).relative_to(root).as_posix())
    return sorted(found)


def read_settings(bundle: Path) -> dict | None:
    try:
        if (bundle / "settings.json").is_symlink():
            return None
        data = json.loads((bundle / "settings.json").read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def verify(bundle: Path, settings: dict) -> str | None:
    listed = settings.get("files")
    digest = settings.get("digest")
    if (
        bundle.is_symlink()
        or not isinstance(listed, dict)
        or not isinstance(digest, str)
        or not digest
        or bundle.name != f"v-{digest}"
        or settings.get("root") != str(bundle)
    ):
        return REFUSED
    for key in ("state", "repo", "tool", "interpreter"):
        if not isinstance(settings.get(key), str) or not settings[key]:
            return REFUSED
    if settings.get("role") not in ("host", "scan"):
        return REFUSED

    contents = {}
    for rel, wanted in listed.items():
        if not _safe_relpath(rel) or rel == "settings.json" or not isinstance(wanted, str):
            return REFUSED
        path = bundle / rel
        try:
            if any(
                parent.is_symlink()
                for parent in (path, *path.parents)
                if parent != bundle and bundle in parent.parents
            ):
                return REFUSED
            data = path.read_bytes()
        except OSError:
            return REFUSED
        if hashlib.sha256(data).hexdigest() != wanted:
            return REFUSED
        contents[rel] = data
    if set(_tree(bundle)) != set(listed) | {"settings.json"}:
        return REFUSED
    if bundle_digest(contents, settings) != digest:
        return REFUSED
    return None


def _state_of(settings: dict | None) -> Path:
    if settings is not None:
        value = settings.get("state")
        if isinstance(value, str) and value:
            return Path(value)
    return Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()


def log(state_dir: Path, line: str) -> None:
    """Serialize append and retention; keep exactly the newest 1,000 lines."""
    try:
        root = state_dir / "evolve"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        fd = os.open(root / "agent.log", os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            os.fchmod(stream.fileno(), 0o600)
            lines = stream.read().splitlines()
            lines.append(" ".join(line.splitlines()).encode("utf-8"))
            stream.seek(0)
            stream.write(b"\n".join(lines[-1000:]) + b"\n")
            stream.truncate()
    except OSError:
        pass


def _exit_code(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    print(value, file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("mode", nargs="?", choices=("listen",))
    args = parser.parse_args(argv)
    bundle = args.bundle.absolute()
    settings = read_settings(bundle)
    reason = REFUSED if settings is None else verify(bundle, settings)
    if reason is not None:
        log(_state_of(settings), reason)
        print(reason, file=sys.stderr)
        return EXIT_REFUSED

    state_dir = _state_of(settings)
    os.environ["MEMSYNC_STATE"] = str(state_dir)
    sys.path.insert(0, str(bundle))
    now = datetime.now().astimezone()
    try:
        import memsync

        origin = Path(memsync.__file__).resolve()
        if bundle.resolve() not in origin.parents:
            line = "evolve: FAIL bundle-import"
            log(state_dir, line)
            print(line, file=sys.stderr)
            return EXIT_REFUSED
        from memsync.__main__ import main as memsync_main

        try:
            command_args = (
                ["evolve", "listen"]
                if args.mode == "listen"
                else ["evolve", "run"] + (["--weekly"] if weekly(now, last_digest(state_dir)) else [])
            )
            code = _exit_code(memsync_main(command_args))
        except SystemExit as error:
            code = _exit_code(error.code)
    except Exception as error:
        line = f"evolve: FAIL runner {type(error).__name__}: {error}"
        log(state_dir, line)
        print(line, file=sys.stderr)
        return 1

    if args.mode == "listen":
        log(state_dir, f"evolve: listener exited {code}")
    else:
        outcome = "OK" if code == 0 else f"FAIL exit={code}"
        log(state_dir, f"{now.isoformat()} evolve: {outcome}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
