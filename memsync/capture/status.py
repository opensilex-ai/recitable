"""The capture section of `memsync status`: the agent, its bundle, the last run, and the state that run left.

Every line starts with `capture `, and any FAIL decides the command's exit code exactly as a Codex line does, so this
returns a `codex_status.Report` with capture's prefix. Status only reads: it takes no lock, writes nothing under the
state directory, starts no process except the `launchctl print` that tells whether the agent is loaded, and reads no
transcript — only capture's own state files, the bundle's files and, to tell whether the bundle is current, the tool's
source files.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import time
from pathlib import Path

from .. import PACKAGE, MemsyncError, codex_status, command
from . import state

LABEL = "ai.opensilex.silex-memory.capture"
PLIST = Path("Library") / "LaunchAgents" / f"{LABEL}.plist"
DEFAULT_LAUNCHCTL = "/bin/launchctl"
LAUNCHCTL_TIMEOUT = 15


class Report(codex_status.Report):
    """A `codex_status.Report` whose lines carry capture's prefix; `failed` and the exit rule are inherited."""

    def ok(self, label: str, detail: str) -> None:
        self.lines.append(f"capture {label}: {detail}")

    def warn(self, label: str, detail: str) -> None:
        self.lines.append(f"capture {label}: WARN {detail}")

    def fail(self, label: str, detail: str) -> None:
        self.failed = True
        self.lines.append(f"capture {label}: FAIL {detail}")


def _launchctl(launchctl: str | None) -> str:
    return launchctl or os.environ.get("SILEX_MEMORY_LAUNCHCTL") or DEFAULT_LAUNCHCTL


def _sha(path: Path) -> str | None:
    """The file's SHA-256, or None when it is missing, unreadable or not a regular file."""
    try:
        if not path.is_file():
            return None
        return state.sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _safe_relpath(rel: str) -> bool:
    """A listed path must stay inside the bundle: relative, non-empty and without `..` or a NUL."""
    path = Path(rel)
    return bool(rel) and "\0" not in rel and not path.is_absolute() and ".." not in path.parts


