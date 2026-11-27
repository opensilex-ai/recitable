"""Pure, deterministic renderers for the weekly evolve digest."""

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .promote import Candidate


@dataclass(frozen=True)
class Item:
    key: str
    action: str
    rule: str
    description: str
    body: str
    form: str | None
    scope: tuple[str, ...]
    methods: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    quotes: tuple[str, ...] = ()
    command: str | None = None
    paths: tuple[str, ...] = ()
    note: str | None = None
    local_only: bool = False         # a pending lesson or its tombstone: never on the card


# Actions after which the record is live (retract applies) or restorable (restore applies). A pending lesson is
# reviewed with `lesson accept` and `lesson reject` instead.
LIVE_ACTIONS = frozenset({"promoted", "accepted", "activated", "restored", "reconciled", "archived"})
RESTORABLE_ACTIONS = frozenset({"archived", "retracted"})


@dataclass(frozen=True)
class Counts:
    sessions_scanned: int | None             # None: not measured yet (the M1/M2 signals arrive in wave 2)
    sessions_excluded: dict[str, int] | None
    candidates: int | None
    quotes_dropped: int | None
    episodes: int | None
    failures: int | None
    unpublished_commits: int
    records_active: int


@dataclass(frozen=True)
class Retirement:
    ran: bool
    archived: int
    window_days: int
    stale_hosts: tuple[tuple[str, str, str], ...]
    all_retrieved: bool


@dataclass(frozen=True)
class Digest:
    week: str
    since: str | None
    today: str
    items: tuple[Item, ...]
    counts: Counts
    retirement: Retirement
    hosts: tuple[tuple[str, str, str], ...]
    never_cited: tuple[tuple[str, int], ...]
    command: str                                     # how the user runs memsync on the evolve host (memsync.command())
    problems: tuple[str, ...] = ()                   # a run that failed, and why
    stated: tuple["Candidate", ...] = ()             # this week's batch of rules stated once: local digest only
    stated_more: int = 0                             # rules stated once that no week's batch has listed yet


_EVIDENCE_LABELS = {
    "quote": "your words, found verbatim in a session (checked by code)",
    "exit-code": (
        "a command failed, then the same command succeeded after edits "
        "(checked by code)"
    ),
    "model-durable": "judged a lasting rule (local model)",
    "model-match": "judged the same rule as another session (local model)",
    "model-lesson": (
        "lesson wording (local model; that the edit caused the fix "
        "is not established)"
    ),
    "user": "you edited it",
}


def evidence_label(method: str) -> str:
    try:
        return _EVIDENCE_LABELS[method]
    except KeyError:
        raise ValueError(f"Unknown evidence method: {method!r}") from None


def file_name(week: str) -> str:
    if re.fullmatch(r"[0-9]{4}-W(?:0[1-9]|[1-4][0-9]|5[0-3])", week) is None:
        raise ValueError(f"Invalid ISO week: {week!r}")
    return f"{week}.md"


def _scope(item: Item) -> str:
    return ", ".join(item.scope) if item.scope else "global"


def _groups(
    items: tuple[Item, ...],
) -> list[tuple[str, str, list[Item]]]:
    groups: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        group = (item.form or "manual", _scope(item))
        groups.setdefault(group, []).append(item)
    keys = sorted(groups, key=lambda key: (key[0] == "manual", key[0], key[1]))
    return [
        (form, scope, sorted(groups[(form, scope)],
                             key=lambda item: (item.key, item.action, item.rule)))
        for form, scope in keys
    ]


def _code(text: str, markup: bool) -> str:
    return f"`{text}`" if markup else text


def _block(text: str, markup: bool) -> list[str]:
    prefix = "> " if markup else "  "
    return [prefix + line for line in text.split("\n")]


