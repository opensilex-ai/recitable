"""memsync: long-term memory for coding agents, kept in your own Git store and indexed on each machine.

Mutating commands take memsync.lock once, here; the steps they compose never relock.
"""

from __future__ import annotations

import argparse
import dataclasses
import contextlib
import fcntl
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from . import EXIT_INDEX, EXIT_INVALID, EXIT_LOCKED, EXIT_OFFLINE, EXIT_OK, PACKAGE, TOOL, MemsyncError, StoreBusy, StoreMoved, codex, codex_status, command, embedding, gitsync, index, legacy, ontology, records, store
LOCK_WAIT_SECONDS = 60
REVIEW_CONFIG = "review/config.json"


def state_dir() -> Path:
    return Path(os.environ.get("MEMSYNC_STATE", "~/.memu/silex")).expanduser()


def store_path() -> Path:
    return store.read(state_dir())


def memu_binary() -> str:
    explicit = os.environ.get("MEMSYNC_MEMU")
    if explicit:
        return explicit
    # Agents launched from a GUI may not have ~/.local/bin on PATH; uv's tool dir is the fallback.
    return shutil.which("memu") or str(Path("~/.local/share/uv/tools/memu-cli/bin/memu").expanduser())


def offline_switches_installed() -> bool:
    venv = Path(memu_binary()).resolve().parent.parent
    return any(venv.glob("lib/python3*/site-packages/memu_offline.pth"))


def crash_point(name: str) -> None:
    if os.environ.get("MEMSYNC_CRASH_AT") == name:
        os._exit(137)


@contextmanager
def held_lock(wait: bool = True):
    state = state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    state.chmod(0o700)
    fd = os.open(state / "memsync.lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a") as handle:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait:
                    raise StoreBusy(f"another memsync holds {state / 'memsync.lock'}") from None
                if time.monotonic() >= deadline:
                    raise MemsyncError(EXIT_LOCKED, f"another memsync holds {state / 'memsync.lock'}") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def tool_version() -> str:
    """`recitable <version> at ` when this code runs from an installed distribution, else nothing."""
    from importlib import metadata

    try:
        dist = metadata.distribution("recitable")
    except metadata.PackageNotFoundError:
        return ""
    files = dist.files or []
    if not any(dist.locate_file(f).resolve() == (PACKAGE / "__init__.py") for f in files if str(f).endswith("__init__.py")):
        return ""
    return f"recitable {dist.version} at "


def built_at() -> str:
    manifest = index.current_manifest(state_dir())
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(manifest.built_at)) if manifest else "never"


def stale_line() -> str | None:
    try:
        tree_digest = records.digest(records.scan(store_path()))
    except MemsyncError:
        return None
    manifest = index.current_manifest(state_dir())
    if manifest and manifest.digest == tree_digest:
        return None
    return f"STALE: index built {built_at()} does not match the repo; run {command()} rebuild"


def rebuild(repo: Path, force: bool = False) -> None:
    if not offline_switches_installed():
        print(f"memsync: warning: memu_offline.pth is missing from memU's environment; run: {command()} setup", file=sys.stderr)
    result = index.rebuild(repo, state_dir(), memu_binary(), force=force)
    print("index up to date" if result.skipped else f"index rebuilt: {result.generation.name}")


def identity_mismatch(config: dict[str, str]) -> str | None:
    """Why current's manifest does not describe the live endpoint and the installed memU, or None."""
    live = index.current_manifest(state_dir())
    if live is None:
        return "no current generation"
    if live.fingerprint is None or live.memu_commit is None:
        return "the manifest records no embedding fingerprint or memU commit"
    first, second = embedding.fingerprint(config), embedding.fingerprint(config)
    if first != second:
        raise MemsyncError(EXIT_INDEX, "the embedding endpoint is nondeterministic: two probe embeddings differ after rounding; not supported")
    if first != live.fingerprint:
        return "the embedding fingerprint differs from the live endpoint"
    installed = embedding.commit_in(embedding.direct_url_path(embedding.venv_of(memu_binary())))
    if installed != live.memu_commit:
        return "the index was built by another memU version"
    return None


def write_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def cmd_remember(args: argparse.Namespace) -> int:
    embedding.check_local_only(embedding.check_ambient(), "memsync")
    track, name = records.parse_key(args.key)
    repo = store_path()
    records.check_git_clear(repo)
    record = records.validate_fields(track, name, args.description.strip(), args.source.strip(), sys.stdin.read().strip(), args.key)
    # The rest of the tree must already be valid, or the rebuild would refuse after the write; the
    # target itself is excluded so remember can repair an invalid record.
    records.scan(repo, exclude=record.relpath)
    store_record(record, repo)
    crash_point("after-source-write")
    rebuild(repo)
    return EXIT_OK


def store_record(record: records.Record, repo: Path) -> bool:
    """Write the record's file unless it already holds exactly these bytes; True when it wrote. No lock, no rebuild."""
    path = repo / record.relpath
    text = records.serialize(record)
    if path.exists() and path.read_text() == text:
        return False
    write_atomically(path, text)
    print(f"wrote {record.relpath}")
    return True