def _files(root: Path) -> list[str]:
    """Every file under root, as relative POSIX paths, sorted; a symlinked directory is an entry, not a way in."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        for name in filenames + [name for name in dirnames if (here / name).is_symlink()]:
            found.append((here / name).relative_to(root).as_posix())
    return sorted(found)


def _plist(path: Path) -> dict | None:
    try:
        data = plistlib.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _bundle_of(runner: Path, agents: Path) -> Path | None:
    """The `v-*` bundle under `agents` whose runner this is, at the current or the pre-A3 runner path; else None."""
    for runner_dir in (state.RUNNER_DIR, state.LEGACY_RUNNER_DIR):
        depth = len(runner_dir.parts)
        if len(runner.parents) <= depth:
            continue
        bundle = runner.parents[depth]
        if (runner.name == "capture_run.py" and runner.parent == bundle / runner_dir and bundle.parent == agents
                and bundle.name.startswith("v-")):
            return bundle
    return None


def plist_bundle(data: dict, root: Path) -> Path | None:
    """The bundle the plist runs, when its command is exactly the installer's `<interpreter> -I -B
    <root>/agent/v-*/memsync/bin/capture_run.py --quiet` (or a pre-A3 bundle's `bin/capture_run.py`), with the
    interpreter the bundle's signed settings name; else None.

    The installer reuses an identical older bundle, so the plist, not a directory's mtime, says which one runs.
    """
    arguments = data.get("ProgramArguments")
    if not isinstance(arguments, list) or len(arguments) != 5 or not all(isinstance(a, str) for a in arguments):
        return None
    if arguments[1:3] != ["-I", "-B"] or arguments[4] != "--quiet":
        return None
    runner = Path(os.path.normpath(arguments[3]))
    bundle = _bundle_of(runner, root / "agent")
    if bundle is None or not bundle.is_dir():
        return None
    settings = state.read_json(bundle / "settings.json")
    if not isinstance(settings, dict) or settings.get("interpreter") != arguments[0]:
        return None
    return bundle


def _loaded(launchctl: str) -> tuple[bool, str]:
    """Whether launchd has the job loaded, from `launchctl print gui/<uid>/<label>`, with the reason when it does not."""
    target = f"gui/{os.getuid()}/{LABEL}"
    try:
        proc = subprocess.run([launchctl, "print", target], capture_output=True, timeout=LAUNCHCTL_TIMEOUT)
    except FileNotFoundError:
        return False, f"{launchctl} not found"
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"{launchctl} print {target} failed ({error.__class__.__name__})"
    if proc.returncode == 0:
        return True, ""
    text = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
    reason = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return False, reason or f"{target} not loaded (exit {proc.returncode})"


def agent_line(report: Report, plist: Path, root: Path, launchctl: str) -> None:
    if not plist.is_file():
        report.ok("agent", "not installed")
        return
    data = _plist(plist)
    if data is None:
        report.fail("agent", f"plist differs: {plist} is unreadable")
        return
    if plist_bundle(data, root) is None:
        report.fail("agent", f"plist differs: {plist} runs {data.get('ProgramArguments')!r}, not the installer's command "
                             f"for a bundle under {root / 'agent'}")
        return
    interpreter = Path(data["ProgramArguments"][0])
    if not interpreter.is_file():
        report.fail("agent", f"interpreter missing: {interpreter}, so capture never runs; run: {command()} setup --capture")
        return
    loaded, why = _loaded(launchctl)
    if loaded:
        report.ok("agent", "loaded")
    else:
        report.fail("agent", f"not loaded: the plist is there but launchd has no such job ({why}), so capture never runs; "
                             f"run: launchctl bootstrap gui/{os.getuid()} {plist}")


def repo_files(repo: Path) -> dict[str, str] | None:
    """The files the installer would copy from this tool now, each with its SHA-256, or None when one is unreadable.

    The digest itself is the installer's business; comparing this mapping with the bundle's `files` mapping tests the
    same thing without restating the digest recipe: two file sets hash alike only when their paths and bytes agree.
    """
    try:
        return {rel: state.sha256_bytes(data) for rel, data in state.bundle_files(repo).items()}
    except OSError:
        return None


def _runner():
    """The memsync/bin/capture_run.py shipped with this code: status applies the same verification the agent's run applies."""
    import importlib.util

    path = PACKAGE / "bin" / "capture_run.py"
    spec = importlib.util.spec_from_file_location("capture_run_for_status", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bundle_line(report: Report, plist: Path, root: Path, source: Path) -> None:
    data = _plist(plist)
    bundle = plist_bundle(data, root) if data is not None else None
    if bundle is None:
        report.fail("bundle", f"the plist names no bundle under {root / 'agent'}")
        return
    record = state.read_json(bundle / "settings.json")
    listed = record.get("files") if isinstance(record, dict) else None
    if not isinstance(listed, dict):
        report.fail("bundle", f"modified: settings.json in {bundle.name} is missing or unreadable")
        return
    problems = []
    for rel in sorted(listed):
        digest = listed[rel]
        if not _safe_relpath(rel) or not isinstance(digest, str):
            problems.append(f"bad entry {rel!r}")
        elif _sha(bundle / rel) != digest:
            problems.append(f"{rel} differs from settings.json")
    if problems:
        report.fail("bundle", "modified: " + "; ".join(problems))
        return
    unlisted = [rel for rel in _files(bundle) if rel != "settings.json" and rel not in listed]
    if unlisted:
        report.fail("bundle", "modified: unlisted " + ", ".join(unlisted))
        return
    if _runner().verify(bundle.resolve(), record) is not None:
        report.fail("bundle", f"modified: {bundle.name} fails the runner's own verification (digest, signed settings or root)")
        return
    if repo_files(source) != listed:
        report.warn("bundle", f"differs from the tool's source; run: {command()} setup --capture")
    else:
        report.ok("bundle", bundle.name)


def _stamp(data: dict) -> str:
    for key in ("started", "ended"):
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
    return "unknown"


def _counts(data: dict) -> str:
    counts = data.get("counts")
    if not isinstance(counts, dict) or not counts:
        return "counts: none"
    return "counts: " + ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))


FORMAT_BREAK_SNAPSHOTS = 2
STALE_RUNNING_SECONDS = 3600


def last_run_line(report: Report, lay: state.Layout, installed: bool) -> None:
    data = state.read_json(lay.last_run)
    if not isinstance(data, dict):
        report.ok("last run", "never")
        return
    outcome = data.get("outcome")
    outcome = outcome if isinstance(outcome, str) and outcome else "unknown"
    detail = f"{_stamp(data)} {outcome} {_counts(data)}"
    started = data.get("started")
    if installed and outcome.startswith("FAIL"):
        report.fail("last run", detail)
    elif outcome == "running" and isinstance(started, (int, float)) and time.time() - started > STALE_RUNNING_SECONDS:
        report.warn("last run", f"{detail}; it never recorded an end (killed, or its last write timed out); the next run "
                                f"continues where it stopped")
    else:
        report.ok("last run", detail)
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    new, turns = counts.get("new_snapshots", 0), counts.get("projected_turns", 0)
    if isinstance(new, int) and isinstance(turns, int) and new >= FORMAT_BREAK_SNAPSHOTS and turns == 0:
        # Plan R5: one empty snapshot can be a metadata-only append; several with no turn at all is the signature of a
        # transcript format the projection no longer understands.
        report.fail("projection", f"the last run read {new} new snapshots and projected no turn from any of them; Claude Code "
                                  f"or Codex may have changed their transcript format, so capture is reading nothing")


def snapshots_line(report: Report, lay: state.Layout) -> None:
    unfinished = state.snapshots_in(lay, "unfinished")
    quarantined = state.snapshots_in(lay, "quarantined")
    detail = f"{len(unfinished)} unfinished, {len(quarantined)} quarantined"
    if not quarantined:
        report.ok("snapshots", detail)
        return
    commands = "; ".join(f"{command()} capture --retry {skey}, or {command()} capture --discard {skey}" for _, skey in quarantined)
    report.fail("snapshots", f"{detail}; {commands}")


def inbox_line(report: Report, lay: state.Layout) -> None:
    report.ok("inbox", f"{len(state.pending(lay))} pending")


def intents_line(report: Report, lay: state.Layout, now: float) -> None:
    from . import cli

    stale = list(cli.stale_intents(lay, now))
    if not stale:
        report.ok("intents", "none")
        return
    minutes = cli.INTENT_STALE_SECONDS // 60
    parts = []
    for intent in stale:
        key = intent.relpath[:-3] if intent.relpath.endswith(".md") else intent.relpath
        parts.append(f"{intent.id} older than {minutes} minutes: {command()} inbox accept {intent.id} | "
                     f"{command()} forget {key}, then {command()} inbox abandon {intent.id}")
    report.fail("intents", "; ".join(parts))


def unreadable_line(report: Report, lay: state.Layout) -> None:
    keys = sorted(lay.cursors.glob("*.json")) if lay.cursors.is_dir() else ()
    ranges = files = 0
    for path in keys:
        cursor = state.read_cursor(lay, path.stem)
        if cursor is not None and cursor.unreadable:
            ranges += len(cursor.unreadable)
            files += 1
    report.ok("unreadable", f"{ranges} in {files} transcripts")


def modes_line(report: Report, lay: state.Layout) -> None:
    loose = state.loose_modes(lay)
    if loose:
        report.fail("state modes", f"{len(loose)} paths readable by others")
    else:
        report.ok("state modes", "ok")


def location_line(report: Report, settings: state.Settings) -> None:
    try:
        state.layout(settings.state, settings.repo)
    except MemsyncError:
        report.fail("state location", "inside the repo")
    else:
        report.ok("state location", "ok")


def exclude_line(report: Report, state_dir: Path, home: Path) -> None:
    """The projects capture, evolve and seed skip; silent when no exclusion file exists."""
    from . import exclude

    if not os.path.lexists(state_dir / exclude.FILE_NAME):
        return
    try:
        exclusions = exclude.for_state(state_dir, home)
    except MemsyncError as error:
        report.fail("exclude", str(error))
        return
    count = f"{len(exclusions.patterns)} pattern(s)"
    missing = exclusions.missing()
    if missing:
        report.warn("exclude", f"{count}; not on disk: {', '.join(missing)}")
    else:
        report.ok("exclude", count)


def run(settings: state.Settings, home: Path, now: float, launchctl: str | None = None) -> codex_status.Report:
    """Every capture line for `memsync status`, in the documented order; "not set up" alone when capture has no state.

    `now` is the clock for intent age, so a test can age an intent without sleeping. `launchctl` overrides the
    SILEX_MEMORY_LAUNCHCTL default, so a test can answer the `launchctl print` without touching the real launchd.
    """
    report = Report()
    exclude_line(report, settings.state, home)
    root = (settings.state / "capture").resolve()
    if not root.is_dir():
        report.lines.append("capture: not set up")
        return report
    lay = state.Layout(root)
    plist = home / PLIST
    installed = plist.is_file()
    agent_line(report, plist, root, _launchctl(launchctl))
    if installed:
        bundle_line(report, plist, root, settings.root)
    last_run_line(report, lay, installed)
    snapshots_line(report, lay)
    inbox_line(report, lay)
    intents_line(report, lay, now)
    unreadable_line(report, lay)
    modes_line(report, lay)
    location_line(report, settings)
    return report
