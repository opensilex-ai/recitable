"""Shared pieces for the C2 capture retest probes.

The scripts in this directory are measurement aids, not shipped memsync code.  They keep
three things in one place so every entry point behaves the same way:

* the preconditions from the plan (capture agent off, real capture run-lock free,
  the arm state under the C2 root and the arm's fixed port);
* a count-only printer and a top-level handler that never prints an exception
  message (a message can quote transcript text);
* small JSON/file helpers with 0700 directories and 0600 files.

No function here searches, opens or prints a transcript.  The only real session text
this package handles is copied into the C2 root by freeze.py and read by the arm and
report code; tests use the synthetic fixture instead.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

REPO = Path(__file__).resolve().parents[2]
PROBES = Path(__file__).resolve().parent
HOME = Path.home()
C2_ROOT = HOME / ".memu" / "silex-c2"
CAPTURE_ROOT = HOME / ".memu" / "silex" / "capture"
FROZEN = C2_ROOT / "frozen"
PORT = 11988
LABEL = "ai.opensilex.silex-memory.capture"
DIR_MODE = 0o700
FILE_MODE = 0o600


class C2Error(RuntimeError):
    """A precondition or a measurement invariant failed; the message is a fixed label."""


class JudgeTimeout(C2Error):
    """A judge batch timed out: one retry, then the run fails. Defined here so judge.py run as
    __main__ and the Bedrock runner raise and catch the same class."""


_COUNT_PREFIXES = ("capture: ok;", "capture: budget;", "snapshot ", "arm ", "frozen:", "judge:", "report:")


def out(line: str) -> None:
    """The count-only printer used by the scripts and by run_capture's `out` callback.

    run_capture's failure line carries an exception message; it is deliberately dropped
    here so a message can never carry turn text.  The top-level handler still reports
    the exception type and location.
    """
    if line.startswith("capture: FAIL"):
        print("capture: FAIL", flush=True)
        return
    if line.startswith(_COUNT_PREFIXES):
        print(line, flush=True)


def top_level(fn: Callable[[], int]) -> int:
    """Run one script body, printing only the exception type and file:line on failure."""
    try:
        return int(fn())
    except SystemExit:
        raise
    except KeyboardInterrupt:
        raise
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        where = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "?"
        print(f"FAIL {type(error).__name__} {where}", flush=True)
        return 1


def _launchctl_list() -> str:
    proc = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise C2Error("launchctl")
    return proc.stdout


def _run_lock_free(path: Path) -> None:
    if not path.exists():
        return
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise C2Error("capture-lock-busy") from None
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def code_identity(repo: Path | None = None) -> str:
    """The implementation identity: the tree hashes of probes and memsync (which holds bin and config since A3).

    HEAD moves when the planner commits count reports under logs/; these paths do
    not, so a docs-only commit must not invalidate a measurement.
    """
    repo = Path(repo or REPO)
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD:probes", "HEAD:memsync",
                           "HEAD:tests/realhome_guard.py"],
                          capture_output=True)
    if proc.returncode != 0:
        raise C2Error("git-code-identity")
    return hashlib.sha256(proc.stdout).hexdigest()


def git_provenance(repo: Path | None = None, check: bool = True) -> dict[str, Any]:
    """The one clean-tree check plus commit and code-identity records."""
    repo = Path(repo or REPO)
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v1", "--untracked-files=all"],
                            capture_output=True, text=True)
    if status.returncode != 0:
        raise C2Error("git-status")
    commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True)
    if commit.returncode != 0:
        raise C2Error("git-head")
    dirty = bool(status.stdout.strip())
    if check and dirty:
        raise C2Error("dirty-tree")
    return {"commit": commit.stdout.strip(), "dirty": dirty, "code_identity": code_identity(repo)}


def validate_recall(path: Path) -> list[dict]:
    """A completed recall set: exactly 20 unique, non-empty facts."""
    data = read_json(path)
    facts = data.get("facts") if isinstance(data, dict) else None
    if not isinstance(facts, list) or len(facts) != 20:
        raise C2Error("recall-not-complete")
    ids: set[str] = set()
    for fact in facts:
        if not isinstance(fact, dict):
            raise C2Error("recall-fact")
        fid = fact.get("id")
        text = fact.get("fact")
        if not isinstance(fid, str) or not fid or not isinstance(text, str) or not text.strip() or fid in ids:
            raise C2Error("recall-fact")
        ids.add(fid)
    return facts


def file_pins(c2_root: Path, frozen: Path | None = None) -> dict[str, str]:
    """The three input identities every C2 arm must share."""
    c2_root = Path(c2_root)
    frozen = Path(frozen or (c2_root / "frozen"))
    paths = {"recall_sha256": c2_root / "recall.json",
             "allowlist_sha256": c2_root / "allowlist.json",
             "manifest_sha256": frozen / "manifest.json"}
    pins = {}
    for key, path in paths.items():
        if not path.is_file():
            raise C2Error(f"pin-missing:{key}")
        pins[key] = sha256_file(path)
    return pins


def check_pins(c2_root: Path, arms: Iterable[str] | None = None, frozen: Path | None = None,
               code_identity: str | None = None) -> dict[str, str]:
    """Require completed recall and one pin set across every existing arm."""
    c2_root = Path(c2_root)
    validate_recall(c2_root / "recall.json")
    pins = file_pins(c2_root, frozen)
    recall = read_json(c2_root / "recall.json", {})
    if isinstance(recall, dict) and "allowlist_sha256" in recall:
        if recall.get("allowlist_sha256") != pins["allowlist_sha256"]:
            raise C2Error("recall-allowlist-mismatch")
    if arms is None:
        metas = sorted(Path(c2_root).glob("arm-*/meta.json"))
        arm_names = [path.parent.name[4:] for path in metas]
    else:
        arm_names = list(arms)
    for arm in arm_names:
        meta = read_json(arm_dir(c2_root, arm) / "meta.json")
        if not isinstance(meta, dict):
            raise C2Error("arm-meta-missing")
        guard = read_json(arm_dir(c2_root, arm) / "guard.json", {})
        if (meta.get("guard") != "ok"
                or (isinstance(guard, dict) and guard.get("guard") not in (None, "ok"))):
            raise C2Error("arm-guard-not-ok")
        if code_identity is not None and meta.get("code_identity") != code_identity:
            raise C2Error("arm-code-mismatch")
        if meta.get("pins") != pins:
            raise C2Error("arm-pins-mismatch")
    return pins


def preconditions(c2_root: Path = C2_ROOT, capture_root: Path = CAPTURE_ROOT,
                  launchctl_list: Callable[[], str] | None = None, repo: Path | None = None,
                  check_clean: bool = True) -> dict[str, Any]:
    """The plan's preconditions plus the shared provenance check."""
    c2_root = Path(c2_root)
    capture_root = Path(capture_root)
    provenance = git_provenance(repo, check=check_clean)
    if c2_root.resolve() == REPO.resolve() or REPO.resolve() in c2_root.resolve().parents:
        raise C2Error("c2-root-in-repo")
    output = (launchctl_list or _launchctl_list)()
    if LABEL in output:
        raise C2Error("capture-agent-loaded")
    _run_lock_free(capture_root / "run.lock")
    if not c2_root.exists():
        return provenance
    for lock in c2_root.glob("arm-*/capture/run.lock"):
        _run_lock_free(lock)
    # The C2 root may exist; it must not be a symlink out of the intended tree.
    if c2_root.is_symlink():
        raise C2Error("c2-root-symlink")
    return provenance


