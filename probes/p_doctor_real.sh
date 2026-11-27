#!/bin/bash
# T5 of logs/2026-11-11_DOCTOR_PLAN.md: memsync doctor against this Mac's real store, Claude Code and Codex.
# Runs: the dry run, a full run, a negative control (Claude without Bash and Skill), SIGTERM and SIGKILL during a
# host leg, and a rerun that removes the SIGKILL leftover. Compares the store, status and host state before and after.
# Prints only doctor's own lines, counts and names; doctor never prints an answer. Billed: about five model turns.
# Usage: p_doctor_real.sh <out-dir>
set -uo pipefail
umask 077
REPO=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:?out dir}
mkdir -p "$OUT"
MS=(python3 -m memsync)
STATE=${MEMSYNC_STATE:-$HOME/.memu/silex}
STORE=$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["path"])' "$STATE/store.json")
cd "$REPO"
fail=0
check() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fail=1; fi; }

snapshot() {
  "${MS[@]}" status 2>&1 | grep -E '^[a-z ._-]+: *FAIL|FAIL ' | sort > "$OUT/$1-status-fails.txt"
  git -C "$STORE" status --porcelain=v1 --untracked-files=all > "$OUT/$1-store-porcelain.txt"
  git -C "$STORE" rev-parse HEAD > "$OUT/$1-store-head.txt"
  ls "$HOME/.memu/codex-hook/sessions" 2>/dev/null | sort > "$OUT/$1-hook-sessions.txt"
}
leftovers() {
  { ls "$STORE/memory" | grep '^silex-probe-doctor-'
    python3 -I -c 'import json,sys;[print(t,n) for t,n in json.load(open(sys.argv[1]))["records"] if n.startswith("silex-probe-doctor-")]' "$STATE/current/manifest.json"
    ls "$HOME/.memu/memory" 2>/dev/null | grep '^silex-probe-doctor-'
    ls "${TMPDIR:-/tmp}" | grep '^memsync-doctor-'; } 2>/dev/null
}
host_pids() { ps -axo pid=,command= | grep -E 'doctor_host\.py|claude -p --no-session-persistence|codex exec --ephemeral' | grep -v grep | awk '{print $1}'; }
wait_host() { for _ in $(seq 120); do [ -n "$(ps -axo command= | grep 'claude -p --no-session-persistence' | grep -v grep)" ] && return 0; sleep 0.5; done; return 1; }

snapshot before
touch "$OUT/.start"

echo "== dry run"; "${MS[@]}" doctor > "$OUT/dry.txt" 2>&1; echo "exit $?" >> "$OUT/dry.txt"; cat "$OUT/dry.txt"
check "dry run exits 0 and changes nothing" 'grep -qx "exit 0" "$OUT/dry.txt" && [ -z "$(leftovers)" ]'

echo "== full run"; "${MS[@]}" doctor --yes > "$OUT/full.txt" 2>&1; echo "exit $?" >> "$OUT/full.txt"; cat "$OUT/full.txt"
NONCE=$(grep -o 'silex-probe-doctor-[0-9a-f]\{6\}' "$OUT/full.txt" | head -1 | sed 's/silex-probe-doctor-//')
check "full run exits 0 with both hosts" 'grep -qx "exit 0" "$OUT/full.txt" && grep -q "doctor: OK (2 hosts checked)" "$OUT/full.txt"'
check "no doctor process left after the full run" '[ -z "$(host_pids)" ]'
check "no Codex rollout names the full run's nonce" '[ -z "$(find "$HOME/.codex/sessions" -type f -newer "$OUT/.start" -exec grep -l "$NONCE" {} + 2>/dev/null)" ]'

echo "== negative control: claude without Bash and Skill"
NEG=$(mktemp -d); printf '#!/bin/bash\nexec %q "$@" --disallowedTools Bash Skill\n' "$(command -v claude)" > "$NEG/claude"; chmod +x "$NEG/claude"
PATH="$NEG:$PATH" "${MS[@]}" doctor --yes --host claude > "$OUT/negative.txt" 2>&1; echo "exit $?" >> "$OUT/negative.txt"; cat "$OUT/negative.txt"
check "negative control fails claude and still cleans up" 'grep -qx "exit 1" "$OUT/negative.txt" && grep -q "^FAIL claude:" "$OUT/negative.txt" && grep -q "^PASS cleanup" "$OUT/negative.txt"'
rm -rf "$NEG"

echo "== SIGTERM during the claude leg"
"${MS[@]}" doctor --yes --host claude > "$OUT/sigterm.txt" 2>&1 & DOC=$!
wait_host && kill -TERM "$DOC"; wait "$DOC"; echo "exit $?" >> "$OUT/sigterm.txt"; cat "$OUT/sigterm.txt"
check "SIGTERM exits 143 after PASS cleanup" 'grep -qx "exit 143" "$OUT/sigterm.txt" && grep -q "^PASS cleanup" "$OUT/sigterm.txt"'
sleep 1; check "no doctor process left after SIGTERM" '[ -z "$(host_pids)" ]'

echo "== SIGKILL during the claude leg"
"${MS[@]}" doctor --yes --host claude > "$OUT/sigkill.txt" 2>&1 & DOC=$!
wait_host && kill -KILL "$DOC"; wait "$DOC" 2>/dev/null; echo "exit $?" >> "$OUT/sigkill.txt"
for _ in $(seq 40); do [ -z "$(host_pids)" ] && break; sleep 0.5; done
check "the supervisor ended the host group within 20 s of SIGKILL" '[ -z "$(host_pids)" ]'
check "SIGKILL leaves the canary" '[ -n "$(leftovers)" ]'
"${MS[@]}" doctor --yes --host claude > "$OUT/rerun.txt" 2>&1; echo "exit $?" >> "$OUT/rerun.txt"; cat "$OUT/rerun.txt"
check "the rerun removes the leftover and exits 0" 'grep -qx "exit 0" "$OUT/rerun.txt" && grep -q "^cleanup: removed leftover memory/silex-probe-doctor-" "$OUT/rerun.txt"'

snapshot after
check "no silex-probe-doctor record, index key, mirror or temporary directory remains" '[ -z "$(leftovers)" ]'
check "status FAIL lines unchanged" 'cmp -s "$OUT/before-status-fails.txt" "$OUT/after-status-fails.txt"'
check "store HEAD and working tree unchanged" 'cmp -s "$OUT/before-store-head.txt" "$OUT/after-store-head.txt" && cmp -s "$OUT/before-store-porcelain.txt" "$OUT/after-store-porcelain.txt"'
check "no process has a memsync-doctor- working directory" '[ -z "$(lsof -a -d cwd -c claude -c codex -c node 2>/dev/null | grep memsync-doctor-)" ]'
echo "hook session files added: $(comm -13 "$OUT/before-hook-sessions.txt" "$OUT/after-hook-sessions.txt" | wc -l | tr -d ' ')"
[ $fail = 0 ] && echo "p_doctor_real: ALL PASS" || echo "p_doctor_real: FAILURES"
exit $fail
