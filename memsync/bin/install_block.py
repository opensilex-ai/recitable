"""Put a block template between silex-memory markers in an instruction file, changing nothing else.

Usage: install_block.py <block-template> <instruction-file> <command>
       install_block.py --remove <instruction-file>
The command is how a person or agent runs this install, from `memsync.command()`, and it replaces @MEMSYNC@ in the
template. Templates: memsync/config/claude-block.md for ~/.claude/CLAUDE.md, memsync/config/codex-block.md for
~/.codex/AGENTS.md.
A symlinked target (dotfiles) is followed and its real file edited, so the link survives; `remove` follows it too and
deletes the real file only when setup created it (no `.silex-memory.bak` beside it), saying that the link now dangles.
"""

import os
import shutil
import sys
from pathlib import Path

BEGIN, END = "<!-- silex-memory:begin -->", "<!-- silex-memory:end -->"


def rendered(template: str, command: str) -> str:
    return f"{BEGIN}\n{Path(template).read_text().replace('@MEMSYNC@', command).strip()}\n{END}"


class MarkerError(Exception):
    pass


def block_span(text: str, where: str) -> tuple[int, int] | None:
    """Where the one silex-memory block lies, or None when the text has no markers. Any other shape is refused,
    because replacing from the first begin to the first end would delete user text between stray markers."""
    begins, ends = text.count(BEGIN), text.count(END)
    if begins == ends == 0:
        return None
    start, stop = text.find(BEGIN), text.find(END)
    if begins != 1 or ends != 1 or stop < start:
        order = ", the end before the begin" if begins == ends == 1 else ""
        raise MarkerError(f"{where} has {begins} {BEGIN} and {ends} {END} marker(s){order}; expected none, or one begin followed by one end. Fix the file by hand, then rerun setup")
    return start, stop + len(END)


def current_block(text: str) -> str | None:
    try:
        span = block_span(text, "the text")
    except MarkerError:
        return None
    return text[span[0] : span[1]] if span else None


def main(template: str, instruction_file: str, command: str, checkpoint=None) -> str:
    """Write the block. `checkpoint(name)` is called after the read ("read") and after the rename ("written")."""
    mark = checkpoint or (lambda name: None)
    target = Path(os.path.realpath(os.path.expanduser(instruction_file)))
    block = rendered(template, command)
    try:
        text = target.read_text(encoding="utf-8") if target.exists() else ""
    except (OSError, UnicodeDecodeError) as error:
        reason = getattr(error, "strerror", None) or error.__class__.__name__
        raise MarkerError(f"{target} is unreadable ({reason}); fix it by hand, then rerun setup") from None
    mark("read")
    span = block_span(text, str(target))
    if span:
        new = text[: span[0]] + block + text[span[1] :]
    else:
        separator = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
        new = text + separator + ("\n" if text else "") + block + "\n"
    if new == text:
        return f"silex-memory block in {target} already current"
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + ".silex-memory.bak")
    if target.exists() and not backup.exists():
        shutil.copy2(target, backup)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, target)
    mark("written")
    return f"wrote the silex-memory block into {target}"


def remove(instruction_file: str, checkpoint=None) -> str:
    """Remove the block, the exact inverse of `main`'s format (plan: Design, block removal).

    `checkpoint(name)` is called after the read ("read") and after the write or delete ("written"). A file setup
    created, which has no `.silex-memory.bak` beside it, is deleted once the block was all it held, so a dotfiles
    user is left with a dangling link and a message that says so.
    """
    mark = checkpoint or (lambda name: None)
    given = Path(os.path.expanduser(instruction_file))
    was_link = given.is_symlink()
    target = Path(os.path.realpath(given))
    if not target.exists():
        return f"no silex-memory block in {target}"
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        reason = getattr(error, "strerror", None) or error.__class__.__name__
        raise MarkerError(f"{target} is unreadable ({reason}); fix it by hand, then rerun setup") from None
    mark("read")
    span = block_span(text, str(target))
    if span is None:
        return f"no silex-memory block in {target}"
    pre, post = text[: span[0]], text[span[1] :]
    if pre.endswith("\n\n"):
        pre = pre[:-2]
    if post.startswith("\n"):
        post = post[1:]
    new = pre + post
    backup = target.with_name(target.name + ".silex-memory.bak")
    if new == "" and not backup.exists():
        target.unlink()
        mark("written")
        message = f"removed the silex-memory block from {target} and deleted the file setup created"
        return f"{message}; the symlink {given} now dangles" if was_link else message
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    mark("written")
    if new == "":
        return f"removed the silex-memory block from {target} and left the file empty"
    return f"removed the silex-memory block from {target}"


USAGE = ("usage: install_block.py <block-template> <instruction-file> <command>\n"
         "       install_block.py --remove <instruction-file>")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--remove"]:
        if len(sys.argv) != 3:
            print(USAGE, file=sys.stderr)
            sys.exit(2)
        try:
            print("uninstall: " + remove(sys.argv[2]))
        except MarkerError as error:
            print(f"uninstall: {error}", file=sys.stderr)
            sys.exit(1)
    else:
        try:
            print("setup: " + main(*sys.argv[1:4]))
        except MarkerError as error:
            print(f"setup: {error}", file=sys.stderr)
            sys.exit(1)