def cmd_forget(args: argparse.Namespace) -> int:
    embedding.check_local_only(embedding.check_ambient(), "memsync")
    track, name = records.parse_key(args.key)
    repo = store_path()
    records.check_git_clear(repo)
    records.scan(repo, exclude=f"{track}/{name}.md")
    path = repo / f"{track}/{name}.md"
    if path.exists():
        path.unlink()
        print(f"deleted {track}/{name}.md")
    else:
        manifest = index.current_manifest(state_dir())
        if not manifest or [track, name] not in manifest.records:
            raise MemsyncError(EXIT_INVALID, f"{args.key}: no such record in the repo or the index")
        print(f"{args.key} is already gone from the repo; removing it from the index")
    crash_point("after-source-write")
    rebuild(repo)
    return EXIT_OK


def cmd_rebuild(args: argparse.Namespace) -> int:
    force = args.force
    if args.match_identity:
        reason = identity_mismatch(embedding.check_ambient())
        if reason:
            print(f"rebuilding: {reason}")
            force = True
    rebuild(store_path(), force=force)
    return EXIT_OK


def record_pull(result: str, repo: Path) -> None:
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    write_atomically(state_dir() / "last-pull.json", json.dumps({"time": time.time(), "result": result, "head": head}))


def cmd_pull(args: argparse.Namespace) -> int:
    embedding.check_local_only(embedding.check_ambient(), "memsync")
    repo = store_path()
    try:
        result = gitsync.pull(repo)
    except MemsyncError as error:
        record_pull(f"exit {error.code}", repo)
        if error.code == EXIT_OFFLINE:
            raise MemsyncError(EXIT_OFFLINE, f"{error}\nOFFLINE: using index from {built_at()}") from None
        raise
    print("already up to date" if result.before == result.after else f"merged {result.before[:7]}..{result.after[:7]}")
    record_pull("merged", repo)
    rebuild(repo)
    return EXIT_OK


def cmd_publish(args: argparse.Namespace) -> int:
    embedding.check_local_only(embedding.check_ambient(), "memsync")
    repo = store_path()
    if not args.yes:
        print(gitsync.publish(repo, False, socket.gethostname()))
        print("Nothing was changed. Rerun with --yes to commit and push these records.")
        return EXIT_OK
    print(gitsync.publish(repo, True, socket.gethostname()))
    rebuild(repo)
    return EXIT_OK


def cmd_init(args: argparse.Namespace) -> int:
    print(store.init(state_dir(), args.store or store.default_path(), args.remote, Path(os.path.expanduser("~")), TOOL,
                     rebuild, crash_point))
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    print(f"tool:        {tool_version()}{TOOL}")
    try:
        repo = store_path()
    except MemsyncError as error:
        print(f"store:       FAIL {error}")
        return 1
    print(f"store:       {repo}")
    state = state_dir()
    info = index.status(state)
    manifest = index.current_manifest(state)
    print(f"current:     {info.get('current') or 'none'} (built {built_at()})")
    print(f"generations: {info.get('generations', 0)}, {info.get('bytes', 0)} bytes")
    for stray in info.get("strays", []):
        print(f"stray:       {stray['path']} ({stray['bytes']} bytes, {stray['age_hours']:.1f} h old); a pre-index memU store, kept for you to inspect")
    offline = "installed" if offline_switches_installed() else f"MISSING, run: {command()} setup"
    print(f"offline .pth: {offline}")
    try:
        problem = records.interrupted_git(repo)
    except MemsyncError as error:
        problem = str(error)
    if problem:
        print(f"git:         {problem}")
    try:
        entries = records.scan(repo)
        print(f"records:     {len(entries)} in repo, {len(manifest.records) if manifest else 0} in index")
        if manifest and manifest.digest == records.digest(entries):
            print("index:       matches the repo")
        else:
            print(f"index:       STALE, built {built_at()} from different records; run {command()} rebuild")
        uncommitted = [e.record.key for e in entries if e.rev == "uncommitted"]
        if uncommitted:
            print(f"uncommitted: {', '.join(uncommitted)}")
    except MemsyncError as error:
        print(f"records:     invalid: {error}")
    last = state / "last-pull.json"
    if last.exists():
        data = json.loads(last.read_text())
        print(f"last pull:   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(data['time']))}, {data['result']}")
    from .evolve import cli as evolve_cli

    evolve_failed = False
    try:
        for line in evolve_cli.status_lines(repo, state):
            print(line)
            evolve_failed = evolve_failed or " FAIL " in f" {line} "
    except MemsyncError as error:
        print(f"evolve:      FAIL {error}")
        evolve_failed = True
    report = codex_status.run(state, repo, Path(os.path.expanduser("~")), codex.codex_home())
    for line in report.lines:
        print(line)
    from .capture import status as capture_status

    capture_report = capture_status.run(capture_settings(args), Path(os.path.expanduser("~")), time.time())
    for line in capture_report.lines:
        print(line)
    from .review import daily as review_daily
    from .review import layout as review_layout

    review_lines = review_daily.status_lines(review_layout(state))
    for line in review_lines:
        print(line)
    review_failed = any(line.split()[1:2] == ["FAIL"] for line in review_lines)
    return 1 if report.failed or capture_report.failed or review_failed or evolve_failed else EXIT_OK


def capture_settings(args: argparse.Namespace):
    from .capture import state as capture_state

    if getattr(args, "settings", None):
        return capture_state.Settings.from_json(json.loads(Path(args.settings).read_text()))
    interpreter = str(Path(memu_binary()).resolve().parent / "python")
    return capture_state.default_settings(store_path(), state_dir(), TOOL, interpreter, tool=TOOL)


