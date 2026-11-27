"""Two homes share records through a local bare remote by publish, clone and pull, and a conflict stops with exit 3."""

# Expected values come from README.md: "To share across machines ... memsync init --store ~/.silex-memory --remote
# <url>; memsync publish --yes", the command table (publish without --yes "Changes nothing", pull "Fetch and merge
# other Macs' records, then reindex", init --remote "cloned when the store is new"), the exit-code paragraph and
# "A conflict ... is never resolved automatically: pull and publish stop with exit 3 and name the record, and both
# versions stay intact." The remote is a bare repository in the run's temp dir; nothing leaves this Mac.

import re

KEY = "memory/lighthouse-keeper"


def hit_rev(hits, name):
    for hit in hits:
        found = re.search(r"\[silex-memory memory/" + re.escape(name) + r" @ ([^ \]·]+)", hit.get("description") or "")
        if found:
            return found.group(1), hit.get("text") or ""
    return None, ""


def run(d):
    a, b = d.home("a"), d.home("b")
    remote = d.bare_remote(a, "store")

    d.memsync(a, "init", "--store", str(a.store))
    r = d.memsync(a, "init", "--store", str(a.store), "--remote", str(remote))
    origin = d.git(a, a.store, "remote", "get-url", "origin").out.strip()
    d.check("init --remote on an existing store adds the remote as origin", r.exit == 0 and origin == str(remote), [r.err, origin])

    d.memsync(a, "remember", KEY, "--description", "Lighthouse keeper's name", "--source", "verify sync",
              stdin="The lighthouse keeper is called Ottoline Brack.\n")
    r = d.memsync(a, "publish")
    d.check("publish without --yes says nothing was changed", r.exit == 0 and "Nothing was changed" in r.out, [r.out, r.err])
    d.check("publish without --yes pushes nothing", d.git(a, remote, "rev-parse", "--verify", "-q", "main").exit != 0)

    r = d.memsync(a, "publish", "--yes")
    d.check("publish --yes exits 0", r.exit == 0, [r.out, r.err])
    d.check("the remote's main holds the record", d.git(a, remote, "cat-file", "-e", f"main:{KEY}.md").exit == 0)

    r = d.memsync(b, "init", "--store", str(b.store), "--remote", str(remote))
    d.check("a second home's init --remote clones the store", r.exit == 0 and (b.store / f"{KEY}.md").is_file(), [r.out, r.err])
    rev, text = hit_rev(d.retrieve(b, "who is the lighthouse keeper"), "lighthouse-keeper")
    d.check("the second home retrieves the record with a committed revision", rev not in (None, "uncommitted") and "Ottoline" in text, [rev, text])
    d.check("that revision is a commit in the remote", rev is not None and d.git(a, remote, "cat-file", "-e", f"{rev}^{{commit}}").exit == 0, rev)

    d.memsync(a, "remember", "memory/harbour-bell", "--description", "Harbour bell schedule", "--source", "verify sync",
              stdin="The harbour bell rings at seven bells on the morning watch.\n")
    d.memsync(a, "publish", "--yes")
    r = d.memsync(b, "pull")
    d.check("pull on the second home merges and exits 0", r.exit == 0 and "merged" in r.out, [r.out, r.err])
    rev, text = hit_rev(d.retrieve(b, "when does the harbour bell ring"), "harbour-bell")
    d.check("after pull the second home retrieves the new record", rev is not None and "seven bells" in text, [rev, text])

    d.memsync(a, "remember", KEY, "--description", "Lighthouse keeper's name", "--source", "verify sync",
              stdin="The lighthouse keeper is called Ottoline Brack-Vane.\n")
    r = d.memsync(a, "publish", "--yes")
    d.check("home a publishes its edit", r.exit == 0, [r.out, r.err])
    d.memsync(b, "remember", KEY, "--description", "Lighthouse keeper's name", "--source", "verify sync",
              stdin="The lighthouse keeper is called Ottoline Marsh.\n")
    r = d.memsync(b, "publish", "--yes")
    d.check("home b's conflicting publish stops with exit 3 and names the record", r.exit == 3 and KEY in r.out + r.err, [r.exit, r.out, r.err])
    d.check("home b keeps its own version", "Ottoline Marsh" in (b.store / f"{KEY}.md").read_text())
    shown = d.git(a, remote, "show", f"main:{KEY}.md").out
    d.check("the remote keeps home a's version", "Brack-Vane" in shown, shown)
