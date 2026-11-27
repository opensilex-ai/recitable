"""Local, shape-labelled redaction of tool output and commands."""

from __future__ import annotations

import re

from memsync.records import SECRET_RE

# Every pattern matches in linear time: tool output can hold megabyte lines with no newline.
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.IGNORECASE)
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("env-secret", re.compile(r"^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)=[^\r\n]*", re.MULTILINE)),
    ("authorization", re.compile(r"\bAuthorization[ \t]*:[^\r\n]*", re.IGNORECASE)),
    ("bearer", re.compile(r"\bBearer[ \t]+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)),
    ("url-userinfo", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+@")),
    (
        "credential-pair",
        re.compile(
            r"""\b(?:password|token|secret|api_key)\s*[=:]\s*["']?[^\s"']+["']?""",
            re.IGNORECASE,
        ),
    ),
    ("secret", SECRET_RE),
    (
        "long-token",
        re.compile(
            r"(?<![A-Za-z0-9+/=_-])"
            r"(?=[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-]))"
            r"(?=[A-Za-z0-9+/=_-]*[A-Za-z])(?=[A-Za-z0-9+/=_-]*[0-9])"
            r"[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])"
            r"|(?<![A-Za-z0-9+/=_-])[0-9a-fA-F]{32,}(?![A-Za-z0-9+/=_-])"
        ),
    ),
)


def redact(text: str) -> tuple[str, tuple[str, ...]]:
    """Replace original secret spans; enclosing shapes take precedence over nested shapes."""
    spans: list[tuple[int, int, str]] = []
    for shape, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            if shape == "env-secret" and not _SECRET_NAME.search(match["name"]):
                continue
            start, end = match.span()
            if any(start < previous_end and end > previous_start
                   for previous_start, previous_end, _ in spans):
                continue
            spans.append((start, end, shape))
    spans.sort()
    pieces: list[str] = []
    position = 0
    for start, end, shape in spans:
        pieces.extend((text[position:start], f"[redacted:{shape}]"))
        position = end
    pieces.append(text[position:])
    return "".join(pieces), tuple(sorted({shape for _, _, shape in spans}))
