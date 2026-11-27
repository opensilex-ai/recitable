# Share across machines

A user adds a private Git remote to their store, publishes record changes, and every other Mac clones or pulls them and retrieves them with a committed revision in the tag. Two Macs that edit the same record stop with exit 3 and keep both versions.

## Sub-features

- `init-remote` adds the remote as `origin` to an existing store, or clones it into a new one.
- `publish-preview` (`publish` without `--yes`) shows what would be shared and changes nothing.
- `publish` (`publish --yes`) commits the record changes and pushes them to `origin/main`.
- `pull` fetches and merges `origin/main`, then reindexes.
- `conflict` stops `publish --yes` with exit 3, names the record, and keeps both versions.
- `publish-no-remote` exits 4 and keeps the commit (not covered by a journey; `probes/p_fresh_home.sh` leg 4 covers it).
- `publish-probe-refusal` refuses while an `silex-probe-` record exists (not covered by a journey).
- `not-on-main` exits 3 when HEAD is not on `main` (not covered by a journey).

## How to get to it (user POV)

- `memsync init --store ~/.silex-memory --remote <your-private-repo-url>`, then `memsync publish` and `memsync publish --yes`.
- On the next Mac, `memsync setup --store-remote <url>`, or `memsync init --store <path> --remote <url>`.
- `memsync pull` on any Mac.

## Driving it with verify.py

Journey: `skills/verify/journeys/sync.py`. Run `python3 skills/verify/scripts/verify.py run sync`.

Preconditions:

- `verify.py doctor` prints `doctor: OK`.
- The remote is `d.bare_remote(a, "store")`, a bare repository in the run's temp dir. Never point a journey at a real remote.

- **Add the remote.** `init --store <a store>`, then `init --store <a store> --remote <bare>`. Exit 0 and `git remote get-url origin` is the bare path.
- **Preview.** `publish` prints `Nothing was changed` and the bare repository still has no `main`.
- **Publish.** `publish --yes` exits 0 and `git -C <bare> cat-file -e main:memory/lighthouse-keeper.md` succeeds.
- **Clone.** Home b runs `init --store <b store> --remote <bare>`. The record file is in b's store. Retrieval in b returns the tag with a revision that is not `uncommitted` and is a commit in the bare repository.
- **Pull.** Home a remembers `memory/harbour-bell` and publishes. Home b's `pull` prints `merged` and retrieval in b returns the new record.
- **Conflict.** Home a edits the record and publishes. Home b edits it differently and runs `publish --yes`. Exit 3, the output names `memory/lighthouse-keeper`, b's file keeps b's text and the remote keeps a's.

## Gotchas

- The journey follows the README order. It makes the store, then adds the remote with a second `init`. `init --store <new path> --remote <empty bare repository>` also exits 0, with the store on `main` tracking an `origin/main` that does not exist yet.
- The sandbox profile allows network to loopback only, so a journey that names an `https://` or `ssh` remote cannot connect. That is intended.
- Home b's checks start from a clone, so they prove a second Mac. They do not prove `setup --store-remote`, which runs setup.
