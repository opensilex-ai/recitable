"""`lesson list|accept|reject`: the owner's per-lesson review of pending M2 lessons (accept and reject run on the evolve host)."""

from __future__ import annotations

import argparse

from .. import EXIT_INVALID, EXIT_OK, MemsyncError, command, ontology
from . import cli, digest, retire


def _invalid(message: str) -> MemsyncError:
    return MemsyncError(EXIT_INVALID, message)


def cmd_list(ctx: cli.Context, args: argparse.Namespace) -> int:
    """Every pending lesson, printed as the local digest prints it. Read only."""
    names = cli._host_name(ctx.repo)
    elsewhere = next(iter(names.values())) if names and ontology.host_id(ctx.state, create=False) not in names else None
    store = ctx.store(dry_run=True)
    view = store.view()
    if not view.pending:
        print(f"pending lessons live on the evolve host ({elsewhere}); run `{command()} lesson list` there"
              if elsewhere else "no pending lessons")
        return EXIT_OK
    words = cli.local_words(ctx.state)
    for index, key in enumerate(sorted(view.pending)):
        item = cli.pending_item(view, key, words, ctx.repo, store.local)
        print(("\n" if index else "") + "\n".join(digest.local_item(item, False, command())))
    if elsewhere:
        # A Mac that gave up the host role keeps the lessons it found; the new host never had them.
        print(f"\nthese lessons are on this Mac, but the evolve host ({elsewhere}) is another one; accept and reject "
              "need this Mac to be the host again")
    return EXIT_OK


def _only_pending(view: ontology.View, key: str) -> ontology.Pending | None:
    """The key's pending lesson, or None when it is not pending; a record that holds the name too is refused."""
    where = view.locations.get(key, [])
    if "pending" not in where:
        return None
    if where != ["pending"]:
        raise _invalid(f"a record now holds the name {key}; rename or forget that record, then rerun")
    return view.pending[key]


def _already_accepted(ctx: cli.Context, store: ontology.Store, view: ontology.View, key: str) -> bool:
    if ontology.state_of(view, key) != "active":
        return False
    latest = retire._latest_action(retire._actions(ctx.repo, store.local), key, "active")
    return bool(latest) and latest.get("rule") == cli.OWNER_ACCEPT and latest.get("from") == "pending"


def cmd_accept(ctx: cli.Context, args: argparse.Namespace) -> int:
    """Turn one pending lesson into a manual record. Without --yes it shows the record and changes nothing.

    The pending file's deletion, the record write and the action are one `Store.apply`, so a crash converges: a rerun
    after it finds the record active with an owner-accept action from pending and only repairs the index."""
    from .. import records

    key = args.key
    records.parse_key(key)
    with ctx.lock():
        ontology.require_host(ctx.repo, ctx.state)
        store = ctx.store()
        done = store.recover()
        if done:
            print(f"recovered an interrupted transition: {done}")
        view = store.view()
        pending = _only_pending(view, key)
        if pending is None:
            if _already_accepted(ctx, store, view, key):
                ctx.reindex()
                print(f"already accepted: {key}")
                return EXIT_OK
            raise _invalid(f"{key} is not a pending lesson; `{command()} lesson list` lists them")
        if not args.yes:
            methods = dict.fromkeys(e.method for e in pending.unit.evidence)
            print(f"would write {ontology.record_path(key)}:")
            print(pending.record, end="")
            print("evidence: " + ", ".join(digest.evidence_label(m) for m in methods))
            print("accepting makes the record retrievable by cloud sessions, and `publish --yes` shares it")
            print(f"to accept it: {command()} lesson accept {key} --yes")
            return EXIT_OK
        outcome = store.apply({store.local.pending(key): None, ctx.repo / ontology.record_path(key): pending.record.encode()},
                              rule=cli.OWNER_ACCEPT, reindex=ctx.reindex)
    if not outcome.applied:
        print(f"skipped: uncommitted changes in {', '.join(outcome.skipped)}; publish or revert them first")
        return 1
    print(f"accepted {key}; share it with `{command()} publish --yes`; undo with `{command()} retract {key}`")
    return EXIT_OK


def cmd_reject(ctx: cli.Context, args: argparse.Namespace) -> int:
    from .. import records

    key = args.key
    records.parse_key(key)
    with ctx.lock():
        ontology.require_host(ctx.repo, ctx.state)
        store = ctx.store()
        cli.prepare(ctx, store)
        if _only_pending(store.view(), key) is None:
            raise _invalid(f"{key} is not a pending lesson; `{command()} lesson list` lists them")
        outcome = retire.retract(store, key, ctx.reindex)
    if not outcome.applied:
        print(f"skipped: uncommitted changes in {', '.join(outcome.skipped)}; publish or revert them first")
        return 1
    print(f"rejected {key}; undo with `{command()} restore {key}`")
    return EXIT_OK


HANDLERS = {"list": cmd_list, "accept": cmd_accept, "reject": cmd_reject}


def add_parsers(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("lesson", help="review pending lessons one at a time: list, accept, reject")
    lsub = p.add_subparsers(dest="lesson_command", required=True)
    lsub.add_parser("list", help="print every pending lesson with its accept and reject commands")
    q = lsub.add_parser("accept", help="turn one pending lesson into a record; without --yes only show it (evolve host)")
    q.add_argument("key", help="the lesson's key, as `lesson list` prints it")
    q.add_argument("--yes", action="store_true", help="write the record shown by the preview")
    q = lsub.add_parser("reject", help="retract one pending lesson to a restorable tombstone (evolve host)")
    q.add_argument("key")