@contextmanager
def store_lock(path: Path, wait: bool = True):
    """`memsync.lock` for a caller that captured `path` before it waited. A move may have finished in between.
    With wait=False a held lock raises StoreBusy at once (the Lark worker retries later)."""
    with held_lock(wait):
        try:
            current = store_path()
        except MemsyncError as error:
            raise StoreMoved(str(error)) from None
        if current.resolve() != path.resolve():
            raise StoreMoved(f"the record store moved to {current}; rerun")
        yield


def remember_checks(record: records.Record, repo: Path) -> None:
    embedding.check_local_only(embedding.check_ambient(), "memsync")
    records.check_git_clear(repo)
    records.scan(repo, exclude=record.relpath)


def cmd_capture(args: argparse.Namespace) -> int:
    from .capture import cli

    return cli.capture_command(args, capture_settings(args))


def cmd_inbox(args: argparse.Namespace) -> int:
    from .capture import cli

    path = store_path()
    repo = cli.Repo(path=path, held_lock=lambda: store_lock(path),
                    checks=lambda record: remember_checks(record, path),
                    store_record=lambda record: store_record(record, path),
                    rebuild=lambda: rebuild(path))
    return cli.inbox_command(args, capture_settings(args), repo)


def cmd_seed(args: argparse.Namespace) -> int:
    from . import seed
    from .capture import cli

    path = store_path()
    repo = cli.Repo(path=path, held_lock=lambda: store_lock(path),
                    checks=lambda record: remember_checks(record, path),
                    store_record=lambda record: store_record(record, path),
                    rebuild=lambda: rebuild(path))
    return seed.seed_command(args, Path(os.path.expanduser("~")), state_dir(), repo, print)


def review_rebuild(path: Path):
    """One index rebuild for the configured checkout, under memsync.lock as `cmd_rebuild` does."""
    def rebuild_here() -> None:
        with store_lock(path):
            rebuild(repo=path)

    return rebuild_here


def review_repo(path: Path):
    """The accept Repo for the review listener: records go to `path`, not to the path this code runs from."""
    from .capture import cli

    return cli.Repo(path=path, held_lock=lambda: store_lock(path),
                    checks=lambda record: remember_checks(record, path),
                    store_record=lambda record: store_record(record, path),
                    rebuild=review_rebuild(path))


def needs_lark(command: str, args: argparse.Namespace, config: dict) -> bool:
    """Whether this review path imports lark_oapi: pairing, the listener, and a run whose effective channel is lark."""
    if command in ("pair", "listen"):
        return True
    return command == "run" and (getattr(args, "channel", None) or config.get("channel", "terminal")) == "lark"


def lark_importable() -> bool:
    try:
        import lark_oapi  # noqa: F401
    except ImportError:
        return False
    return True


REVIEW_BOOTSTRAP = "import sys; sys.path.insert(0, sys.argv.pop(1)); from memsync.__main__ import main; sys.exit(main(sys.argv[1:]))"


def rerun_in_review_venv(argv: list[str]) -> int:
    """lark_oapi lives only in the hashed review venv: build or reuse it as setup does, then run this same command
    there, importing this install's memsync from TOOL. The working directory stays the caller's, so relative paths
    in the arguments and in MEMSYNC_STATE keep their meaning. A second failure in that venv stops instead of looping."""
    if os.environ.get("MEMSYNC_REVIEW_VENV"):
        print(f"review: FAIL lark-oapi unimportable in {sys.executable}", file=sys.stderr)
        return 1
    base = Path(memu_binary()).resolve().parent / "python"
    proc = subprocess.run([sys.executable, str(PACKAGE / "bin" / "install_review_agents.py"), "--venv-only",
                           "--interpreter", str(base), "--state", str(state_dir())], capture_output=True, text=True)
    lines = proc.stdout.strip().splitlines()
    if proc.returncode != 0 or not lines:
        raise MemsyncError(EXIT_INVALID, f"the review venv could not be built: {proc.stderr.strip() or proc.returncode}")
    venv_python = lines[-1]
    print(f"review: running in {venv_python}", file=sys.stderr)
    os.environ["MEMSYNC_REVIEW_VENV"] = "1"
    os.execv(venv_python, [venv_python, "-I", "-c", REVIEW_BOOTSTRAP, str(TOOL), *argv])
    return 1


