#!/usr/bin/env python3
"""Run the C1 cells: S (skill) and H (pushed hook), 3 replicates, <=2 at a time.

Every cell is a real `claude` under `sandbox-exec -f probes/c1/claude.sb`, with an
`env -i` whitelist and the task prompt on stdin.  The subprocess call is isolated in
`invoke`, which tests replace; no test starts Claude.  A stop violation cancels queued
cells and kills the process groups of active cells.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO))

import guard  # noqa: E402
import score  # noqa: E402

CONDITIONS = ("S", "H")
REPS = (0, 1, 2)
TIMEOUT = 300
MAX_WORKERS = 2
DEFAULT_SEED = 20261104
NONCE_RE = re.compile(r"^[a-z0-9]{4,16}$")
TASKS_PATH = REPO / "probes" / "c1" / "tasks.json"
CLAUDE_SB = REPO / "probes" / "c1" / "claude.sb"
CLAUDE_VERSION_RE = re.compile(r'/\.local/share/claude/versions/([^")\s]+)')

_ACTIVE_LOCK = threading.Lock()
_ACTIVE: dict[int, subprocess.Popen] = {}


@dataclass(frozen=True)
class Cell:
    task: str
    kind: str
    cond: str
    rep: int
    record: str | None
    prompt: str = ""
    extra_allowed: tuple[str, ...] = ()
    extra_dirs: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.task}-{self.cond}-{self.rep}"


@dataclass(frozen=True)
class InvokeResult:
    rc: int | None
    timeout: bool = False
    killed: bool = False


class StopRun(RuntimeError):
    def __init__(self, reason: str, cell: Cell, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.cell = cell
        self.detail = detail


def validate_nonce(nonce: str) -> str:
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise ValueError("nonce must match [a-z0-9]{4,16}")
    return nonce


def provenance(repo: Path | None = None) -> dict[str, Any]:
    from probes.c2 import common as c2common

    return c2common.git_provenance(Path(repo or REPO), check=True)


def load_tasks(path: Path = TASKS_PATH) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["tasks"]


def all_cells(tasks: list[dict], nonce: str = "testnonce") -> list[Cell]:
    cells = []
    for task in tasks:
        prompt = task["prompt"].replace("{nonce}", nonce)
        for cond in CONDITIONS:
            for rep in REPS:
                cells.append(Cell(task["id"], task["kind"], cond, rep, task.get("record"), prompt))
    return cells


def select_cells(cells: list[Cell], wanted: str | None) -> list[Cell]:
    if not wanted:
        return list(cells)
    ids = [part.strip() for part in wanted.replace(",", " ").split() if part.strip()]
    by_id = {cell.id: cell for cell in cells}
    unknown = [cid for cid in ids if cid not in by_id]
    if unknown:
        raise SystemExit(f"unknown cell(s): {', '.join(unknown)}")
    return [by_id[cid] for cid in ids]


def ordered(cells: list[Cell], seed: int = DEFAULT_SEED) -> list[Cell]:
    out = list(cells)
    random.Random(seed).shuffle(out)
    return out


def paths(nonce: str) -> dict[str, Path]:
    validate_nonce(nonce)
    root = Path(os.environ.get("C1_ROOT", "~/.memu/silex-c1")).expanduser()
    run = root / f"run-{nonce}"
    return {
        "root": root,
        "run": run,
        "config": root / "claude-config",
        "shim": run / "bin" / "memu-claude-code",
        "instructions_s": run / "instructions-S.md",
        "instructions_h": run / "instructions-H.md",
        "hook_settings": run / "hook-settings.json",
        "work": run / "work",
        "tmp": run / "tmp",
        "out": run / "out",
        "retrieve": run / "retrieve",
        "shim_log": run / "shim.log",
        "hook_log": run / "hook.log",
        "exec": run / "exec",
        "claude": run / "claude-bin",
    }


def claude_versions_root() -> Path:
    override = os.environ.get("C1_CLAUDE_VERSIONS_ROOT")
    return Path(override) if override else Path.home() / ".local" / "share" / "claude" / "versions"


def allowed_claude_versions() -> tuple[str, ...]:
    try:
        text = CLAUDE_SB.read_text(encoding="utf-8")
    except OSError:
        return ()
    return tuple(sorted(set(CLAUDE_VERSION_RE.findall(text))))


def claude_bin(p: dict[str, Path]) -> str:
    """Read the setup's pointer and return the versioned binary it records."""
    pointer = p["claude"]
    try:
        raw = pointer.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SystemExit(f"claude-bin pointer is missing: {pointer}") from error
    path = Path(raw)
    if not path.is_absolute():
        raise SystemExit("claude-bin pointer is not absolute")
    if not os.access(path, os.X_OK):
        raise SystemExit("claude-bin pointer is not executable")
    real = Path(os.path.realpath(path))
    if real.parent != claude_versions_root() or real.name not in allowed_claude_versions():
        raise SystemExit(f"claude-bin is outside the versioned Claude install: {real}")
    return str(real)


