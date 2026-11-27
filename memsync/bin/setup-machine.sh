#!/bin/bash
# Set this Mac up to use silex-memory. Idempotent: a second run changes nothing and writes no config.toml backup.
# Run it as `memsync setup`, which passes its own interpreter in MEMSYNC_PYTHON; every Python step below uses that one.
set -euo pipefail

if [ -z "${MEMSYNC_PYTHON:-}" ]; then
  printf 'setup: run: memsync setup (from a checkout: <python> -m memsync setup)\n' >&2
  exit 2
fi
PY=$MEMSYNC_PYTHON
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
MEMU_DB_PATH="$HOME/.memu/silex/current/memu.sqlite3"

say() { printf 'setup: %s\n' "$*"; }
die() { printf 'setup: %s\n' "$*" >&2; exit 1; }

# Arguments are parsed before the first mutation. Without --capture and --review nothing below touches those agents
# (plans: capture Automation, review-push Checks).
CAPTURE=0
CAPTURE_FAILED=0
REVIEW=0
REVIEW_FAILED=0
EVOLVE=""
LARK=""
EVOLVE_FAILED=0
STORE=""
STORE_REMOTE=""
USAGE="usage: $0 [--capture] [--review] [--evolve host|scan] [--lark] [--store PATH] [--store-remote URL]"
while [ $# -gt 0 ]; do
  case "$1" in
    --capture) CAPTURE=1 ;;
    --review) REVIEW=1 ;;
    --lark) LARK=1 ;;
    --evolve) [ $# -ge 2 ] && { [ "$2" = host ] || [ "$2" = scan ]; } || die "$USAGE"; EVOLVE=$2; shift ;;
    --store) [ $# -ge 2 ] || die "$USAGE"; STORE=$2; shift ;;
    --store-remote) [ $# -ge 2 ] || die "$USAGE"; STORE_REMOTE=$2; shift ;;
    *) die "$USAGE" ;;
  esac
  shift
done

# The capture step. With --capture it asks capture itself whether this Mac can run it (a private model server, the cloud
# proof and the model gate), and installs the pinned bundle and LaunchAgent only when that check passes. A capture run
# already in progress (exit 7 or FAIL port) is not a failure: say so and install nothing, because the next run installs.
# Anything else, FAIL server-stop included, is reported with its output and the agent is left alone.
capture_step() {
  [ "${CAPTURE:-0}" = 1 ] || return 0
  say "checking whether capture can run here"
  check_code=0
  check_out=$(cd "$ROOT" && "$PY" -m memsync capture --check 2>&1) || check_code=$?
  if [ "$check_code" -eq 0 ]; then
    "$PY" "$ROOT/memsync/bin/install_capture_agent.py" --interpreter "$VENV/bin/python"
    say "capture agent installed; it runs once an hour"
    return 0
  fi
  if [ "$check_code" -eq 7 ] || [[ "$check_out" == *"FAIL port"* ]]; then
    say "capture is running; rerun later"
    return 0
  fi
  printf '%s\n' "$check_out"
  say "capture check failed; agent not installed"
  CAPTURE_FAILED=1
}

# --capture asked for the agent: a failed check fails setup, after the rest of setup has reported.
capture_verdict() {
  [ "${CAPTURE_FAILED:-0}" = 0 ] || die "capture check failed (above); the capture agent is not installed"
}

# The review step. With --review it first builds (or reuses) the review venv, the only interpreter with lark-oapi, and
# runs `memsync review --check` from this checkout in it: secret readable, app reachable, paired, one synthetic judge
# call, checkout, and memU with one local embedding. The bundle and both agents are installed only when every line
# passes, so pairing happens before any agent exists.
review_step() {
  [ "${REVIEW:-0}" = 1 ] || return 0
  say "building the review environment"
  review_python=$("$PY" "$ROOT/memsync/bin/install_review_agents.py" --venv-only --interpreter "$VENV/bin/python") || {
    say "review environment failed (above); agents not installed"
    REVIEW_FAILED=1
    return 0
  }
  say "checking whether review can run here"
  check_code=0
  check_out=$(cd "$ROOT" && "$review_python" -m memsync review --check 2>&1) || check_code=$?
  printf '%s\n' "$check_out"
  if [ "$check_code" -eq 0 ]; then
    "$PY" "$ROOT/memsync/bin/install_review_agents.py" --interpreter "$VENV/bin/python"
    say "review agents installed; the card comes once a day"
    return 0
  fi
  say "review check failed; agents not installed"
  REVIEW_FAILED=1
}

review_verdict() {
  [ "${REVIEW_FAILED:-0}" = 0 ] || die "review check failed (above); the review agents are not installed"
}

