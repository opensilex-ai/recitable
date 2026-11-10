# Roadmap: orca-memory for everyone

Written 2026-11-08. Goal: anyone with a coding agent can install orca-memory, keep their memories private by default, and see it work in about ten minutes.

Evidence comes from the Evolver paper ([arXiv 2611.07595](https://arxiv.org/abs/2611.07595)), 13 of its references, Evolver's public code and the first-run docs of five other memory tools. Each claim below says whether it is measured by this project, reported by a paper, or a guess.

## What the reading changes

| Finding | Source | What it means here |
|---|---|---|
| Stored experience helps little once the agent has to find it. Claude Opus 4.6 on SkillsBench: 35.4% with no skills, 38.4% with retrieved general skills. Kimi and Qwen fell below their no-skill baseline (19.8% against 21.8%, 19.7% against 20.5%). | Reported, arXiv 2604.04323, Figure 2 | Precision beats recall. A retrieval that returns nothing must be a normal outcome. |
| Adaptation depends on the quality of its feedback. ACE on FiNER, online without labels: 67.3 against a base of 70.7. Online with labels: 76.7. Offline without labels stayed flat (71.1), and the Formula task still gained without labels (78.5 against 67.5). The authors conclude that without reliable feedback adaptive methods "may degrade". | Reported, arXiv 2510.04618, Table 2 and section 4.4 | Keep a human or a verified outcome in the loop. Do not automate acceptance. |
| Plan templates beat full history on FinanceBench (85.50% against 72.00%). Matching precision matters too: 85.50% with exact keyword matching, 77.00% with fuzzy matching above 0.6. | Reported, arXiv 2506.14852, section 4 and Table 6 | Store compact lessons, never raw sessions. |
| Harm comes from on-topic memories trusted past their scope, not irrelevant ones. Of 125 failures, 2 were applicability mismatches and 86 were task-implementation faults. Excessive verification was 67 of 182 regressions. | Reported, arXiv 2608.11888, Tables III and IV. A selected failure set, so no harm rate. | Separate what is required from what is an example. Avoid storing checklists. |
| Failure warnings gave the largest gain among the gene encodings tested (+4.6 points against +2.5 for strategy only). | Reported, arXiv 2604.15097, Table 7. Vendor paper, no error bars, effects under 3 points look like noise. | Worth one cheap trial as a negative record kind. Not worth building on. |
| Several fixed memory designs did not beat no memory on GAIA (no memory 69.09; Cheatsheet 68.48, ExpeL 66.06). | Reported, arXiv 2512.18746, Table 3 | Claim no benefit without a with-and-without comparison. |
| Capture keeps little: 5 of 247 candidates. A pushed hook could have added at most about 4.17 points over a skill the agent calls itself, and its measured mean difference was -0.042 (hook minus skill). | Measured, `logs/c1/report.md`, `TODO.md` | Inferred from those two separate measurements: delivery is not the bottleneck, and what gets captured is. |

**How far to trust Evolver itself.** Its headline (+4.38 points, 24.24% fewer tokens) comes from a set selected after looking at "observed outcome improvements and token usage", with genes taken first from the same task, and with extraction cost excluded (paper, section 4.1). The authors call it diagnostic. We read its public code at `main` 31b0691 and tag v2.0.50 of [EvoMap/evolver](https://github.com/EvoMap/evolver): the selection and scoring code is obfuscated (for example `src/gep/selector.js` on `main`), so the claims cannot be checked from the code. We take its structure, not its numbers. Its licence state is unclear (GPL-3.0 in `LICENSE` on `main`; no licence file at v2.0.50, whose README announces a move to source-available), so we copy no code.

**Where the opening may be.** A hypothesis from reading the READMEs of [memU](https://github.com/NevaMind-AI/memU), [mem0](https://github.com/mem0ai/mem0), [Letta Code](https://github.com/letta-ai/letta-code), [Basic Memory](https://github.com/basicmachines-co/basic-memory) and [Claude Code's memory](https://code.claude.com/docs/en/memory) on 2026-11-08: each with automatic capture needs a key, a cloud or one specific host, and Basic Memory needs no key and two commands but describes no automatic capture. A local tool that captures with no key and no cloud, and proves the loop works, would fill that gap. memU is also this project's retrieval backend, so it is a dependency as well as a comparison.

The 13 references read, one of them skimmed: 2604.15097, 2604.04323, 2608.11888, 2506.14852, 2409.07429, 2504.07952, 2607.16621, 2609.12655, 2512.10696, 2605.27366, 2512.18746, 2510.04618, 2507.19457 (skimmed).

## TODO, in order of return on effort

Effort is a guess. "Now" items are being built on branch `pivot-store`.

### A. Make it possible for a stranger to use it

- [x] **A1. Separate the tool from the data (implemented on branch `pivot-store`, proved by `probes/p_fresh_home.sh`).** Records live in the user's own store, a Git repo with an optional remote, created by setup (through `memsync init`). Before this, a clone carried the owner's records and `publish` pushed to the tool's own remote. Effort: medium. This blocks everything else.
- [x] **A2. A first run that works on a fresh home directory (implemented on branch `pivot-store`, proved by `probes/p_fresh_home.sh`).** Remove the owner-only guard from setup, fix setup skipping its final `status` when Codex is absent, stop assuming Apple Silicon's Homebrew path, and add a rerunnable fresh-home probe against real memU and Ollama. Effort: small.
- [ ] **A3. Install from a registry.** Add `pyproject.toml`, move `bin/` and `config/` into package data, and offer `uv tool install orca-memory` with a `memsync` command on `PATH`. Effort: medium.
- [ ] **A4. Prove the loop through a real host.** `memsync doctor` writes a canary, runs a real headless Claude Code or Codex session, checks the citation comes back, and removes the canary. Evolver's own README separates "installed" from "works". Effort: small after A3.
- [ ] **A5. Dry-run and uninstall.** `setup --dry-run` prints every file it will change and everything that can leave the machine. `uninstall` removes only our own entries. Effort: small.
- [ ] **A6. Linux.** Replace `sandbox-exec` and LaunchAgents with bubblewrap and systemd user timers behind one interface. Until then, say plainly that capture is macOS only. Effort: large.

### B. Public release (needs the owner's decisions)

- [x] **B0. A tested `move-store` migration (implemented on branch `move-store`).** A store is written once by `init` and its path is copied into the review config and the capture and review bundles, so moving one needs its own command: a journal blocks every ordinary writer, the agents stop, the store is copied (or, for a checkout that also holds the tool, rebuilt as records only), record bytes are verified, the pointer is rewritten as one commit point, then the review config, index and agents follow. Pending capture and review work is kept and replays against the new store. Each step is rerunnable, and it can be undone until the commit. Effort: medium. Required before B1.
- [x] **B1. Move the first user's records into a private store of their own** using B0, then remove `memory/` from the tool repo. Done 2026-11-09.
- [x] **B2. Choose a licence.** Decided 2026-11-09: Apache-2.0. Add the `LICENSE` file in B3, after checking the licence terms of memU, which GitHub does not identify.
- [x] **B3. Publish from a fresh history.** Done 2026-11-09: this repository starts from a clean tree, without the private history or the run logs.
- [ ] **B4. Rewrite the README for a newcomer.** Quick start first. Remove references to the private run logs (plan names in docstrings, `logs/` default output paths) and to specific machines.
- [x] **B5. Decide the name.** Decided 2026-11-09: **Recitable**, public repository `opensilex-ai/recitable`. "orca-memory" tied the tool to the Orca app. The name was free on PyPI, npm, Homebrew and GitHub on that date; no trademark search was done.

### C. Make the memories worth having

- [ ] **C1. Seed from what already exists.** Import `CLAUDE.md`, `AGENTS.md` and Claude's auto memory into the inbox, offline, so a new user has value before capture runs. Effort: small.
- [ ] **C2. Test a recurrence gate offline.** Hold a candidate until it recurs in two distinct sessions or comes from an explicit user correction. Replay on the 247 reviewed candidates. The effect is a guess until this runs. Effort: small, and it needs no new product code to measure.
- [ ] **C3. Capture from outcomes.** Read tool results and exit codes, and propose lessons only from episodes with a verified result, as `when / do / avoid` under 250 tokens. Capture excludes tool output today, which is the only data saying whether something worked. Needs a privacy review and a measured comparison against the frozen C2 corpus. Effort: medium.
- [ ] **C4. Retrieve less.** Scope to the current project first, return one record by default, and make "no relevant memory" an explicit answer. Effort: small, measure with a harness like C1's.
- [ ] **C5. Mark what is illustrative.** Injected text says that task-specified paths and values override a memory's examples. Effort: small.

### D. Keep memories healthy

- [ ] **D1. Usage ledger.** An append-only local sidecar counts retrievals per record. Citation tags in past transcripts can backfill part of it. Effort: small.
- [ ] **D2. Reversible retirement.** Flag a record retrieved at least 5 times with low helpfulness for human review, then archive it. Never delete automatically. The threshold follows ReMe (arXiv 2512.10696), whose evidence for deletion is thin (+0.17 Avg@4). Effort: small after D1.
- [ ] **D3. Review and provenance as sidecars.** Keep record bodies immutable, append decisions to a log, and let a human decision beat an automatic one regardless of order. Filter before the top-N bound so a draft cannot crowd out an approved record. This idea comes from reading Evolver's review ledger. Effort: medium, and it matters most for teams.

### E. Reach and proof

- [ ] **E1. MCP server.** One retrieval interface for Cursor, Claude Desktop and others. Effort: medium.
- [ ] **E2. Host capability matrix.** For each host, state what capture and retrieval do, with an honest `unsupported`. Effort: small.
- [ ] **E3. Paired audit.** `memsync audit` replays real tasks with and without each memory, against an empty-memory control with a good prompt, and reports help, harm and token cost per record. No paper we read reports both help and harm on the same real workload. Effort: large.
- [ ] **E4. Team packs.** Imported records stay untrusted until promoted, with their provenance kept. Effort: medium, after D3.

## Not doing

Each of these needs volume or a task-success signal this project lacks, or conflicts with its privacy promise:

- Gene evolution and automatic prompt or architecture search (GEPA, MemEvolve).
- Multi-level memory hierarchies and workflow clustering (MSCE, LifeMem).
- Automatic deletion or automatic acceptance.
- A hosted experience network like EvoMap, and network-pushed feature flags.
- Serving unreviewed drafts on trial (Evolver's trial pool), until D1 exists and there is a holdout.