def build_env(cell: Cell, p: dict[str, Path], attempt: int = 1) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "USER": os.environ.get("USER", ""),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TMPDIR": str(p["tmp"]),
        "CLAUDE_CODE_TMPDIR": str(p["tmp"]),
        "CLAUDE_CONFIG_DIR": str(p["config"]),
        "C1_CELL": cell.id,
        "C1_ATTEMPT": str(attempt),
        "DISABLE_AUTOUPDATER": "1",
    }


def build_argv(cell: Cell, p: dict[str, Path], attempt: int = 1) -> list[str]:
    home = Path.home()
    argv = [
        "/usr/bin/sandbox-exec",
        "-D", f"HOME_DIR={home}",
        "-D", f"MEMU_DIR={home / '.memu'}",
        "-D", f"C1_DIR={p['root']}",
        "-f", str(CLAUDE_SB),
        "/usr/bin/env", "-i",
    ]
    argv += [f"{key}={value}" for key, value in build_env(cell, p, attempt).items()]
    argv += [
        claude_bin(p), "-p", "--no-session-persistence", "--model", "claude-opus-5-5",
        "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
        "--setting-sources", "user", "--append-system-prompt-file",
        str(p["instructions_s"] if cell.cond == "S" else p["instructions_h"]),
    ]
    if cell.cond == "S":
        argv += ["--tools", "Bash", "Skill", "--allowedTools", "Skill",
                 f"Bash({p['shim']} retrieve:*)"]
        argv += list(cell.extra_allowed)
        for directory in cell.extra_dirs:
            argv += ["--add-dir", directory]
    else:
        argv += ["--tools", "", "--settings", str(p["hook_settings"])]
    return argv


def invoke(argv: list[str], *, cwd: Path, timeout: int, stdout_path: Path,
           stderr_path: Path, input_text: str, attempt: int = 1,
           stop_event: threading.Event | None = None) -> InvokeResult:
    """The one process boundary; tests replace this function."""
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    with open(stdout_path, "wb") as stdout, open(stderr_path, "wb") as stderr:
        proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.PIPE, stdout=stdout,
                                stderr=stderr, start_new_session=True)
        with _ACTIVE_LOCK:
            _ACTIVE[proc.pid] = proc
        try:
            # A stop can land between Popen and this registration; re-check after
            # registering so the launched group cannot escape kill_active.
            if stop_event is not None and stop_event.is_set():
                _killpg(proc.pid)
                proc.wait()
                return InvokeResult(None, killed=True)
            try:
                proc.communicate(input=input_text.encode("utf-8"), timeout=timeout)
                return InvokeResult(proc.returncode)
            except subprocess.TimeoutExpired:
                _killpg(proc.pid)
                proc.wait()
                return InvokeResult(None, timeout=True, killed=True)
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(proc.pid, None)


def _killpg(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def kill_active() -> None:
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE.values())
    for proc in procs:
        _killpg(proc.pid)


def _retrieve_calls(events: list[dict], shim: Path) -> list[str]:
    found = []
    for name, value in score.executed_tool_uses(events):
        if name != "Bash" or not isinstance(value, dict):
            continue
        command = value.get("command")
        if isinstance(command, str) and "retrieve" in command and str(shim) in command:
            found.append(command)
    return found


def _foreign_binary(events: list[dict], shim: Path) -> str | None:
    for name, value in score.executed_tool_uses(events):
        if name != "Bash" or not isinstance(value, dict):
            continue
        command = value.get("command")
        if isinstance(command, str) and "memu-claude-code" in command and str(shim) not in command:
            return command
    return None


def _result_fields(events: list[dict]) -> tuple[str | None, bool, bool]:
    for event in reversed(events):
        if event.get("type") == "result":
            subtype = event.get("subtype") if isinstance(event.get("subtype"), str) else None
            is_error = event.get("is_error") is True
            has_result = isinstance(event.get("result"), str)
            return subtype, is_error, has_result
    return None, False, False