def cmd_review(args: argparse.Namespace) -> int:
    from .capture import cli as capture_cli
    from .review import apply as review_apply
    from .review import daily
    from .review import layout as review_layout

    lay = review_layout(state_dir())
    config = json.loads((lay.root / "config.json").read_text()) if (lay.root / "config.json").is_file() else {}
    config = config if isinstance(config, dict) else {}
    sub = getattr(args, "review_command", None) or "run"
    if getattr(args, "check", False):
        from .review import check as review_check

        lines = review_check.run(lay, config)
        for line in lines:
            print(line.text())
        return EXIT_OK if all(line.ok for line in lines) else 1
    if needs_lark(sub, args, config) and not lark_importable():
        return rerun_in_review_venv(getattr(args, "argv", None) or sys.argv[1:])
    if sub in ("pair", "login"):
        from .review import pair as review_pair

        if sub == "login":
            return review_pair.login(lay)
        app_id = args.app_id or config.get("app_id")
        if not app_id:
            raise MemsyncError(EXIT_INVALID, "review pair needs --app-id (the Lark app id, cli_...)")
        review_pair.pair(lay, app_id=app_id, repo=store_path(), host=args.host)
        return EXIT_OK
    if sub == "listen":
        from .review import listener

        if not config.get("repo"):
            raise MemsyncError(EXIT_INVALID, f"config.json names no checkout; run {command()} review pair")
        listener.serve(lay, config, repo=review_repo(store.read_matching(state_dir(), config["repo"], REVIEW_CONFIG)))
        return EXIT_OK
    if sub != "run":
        raise MemsyncError(EXIT_INVALID, f"unknown review command {sub!r}")
    name = getattr(args, "channel", None) or config.get("channel", "terminal")
    operator = config.get("open_id") or "terminal"
    channel = daily.channel_for(name, operator=operator, config=config)
    repo_path = store.read_matching(state_dir(), config.get("repo"), REVIEW_CONFIG)
    host = config.get("host", "Mac")
    capture_args = argparse.Namespace(since=3 * 86400, idle=1800, budget=900, quiet=True, model=None, retry=None,
                                      discard=None, check=False, settings=getattr(args, "settings", None))
    result = daily.run(lay, channel, repo_path=repo_path, host=host,
                       capture=lambda: capture_cli.capture_command(capture_args, capture_settings(capture_args)),
                       budget=getattr(args, "budget", 200), rebuild=review_rebuild(repo_path))
    print(f"review: judged {result['judged']}, kept {result['kept']}, shown {result['shown']}, "
          f"sent {int(bool(result['sent']))}, skipped {result['skipped'] or 'no'}")
    if result["digest"]:
        repo = review_repo(repo_path)
        applied = 0
        # The terminal is local, so the press operator is the channel's own identity, not a remote open_id.
        for press in channel.presses():
            outcome = review_apply.apply(lay, press, repo=repo, channel=channel, host=host, operator=operator)
            applied += 1
            print(f"review: {press.action} -> {outcome['outcome']}")
        print(f"review: {applied} press(es) applied")
    return EXIT_OK


def cmd_move_store(args: argparse.Namespace) -> int:
    from . import move

    state = state_dir()
    if state != Path("~/.memu/silex").expanduser():
        # The agents' plists carry no state variable, so they could only ever be reinstalled against the default.
        raise MemsyncError(EXIT_INVALID, "move-store runs only on the default state directory; unset MEMSYNC_STATE")
    context = move.Context(state=state, home=Path(os.path.expanduser("~")), tool=TOOL, rebuild=rebuild, checkpoint=crash_point)
    if args.abort:
        print(move.abort(context))
        return EXIT_OK
    if not args.to:
        raise MemsyncError(EXIT_INVALID, "move-store needs --to PATH, or --abort")
    moved = move.run(context, Path(args.to), args.remote)
    print(f"record store: moved to {moved.target}")
    print(f"the old store is untouched at {moved.source}; nothing deleted it")
    if moved.shape == "fresh":
        print(f"the new store has no remote; connect one with: {command()} init --store "
              f"{moved.target} --remote <your-private-repo-url>")
    if cmd_status(args) != EXIT_OK:
        print("the move is complete; status reports a separate problem above")
    return EXIT_OK


def cmd_evolve(args: argparse.Namespace) -> int:
    """`evolve`, `digest`, `retract`, `restore` and `lesson`; each takes memsync.lock itself where it writes."""
    from .evolve import cli as evolve_cli

    repo = store_path()
    ctx = evolve_cli.Context(repo, state_dir(), Path(os.path.expanduser("~")), lambda: rebuild(repo), lambda: store_lock(repo),
                             signals_runner=evolve_signals_runner, lock_nowait=lambda: store_lock(repo, wait=False))
    ctx = dataclasses.replace(ctx, signals_runner=lambda store, a, dry: evolve_signals_runner(ctx, store, a, dry))
    return evolve_cli.dispatch(ctx, args)


def evolve_signals_runner(ctx, store_, args: argparse.Namespace, dry_run: bool) -> dict:
    """M1 and M2 with the private capture model server and the local embedding endpoint (loopback only)."""
    from .capture import cli as capture_cli
    from .capture import extract
    from .capture import server as srv
    from .capture import state as capture_state
    from .evolve import cli as evolve_cli
    from .evolve import signals

    settings = capture_settings(argparse.Namespace())
    lay = capture_state.layout(settings.state, settings.repo)
    values = embedding.check_ambient()
    embedding.check_local_only(values, "evolve")
    since = capture_cli.duration(getattr(args, "since", "14d")) if dry_run else None
    with srv.running(lay, settings) as server:
        def ask(task, turns):
            answer = extract.ask(settings, lay, server.url(), server.model, turns, task=task)
            if answer.kind != "ok":
                raise signals.ModelFailure(answer.reason)
            return answer.items

        def embed(text):
            return embedding.embed(values["MEMU_BASE_URL"], values["MEMU_EMBED_MODEL"], text)

        return evolve_cli.run_signals(ctx, store_, ask, embed, since=since, budget=getattr(args, "budget", 900),
                                      dry_run=dry_run)


def cmd_validate(args: argparse.Namespace) -> int:
    repo = store_path()
    entries = records.scan(repo)
    evolve = ontology.scan_published(repo)
    print(records.count_valid(len(entries)) + (f"; {len(evolve)} evolve files valid" if evolve else ""))
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import doctor

    return doctor.run(args, sys.modules[__name__])


