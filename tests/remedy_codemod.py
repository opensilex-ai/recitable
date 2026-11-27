"""A3 code gate round 1: render every runtime remedy's `memsync <subcommand>` through `command()`.

Usage: python3 -I tests/remedy_codemod.py <file>...   (tests/test_package_layout.py uses `rewrite` as a lint)

Rewrites `memsync <subcommand>` inside string literals (plain strings become f-strings) and adds `command` to the
file's `from .. import` / `from . import` line of the memsync package. Triple-quoted strings (docstrings) are left alone.
"""

from __future__ import annotations

import io
import re
import sys
import tokenize
from pathlib import Path

SUBCOMMANDS = "rebuild|publish|review|inbox|forget|capture|setup|status|remember|pull|init|validate|move-store"
PATTERN = re.compile(rf"(?<![\w/.{{-])memsync (?=(?:{SUBCOMMANDS})\b)")
KEEP = ("with uv tool install, then run memsync setup",)


def rewrite(source: str) -> tuple[str, int]:
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    edits = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        text = tok.string
        if tok.type not in (tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", -1)) or not PATTERN.search(text):
            continue
        if any(keep in text for keep in KEEP) or text.lstrip("rbfuRBFU").startswith(('"""', "'''")):
            continue
        start = offsets[tok.start[0] - 1] + tok.start[1]
        end = offsets[tok.end[0] - 1] + tok.end[1]
        if tok.type == tokenize.STRING:
            prefix = re.match(r"[rbfuRBFU]*", text).group(0)
            if "b" in prefix.lower():
                continue
            body = text[len(prefix):]
            if "f" not in prefix.lower():
                body = body.replace("{", "{{").replace("}", "}}")
                prefix = "f" + prefix
            new = prefix + PATTERN.sub("{command()} ", body)
        else:
            new = PATTERN.sub("{command()} ", text)
            start, end = start, start + len(text)
        edits.append((start, end, new))
    for start, end, new in sorted(edits, reverse=True):
        source = source[:start] + new + source[end:]
    return source, len(edits)


def add_import(source: str) -> str:
    if re.search(r"^from \.+ import .*\bcommand\b", source, re.M) or "from memsync import" in source and \
            re.search(r"^from memsync import .*\bcommand\b", source, re.M):
        return source
    match = re.search(r"^(from (\.\.|\.|memsync) import )([^\n(]+)$", source, re.M)
    if match and (match.group(2) == ".." or match.group(2) == "memsync" or "MemsyncError" in match.group(3)):
        names = [n.strip() for n in match.group(3).split("#")[0].split(",")] + ["command"]
        comment = "  # noqa: E402" if "noqa" in match.group(3) else ""
        line = match.group(1) + ", ".join(sorted(set(names), key=lambda n: (not n[0].isupper() or not n.isupper(), n))) + comment
        return source[:match.start()] + line + source[match.end():]
    raise SystemExit("no memsync import line to extend")


def main(paths: list[str]) -> int:
    for name in paths:
        path = Path(name)
        source = path.read_text()
        new, count = rewrite(source)
        if count:
            new = add_import(new)
            path.write_text(new)
        print(f"{count:3d} {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