# The record store. An install from before stores existed has no pointer, records in this checkout and an index, so it
# keeps using this checkout. A fresh home running a clone that holds records must not, because publishing would then
# push to the tool's own remote.
store_step() {
  local state="$HOME/.memu/silex" args=()
  [ -z "$STORE" ] || args+=(--store "$STORE")
  [ -z "$STORE_REMOTE" ] || args+=(--remote "$STORE_REMOTE")
  if [ ${#args[@]} -eq 0 ]; then
    local held=""
    held=$(find "$ROOT/memory" "$ROOT/skill" -maxdepth 1 -name '*.md' -print 2>/dev/null | head -1 || true)
    if [ -f "$state/store.json" ]; then
      args=(--store "$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["path"])' "$state/store.json")")
    elif [ -n "$held" ] && [ -f "$state/current/manifest.json" ]; then
      say "keeping the records in this checkout as this machine's store: $ROOT"
      args=(--store "$ROOT")
    elif [ -n "$held" ]; then
      say "this checkout holds records but they will not be used. To use them as your store, rerun with --store $ROOT"
    fi
  fi
  (cd "$ROOT" && "$PY" -m memsync init ${args[@]+"${args[@]}"})
}

# The evolve step (plan: auto-evolve, Schedule). With --evolve host the installer itself runs the capture check and
# installs nothing when it fails; the host then records itself in the store's evolve/host.json (committed locally).
evolve_step() {
  [ -n "$EVOLVE" ] || return 0
  lark=()
  if [ -n "$LARK" ]; then
    [ "$EVOLVE" = host ] || die "--lark needs --evolve host: the Lark listener runs on the evolve host only"
    lark=(--lark)
  fi
  say "installing the evolve agent (role: $EVOLVE)${LARK:+ with the Lark listener}"
  if ! (cd "$ROOT" && "$PY" "$ROOT/memsync/bin/install_evolve_agent.py" --role "$EVOLVE" --interpreter "$VENV/bin/python" ${lark[@]+"${lark[@]}"}); then
    EVOLVE_FAILED=1
    say "evolve agent not installed"
    return 0
  fi
  if [ "$EVOLVE" = host ]; then
    name=$(scutil --get ComputerName 2>/dev/null || hostname -s)
    (cd "$ROOT" && "$PY" -m memsync evolve set-host --name "$name") || { EVOLVE_FAILED=1; return 0; }
  fi
  say "evolve agent installed; it runs daily at 09:00, and on Mondays it also retires and writes the weekly digest"
}

evolve_verdict() {
  [ "$EVOLVE_FAILED" = 0 ] || die "evolve setup failed (above); the evolve agent is not installed or not registered"
}

finish() {
  capture_step
  review_step
  evolve_step
  (cd "$ROOT" && "$PY" -m memsync status) || die "memsync status reported a FAIL (above)"
  capture_verdict
  review_verdict
  evolve_verdict
  say "done"
  exit 0
}

command -v uv >/dev/null || die "uv is required (brew install uv)"
command -v git >/dev/null || die "git is required"
command -v ollama >/dev/null || die "ollama is required (brew install ollama)"
models=$(ollama list 2>/dev/null || true)
grep -q '^nomic-embed-text' <<<"$models" || die "run: ollama pull nomic-embed-text (and make sure ollama is running)"

"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "memsync needs Python >= 3.12; $PY is older"
MEMU_REF=$(cd "$ROOT" && "$PY" -c 'from memsync.embedding import MEMU_COMMIT; print(MEMU_COMMIT)')

# Guards first: an environment or a Codex home that setup must not build on stops it before any mutation.
"$PY" "$ROOT/memsync/bin/codex_setup_guard.py" guard

VENV="$(uv tool dir)/memu-cli"
url=$(ls "$VENV"/lib/python3.*/site-packages/memu_cli-*.dist-info/direct_url.json 2>/dev/null | head -1 || true)
installed=""
if [ -n "$url" ]; then
  installed=$("$PY" -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from memsync.embedding import commit_in; print(commit_in(Path(sys.argv[2])) or "")' "$ROOT" "$url")
  [ -n "$installed" ] || say "$url records no memU commit (unreadable, not JSON, or no vcs_info.commit_id string)"
fi
if [ "$installed" = "$MEMU_REF" ]; then
  say "memU $MEMU_REF already installed"
else
  say "installing memU $MEMU_REF"
  uv tool install --force --python 3.12 "git+https://github.com/NevaMind-AI/memU@$MEMU_REF"
fi
export MEMSYNC_MEMU="$VENV/bin/memu"

SITE=$("$VENV/bin/python" -I -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])')
if cmp -s "$ROOT/memsync/config/memu_offline.pth" "$SITE/memu_offline.pth"; then
  say "offline switches already installed"
else
  # The receipt is written before the object (plan decision 10): a crash between the two leaves a record for an
  # absent path, which uninstall reads as already gone. A destination that is not a plain file stops setup first.
  PTH="$SITE/memu_offline.pth"
  if [ -L "$PTH" ] || { [ -e "$PTH" ] && [ ! -f "$PTH" ]; }; then
    die "refusing to write through $PTH: it is a symlink or not a regular file; fix it by hand"
  fi
  PTH_ACTION=created
  { [ ! -e "$PTH" ] && [ ! -L "$PTH" ]; } || PTH_ACTION=replaced
  PTH_DIGEST=$("$PY" -c 'import hashlib, pathlib, sys; print("sha256:" + hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$ROOT/memsync/config/memu_offline.pth")
  (cd "$ROOT" && "$PY" -m memsync.footprint record offline-pth "$PTH" "$PTH_ACTION" "$PTH_DIGEST")
  cp "$ROOT/memsync/config/memu_offline.pth" "$PTH"
  say "installed offline switches into $SITE"
fi

if ! "$VENV/bin/memu-claude-code" config --local --db "$MEMU_DB_PATH" --embed-provider openai \
    --embed-base-url http://localhost:11434/v1 --embed-model nomic-embed-text --embed-api-key local; then
  "$VENV/bin/memu-claude-code" config show || true
  die "memU refused to change this Mac's existing store or embedding settings (shown above). Either give up that store and rerun the command above with --force yourself, or do not install silex-memory on this Mac. This script never passes --force."
fi
grep -q '^MEMU_TELEMETRY=' "$HOME/.memu/config.env" || { echo 'MEMU_TELEMETRY=0' >> "$HOME/.memu/config.env"; say "telemetry off in config.env"; }

"$VENV/bin/memu-claude-code" install-instruction

"$PY" "$ROOT/memsync/bin/install_block.py" "$ROOT/memsync/config/claude-block.md" "$HOME/.claude/CLAUDE.md" "$(cd "$ROOT" && "$PY" -c 'import memsync; print(memsync.command())')"

if zsh -lic 'command -v memu-claude-code' >/dev/null 2>&1; then
  say "memu-claude-code is on an interactive shell's PATH"
else
  BIN_DIR=${SILEX_MEMORY_BIN_DIR:-/opt/homebrew/bin}
  if [ -d "$BIN_DIR" ]; then
    for b in memu memu-claude-code; do
      LINK="$BIN_DIR/$b"
      LINK_TARGET="$VENV/bin/$b"
      if [ -d "$LINK" ] && [ ! -L "$LINK" ]; then
        say "skipping $LINK: it is a directory"
        continue
      fi
      if [ -L "$LINK" ] && [ "$(readlink "$LINK")" = "$LINK_TARGET" ]; then
        continue
      fi
      # Recorded before the link is made, like the .pth above; `ln -sfn` replaces whatever was there.
      LINK_ACTION=created
      { [ ! -e "$LINK" ] && [ ! -L "$LINK" ]; } || LINK_ACTION=replaced
      (cd "$ROOT" && "$PY" -m memsync.footprint record bin-links "$LINK" "$LINK_ACTION" "$LINK_TARGET")
      ln -sfn "$LINK_TARGET" "$LINK"
    done
    say "linked memu and memu-claude-code into $BIN_DIR for agents launched without ~/.local/bin on PATH"
  else
    say "add $VENV/bin to your PATH so your agents can run memu-claude-code"
  fi
fi

store_step

# Codex host. The Desktop import copy check runs after the Claude steps, which write the skill it is compared with.
"$PY" "$ROOT/memsync/bin/codex_setup_guard.py" import-copies

if [ ! -d "$HOME/.codex" ]; then
  say "no $HOME/.codex: Codex is not installed here, skipping the Codex host"
  finish
fi
CODEX=$("$PY" "$ROOT/memsync/bin/install_codex_hook.py" --find-codex || true)
if [ -z "$CODEX" ]; then
  [ "${SILEX_MEMORY_SKIP_CODEX:-}" = 1 ] || die "$HOME/.codex exists but no codex executable was found on PATH or in /opt/homebrew/bin, /usr/local/bin, ~/.local/bin; install Codex or rerun with SILEX_MEMORY_SKIP_CODEX=1"
  say "SILEX_MEMORY_SKIP_CODEX=1: skipping the Codex host"
  finish
fi

features=$("$CODEX" features list)
grep -Eq '^hooks[[:space:]]+[a-z ]*[[:space:]]true$' <<<"$features" || die "Codex hooks are disabled; run: codex features enable hooks"
"$PY" "$ROOT/memsync/bin/install_block.py" "$ROOT/memsync/config/codex-block.md" "$HOME/.codex/AGENTS.md" "$(cd "$ROOT" && "$PY" -c 'import memsync; print(memsync.command())')"
"$PY" "$ROOT/memsync/bin/install_codex_hook.py" --codex "$CODEX" --venv "$VENV"
(cd "$ROOT" && "$PY" -m memsync rebuild --match-identity)
finish
