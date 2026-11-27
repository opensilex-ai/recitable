# Capture and auto-evolve

silex-memory proposes memories from finished Claude Code and Codex sessions with a local model and holds them in an inbox until the user accepts them. Auto-evolve turns a rule the user repeats in two conversations into a record, archives records unused for 60 days, and writes a weekly digest.

## Sub-features

- `capture` reads idle sessions and asks a private Ollama server on `127.0.0.1:11987` for candidates (not covered by a journey).
- `inbox` lists candidates; `inbox show|accept|reject|abandon <id>` acts on one (not covered by a journey).
- `evolve scan|retire|run|set-host|forget-host` counts usage, archives and runs the scheduled pass (not covered by a journey).
- `digest` shows the latest weekly digest; `digest --dry-run` builds this week's now (not covered by a journey).
- `retract <key>` and `restore <key>` turn a record into a restorable tombstone and back, on the evolve host (not covered by a journey).
- `lesson list|accept|reject` reviews pending lessons one at a time (journey `lesson-review`, with planted pending files).
- `review` builds and sends the daily Lark card (not covered by a journey; it sends to Lark and OpenAI).

## How to get to it (user POV)

- `memsync capture`, then `memsync inbox`, `memsync inbox show <id>` and `memsync inbox accept <id>`.
- `memsync setup --capture` installs an hourly LaunchAgent. `memsync setup --evolve host` installs the daily evolve agent.
- `memsync digest`, `memsync retract memory/<name>`, `memsync restore memory/<name>`.

## Driving it with verify.py

No journey yet. Preconditions a journey would need:

- Capture needs session transcripts in the temp home's `~/.claude/projects` or `~/.codex/sessions`, and the `qwen2.5:14b` or `qwen2.5:7b` model in Ollama. It starts its own sandboxed Ollama server, which may not nest inside the helper's sandbox (see the Codex hook Gotchas).
- `retract` and `restore` need the temp home to be the evolve host (`memsync evolve set-host`). That command skips the capture check when run by hand, so it may be drivable without a model. Untested.
- Repo fixtures that a journey could reuse are in `tests/fixtures/capture` and `tests/fixtures/evolve`, and `tests/capture_driver.py` runs `memsync` with a fake private model server and a scripted extractor.

## Gotchas

- Never install the capture, review or evolve LaunchAgents from a journey. `setup --capture`, `setup --review` and `setup --evolve` all do.
- `review` and the weekly card send text to Lark, and the judge sends candidates to OpenAI. Keep them out of verification runs.
- Capture state lives under `~/.memu/silex/capture/` and is never deleted automatically. In a temp home it goes with the work dir.
