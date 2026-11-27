#!/usr/bin/env python3
"""Run a review agent from the installed bundle, but only after the bundle proves it is unmodified (plan: Running code).

The bundle is `parents[2]` of this file and is verified with the capture runner's recipe (`capture_run.py` beside this file,
which the bundle ships): every file listed in settings.json, nothing unlisted, the digest and the `v-<digest>` name. Only
then does the bundle's own memsync run, with MEMSYNC_STATE taken from settings.json:

  review_run.py daily    one review day (`memsync review run --settings <bundle>/settings.json`)
  review_run.py listen   the listener (`memsync review listen`)

A refusal exits 2 and appends one line to `<state>/review/agent.log`.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

REFUSED = "review: FAIL modified-bundle"
EXIT_REFUSED = 2
COMMANDS = ("daily", "listen")


def _capture_runner():
    spec = importlib.util.spec_from_file_location("capture_run", Path(__file__).resolve().parent / "capture_run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def default_state() -> Path:
    return Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()


def log(state_dir: Path, line: str) -> None:
    try:
        root = state_dir / "review"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root / "agent.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def refuse(state_dir: Path, line: str) -> int:
    log(state_dir, line)
    print(line, file=sys.stderr)
    return EXIT_REFUSED


def main(argv: list[str]) -> int:
    bundle = Path(__file__).resolve().parents[2]
    try:
        runner = _capture_runner()
    except (OSError, ImportError, AttributeError):
        return refuse(default_state(), REFUSED)
    settings = runner.read_settings(bundle)
    if settings is None:
        return refuse(default_state(), REFUSED)
    state_dir = runner._state_of(settings)
    if runner.verify(bundle, settings) is not None:
        return refuse(state_dir, REFUSED)
    if len(argv) != 1 or argv[0] not in COMMANDS:
        return refuse(state_dir, f"review: FAIL usage: review_run.py {'|'.join(COMMANDS)}")
    os.environ["MEMSYNC_STATE"] = str(state_dir)
    sys.path.insert(0, str(bundle))
    import memsync

    if bundle not in Path(memsync.__file__).resolve().parents:
        return refuse(state_dir, "review: FAIL bundle-import")
    from memsync import __main__ as cli

    if argv[0] == "daily":
        return cli.main(["review", "run", "--settings", str(bundle / "settings.json")])
    return cli.main(["review", "listen"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
