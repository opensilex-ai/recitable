"""Writes the synthetic frozen tree for the C2 tests (plan 2026-11-04, T1). Rerun to regenerate; the output is committed.

Layout and meaning:
- tA (claude, allowlisted): snapshot A1 has a fleet-dispatch turn, a regex-arm sentence and the sentinel; snapshot A2's
  chunk 0 fails at every size (ANSWER-FAIL, so it quarantines after splitting) and its chunk 1 holds the SHARED fact.
- tB (codex, allowlisted): snapshot B1 holds the SHARED fact too, and a second regex-arm sentence.
- tC (claude, not allowlisted): snapshot C1, which seeding must leave out.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from memsync.capture import extract, state  # noqa: E402

SENTINEL = "SENTINEL-c2-7f3a9e"
SHARED = "FACT:prefers-trash-cleanup|User moves files to the Trash instead of deleting them.|The user moves files to the Trash instead of deleting them."

TRANSCRIPTS = {
    "tA": ("claude", "sess-a-0001", [
        [("user", "DISPATCH deepseek-plan-r1\nReview the plan before any code is written."),
         ("assistant", "Reviewed."),
         ("user", "I prefer short commit messages. FACT:prefers-short-commits|User wants short commit messages.|The user wants short commit messages."),
         ("assistant", "Noted."),
         ("user", f"Here is a log line with {SENTINEL} in it, please read it.")],
        [("user", "From now on use tabs in Makefiles."),
         ("assistant", "OK.")],
    ], [
        [("user", "ANSWER-FAIL " + "x" * 1500),
         ("assistant", "Cannot.")],
        [("user", SHARED),
         ("assistant", "Done.")],
    ]),
    "tB": ("codex", "sess-b-0002", [
        [("user", SHARED),
         ("assistant", "Understood.")],
        [("user", "Don't run the full suite on every save."),
         ("assistant", "Fine.")],
    ]),
    "tC": ("claude", "sess-c-0003", [
        [("user", "FACT:not-allowlisted|A fact from a session the user did not drive.|This must never reach any arm."),
         ("assistant", "Ok.")],
        [("user", "Always answer in English."),
         ("assistant", "Ok.")],
    ]),
}


def tkey_for(name: str) -> str:
    return state.sha256_bytes(name.encode())[:24]


def write(root: Path) -> dict:
    snaps = root / "snapshots"
    out = {"tkeys": {}, "skeys": {}}
    for name, (host, session, *snapshots) in TRANSCRIPTS.items():
        tkey = tkey_for(name)
        out["tkeys"][name] = tkey
        offset = 0
        for n, chunks in enumerate(snapshots, start=1):
            turns = [[state.Turn(role, text, state.turn_hash(tkey, role, text)) for role, text in chunk] for chunk in chunks]
            size = sum(len(t.text) for chunk in turns for t in chunk)
            meta = state.SnapshotMeta(
                host=host, session=session, tkey=tkey, path=f"/fixture/{name}.jsonl", size=offset + size,
                start=offset, end=offset + size, prefix_sha256=state.sha256_bytes(f"{name}-{n}".encode()),
                rewritten=False, created=1793700000.0 + n, last_date="2026-11-02",
                chunks=tuple(state.ChunkMeta(index=i, sha256=state.sha256_bytes(state.dumps([t.__dict__ for t in c])),
                                             chars=extract.chars(c), turns=len(c)) for i, c in enumerate(turns)),
                counts={})
            offset += size
            sdir = snaps / tkey / meta.skey
            sdir.mkdir(parents=True, exist_ok=True)
            for i, chunk in enumerate(turns):
                (sdir / f"input-{i}.json").write_bytes(state.dumps([t.__dict__ for t in chunk]))
            (sdir / "snapshot.json").write_bytes(state.dumps(meta.to_json()))
            out["skeys"][f"{name}{n}"] = meta.skey
    (root / "allowlist.json").write_text(json.dumps({"tkeys": [out["tkeys"]["tA"], out["tkeys"]["tB"]]}, indent=1) + "\n")
    (root / "index.json").write_text(json.dumps({**out, "sentinel": SENTINEL}, indent=1, sort_keys=True) + "\n")
    return out


if __name__ == "__main__":
    print(json.dumps(write(HERE / "frozen"), indent=1))