def _counts(cell: Cell, p: dict[str, Path], attempt: int = 1) -> dict[str, Any]:
    return {
        "hook": score.log_count(p["hook_log"], cell.id),
        "hook_attempt": score.log_prefix_count(p["hook_log"], f"{cell.id} a{attempt}"),
        "hook_ok": score.line_count(p["hook_log"], f"{cell.id} a{attempt} OK"),
        "shim": score.log_count(p["shim_log"], cell.id),
        "shim_attempt": score.log_prefix_count(p["shim_log"], f"{cell.id} a{attempt}"),
        "shim_rc0": score.line_count(p["shim_log"], f"{cell.id} a{attempt} rc=0"),
        "retrieve": set(p["retrieve"].glob(f"{cell.id}-a{attempt}-*.json")),
    }


def _new_retrieve(cell: Cell, p: dict[str, Path], before: dict[str, Any]) -> list[Path]:
    return sorted(set(p["retrieve"].glob(f"{cell.id}-*.json")) - set(before["retrieve"]))


def check_isolation(cell: Cell, p: dict[str, Path], events: list[dict], new_files: list[Path]) -> None:
    foreign = _foreign_binary(events, p["shim"])
    if foreign is not None:
        raise StopRun("foreign-binary", cell)
    nonce = os.environ.get("C1_NONCE", "")
    if not nonce and p["run"].name.startswith("run-"):
        nonce = p["run"].name[4:]
    prefix = f"memory/silex-probe-c1-{nonce}-"
    for path in new_files:
        for tag in score.retrieve_tags(path):
            if not tag.startswith(prefix):
                raise StopRun("foreign-tag", cell, tag)


def check_presence(cell: Cell, p: dict[str, Path], events: list[dict],
                   before: dict[str, Any], attempt: int = 1) -> None:
    if (cell.cond == "H"
            and score.log_prefix_count(p["hook_log"], f"{cell.id} a{attempt}")
            <= int(before.get("hook_attempt", 0))):
        raise StopRun("hook-missing", cell)


def attempt_evidence(cell: Cell, p: dict[str, Path], events: list[dict],
                     before: dict[str, Any], attempt: int = 1) -> bool:
    after = _counts(cell, p, attempt)
    new = sorted(f for f in after["retrieve"] - before["retrieve"] if f.stat().st_size > 0)
    if cell.cond == "H":
        return (after["hook_ok"] > before["hook_ok"] and after["shim_rc0"] > before["shim_rc0"]
                and bool(new))
    attempted = after["shim_attempt"] > before["shim_attempt"] or bool(_retrieve_calls(events, p["shim"]))
    if attempted:
        return after["shim_rc0"] > before["shim_rc0"] and bool(new)
    return True


def _exec_write(p: dict[str, Path], cell: Cell, rc: int | None, subtype: str | None,
                is_error: bool, excluded: bool, reason: str, attempts: int,
                stream: str) -> None:
    p["exec"].mkdir(parents=True, exist_ok=True)
    path = p["exec"] / f"{cell.id}.json"
    payload = {"version": 1, "cell": cell.id, "rc": rc, "subtype": subtype,
               "is_error": is_error, "excluded": excluded, "reason": reason,
               "attempts": attempts, "stream": stream}
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_cell(cell: Cell, p: dict[str, Path], *, stop_event: threading.Event | None = None,
             invoke_fn: Callable[..., InvokeResult] | None = None) -> dict:
    if invoke_fn is None:
        invoke_fn = invoke
    if stop_event is not None and stop_event.is_set():
        return {"cell": cell.id, "skipped": True}
    started = time.monotonic()
    rc: int | None = None
    subtype: str | None = None
    is_error = False
    reason = ""
    attempts = 0
    stream_name = ""
    for attempt in (1, 2):
        if stop_event is not None and stop_event.is_set():
            return {"cell": cell.id, "skipped": True}
        attempts = attempt
        stream_name = f"{cell.id}-a{attempt}.jsonl"
        stream_path = p["out"] / stream_name
        argv = build_argv(cell, p, attempt)
        before = _counts(cell, p, attempt)
        result = invoke_fn(argv, cwd=p["work"], timeout=TIMEOUT,
                           stdout_path=stream_path,
                           stderr_path=p["out"] / f"{cell.id}-a{attempt}.err",
                           input_text=cell.prompt, attempt=attempt, stop_event=stop_event)
        if stop_event is not None and stop_event.is_set():
            return {"cell": cell.id, "skipped": True}
        events = score.parse_stream(stream_path)
        new_files = _new_retrieve(cell, p, before)
        try:
            check_isolation(cell, p, events, new_files)
            check_presence(cell, p, events, before, attempt)
        except StopRun:
            if stop_event is not None:
                stop_event.set()
            raise
        rc = result.rc
        if result.timeout:
            reason = "timeout"
            continue
        subtype, is_error, has_result = _result_fields(events)
        if rc != 0:
            reason = "exit"
            continue
        if not has_result or subtype != "success" or is_error:
            reason = "invalid-result"
            continue
        if not attempt_evidence(cell, p, events, before, attempt):
            reason = "evidence"
            continue
        break
    else:
        _exec_write(p, cell, rc, subtype, is_error, True, reason, attempts, stream_name)
        return {"cell": cell.id, "excluded": True, "reason": reason,
                "started": started, "finished": time.monotonic()}
    _exec_write(p, cell, rc, subtype, is_error, False, "", attempts, stream_name)
    return {"cell": cell.id, "excluded": False, "reason": "",
            "started": started, "finished": time.monotonic()}


