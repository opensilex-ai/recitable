---
name: verify
description: Drive silex-memory's memsync CLI, memU retrieval and the Codex UserPromptSubmit hook the way a user does, in throwaway homes with a sandbox around each command, and keep a check report plus every command's stdout, stderr and exit code as proof. Use before declaring any change to memsync/ done, to reproduce a reported CLI, retrieval, sync or hook behaviour, or when asked to verify, prove or smoke-test silex-memory.
---

# Verify silex-memory

The product is `memsync`, a Python CLI run from this checkout as `python3 -m memsync`. A user writes records into their own Git store with `remember`, and each Mac keeps a local memU index that agents query. Claude Code queries it with `memu-claude-code retrieve "<query>"` (the `memu-retrieve` skill). Codex queries it through a `UserPromptSubmit` hook that reads an event as JSON on stdin and prints JSON. Those are the surfaces this skill drives. Everything goes through one helper, `skills/verify/scripts/verify.py`. `.claude/skills/verify` and `.agents/skills/verify` are symlinks to `skills/verify`.

The feature map in [`features/`](features/README.md) says what each feature is and which journey proves it. Read its README before driving. A sub-feature the map marks "not covered by a journey" is unproven by this skill.

The unit tests (`uv run --with pytest --no-project python -m pytest tests -q`) use a fake memU and a fake embedding endpoint. They do not replace this skill, which runs the real memU and the real local embedding model. Run both.

## Launch

```bash
python3 skills/verify/scripts/verify.py run core-loop
python3 skills/verify/scripts/verify.py run codex-hook
python3 skills/verify/scripts/verify.py run sync
```

There is no server to start. Each run is its own instance. The helper makes a fresh work dir `$TMPDIR/silex-verify-*`, and each journey makes empty homes in it with `d.home(name)`. A home holds only `~/.memu/config.env`, with the keys `memsync/config/config.env.template` documents for a local Ollama. The journey then creates the record store with `memsync init`. Setup is never run. Runs in two worktrees, or two runs side by side, do not share state.

Requirements are macOS (`/usr/bin/sandbox-exec`), Python 3.12 or later as `python3`, `git`, `uv`, memU installed as the uv tool `memu-cli` at the commit memsync pins, and Ollama with `nomic-embed-text` at `localhost:11434`. Set `VERIFY_MEMU_VENV` to use a memU venv other than `$(uv tool dir)/memu-cli`. Without Ollama, add `--embed fake` (see Evidence for what that leaves unverified).

The helper drives the checkout that contains it. To verify another worktree, run that worktree's copy.

## Doctor

```bash
python3 skills/verify/scripts/verify.py doctor
```

It prints one line per check and ends with `doctor: OK` or `doctor: FAIL <names>`. It checks Python, git, sandbox-exec, the checkout's branch and commit, the memU venv and its `memu`, `memu-claude-code`, `memu-codex` and `python`, that memU's commit equals the one memsync pins, that memU's `memu_offline.pth` is installed, whether Ollama answers with `nomic-embed-text`, the real-home fingerprint, and leftover `silex-verify-*` work dirs. Exit 0 means the machine is worth driving. Ollama being down is not a failure; the line says to use `--embed fake`. It writes nothing. Run it first whenever a journey fails in a way the journey does not explain.

## Drive

A journey is a Python file in `skills/verify/journeys/` with a `run(d)` function. Start from the closest existing journey.

```python
def run(d):
    a = d.home("a")
    d.memsync(a, "init", "--store", str(a.store))
    r = d.memsync(a, "remember", "memory/zeppelin-hangar", "--description", "Zeppelin hangar code word",
                  "--source", "verify", stdin="The zeppelin hangar code word is marmalade-lantern.\n")
    d.check("remember exits 0", r.exit == 0, r.err)
    hits = d.retrieve(a, "what is the zeppelin hangar code word")
    d.check("retrieval cites the record", any("[silex-memory memory/zeppelin-hangar @ " in h["description"] for h in hits), hits)
```

| Call | What it does |
|---|---|
| `d.home(name)` | An empty home under the work dir. `.path`, `.store` (`<home>/.silex-memory`), `.state` (`<home>/.memu/silex`), `.env`. |
| `d.memsync(home, *args, stdin="")` | Runs `python3 -m memsync <args>` from this checkout in that home. Returns `.exit`, `.out`, `.err`. |
| `d.retrieve(home, query)` | Runs `memu-claude-code retrieve <query>`, what Claude Code runs, and returns the parsed hits. |
| `d.install_codex_hook(home)` | Builds `~/.memu/codex-hook/v-<digest>/` with the installer's own `build_version_dir` and returns the command Codex runs. It does not write `config.toml`. |
| `d.hook(home, command, event)` | Runs that command with `event` as JSON on stdin, as Codex does. |
| `d.bare_remote(home, name)` | A bare Git repository in the work dir to use as `origin`. |
| `d.git(home, repo, *args)`, `d.sh(home, argv, label, stdin)` | Any other command in that home. |
| `d.check(label, ok, detail)` | Records one assertion and prints `ok` or `FAIL`. |

Every command runs with `HOME` set to the journey's home, `PATH=/opt/homebrew/bin:/usr/bin:/bin`, a private `GIT_CONFIG_GLOBAL`, `MEMSYNC_MEMU` pointing at the memU venv, and nothing else from your environment. Every command except the hook runs under a `sandbox-exec` profile that denies writes under the real home and `/opt/homebrew` (except the work dir), denies reads of the real `~/.memu`, `~/.claude`, `~/.codex`, `~/.ssh`, `~/.config`, the Keychains and the real record store, and allows network to loopback only. The hook runs outside the profile. It sandboxes its own memU child, and macOS refuses to apply a sandbox inside a restrictive one.

