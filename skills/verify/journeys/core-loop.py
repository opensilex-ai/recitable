"""Remember a record, see retrieval cite it, edit and rebuild, forget it and see it gone."""

# Every expected value comes from README.md, from the command table, the exit-code paragraph, the record format,
# "Each hit's description carries a tag such as [silex-memory memory/editor @ 1a2b3c4 · source: …]" and the
# Secrets bullet. None was copied from a run.

KEY = "memory/zeppelin-hangar"
TAG = "[silex-memory memory/zeppelin-hangar @ uncommitted · source: verify core-loop]"
QUERY = "what is the zeppelin hangar code word"


def tagged(hits, text=None):
    return [h for h in hits if TAG in (h.get("description") or "") and (text is None or text in (h.get("text") or ""))]


def run(d):
    a = d.home("a")
    r = d.memsync(a, "init", "--store", str(a.store))
    d.check("init creates a store and exits 0", r.exit == 0 and (a.store / ".git").is_dir(), r.err)

    r = d.memsync(a, "remember", KEY, "--description", "Zeppelin hangar code word", "--source", "verify core-loop",
                  stdin="The zeppelin hangar code word is marmalade-lantern.\n")
    d.check("remember exits 0 and says it wrote the record", r.exit == 0 and f"wrote {KEY}.md" in r.out, [r.out, r.err])
    text = (a.store / f"{KEY}.md").read_text() if (a.store / f"{KEY}.md").is_file() else ""
    front = text.split("---")[1].strip().splitlines() if text.startswith("---") else []
    d.check("the record file has exactly the description and source keys",
            sorted(line.split(":")[0] for line in front) == ["description", "source"], text)

    r = d.memsync(a, "status")
    d.check("status counts the record in the repo and in the index", "records:     1 in repo, 1 in index" in r.out, r.out)
    d.check("status says the index matches the repo", "index:       matches the repo" in r.out, r.out)

    hits = d.retrieve(a, QUERY)
    d.check("retrieval returns the record with its silex-memory tag and text", tagged(hits, "marmalade-lantern"), hits)

    r = d.memsync(a, "rebuild")
    d.check("rebuild with no record change is a no-op", r.exit == 0 and "index up to date" in r.out, [r.out, r.err])

    (a.store / f"{KEY}.md").write_text(text.replace("marmalade-lantern", "quince-periscope"))
    r = d.memsync(a, "status")
    d.check("status reports the index STALE after an edit by hand", "index:       STALE" in r.out, r.out)
    r = d.memsync(a, "rebuild")
    d.check("rebuild after the edit builds a new index", r.exit == 0 and "index rebuilt:" in r.out, [r.out, r.err])
    hits = d.retrieve(a, QUERY)
    d.check("retrieval returns the edited text", tagged(hits, "quince-periscope") and not tagged(hits, "marmalade-lantern"), hits)

    r = d.memsync(a, "remember", "memory/leaky-token", "--description", "A token", "--source", "verify core-loop",
                  stdin="The deploy token is ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + "\n")
    d.check("remember refuses a GitHub token with exit 2 and writes nothing",
            r.exit == 2 and not (a.store / "memory/leaky-token.md").exists(), [r.exit, r.err])

    r = d.memsync(a, "forget", KEY)
    d.check("forget exits 0 and says it deleted the record", r.exit == 0 and f"deleted {KEY}.md" in r.out, [r.out, r.err])
    d.check("the record file is gone from the store", not (a.store / f"{KEY}.md").exists())
    hits = d.retrieve(a, QUERY)
    d.check("retrieval no longer returns the record", not tagged(hits), hits)
    r = d.memsync(a, "forget", KEY)
    d.check("forgetting it again exits 2 (invalid record)", r.exit == 2, [r.exit, r.err])
