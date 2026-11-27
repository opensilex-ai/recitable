# Feature map

What a user can do with silex-memory, and the journey that proves each feature. Journeys are in [`../journeys/`](../journeys/) and run with `python3 skills/verify/scripts/verify.py run <name>`.

| Feature | File | Journey | Sub-features the journey covers |
|---|---|---|---|
| Remember and recall | [remember-and-recall.md](remember-and-recall.md) | `core-loop` | init, remember, retrieve with tag, rebuild, STALE status, secret refusal, forget |
| Codex prompt hook | [codex-prompt-hook.md](codex-prompt-hook.md) | `codex-hook` | hand-over with banner, once per session, other events silent, missing-index warning |
| Share across machines | [share-across-machines.md](share-across-machines.md) | `sync` | init --remote, publish preview, publish --yes, clone, pull, conflict exit 3 |
| Setup and health | [setup-and-health.md](setup-and-health.md) | none yet | |
| Capture and auto-evolve | [capture-and-evolve.md](capture-and-evolve.md) | `lesson-review` | lesson list, accept preview, accept --yes with real retrieval, already accepted, reject, restore to pending (pending files planted, so M2 detection is not covered) |

`move-store`, the daily Lark review (`review`) and `validate` as its own command are not mapped yet.

A sub-feature listed in a feature file without a journey step is unproven. Add the step to a journey, or write a new journey, before relying on it.

## Baseline for every journey

- Each journey starts from empty homes that `d.home(name)` makes under a fresh temp dir. A home holds only `~/.memu/config.env`, with the keys `memsync/config/config.env.template` documents for a local Ollama. Nothing from the real home is read.
- The store is made with `memsync init --store <home>/.silex-memory`. Setup is never run by a journey.
- Embeddings come from the machine's Ollama (`nomic-embed-text` at `localhost:11434`) unless the run passes `--embed fake`.
- memU is the real install in `uv tool dir`/`memu-cli`, used read-only.