def local_item(item: Item, markup: bool, cmd: str) -> list[str]:
    lines = [
        f"{_code(item.key, markup)}: {item.action} (rule: {item.rule})",
        f"Description: {item.description}",
        "Body:",
        *_block(item.body, markup),
        f"Scope: {_scope(item)}",
        "Evidence:",
    ]
    prefix = "- " if markup else "  "
    lines.extend(prefix + evidence_label(method) for method in item.methods)
    if not item.methods:
        lines.append(prefix + "None.")
    lines.append(
        "Evidence ids: " + (", ".join(item.evidence_ids) or "none")
    )
    if item.note is not None:
        lines.append(f"Note: {item.note}")
    if item.quotes:
        lines.append("Quotes:")
        for quote in item.quotes:
            lines.extend(_block(quote, markup))
    if item.command is not None:
        lines.append(f"Command: {_code(item.command, markup)}")
    if item.paths:
        lines.append("Edited paths:")
        lines.extend(prefix + _code(path, markup) for path in item.paths)
    if item.action in LIVE_ACTIONS:
        lines.append(_code(f"{cmd} retract {item.key}", markup))
    if item.action == "pending":
        lines.append(_code(f"{cmd} lesson accept {item.key}", markup))
        lines.append(_code(f"{cmd} lesson reject {item.key}", markup))
    if item.action in RESTORABLE_ACTIONS:
        lines.append(_code(f"{cmd} restore {item.key}", markup))
    return lines


def _local_items(items: tuple[Item, ...], markup: bool, cmd: str) -> list[str]:
    if not items:
        return ["None."]
    lines: list[str] = []
    previous_form: str | None = None
    for form, scope, grouped in _groups(items):
        if lines:
            lines.append("")
        if form != previous_form:
            lines.append(f"### {form}" if markup else f"Form: {form}")
            previous_form = form
        lines.append(f"#### {scope}" if markup else f"Scope: {scope}")
        lines.append("")
        for index, item in enumerate(grouped):
            if index:
                lines.append("")
            lines.extend(local_item(item, markup, cmd))
    return lines


def stated_entry(c: "Candidate", markup: bool, cmd: str) -> list[str]:
    """One rule stated once, as the local digest and `evolve candidates` print it: the exact body and the quote."""
    return [
        f"{_code(c.id, markup)}: {c.form}, project {c.project}, {c.date}",
        f"Description: {c.description}",
        "Body:",
        *_block(c.body, markup),
        "Quote:",
        *_block(c.quote, markup),
        _code(f"{cmd} evolve accept {c.id}", markup),
    ]


def _stated_lines(d: Digest, markup: bool) -> list[str]:
    lines: list[str] = []
    for c in d.stated:
        lines.extend([*([""] if lines else []), *stated_entry(c, markup, d.command)])
    if d.stated_more:
        lines.extend([*([""] if lines else []), f"and {d.stated_more} more: {_code(f'{d.command} evolve candidates', markup)}"])
    return lines


def _summary_sections(
    d: Digest, markup: bool
) -> list[tuple[str, list[str]]]:
    retirement = d.retirement
    if retirement.ran:
        if retirement.archived == 0 and retirement.all_retrieved:
            retirement_lines = [
                f"0 archived; {d.counts.records_active} records, all retrieved "
                f"in the last {retirement.window_days} days"
            ]
        else:
            retirement_lines = [
                f"{retirement.archived} archived; {d.counts.records_active} records"
            ]
    else:
        retirement_lines = [
            f"Retirement skipped: host {host} ({name}) last scanned {date}. "
            f"Run {_code(f'{d.command} publish --yes', markup)} on that Mac, then "
            f"{_code(f'{d.command} pull', markup)} on the evolve host."
            for host, name, date in sorted(retirement.stale_hosts)
        ]
        if not retirement_lines:
            retirement_lines = ["Retirement skipped."]

    never_cited_lines = [
        f"{key}: retrieved {retrievals} times, cited 0 times"
        for key, retrievals in sorted(d.never_cited)
    ] or ["None."]

    counts = d.counts

    def shown(value: int | None) -> str:
        return "not measured yet" if value is None else str(value)

    count_lines = [f"Sessions scanned: {shown(counts.sessions_scanned)}"]
    if counts.sessions_excluded is None:
        count_lines.append("Sessions excluded: not measured yet")
    elif counts.sessions_excluded:
        count_lines.extend(
            f"Sessions excluded ({reason}): {number}"
            for reason, number in sorted(counts.sessions_excluded.items())
        )
    else:
        count_lines.append("Sessions excluded: 0")
    count_lines.extend([
        f"Candidates: {shown(counts.candidates)}",
        f"Quotes dropped: {shown(counts.quotes_dropped)}",
        f"Episodes: {shown(counts.episodes)}",
        f"Failures: {shown(counts.failures)}",
        f"Unpublished commits: {counts.unpublished_commits}",
    ])
    if counts.unpublished_commits > 0:
        count_lines.append(
            f"Run {_code(f'{d.command} publish', markup)} to review them, then "
            f"{_code(f'{d.command} publish --yes', markup)}."
        )
    host_lines = [
        f"{host} ({name}): last scanned {date}"
        for host, name, date in sorted(d.hosts)
    ] or ["None."]
    sections = [("Problems", [f"FAILED: {problem}" for problem in d.problems])] if d.problems else []
    return sections + [
        ("Retirement", retirement_lines),
        ("Retrieved, never cited (report only)", never_cited_lines),
        ("Counts", count_lines),
        ("Hosts", host_lines),
    ]


