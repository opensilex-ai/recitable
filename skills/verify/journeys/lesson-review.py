"""List two pending lessons, accept one and see retrieval cite it, reject the other and restore it."""

# The behaviour checked comes from README.md: the `lesson` row of the command table and the Auto-evolve bullet
# "Lessons from repaired commands wait for you". The message strings matched ("already accepted", "no pending lessons",
# "lesson(s), not active") are the commands' own wording, read from the code and not from a run.
# The pending files are planted in the shape evolve's own run writes them, because producing one for real needs two
# repaired commands in real transcripts and the local model. So this journey does not prove M2 detection.

import json

KEPT = "memory/kiln-vent-before-firing"
DROPPED = "memory/loom-tension-check"
QUERY = "what must happen to the kiln vent before firing"


def evidence(session, ref, method):
    return {"session": session, "ref": ref, "date": "2026-11-20", "project": "verify", "method": method, "verdict": "support"}


def plant(home, key, description, body):
    unit = {"form": "lesson", "scope": ["verify"], "condition": None, "status": "pending", "since": "2026-11-20",
            "pending_since": None,
            "evidence": [evidence("claude:verify-one", "call-1", "exit-code"), evidence("claude:verify-two", "call-2", "exit-code"),
                         evidence("claude:verify-one", "call-1", "model-lesson")]}
    record = f"---\ndescription: {description}\nsource: evolve, 2026-11-20\n---\n{body}\n"
    path = home.state / "evolve" / "pending" / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"unit": unit, "record": record}, sort_keys=True) + "\n")
    return path


def run(d):
    a = d.home("a")
    d.memsync(a, "init", "--store", str(a.store))
    r = d.memsync(a, "evolve", "set-host", "--name", "verify-mac")
    d.check("this home becomes the evolve host", r.exit == 0, [r.out, r.err])
    kept = plant(a, KEPT, "Open the kiln vent before firing", "When firing the kiln, open the vent first; avoid a sealed start.")
    dropped = plant(a, DROPPED, "Check loom tension before weaving", "When weaving, check the tension first.")

    r = d.memsync(a, "status")
    d.check("status counts two pending lessons and names lesson list", "2 lesson(s), not active" in r.out and "lesson list" in r.out, r.out)

    r = d.memsync(a, "lesson", "list")
    d.check("lesson list prints both lessons with their text", r.exit == 0 and "open the vent first" in r.out and "check the tension first" in r.out, [r.out, r.err])
    d.check("lesson list prints the accept and reject commands",
            f"lesson accept {KEPT}" in r.out and f"lesson reject {DROPPED}" in r.out, r.out)

    r = d.memsync(a, "lesson", "accept", KEPT)
    d.check("accept without --yes shows the record and changes nothing",
            r.exit == 0 and "open the vent first" in r.out and kept.is_file() and not (a.store / f"{KEPT}.md").exists(), [r.out, r.err])
    d.check("nothing is retrievable before the accept", not [h for h in d.retrieve(a, QUERY) if KEPT in (h.get("description") or "")])

    r = d.memsync(a, "lesson", "accept", KEPT, "--yes")
    d.check("accept --yes writes the record and removes the pending file",
            r.exit == 0 and (a.store / f"{KEPT}.md").is_file() and not kept.exists(), [r.out, r.err])
    hits = [h for h in d.retrieve(a, QUERY) if f"[silex-memory {KEPT} @ " in (h.get("description") or "")]
    d.check("real retrieval now cites the accepted lesson", hits and "open the vent first" in json.dumps(hits), hits)

    r = d.memsync(a, "lesson", "accept", KEPT, "--yes")
    d.check("a second accept says already accepted and exits 0", r.exit == 0 and "already accepted" in r.out, [r.out, r.err])

    r = d.memsync(a, "lesson", "reject", DROPPED)
    d.check("reject removes the pending lesson and writes no record",
            r.exit == 0 and not dropped.exists() and not (a.store / f"{DROPPED}.md").exists(), [r.out, r.err])
    r = d.memsync(a, "lesson", "list")
    d.check("no pending lessons remain", "no pending lessons" in r.out, r.out)
    r = d.memsync(a, "restore", DROPPED)
    d.check("restore brings the rejected lesson back to pending", r.exit == 0 and dropped.is_file(), [r.out, r.err])

    r = d.memsync(a, "lesson", "accept", "memory/never-proposed", "--yes")
    d.check("accepting a key that is not a pending lesson is refused", r.exit != 0, [r.out, r.err])

    r = d.memsync(a, "digest", "--dry-run")
    d.check("the digest shows the accept and the lesson still pending",
            f"{KEPT}" in r.out and "accepted" in r.out and f"lesson accept {DROPPED}" in r.out, r.out)
    r = d.memsync(a, "status")
    d.check("status reports no evolve check failure", " FAIL " not in f" {r.out} ", r.out)
