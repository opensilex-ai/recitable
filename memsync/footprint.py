"""What `memsync setup` leaves on a machine, as data: one entry per thing it writes, who made it, and what uninstall
does with it. `setup --dry-run` and `uninstall` read only this registry (plan logs/2026-11-12_A5_UNINSTALL_PLAN.md).

Every path here is spelt `realpath(parent)/<name>`: the parent is canonical and the leaf is never resolved, so a link
stays a link and `/var/...` and `/private/var/...` name one location.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Literal

from . import EXIT_INVALID, TOOL, MemsyncError, codex, store

Kind = Literal["file", "dir", "link", "span", "toml-key", "launchd", "keychain", "effect"]
Outcome = Literal["absent", "removable", "kept"]

BEGIN, END = "<!-- silex-memory:begin -->", "<!-- silex-memory:end -->"
CAPTURE_LABEL = "ai.opensilex.silex-memory.capture"
DAILY_LABEL = "ai.opensilex.silex-memory.review-daily"
LISTENER_LABEL = "ai.opensilex.silex-memory.review-listener"
EVOLVE_LABEL = "ai.opensilex.silex-memory.evolve"
EVOLVE_LISTENER_LABEL = "ai.opensilex.silex-memory.evolve-listener"
RECEIPT_IDS = ("offline-pth", "bin-links")
BIN_NAMES = ("memu", "memu-claude-code")
# memU's console scripts at the pinned MEMU_COMMIT (its entry_points.txt); uv links each into `uv tool dir --bin`.
MEMU_ENTRY_POINTS = ("memu", "memu-agent", "memu-claude-code", "memu-codex", "memu-cola", "memu-cursor", "memu-hermes",
                     "memu-openclaw", "memu-pi", "memu-workbuddy")
CODEX_BACKUP_PLACEHOLDER = "config.toml.silex-memory.YYYYMMDDTHHMMSSZ.bak"
DOCTOR_PREFIX = "silex-probe-doctor-"
TEMP_SUFFIX = re.compile(r"\.tmp-\d+$")
LABELS = (CAPTURE_LABEL, DAILY_LABEL, LISTENER_LABEL, EVOLVE_LABEL, EVOLVE_LISTENER_LABEL)
RUNNERS = {CAPTURE_LABEL: "capture_run.py", DAILY_LABEL: "review_run.py", LISTENER_LABEL: "review_run.py",
           EVOLVE_LABEL: "evolve_run.py", EVOLVE_LISTENER_LABEL: "evolve_run.py"}
# The two evolve jobs share one runner and one bundle, so only the arguments after the bundle tell them apart.
MODES = {EVOLVE_LABEL: (), EVOLVE_LISTENER_LABEL: ("listen",)}
BUNDLE_DIRS = {CAPTURE_LABEL: "capture", EVOLVE_LABEL: "evolve", EVOLVE_LISTENER_LABEL: "evolve", DAILY_LABEL: "review",
               LISTENER_LABEL: "review"}
STABLE_LOCKS = ("setup.lock", "memsync.lock", "probe.lock", "codex-install.lock")
DEFAULT_BIN_DIR = "/opt/homebrew/bin"


def canonical(path: Path | str) -> Path:
    path = Path(os.path.abspath(os.path.expanduser(str(path))))
    return Path(os.path.realpath(path.parent)) / path.name


@dataclass(frozen=True)
class Context:
    """Every location the registry derives, read from the environment without writing anything."""

    home: Path
    venv: Path
    uv_bin: Path
    bin_dir: Path
    store: Path | None
    store_error: str | None = None
    tool: Path = TOOL
    store_target: Path | None = None

    @property
    def state(self) -> Path:
        return canonical(self.home / ".memu" / "silex")

    @property
    def hook_root(self) -> Path:
        return canonical(self.home / ".memu" / "codex-hook")

    @property
    def codex_home(self) -> Path:
        return canonical(self.home / ".codex")

    @property
    def launch_agents(self) -> Path:
        return canonical(self.home / "Library" / "LaunchAgents")

    @property
    def receipt_path(self) -> Path:
        return self.state / "receipt.json"

    def purelib(self) -> Path:
        """memU's site-packages; before memU is installed, where setup's `uv tool install --python 3.12` puts it."""
        found = sorted((self.venv / "lib").glob("python3.*/site-packages"))
        return canonical(found[0] if found else self.venv / "lib" / "python3.12" / "site-packages")

    @property
    def store_listed(self) -> Path:
        """The store to name in a listing: the pointer's, else the one setup would create (`--store`, else the default)."""
        return self.store or canonical(self.store_target or store.default_path())