def _local(d: Digest, markup: bool) -> str:
    title = f"silex-memory weekly digest {d.week}"
    lines = [
        f"# {title}" if markup else title,
        f"Since {d.since or 'the start'}, through {d.today}.",
    ]
    changed = tuple(item for item in d.items if item.action != "pending")
    pending = tuple(item for item in d.items if item.action == "pending")
    pending_lines = _local_items(pending, markup, d.command)
    if pending:
        pending_lines = [
            f"Each stays pending until you run {_code(f'{d.command} lesson accept <key>', markup)} "
            f"or {_code(f'{d.command} lesson reject <key>', markup)}.",
            "",
            *pending_lines,
        ]
    sections = [
        ("What changed", _local_items(changed, markup, d.command)),
        ("Pending lessons (not active)", pending_lines),
        *([("Stated once (not active)", _stated_lines(d, markup))] if d.stated or d.stated_more else []),
        *_summary_sections(d, markup),
    ]
    for heading, section_lines in sections:
        lines.extend([
            "",
            f"## {heading}" if markup else heading,
            *section_lines,
        ])
    return "\n".join(lines) + "\n"


def markdown(d: Digest) -> str:
    return _local(d, True)


def terminal(d: Digest) -> str:
    return _local(d, False)


def _card_item(item: Item, cmd: str) -> list[str]:
    """Read only the item fields permitted in the remote channel."""
    lines = [f"{item.key}: {item.action} (rule: {item.rule})"]
    # An accepted record's body is a paraphrase that can repeat the owner's words, so its own card names the key only.
    if item.action != "accepted":
        lines.extend([f"Description: {item.description}", "Body:", item.body, f"Scope: {_scope(item)}", "Evidence:"])
        lines.extend(evidence_label(method) for method in item.methods)
        if not item.methods:
            lines.append("None.")
    if item.action in LIVE_ACTIONS:
        lines.append(f"{cmd} retract {item.key}")
    if item.action in RESTORABLE_ACTIONS:
        lines.append(f"{cmd} restore {item.key}")
    return lines


def card_payload(d: Digest) -> dict:
    """Build a read-only payload without consulting local evidence or notes."""
    visible = tuple(item for item in d.items if item.action != "pending" and not item.local_only)
    sections: list[dict[str, str | list[str]]] = []
    if visible:
        for form, scope, items in _groups(visible):
            lines: list[str] = []
            for index, item in enumerate(items):
                if index:
                    lines.append("")
                lines.extend(_card_item(item, d.command))
            sections.append({
                "heading": f"What changed: {form}: {scope}",
                "lines": lines,
            })
    else:
        sections.append({"heading": "What changed", "lines": ["None."]})
    pending = sum(item.action == "pending" for item in d.items)
    if pending:
        sections.append({"heading": "Pending lessons", "lines": [
            f"{pending} lesson(s) wait for your review, as of this digest. Their text stays on the evolve host. "
            f"Run {d.command} lesson list there."]})
    for heading, lines in _summary_sections(d, False):
        if heading == "Problems":
            # Error text can carry a path or a local-only key; the card says only where to look.
            lines = [f"The last evolve run failed or the store has problems; see {d.command} status on the evolve host."]
        sections.append({"heading": heading, "lines": lines})
    # One entry per key the card shows, in card order, so a button can sit beside the record it acts on.
    items = [{"key": item.key, "heading": f"{form}: {scope}", "lines": _card_item(item, d.command)}
             for form, scope, group in (_groups(visible) if visible else []) for item in group]
    return {
        "title": f"silex-memory weekly digest {d.week}",
        "sections": sections,
        "items": items,
    }
