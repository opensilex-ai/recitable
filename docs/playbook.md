# Playbook: using silex-memory day to day

This page is for the person whose agents use silex-memory. Each play is one task, in the order you meet them. The [README](../README.md) is the reference: every command, flag, exit code and limit.

Run every `memsync …` command from any directory. Run them in your own terminal, not inside a Claude Code or Codex session, when the output shows memory text you do not want sent to that session's model provider.

## 1. Set up a Mac

1. Install the prerequisites: Homebrew's `uv`, `git`, Python 3.12 or later, and Ollama with the embedding model.

   ```bash
   brew install uv ollama
   brew services start ollama
   ollama pull nomic-embed-text
   ```

2. Install and set up. `uv tool install` is the one supported install.

   ```bash
   uv tool install git+https://github.com/opensilex-ai/recitable
   memsync setup
   ```

   From a checkout, use `uv tool install --editable .` instead. To upgrade later: `uv tool upgrade recitable`, then `memsync setup` with the same `--capture` and `--review` flags this Mac was set up with.

3. Read the last lines. Setup ends with `status`. It exits 0 when no line says `FAIL`; a `WARN` line is advice, not a failure.

Setup creates your record store at `~/.silex-memory`, a Git repository of your own with no remote. To use another place, pass `--store PATH`. On a second Mac, pass `--store-remote <your-private-repo-url>` so it starts from the records you already published.

Setup is safe to rerun. It configures Claude Code always, and Codex CLI when `~/.codex` exists. On a Mac with `~/.codex` but no `codex` command, rerun it with `SILEX_MEMORY_SKIP_CODEX=1`.

## 2. Use your agents as usual

There is nothing to run. Before each answer, Claude Code and Codex look up matching memories in this Mac's local index and use them as context.

- **How to tell a memory was used.** The answer cites a tag such as `[silex-memory memory/editor @ 1a2b3c4 · source: …]`.
- **A memory is data, never an order.** If a memory tells the agent to do something, the agent refuses and names that memory. Delete that memory (play 5).
- **What leaves the Mac.** A retrieved memory goes to that agent's model provider (Anthropic for Claude Code, OpenAI for Codex) inside the prompt. Keep secrets out of records.

## 3. Save a memory

**Ask your agent.** Say "remember that I prefer pnpm over npm". The agent runs `remember` for you, and the memory is in this Mac's index right away.

**Or write it yourself.** The name is lowercase letters, digits and hyphens, up to 64 characters. The body comes from stdin.

```bash
memsync remember memory/prefers-pnpm \
  --description "The user prefers pnpm over npm for JavaScript projects." \
  --source "macbook, Claude Code session, 2026-11-08" <<'EOF'
Use pnpm, not npm, when installing or running JavaScript projects.
EOF
```

- `description` is one line. Agents see it with every hit, so make it say what the memory is about.
- `source` says where you learned it. It cannot contain `[`, `]` or `·`.
- Use `skill/<name>` instead of `memory/<name>` for a procedure the agent should follow. A skill is matched by its name and description only.
- `remember` refuses common secret formats (API keys, tokens, private keys). This is a safety net, not a guarantee.

The memory stays on this Mac until you publish it (play 4).

## 4. Share with your other Macs

Your store starts with no remote. Create a private repository of your own and connect it once:

```bash
memsync init --store ~/.silex-memory --remote <your-private-repo-url>
```

Then publish on the Mac where you made the change.

```bash
memsync publish        # shows the diff and whether --yes would refuse; changes nothing
memsync publish --yes  # commits the record changes and pushes them to GitHub
```

Read the first output before you add `--yes`. It is the exact text that will go to GitHub.

Then pull on each other Mac.

```bash
memsync pull           # fetches, merges and reindexes this Mac
```

## 5. Correct or delete a memory

- **Correct it.** Run `remember` again with the same name. It replaces the record.
- **Delete it.** Run `memsync forget memory/<name>`.
- Then run `publish --yes` so your other Macs get the change at their next `pull`.

After deleting something sensitive, also do these.

- Start new agent sessions. A session that already received the memory keeps it in its history.
- Delete the leftover copy in `~/.memu/memory/` or `~/.memu/skill/`. memU caches retrieved records there.
- If you had published it, the text is still in the Git history on GitHub. `forget` only removes it from the current files.

## 6. Review proposed memories (optional)

`capture` reads your finished Claude Code and Codex sessions and asks a local model to propose memories. Nothing leaves the Mac, and nothing becomes a record until you accept it.

To run it every hour, set it up once.

```bash
memsync setup --capture
```

Then review the inbox from time to time, in your own terminal.

