# Remember and recall

A user saves a memory as a record in their own Git store, and every agent on the Mac finds it before answering and cites it with a `[silex-memory <track>/<name> @ <rev> · source: …]` tag. Forgetting it removes it from the store and the index.

## Sub-features

- `init` creates the record store and its first index.
- `remember` writes `memory/<name>.md` (body on stdin, exactly two front-matter keys) and reindexes.
- `retrieve` is memU's `memu-claude-code retrieve "<query>"`, which Claude Code's `memu-retrieve` skill runs. Each hit's description carries the tag.
- `rebuild` is a no-op when nothing changed and builds a new generation when a record changed.
- `status-index` reports `records: N in repo, N in index` and `index: matches the repo`, or `index: STALE` after a hand edit.
- `secrets` makes `remember` refuse common key formats with exit 2.
- `forget` deletes the record and reindexes. Forgetting a missing record exits 2.
- `rebuild-force` builds even when nothing changed (not covered by a journey).
- `skill-track` records under `skill/` matched by name and description only (not covered by a journey).

## How to get to it (user POV)

- `memsync remember memory/<name> --description "…" --source "…"` with the body on stdin, from any directory.
- `memsync forget memory/<name>`, `memsync rebuild [--force]`, `memsync status`.
- Ask Claude Code a question. The CLAUDE.md block and the `memu-retrieve` skill run `memu-claude-code retrieve`.
- Edit a record file in the store by hand, then `memsync rebuild`.

## Driving it with verify.py

Journey: `skills/verify/journeys/core-loop.py`. Run `python3 skills/verify/scripts/verify.py run core-loop`.

Preconditions:

- `verify.py doctor` prints `doctor: OK`.
- Ollama answers with `nomic-embed-text`, or the run passes `--embed fake`.

- **Create the store.** `d.memsync(a, "init", "--store", str(a.store))`. Exit 0 and `<store>/.git` exists.
- **Remember.** `d.memsync(a, "remember", "memory/zeppelin-hangar", "--description", …, "--source", …, stdin=…)`. Stdout has `wrote memory/zeppelin-hangar.md`. The file's front matter is exactly `description` and `source`.
- **Status.** `d.memsync(a, "status")`. Stdout has `records:     1 in repo, 1 in index` and `index:       matches the repo`.
- **Retrieve.** `d.retrieve(a, "what is the zeppelin hangar code word")` returns the parsed hits. One hit's description holds `[silex-memory memory/zeppelin-hangar @ uncommitted · source: verify core-loop]` and its text holds the body.
- **Rebuild.** `d.memsync(a, "rebuild")` prints `index up to date`. After a hand edit of the file, `status` prints `index:       STALE`, `rebuild` prints `index rebuilt:` and retrieval returns the new text only.
- **Secret.** `remember` with a `ghp_…` body exits 2 and writes no file.
- **Forget.** `d.memsync(a, "forget", "memory/zeppelin-hangar")` prints `deleted memory/zeppelin-hangar.md`, the file is gone and retrieval returns no hit with the tag. A second `forget` exits 2.

## Gotchas

- The tag says `@ uncommitted` until the record is committed by `publish --yes`. After that it names the commit.
- memU writes each retrieved record into `~/.memu/memory/` as a cache (each hit's `path` points there). README says a forgotten record's cache file can stay. Assert on the retrieval hits, not on that directory.
- With `--embed fake` the vectors are hashes, so ranking means nothing. The journey stays valid only because each query has one candidate record.
- In a home made by `init` alone, `status` exits 0 and prints `codex host: not installed` and `capture: not set up`. Its exit code also depends on Codex, capture, review and evolve state, so the journey asserts on the record and index lines.