def refuse_relocated() -> None:
    """Setup assumes the default locations; dry-run and uninstall refuse the same environments (exit 2)."""
    for name in ("CODEX_HOME", "MEMSYNC_STATE"):
        if os.environ.get(name) is not None:
            raise MemsyncError(EXIT_INVALID, f"{name} is set; setup, its dry run and uninstall assume the default locations (~/.codex and ~/.memu/silex), unset it first")


def _uv(*args: str, run: Callable = subprocess.run) -> Path:
    proc = run(["uv", "tool", "dir", *args], capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise MemsyncError(EXIT_INVALID, f"uv tool dir {' '.join(args)} failed: {proc.stderr.strip() or proc.returncode}")
    return Path(proc.stdout.strip())


def context(home: Path | None = None, run: Callable = subprocess.run, store_target: Path | None = None) -> Context:
    home = Path(home or Path.home())
    state = canonical(home / ".memu" / "silex")
    try:
        recorded, error = store.recorded(state), None
    except MemsyncError as failure:
        recorded, error = None, str(failure)
    return Context(
        home=home,
        venv=canonical(_uv(run=run) / "memu-cli"),
        uv_bin=canonical(_uv("--bin", run=run)),
        bin_dir=canonical(os.environ.get("SILEX_MEMORY_BIN_DIR") or DEFAULT_BIN_DIR),
        store=canonical(recorded) if recorded else None,
        store_error=error,
        store_target=canonical(store_target) if store_target else None,
    )


@dataclass(frozen=True)
class Entry:
    id: str
    kind: Kind
    created_by: str
    disposition: Literal["remove", "keep"]
    flag: Literal["base", "codex", "capture", "review", "evolve"]
    step: int = 0
    known: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    keep_note: str = ""
    hand_rm: bool = False  # a kept object outside our directories: keeps: prints its exact rm (decision 10)


def _ordered(entries: tuple[Entry, ...]) -> tuple[Entry, ...]:
    """`receipt` goes after every other removable entry, and `store-pointer` after that, so the graph is acyclic."""
    payload = tuple(e.id for e in entries if e.disposition == "remove" and e.id not in ("receipt", "store-pointer"))
    after = {"receipt": payload, "store-pointer": payload + ("receipt",)}
    return tuple(replace(e, after=after[e.id]) if e.id in after else e for e in entries)


ENTRIES: tuple[Entry, ...] = _ordered((
    Entry("memu-venv", "dir", "uv tool install", "keep", "base",
          keep_note="memU stays installed, and agents keep calling it through its skill and CLAUDE.md block; without memu_offline.pth "
                    "its own network fetches are no longer blocked. Remove it with: uv tool uninstall memu-cli"),
    Entry("offline-pth", "file", "setup", "remove", "base", step=4),
    Entry("memu-config", "file", "memu-claude-code config", "keep", "base", keep_note="memU's own settings"),
    Entry("telemetry-line", "span", "setup", "keep", "base", keep_note="MEMU_TELEMETRY=0 stays in memU's config.env (privacy-preserving)"),
    Entry("memu-skill", "dir", "memu-claude-code install-instruction", "keep", "base", keep_note="memU's skill; it goes when memU is uninstalled"),
    Entry("memu-block", "span", "memu-claude-code install-instruction", "keep", "base", keep_note="memU's own block in CLAUDE.md; it goes when memU is uninstalled"),
    Entry("agents-import-copy", "effect", "setup", "keep", "base"),
    Entry("claude-block-backup", "file", "setup", "keep", "base", keep_note="CLAUDE.md as it was before setup first added the silex-memory block"),
    Entry("bin-links", "link", "setup", "remove", "base", step=4),
    Entry("store", "dir", "the init step", "keep", "base", keep_note="your records and their history"),
    Entry("store-staging", "dir", "the init step", "keep", "base",
          keep_note="a partial clone from an interrupted init that may hold records; delete it once the status check passes"),
    Entry("store-pointer", "file", "the init step", "remove", "base", step=6),
    Entry("index", "dir", "the init and rebuild steps", "remove", "base", step=5, known=("gen", "current", "current.tmp-*")),
    Entry("index-stray", "dir", "index._recover_current", "keep", "base", keep_note="a pre-existing current directory moved aside by memsync"),
    Entry("locks", "file", "the CLI", "keep", "base", keep_note="empty lock files; deleting them could let two runs hold different locks"),
    Entry("memu-mirrors", "dir", "memU", "keep", "base", keep_note="memU's mirror of retrieved records (copies of records)"),
    Entry("codex-block", "span", "setup", "remove", "codex", step=3),
    Entry("claude-block", "span", "setup", "remove", "base", step=3),
    Entry("codex-block-backup", "file", "setup", "keep", "codex", keep_note="your AGENTS.md as it was before the first setup"),
    Entry("codex-entry", "toml-key", "install_codex_hook.py", "remove", "codex", step=2),
    Entry("codex-config-backups", "file", "install_codex_hook.py", "keep", "codex", keep_note="config.toml as it was before each change"),
    Entry("codex-hook-root", "dir", "install_codex_hook.py, the prompt hook", "remove", "codex", step=2,
          known=("installed.json", "v-*", "tmp", "sessions", ".install.lock", ".installed.json.tmp-*", "uninstall-pending.json", ".uninstall-pending.json.tmp-*"),
          after=("codex-entry",)),
    Entry("capture-agent", "launchd", "install_capture_agent.py", "remove", "capture", step=1),
    Entry("capture-bundles", "dir", "install_capture_agent.py", "remove", "capture", step=1, known=("v-*", ".tmp-*"), after=("capture-agent",)),
    Entry("capture-state", "dir", "capture runs", "keep", "capture", keep_note="pending candidates and capture history"),
    Entry("review-agents", "launchd", "install_review_agents.py", "remove", "review", step=1),
    Entry("review-bundles", "dir", "install_review_agents.py", "remove", "review", step=1, known=("v-*", ".tmp-*", "identity.json"),
          after=("review-agents",)),
    Entry("review-state", "dir", "review runs", "keep", "review", keep_note="review config, verdicts and queue"),
    Entry("keychain", "keychain", "review pair", "keep", "review"),
    Entry("evolve-agent", "launchd", "install_evolve_agent.py", "remove", "evolve", step=1),
    Entry("evolve-bundles", "dir", "install_evolve_agent.py", "remove", "evolve", step=1, known=("v-*", ".tmp-*"), after=("evolve-agent",)),
    Entry("evolve-state", "dir", "evolve runs", "keep", "evolve",
          keep_note="this Mac's evolve state: candidates, pending lessons, the words behind evolve records, digests and cursors"),
    Entry("doctor-mirrors", "file", "doctor", "keep", "base",
          keep_note="named like doctor's reserved mirror, left by an interrupted doctor run or yours (memU's directory, no receipt)", hand_rm=True),
    Entry("interrupted-writes", "file", "setup's writers", "remove", "base", step=5),
    Entry("interrupted-writes-elsewhere", "file", "setup's writers", "keep", "base",
          keep_note="named like a temp file of an interrupted setup write, or yours (a directory we do not own, no receipt)", hand_rm=True),
    Entry("receipt", "file", "setup", "remove", "base", step=6),
))
BY_ID = {entry.id: entry for entry in ENTRIES}

OUTBOUND: tuple[tuple[str, str], ...] = (
    ("base", "memU is fetched from GitHub by uv at the pinned commit; uv also fetches memU's dependencies from PyPI and may download a managed Python 3.12"),
    ("base", "embeddings go to the local Ollama only; memu_offline.pth blocks memU's own network fetches"),
    ("base", "publish pushes your store to its remote, only when you run it"),
    ("base", "doctor --yes sends one question to your agent's model provider"),
    ("capture", "capture uses a local Ollama model server with cloud models refused (OLLAMA_NO_CLOUD=1, checked before any transcript is read)"),
    ("review", "the review venv is built with pip: lark-oapi and its dependencies from PyPI"),
    ("evolve", "evolve reads transcripts locally and asks only the private capture model server and the local embedding endpoint (loopback); "
               "its records, units, tombstones and logs reach your store's remote only when you run publish"),
    ("review", "review --check makes one synthetic Codex judge call; each daily review sends candidate bodies and their source user turns to your Codex model provider"),
    ("review", "the daily review card sends candidate text to Lark"),
)


def outbound(flags: set[str]) -> list[str]:
    return [text for flag, text in OUTBOUND if flag == "base" or flag in flags]


def paths(entry: Entry, ctx: Context) -> list[Path]:
    """The locations of an entry, canonical; a dir entry gives its root, a span or toml-key its file."""
    h, s = ctx.home, ctx.state
    lib = ctx.purelib()
    listed = ctx.store_listed
    table: dict[str, list[Path]] = {
        "memu-venv": [ctx.venv, ctx.venv.parent / ".lock", ctx.venv.parent / ".gitignore"] + [ctx.uv_bin / name for name in MEMU_ENTRY_POINTS],
        "offline-pth": [lib / "memu_offline.pth"],
        "memu-config": [h / ".memu" / "config.env"],
        "telemetry-line": [h / ".memu" / "config.env"],
        "memu-block": [h / ".claude" / "CLAUDE.md"],
        "memu-skill": [h / ".claude" / "skills" / "memu-retrieve"],
        "agents-import-copy": [h / ".agents" / "skills" / "memu-retrieve"],
        "claude-block": [h / ".claude" / "CLAUDE.md"],
        "claude-block-backup": [_backup_of(h / ".claude" / "CLAUDE.md")],
        "bin-links": [ctx.bin_dir / name for name in BIN_NAMES],
        "store": [listed],
        "store-staging": sorted({p for base in {listed, canonical(store.default_path())} for p in base.parent.glob(f"{base.name}.tmp-*")}),
        "store-pointer": [s / "store.json"],
        "receipt": [s / "receipt.json"],
        "index": [s / "gen", s / "current"] + sorted(s.glob("current.tmp-*")),
        "index-stray": sorted(s.glob("current.stray-*")),
        "locks": [s / name for name in STABLE_LOCKS],
        "memu-mirrors": [h / ".memu" / "memory"],
        "codex-block": [ctx.codex_home / "AGENTS.md"],
        "codex-block-backup": [_backup_of(ctx.codex_home / "AGENTS.md")],
        "codex-entry": [ctx.codex_home / "config.toml"],
        "codex-config-backups": sorted(ctx.codex_home.glob("config.toml.silex-memory.*.bak")),
        "codex-hook-root": [ctx.hook_root],
        "capture-agent": [ctx.launch_agents / f"{CAPTURE_LABEL}.plist"],
        "capture-bundles": [s / "capture" / "agent"],
        "capture-state": [s / "capture"],
        "review-agents": [ctx.launch_agents / f"{DAILY_LABEL}.plist", ctx.launch_agents / f"{LISTENER_LABEL}.plist"],
        "review-bundles": [s / "review" / "agent", s / "review" / "venv"],
        "review-state": [s / "review"],
        "keychain": [],
        "evolve-agent": [ctx.launch_agents / f"{EVOLVE_LABEL}.plist", ctx.launch_agents / f"{EVOLVE_LISTENER_LABEL}.plist"],
        "evolve-bundles": [s / "evolve" / "agent"],
        "evolve-state": [s / "evolve"],
        "doctor-mirrors": sorted((h / ".memu" / "memory").glob(f"{DOCTOR_PREFIX}*.md")),
        "interrupted-writes": _temps(ctx, ours=True),
        "interrupted-writes-elsewhere": _temps(ctx, ours=False),
    }
    return [canonical(p) for p in table[entry.id]]


def _backup_of(instructions: Path) -> Path:
    target = instruction_target(instructions)
    return target.with_name(target.name + ".silex-memory.bak")


def instruction_target(path: Path) -> Path:
    """Where install_block writes for an instruction file: its resolved target, so a dotfiles link survives."""
    return canonical(os.path.realpath(path))


def _temps(ctx: Context, ours: bool) -> list[Path]:
    """Temp files an interrupted write leaves beside its target, each writer's exact `.<name>.tmp-<pid>`. Inside our
    state directory they are ours; beside an instruction file or a plist, in a directory we do not own, they are kept."""
    s = ctx.state
    if ours:
        places = [(s, ".store.json.tmp-*"), (s, ".receipt.json.tmp-*")]
    else:
        places = [(ctx.launch_agents, f".{label}.plist.tmp-*") for label in LABELS]
        for instructions in (ctx.home / ".claude" / "CLAUDE.md", ctx.codex_home / "AGENTS.md"):
            target = instruction_target(instructions)
            places.append((target.parent, f".{target.name}.tmp-*"))
    return sorted({canonical(p) for parent, pattern in places for p in parent.glob(pattern) if TEMP_SUFFIX.search(p.name)})


# The receipt: what setup created outside our own directories, recorded before it made each object.


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Record:
    id: str
    path: str
    action: Literal["created", "replaced"]
    content: str


@dataclass
class Receipt:
    records: list[Record] = field(default_factory=list)
    unreadable: str | None = None

    def valid(self, ctx: Context) -> list[Record]:
        return [r for r in self.records if _record_valid(r, ctx)]

    def foreign(self, ctx: Context) -> list[Record]:
        return [r for r in self.records if not _record_valid(r, ctx) and not _displaced(r, ctx)]

    def displaced(self, ctx: Context) -> list[Record]:
        return [r for r in self.records if _displaced(r, ctx)]

    def find(self, entry_id: str, path: Path, ctx: Context) -> Record | None:
        for r in self.valid(ctx):
            if r.id == entry_id and Path(r.path) == path:
                return r
        return None


def _record_valid(record: Record, ctx: Context) -> bool:
    return record.id in RECEIPT_IDS and canonical(record.path) == Path(record.path) and Path(record.path) in paths(BY_ID[record.id], ctx)


RECORD_NAMES = {"offline-pth": ("memu_offline.pth",), "bin-links": BIN_NAMES}


def _displaced(record: Record, ctx: Context) -> bool:
    """A record of ours that differs from this run's registry only in its environment-derived directory
    (SILEX_MEMORY_BIN_DIR, `uv tool dir`), with its object still there and unchanged: the receipt must survive so a
    rerun with setup's values can remove it."""
    path = Path(record.path)
    if record.id not in RECORD_NAMES or _record_valid(record, ctx) or path.name not in RECORD_NAMES[record.id] or canonical(path) != path:
        return False
    try:
        if record.id == "bin-links":
            return path.is_symlink() and os.readlink(path) == record.content
        return path.is_file() and not path.is_symlink() and digest(path.read_bytes()) == record.content
    except OSError:
        return False


def read_receipt(ctx: Context) -> Receipt:
    try:
        data = json.loads(ctx.receipt_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Receipt()
    except (OSError, ValueError) as error:
        return Receipt(unreadable=f"{ctx.receipt_path} is unreadable ({error})")
    rows = data.get("records") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return Receipt(unreadable=f"{ctx.receipt_path} holds no records list")
    records = []
    for row in rows:
        try:
            records.append(Record(str(row["id"]), str(row["path"]), row["action"], str(row["content"])))
        except (KeyError, TypeError):
            return Receipt(unreadable=f"{ctx.receipt_path} holds a malformed record")
    return Receipt(records)


def record(ctx: Context, entry_id: str, path: Path | str, action: str, content: str) -> None:
    """Add or update one record (temp file and rename); a later run updates `content` and keeps the first `action`."""
    if entry_id not in RECEIPT_IDS or action not in ("created", "replaced"):
        raise MemsyncError(EXIT_INVALID, f"receipt: unknown id {entry_id!r} or action {action!r}")
    where = str(canonical(path))
    current = read_receipt(ctx)
    if current.unreadable:
        raise MemsyncError(EXIT_INVALID, f"{current.unreadable}; move it aside, then rerun setup (it authorises what uninstall may delete)")
    rows = [r for r in current.records if not (r.id == entry_id and r.path == where)]
    first = next((r.action for r in current.records if r.id == entry_id and r.path == where), action)
    rows.append(Record(entry_id, where, first, content))
    ctx.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    store.write_private_json(ctx.receipt_path, {"version": 1, "records": [r.__dict__ for r in rows]})


# inspect: one state per path, for the dry run and for uninstall.


@dataclass(frozen=True)
class State:
    entry: str
    path: Path
    present: bool
    outcome: Outcome
    reason: str = ""
    fails: bool = False  # a kept path that is ours but cannot be removed safely: its step fails and dependants wait


def _exists(path: Path) -> bool:
    return os.path.lexists(path)


def overlaps(location: Path, store_path: Path | None) -> bool:
    if store_path is None:
        return False
    real = Path(os.path.realpath(store_path))
    location = canonical(location)
    return location == real or real in location.parents or location in real.parents


def _guard(state: State, ctx: Context, target: Path | None = None) -> State:
    """A removable path whose location (or, for a content edit, whose target) overlaps the store is kept."""
    if state.outcome != "removable":
        return state
    for where in filter(None, (state.path, target)):
        if overlaps(where, ctx.store):
            return State(state.entry, state.path, state.present, "kept", f"overlaps the store {ctx.store}", fails=True)
    return state


def block_state(text: str) -> Literal["none", "one", "malformed"]:
    begins, ends = text.count(BEGIN), text.count(END)
    if begins == ends == 0:
        return "none"
    if begins == ends == 1 and text.find(BEGIN) < text.find(END):
        return "one"
    return "malformed"


def our_groups(config: Path) -> int:
    """How many hooks.UserPromptSubmit groups in config.toml hold a silex-memory command, read from the file."""
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    groups = (data.get("hooks") or {}).get("UserPromptSubmit") or []
    return sum(1 for g in groups if isinstance(g, dict) and any(isinstance(h, dict) and codex.is_ours(h.get("command")) for h in g.get("hooks") or []))


def plist_problem(path: Path, label: str, bundle_root: Path) -> str | None:
    """Why this plist is not ours, or None: a regular file, its Label, and ProgramArguments of the shape our installers
    write, `<python> -I -B <bundle root>/v-<digest>/memsync/bin/<runner> ...` (or the legacy `bin/` runner directory)
    with that bundle as WorkingDirectory, where move-store reads its settings; for an evolve job, exactly
    `... <runner> <that bundle> <mode>`."""
    if path.is_symlink():
        return "it is a symbolic link"
    try:
        data = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError) as error:
        return f"unreadable plist ({error.__class__.__name__})"
    if not isinstance(data, dict) or data.get("Label") != label:
        return f"its Label is not {label}"
    if overrides := [key for key in ("Program", "BundleProgram") if key in data]:
        return f"it sets {overrides[0]}, which launchd runs in place of its ProgramArguments"
    args = data.get("ProgramArguments")
    runner = RUNNERS.get(label)
    if not (isinstance(args, list) and len(args) >= 4 and all(isinstance(a, str) for a in args) and args[1:3] == ["-I", "-B"]):
        return "its ProgramArguments are not <python> -I -B <runner>"
    # Fully resolved: a runner linked into another bundle runs, and reads the settings of, that other bundle.
    root = Path(os.path.realpath(bundle_root))
    where = Path(os.path.realpath(args[3]))
    rel = where.relative_to(root).parts if where.is_relative_to(root) else ()
    if not (rel and rel[0].startswith("v-") and rel[-1] == runner and rel[1:-1] in (("memsync", "bin"), ("bin",))):
        return f"its program is not {runner} in a bundle under {bundle_root}"
    bundle = root / rel[0]
    workdir = data.get("WorkingDirectory")
    if not isinstance(workdir, str) or Path(os.path.realpath(workdir)) != bundle:
        return "its WorkingDirectory is not the bundle its program runs from"
    mode = MODES.get(label)
    if mode is not None and (len(args) != 5 + len(mode) or Path(os.path.realpath(args[4])) != bundle
                             or tuple(args[5:]) != mode):
        return f"its arguments are not <bundle> {' '.join(mode)}".rstrip()
    return None


def launchd_problem(state: Path, plist: Path) -> str | None:
    """plist_problem for a LaunchAgent named after its label, against that label's bundle root under state."""
    label = plist.name.removesuffix(".plist")
    return plist_problem(plist, label, canonical(os.path.realpath(state / BUNDLE_DIRS.get(label, "review") / "agent")))


def _children(root: Path, entry: Entry, ctx: Context) -> list[State]:
    if not root.is_dir() or root.is_symlink():
        return [State(entry.id, root, _exists(root), "kept" if _exists(root) else "absent", "not a directory" if _exists(root) else "")]
    states = []
    for child in sorted(root.iterdir()):
        ok = any(fnmatch.fnmatchcase(child.name, pattern) for pattern in entry.known)
        states.append(_guard(State(entry.id, canonical(child), True, "removable" if ok else "kept", "" if ok else "foreign file"), ctx))
    return states


def _hooks_json_commands(path: Path) -> list[object]:
    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                yield from ([item] if key == "command" else walk(item))
        elif isinstance(value, list):
            for item in value:
                yield from walk(item)
    return list(walk(json.loads(path.read_text(encoding="utf-8"))))


def _codex_entry(entry: Entry, path: Path, present: bool, ctx: Context) -> list[State]:
    """Our group in config.toml, an unfinished removal's pending record, and a copy of our hook in hooks.json are
    independent: each is inspected whether or not config.toml exists."""
    out = []
    hooks_json = ctx.codex_home / "hooks.json"
    if hooks_json.is_file():
        try:
            if any(codex.is_ours(command) for command in _hooks_json_commands(hooks_json)):
                out.append(State(entry.id, hooks_json, True, "kept", "a silex-memory hook is in hooks.json, which uninstall never edits; remove it by hand", fails=True))
        except (OSError, ValueError) as error:
            out.append(State(entry.id, hooks_json, True, "kept", f"hooks.json unreadable ({error.__class__.__name__}); check it for a silex-memory hook by hand", fails=True))
    try:
        ours = our_groups(path) if present else 0
    except (OSError, ValueError) as error:
        return out + [State(entry.id, path, True, "kept", f"config.toml unreadable ({error.__class__.__name__})", fails=True)]
    if ours or (ctx.hook_root / "uninstall-pending.json").exists():
        out.append(_guard(State(entry.id, path, present, "removable"), ctx))
    else:
        out.append(State(entry.id, path, present, "absent"))
    return out


def inspect(entry: Entry, ctx: Context, receipt: Receipt | None = None) -> list[State]:
    """The state of each path of an entry. Reads files only; runs nothing."""
    receipt = receipt if receipt is not None else read_receipt(ctx)
    out: list[State] = []
    for path in paths(entry, ctx):
        present = _exists(path)
        if entry.disposition == "keep" or entry.kind in ("effect", "keychain"):
            note = entry.keep_note
            if entry.hand_rm and present and (path.is_symlink() or not path.is_file()):
                note = f"{note}; not a regular file, so inspect it by hand"
            out.append(State(entry.id, path, present, "kept" if present else "absent", note))
            continue
        if entry.id == "codex-entry":
            out.extend(_codex_entry(entry, path, present, ctx))
            continue
        if entry.id in ("capture-bundles", "review-bundles", "evolve-bundles", "codex-hook-root"):
            out.extend(_children(path, entry, ctx) if present else [State(entry.id, path, False, "absent")])
            continue
        if not present:
            out.append(State(entry.id, path, False, "absent"))
            continue
        if entry.id == "offline-pth":
            rec = receipt.find(entry.id, path, ctx)
            if rec is None:
                out.append(State(entry.id, path, True, "kept", f"no receipt record (an older install or yours); remove by hand: rm {path}"))
            elif not path.is_file() or path.is_symlink() or digest(path.read_bytes()) != rec.content:
                out.append(State(entry.id, path, True, "kept", f"changed since setup wrote it; remove by hand if unwanted: rm {path}"))
            else:
                out.append(_guard(State(entry.id, path, True, "removable"), ctx))
        elif entry.id == "bin-links":
            rec = receipt.find(entry.id, path, ctx)
            text = os.readlink(path) if path.is_symlink() else None
            if rec is None:
                out.append(State(entry.id, path, True, "kept", f"no receipt record (an older install or yours); remove by hand: rm {path}"))
            elif text != rec.content:
                out.append(State(entry.id, path, True, "kept", f"no longer the link setup made; remove by hand if unwanted: rm {path}"))
            else:
                out.append(_guard(State(entry.id, path, True, "removable"), ctx))
        elif entry.kind == "span":
            try:
                shape = block_state(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as error:
                out.append(State(entry.id, path, True, "kept", f"unreadable ({error.__class__.__name__})", fails=True))
                continue
            if shape == "none":
                out.append(State(entry.id, path, True, "absent"))
            elif shape == "malformed":
                out.append(State(entry.id, path, True, "kept", "its silex-memory markers are malformed; fix the file by hand", fails=True))
            else:
                out.append(_guard(State(entry.id, path, True, "removable"), ctx, Path(os.path.realpath(path))))
        elif entry.kind == "launchd":
            problem = launchd_problem(ctx.state, path)
            out.append(State(entry.id, path, True, "kept", f"foreign LaunchAgent: {problem}", fails=True) if problem
                       else _guard(State(entry.id, path, True, "removable"), ctx))
        elif entry.id == "index":
            ok = (path.name == "gen" and path.is_dir() and not path.is_symlink()) or (
                path.is_symlink() and canonical(Path(os.path.realpath(path))).is_relative_to(ctx.state / "gen"))
            out.append(_guard(State(entry.id, path, True, "removable"), ctx) if ok
                       else State(entry.id, path, True, "kept", "not an index generation or a link into gen/"))
        elif entry.id == "store-pointer" and receipt.displaced(ctx):
            out.append(State(entry.id, path, True, "kept", "kept while the receipt stays: the rerun it asks for needs this pointer for its store guard"))
        elif entry.id == "receipt" and receipt.displaced(ctx):
            names = ", ".join(r.path for r in receipt.displaced(ctx))
            out.append(State(entry.id, path, True, "kept", f"it still authorises {names}, outside this run's directories; rerun with the "
                                                          "SILEX_MEMORY_BIN_DIR and uv tool dir setup used to remove them"))
        elif entry.id == "interrupted-writes" and (path.is_symlink() or not path.is_file()):
            out.append(State(entry.id, path, True, "kept", "named like a file of ours but not a regular file; inspect it by hand", fails=True))
        else:
            out.append(_guard(State(entry.id, path, True, "removable"), ctx))
    return out


def inspect_all(ctx: Context, flags: set[str] | None = None) -> list[State]:
    receipt = read_receipt(ctx)
    return [s for e in ENTRIES if flags is None or e.flag == "base" or e.flag in flags for s in inspect(e, ctx, receipt)]


def main(argv: list[str]) -> int:
    """`python -m memsync.footprint record <id> <path> <action> <content>`, for setup-machine.sh."""
    if len(argv) != 5 or argv[0] != "record":
        print("usage: python -m memsync.footprint record <id> <path> <created|replaced> <content>", file=sys.stderr)
        return 2
    try:
        record(context(), argv[1], argv[2], argv[3], argv[4])
    except MemsyncError as error:
        print(f"setup: {error}", file=sys.stderr)
        return error.code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
