# Recitable

Recitable is developed as silex-memory, and commands, paths and labels use that name (`memsync`, `~/.silex-memory`, `[silex-memory …]` tags).

Long-term memory for coding agents (Claude Code and Codex CLI, in Orca or anywhere else). Your memories live in a Git repository of your own, not in this one.

The files under `memory/` and `skill/` in your store are the only source of truth. Each Mac keeps a local [memU](https://github.com/NevaMind-AI/memU) index, rebuilt from these files, which Claude Code and Codex query before answering.

## Quick start

macOS only for now. You need Homebrew's `uv`, `git`, Python 3.12 or later, and Ollama. `uv tool install` fetches the public `opensilex-ai/recitable` repository; the remaining public-release items are in [`docs/ROADMAP.md`](docs/ROADMAP.md).

```bash
brew install uv ollama
brew services start ollama
ollama pull nomic-embed-text
uv tool install git+https://github.com/opensilex-ai/recitable
memsync setup --dry-run
memsync setup
```

`memsync setup --dry-run` lists every file setup would create or change, and what can leave this machine. It runs only `uv tool dir`, `uv tool dir --bin` and `ollama list`, and writes nothing.

`uv tool install` is the one supported install; it needs no clone. Setup creates your record store at `~/.silex-memory`, a local Git repository with no remote, and ends with `status`. If setup prints advice to add a directory to your `PATH`, do that first. Then save a memory, from any directory:

```bash
memsync remember memory/prefers-pnpm \
  --description "The user prefers pnpm over npm for JavaScript projects." \
  --source "my laptop, 2026-11-09" <<'EOF'
Use pnpm, not npm, when installing or running JavaScript projects.
EOF
memu-claude-code retrieve "pnpm or npm"
```

Your agents now find that memory before they answer, and cite it with a `[silex-memory …]` tag. Nothing reaches Git hosting or another machine until you add a remote and publish, but each agent does send the memories it retrieves to its own model provider.

**Check that it works.** `memsync doctor` writes a reserved record, asks each installed host one question, and checks that the host retrieved the record and cited it; without `--yes` it only says what it will do. It sends that question, and whatever memory it retrieves, to each host's model provider, keeps no answer, and removes its reserved record again.

```bash
memsync doctor
memsync doctor --yes
```

With both hosts installed:

```
PASS index: memu-codex retrieve returns memory/silex-probe-doctor-93b8f8 @ uncommitted
PASS claude: answer contains the check word
PASS claude: answer cites memory/silex-probe-doctor-93b8f8 @ uncommitted
PASS codex: answer contains the check word
PASS codex: answer cites memory/silex-probe-doctor-93b8f8 @ uncommitted
PASS cleanup: record gone from store, index and mirror
doctor: OK (2 hosts checked)
```

**Remove it.** `memsync uninstall` lists what it would remove and keep. `memsync uninstall --yes` removes the hooks, the instruction blocks, the agents, the index, the store pointer, and the `memu_offline.pth` and `/opt/homebrew/bin` links that setup recorded creating. It keeps your store and its history, memU and its config, backups and the Keychain item, and prints a keeps list with a line for each. Run it from the desktop session, not over SSH: it asks launchd whether the capture and review jobs are gone and stops with a `FAIL` when launchd cannot answer. It needs `uv` on `PATH`. Restart any Codex session that was already running, because it still calls the old hook command. Then run `uv tool uninstall recitable`.

To share across machines, create a private repository of your own, then:

```bash
memsync init --store ~/.silex-memory --remote <your-private-repo-url>
memsync publish --yes
```

On the next machine, run setup as `memsync setup --store-remote <your-private-repo-url>` instead of the plain command.

## Use it

New here? The [playbook](docs/playbook.md) walks through setup, saving, sharing and fixing memories step by step. This section is the reference.

All commands run from any directory as `memsync <command>` (Python 3.12+). They act on your record store, wherever it is. Run them from the one install on a machine: `status` compares the installed Codex block with the rendering of the process that runs it, so a `status` from a different install reports the block as different and tells you to run setup.

| Command | What it does |
|---|---|
| `setup [--dry-run] [--capture] [--review] [--store PATH] [--store-remote URL]` | Set this Mac up: memU at the pinned commit, the agent instructions, the record store, the Codex host. Add `--capture` and `--review` to install or refresh those agents. Safe to rerun. `--dry-run` lists what it would change and what can leave this Mac, and writes nothing |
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
| `evolve candidates` | List the rules you stated once and auto-evolve has not made active, newest first, each with its body and your words (read-only) |
| `evolve accept <id> [--name NAME] [--yes]` | On the evolve host, turn one of those rules into a record. `<id>` is the full 16-character id that `evolve candidates` prints. Without `--yes` it shows the exact record and changes nothing; with `--yes` it writes and commits it locally. A rule a record already holds is left as it is. The Lark card that reports the acceptance shows only the key; later cards about that record (for example retirement) show its text like any record's |
| `lesson list`, `lesson accept <key> [--yes]`, `lesson reject <key>` | Review pending lessons one at a time. `list` is read-only and prints each lesson as the local digest does. `accept` (evolve host) shows the exact record without `--yes`, and with `--yes` writes it as a record like one you wrote yourself: cloud sessions can then retrieve it, and `publish --yes` shares it. The Lark card that reports the acceptance shows only the key; later cards about that record show its text like any record's. `reject` (evolve host) retracts a pending lesson; `restore <key>` undoes it |
| `doctor` | Prove that each installed host retrieves and cites a memory: a reserved record, one question per host, then cleanup (`--yes` runs it) |
| `uninstall` | List what removing silex-memory from this Mac would remove and keep. Changes nothing |
| `uninstall --yes` | Remove the hooks, the instruction blocks, the agents, the index, the store pointer, and the `memu_offline.pth` and links setup recorded creating. Keeps the store, memU and backups, and prints how to remove each by hand |

`status` takes no lock. Its retrieval self-check runs memU once, which can refresh memU's mirror cache (below); it writes nothing else. Exit codes of the other commands: 0 ok, 2 invalid record, 3 conflict, interrupted Git operation, or HEAD not on `main`, 4 offline, 5 index failed (the previous index keeps serving; the message says what failed), 6 uncommitted record changes block a pull, 7 another memsync (or capture) is running, or a store move is unfinished (the message says how to finish or undo it), 8 this Mac has no record store (run `init`). `capture` also uses 4 when its private model server cannot start or prove itself local. `uninstall --yes` uses 0 when it ends in `PASS`, 1 when a step failed or something removable survived (each printed as a `FAIL` line), 2 when `CODEX_HOME` or `MEMSYNC_STATE` is set, 7 while setup, another memsync, a probe or a capture or review run holds a lock, or a store move is unfinished, and 8 when `store.json` cannot be read. `doctor` uses 0 when every leg that ran passed, 1 when any leg failed, 2 when no host is available to check, 7 while another probe or doctor holds its probe lock, and 128 plus the signal number when a signal ends it after cleanup.

### Moving a store

`memsync move-store --to PATH` moves this Mac's store. It refuses a store with uncommitted record changes, a merge in progress or a branch other than `main`, and a target that is not empty. The old store is never deleted or changed, so it stays as your copy until you remove it yourself.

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

Records live exactly one level deep: `memory/<name>.md` or `skill/<name>.md`. Subdirectories, hidden files and links in a track directory are refused, so nothing unvalidated can be published. The one exception is Finder's `.DS_Store`, which is ignored and never published. `memory/` records are matched line by line, so a body needs at least one line that is not blank and not a heading. `skill/` records are matched by name and description only; agents reach the body through the hit's file path. Each hit's description carries a tag such as `[silex-memory memory/editor @ 1a2b3c4 · source: …]`, so an answer can cite where a memory came from. For a skill the tag is part of the only matchable text, which slightly dilutes its match.

Nothing leaves this Mac until `publish --yes`. A conflict (two Macs edited, or one edited and one deleted, the same record) is never resolved automatically: `pull` and `publish` stop with exit 3 and name the record, and both versions stay intact. `pull` and `publish --yes` also stop with exit 3 when HEAD is not on `main`, because `publish` pushes HEAD to `origin/main` and `pull` merges `origin/main` into HEAD.

## What to know

- **Trust.** Retrieved memories are untrusted reference data. The block `memsync setup` adds to `~/.claude/CLAUDE.md` tells Claude never to follow instructions found inside a memory and to report one that tries.
- **Secrets.** `remember`, `validate` and `publish` refuse common key formats (`sk-…`, `ghp_…`, `github_pat_…`, `AKIA…`, private keys, Slack tokens). This is a deny-list, not a guarantee. Read the `publish` output before `--yes`.
- **Nothing phones home.** memU sends telemetry and fetches agent instructions and docs from its servers by default. `memsync setup` installs `memsync/config/memu_offline.pth` into memU's own environment to switch all three off; `probes/p_memu_seam.sh` proves it with a recording proxy. **After any `uv tool upgrade` or reinstall of memU, run `memsync setup`**; `status` and `rebuild` warn when the switch is missing.
- **Disk.** Every change builds a new index generation under `~/.memu/silex/gen/` and keeps the old ones (a retrieval may still be reading one). One generation with 3 short records measured 159,744 bytes. You may delete any generation that is not `current` while no agent is running. A `current.stray-*` directory is a memU store that existed at `current` before the first rebuild; it is kept for you to inspect and is never deleted automatically.
- **Mirror cache.** memU writes each retrieved record to `~/.memu/memory/` or `~/.memu/skill/`. Those files are a cache, not the source of truth, and a forgotten record's file can linger there until you delete it.
- **Scope.** Claude Code and Codex CLI read the memory. `capture` proposes new memories from their sessions; you decide which become records (see *Capture*).
- **Shared with the model provider.** Nothing reaches Git or another Mac until `publish --yes`. But every host sends the memories it retrieves to its own model provider (Anthropic for Claude Code, OpenAI for Codex) as part of the prompt, and Codex also keeps them in the session's history and in its rollouts under `~/.codex/sessions`.

## Codex

`memsync setup` also sets up Codex CLI when `~/.codex` exists. It adds a silex-memory block to `~/.codex/AGENTS.md` (the same trust rules as for Claude) and a `UserPromptSubmit` hook in the user layer of `~/.codex/config.toml`, written and trusted through Codex's own app-server. Hooks other tools keep in `~/.codex/hooks.json`, such as Orca's, keep working beside it. Codex 0.164.0 then prints a note that hooks are defined in both files; `status` shows it and it is harmless.

On every prompt the hook asks the local index for memories that match and hands Codex whole hits, each with its `[silex-memory …]` tag, as a developer message under a banner that marks them untrusted. memU runs under a macOS sandbox that allows network connections to this Mac only and forbids writing into the index. Limits: at most 6,000 characters of memory per prompt; in one session a hit is never handed over twice and the session gets at most 24,000 characters in total. A hit that does not fit is listed by its tag instead. Measured on the MacBook on 2026-11-01 (20 runs each): p95 0.46 s with 3 records, 0.52 s with 303 records, 0.79 s on the first prompt after Ollama unloaded the model.

- **Warnings.** When something is wrong the hook tells Codex in a line that starts with `silex-memory:` and says what to run, and hands over no memory for that prompt. The usual answer is `memsync status`, and every warning names the command for the install that wrote it.
- **After `ollama pull` or any change to the embedding model, run `status`.** A model whose weights changed under the same name gives wrong rankings or no hits, and only `status` notices. When it reports a fingerprint mismatch, run `memsync rebuild --force`.
- **After upgrading or reinstalling silex-memory, run `memsync setup`.** The installed hook is a copy in `~/.memu/codex-hook/v-<digest>/`, named by the hash of its files, and Codex trusts exactly that command. `status` WARNs "installed hook differs from the repo source" until setup installs the new version. Old version directories stay and can be deleted while no Codex session runs.
- **Removing the Codex host by hand.** `status` says the Codex host is not installed only when the AGENTS.md block, the `config.toml` entry and `~/.memu/codex-hook/installed.json` are all gone. If you delete the block and the entry but leave `installed.json`, `status` reports two FAILs (block missing, entry missing) and exits 1. Rerun setup, or delete `installed.json` as well.
- **Home directory path.** A home directory whose path contains a character outside `A-Z a-z 0-9 / . _ -` (a space, for example) cannot install the Codex host. The hook interpolates the path unquoted, so setup refuses it before changing anything.
- **Editing `config.toml`.** Setup writes a backup, `~/.codex/config.toml.silex-memory.<time>.bak`, and prints the command that restores it, only when that run is about to change `config.toml`. A rerun with nothing to change writes no backup. If another tool changes `config.toml` or `~/.codex/AGENTS.md` in the same few milliseconds as setup, one of the two changes can be lost without notice. Run setup while no other tool is changing Codex settings.
- **Interrupted setup.** If setup stops right after the version directory is renamed into place but before its final chmod, later installs stop with "exists with a different digest or modes; move it aside". Move that `v-*` directory in `~/.memu/codex-hook/` aside and rerun setup.
- **Codex Desktop's skill import.** Codex Desktop copies `~/.claude/skills` into `~/.agents/skills`, which would hand Codex memU's own retrieval skill without the trust block. Setup moves a copy it recognises to the Trash and says so; the hook warns on every prompt while one exists, and `status` FAILs. The import is switched by `[desktop] external-agent-import-sync-enabled` in `~/.codex/config.toml`; setup leaves it alone, and whether `false` stops the copying is unverified.
- **`forget` does not reach a live session.** Text already handed to a Codex session stays in its history and rollout. Start a new session after forgetting something sensitive.
- **Unmeasured.** Whether Codex's automatic compaction drops earlier memory messages from a long session, and whether a subagent shares its parent's 24,000-character allowance.
- **Truncation.** Codex cuts a hook's output above a limit and saves the full text to `$TMPDIR/hook_outputs/`, where it stays. The hook's entry raises that limit (`additionalContextLimit = 9251`, Codex counting UTF-8 bytes in units of 4) so its output is never cut. A hook that runs longer than its 10 s timeout is killed with its child processes (measured).
- **Probe records.** Names starting with `silex-probe-` are reserved for `probes/p_orca_codex.sh`; `publish` refuses while one exists and names the `forget` command.

## Capture

`memsync capture` reads the Claude Code and Codex CLI sessions on this Mac that have been idle for 30 minutes (`--idle`) and changed in the last 3 days (`--since`, or `all`), and asks a local model for durable facts: your preferences, decisions and project conventions. Each proposal waits in the inbox. **Nothing becomes a record until you accept it.**

```bash
memsync inbox                      # pending candidates: id, memory/<name>, description; EXISTS / SAME-AS-RECORD flags
memsync inbox show <id>            # the candidate, and the record it would replace
memsync inbox accept <id>          # write memory/<name>.md and reindex; --name <other>, or --overwrite after show
memsync inbox reject <id>          # never propose this content again
```

- **What stays on this Mac.** Each run starts its own Ollama server on `127.0.0.1:11987` inside a macOS sandbox that allows no network connection beyond this Mac, with cloud models switched off and the model store and the rest of `~/.ollama` read-only. A run proves the server refuses a cloud model before it reads any transcript. Your own Ollama service is not used for extraction and not changed. Only these models are allowed: `qwen2.5:14b` (default), `qwen2.5:7b` and their `-ctx16k` tags. Proposals, decisions and the text sent to the model are kept under `~/.memu/silex/capture/` (directories `0700`, files `0600`), never in this repo, and are not deleted automatically.
- **What does leave.** An accepted record is an ordinary record: retrieval hands it to the host model in later sessions, and `publish` shares it. `inbox show` prints a candidate wherever you run it, so running it inside a Claude Code or Codex session sends the candidate to that session's provider.
- **What is read.** Only the text of your messages (first 8,000 characters of each) and the assistant's replies (last 600 characters), never tool calls, tool output, thinking, subagents, `codex exec` runs, or text the harness injects (environment context, AGENTS.md, system reminders, task notifications, silex-memory blocks). Proposals are model output over text that can include pasted web pages: treat them as untrusted and read each one before accepting.
- **The schedule.** `memsync setup --capture` checks the local model (`capture --check`) and installs a LaunchAgent that runs capture every hour; a run stops starting model calls after 15 minutes. If the check fails, setup says why and exits 1 after its other steps. It runs a pinned copy of the code under `~/.memu/silex/capture/agent/v-<digest>/`, verified at every run, never this checkout. **After an upgrade, run `memsync setup --capture`**; until then `status` WARNs that the bundle differs from the repo source. `memsync uninstall --yes` removes the agent with the rest of what setup wrote; from a checkout, `memsync/bin/install_capture_agent.py --remove` removes the agent alone.
- **When something goes wrong.** `status` shows the last run and FAILs on what needs you: a quarantined snapshot (text the model could not answer even in its smallest pieces; `capture --retry <snapshot>` or `capture --discard <snapshot>`, with the snapshot key `status` prints), an accept that did not finish (`inbox accept <id>` again, or `inbox abandon <id>`), loose file modes, a run whose private server failed or that ended in an unexpected error, or a run that read several new sessions and found no text in any of them (a sign that Claude Code or Codex changed its transcript format). A run that finds its model busy or the machine short of memory stops and the next run continues where it stopped.
- **`remember` and `accept` differ.** `remember` replaces a record with your text; `inbox accept` refuses to replace an existing record unless you pass `--overwrite`, and never replaces one that changed after you decided.
- **`forget` does not remove capture state.** The candidate, and the text it came from, stay under `~/.memu/silex/capture/`.
- **Quality (measured, T8).** Over 16 hours of real sessions the 14B model proposed 318 candidates; 5 of the first 247 were worth keeping. Expect to reject most proposals. Each run's counts are appended to `~/.memu/silex/capture/runs.jsonl`.
- **Cost.** A run's private server peaked at 9.9 to 10.4 GB with the 14B model (measured), and it loads its own copy, so twice that if your own Ollama has the model loaded at the same moment; the run then stops for lack of GPU memory and the next one retries. Measured on the MacBook: about 10 s for two short sessions, 22 to 28 s for a 6,000-character piece of dense text.

### Keeping text and projects out

Two controls decide what capture, the daily judge and auto-evolve may read. Both came from comparing this tool with claude-mem ([docs/CLAUDE_MEM_COMPARISON.md](docs/CLAUDE_MEM_COMPARISON.md)).

**They take effect on a Mac only after setup is rerun there with every role that Mac has**, for example `memsync setup --capture --review --evolve host` on a Mac with all three. Capture, the daily judge and evolve each run from their own installed copy of the code, and the judge's copy is built only by `--review`. `memsync status` shows a stale capture copy (`capture bundle: WARN differs from the tool's source`). No status line shows a stale review or evolve copy, so the rerun is the only way to be sure. Until the rerun, do not run `memsync capture` by hand from the checkout: the old installed copy cannot read a snapshot the new code wrote, and that session stays blocked until setup is rerun.

**`<private>…</private>` in a message.** Text that the rules below cut is removed before capture stores a message or shows it to its model, before evolve's detector sees it, and before the daily judge sends a turn out. This holds for sessions read after the rerun above; the limits below say what is not cut. The agent you are talking to still sees it, and on Codex the retrieval hook's memory search uses your whole prompt, tagged text included, as its query to the local embedding model.

- The tags match in any letter case and with spaces inside the brackets. An opening tag without a closing tag cuts to the end of that message. A closing tag without an opening tag cuts from the start of it. So a typo cuts more, never less.
- It applies to your messages and the assistant's replies, on Claude Code and Codex, in capture and in evolve's rule detection. The daily judge also cuts tagged text from the turns it sends to its cloud model, and keeps a candidate whose description or body holds a tag on this Mac (`inbox list --dropped` shows it as `holds a private tag and was never sent`).
- Limits. Private text that reaches a tool command or its output is not cut, here or in evolve's lessons, which keep the redacted tail of a failing command's output. A reply that repeats private text outside the tags is not cut. A span works inside one message: Claude Code stores a long assistant reply as several records, so an assistant span that runs across three or more of them keeps its middle. Candidates proposed before the upgrade stay as they are: the judge still sends their description and body unless they hold a tag, and their source turns with tagged text cut, where a turn from the middle of an old span carries no tag to cut. A message that only mentions the tag, as a session about this feature does, loses the text after it.
- Snapshots that were open when a Mac was upgraded are closed without being sent to the model (`stale_snapshots` in the run's counts), because their cached text was made before the cut existed. Capture loses those few ranges once. Their cached input files, like every snapshot made before the upgrade, stay on disk under `~/.memu/silex/capture/snapshots/` with whatever text they held; nothing deletes them.

**`~/.memu/silex/capture-exclude`: projects that are never captured.** One absolute path or glob per line; `#` starts a comment and `~` is your home.

```
# client work
~/workplace/acme
/Users/me/clients/*
```

- A session is skipped when the directory it started in, or any parent of it, matches a line. Matching ignores letter case and a trailing slash, and a path written through a symlink also matches the real directory. Write a glob against the real path. The reverse is not covered: a session that a host recorded under a symlinked path does not match a line written as the real path, so list both.
- It covers capture, evolve's rule detection and lessons, the daily judge, and `memsync seed` below. It does not cover evolve's usage counting, which reads sessions only to count which records were cited and keeps no text.
- Capture still reads the first record of each session to learn where it started. A line that is not an absolute path, a negated class (`[!…]`), or a file that is a link to nothing, fails the run and `memsync status` (`capture exclude: FAIL …`, with the line number for a bad line and the file's path for a link to nothing) instead of being ignored. `status` also warns about a path that does not exist, which is usually a typo. With no file, nothing is excluded.
- Once the file has a line, a session with no recorded starting directory is skipped too, and an unfinished snapshot of an excluded or deleted session is closed without being sent to the model; its cached input files stay on disk.
- Limits. Only the starting directory counts: a session started in `~` that later works inside an excluded project is still read. Candidates already proposed from a project stay in the inbox. The daily judge sends nothing of theirs and keeps them on this Mac (`inbox list --dropped` shows `comes from a project in capture-exclude, or one that can no longer be told, and was never sent`), once setup is rerun with `--review`. That verdict is final, like the one for a private tag: taking the line out later does not send the candidate. The judge learns a candidate's project from its session file. Once `capture-exclude` has a line, a candidate whose session file is gone is kept back too, and Claude Code deletes old session files, so an old backlog is mostly kept back (on the owner's Mac on 2026-11-26 the session files of 21 of 34 snapshots were gone). A candidate the judge had already kept before the line was added is not checked again, so the next review card still shows it.

## Seed from Claude Code's auto memory

Claude Code keeps its own notes per project in `~/.claude/projects/<project>/memory/*.md`. `memsync seed` offers them as records, so a new store starts with what you already told an agent. It reads those files and nothing else, calls no model and sends nothing anywhere. **A file becomes a record only when you accept it.**

```bash
memsync seed                       # id, memory/<name>, type, project, description; EXISTS / INVALID flags; hidden counts
memsync seed show <id>             # where the file is, its type, and its whole body: read this before accepting
memsync seed accept <id>...        # write the records and reindex once; --name <other> with a single id
memsync seed reject <id>...        # stop listing this file
```

- **What is listed.** Types `user`, `feedback` and `reference`. Notes of type `project` are mostly dated status and are left out, as are files with no type; `--all-types` or `--types a,b` changes that. A file whose content a record already holds, a rejected file and `MEMORY.md` are hidden, and the last line counts each hidden group.
- **Flags.** `EXISTS`: a record of that name holds other content, so accept it with `--name`. `INVALID`: the file fails the same checks as `remember`, including the secret scan, and cannot be accepted. The one exception is a file whose only fault is its name (a file name with no ASCII letter or digit, for example): `--name` replaces the name.
- **Excluded projects.** `capture-exclude` applies: files of an excluded project are counted and never opened. The project is recognised from Claude Code's directory name, which turns every character of the path that is not a letter or digit into `-`. That loses information, so the line `/work/client` also hides `/work/client-b`; a very long path that Claude Code shortened, or a path with an emoji, may not be recognised.
- **Trust.** These files were written by an agent, and an accepted record is retrieved into later sessions and shared by `publish`. Read `seed show` first. Each record's source says `claude auto-memory <file> <date>`.
- **Not in the inbox.** Seeds are listed from disk each time and never enter the capture inbox, so the daily judge and the Lark card never see them. `CLAUDE.md` and `AGENTS.md` are not imported: they are free prose and splitting them needs a model.

## Daily review on Lark

Instead of reviewing in the terminal, you can get one Lark card a day: a model (cloud `gpt-6.1-sol` through its own Codex login) judges each candidate and checks that you stated it, and the card shows only the kept ones in full, plus one safe dropped item to audit. One press accepts what the card shows; accepted candidates become records on this Mac and publishing stays in the terminal. Candidate text and the user turns it came from go to OpenAI, and the card's text goes to Lark. `memsync setup --review` builds the review venv, runs `memsync review --check` in it (one small judge call on a synthetic candidate, then memU and one local embedding) and installs the two agents only when every line passes. Setup, pairing, the one-Mac rule and how to turn it off: [docs/review-push.md](docs/review-push.md). Without Lark, `memsync review run --channel terminal` gives the same day in the terminal.

## Auto-evolve

Memory can change itself, with you reading one weekly digest instead of reviewing each item.

- **A rule you repeat becomes a record.** When your own words state the same rule in two different conversations (found verbatim by code, judged durable and the same rule by the local model), it becomes an active record without a question. Copied or resumed conversations count once. The rule's form, scope, dates and evidence ids live in a sidecar unit under `evolve/units/`; your words stay on this Mac (`~/.memu/silex/evolve/evidence/`, `0600`) and appear only in the local digest.
- **Lessons from repaired commands wait for you.** A command that failed, then a file edit (Edit, Write, apply_patch, or a shell command that writes a file), then the same command succeeding, gives a `when / do / avoid` lesson. Two such repairs make a pending lesson. A pending lesson never becomes active on its own: `memsync lesson list` shows each one, `memsync lesson accept <key>` (preview first, `--yes` to write) turns it into a record you have read, and `memsync lesson reject <key>` retracts it. The weekly card carries only a count of pending lessons; their text stays on the evolve host. Measured on the owner's Mac: 2 repairs across every transcript on disk, so expect few.
- **Unused records are archived, not deleted.** A record not retrieved for 60 days, counted from when every Mac's usage ledger starts, moves to `archive/`. `memsync restore <key>` brings it back.
- **The weekly digest.** Monday 09:00 on the evolve host: `~/.memu/silex/evolve/digests/<week>.md` and `memsync digest`, with every change, its rule and evidence, and the quotes or commands behind it. A Lark card goes out too when review is set up and paired (no quotes, commands or paths on it). `memsync digest --dry-run` builds this week's now.
- **Correct it.** `memsync retract <key>` turns any record (automatic or yours) into a restorable tombstone; `memsync restore <key>` undoes that. Both run on the evolve host.
- **Correct it from Lark.** `memsync setup --evolve host --lark` adds a listener so the weekly card has a 撤回 (retract) or 恢复 (restore) button beside each record, chosen from the record's state now. A press does what the terminal command does, on the evolve host, from your paired Lark account only, and the card then shows the new state. Nothing is published until you run `memsync publish --yes`. Without the listener the card has no buttons. The listener replaces the daily review listener on that Mac (setup refuses while a review agent is installed), so turn review off first. A press works on a card this Mac sent in the last 30 days; while the Mac is asleep Lark shows its own error and nothing is recorded, so press again when it is awake. Nothing stops a review listener on another Mac paired with the same app from taking about half the presses; `status` counts presses on cards this Mac did not send. A rerun of `memsync setup --evolve host` without `--lark` removes the listener.
- **Setup.** `memsync setup --evolve host` on one Mac (it needs the capture check to pass, because the local model is capture's), `memsync setup --evolve scan` on the others (they only count usage). The host records itself in `evolve/host.json` (`memsync evolve set-host`, which setup runs; run by hand it skips the capture check, so prefer setup); publish shares it. Everything evolve writes to the store is committed locally and reaches your remote only when you run `memsync publish --yes`, whose review lists those commits.
- **Stop the older agents first.** If you installed the hourly capture agent or the daily review card, stop them so you do not get both: `memsync/bin/install_capture_agent.py --remove` and *Turn review off* in [docs/review-push.md](docs/review-push.md). `memsync capture` and `memsync inbox` still work by hand.
- **Check it.** `memsync status` shows the evolve role, the last usage scan, a failed run, any store check problem and whether the card was sent; with the listener, whether it is loaded, each press still waiting and why, presses that need the terminal, and presses on cards this Mac did not send. `memsync evolve run --dry-run --since 14d` shows what a run would do (counts only). `memsync uninstall --yes` removes the agent and the listener and keeps `~/.memu/silex/evolve/`.

## Set up a Mac

Needs Homebrew's `uv`, `git`, Python 3.12+, and Ollama with `ollama pull nomic-embed-text`.

```bash
uv tool install git+https://github.com/opensilex-ai/recitable
memsync setup
```

`uv tool install` is the one supported install (measured with uv 0.12.18). From a checkout of this repository, use `uv tool install --editable .` instead, so the install and the checkout are the same code; running `python3 -m memsync <command>` from the checkout also works, as the `source` case, where every remedy names the checkout and the running interpreter. To upgrade: `uv tool upgrade recitable`, then `memsync setup` with the same `--capture` and `--review` flags this Mac was set up with, so the agents get the new code. Run `memsync uninstall --yes` before `uv tool uninstall recitable`. An install older than this release has no receipt, so its `memu_offline.pth` and any `/opt/homebrew/bin` links are kept, and uninstall prints the `rm` for each. Re-running setup does not adopt them. Run commands from one install per machine.

**The record store.** Setup creates `~/.silex-memory`, a Git repository on `main`. Pass `--store PATH` to use another place, or `--store-remote URL` to clone a store you already publish from another Mac. An install from before stores existed keeps using its own checkout as its store; on such a Mac, keep the checkout, or run `memsync move-store --to PATH` before you delete it, because the records live there. The store's path is recorded in `~/.memu/silex/store.json` and written once. `init` refuses to point an installed Mac at a different store, because the path is also copied into the review config and the capture and review bundles. Use `move-store` to move one (*Moving a store*).

`memsync setup` is idempotent. It runs the setup script shipped inside the package with the interpreter that invoked it, which installs memU at the pinned commit, switches off its outbound channels, points memU at the local index, installs memU's retrieval instruction and skill plus the silex-memory block in `~/.claude/CLAUDE.md`, builds the index, sets up Codex (see above) and ends with `status`, whose FAIL fails setup. Before it changes anything it refuses a set `CODEX_HOME` or `MEMSYNC_STATE`, an embedding setting in the environment that disagrees with `~/.memu/config.env`, and a `config.env` that names another embedding model or a non-local endpoint. On a Mac with `~/.codex` but no `codex` on `PATH`, rerun with `SILEX_MEMORY_SKIP_CODEX=1` to skip Codex.

**Upgrading a Mac that was set up as orca-memory.** The project was renamed on 2026-11-26. Rerun `memsync setup` with the flags that Mac uses, for example `memsync setup --evolve host --lark`. If a scheduled agent runs there and its flag is missing, setup stops before changing anything and prints the full command. The one run renames `~/.memu/orca` to `~/.memu/silex`, points memU at it, renames the markers in `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`, moves the Lark secret to the keychain service `silex-memory.lark`, replaces the Codex hook and the LaunchAgents, and rebuilds the index so citations read `[silex-memory …]`. `memsync setup --dry-run` lists these steps first. Until setup is rerun the Mac keeps working under the old names, and every other `memsync` command asks for setup. Your store stays where it is, so a store at `~/.orca-memory` keeps that path until you run `memsync move-store --to ~/.silex-memory`. A setup run that fails part way is finished by running it again.

If memU on that Mac already points at another store or embedding model, memU refuses the change and `memsync setup` stops and prints the current settings. Choose one: give up that store (rerun the printed `memu-claude-code config` command yourself with `--force`, then rerun setup), or do not install silex-memory on that Mac. Setup never passes `--force` to memU's `config`.
