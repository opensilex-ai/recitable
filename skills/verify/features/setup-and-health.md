# Setup and health

A user installs silex-memory on a Mac with `memsync setup`, checks it with `status` and `doctor`, and removes it with `uninstall`. Setup installs memU at the pinned commit, writes `~/.memu/config.env`, the CLAUDE.md block and the `memu-retrieve` skill, creates the store, builds the index, installs the Codex hook and ends with `status`.

## Sub-features

- `setup` sets the Mac up and is safe to rerun (not covered by a journey).
- `setup-dry-run` lists every file setup would change and what can leave the Mac, and writes nothing (not covered by a journey).
- `status` shows the index, the store, sync state and the Codex host, and exits 1 on any FAIL line. Its record and index lines are checked inside `core-loop`; the Codex, capture, review and evolve lines are not.
- `validate` checks every record, read-only (not covered by a journey).
- `doctor` writes a reserved record, asks each installed host one question and checks the answer cites it (not covered by a journey).
- `uninstall` lists, and with `--yes` removes, what setup wrote (not covered by a journey).

## How to get to it (user POV)

- `memsync setup --dry-run`, then `memsync setup`, after `uv tool install git+https://github.com/opensilex-ai/recitable`.
- `memsync status`, `memsync validate`, `memsync doctor` and `memsync doctor --yes`.
- `memsync uninstall`, then `memsync uninstall --yes`.

## Driving it with verify.py

No journey yet. Preconditions a journey would need, and why each is not in place:

- `setup` installs memU with `uv tool install` into the home it runs in, which downloads memU and its dependencies, and links commands into `/opt/homebrew/bin` unless `SILEX_MEMORY_BIN_DIR` is set. The helper's sandbox denies writes to `/opt/homebrew` and allows loopback network only, so a setup journey needs its own profile. `probes/p_fresh_home.sh --workdir <new empty dir>` already drives setup in throwaway homes under a sandbox that denies writes to the real home. Run it instead.
- `doctor --yes` sends a question and a retrieved memory to each host's model provider (Anthropic, OpenAI). That is an outside service. Never run it from a verification journey.
- `uninstall --yes` asks launchd about the capture and review agents. A journey must not touch launchd.

## Gotchas

- README says `setup`, `setup --dry-run` and `uninstall --yes` refuse a set `MEMSYNC_STATE` or `CODEX_HOME`, and `move-store` refuses a set `MEMSYNC_STATE`. Isolate them with a temporary `HOME`, as the helper does, not with those variables.
- `status` compares the installed Codex block with the rendering of the process that runs it. A `status` from another install reports the block as different.
