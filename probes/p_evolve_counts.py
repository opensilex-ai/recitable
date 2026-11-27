"""Dry-run M1/M2 with an optional TURN_MAX override. Writes nothing to the store (evolve run --dry-run).

Prints counts only, never transcript text: how many M1 candidates carry an explicit durability marker in the
verified quote, by form and by quote length.
"""
import collections
import re
import sys

turn_max = int(sys.argv[1])
sys.argv = ["memsync", "evolve", "run", "--dry-run", "--since", "14d", "--budget", sys.argv[2]]

from memsync.evolve import promote, signals

MARKER = re.compile(
    r"\b(always|never|from now on|going forward|in (the )?future|every time|by default|don'?t ever|"
    r"do not ever|no longer|stop (doing|using)|i prefer|make sure to always)\b"
    r"|以后|今后|永远|一律|每次|始终|默认|不要再|别再|都要|都用|都不要|必须|务必|记住",
    re.IGNORECASE,
)

signals.TURN_MAX = turn_max
print(f"probe: TURN_MAX={signals.TURN_MAX} budget={sys.argv[-1]}", flush=True)

real_promote = promote.promote


def counting_promote(store, new, *args, **kwargs):
    new = list(new)
    m1 = [c for c in new if c.kind == "m1"]
    marked = [c for c in m1 if MARKER.search(c.quote or "")]
    print(f"probe: candidates m1={len(m1)} m2={len(new) - len(m1)}")
    print(f"probe: m1 with explicit marker in quote={len(marked)} sessions={len({c.session for c in marked})}")
    print(f"probe: m1 by form={dict(collections.Counter(c.form for c in m1))}")
    print(f"probe: marked by form={dict(collections.Counter(c.form for c in marked))}")
    print(f"probe: m1 sessions={len({c.session for c in m1})} projects={len({c.project for c in m1})}", flush=True)
    print(f"probe: m1 session ids={sorted({c.session for c in m1})}", flush=True)
    return real_promote(store, new, *args, **kwargs)


promote.promote = counting_promote

from memsync.__main__ import main

sys.exit(main())