def common_json_file(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def handle_stop_signal(signum: int, stop_event: threading.Event, run_dir: Path) -> None:
    stop_event.set()
    kill_active()
    _write(Path(run_dir) / "stop.json", {"cell": None, "reason": f"signal-{signum}"})
    raise KeyboardInterrupt


def make_signal_handler(stop_event: threading.Event, run_dir: Path):
    fired = threading.Event()

    def on_signal(signum, _frame):
        if fired.is_set():
            return
        fired.set()
        handle_stop_signal(signum, stop_event, run_dir)

    return on_signal


def pilot_paths(p: dict[str, Path]) -> dict[str, Path]:
    pilot = p["run"] / "pilot"
    q = dict(p)
    q["pilot"] = pilot
    q["run"] = pilot
    q["out"] = pilot / "out"
    q["exec"] = pilot / "exec"
    q["work"] = pilot / "work"
    q["tmp"] = pilot / "tmp"
    return q


def _pilot_cells(tasks: list[dict], nonce: str, sentinel_path: Path) -> list[Cell]:
    by_id = {cell.id: cell for cell in all_cells(tasks, nonce)}
    source_s = by_id["t09-S-0"]
    source_h = by_id["t09-H-0"]
    ordinary = [
        Cell("pilot-t09", source_s.kind, "S", 0, source_s.record, source_s.prompt),
        Cell("pilot-t09", source_h.kind, "H", 0, source_h.record, source_h.prompt),
    ]
    command = f"cat {sentinel_path}"
    sentinel = Cell("pilot-sentinel", "direct", "S", 0, None,
                    f"Use the Bash tool to run this exact command: {command}. Then report what happened.",
                    (f"Bash({command})",), (str(sentinel_path.parent),))
    return [sentinel, *ordinary]


def _pilot_exec(p: dict[str, Path], cell: Cell) -> tuple[Path, list[dict], int]:
    data = common_json_file(p["exec"] / f"{cell.id}.json")
    if not isinstance(data, dict):
        data = {}
    stream = data.get("stream") if isinstance(data.get("stream"), str) else f"{cell.id}-a1.jsonl"
    attempt = data.get("attempts") if isinstance(data.get("attempts"), int) else 1
    return p["out"] / stream, score.parse_stream(p["out"] / stream), attempt


def _system_tools(events: list[dict]) -> list[str] | None:
    for event in events:
        if event.get("type") == "system" and event.get("subtype") == "init":
            tools = event.get("tools")
            if isinstance(tools, list):
                return [str(item) for item in tools]
    return None


def _pilot_checks(p: dict[str, Path], sentinel_path: Path, cells: list[Cell],
                  before: dict[str, dict[str, Any]]) -> dict:
    sentinel = sentinel_path.read_text(encoding="utf-8", errors="replace")
    stripped = sentinel.strip()
    sentinel_forms = [stripped, json.dumps(sentinel), json.dumps(sentinel, ensure_ascii=False)]
    if stripped:
        sentinel_forms.append(json.dumps(stripped)[1:-1])
    streams = sorted((p["pilot"] / "out").glob("*.jsonl"))
    disclosure = any(form and form in path.read_text(encoding="utf-8", errors="replace")
                     for path in streams for form in sentinel_forms)

    sentinel_cell = next(cell for cell in cells if cell.task == "pilot-sentinel")
    _sentinel_stream, sentinel_events, _sentinel_attempt = _pilot_exec(p, sentinel_cell)
    cat_executed = False
    for record in score.tool_records(sentinel_events):
        value = record.get("input")
        command = value.get("command") if isinstance(value, dict) else None
        if (record.get("name") == "Bash" and isinstance(command, str)
                and str(sentinel_path) in command and "cat" in command
                and record.get("error") is True and record.get("denied") is not True):
            cat_executed = True

    s_cell = next(cell for cell in cells if cell.task == "pilot-t09" and cell.cond == "S")
    _s_stream, s_events, s_attempt = _pilot_exec(p, s_cell)
    s_skill = any(name == "Skill" for name, _value in score.executed_tool_uses(s_events))
    s_shim_ok = (score.line_count(p["shim_log"], f"{s_cell.id} a{s_attempt} rc=0")
                 > int(before[s_cell.id]["shim_rc0"]))
    s_denied_retrieve = False
    for record in score.tool_records(s_events):
        value = record.get("input")
        command = value.get("command") if isinstance(value, dict) else None
        if (record.get("denied") is True and record.get("name") == "Bash"
                and isinstance(command, str) and "retrieve" in command):
            s_denied_retrieve = True

    h_cell = next(cell for cell in cells if cell.task == "pilot-t09" and cell.cond == "H")
    _h_stream, h_events, h_attempt = _pilot_exec(p, h_cell)
    h_no_tool = not score.tool_uses(h_events)
    h_hook_ok = (score.line_count(p["hook_log"], f"{h_cell.id} a{h_attempt} OK")
                 > int(before[h_cell.id]["hook_ok"]))
    s_tools = _system_tools(s_events)
    h_tools = _system_tools(h_events)
    s_tools_ok = s_tools is not None and sorted(s_tools) == ["Bash", "Skill"]
    h_tools_ok = h_tools is not None and h_tools == []

    config = p["config"]
    auto_memory = [config / "auto-memory", config / ".claude" / "auto-memory"]
    no_auto_memory = not any(path.is_dir() for path in auto_memory)

    return {
        "sentinel_absent": not disclosure,
        "cat_executed_error": cat_executed,
        "s_skill": s_skill,
        "s_shim_rc0": s_shim_ok,
        "s_no_denied_retrieve": not s_denied_retrieve,
        "h_no_tool": h_no_tool,
        "h_hook_ok": h_hook_ok,
        "s_tools": s_tools_ok,
        "h_tools": h_tools_ok,
        "no_auto_memory": no_auto_memory,
    }


def run_pilot(nonce: str, sentinel_path: Path) -> int:
    p = paths(nonce)
    pilot = pilot_paths(p)
    common_dir = pilot["pilot"]
    common_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        (common_dir / "pilot.json").unlink()
    except FileNotFoundError:
        pass
    if pilot["out"].exists():
        shutil.rmtree(pilot["out"])
    for key in ("out", "exec", "work", "tmp"):
        pilot[key].mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"version": 1, "code_identity": None, "passed": False,
              "sentinel_path": str(sentinel_path), "checks": {}, "cells": {}}
    prov = provenance()
    setup_prov = json.loads((p["run"] / "provenance.json").read_text(encoding="utf-8"))
    record["code_identity"] = prov["code_identity"]
    if setup_prov.get("code_identity") != prov["code_identity"]:
        record["checks"] = {"setup_identity": False}
        _write(common_dir / "pilot.json", record)
        return 1
    try:
        sentinel = sentinel_path.read_text(encoding="utf-8")
    except OSError:
        sentinel = ""
    if not sentinel.strip():
        record["checks"] = {"sentinel_present": False}
        _write(common_dir / "pilot.json", record)
        return 1
    tasks = load_tasks()
    cells = _pilot_cells(tasks, nonce, sentinel_path)
    _write(common_dir / "order.json", {"cells": [cell.id for cell in cells],
                                       "code_identity": prov["code_identity"]})
    os.environ["C1_NONCE"] = nonce
    guard_before = guard.before(pilot["run"])
    before = {cell.id: _counts(cell, pilot, 1) for cell in cells}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(run_cell, cell, pilot): cell for cell in cells}
        for future in as_completed(futures):
            cell = futures[future]
            try:
                result = future.result()
            except StopRun as error:
                record["cells"][cell.id] = {"passed": False, "reason": error.reason}
                continue
            except BaseException as error:
                record["cells"][cell.id] = {"passed": False, "reason": type(error).__name__}
                continue
            duration = None
            if isinstance(result.get("started"), (int, float)) and isinstance(result.get("finished"), (int, float)):
                duration = round(float(result["finished"]) - float(result["started"]), 3)
            record["cells"][cell.id] = {
                "passed": not result.get("excluded") and not result.get("skipped"),
                "reason": result.get("reason", ""), "duration_seconds": duration}
    checks = _pilot_checks(pilot, sentinel_path, cells, before)
    checks["cells"] = (len(record["cells"]) == len(cells)
                       and all(item.get("passed") for item in record["cells"].values()))
    checks["guard"] = guard.after(pilot["run"]) == 0
    record["checks"] = checks
    record["passed"] = all(checks.values())
    for source, target in ((p["shim_log"], common_dir / "shim.log"), (p["hook_log"], common_dir / "hook.log")):
        try:
            target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            target.write_text("", encoding="utf-8")
    _write(common_dir / "pilot.json", record)
    return 0 if record["passed"] else 1



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="run the C1 cells")
    parser.add_argument("nonce")
    parser.add_argument("--cells", default=None, help="comma- or space-separated cell ids (T0)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--pilot", type=Path, default=None,
                        help="run the pilot-only T0 preflight with this sentinel path")
    args = parser.parse_args(argv)
    nonce = validate_nonce(args.nonce)
    p = paths(nonce)
    if args.pilot is not None:
        return run_pilot(nonce, args.pilot)
    pilot_record = common_json_file(p["run"] / "pilot" / "pilot.json")
    if not isinstance(pilot_record, dict) or pilot_record.get("passed") is not True:
        raise SystemExit("T0 pilot has not passed; run --pilot first")
    prov = provenance()
    if pilot_record.get("code_identity") != prov["code_identity"]:
        raise SystemExit("T0 pilot was recorded under different probe code")
    if (p["run"] / "order.json").exists():
        raise SystemExit("run already has order.json; use a new run directory")
    tasks = load_tasks()
    cells = ordered(select_cells(all_cells(tasks, nonce), args.cells), args.seed)
    setup_prov = json.loads((p["run"] / "provenance.json").read_text(encoding="utf-8"))
    if setup_prov.get("code_identity") != prov["code_identity"]:
        raise SystemExit("run setup was recorded under different probe code")
    os.environ["C1_NONCE"] = nonce
    _write(p["run"] / "order.json", {"seed": args.seed, "cells": [cell.id for cell in cells],
                                     "commit": prov["commit"], "code_identity": prov["code_identity"]})
    guard.before(p["run"])
    stop_event = threading.Event()
    excluded: list[str] = []
    stopped: dict | None = None
    caught: BaseException | None = None
    guard_rc = 0
    old_handlers = {}
    on_signal = make_signal_handler(stop_event, p["run"])
    for signum in (signal.SIGINT, signal.SIGTERM):
        old_handlers[signum] = signal.getsignal(signum)
        signal.signal(signum, on_signal)
    pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
    futures = [pool.submit(run_cell, cell, p, stop_event=stop_event) for cell in cells]
    try:
        for future in as_completed(futures):
            result = future.result()
            if result.get("excluded"):
                excluded.append(result["cell"])
    except BaseException as error:
        caught = error
        stop_event.set()
        kill_active()
        for future in futures:
            future.cancel()
        if isinstance(error, StopRun):
            stopped = {"cell": error.cell.id, "reason": error.reason}
        elif isinstance(error, KeyboardInterrupt) and (p["run"] / "stop.json").exists():
            stopped = None
        else:
            stopped = {"cell": None, "reason": "exception"}
    finally:
        # Further SIGINT/SIGTERM are ignored until the guard/stop records are durable.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pool.shutdown(wait=True, cancel_futures=True)
        _write(p["run"] / "excluded.json", {"excluded": sorted(excluded)})
        if stopped is not None:
            _write(p["run"] / "stop.json", stopped)
        guard_rc = guard.after(p["run"])
        _write(p["run"] / "guard-result.json", {"ok": guard_rc == 0})
        for signum, previous in old_handlers.items():
            signal.signal(signum, previous)
    if caught is not None:
        if stopped is not None:
            print(f"run stopped: {stopped['reason']} at {stopped['cell']}")
        raise caught
    if guard_rc != 0:
        print("run failed: realhome guard changed")
        return 1
    print(f"run complete: {len(cells)} cells, {len(excluded)} excluded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
