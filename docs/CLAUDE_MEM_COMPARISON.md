# claude-mem and silex-memory compared

Written 2026-11-26. Sources: `thedotmack/claude-mem` at `main` on that day (v17.0.1, Apache-2.0, 119,956 stars as `gh search repos` reported that day), read through the GitHub API from its README, `docs/public/`, `plugin/hooks/hooks.json`, `plugin/modes/code.json` and `src/`; nothing was cloned, installed or run. silex-memory at `53464d9`. Every claude-mem line below was read in those files unless it says inferred.

## The two bets

claude-mem records everything and relies on retrieval. A second agent, the observer, compresses each tool call into a typed observation, and a search workflow finds it later. silex-memory keeps little and relies on review. A record exists because the owner accepted it, or stated it twice in their own words, since the papers in [ROADMAP.md](ROADMAP.md) report that retrieved experience helps little and can hurt.

## Side by side

| | claude-mem | silex-memory |
|---|---|---|
| What is stored | Every tool call's input and output except a skip list, raw prompts and per-session summaries, compressed into observations with a type (bugfix, feature, decision, discovery and others) and concepts | Records of two tracks, `memory` and `skill`, each with a description and a source |
| Write path | Automatic. Hooks on prompt, tool use and stop queue events; the observer model (Claude Haiku by default, on the user's subscription) answers per event with a default batch size of 1 (the per-event cost is inferred from that setting) | `remember`; capture with a local model, then accept (5 of the first 247 candidates kept); evolve promotes a rule stated verbatim in two sessions |
| Store | SQLite with FTS5 and a Chroma vector index in `~/.claude-mem/`, on one machine; paid cloud sync is opt-in | Markdown in the owner's Git repository; each Mac rebuilds a local memU index from it |
| Retrieval | SessionStart injects an index of the 50 most recent observations of the project; MCP tools in layers, `search` then `timeline` then `get_observations`; semantic search with keyword fill | Embedding search on every turn (a skill on Claude Code, a hook on Codex); the Codex hook lists hits that do not fit by tag only |
| Privacy | `<private>` tags stripped before storage; excluded projects; opt-in regex redaction; anonymous telemetry on by default | Local capture model with a confined extraction step; secret deny-list on every write; no telemetry; from this change, `<private>` tags and excluded projects |
| Review | None before storage | The owner accepts each record, in the terminal or on a Lark card. The one exception is auto-evolve, which promotes a rule the owner stated verbatim in two sessions and reports it in a weekly digest. `memsync retract <key>` undoes it, and the digest's Lark card has a retract button when the listener is installed (`memsync setup --evolve host --lark`) |
| Interface | Web viewer, work-state page, review stack | CLI and Lark cards |
| Hosts | Adapters for about 13 agents | Claude Code and Codex CLI |
| Runtime | Node, Bun, a local HTTP worker, a Python sidecar for Chroma | Python, Ollama, memU; no daemon besides scheduled agents |
| Known trouble | Worker lifecycle, version-mismatch loops after releases, observer authentication, Chroma reliability (open issues) | Low capture yield; no evidence yet that memory helps on real tasks (roadmap E3) |

## What silex-memory took

| claude-mem feature | In silex-memory | Why |
|---|---|---|
| `<private>` tags | `<private>…</private>` cut at projection for capture and evolve, cut again by the daily judge | Capture read every message, and the judge sends source turns to a cloud model. One sentence could not be kept out. |
| Excluded projects | `~/.memu/silex/capture-exclude` for capture, evolve and seed | Capture read every project. A client project could not be kept out. |
| Ingest of Claude Code auto memory | `memsync seed` | Roadmap C1. The files are already name, description and body, so no model is needed. |

## What it noted for later

| claude-mem feature | Where it went | Why not now |
|---|---|---|
| Keyword search beside embeddings | Roadmap C4 | Needs a retrieval path beside memU and a measurement. |
| Token cost shown per hit | Roadmap C4 | Cheap once C4 has a harness. |
| Layered MCP tools (ids first, bodies on request) | Roadmap E1 | E1 is the planned MCP server. |
| More host adapters | Roadmap E1 and E2 | One MCP interface covers most of them. |

## What it will not take

| claude-mem feature | Why not |
|---|---|
| Recording every tool call, session summaries, a timeline | The roadmap's rule is to store compact lessons and never raw sessions. A timeline needs the raw sessions. |
| Injecting recent context at SessionStart | Measurement C1 found a pushed hook adds at most about 4 points over the per-turn skill. |
| A web viewer | The store is Markdown in Git, which any editor shows. |
| Cloud sync, a hosted observer, a team workspace, telemetry | They conflict with the promise that memories stay on the owner's machines and repository. |
| An observer model call per tool event | Cost and noise. Capture's yield is already about 2% with far less input. |
