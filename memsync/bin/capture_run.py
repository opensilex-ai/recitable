#!/usr/bin/env python3
"""Run one capture from the installed bundle, but only after the bundle proves it is unmodified (plan: Automation).

Standard library only until the verification passes. The bundle is `parents[2]` of this file (`memsync/bin/`); `settings.json` there
holds the digest of every copied file and the `files` mapping. This script recomputes both, requires the digest to
equal settings.json's `digest` and the directory name `v-<digest>`, and refuses (exit 2, one line appended to
`<state>/capture/agent.log`) on any mismatch or on any file in the bundle, other than settings.json, that the mapping
does not list. Only then does it put the bundle root first on sys.path (F13: `-I` does not), import the bundle's own
memsync, assert that this is the module it got, and run `memsync capture --quiet` through the code in the bundle.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

REFUSED = "capture: FAIL modified-bundle"
EXIT_REFUSED = 2


UNSIGNED = ("files", "digest", "root")


def bundle_digest(files: dict[str, bytes], settings: dict) -> str:
    """SHA-256 over the sorted (relative path, bytes) of the copied files, then every settings field but the
    unsigned ones: `files` and `digest` are derived from it, and `root` names the bundle, which is bound at run time."""
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update(files[rel])
    signed = {key: value for key, value in settings.items() if key not in UNSIGNED}
    digest.update(b"settings\0" + json.dumps(signed, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def _safe_relpath(rel: object) -> bool:
    """A listed path must stay inside the bundle: relative, non-empty and without `..` or a NUL."""
    if not isinstance(rel, str) or not rel or "\0" in rel:
        return False
    path = Path(rel)
    return not path.is_absolute() and ".." not in path.parts


def _tree(root: Path) -> list[str]:
    """Every file under root as a relative POSIX path, sorted; a symlinked directory is an entry, not a way in."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        for name in filenames + [name for name in dirnames if (here / name).is_symlink()]:
            found.append((here / name).relative_to(root).as_posix())
    return sorted(found)


def _state_of(settings: object) -> Path:
    """The state directory to log a refusal to: settings' own, else MEMSYNC_STATE, else the default."""
    if isinstance(settings, dict):
        value = settings.get("state")
        if isinstance(value, str) and value:
            return Path(value)
    return Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()


def log(state_dir: Path, line: str) -> None:
    """agent.log is a log, not state: one O_APPEND write, outside any lock."""
    try:
        root = state_dir / "capture"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        fd = os.open(root / "agent.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def read_settings(bundle: Path) -> dict | None:
    try:
        data = json.loads((bundle / "settings.json").read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def verify(bundle: Path, settings: dict) -> str | None:
    """The refusal reason, or None when the bundle holds exactly the listed files and the recorded digest."""
    listed = settings.get("files")
    digest = settings.get("digest")
    if not isinstance(listed, dict) or not isinstance(digest, str) or not digest:
        return REFUSED
    if bundle.name != f"v-{digest}" or settings.get("root") != str(bundle):
        return REFUSED
    contents: dict[str, bytes] = {}
    for rel, wanted in listed.items():
        if not _safe_relpath(rel) or not isinstance(wanted, str):
            return REFUSED
        try:
            data = (bundle / rel).read_bytes()
        except OSError:
            return REFUSED
        if hashlib.sha256(data).hexdigest() != wanted:
            return REFUSED
        contents[rel] = data
    if bundle_digest(contents, settings) != digest:
        return REFUSED
    for rel in _tree(bundle):
        if rel != "settings.json" and rel not in listed:
            return REFUSED
    return None


def main(argv: list[str]) -> int:
    bundle = Path(__file__).resolve().parents[2]
    settings = read_settings(bundle)
    reason = REFUSED if settings is None else verify(bundle, settings)
    if reason is not None:
        log(_state_of(settings), reason)
        print(reason, file=sys.stderr)
        return EXIT_REFUSED
    sys.path.insert(0, str(bundle))
    import memsync

    from memsync.capture import cli, state

    origin = Path(memsync.__file__).resolve()
    if bundle not in origin.parents:
        line = "capture: FAIL bundle-import"
        log(_state_of(settings), line)
        print(line, file=sys.stderr)
        return EXIT_REFUSED
    parser = argparse.ArgumentParser(prog="capture_run.py")
    sub = parser.add_subparsers(dest="command", required=True)
    cli.add_parsers(sub)
    args = parser.parse_args(["capture", "--quiet", *argv])
    return cli.capture_command(args, state.Settings.from_json(settings))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