def arm_dir(c2_root: Path, arm: str) -> Path:
    return Path(c2_root) / f"arm-{arm}"


def arm_settings(c2_root: Path, arm: str) -> Any:
    """The default capture settings with this arm's state and the fixed C2 port."""
    from memsync import __main__ as memsync_main
    from memsync.capture import state

    interpreter = str(Path(memsync_main.memu_binary()).resolve().parent / "python")
    # An arm writes no records: repo feeds only the state location check and the sandbox denies, so it needs no store.
    tool = memsync_main.TOOL
    settings = state.default_settings(tool, arm_dir(c2_root, arm), tool, interpreter, tool=tool)
    return state.Settings(**{**settings.__dict__, "port": PORT})


def assert_arm(settings: Any, c2_root: Path) -> None:
    from memsync.capture import state

    if int(settings.port) != PORT:
        raise C2Error("arm-port")
    state_path = Path(settings.state).resolve()
    root = Path(c2_root).resolve()
    if state_path != root and root not in state_path.parents:
        raise C2Error("arm-state-outside-c2")
    layout = state.layout(settings.state, settings.repo)
    if root not in layout.root.parents and layout.root != root:
        raise C2Error("arm-layout-outside-c2")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_bytes())
    except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError, UnicodeDecodeError):
        return default