def cmd_uninstall(args: argparse.Namespace) -> int:
    """`uninstall`: preview (no locks, writes nothing) or a run that holds every writer's lock to its end."""
    from . import footprint, uninstall

    footprint.refuse_relocated()
    ctx = footprint.context()
    return uninstall.run(ctx) if args.yes else uninstall.preview(ctx)


SETUP_PARTIAL = "setup may stop part-way (a failed check or an unrecognised import copy); uninstall removes whatever it wrote"
SETUP_LINKS_MAYBE = ("setup links it only when your login shell cannot find memu-claude-code; "
                     "that check runs your shell's startup files")
NEVER_WRITTEN = ("memu-mirrors", "store-staging", "index-stray", "capture-state", "review-state", "doctor-mirrors",
                 "interrupted-writes-elsewhere")


def setup_guard_message(home: Path) -> str | None:
    """What `codex_setup_guard.guard` would stop setup with, or None. The guard only reads."""
    guard = codex.load_bin("codex_setup_guard")
    printed = io.StringIO()
    with contextlib.redirect_stderr(printed):
        code = guard.guard(home)
    if code == 0:
        return None
    message = printed.getvalue().strip()
    for prefix in ("setup: ", "setup:"):
        if message.startswith(prefix):
            return message[len(prefix):].strip()
    return message or "the setup guard refused this machine"


def setup_hooks_feature(config: Path) -> bool | None:
    """`[features] hooks` from Codex's config.toml, read without running codex (which writes its own state)."""
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    features = data.get("features") if isinstance(data, dict) else None
    value = features.get("hooks") if isinstance(features, dict) else None
    return value if isinstance(value, bool) else None


