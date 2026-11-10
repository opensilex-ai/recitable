"""memsync: long-term memory for coding agents, kept in your own Git store and indexed on each machine.

Mutating commands take memsync.lock once, here; the steps they compose never relock.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import EXIT_INDEX, EXIT_INVALID, EXIT_LOCKED, EXIT_OFFLINE, EXIT_OK, MemsyncError, StoreMoved, codex, codex_status, embedding, gitsync, index, records, store

TOOL = Path(__file__).resolve().parents[1]
LOCK_WAIT_SECONDS = 60
REVIEW_CONFIG = "review/config.json"


def state_dir() -> Path:
    return Path(os.environ.get("MEMSYNC_STATE", "~/.memu/orca")).expanduser()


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
def held_lock():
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
                if time.monotonic() >= deadline:
                    raise MemsyncError(EXIT_LOCKED, f"another memsync holds {state / 'memsync.lock'}") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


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
    return f"STALE: index built {built_at()} does not match the repo; run memsync rebuild"


def rebuild(repo: Path, force: bool = False) -> None:
    if not offline_switches_installed():
        print("memsync: warning: memu_offline.pth is missing from memU's environment; rerun bin/setup-machine.sh", file=sys.stderr)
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
    print(f"tool:        {TOOL}")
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
    print(f"offline .pth: {'installed' if offline_switches_installed() else 'MISSING, rerun bin/setup-machine.sh'}")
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
            print(f"index:       STALE, built {built_at()} from different records; run memsync rebuild")
        uncommitted = [e.record.key for e in entries if e.rev == "uncommitted"]
        if uncommitted:
            print(f"uncommitted: {', '.join(uncommitted)}")
    except MemsyncError as error:
        print(f"records:     invalid: {error}")
    last = state / "last-pull.json"
    if last.exists():
        data = json.loads(last.read_text())
        print(f"last pull:   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(data['time']))}, {data['result']}")
    report = codex_status.run(state, TOOL, repo, Path(os.path.expanduser("~")), codex.codex_home())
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
    return 1 if report.failed or capture_report.failed or review_failed else EXIT_OK


def capture_settings(args: argparse.Namespace):
    from .capture import state as capture_state

    if getattr(args, "settings", None):
        return capture_state.Settings.from_json(json.loads(Path(args.settings).read_text()))
    interpreter = str(Path(memu_binary()).resolve().parent / "python")
    return capture_state.default_settings(store_path(), state_dir(), TOOL, interpreter, tool=TOOL)


@contextmanager
def store_lock(path: Path):
    """`memsync.lock` for a caller that captured `path` before it waited. A move may have finished in between."""
    with held_lock():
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


def cmd_review(args: argparse.Namespace) -> int:
    from .capture import cli as capture_cli
    from .review import apply as review_apply
    from .review import daily
    from .review import layout as review_layout

    lay = review_layout(state_dir())
    config = json.loads((lay.root / "config.json").read_text()) if (lay.root / "config.json").is_file() else {}
    config = config if isinstance(config, dict) else {}
    command = getattr(args, "review_command", None) or "run"
    if getattr(args, "check", False):
        from .review import check as review_check

        lines = review_check.run(lay, config)
        for line in lines:
            print(line.text())
        return EXIT_OK if all(line.ok for line in lines) else 1
    if command in ("pair", "login"):
        from .review import pair as review_pair

        if command == "login":
            return review_pair.login(lay)
        app_id = args.app_id or config.get("app_id")
        if not app_id:
            raise MemsyncError(EXIT_INVALID, "review pair needs --app-id (the Lark app id, cli_...)")
        review_pair.pair(lay, app_id=app_id, repo=store_path(), host=args.host)
        return EXIT_OK
    if command == "listen":
        from .review import listener

        if not config.get("repo"):
            raise MemsyncError(EXIT_INVALID, "config.json names no checkout; run memsync review pair")
        listener.serve(lay, config, repo=review_repo(store.read_matching(state_dir(), config["repo"], REVIEW_CONFIG)))
        return EXIT_OK
    if command != "run":
        raise MemsyncError(EXIT_INVALID, f"unknown review command {command!r}")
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
    if state != Path("~/.memu/orca").expanduser():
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
        print("the new store has no remote; connect one with: python3 -m memsync init --store "
              f"{moved.target} --remote <your-private-repo-url>")
    if cmd_status(args) != EXIT_OK:
        print("the move is complete; status reports a separate problem above")
    return EXIT_OK


def cmd_validate(args: argparse.Namespace) -> int:
    entries = records.scan(store_path())
    print(records.count_valid(len(entries)))
    return EXIT_OK


COMMANDS = {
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
    "review": (cmd_review, False),
}
SELF_LOCKING = ("capture", "inbox", "review")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memsync", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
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
    sub.add_parser("validate", help="parse every record (read-only)")
    from .capture import cli

    cli.add_parsers(sub)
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
    handler, mutating = COMMANDS[args.command]
    code = EXIT_OK
    try:
        if mutating:
            with held_lock():
                code = handler(args)
        else:
            code = handler(args)
    except MemsyncError as error:
        print(f"memsync: {error}", file=sys.stderr)
        code = error.code
    if args.command != "status" and args.command not in SELF_LOCKING:
        line = stale_line()
        if line:
            print(line, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
