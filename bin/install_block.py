"""Put a block template between orca-memory markers in an instruction file, changing nothing else.

Usage: install_block.py <block-template> <instruction-file> <repo-path>
Templates: config/claude-block.md for ~/.claude/CLAUDE.md, config/codex-block.md for ~/.codex/AGENTS.md.
A symlinked target (dotfiles) is followed and its real file edited, so the link survives.
"""

import os
import shutil
import sys
from pathlib import Path

BEGIN, END = "<!-- orca-memory:begin -->", "<!-- orca-memory:end -->"


def rendered(template: str, repo: str) -> str:
    return f"{BEGIN}\n{Path(template).read_text().replace('@REPO@', repo).strip()}\n{END}"


class MarkerError(Exception):
    pass


def block_span(text: str, where: str) -> tuple[int, int] | None:
    """Where the one orca-memory block lies, or None when the text has no markers. Any other shape is refused,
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


def main(template: str, instruction_file: str, repo: str, checkpoint=None) -> str:
    """Write the block. `checkpoint(name)` is called after the read ("read") and after the rename ("written")."""
    mark = checkpoint or (lambda name: None)
    target = Path(os.path.realpath(os.path.expanduser(instruction_file)))
    block = rendered(template, repo)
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
        return f"orca-memory block in {target} already current"
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + ".orca-memory.bak")
    if target.exists() and not backup.exists():
        shutil.copy2(target, backup)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, target)
    mark("written")
    return f"wrote the orca-memory block into {target}"


if __name__ == "__main__":
    try:
        print("setup: " + main(*sys.argv[1:4]))
    except MarkerError as error:
        print(f"setup: {error}", file=sys.stderr)
        sys.exit(1)
