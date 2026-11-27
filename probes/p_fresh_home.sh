#!/bin/bash
# T4 probe: a stranger's run from a clean tool copy to working memory, in throwaway homes, against real memU and the
# machine's Ollama, under one sandbox-exec profile that denies every write to the real home. Rerun needs a new
# empty --workdir.
set -uo pipefail

die() { printf 'p_fresh_home: %s\n' "$*" >&2; exit 2; }
usage() { die "usage: bash probes/p_fresh_home.sh [--break 3|6|12|13] --workdir <new empty directory>"; }

ORIG_ARGS=("$@")
BREAK=""
WORK=""
while [ $# -gt 0 ]; do
  case "$1" in
    --break) [ $# -ge 2 ] || usage; BREAK=$2; shift ;;
    --workdir) [ $# -ge 2 ] || usage; WORK=$2; shift ;;
    *) usage ;;
  esac
  shift
done
[ -n "$WORK" ] || usage
case "$BREAK" in ""|3|6|12|13) ;; *) die "--break takes 3, 6, 12 or 13" ;; esac
WORK=$(python3 -I -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$WORK") || die "cannot resolve $WORK"
if [ -e "$WORK" ]; then
  [ -d "$WORK" ] || die "$WORK exists and is not a directory"
  [ -z "$(ls -A "$WORK")" ] || die "$WORK exists and is not empty"
fi
REAL_HOME=$(python3 -I -c 'import os,pwd;print(pwd.getpwuid(os.getuid()).pw_dir)') || die "cannot read the real home"
[ -n "$REAL_HOME" ] || die "the password database names no home for uid $EUID"
case "$REAL_HOME/" in "$WORK"/*) die "$WORK is inside the real home, which this probe denies writes to" ;; esac

SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")

if [ -z "${P_FRESH_HOME_INNER:-}" ]; then
  P_FRESH_HOME_INNER=1
  export P_FRESH_HOME_INNER
  PROFILE="(version 1)
(allow default)
(deny file-write* (subpath \"$REAL_HOME\") (subpath \"/opt/homebrew\"))
(deny file-read* (subpath \"$REAL_HOME/.memu\") (subpath \"$REAL_HOME/.claude\") (subpath \"$REAL_HOME/.codex\")
                 (subpath \"$REAL_HOME/.ssh\") (subpath \"$REAL_HOME/.config\") (subpath \"$REAL_HOME/Library/Keychains\"))"
  exec /usr/bin/sandbox-exec -p "$PROFILE" /bin/bash "$SELF" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

REPO=$(cd "$(dirname "$0")/.." && pwd)
BASE_PATH=/opt/homebrew/bin:/usr/bin:/bin
FAILED=0
LOG=""
REASON=""

mkdir -p "$WORK/logs" "$WORK/homes" "$WORK/tools" "$WORK/remotes" "$WORK/stores" "$WORK/bin" "$WORK/git-home" \
  || die "cannot create the workdir tree under $WORK"
CACHE=${UV_CACHE_DIR:-$WORK/uv-cache}
mkdir -p "$CACHE" || die "cannot create $CACHE"

TOOL="$WORK/tools/tool"
TOOL_B="$WORK/tools/tool-with-records"
TOOL_C="$WORK/tools/tool-legacy"
TOOL_D="$WORK/tools/tool-second"
TOOL_E="$WORK/tools/tool-dirty"
SENTINEL="$TOOL-sentinel.git"
H1="$WORK/homes/one"
STORE1="$H1/.silex-memory"
BARE="$WORK/remotes/store.git"
MOVE1="$WORK/stores/moved"
MOVE2="$WORK/stores/cloned"
MOVE3="$WORK/stores/refused"
REMOTE2="$WORK/remotes/moved.git"
TOOL_HEAD=""
LEGACY_HEAD=""
DIRTY_HEAD=""

p_git() { env -i PATH="$BASE_PATH" HOME="$WORK/git-home" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git "$@"; }

note() { printf '== %s\n' "$*" >> "$LOG"; }
pass() { printf 'PASS %s %s\n' "$1" "$2"; }
fail() { printf 'FAIL %s %s: %s\n' "$1" "$2" "$3"; FAILED=1; }

leg() {
  local n=$1 what=$2 fn=$3
  LOG="$WORK/logs/leg-$n.log"
  : > "$LOG"
  REASON=""
  if "$fn"; then
    pass "$n" "$what"
  else
    fail "$n" "$what" "$(printf '%s' "${REASON:-check failed}" | tr '\n' ' ' | cut -c1-200)"
  fi
}

leg_env() {
  ENVV=(PATH="$BASE_PATH" HOME="$1" TMPDIR="$1/tmp" UV_CACHE_DIR="$CACHE" GIT_CONFIG_GLOBAL=/dev/null
    GIT_CONFIG_NOSYSTEM=1 SILEX_MEMORY_BIN_DIR="$WORK/bin" LANG=en_US.UTF-8)
  mkdir -p "$1/tmp"
}

msync() {
  local home=$1 tool=$2
  shift 2
  leg_env "$home"
  ( cd "$tool" && env -i "${ENVV[@]}" python3 -m memsync "$@" )
}

msetup() {
  local home=$1 tool=$2
  shift 2
  leg_env "$home"
  ( cd "$tool" && env -i "${ENVV[@]}" python3 -m memsync setup "$@" ) </dev/null
}

retrieve() {
  local home=$1 query=$2 out=$3 dir
  leg_env "$home"
  dir=$(env -i "${ENVV[@]}" uv tool dir 2>>"$LOG") || return 1
  local cli="$dir/memu-cli/bin/memu-claude-code"
  [ -x "$cli" ] || { printf 'no memu-claude-code at %s\n' "$cli" >>"$LOG"; return 1; }
  note "retrieve $query"
  env -i "${ENVV[@]}" "$cli" retrieve "$query" >"$out" 2>>"$LOG"
}

tag_hit() {
  python3 - "$1" "$2" "${3:-}" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        hits = json.load(handle).get("hits") or []
except (OSError, ValueError, AttributeError):
    sys.exit(1)
tag, text = sys.argv[2], sys.argv[3]
for hit in hits:
    if tag in (hit.get("description") or "") and (not text or text in json.dumps(hit)):
        sys.exit(0)
sys.exit(1)
PY
}

in_index() {
  python3 - "$1" "$2" "$3" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    records = json.load(handle).get("records", [])
sys.exit(0 if [sys.argv[2], sys.argv[3]] in records else 1)
PY
}

pointer_of() {
  python3 - "$1/.memu/silex/store.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8"))["path"])
PY
}

rev_of() {
  python3 - "$1" "$2" <<'PY'
import json, re, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    hits = json.load(handle).get("hits") or []
pattern = re.compile(r"\[silex-memory memory/" + re.escape(sys.argv[2]) + r" @ ([^ \u00b7\]]+)")
for hit in hits:
    found = pattern.search(hit.get("description") or "")
    if found:
        print(found.group(1))
        sys.exit(0)
sys.exit(1)
PY
}

patch_break3() {
  python3 - "$1/memsync/store.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '--store <path>")\n    return path\n'
new = '--store <path>")\n    return Path(__file__).resolve().parents[1]\n'
if text.count(old) != 1:
    sys.exit(1)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
}

patch_break6() {
  python3 - "$1/memsync/bin/setup-machine.sh" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = 'STORE_REMOTE=$2; shift ;;'
new = 'STORE_REMOTE=""; shift ;;'
if text.count(old) != 1:
    sys.exit(1)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
}

patch_break12() {
  python3 - "$1/memsync/move.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "            store._write_pointer(ctx.state, move.target)\n"
if text.count(old) != 1:
    sys.exit(1)
open(path, "w", encoding="utf-8").write(text.replace(old, ""))
PY
}

patch_break13() {
  python3 - "$1/memsync/move.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '                    "cannot commit the records")\n'
new = old + ('    shutil.rmtree(staging / ".git")\n'
             '    shutil.copytree(source / ".git", staging / ".git", symlinks=True)\n')
if text.count(old) != 1:
    sys.exit(1)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
}

make_copy() {
  local dir=$1 patch=${2:-}
  mkdir -p "$dir" || return 1
  p_git -C "$REPO" archive HEAD .gitignore memsync | tar -x -C "$dir" || return 1
  if [ -n "$patch" ]; then "$patch" "$dir" || return 1; fi
  p_git -C "$dir" init -q -b main || return 1
  p_git -C "$dir" add -A || return 1
  p_git -c user.name=p_fresh_home -c user.email=p_fresh_home@localhost -C "$dir" commit -q -m "tool copy" || return 1
  p_git clone -q --bare "$dir" "$dir-sentinel.git" || return 1
  p_git -C "$dir" remote add origin "$dir-sentinel.git" || return 1
}

leg1() {
  local rc=0
  note "setup on the empty home $H1"
  msetup "$H1" "$TOOL" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="setup exited $rc"; return 1; }
  grep -Eq ': +FAIL' "$LOG" && { REASON="status printed a FAIL line"; return 1; }
  awk '/^tool: +/{tool=NR} /^store: +/{store=NR} /^setup: done$/{done=NR}
       END { exit !(done && tool && store && tool < done && store < done) }' "$LOG" \
    || { REASON="no 'setup: done' after the status report"; return 1; }
  return 0
}

leg2() {
  [ -d "$STORE1/.git" ] || { REASON="$STORE1 is not a Git repository"; return 1; }
  local branch remotes
  branch=$(p_git -C "$STORE1" symbolic-ref -q --short HEAD)
  remotes=$(p_git -C "$STORE1" remote)
  note "store branch ${branch:-none}, remotes ${remotes:-none}"
  [ "$branch" = main ] || { REASON="the store is on ${branch:-a detached HEAD}, not main"; return 1; }
  [ -z "$remotes" ] || { REASON="the store has remote $remotes"; return 1; }
  [ ! -e "$TOOL/memory" ] || { REASON="the tool copy has a memory/ directory"; return 1; }
  [ ! -e "$TOOL/skill" ] || { REASON="the tool copy has a skill/ directory"; return 1; }
  return 0
}

leg3() {
  local rc=0 json="$WORK/logs/leg-3.retrieve.json"
  note "remember memory/zeppelin-hangar"
  printf '%s\n' "The zeppelin hangar code word is marmalade-lantern." \
    | msync "$H1" "$TOOL" remember memory/zeppelin-hangar --description "Zeppelin hangar code word" \
        --source "fresh-home probe" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="remember exited $rc"; return 1; }
  local dirty
  dirty=$(p_git -C "$TOOL" status --porcelain)
  printf 'tool status: %s\n' "${dirty:-clean}" >>"$LOG"
  [ -z "$dirty" ] || { REASON="the tool copy is dirty: $(printf '%s' "$dirty" | tr '\n' ' ')"; return 1; }
  [ -f "$STORE1/memory/zeppelin-hangar.md" ] || { REASON="the record is not in the store"; return 1; }
  retrieve "$H1" "what is the zeppelin hangar code word" "$json" || { REASON="retrieve exited nonzero"; return 1; }
  cat "$json" >>"$LOG"
  tag_hit "$json" "[silex-memory memory/zeppelin-hangar @ " "marmalade-lantern" \
    || { REASON="retrieval returned no hit with the record's tag and text"; return 1; }
  return 0
}

leg4() {
  local rc=0
  note "publish --yes with no remote"
  msync "$H1" "$TOOL" publish --yes >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 4 ] || { REASON="publish --yes exited $rc, not 4"; return 1; }
  [ -z "$(p_git -C "$STORE1" status --porcelain)" ] || { REASON="the store kept uncommitted changes"; return 1; }
  p_git -C "$STORE1" cat-file -e HEAD:memory/zeppelin-hangar.md 2>>"$LOG" || { REASON="the commit was not kept"; return 1; }
  [ -z "$(p_git -C "$STORE1" remote)" ] || { REASON="the store gained a remote"; return 1; }
  return 0
}

leg5() {
  local rc=0 now smain tree
  p_git init -q --bare "$BARE" >>"$LOG" 2>&1 || { REASON="cannot create the bare remote"; return 1; }
  note "init --store $STORE1 --remote $BARE"
  msync "$H1" "$TOOL" init --store "$STORE1" --remote "$BARE" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="init --remote exited $rc"; return 1; }
  note "publish --yes to the bare remote"
  msync "$H1" "$TOOL" publish --yes >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="publish exited $rc"; return 1; }
  p_git -C "$BARE" cat-file -e main:memory/zeppelin-hangar.md 2>>"$LOG" \
    || { REASON="the record is not in the bare remote"; return 1; }
  now=$(p_git -C "$TOOL" rev-parse HEAD)
  [ "$now" = "$TOOL_HEAD" ] || { REASON="the tool copy gained a commit ($TOOL_HEAD -> $now)"; return 1; }
  smain=$(p_git -C "$SENTINEL" rev-parse main)
  [ "$smain" = "$TOOL_HEAD" ] || { REASON="the sentinel's main moved to $smain"; return 1; }
  tree=$(p_git -C "$SENTINEL" ls-tree -r --name-only main)
  if grep -q '^memory/' <<<"$tree"; then REASON="the sentinel's tree holds memory/"; return 1; fi
  return 0
}

leg6() {
  local H2="$WORK/homes/two" rc=0 json="$WORK/logs/leg-6.retrieve.json"
  mkdir -p "$H2"
  note "setup --store-remote $BARE on $H2"
  msetup "$H2" "$TOOL" --store-remote "$BARE" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="setup exited $rc"; return 1; }
  retrieve "$H2" "what is the zeppelin hangar code word" "$json" || { REASON="retrieve exited nonzero"; return 1; }
  cat "$json" >>"$LOG"
  tag_hit "$json" "[silex-memory memory/zeppelin-hangar @ " \
    || { REASON="retrieval returned no hit with the shared record's tag"; return 1; }
  return 0
}

leg7() {
  local rc=0 head gen
  head=$(p_git -C "$STORE1" rev-parse HEAD)
  gen=$(readlink "$H1/.memu/silex/current")
  note "second setup on $H1"
  msetup "$H1" "$TOOL" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="the second setup exited $rc"; return 1; }
  [ "$(p_git -C "$STORE1" rev-parse HEAD)" = "$head" ] || { REASON="the store's HEAD changed"; return 1; }
  [ "$(readlink "$H1/.memu/silex/current")" = "$gen" ] || { REASON="the index generation changed"; return 1; }
  return 0
}

leg8() {
  local H3="$WORK/homes/three" rc=0 manifest="$WORK/homes/three/.memu/silex/current/manifest.json" ptr
  mkdir -p "$H3"
  note "setup on $H3 from a tool copy that holds memory/x.md"
  msetup "$H3" "$TOOL_B" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="setup exited $rc"; return 1; }
  [ -d "$H3/.silex-memory/.git" ] || { REASON="no store at $H3/.silex-memory"; return 1; }
  grep -q 'this checkout holds records but they will not be used' "$LOG" \
    || { REASON="setup printed no notice about the checkout's records"; return 1; }
  ptr=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["path"])' "$H3/.memu/silex/store.json")
  [ "$ptr" = "$H3/.silex-memory" ] || { REASON="the pointer names $ptr"; return 1; }
  in_index "$manifest" memory x && { REASON="memory/x is in the index"; return 1; }
  return 0
}

leg9() {
  local H4="$WORK/homes/four" rc=0 gen_before gen_after json="$WORK/logs/leg-9.retrieve.json"
  mkdir -p "$H4"
  note "setup --store $TOOL_C on $H4"
  msetup "$H4" "$TOOL_C" --store "$TOOL_C" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="the first setup exited $rc"; return 1; }
  gen_before=$(readlink "$H4/.memu/silex/current")
  rm -f "$H4/.memu/silex/store.json"
  note "setup again on $H4 with no pointer"
  msetup "$H4" "$TOOL_C" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="the second setup exited $rc"; return 1; }
  grep -q 'keeping the records in this checkout' "$LOG" || { REASON="setup did not adopt the checkout"; return 1; }
  gen_after=$(readlink "$H4/.memu/silex/current")
  [ "$gen_after" = "$gen_before" ] || { REASON="a new index generation was built ($gen_before -> $gen_after)"; return 1; }
  retrieve "$H4" "what is the landmark for the legacy checkout" "$json" || { REASON="retrieve exited nonzero"; return 1; }
  cat "$json" >>"$LOG"
  tag_hit "$json" "[silex-memory memory/legacy-landmark @ " "brass compass" \
    || { REASON="retrieval returned no hit with the adopted record's tag"; return 1; }
  return 0
}

leg10() {
  local ptr="$H1/.memu/silex/store.json" aside="$H1/.memu/silex/store.json.aside" s=0 r=0
  mv "$ptr" "$aside" || { REASON="cannot move the pointer aside"; return 1; }
  note "status and remember with no pointer in $H1"
  msync "$H1" "$TOOL" status >>"$LOG" 2>&1 || s=$?
  printf '%s\n' "Outreach note." \
    | msync "$H1" "$TOOL" remember memory/pointer-free --description "Pointer free check" \
        --source "fresh-home probe" >>"$LOG" 2>&1 || r=$?
  mv "$aside" "$ptr" || { REASON="cannot restore the pointer"; return 1; }
  [ "$s" = 1 ] || { REASON="status exited $s, not 1"; return 1; }
  grep -Eq 'run: cd .+ && .+-m memsync init' "$LOG" || { REASON="status printed no init remedy"; return 1; }
  grep -Eq '^store: +FAIL ' "$LOG" || { REASON="status printed no store FAIL line"; return 1; }
  [ "$r" = 8 ] || { REASON="remember exited $r, not 8"; return 1; }
  return 0
}

leg11() {
  local sentinel="$REAL_HOME/.silex-probe-sentinel-$$" out rc=0
  out=$(touch "$sentinel" 2>&1) || rc=$?
  printf 'touch %s: exit %s, %s\n' "$sentinel" "$rc" "$out" >>"$LOG"
  [ "$rc" -ne 0 ] || { REASON="a write under the real home succeeded"; return 1; }
  case "$out" in *"Operation not permitted"*) ;; *) REASON="the write failed without 'Operation not permitted'"; return 1 ;; esac
  rc=0
  out=$(ls "$REAL_HOME/.memu" 2>&1) || rc=$?
  printf 'ls %s/.memu: exit %s, %s\n' "$REAL_HOME" "$rc" "$out" >>"$LOG"
  [ "$rc" -ne 0 ] || { REASON="reading the real ~/.memu succeeded"; return 1; }
  case "$out" in *"Operation not permitted"*) ;; *) REASON="the read failed without 'Operation not permitted'"; return 1 ;; esac
  return 0
}

leg12() {
  local home="$WORK/homes/four" target="$MOVE1" rc=0 ptr before
  before=$(p_git -C "$TOOL_C" status --porcelain -- memory skill)
  note "move-store --to $target from $home"
  msync "$home" "$TOOL_C" move-store --to "$target" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="move-store exited $rc (the pointer was not rewritten)"; return 1; }
  ptr=$(pointer_of "$home") || { REASON="cannot read the pointer"; return 1; }
  [ "$ptr" = "$target" ] || { REASON="the pointer names $ptr"; return 1; }
  [ ! -e "$home/.memu/silex/move.json" ] || { REASON="the move journal is still present"; return 1; }
  rc=0
  msync "$home" "$TOOL_C" status >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="status exited $rc after the move"; return 1; }
  [ "$(p_git -C "$TOOL_C" rev-parse HEAD)" = "$LEGACY_HEAD" ] || { REASON="the old store's HEAD changed"; return 1; }
  [ "$(p_git -C "$TOOL_C" status --porcelain -- memory skill)" = "$before" ] \
    || { REASON="the old store's record status changed"; return 1; }
  [ -z "$(p_git -C "$target" remote)" ] || { REASON="the target has a remote"; return 1; }
  [ ! -e "$target/memsync" ] || { REASON="the target holds memsync/"; return 1; }
  cmp -s "$TOOL_C/memory/legacy-landmark.md" "$target/memory/legacy-landmark.md" \
    || { REASON="the target does not hold the legacy record with identical bytes"; return 1; }
  return 0
}

leg13() {
  local home="$WORK/homes/four" target="$MOVE1" rc=0 rev
  local json="$WORK/logs/leg-13.retrieve.json" legacy="$WORK/logs/leg-13.legacy.json"
  note "remember memory/zygote-beacon after the move"
  printf '%s\n' "The zygote beacon glows amber on the third shelf." \
    | msync "$home" "$TOOL_C" remember memory/zygote-beacon --description "Zygote beacon location" \
        --source "fresh-home probe" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="remember exited $rc"; return 1; }
  [ -f "$target/memory/zygote-beacon.md" ] || { REASON="the new record is not in the target"; return 1; }
  [ ! -e "$TOOL_C/memory/zygote-beacon.md" ] || { REASON="the new record is in the old store"; return 1; }
  [ "$(p_git -C "$TOOL_C" rev-parse HEAD)" = "$LEGACY_HEAD" ] || { REASON="the old store's HEAD changed"; return 1; }
  p_git -C "$target" add memory/zygote-beacon.md >>"$LOG" 2>&1 \
    || { REASON="cannot stage the new record in the target"; return 1; }
  p_git -c user.name=p_fresh_home -c user.email=p_fresh_home@localhost -C "$target" commit -q -m "probe: commit the new record" \
    >>"$LOG" 2>&1 || { REASON="cannot commit the new record in the target"; return 1; }
  rc=0
  msync "$home" "$TOOL_C" rebuild >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="rebuild exited $rc"; return 1; }
  retrieve "$home" "where is the zygote beacon" "$json" || { REASON="retrieve exited nonzero"; return 1; }
  cat "$json" >>"$LOG"
  tag_hit "$json" "[silex-memory memory/zygote-beacon @ " "amber" \
    || { REASON="retrieval returned no hit with the new record's tag"; return 1; }
  rev=$(rev_of "$json" zygote-beacon) || { REASON="cannot read the new record's revision from its tag"; return 1; }
  p_git -C "$target" cat-file -e "$rev^{commit}" >>"$LOG" 2>&1 \
    || { REASON="the new record's revision $rev is not in the target"; return 1; }
  if p_git -C "$TOOL_C" cat-file -e "$rev^{commit}" >>"$LOG" 2>&1; then
    REASON="the new record's revision $rev also exists in the old store"; return 1
  fi
  retrieve "$home" "what is the landmark for the legacy checkout" "$legacy" \
    || { REASON="legacy retrieve exited nonzero"; return 1; }
  cat "$legacy" >>"$LOG"
  tag_hit "$legacy" "[silex-memory memory/legacy-landmark @ " "brass compass" \
    || { REASON="retrieval returned no hit with the legacy record's tag"; return 1; }
  rev=$(rev_of "$legacy" legacy-landmark) || { REASON="cannot read the legacy record's revision from its tag"; return 1; }
  p_git -C "$target" cat-file -e "$rev^{commit}" >>"$LOG" 2>&1 \
    || { REASON="the legacy record's revision $rev is not in the target"; return 1; }
  if p_git -C "$TOOL_C" cat-file -e "$rev^{commit}" >>"$LOG" 2>&1; then
    REASON="the legacy record's revision $rev also exists in the old store"; return 1
  fi
  return 0
}

leg14() {
  local home="$WORK/homes/five" tool="$TOOL_D" target="$MOVE2" remote="$REMOTE2" rc=0
  local json="$WORK/logs/leg-14.retrieve.json" first="$WORK/homes/four"
  p_git init -q --bare "$remote" >>"$LOG" 2>&1 || { REASON="cannot create the bare remote"; return 1; }
  note "init --store $MOVE1 --remote $remote, then publish, from $first"
  msync "$first" "$TOOL_C" init --store "$MOVE1" --remote "$remote" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="init --remote exited $rc"; return 1; }
  msync "$first" "$TOOL_C" publish --yes >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="publish exited $rc"; return 1; }
  mkdir -p "$home"
  note "setup --store $tool on $home"
  msetup "$home" "$tool" --store "$tool" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="the first setup exited $rc"; return 1; }
  rm -f "$home/.memu/silex/store.json"
  msetup "$home" "$tool" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="the adopting setup exited $rc"; return 1; }
  grep -q 'keeping the records in this checkout' "$LOG" || { REASON="setup did not adopt the second copy"; return 1; }
  note "move-store --to $target --remote $remote from $home"
  msync "$home" "$tool" move-store --to "$target" --remote "$remote" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="move-store exited $rc"; return 1; }
  [ "$(pointer_of "$home")" = "$target" ] || { REASON="the pointer does not name the target"; return 1; }
  [ "$(p_git -C "$target" remote get-url origin)" = "$remote" ] || { REASON="the target's origin is not the remote"; return 1; }
  retrieve "$home" "what is the landmark for the legacy checkout" "$json" \
    || { REASON="retrieve exited nonzero"; return 1; }
  cat "$json" >>"$LOG"
  tag_hit "$json" "[silex-memory memory/legacy-landmark @ " "brass compass" \
    || { REASON="retrieval returned no hit with the legacy record's tag"; return 1; }
  return 0
}

leg15() {
  local home="$WORK/homes/six" tool="$TOOL_E" target="$MOVE3" rc=0
  mkdir -p "$home"
  note "setup --store $tool on $home with an uncommitted record change"
  msetup "$home" "$tool" --store "$tool" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 0 ] || { REASON="setup exited $rc"; return 1; }
  note "move-store --to $target from a dirty source"
  msync "$home" "$tool" move-store --to "$target" >>"$LOG" 2>&1 || rc=$?
  [ "$rc" = 2 ] || { REASON="move-store exited $rc, not 2"; return 1; }
  grep -q 'uncommitted record changes' "$LOG" || { REASON="the refusal does not name uncommitted record changes"; return 1; }
  [ "$(pointer_of "$home")" = "$tool" ] || { REASON="the pointer changed"; return 1; }
  [ ! -e "$home/.memu/silex/move.json" ] || { REASON="the move journal was written"; return 1; }
  [ ! -e "$target" ] || { REASON="the target exists"; return 1; }
  [ "$(p_git -C "$tool" rev-parse HEAD)" = "$DIRTY_HEAD" ] || { REASON="the source HEAD changed"; return 1; }
  return 0
}

PATCH=""
PATCH_C=""
case "$BREAK" in
  3) PATCH=patch_break3 ;;
  6) PATCH=patch_break6 ;;
  12) PATCH_C=patch_break12 ;;
  13) PATCH_C=patch_break13 ;;
esac
LOG="$WORK/logs/setup.log"
{
  echo "== tool copy from $REPO"
  make_copy "$TOOL" "$PATCH"
} >>"$LOG" 2>&1 || die "cannot build the tool copy (see $LOG)"
TOOL_HEAD=$(p_git -C "$TOOL" rev-parse HEAD)
[ -n "$TOOL_HEAD" ] || die "the tool copy has no commit"

{
  echo "== tool copy that holds memory/x.md"
  make_copy "$TOOL_B" || exit 1
  mkdir -p "$TOOL_B/memory" || exit 1
  printf '%s\n' '---' 'description: Record kept in the tool copy' 'source: legacy checkout' '---' \
    "This record lives in the tool copy, not in the stranger's own store." > "$TOOL_B/memory/x.md" || exit 1
  p_git -C "$TOOL_B" add memory/x.md || exit 1
  p_git -c user.name=p_fresh_home -c user.email=p_fresh_home@localhost -C "$TOOL_B" commit -q -m "add a record" || exit 1
  echo "== tool copy on main with one committed record"
  make_copy "$TOOL_C" "$PATCH_C" || exit 1
  mkdir -p "$TOOL_C/memory" || exit 1
  printf '%s\n' '---' 'description: Legacy checkout landmark' 'source: legacy install' '---' \
    "The landmark for the legacy checkout is the brass compass in the observatory." > "$TOOL_C/memory/legacy-landmark.md" || exit 1
  p_git -C "$TOOL_C" add memory/legacy-landmark.md || exit 1
  p_git -c user.name=p_fresh_home -c user.email=p_fresh_home@localhost -C "$TOOL_C" commit -q -m "add the landmark" || exit 1
  echo "== a second Mac's legacy copy with the same record bytes"
  make_copy "$TOOL_D" || exit 1
  mkdir -p "$TOOL_D/memory" || exit 1
  printf '%s\n' '---' 'description: Legacy checkout landmark' 'source: legacy install' '---' \
    "The landmark for the legacy checkout is the brass compass in the observatory." > "$TOOL_D/memory/legacy-landmark.md" || exit 1
  p_git -C "$TOOL_D" add memory/legacy-landmark.md || exit 1
  p_git -c user.name=p_fresh_home -c user.email=p_fresh_home@localhost -C "$TOOL_D" commit -q -m "add the landmark" || exit 1
  echo "== a legacy copy with an uncommitted change to that record"
  make_copy "$TOOL_E" || exit 1
  mkdir -p "$TOOL_E/memory" || exit 1
  printf '%s\n' '---' 'description: Legacy checkout landmark' 'source: legacy install' '---' \
    "The landmark for the legacy checkout is the brass compass in the observatory." > "$TOOL_E/memory/legacy-landmark.md" || exit 1
  p_git -C "$TOOL_E" add memory/legacy-landmark.md || exit 1
  p_git -c user.name=p_fresh_home -c user.email=p_fresh_home@localhost -C "$TOOL_E" commit -q -m "add the landmark" || exit 1
  printf '%s\n' "The brass compass was moved to the basement store room." >> "$TOOL_E/memory/legacy-landmark.md" || exit 1
} >>"$LOG" 2>&1 || die "cannot build the record-bearing tool copies (see $LOG)"

LEGACY_HEAD=$(p_git -C "$TOOL_C" rev-parse HEAD)
DIRTY_HEAD=$(p_git -C "$TOOL_E" rev-parse HEAD)
[ -n "$LEGACY_HEAD" ] && [ -n "$DIRTY_HEAD" ] || die "the legacy tool copies have no commit"

mkdir -p "$H1" || die "cannot create $H1"

leg 1 "setup on an empty home exits 0 and prints done after status" leg1
leg 2 "~/.silex-memory is on main with no remote and the tool copy holds no records" leg2
leg 3 "remember writes into the store only, the tool copy stays clean, retrieval returns the tag" leg3
leg 4 "publish --yes with no remote exits 4 and keeps the commit" leg4
leg 5 "init --remote then publish puts the record in the bare remote, the tool copy and sentinel unchanged" leg5
leg 6 "a second home set up with --store-remote retrieves the record" leg6
leg 7 "a second setup on the first home changes neither the store HEAD nor the index" leg7
leg 8 "a fresh home running a record-bearing tool copy gets its own store and no x" leg8
leg 9 "a pointer-less legacy home adopts its checkout and builds no new generation" leg9
leg 10 "with no pointer status exits 1 with the init remedy and remember exits 8" leg10
leg 11 "the sandbox denies a write under the real home and a read of ~/.memu" leg11
leg 12 "move-store moves the legacy store to a fresh one and leaves the old store untouched" leg12
leg 13 "a record written after the move lands in the target with a revision only there" leg13
leg 14 "a second legacy home clones the published store and retrieves the record" leg14
leg 15 "a dirty legacy source is refused and nothing changes" leg15

if [ "$FAILED" = 0 ]; then
  printf 'ALL PASS\n'
  exit 0
fi
printf 'FAILURES\n'
exit 1