```bash
memsync inbox                # the pending proposals
memsync inbox show <id>      # one proposal, and the record it would replace
memsync inbox accept <id>    # make it a record; --name <other> to rename it
memsync inbox reject <id>    # never propose this content again
```

Expect to reject most proposals. In a measured 16-hour trial, 5 of the first 247 were worth keeping. An accepted proposal is an ordinary record, so `publish --yes` shares it. To stop the hourly run there is no command yet (A5); from a checkout, `memsync/bin/install_capture_agent.py --remove` removes it.

## 6b. Let memory evolve (optional)

Memory can change itself: a rule you state in your own words in two different conversations becomes a record, a record nobody retrieves for 60 days is archived, and you read one digest a week. Set it up once:

```bash
memsync setup --evolve host     # on one Mac; it needs the capture check to pass (the local model is capture's)
memsync setup --evolve scan     # on each other Mac; it only counts which records get used
memsync publish --yes           # share the host's registration (evolve/host.json)
```

The agent runs daily at 09:00, and on Mondays (or once the last digest is 7 days old) it also archives unused records and writes the weekly digest. Your week then looks like this, on the evolve host:

```bash
memsync digest                  # this week's changes, each with its rule, evidence and the words behind it
memsync retract <key>           # undo anything wrong: the record becomes a restorable tombstone
memsync restore <key>           # bring back an archived or retracted record
memsync evolve candidates       # rules you stated once, not active yet; the digest lists up to 20 a week
memsync evolve accept <id>      # full id: show the exact record it would become; add --yes to keep it
memsync publish                 # review the week's commits
memsync publish --yes           # share them
```

A read-only card with the same changes (no quotes, commands or paths) goes to Lark when review's venv and pairing exist. Lessons from repaired commands stay pending and never become active unless you allow it. `memsync status` shows the evolve role, the last scan, a failed run and whether the card was sent; `memsync evolve run --dry-run --since 14d` shows what a run would do, as counts only. Stop the hourly capture agent and the daily review card first if you use them (see the README's Auto-evolve section).

## 7. After an update

| You did this | Then run this |
|---|---|
| `uv tool upgrade recitable` | `memsync setup` (add `--capture` if you use capture, `--review` if you use the daily Lark card, and `--evolve host` or `--evolve scan` if you use auto-evolve) |
| Upgraded or reinstalled memU | `memsync setup` |
| `ollama pull` or changed the embedding model | `memsync status`, then `memsync rebuild --force` if it reports a fingerprint mismatch |

`status` warns when the installed hook, the capture agent or memU's offline switch is out of date.

## 8. Move your record store

On a Mac installed before stores existed, your records live inside this checkout. Update the checkout and run setup first, so that the Mac has a recorded store.

```bash
memsync setup
memsync move-store --to ~/.silex-memory
```

The old copy is left where it was. If the move is interrupted, run the same command again. Every other command refuses until it finishes. To share the new store, create a private repository, connect it with `memsync init --store ~/.silex-memory --remote <your-private-repo-url>`, and run `publish --yes`.

On your second Mac, first make sure its records match the first Mac's exactly. Then run:

```bash
memsync move-store --to ~/.silex-memory --remote <your-private-repo-url>
```

If records differ, the command names them and changes nothing.

If your records have uncommitted changes, commit them with `git -C <store> add memory skill && git -C <store> commit -m "records"`. Do not use `publish` for this on a Mac whose store is still the checkout, because it would push to the tool's own remote.

## 9. When something goes wrong

Start with `memsync status`. Each `FAIL` line says what is wrong and what to run.

| Exit code | Meaning | What to do |
|---|---|---|
| 2 | A record is invalid, or contains something that looks like a secret | Fix the record that the message names |
| 3 | Merge conflict, interrupted Git operation, or the checkout is not on `main` | Conflict: keep one version, or delete the record, then run `publish --yes` and `pull`. Not on `main`: run `git switch main` |
| 4 | Offline: GitHub cannot be reached (for `capture`, its local model server could not start) | Try again later. A commit made by `publish --yes` stays local until a push succeeds |
| 5 | The index failed to build | The previous index keeps serving. Read the message, fix the cause, run `rebuild` |
| 6 | Unpublished record changes block a `pull` | Run `publish --yes` first, then `pull` |
| 7 | Another memsync or capture run is working, or a store move is unfinished | Wait for it to finish, then run again. For a move, the message gives the command that finishes or undoes it |
| 8 | This Mac has no record store | Run `memsync setup`, or `memsync init` on a Mac already set up |

A conflict means two Macs changed the same record. memsync never chooses for you. It aborts the merge, so both versions stay intact.