def setup_preflight(home: Path, codex_home: Path, codex_present: bool) -> list[str]:
    """The prerequisites setup checks first, as the lines the dry run prints. Runs nothing that writes."""
    lines: list[str] = []

    def stop(message: str) -> None:
        lines.append(f"would stop: {message}")

    if shutil.which("uv") is None:
        stop("uv is required (brew install uv)")
    if shutil.which("git") is None:
        stop("git is required")
    ollama = shutil.which("ollama")
    if ollama is None:
        stop("ollama is required (brew install ollama)")
    else:
        try:
            listed = subprocess.run([ollama, "list"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            listed = ""
        if not any(line.startswith("nomic-embed-text") for line in listed.splitlines()):
            stop("run: ollama pull nomic-embed-text (and make sure ollama is running)")
    if sys.version_info < (3, 12):
        stop(f"memsync needs Python >= 3.12; {sys.executable} is older")
    guard = setup_guard_message(home)
    if guard:
        stop(guard)
    if codex_present:
        hooks = setup_hooks_feature(codex_home / "config.toml")
        if hooks is False:
            stop("Codex hooks are disabled; run: codex features enable hooks")
        elif hooks is None:
            lines.append("maybe (setup checks codex features list; hooks may be on by default)")
    return lines


def describe_path(path: Path) -> str:
    """What sits at this path, for the dry run's detail."""
    if path.is_symlink():
        try:
            return f"{path}, a link to {os.readlink(path)}"
        except OSError:
            return f"{path}, a link"
    if path.is_dir():
        return f"{path}, a directory"
    return f"{path}, a file"


def block_verb(ident: str, path: Path, present: bool) -> tuple[str, str, str | None]:
    """The dry run's verb for the instruction block in a file setup may append to."""
    if not present:
        return "create", "", None
    block = codex.load_bin("install_block")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        reason = getattr(error, "strerror", None) or error.__class__.__name__
        return "skip (unreadable)", "(setup stops here)", f"{path} is unreadable ({reason}); fix it by hand, then rerun setup"
    try:
        block.block_span(text, str(path))
    except block.MarkerError as error:
        return "skip (malformed markers)", "(setup stops here)", str(error)
    template = TOOL / "memsync" / "config" / ("claude-block.md" if ident == "claude-block" else "codex-block.md")
    if block.current_block(text) == block.rendered(template, command()):
        return "already", "", None
    return "change", "(setup writes the current block)", None


def venv_verb(ctx, path: Path, present: bool) -> tuple[str, str, str | None]:
    """The dry run's verb for memU's venv, or for one of uv's links to its entry points."""
    commit = embedding.commit_in(embedding.direct_url_path(ctx.venv))
    current = commit == embedding.MEMU_COMMIT
    if path == ctx.venv:
        if not present:
            return "create", "", None
        if current:
            return "already", "", None
        if commit is None:
            return "change", "(memU here records no commit; setup installs the pinned one)", None
        return "change", f"(memU {commit[:7]} to {embedding.MEMU_COMMIT[:7]})", None
    if present:
        return "already", "", None
    if current:
        return "skip (uv writes it only when it installs memU)", "", None
    return "create", "", None


def setup_verb(entry, path: Path, ctx, codex_present: bool) -> tuple[str, str, str | None]:
    """(verb, detail, what setup would stop on) for one path of one entry, decided by reading only."""
    present = os.path.lexists(path)
    is_link = path.is_symlink()
    ident = entry.id
    if ident == "agents-import-copy":
        found = codex.load_bin("codex_setup_guard").import_copy(ctx.home)
        if found is None:
            return "skip (no import copy)", "", None
        if found[1] == "recognised":
            return "trash", "(moved to the Trash; nothing to undo)", None
        return "skip (not a recognised import copy)", "(setup stops on it)", None
    if ident == "bin-links":
        if present and path.is_dir() and not is_link:
            return "skip (directory)", "", None
        if is_link and os.readlink(path) == str(ctx.venv / "bin" / path.name):
            return "already", "", None
        detail = f"(would replace {describe_path(path)})" if present else ""
        return f"maybe ({SETUP_LINKS_MAYBE})", detail, None
    if ident == "offline-pth":
        # Setup compares bytes first (cmp follows a symlink) and only refuses a destination it would have to write.
        ours = (TOOL / "memsync" / "config" / "memu_offline.pth").read_bytes()
        try:
            same = path.is_file() and path.read_bytes() == ours
        except OSError:
            same = False
        if same:
            return "already", "", None
        if present and (is_link or not path.is_file()):
            return ("skip (destination is not a regular file)", "(setup stops before writing through it)",
                    f"refusing to write through {path}: it is a symlink or not a regular file; fix it by hand")
        if not present:
            return "create", "", None
        return "change", "(setup writes its own copy)", None
    if ident == "telemetry-line":
        if not present:
            return "create", "", None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return "skip (unreadable)", "", None
        if any(line.startswith("MEMU_TELEMETRY=") for line in text.splitlines()):
            return "already", "", None
        return "change", "(setup appends MEMU_TELEMETRY=0)", None
    if ident in ("claude-block", "codex-block"):
        return block_verb(ident, path, present)
    if ident in ("claude-block-backup", "codex-block-backup"):
        if present:
            return "already", "", None
        target = ctx.home / ".claude" / "CLAUDE.md" if ident == "claude-block-backup" else ctx.codex_home / "AGENTS.md"
        if os.path.lexists(target):
            return "create", "", None
        return "skip (setup writes it only when the file already exists)", "", None
    if ident == "locks":
        if path.name == "probe.lock":
            return "skip (not written by setup)", "", None
        if path.name == "codex-install.lock" and not codex_present:
            return "skip (no ~/.codex)", "", None
        return ("already", "", None) if present else ("create", "", None)
    if ident in NEVER_WRITTEN:
        return "skip (not written by setup)", "", None
    if ident == "memu-venv":
        return venv_verb(ctx, path, present)
    if ident == "interrupted-writes" or (ident == "index" and path.name.startswith("current.tmp-")):
        return "skip (left by an interrupted run)", "", None
    if ident == "receipt" and not present:
        return "maybe (setup records a .pth or link it creates or replaces)", "", None
    if ident == "codex-entry":
        if not present:
            return "create", "", None
        from . import footprint

        try:
            ours = footprint.our_groups(path)
        except (OSError, ValueError):
            return "skip (config.toml is unreadable)", "", None
        if ours:
            return "already", "(setup replaces it when the hook bundle changed)", None
        return "change", "(setup adds the hook group)", None
    return ("already", "", None) if present else ("create", "", None)


def setup_listing(ctx, flags: set[str], codex_present: bool) -> tuple[list[str], list[str]]:
    """One line per path of each entry the flags bring in, and the stops found while reading them."""
    from . import footprint

    lines: list[str] = []
    stops: list[str] = []
    for entry in footprint.ENTRIES:
        if entry.flag == "codex" and not codex_present:
            for path in footprint.paths(entry, ctx):
                lines.append(f"skip (no ~/.codex) {entry.id} {path}")
            continue
        if entry.flag in ("capture", "review", "evolve") and entry.flag not in flags:
            continue
        for path in footprint.paths(entry, ctx):
            verb, detail, stop = setup_verb(entry, path, ctx, codex_present)
            if stop:
                stops.append(stop)
            if entry.flag in ("capture", "review") or entry.flag == "evolve" and "evolve-host" in flags:
                detail = f"{detail} (only if the check passes)".strip()
            line = f"{verb} {entry.id} {path}"
            lines.append(f"{line} {detail}" if detail else line)
            if entry.id == "codex-entry" and verb in ("change", "already") and os.path.lexists(path):
                backup = path.with_name(footprint.CODEX_BACKUP_PLACEHOLDER)
                lines.append(f"maybe (setup backs config.toml up before it changes it) codex-config-backups {backup}")
    return lines, stops


def setup_preview(args: argparse.Namespace) -> int:
    """`setup --dry-run`: what setup would change, decided by reading only, writing nothing."""
    from . import footprint

    footprint.refuse_relocated()
    print("DRY RUN: nothing was written")
    print(SETUP_PARTIAL)
    home = Path.home()
    codex_home = footprint.canonical(home / ".codex")
    codex_present = codex_home.is_dir()
    for line in setup_preflight(home, codex_home, codex_present):
        print(line)
    for line in legacy.pending(home, codex_home):
        print(f"would migrate from {legacy.OLD}: {line}")
    if shutil.which("uv") is None:
        return EXIT_OK
    # `--store P` names the store setup would create, which the listing must name before any pointer exists.
    target = Path(args.store).expanduser().absolute() if args.store else None
    try:
        ctx = footprint.context(store_target=target)
    except MemsyncError as error:
        print(f"would stop: {error}")
        return EXIT_OK
    flags = {"capture"} if args.capture else set()
    if args.review:
        flags.add("review")
    if args.evolve:
        flags |= {"evolve", f"evolve-{args.evolve}"}
    lines, stops = setup_listing(ctx, flags, codex_present)
    if args.lark:
        from .evolve import cardindex
        lines.append(f"create evolve-listener {ctx.launch_agents / (cardindex.LISTENER_LABEL + '.plist')} "
                     "(only if the review venv exists and Lark is paired; replaces a review listener on this Mac)")
    if args.evolve == "host" and ctx.store is not None:
        lines.append(f"commit evolve-host {ctx.store / 'evolve' / 'host.json'} (this Mac becomes the evolve host; shared when you publish)")
    for stop in stops:
        print(f"would stop: {stop}")
    for line in lines:
        print(line)
    print("leaves this machine:")
    for text in footprint.outbound(flags):
        print(f"  {text}")
    if args.store_remote:
        print(f"  the record store is cloned from {args.store_remote} (a fetch; no records are sent)")
    return EXIT_OK


@contextmanager
def setup_gate():
    """Hold ~/.memu/silex/setup.lock for a whole setup run, so its steps cannot race an uninstall. Never delete it."""
    state = state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state / "setup.lock"
    lock = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MemsyncError(EXIT_LOCKED, f"setup: {lock_path} is held; an uninstall or another setup is running, rerun when it ends") from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        os.close(lock)


def cmd_setup(args: argparse.Namespace) -> int:
    """Run the setup script with this interpreter. A real run holds setup.lock throughout; --dry-run runs no script."""
    from . import footprint, how_installed, legacy

    if args.lark and args.evolve != "host":
        raise MemsyncError(EXIT_INVALID, "--lark needs --evolve host: the Lark listener runs on the evolve host only")
    if args.dry_run:
        return setup_preview(args)
    if how_installed() == "other":
        raise MemsyncError(EXIT_INVALID, "setup writes this install's path into your agents' instructions, and this "
                                         "environment may not last (uvx, uv run, pipx, a hand-made venv). Install "
                                         "with uv tool install, then run memsync setup")
    argv = (["--capture"] * args.capture + ["--review"] * args.review + (["--evolve", args.evolve] if args.evolve else [])
            + ["--lark"] * args.lark)
    # The script works from TOOL, so a path the caller typed is made absolute here, against the caller's directory.
    if args.store:
        argv += ["--store", str(Path(args.store).expanduser().absolute())]
    if args.store_remote:
        remote = Path(args.store_remote).expanduser()
        argv += ["--store-remote", str(remote.absolute()) if remote.exists() else args.store_remote]
    script = PACKAGE / "bin" / "setup-machine.sh"
    home = Path.home()
    codex_home = footprint.canonical(home / ".codex")
    # The script's guard stops a relocated run (MEMSYNC_STATE, CODEX_HOME) itself; the migration knows only the defaults.
    default_layout = os.environ.get("MEMSYNC_STATE") is None and os.environ.get("CODEX_HOME") is None
    say = lambda line: print(f"setup: {line}", flush=True)
    if default_layout:
        if legacy.pending(home, codex_home):
            stops = [line for line in setup_preflight(home, codex_home, codex_home.is_dir()) if line.startswith("would stop: ")]
            if stops:
                raise MemsyncError(EXIT_INVALID, f"nothing was moved from the {legacy.OLD} layout yet: " + stops[0][len("would stop: "):])
        flags = {name for name in ("capture", "review", "evolve", "lark") if getattr(args, name)}
        legacy.migrate(home, codex_home, flags, say=say)
    elif os.environ.get("MEMSYNC_STATE") is None:
        # CODEX_HOME alone: the gate below would create the new state directory beside the legacy one.
        legacy.refuse_unmigrated(home)
    with setup_gate():
        code = subprocess.run(["/bin/bash", str(script), *argv], env={**os.environ, "MEMSYNC_PYTHON": sys.executable}).returncode
    if code == EXIT_OK and default_layout:
        legacy.finish(home, say=say)
    return code


COMMANDS = {
    "setup": (cmd_setup, False),
    "init": (cmd_init, True),
    "remember": (cmd_remember, True),
    "forget": (cmd_forget, True),
    "rebuild": (cmd_rebuild, True),
    "pull": (cmd_pull, True),
    "publish": (cmd_publish, True),
    "status": (cmd_status, False),
    "move-store": (lambda args: cmd_move_store(args), True),
    "validate": (cmd_validate, False),
    "capture": (cmd_capture, False),
    "inbox": (cmd_inbox, False),
    "seed": (cmd_seed, False),
    "review": (cmd_review, False),
    "doctor": (cmd_doctor, False),
    "uninstall": (cmd_uninstall, False),
    "evolve": (cmd_evolve, False),
    "digest": (cmd_evolve, False),
    "retract": (cmd_evolve, False),
    "restore": (cmd_evolve, False),
    "lesson": (cmd_evolve, False),
}
SELF_LOCKING = ("capture", "inbox", "seed", "review", "doctor", "uninstall", "evolve", "digest", "retract", "restore", "lesson")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memsync", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("setup", help="set this machine up: memU, the agent instructions, the store, and the Codex host")
    p.add_argument("--capture", action="store_true", help="also install (or refresh) the capture agent")
    p.add_argument("--review", action="store_true", help="also install (or refresh) the review agents")
    p.add_argument("--evolve", choices=("host", "scan"), help="also install the evolve agent: host on one Mac (needs the capture check), scan on the others")
    p.add_argument("--lark", action="store_true", help="with --evolve host: also install the Lark listener for the card's retract and restore buttons")
    p.add_argument("--store", help="the record store to create or adopt")
    p.add_argument("--store-remote", help="clone the record store from this remote")
    p.add_argument("--dry-run", action="store_true", help="show what setup would change, without changing anything")
    p = sub.add_parser("init", help="create or adopt this machine's record store, and index it (setup runs this)")
    p.add_argument("--store", type=Path, help=f"where the store lives (default {store.default_path()})")
    p.add_argument("--remote", help="the store's Git remote: cloned when the store is new, added as origin otherwise")
    p = sub.add_parser("remember", help="write a record (body on stdin) and reindex")
    p.add_argument("key", help="<track>/<name>, e.g. memory/favourite-editor")
    p.add_argument("--description", required=True)
    p.add_argument("--source", required=True)
    p = sub.add_parser("forget", help="delete a record and reindex")
    p.add_argument("key")
    p = sub.add_parser("rebuild", help="rebuild the local index from the records")
    p.add_argument("--force", action="store_true", help="build even when the records are unchanged")
    p.add_argument("--match-identity", action="store_true", help="build when current's manifest does not match the embedding endpoint and the installed memU")
    sub.add_parser("pull", help="fetch and merge origin/main, then reindex")
    p = sub.add_parser("publish", help="show (or with --yes commit and push) record changes")
    p.add_argument("--yes", action="store_true")
    move_store = sub.add_parser("move-store", help="move this machine's record store; rerun to finish an interrupted move")
    move_store.add_argument("--to", help="the new store path")
    move_store.add_argument("--remote", help="clone this published store instead, for a second Mac")
    move_store.add_argument("--abort", action="store_true", help="undo an unfinished move that has not committed")
    sub.add_parser("status", help="show index, repo, sync and Codex host state; exit 1 on any FAIL line")
    p = sub.add_parser("uninstall", help="remove what setup left: the hooks, the instruction blocks and the agents")
    p.add_argument("--yes", action="store_true", help="remove; without it, only list what would be removed")
    sub.add_parser("validate", help="parse every record (read-only)")
    p = sub.add_parser("doctor", help="prove memory reaches a real agent: a reserved record, one question per host, then cleanup")
    p.add_argument("--yes", action="store_true", help="run the check (without it, only say what it would do)")
    p.add_argument("--host", choices=("claude", "codex", "all"), default="all")
    p.add_argument("--timeout", type=int, default=240, help="seconds per host (default 240)")
    from .capture import cli

    cli.add_parsers(sub)
    p = sub.add_parser("seed", help="import Claude Code's auto memory files as records, one at a time")
    ssub = p.add_subparsers(dest="seed_command")
    q = ssub.add_parser("list", help="files that could become records, and why the others are hidden (the default)")
    group = q.add_mutually_exclusive_group()
    group.add_argument("--types", help="comma-separated types to list (default user,feedback,reference)")
    group.add_argument("--all-types", action="store_true", help="also list project notes, untyped files and other types")
    q = ssub.add_parser("show", help="one file: where it is, its type and its whole body")
    q.add_argument("id")
    q = ssub.add_parser("accept", help="turn one or more files into records")
    q.add_argument("ids", nargs="+", metavar="id")
    q.add_argument("--name", help="record name to use instead of the proposed one (one id only)")
    q = ssub.add_parser("reject", help="never propose this file again")
    q.add_argument("ids", nargs="+", metavar="id")
    from .evolve import cli as evolve_cli

    evolve_cli.add_parsers(sub)
    p = sub.add_parser("review", help="the daily review card: judge candidates and push one card (plan 2026-11-08)")
    p.add_argument("--check", action="store_true",
                   help="check the Lark app (REST only), pairing, one synthetic judge call, the checkout, memU and one local embedding")
    rsub = p.add_subparsers(dest="review_command")
    r = rsub.add_parser("pair", help="bind your Lark user: print a code and wait for `pair <code>` in a direct message")
    r.add_argument("--app-id", help="the Lark app id (cli_...); default: config.json")
    r.add_argument("--host", help="the host label on the card (default: config.json, else Mac)")
    rsub.add_parser("login", help="log the judge into its own Codex home (never ~/.codex)")
    rsub.add_parser("listen", help="run the Lark listener; the review-listener LaunchAgent runs this")
    r = rsub.add_parser("run", help="run one review day: capture, judge, build, send")
    r.add_argument("--budget", type=int, default=200, help="candidates judged in this run (default 200)")
    r.add_argument("--channel", help="channel to use (default: config.json, else terminal)")
    r.add_argument("--settings", type=Path, help="settings.json of an installed capture bundle")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.argv = list(sys.argv[1:] if argv is None else argv)
    handler, mutating = COMMANDS[args.command]
    code = EXIT_OK
    try:
        if args.command != "setup" and os.environ.get("MEMSYNC_STATE") is None:
            legacy.refuse_unmigrated(Path.home())
        if mutating:
            with held_lock():
                code = handler(args)
        else:
            code = handler(args)
    except MemsyncError as error:
        print(f"memsync: {error}", file=sys.stderr)
        code = error.code
    if args.command not in ("status", "setup") and args.command not in SELF_LOCKING:
        line = stale_line()
        if line:
            print(line, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
