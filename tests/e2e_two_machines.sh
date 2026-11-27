#!/bin/bash
# Two simulated Macs (separate HOMEs and clones) sharing records through a local bare remote,
# with the real memU and Ollama. Never touches ~/.memu, ~/.claude or any real remote.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
BIN="$(uv tool dir)/memu-cli/bin"
T=$(mktemp -d "${TMPDIR:-/tmp}/memsync-e2e-XXXXXX")
trap 'rm -rf "$T"' EXIT
GOOD_EMBED=http://localhost:11434/v1
DEAD_EMBED=http://127.0.0.1:9/v1

fail=0
pass() { echo "PASS $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { if eval "$2"; then pass "$1"; else bad "$1"; fi; }

printf '[user]\n\tname = e2e\n\temail = e2e@example.com\n[init]\n\tdefaultBranch = main\n' > "$T/gitconfig"
export GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1
export MEMU_MEMORY_MODE=local MEMU_EMBED_PROVIDER=openai MEMU_EMBED_MODEL=nomic-embed-text MEMU_API_KEY=local
export MEMSYNC_MEMU="$BIN/memu"

git init -q --bare "$T/remote.git"
mkdir "$T/seed" && cp -R "$REPO/memsync" "$T/seed/" && mkdir "$T/seed/config" && cp "$REPO/memsync/config/memu_schema.json" "$T/seed/config/"
find "$T/seed" -name __pycache__ -prune -exec rm -rf {} +
git -C "$T/seed" init -q && git -C "$T/seed" add -A && git -C "$T/seed" commit -q -m seed
git -C "$T/seed" push -q "$T/remote.git" HEAD:main
for m in A B; do git clone -q "$T/remote.git" "$T/$m"; mkdir -p "$T/$m-home"; done

# The config.env setup would have written; memsync refuses an ambient setting that disagrees with it.
config_env() {
  mkdir -p "$T/$1-home/.memu"
  printf 'MEMU_MEMORY_MODE=local\nMEMU_DB=%s\nMEMU_EMBED_PROVIDER=openai\nMEMU_BASE_URL=%s\nMEMU_EMBED_MODEL=nomic-embed-text\nMEMU_API_KEY=local\nMEMU_TELEMETRY=0\n' \
    "$T/$1-home/.memu/silex/current/memu.sqlite3" "$2" > "$T/$1-home/.memu/config.env"
}
# ms <machine> [embed-url] -- memsync args...
ms() {
  local m=$1 embed=$GOOD_EMBED; shift
  if [ "$1" != "--" ]; then embed=$1; shift; fi
  shift
  config_env "$m" "$embed"
  (cd "$T/$m" && HOME="$T/$m-home" MEMU_BASE_URL="$embed" python3 -m memsync "$@")
}
retrieve() {
  (cd "$T/$1" && HOME="$T/$1-home" MEMU_BASE_URL=${RETRIEVE_EMBED:-$GOOD_EMBED} MEMU_DB="$T/$1-home/.memu/silex/current/memu.sqlite3" \
    "$BIN/memu-claude-code" retrieve "$2")
}
# tag_state <machine> <query> <tag>: 0 found, 1 retrieval succeeded without it, 2 retrieval failed or returned no JSON.
tag_state() {
  local out
  out=$(retrieve "$1" "$2" 2>/dev/null) || return 2
  python3 -c 'import json,sys
try:
    h=json.loads(sys.stdin.read())["hits"]
except Exception:
    sys.exit(2)
sys.exit(0 if any(sys.argv[1] in x.get("description","") for x in h) else 1)' "$3" <<<"$out"
}
has_tag() { tag_state "$@"; }
lacks_tag() { tag_state "$@"; [ $? = 1 ]; }
current() { readlink "$T/$1-home/.memu/silex/current"; }
sha() { git -C "$T/$1" log -1 --format=%h -- "$2"; }
indexed() { python3 -c 'import json,sys;m=json.load(open(sys.argv[1]));sys.exit(0 if [sys.argv[2],sys.argv[3]] in m["records"] else 1)' "$T/$1-home/.memu/silex/current/manifest.json" "$2" "$3"; }

ms A -- init --store "$T/A" >/dev/null
check "A init exits 0" '[ $? = 0 ]'
ms B -- init --store "$T/B" >/dev/null
check "B init exits 0" '[ $? = 0 ]'

echo "== S1 share"
echo "Persimmon is my favourite fruit." | ms A -- remember memory/e2e-fruit --description "Favourite fruit" --source "machine-a e2e" > "$T/out" 2>&1
check "A remember exits 0" '[ $? = 0 ]'
ms A -- publish --yes > "$T/out" 2>&1; check "A publish exits 0" '[ $? = 0 ]'
check "remote has the record" 'git -C "$T/remote.git" cat-file -e main:memory/e2e-fruit.md'
ms B -- pull > "$T/out" 2>&1; check "B pull exits 0" '[ $? = 0 ]'
SHA=$(sha A memory/e2e-fruit.md)
check "B retrieves A's record with tag @ $SHA" 'has_tag B "what is my favourite fruit" "[silex-memory memory/e2e-fruit @ $SHA · source: machine-a e2e]"'
check "A's own index carries the committed sha after publish" 'has_tag A "what is my favourite fruit" "[silex-memory memory/e2e-fruit @ $SHA"'

echo "== S0 the absence checks can fail (A has an index now)"
check "lacks_tag fails when retrieval is broken" '! RETRIEVE_EMBED=$DEAD_EMBED lacks_tag A "anything" "[silex-memory memory/none"'
check "has_tag fails for a tag that is not there" '! has_tag A "anything" "[silex-memory memory/none"'

echo "== S2 conflict"
echo "Fig is my favourite fruit." | ms A -- remember memory/e2e-fruit --description "Favourite fruit" --source "machine-a e2e" > /dev/null 2>&1
ms A -- publish --yes > /dev/null 2>&1
echo "Plum is my favourite fruit." | ms B -- remember memory/e2e-fruit --description "Favourite fruit" --source "machine-b e2e" > /dev/null 2>&1
B_TARGET=$(current B)
ms B -- publish --yes > "$T/out" 2>&1; rc=$?
check "B publish of a conflicting edit exits 3" '[ $rc = 3 ]'
check "the conflict names memory/e2e-fruit" 'grep -q "memory/e2e-fruit" "$T/out"'
check "remote keeps A's version" 'git -C "$T/remote.git" show main:memory/e2e-fruit.md | grep -q Fig'
check "B keeps its own version, committed locally" 'git -C "$T/B" show HEAD:memory/e2e-fruit.md | grep -q Plum && grep -q Plum "$T/B/memory/e2e-fruit.md"'
check "B has no merge in progress" '[ ! -e "$T/B/.git/MERGE_HEAD" ]'
check "B index unchanged by the failed publish" '[ "$(current B)" = "$B_TARGET" ]'
git -C "$T/B" reset -q --hard origin/main && ms B -- pull > /dev/null 2>&1

echo "== S3 forget propagates"
ms A -- forget memory/e2e-fruit > /dev/null 2>&1; ms A -- publish --yes > /dev/null 2>&1
ms B -- pull > /dev/null 2>&1; check "B pull exits 0" '[ $? = 0 ]'
check "B no longer retrieves the forgotten record" 'lacks_tag B "what is my favourite fruit" "[silex-memory memory/e2e-fruit"'

echo "== S4 offline"
B_TARGET=$(current B)
git -C "$T/B" remote set-url origin "$T/missing.git"
ms B -- pull > "$T/out" 2>&1; rc=$?
check "B pull offline exits 4" '[ $rc = 4 ]'
check "offline pull prints OFFLINE" 'grep -q "OFFLINE: using index from" "$T/out"'
check "B index unchanged while offline" '[ "$(current B)" = "$B_TARGET" ]'
git -C "$T/B" remote set-url origin "$T/remote.git"

echo "== S5 failures converge"
echo "Oolong is my favourite tea." | ms A -- remember memory/e2e-tea --description "Favourite tea" --source "machine-a e2e" > /dev/null 2>&1
# A second record, so the rebuild after forget has something to embed (an empty index needs no embeddings).
echo "Espresso is my favourite coffee." | ms A -- remember memory/e2e-coffee --description "Favourite coffee" --source "machine-a e2e" > /dev/null 2>&1
ms A "$DEAD_EMBED" -- forget memory/e2e-tea > "$T/out" 2>&1; rc=$?
check "forget with embeddings down exits 5" '[ $rc = 5 ]'
check "the file stays deleted" '[ ! -e "$T/A/memory/e2e-tea.md" ]'
check "STALE is shown" 'grep -q "^STALE:" "$T/out"'
check "the last-good index still lists it" 'indexed A memory e2e-tea'
ms A -- forget memory/e2e-tea > /dev/null 2>&1; rc=$?
check "rerun forget converges (exit 0)" '[ $rc = 0 ] && ! indexed A memory e2e-tea'
echo "Darjeeling is my favourite tea." | ms A -- remember memory/e2e-tea2 --description "Favourite tea" --source "machine-a e2e" > /dev/null 2>&1
ms A -- publish --yes > /dev/null 2>&1
ms B "$DEAD_EMBED" -- pull > "$T/out" 2>&1; rc=$?
check "pull with embeddings down exits 5 after merging" '[ $rc = 5 ] && git -C "$T/B" cat-file -e HEAD:memory/e2e-tea2.md'
check "pull failure shows STALE" 'grep -q "^STALE:" "$T/out"'
ms B -- pull > /dev/null 2>&1; rc=$?
check "rerun pull converges" '[ $rc = 0 ] && has_tag B "favourite tea" "[silex-memory memory/e2e-tea2"'

echo "== S6 crashes converge"
config_env A "$GOOD_EMBED"
echo "Kyoto is my favourite city." | (cd "$T/A" && HOME="$T/A-home" MEMU_BASE_URL=$GOOD_EMBED MEMSYNC_CRASH_AT=after-source-write \
  python3 -m memsync remember memory/e2e-city --description "Favourite city" --source "machine-a e2e") > /dev/null 2>&1; rc=$?
check "remember killed after the source write (137)" '[ $rc = 137 ] && [ -e "$T/A/memory/e2e-city.md" ] && ! indexed A memory e2e-city'
echo "Kyoto is my favourite city." | ms A -- remember memory/e2e-city --description "Favourite city" --source "machine-a e2e" > /dev/null 2>&1
check "rerun remember converges and retrieves" 'has_tag A "favourite city" "[silex-memory memory/e2e-city"'
(cd "$T/A" && HOME="$T/A-home" MEMU_BASE_URL=$GOOD_EMBED MEMSYNC_CRASH_AT=after-source-write python3 -m memsync forget memory/e2e-city) > /dev/null 2>&1; rc=$?
check "forget killed after the source write (137)" '[ $rc = 137 ] && [ ! -e "$T/A/memory/e2e-city.md" ] && indexed A memory e2e-city'
ms A -- forget memory/e2e-city > /dev/null 2>&1; rc=$?
check "rerun forget converges" '[ $rc = 0 ] && lacks_tag A "favourite city" "[silex-memory memory/e2e-city"'
echo "Green tea." | ms A -- remember memory/e2e-tea2 --description "Favourite tea" --source "machine-a e2e" > /dev/null 2>&1
ms A -- publish --yes > /dev/null 2>&1
printf -- '---\ndescription: Favourite tea\nsource: machine-b e2e\n---\nBlack tea.\n' > "$T/B/memory/e2e-tea2.md"
git -C "$T/B" commit -q -am "local edit"; git -C "$T/B" fetch -q origin; git -C "$T/B" merge origin/main > /dev/null 2>&1
B_TARGET=$(current B); REMOTE_HEAD=$(git -C "$T/remote.git" rev-parse main)
ms B -- rebuild > "$T/out" 2>&1; r1=$?
echo "Mid." | ms B -- remember memory/e2e-mid --description "Mid merge" --source "machine-b e2e" > /dev/null 2>&1; r2=$?
ms B -- publish --yes > /dev/null 2>&1; r3=$?
check "mid-merge: rebuild, remember and publish exit 3" '[ $r1 = 3 ] && [ $r2 = 3 ] && [ $r3 = 3 ]'
check "mid-merge: index and remote unchanged, merge still in progress" '[ "$(current B)" = "$B_TARGET" ] && [ "$(git -C "$T/remote.git" rev-parse main)" = "$REMOTE_HEAD" ] && [ -e "$T/B/.git/MERGE_HEAD" ] && [ ! -e "$T/B/memory/e2e-mid.md" ]'
git -C "$T/B" merge --abort
ms B -- pull > "$T/out" 2>&1; rc=$?
check "after merge --abort, pull reports the conflict cleanly (exit 3)" '[ $rc = 3 ] && [ ! -e "$T/B/.git/MERGE_HEAD" ]'
git -C "$T/B" reset -q --hard origin/main && ms B -- pull > /dev/null 2>&1

echo "== S7 reruns change nothing"
ms A -- rebuild > /dev/null 2>&1; A_TARGET=$(current A); A_HEAD=$(git -C "$T/A" rev-parse HEAD)
ms A -- rebuild > "$T/out" 2>&1
check "rebuild rerun is a no-op" '[ "$(current A)" = "$A_TARGET" ] && grep -q "index up to date" "$T/out"'
ms A -- pull > /dev/null 2>&1; ms A -- publish --yes > /dev/null 2>&1
check "pull and publish with nothing new change nothing" '[ "$(current A)" = "$A_TARGET" ] && [ "$(git -C "$T/A" rev-parse HEAD)" = "$A_HEAD" ]'
ms A -- status > "$T/out" 2>&1
check "status works without the lock and reports the index" 'grep -q "^current:" "$T/out"'

[ $fail = 0 ] && echo "e2e_two_machines: ALL PASS" || echo "e2e_two_machines: FAILURES"
exit $fail