Prefer these stable handles over free text. They are the exit codes from README.md (0 ok, 2 invalid record, 3 conflict, 4 offline, 5 index failed, 6 dirty, 7 locked, 8 no store), stdout lines such as `wrote memory/<name>.md`, `deleted memory/<name>.md`, `index up to date`, `index rebuilt:`, `records:     N in repo, N in index`, `index:       matches the repo`, and the citation tag `[silex-memory <track>/<name> @ <rev> · source: <source>]`.

`--keep` keeps the work dir and records its path in the report. Remove a kept dir yourself (see Cleanup).

## Evidence

Each run writes to `.verify/<UTC date-time>-<journey>/` in the checkout, which git ignores:

- `report.json` holds the journey, the checkout's commit, branch and dirty flag, the embedding mode, the memU venv, every step (argv, stdin, exit code, seconds, whether it was sandboxed, and its output files), every check with its detail, any exception, the real-home fingerprint result and the verdict.
- `NN-<home>-<label>.out` and `.err` hold each command's stdout and stderr in order.

The run passes only when every check is `ok`, at least one check ran, the journey raised nothing, the work dir was removed (or kept on purpose with `--keep`), and the real-home fingerprint is unchanged. The helper prints `PASSED n/n checks; evidence: <dir>` or `FAILED`. Exit 0 means passed.

The fingerprint covers, under the real home, `~/.memu/config.env`, `~/.codex/config.toml`, `AGENTS.md` and `hooks.json`, `~/.claude/CLAUDE.md` and `settings.json`, `~/.gitconfig`, the `~/.memu/silex/current` link, every entry of `~/.memu/silex`, `~/.memu/codex-hook` (except `sessions` and `tmp`, which real Codex sessions write), `~/.claude/skills`, `~/.agents/skills`, `~/.config` and `~/Library/LaunchAgents`, every entry of the memU venv, and the real store's HEAD and `git status`. Tree entries compare by path, mode, size and mtime. Anything else on this Mac that writes one of these during a run fails the run, such as the evolve agent (daily at 09:00), another agent installing a skill into `~/.claude/skills`, or an upgrade of memU. `report.json` names each changed key under `real_home.changed`, with up to 20 `-` (gone or changed) and `+` (new or changed) entries. Decide from those entries whether the run caused the change before you rerun.

A change the fingerprint reports is not always this run's doing. Other agent sessions on the machine write `~/.claude/skills`, `~/.agents/skills` and `~/.config` while a journey runs, for example a session start that syncs skills. `report.json` lists the changed entries under `real_home.changed`. Read them, and rerun once before treating the run as a leak. A change that names `~/.memu/silex`, `~/.memu/config.env`, the Codex files or the store is never noise.

Proof standards for silex-memory:

- Drive the user's path. Change state through `memsync` commands, `memu-claude-code retrieve` and the hook. Editing a record file by hand is a user path the README names; writing into the index or the state dir is not.
- Capture the action and the resulting state. Check the command's output and exit code, then a second view, such as the file in the store, a retrieval, or the bare remote's tree.
- Take each expected value from README.md, the hook's docstring or the requirement, and say which in the journey's header comment. Do not copy it from a first run.
- Check side effects. A record change shows in the store, in `status`, and in retrieval. A publish shows in the bare remote.
- A new journey must be able to fail. Break the behaviour it covers in `memsync/`, run it, read the failing check, then `git checkout -- <file>`. Quote that failing line in your report.
- `--embed fake` swaps Ollama for the repo's loopback stand-in, `tests/fake_embed.py`. Its vectors are hashes of the text, so a run with it proves wiring, exit codes, tags and sync, but not that the real model ranks the right record first. Say so when you report a fake run.

Quote the final `PASSED n/n checks` line and the evidence path when you report.

## Cleanup

The helper deletes its work dir when the journey ends, fails, raises, or the helper gets Ctrl-C or SIGTERM. It opens the read-only Codex hook version directory first. If the work dir cannot be removed, the run fails and says why. `kill -9` on the helper skips cleanup and leaves `$TMPDIR/silex-verify-*`. `doctor` lists those dirs.

A dir left by `--keep` or `kill -9` is removed with the helper's own function, because a plain `rm -rf` cannot delete the read-only hook directory:

```bash
python3 -c 'import sys,pathlib; sys.path.insert(0,"skills/verify/scripts"); import verify; verify.remove_work(pathlib.Path(sys.argv[1]))' "$TMPDIR/silex-verify-XXXXXXXX"
```

Remove only dirs you can tie to your own run. Another agent's run may be in progress. The helper starts no background process except, with `--embed fake`, an in-process thread that ends with it. Never kill a process by name.

Cleanup never touches `.verify/`. Delete old evidence directories yourself when they are no longer needed.

## Helpers

- `skills/verify/scripts/verify.py` is the only helper. `doctor`, `run <journey> [--embed fake] [--keep]` and `list` are shown above. `run` also accepts a path to a journey file outside `journeys/`, for a throwaway check.
- `probes/p_fresh_home.sh --workdir <new empty dir>` drives `setup` from a clean tool copy in throwaway homes against real memU and Ollama. Use it for setup changes; no journey here runs setup.
- `probes/p_orca_claude.sh` and `probes/p_orca_codex.sh` ask a real Orca-launched agent. They use the real home and a model provider, so they are not part of this skill.

## Keeping this current

Run `/maintain-verification-skill` after commands, output lines, exit codes or the hook contract change. The map is only useful while its journeys pass on `main`.