def ensure_private_dir(path: Path, root: Path | None = None) -> Path:
    """Create missing ancestors at 0700 and chmod every existing level under root."""
    path = Path(path)
    if root is not None:
        root = Path(root)
        if path != root and root not in path.parents:
            raise C2Error("private-dir-outside-root")
        levels = []
        current = path
        while True:
            levels.append(current)
            if current == root:
                break
            current = current.parent
        for level in reversed(levels):
            existed = level.exists()
            level.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
            # A pre-existing root (for example ~/.memu) is not ours to chmod.
            if existed and level == root:
                continue
            os.chmod(level, DIR_MODE)
        return path
    levels = []
    current = path
    while not current.exists():
        levels.append(current)
        current = current.parent
    if current == path:
        levels.append(current)
    for level in reversed(levels):
        level.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        os.chmod(level, DIR_MODE)
    return path


def write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, FILE_MODE)


def write_json(path: Path, value: Any) -> None:
    write_bytes(path, (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode("utf-8"))


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def copy_private(src: Path, dst: Path) -> None:
    src = Path(src)
    dst = Path(dst)
    ensure_private_dir(dst.parent)
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    try:
        os.write(fd, src.read_bytes())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(dst, FILE_MODE)


def load_allowlist(path: Path) -> list[str]:
    path = Path(path)
    if path.is_dir():
        path = path / "allowlist.json"
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("tkeys"), list):
        raise C2Error("allowlist")
    tkeys = [str(t) for t in data["tkeys"] if isinstance(t, str)]
    if not tkeys:
        raise C2Error("allowlist-empty")
    return tkeys


def load_markers(path: Path) -> list[re.Pattern[str]]:
    patterns = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(re.compile(line, re.MULTILINE))
    if not patterns:
        raise C2Error("markers-empty")
    return patterns


def load_patterns(path: Path) -> list[re.Pattern[str]]:
    patterns = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(re.compile(line, re.IGNORECASE))
    if not patterns:
        raise C2Error("patterns-empty")
    return patterns


def target_rel(tkey: str, skey: str, name: str) -> str:
    return f"snapshots/{tkey}/{skey}/{name}"


def snapshot_rel(tkey: str, skey: str) -> str:
    return f"snapshots/{tkey}/{skey}"


@contextmanager
def noop_guard() -> Iterator[None]:
    yield


def realhome_fingerprint() -> dict[str, str]:
    """The plan's real-host guard; tests pass a fake or run under --fake."""
    from tests import realhome_guard

    return realhome_guard.fingerprint()


def assert_realhome_unchanged(before: dict[str, str], after: dict[str, str] | None = None) -> None:
    after = realhome_fingerprint() if after is None else after
    if before != after:
        raise C2Error("realhome-changed")
