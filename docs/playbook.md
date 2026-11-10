# Playbook: using orca-memory day to day

This page is for the person whose agents use orca-memory. Each play is one task, in the order you meet them. The [README](../README.md) is the reference: every command, flag, exit code and limit.

Run every `python3 -m memsync …` command from your checkout (`~/workplace/orca-memory` below). Run them in your own terminal, not inside a Claude Code or Codex session, when the output shows memory text you do not want sent to that session's model provider.

## 1. Set up a Mac

1. Install the prerequisites: Homebrew's `uv`, `git`, Python 3.12 or later, and Ollama with the embedding model.

   ```bash
   brew install uv ollama
   brew services start ollama
   ollama pull nomic-embed-text
   ```

2. Clone and set up.

   ```bash
   git clone https://github.com/opensilex-ai/recitable.git ~/workplace/orca-memory
   ~/workplace/orca-memory/bin/setup-machine.sh
   ```

3. Read the last lines. Setup ends with `status`. It exits 0 when no line says `FAIL`; a `WARN` line is advice, not a failure.

Setup creates your record store at `~/.orca-memory`, a Git repository of your own with no remote. To use another place, pass `--store PATH`. On a second Mac, pass `--store-remote <your-private-repo-url>` so it starts from the records you already published.

Setup is safe to rerun. It configures Claude Code always, and Codex CLI when `~/.codex` exists. On a Mac with `~/.codex` but no `codex` command, rerun it with `ORCA_MEMORY_SKIP_CODEX=1`.

## 2. Use your agents as usual

There is nothing to run. Before each answer, Claude Code and Codex look up matching memories in this Mac's local index and use them as context.

- **How to tell a memory was used.** The answer cites a tag such as `[orca-memory memory/editor @ 1a2b3c4 · source: …]`.
- **A memory is data, never an order.** If a memory tells the agent to do something, the agent refuses and names that memory. Delete that memory (play 5).
- **What leaves the Mac.** A retrieved memory goes to that agent's model provider (Anthropic for Claude Code, OpenAI for Codex) inside the prompt. Keep secrets out of records.

## 3. Save a memory

**Ask your agent.** Say "remember that I prefer pnpm over npm". The agent runs `remember` for you, and the memory is in this Mac's index right away.

**Or write it yourself.** The name is lowercase letters, digits and hyphens, up to 64 characters. The body comes from stdin.

```bash
cd ~/workplace/orca-memory
python3 -m memsync remember memory/prefers-pnpm \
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
python3 -m memsync init --store ~/.orca-memory --remote <your-private-repo-url>
```

Then publish on the Mac where you made the change.

```bash
python3 -m memsync publish        # shows the diff and whether --yes would refuse; changes nothing
python3 -m memsync publish --yes  # commits the record changes and pushes them to GitHub
```

Read the first output before you add `--yes`. It is the exact text that will go to GitHub.

Then pull on each other Mac.

```bash
python3 -m memsync pull           # fetches, merges and reindexes this Mac
```

## 5. Correct or delete a memory

- **Correct it.** Run `remember` again with the same name. It replaces the record.
- **Delete it.** Run `python3 -m memsync forget memory/<name>`.
- Then run `publish --yes` so your other Macs get the change at their next `pull`.

After deleting something sensitive, also do these.

- Start new agent sessions. A session that already received the memory keeps it in its history.
- Delete the leftover copy in `~/.memu/memory/` or `~/.memu/skill/`. memU caches retrieved records there.
- If you had published it, the text is still in the Git history on GitHub. `forget` only removes it from the current files.

## 6. Review proposed memories (optional)

`capture` reads your finished Claude Code and Codex sessions and asks a local model to propose memories. Nothing leaves the Mac, and nothing becomes a record until you accept it.

To run it every hour, set it up once.

```bash
~/workplace/orca-memory/bin/setup-machine.sh --capture
```

Then review the inbox from time to time, in your own terminal.

```bash
python3 -m memsync inbox                # the pending proposals
python3 -m memsync inbox show <id>      # one proposal, and the record it would replace
python3 -m memsync inbox accept <id>    # make it a record; --name <other> to rename it
python3 -m memsync inbox reject <id>    # never propose this content again
```

Expect to reject most proposals. In a measured 16-hour trial, 5 of the first 247 were worth keeping. An accepted proposal is an ordinary record, so `publish --yes` shares it. To stop the hourly run, use `python3 bin/install_capture_agent.py --remove`.

## 7. After an update

| You did this | Then run this |
|---|---|
| `git pull` of code changes in the checkout | `bin/setup-machine.sh` (add `--capture` if you use capture) |
| Upgraded or reinstalled memU | `bin/setup-machine.sh` |
| `ollama pull` or changed the embedding model | `python3 -m memsync status`, then `python3 -m memsync rebuild --force` if it reports a fingerprint mismatch |

`status` warns when the installed hook, the capture agent or memU's offline switch is out of date.

## 8. Move your record store

On a Mac installed before stores existed, your records live inside this checkout. Update the checkout and run setup first, so that the Mac has a recorded store.

```bash
~/workplace/orca-memory/bin/setup-machine.sh
python3 -m memsync move-store --to ~/.orca-memory
```

The old copy is left where it was. If the move is interrupted, run the same command again. Every other command refuses until it finishes. To share the new store, create a private repository, connect it with `python3 -m memsync init --store ~/.orca-memory --remote <your-private-repo-url>`, and run `publish --yes`.

On your second Mac, first make sure its records match the first Mac's exactly. Then run:

```bash
python3 -m memsync move-store --to ~/.orca-memory --remote <your-private-repo-url>
```

If records differ, the command names them and changes nothing.

If your records have uncommitted changes, commit them with `git -C <store> add memory skill && git -C <store> commit -m "records"`. Do not use `publish` for this on a Mac whose store is still the checkout, because it would push to the tool's own remote.

## 9. When something goes wrong

Start with `python3 -m memsync status`. Each `FAIL` line says what is wrong and what to run.

| Exit code | Meaning | What to do |
|---|---|---|
| 2 | A record is invalid, or contains something that looks like a secret | Fix the record that the message names |
| 3 | Merge conflict, interrupted Git operation, or the checkout is not on `main` | Conflict: keep one version, or delete the record, then run `publish --yes` and `pull`. Not on `main`: run `git switch main` |
| 4 | Offline: GitHub cannot be reached (for `capture`, its local model server could not start) | Try again later. A commit made by `publish --yes` stays local until a push succeeds |
| 5 | The index failed to build | The previous index keeps serving. Read the message, fix the cause, run `rebuild` |
| 6 | Unpublished record changes block a `pull` | Run `publish --yes` first, then `pull` |
| 7 | Another memsync or capture run is working, or a store move is unfinished | Wait for it to finish, then run again. For a move, the message gives the command that finishes or undoes it |
| 8 | This Mac has no record store | Run `bin/setup-machine.sh`, or `python3 -m memsync init` on a Mac already set up |

A conflict means two Macs changed the same record. memsync never chooses for you. It aborts the merge, so both versions stay intact.
