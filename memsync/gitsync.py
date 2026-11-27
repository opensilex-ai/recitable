"""The Git half of pull and publish. Nothing here indexes; the CLI composes it with index.py."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from typing import Callable

from . import EXIT_CONFLICT, EXIT_DIRTY, EXIT_INVALID, EXIT_OFFLINE, MemsyncError, command, ontology, records

REMOTE = "origin"
BRANCH = "main"
MERGE_REF = f"{REMOTE}/{BRANCH}"
PROBE_PREFIX = "silex-probe-"
# Records plus what evolve writes. Everything here is validated before it is staged, and nothing else ever is.
SCOPE = (*records.TRACKS, *ontology.PUBLISHED_SCOPE)
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def probe_records(entries: list[records.Entry]) -> list[str]:
    return [entry.record.key for entry in entries if entry.record.name.startswith(PROBE_PREFIX)]


def refuse_probes(entries: list[records.Entry]) -> None:
    """Reserved silex-probe-* records never leave this Mac, even when the probe that wrote them was killed (I7)."""
    probes = probe_records(entries)
    if probes:
        commands = "; ".join(f"{command()} forget {key}" for key in probes)
        raise MemsyncError(EXIT_INVALID, f"probe records exist and are never published: {', '.join(probes)}. Remove them first: {commands}")


@dataclass(frozen=True)
class PullResult:
    """HEAD before and after the pull, as full SHAs."""

    before: str
    after: str


def _git(repo: Path, *args: str, read_only: bool = False) -> subprocess.CompletedProcess[str]:
    argv = ["git"]
    if read_only:
        # Keeps `publish` without --yes from refreshing (writing) .git/index while reviewing.
        argv.append("--no-optional-locks")
    argv += ["-C", str(repo), *args]
    return subprocess.run(argv, capture_output=True, text=True)


def _detail(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stderr or proc.stdout).strip() or f"git exited {proc.returncode}"


def _read(repo: Path, *args: str) -> str:
    proc = _git(repo, *args, read_only=True)
    return proc.stdout if proc.returncode == 0 else ""


def head(repo: Path) -> str:
    return _read(repo, "rev-parse", "HEAD").strip()


def off_main(repo: Path) -> str | None:
    # The full ref, because --short prints heads/main when a tag is also named main.
    ref = _read(repo, "symbolic-ref", "-q", "HEAD").strip()
    if ref == f"refs/heads/{BRANCH}":
        return None
    where = f"branch {ref.removeprefix('refs/heads/')}" if ref else "a detached HEAD"
    return (
        f"HEAD is on {where}, not {BRANCH}. publish pushes HEAD to {MERGE_REF} and pull merges {MERGE_REF} into HEAD, "
        f"so either would carry this branch's commits onto {BRANCH} or {BRANCH}'s into this branch. Run `git switch {BRANCH}` first."
    )


def _check_on_main(repo: Path) -> None:
    problem = off_main(repo)
    if problem:
        raise MemsyncError(EXIT_CONFLICT, problem)


def _has_remote(repo: Path) -> bool:
    return _git(repo, "remote", "get-url", REMOTE, read_only=True).returncode == 0


def _record_ids(paths: list[str]) -> list[str]:
    ids = []
    for path in paths:
        path = path.strip()
        if not path:
            continue
        if path.endswith(".md") and path.split("/", 1)[0] in records.TRACKS:
            ids.append(path[:-3])
        else:
            ids.append(path)
    return sorted(dict.fromkeys(ids))


def _dirty_records(repo: Path) -> str:
    return _read(repo, "status", "--porcelain", "--", *SCOPE).strip()


def pull(repo: Path) -> PullResult:
    records.check_git_clear(repo)
    _check_on_main(repo)
    dirty = _dirty_records(repo)
    if dirty:
        raise MemsyncError(
            EXIT_DIRTY,
            f"uncommitted changes under {', '.join(f'{t}/' for t in SCOPE)} so a merge could lose them; run `{command()} publish` first:\n{dirty}",
        )
    if not _has_remote(repo):
        raise MemsyncError(
            EXIT_OFFLINE, f"OFFLINE: this repo has no remote named {REMOTE}; add one with `git remote add {REMOTE} <url>`"
        )
    before = head(repo)
    fetch = _git(repo, "fetch", REMOTE)
    if fetch.returncode != 0:
        raise MemsyncError(EXIT_OFFLINE, f"OFFLINE: cannot fetch {REMOTE}: {_detail(fetch)}")
    if _git(repo, "rev-parse", "-q", "--verify", MERGE_REF, read_only=True).returncode != 0:
        # A remote that has no main yet: nothing to merge, and not a failure.
        return PullResult(before, before)
    merge = _git(repo, "merge", "--no-edit", MERGE_REF)
    if merge.returncode == 0:
        return PullResult(before, head(repo))
    if not _read(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").strip():
        # No merge was started: git refused because of local changes it would overwrite.
        raise MemsyncError(EXIT_DIRTY, f"git refused to merge {MERGE_REF}: {_detail(merge)}")
    conflicts = _record_ids(_read(repo, "diff", "--name-only", "--diff-filter=U").splitlines())
    abort = _git(repo, "merge", "--abort")
    ids = ", ".join(conflicts) or "unknown paths"
    if abort.returncode != 0:
        raise MemsyncError(EXIT_CONFLICT, f"merge conflict in {ids}; `git merge --abort` also failed: {_detail(abort)}")
    raise MemsyncError(
        EXIT_CONFLICT,
        f"merge conflict in {ids}. memsync aborted the merge, so HEAD and the working tree are unchanged; "
        f"keep one version (or delete the record), run `{command()} publish`, then pull again.",
    )


def _push(repo: Path) -> str:
    if not _has_remote(repo):
        raise MemsyncError(
            EXIT_OFFLINE,
            f"OFFLINE: this repo has no remote named {REMOTE}, so the commit stays local; "
            f"add one with `git remote add {REMOTE} <url>`",
        )
    first = _git(repo, "push", REMOTE, f"HEAD:{BRANCH}")
    if first.returncode == 0:
        if "Everything up-to-date" in first.stdout + first.stderr:
            return f"{REMOTE}/{BRANCH} already up to date"
        return f"pushed to {REMOTE}/{BRANCH}"
    if "[rejected]" not in first.stderr and "non-fast-forward" not in first.stderr and "fetch first" not in first.stderr:
        raise MemsyncError(
            EXIT_OFFLINE,
            f"OFFLINE: cannot push to {REMOTE}/{BRANCH}: {_detail(first)}. The commit stays local.",
        )
    pull(repo)
    second = _git(repo, "push", REMOTE, f"HEAD:{BRANCH}")
    if second.returncode != 0:
        raise MemsyncError(
            EXIT_OFFLINE,
            f"OFFLINE: push to {REMOTE}/{BRANCH} was still rejected after pulling: {_detail(second)}. "
            "The commit stays local.",
        )
    return f"pulled {MERGE_REF} and pushed"


def _publishable_paths(repo: Path, entries: list[records.Entry]) -> list[str]:
    """The validated record files plus tracked record files that were deleted; nothing else is ever staged."""
    present = [entry.record.relpath for entry in entries] + ontology.scan_published(repo)
    # HEAD as well as the index: a deletion the user already staged is no longer in the index.
    tracked = _read(repo, "ls-files", "--", *SCOPE).splitlines()
    tracked += _read(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", *SCOPE).splitlines()
    deleted = [path for path in tracked if not (repo / path).exists()]
    return sorted(dict.fromkeys(present + deleted))


def _staged_paths(repo: Path, allowed: list[str]) -> list[str]:
    # --no-renames reports a rename as a deletion plus an addition, so both endpoints are committed.
    staged = _read(repo, "diff", "--cached", "--name-only", "--no-renames", "--", *SCOPE).splitlines()
    return sorted(set(staged) & set(allowed))


def _verdict(repo: Path) -> str:
    try:
        problem = records.interrupted_git(repo) or off_main(repo)
        if problem is None:
            count = records.count_valid(len(records.scan(repo)))
            ontology.scan_published(repo)
            return f"validate: {count}"
    except MemsyncError as error:
        problem = str(error)
    return f"validate: REFUSED, publish --yes would stop here: {problem}"


def _unpushed(repo: Path) -> list[str]:
    """Local commits `--yes` would push (evolve commits locally), with their diff; every commit when there is no origin/main."""
    if not head(repo):
        return []
    if _git(repo, "rev-parse", "-q", "--verify", MERGE_REF, read_only=True).returncode == 0:
        base, what = MERGE_REF, f"commits not on {MERGE_REF}"
    else:
        base, what = EMPTY_TREE, f"every commit (no {MERGE_REF} yet)"
    log = _read(repo, "log", "--oneline", "HEAD" if base == EMPTY_TREE else f"{base}..HEAD").rstrip("\n")
    if not log:
        return [f"{what}: none"]
    # Three dots: only this side's changes since the merge base, so a fetched remote commit does not show reversed.
    span = ["HEAD"] if base == EMPTY_TREE else [f"{base}...HEAD"]
    diff = _read(repo, "diff", "--no-color", *([base] if base == EMPTY_TREE else []), *span, "--", *SCOPE).rstrip("\n")
    return [f"{what}, which --yes pushes:", log, "", f"their diff -- {' '.join(SCOPE)}:", diff or "(no changes in scope)", ""]


def _review(repo: Path) -> str:
    status = _read(repo, "status", "--short", "--", *SCOPE).rstrip("\n")
    diff = _read(repo, "diff", "--no-color", "HEAD", "--", *SCOPE).rstrip("\n")
    untracked = [p for p in _read(repo, "ls-files", "--others", "--exclude-standard", "--", *SCOPE).splitlines() if p]
    parts = [
        "review only: this command has committed, pushed and indexed nothing",
        "",
        _verdict(repo),
        "",
        status or "(git status is clean)",
        "",
        f"diff HEAD -- {' '.join(SCOPE)}:",
        diff or "(no tracked changes)",
        "",
        *_unpushed(repo),
    ]
    for path in untracked:
        try:
            body = (repo / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            body = "(unreadable)"
        parts += ["", f"untracked file {path}:", body.rstrip("\n")]
    return "\n".join(parts) + "\n"


def publish(repo: Path, yes: bool, message_host: str, checkpoint: Callable[[str], None] | None = None) -> str:
    """Commit and push the records, or with yes=False only review them. `checkpoint` names the points a test can act at."""
    mark = checkpoint or (lambda name: None)
    if not yes:
        try:
            entries = records.scan(repo)
        except MemsyncError:
            entries = []
        refuse_probes(entries)
        return _review(repo)
    records.check_git_clear(repo)
    _check_on_main(repo)
    mark("cleared")
    entries = records.scan(repo)  # raises EXIT_INVALID naming any bad record or unsupported path
    refuse_probes(entries)
    mark("scanned")
    allowed = _publishable_paths(repo, entries)
    in_index = set(_read(repo, "ls-files", "--", *SCOPE).splitlines())
    # A deletion that is already staged is in neither the tree nor the index, and `git add` rejects it.
    to_stage = [path for path in allowed if (repo / path).exists() or path in in_index]
    if to_stage:
        staged = _git(repo, "add", "-A", "--", *to_stage)
        if staged.returncode != 0:
            raise MemsyncError(EXIT_DIRTY, f"cannot stage record changes: {_detail(staged)}")
    paths = _staged_paths(repo, allowed)
    ids = _record_ids(paths)
    summary = ""
    if paths:
        message = f"memsync: publish from {message_host}: {', '.join(ids)}"
        # A pathspec commit takes the working-tree state of these paths only, so anything
        # the user staged elsewhere stays staged and out of this commit.
        commit = _git(repo, "commit", "-q", "-m", message, "--", *paths)
        if commit.returncode != 0:
            raise MemsyncError(EXIT_DIRTY, f"cannot commit record changes: {_detail(commit)}")
        summary = f"committed {', '.join(ids)}"
    outcome = _push(repo)
    return f"{summary}; {outcome}" if summary else outcome
