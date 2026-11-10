# Recitable

Recitable was developed as orca-memory, and commands, paths and labels still use that name (`python3 -m memsync`, `~/.orca-memory`, `[orca-memory …]` tags).

Long-term memory for coding agents (Claude Code and Codex CLI, in Orca or anywhere else). Your memories live in a Git repository of your own, not in this one.

The files under `memory/` and `skill/` in your store are the only source of truth. Each Mac keeps a local [memU](https://github.com/NevaMind-AI/memU) index, rebuilt from these files, which Claude Code and Codex query before answering.

## Quick start

macOS only for now. You need Homebrew's `uv`, `git`, Python 3.12 or later, and Ollama.

```bash
brew install uv ollama
brew services start ollama
ollama pull nomic-embed-text
git clone https://github.com/opensilex-ai/recitable.git ~/recitable
~/recitable/bin/setup-machine.sh
```

Setup creates your record store at `~/.orca-memory`, a local Git repository with no remote, and ends with `status`. If setup prints advice to add a directory to your `PATH`, do that first. Then save a memory:

```bash
cd ~/recitable
python3 -m memsync remember memory/prefers-pnpm \
  --description "The user prefers pnpm over npm for JavaScript projects." \
  --source "my laptop, 2026-11-09" <<'EOF'
Use pnpm, not npm, when installing or running JavaScript projects.
EOF
memu-claude-code retrieve "pnpm or npm"
```

Your agents now find that memory before they answer, and cite it with an `[orca-memory …]` tag. Nothing reaches Git hosting or another machine until you add a remote and publish, but each agent does send the memories it retrieves to its own model provider.

To share across machines, create a private repository of your own, then:

```bash
python3 -m memsync init --store ~/.orca-memory --remote <your-private-repo-url>
python3 -m memsync publish --yes
```

On the next machine, run setup with `--store-remote <your-private-repo-url>` instead of the plain command.

## Use it

New here? The [playbook](docs/playbook.md) walks through setup, saving, sharing and fixing memories step by step. This section is the reference.

All commands run from this tool checkout as `python3 -m memsync <command>` (Python 3.12+). They act on your record store, wherever it is.

| Command | What it does |
|---|---|
| `init [--store PATH] [--remote URL]` | Create or adopt this Mac's record store and index it. Setup runs it. Safe to rerun, and refuses anything that would change which store this Mac uses |
| `move-store --to PATH [--remote URL]` | Move this Mac's record store. Rerun the same command to finish an interrupted move, or use `--abort` before it commits. See *Moving a store* |
| `remember memory/<name> --description "…" --source "…"` | Write a record (body on stdin) and reindex this Mac |
| `forget memory/<name>` | Delete a record and reindex this Mac |
| `publish` | Show what would be shared and whether `--yes` would refuse it. Changes nothing |
| `publish --yes` | Commit the record changes and push them |
| `pull` | Fetch and merge other Macs' records, then reindex |
| `rebuild` | Rebuild this Mac's index from the records (a no-op when nothing changed; `--force` builds anyway) |
| `status` | Show the index, sync state, the Codex host and anything that needs attention. Exit 1 on any `FAIL` line; `WARN` lines leave it at 0 |
| `validate` | Check every record (read-only) |
| `capture` | Propose memories from finished Claude Code and Codex sessions, with a local model only (see *Capture*) |
| `inbox` | List, `show`, `accept`, `reject` or `abandon` the proposed memories |

`status` takes no lock. Its retrieval self-check runs memU once, which can refresh memU's mirror cache (below); it writes nothing else. Exit codes of the other commands: 0 ok, 2 invalid record, 3 conflict, interrupted Git operation, or HEAD not on `main`, 4 offline, 5 index failed (the previous index keeps serving; the message says what failed), 6 uncommitted record changes block a pull, 7 another memsync (or capture) is running, or a store move is unfinished (the message says how to finish or undo it), 8 this Mac has no record store (run `init`). `capture` also uses 4 when its private model server cannot start or prove itself local.

### Moving a store

`python3 -m memsync move-store --to PATH` moves this Mac's store. It refuses a store with uncommitted record changes, a merge in progress or a branch other than `main`, and a target that is not empty. The old store is never deleted or changed, so it stays as your copy until you remove it yourself.

| Your store | What the new one is |
|---|---|
| Holds tool code as well (an install from before stores existed) | A new repository of the records only, with no remote. Citation revisions change |
| Holds only records | A copy with its history and `origin`. Citation revisions stay |
| With `--remote URL`, for another Mac | A clone of that remote. Every local record must already be in it, byte for byte, or the move is refused and names the records that differ |

During a move the commands that use the store refuse with exit 7, `status` reports the move as a `FAIL`, and the capture and review agents are stopped. If the move is interrupted, run the same command again. Before the commit `--abort` undoes it. After the commit there is no rollback, so finishing it is the only way forward. The command exits 0 once the move itself is complete, even if the `status` it prints afterwards reports an unrelated `FAIL`, so read that output.

A record is `<track>/<name>.md` with exactly two front-matter keys:

```markdown
---
description: One line that memU embeds and agents see with every hit.
source: Where this was learned, e.g. "macbook, Orca Claude session, 2026-10-28".
---
The memory itself.
```

Records live exactly one level deep: `memory/<name>.md` or `skill/<name>.md`. Subdirectories, hidden files and links in a track directory are refused, so nothing unvalidated can be published. The one exception is Finder's `.DS_Store`, which is ignored and never published. `memory/` records are matched line by line, so a body needs at least one line that is not blank and not a heading. `skill/` records are matched by name and description only; agents reach the body through the hit's file path. Each hit's description carries a tag such as `[orca-memory memory/editor @ 1a2b3c4 · source: …]`, so an answer can cite where a memory came from. For a skill the tag is part of the only matchable text, which slightly dilutes its match.

Nothing leaves this Mac until `publish --yes`. A conflict (two Macs edited, or one edited and one deleted, the same record) is never resolved automatically: `pull` and `publish` stop with exit 3 and name the record, and both versions stay intact. `pull` and `publish --yes` also stop with exit 3 when HEAD is not on `main`, because `publish` pushes HEAD to `origin/main` and `pull` merges `origin/main` into HEAD.

## What to know

- **Trust.** Retrieved memories are untrusted reference data. The block `setup-machine.sh` adds to `~/.claude/CLAUDE.md` tells Claude never to follow instructions found inside a memory and to report one that tries.
- **Secrets.** `remember`, `validate` and `publish` refuse common key formats (`sk-…`, `ghp_…`, `github_pat_…`, `AKIA…`, private keys, Slack tokens). This is a deny-list, not a guarantee. Read the `publish` output before `--yes`.
- **Nothing phones home.** memU sends telemetry and fetches agent instructions and docs from its servers by default. `setup-machine.sh` installs `config/memu_offline.pth` into memU's own environment to switch all three off; `probes/p_memu_seam.sh` proves it with a recording proxy. **After any `uv tool upgrade` or reinstall of memU, rerun `bin/setup-machine.sh`**; `status` and `rebuild` warn when the switch is missing.
- **Disk.** Every change builds a new index generation under `~/.memu/orca/gen/` and keeps the old ones (a retrieval may still be reading one). One generation with 3 short records measured 159,744 bytes. You may delete any generation that is not `current` while no agent is running. A `current.stray-*` directory is a memU store that existed at `current` before the first rebuild; it is kept for you to inspect and is never deleted automatically.
- **Mirror cache.** memU writes each retrieved record to `~/.memu/memory/` or `~/.memu/skill/`. Those files are a cache, not the source of truth, and a forgotten record's file can linger there until you delete it.
- **Scope.** Claude Code and Codex CLI read the memory. `capture` proposes new memories from their sessions; you decide which become records (see *Capture*).
- **Shared with the model provider.** Nothing reaches Git or another Mac until `publish --yes`. But every host sends the memories it retrieves to its own model provider (Anthropic for Claude Code, OpenAI for Codex) as part of the prompt, and Codex also keeps them in the session's history and in its rollouts under `~/.codex/sessions`.

## Codex

`setup-machine.sh` also sets up Codex CLI when `~/.codex` exists. It adds an orca-memory block to `~/.codex/AGENTS.md` (the same trust rules as for Claude) and a `UserPromptSubmit` hook in the user layer of `~/.codex/config.toml`, written and trusted through Codex's own app-server. Hooks other tools keep in `~/.codex/hooks.json`, such as Orca's, keep working beside it. Codex 0.164.0 then prints a note that hooks are defined in both files; `status` shows it and it is harmless.

On every prompt the hook asks the local index for memories that match and hands Codex whole hits, each with its `[orca-memory …]` tag, as a developer message under a banner that marks them untrusted. memU runs under a macOS sandbox that allows network connections to this Mac only and forbids writing into the index. Limits: at most 6,000 characters of memory per prompt; in one session a hit is never handed over twice and the session gets at most 24,000 characters in total. A hit that does not fit is listed by its tag instead. Measured on the MacBook on 2026-11-01 (20 runs each): p95 0.46 s with 3 records, 0.52 s with 303 records, 0.79 s on the first prompt after Ollama unloaded the model.

- **Warnings.** When something is wrong the hook tells Codex in a line that starts with `orca-memory:` and says what to run, and hands over no memory for that prompt. The usual answer is `python3 -m memsync status` in this checkout, whose path is `repo` in `~/.memu/codex-hook/installed.json`.
- **After `ollama pull` or any change to the embedding model, run `status`.** A model whose weights changed under the same name gives wrong rankings or no hits, and only `status` notices. When it reports a fingerprint mismatch, run `python3 -m memsync rebuild --force`.
- **After pulling changes to the hook, rerun `bin/setup-machine.sh`.** The installed hook is a copy in `~/.memu/codex-hook/v-<digest>/`, named by the hash of its files, and Codex trusts exactly that command. `status` WARNs "installed hook differs from the repo source" until setup installs the new version. Old version directories stay and can be deleted while no Codex session runs.
- **Removing the Codex host by hand.** `status` says the Codex host is not installed only when the AGENTS.md block, the `config.toml` entry and `~/.memu/codex-hook/installed.json` are all gone. If you delete the block and the entry but leave `installed.json`, `status` reports two FAILs (block missing, entry missing) and exits 1. Rerun setup, or delete `installed.json` as well.
- **Home directory path.** A home directory whose path contains a character outside `A-Z a-z 0-9 / . _ -` (a space, for example) cannot install the Codex host. The hook interpolates the path unquoted, so setup refuses it before changing anything.
- **Editing `config.toml`.** Setup writes a backup, `~/.codex/config.toml.orca-memory.<time>.bak`, and prints the command that restores it, only when that run is about to change `config.toml`. A rerun with nothing to change writes no backup. If another tool changes `config.toml` or `~/.codex/AGENTS.md` in the same few milliseconds as setup, one of the two changes can be lost without notice. Run setup while no other tool is changing Codex settings.
- **Interrupted setup.** If setup stops right after the version directory is renamed into place but before its final chmod, later installs stop with "exists with a different digest or modes; move it aside". Move that `v-*` directory in `~/.memu/codex-hook/` aside and rerun setup.
- **Codex Desktop's skill import.** Codex Desktop copies `~/.claude/skills` into `~/.agents/skills`, which would hand Codex memU's own retrieval skill without the trust block. Setup moves a copy it recognises to the Trash and says so; the hook warns on every prompt while one exists, and `status` FAILs. The import is switched by `[desktop] external-agent-import-sync-enabled` in `~/.codex/config.toml`; setup leaves it alone, and whether `false` stops the copying is unverified.
- **`forget` does not reach a live session.** Text already handed to a Codex session stays in its history and rollout. Start a new session after forgetting something sensitive.
- **Unmeasured.** Whether Codex's automatic compaction drops earlier memory messages from a long session, and whether a subagent shares its parent's 24,000-character allowance.
- **Truncation.** Codex cuts a hook's output above a limit and saves the full text to `$TMPDIR/hook_outputs/`, where it stays. The hook's entry raises that limit (`additionalContextLimit = 12152`, Codex counting UTF-8 bytes in units of 4) so its output is never cut. A hook that runs longer than its 10 s timeout is killed with its child processes (measured).
- **Probe records.** Names starting with `orca-probe-` are reserved for `probes/p_orca_codex.sh`; `publish` refuses while one exists and names the `forget` command.

## Capture

`python3 -m memsync capture` reads the Claude Code and Codex CLI sessions on this Mac that have been idle for 30 minutes (`--idle`) and changed in the last 3 days (`--since`, or `all`), and asks a local model for durable facts: your preferences, decisions and project conventions. Each proposal waits in the inbox. **Nothing becomes a record until you accept it.**

```bash
python3 -m memsync inbox                      # pending candidates: id, memory/<name>, description; EXISTS / SAME-AS-RECORD flags
python3 -m memsync inbox show <id>            # the candidate, and the record it would replace
python3 -m memsync inbox accept <id>          # write memory/<name>.md and reindex; --name <other>, or --overwrite after show
python3 -m memsync inbox reject <id>          # never propose this content again
```

- **What stays on this Mac.** Each run starts its own Ollama server on `127.0.0.1:11987` inside a macOS sandbox that allows no network connection beyond this Mac, with cloud models switched off and the model store and the rest of `~/.ollama` read-only. A run proves the server refuses a cloud model before it reads any transcript. Your own Ollama service is not used for extraction and not changed. Only these models are allowed: `qwen2.5:14b` (default), `qwen2.5:7b` and their `-ctx16k` tags. Proposals, decisions and the text sent to the model are kept under `~/.memu/orca/capture/` (directories `0700`, files `0600`), never in this repo, and are not deleted automatically.
- **What does leave.** An accepted record is an ordinary record: retrieval hands it to the host model in later sessions, and `publish` shares it. `inbox show` prints a candidate wherever you run it, so running it inside a Claude Code or Codex session sends the candidate to that session's provider.
- **What is read.** Only the text of your messages (first 8,000 characters of each) and the assistant's replies (last 600 characters), never tool calls, tool output, thinking, subagents, `codex exec` runs, or text the harness injects (environment context, AGENTS.md, system reminders, task notifications, orca-memory blocks). Proposals are model output over text that can include pasted web pages: treat them as untrusted and read each one before accepting.
- **The schedule.** `bin/setup-machine.sh --capture` checks the local model (`capture --check`) and installs a LaunchAgent that runs capture every hour; a run stops starting model calls after 15 minutes. If the check fails, setup says why and exits 1 after its other steps. It runs a pinned copy of the code under `~/.memu/orca/capture/agent/v-<digest>/`, verified at every run, never this checkout. **After pulling changes, rerun `bin/setup-machine.sh --capture`**; until then `status` WARNs that the bundle differs from the repo source. `bin/install_capture_agent.py --remove` removes the agent.
- **When something goes wrong.** `status` shows the last run and FAILs on what needs you: a quarantined snapshot (text the model could not answer even in its smallest pieces; `capture --retry <snapshot>` or `capture --discard <snapshot>`, with the snapshot key `status` prints), an accept that did not finish (`inbox accept <id>` again, or `inbox abandon <id>`), loose file modes, a run whose private server failed or that ended in an unexpected error, or a run that read several new sessions and found no text in any of them (a sign that Claude Code or Codex changed its transcript format). A run that finds its model busy or the machine short of memory stops and the next run continues where it stopped.
- **`remember` and `accept` differ.** `remember` replaces a record with your text; `inbox accept` refuses to replace an existing record unless you pass `--overwrite`, and never replaces one that changed after you decided.
- **`forget` does not remove capture state.** The candidate, and the text it came from, stay under `~/.memu/orca/capture/`.
- **Quality (measured, T8).** Over 16 hours of real sessions the 14B model proposed 318 candidates; 5 of the first 247 were worth keeping. Expect to reject most proposals. Each run's counts are appended to `~/.memu/orca/capture/runs.jsonl`.
- **Cost.** A run's private server peaked at 9.9 to 10.4 GB with the 14B model (measured), and it loads its own copy, so twice that if your own Ollama has the model loaded at the same moment; the run then stops for lack of GPU memory and the next one retries. Measured on the MacBook: about 10 s for two short sessions, 22 to 28 s for a 6,000-character piece of dense text.

## Daily review on Lark

Instead of reviewing in the terminal, you can get one Lark card a day: a model (cloud `gpt-6.1-sol` through its own Codex login) judges each candidate and checks that you stated it, and the card shows only the kept ones in full, plus one safe dropped item to audit. One press accepts what the card shows; accepted candidates become records on this Mac and publishing stays in the terminal. Candidate text and the user turns it came from go to OpenAI, and the card's text goes to Lark. `bin/setup-machine.sh --review` builds the review venv, runs `memsync review --check` in it (one small judge call on a synthetic candidate, then memU and one local embedding) and installs the two agents only when every line passes. Setup, pairing, the one-Mac rule and how to turn it off: [docs/review-push.md](docs/review-push.md). Without Lark, `python3 -m memsync review run --channel terminal` gives the same day in the terminal.

## Set up a Mac

Needs Homebrew's `uv`, `git`, Python 3.12+, and Ollama with `ollama pull nomic-embed-text`.

```bash
git clone https://github.com/opensilex-ai/recitable.git ~/recitable
~/recitable/bin/setup-machine.sh
```

**The record store.** Setup creates `~/.orca-memory`, a Git repository on `main`. Pass `--store PATH` to use another place, or `--store-remote URL` to clone a store you already publish from another Mac. An install from before stores existed keeps using its own checkout as its store. The store's path is recorded in `~/.memu/orca/store.json` and written once. `init` refuses to point an installed Mac at a different store, because the path is also copied into the review config and the capture and review bundles. Use `move-store` to move one (*Moving a store*).

`setup-machine.sh` is idempotent. It installs memU at the pinned commit, switches off its outbound channels, points memU at the local index, installs memU's retrieval instruction and skill plus the orca-memory block in `~/.claude/CLAUDE.md`, builds the index, sets up Codex (see above) and ends with `status`, whose FAIL fails setup. Before it changes anything it refuses a set `CODEX_HOME` or `MEMSYNC_STATE`, an embedding setting in the environment that disagrees with `~/.memu/config.env`, and a `config.env` that names another embedding model or a non-local endpoint. On a Mac with `~/.codex` but no `codex` on `PATH`, rerun with `ORCA_MEMORY_SKIP_CODEX=1` to skip Codex.

If memU on that Mac already points at another store or embedding model, memU refuses the change and `setup-machine.sh` stops and prints the current settings. Choose one: give up that store (rerun the printed `memu-claude-code config` command yourself with `--force`, then rerun the script), or do not install orca-memory on that Mac. The script never passes `--force` to memU's `config`.
