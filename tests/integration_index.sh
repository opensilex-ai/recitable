#!/usr/bin/env bash
# Integration: real memU and Ollama against a temp HOME, state dir and repo; never ~/.memu.
# Prints PASS/FAIL per check and exits nonzero on any failure.
set -uo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
export PYTHONPATH="$ROOT"

TOOL_DIR="$(uv tool dir 2>/dev/null)/memu-cli/bin"
if [ ! -x "$TOOL_DIR/memu" ]; then
  TOOL_DIR="$(cd "$(dirname "$(command -v memu)")" && pwd)"
fi
MEMU="$TOOL_DIR/memu"
MEMU_CLAUDE="$TOOL_DIR/memu-claude-code"

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
REPO="$TMP/repo"
STATE="$TMP/state"

export HOME="$TMP/home"
mkdir -p "$HOME"
export MEMU_MEMORY_MODE=local
export MEMU_EMBED_PROVIDER=openai
export MEMU_BASE_URL=http://localhost:11434/v1
export MEMU_EMBED_MODEL=nomic-embed-text
export MEMU_API_KEY=local
export MEMU_CONFIG_ENV="$HOME/.memu/config.env"
unset MEMSYNC_CRASH_AT

fail=0
pass() { printf 'PASS %s\n' "$*"; }
nope() { printf 'FAIL %s\n' "$*"; fail=1; }

write_record() {
  mkdir -p "$REPO/memory"
  printf -- '---\ndescription: %s record\nsource: integration\n---\n%s\n' "$1" "$2" >"$REPO/memory/$1.md"
}

rebuild() {
  python3 - "$REPO" "$STATE" "$MEMU" "${1:-}" <<'PY'
import os
import sys
from pathlib import Path
from memsync import MemsyncError, index

if sys.argv[4]:
    os.environ["MEMU_BASE_URL"] = sys.argv[4]
try:
    result = index.rebuild(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
except MemsyncError as error:
    print(f"memsync: {error}", file=sys.stderr)
    raise SystemExit(error.code)
print("SKIPPED" if result.skipped else f"BUILT {result.generation.name}")
PY
}

retrieve() {
  MEMU_DB="$STATE/current/memu.sqlite3" "$MEMU_CLAUDE" retrieve "$1"
}

# Every record's provenance tag in one generation, so a retrieval's tags can be matched to one of them.
dump_tags() {
  python3 - "$STATE/current/memu.sqlite3" "$TMP/tags-$1.json" <<'PY'
import json
import sqlite3
import sys

conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
tags = {}
for name, description in conn.execute("SELECT name, description FROM memu_recall_files"):
    if "@ " in description and " · " in description:
        tags[name] = description.rsplit("@ ", 1)[1].split(" · ", 1)[0]
json.dump(tags, open(sys.argv[2], "w"))
PY
}

if [ ! -x "$MEMU" ] || [ ! -x "$MEMU_CLAUDE" ]; then
  nope "memu binaries under $TOOL_DIR"
  exit 1
fi

git init -q -b main "$REPO"
git -C "$REPO" config user.email integration@example.com
git -C "$REPO" config user.name integration
write_record fruit "Persimmon."
write_record fig "Black fig."
write_record tea "Oolong."
git -C "$REPO" add -A
git -C "$REPO" commit -qm seed

# 1. three records build and retrieve.
if rebuild >"$TMP/rebuild.out" 2>"$TMP/rebuild.err" && [ -L "$STATE/current" ]; then
  pass "rebuild with 3 records"
  dump_tags 0
else
  nope "rebuild with 3 records: $(cat "$TMP/rebuild.err")"
  exit 1
fi
if retrieve "favourite fruit" >"$TMP/first.json" 2>"$TMP/first.err" && grep -q "Persimmon" "$TMP/first.json"; then
  pass "retrieve finds the seeded record"
else
  nope "retrieve finds the seeded record: $(cat "$TMP/first.err")"
fi

# 2. a dead embedding port fails with exit 5 and leaves current alone (content must differ, or rebuild skips first).
write_record fruit "Persimmon, dead port probe."
git -C "$REPO" commit -qam "dead port probe"
before=$(readlink "$STATE/current")
rebuild "http://127.0.0.1:9/v1" >"$TMP/dead.out" 2>"$TMP/dead.err"
code=$?
after=$(readlink "$STATE/current")
if [ "$code" -eq 5 ] && [ "$before" = "$after" ]; then
  pass "dead embedding port exits 5 and leaves current"
else
  nope "dead embedding port: exit $code, current $before -> $after, $(cat "$TMP/dead.err")"
fi

# 3. retrievals while five rebuilds change content: every one sees one generation's tags.
mkdir -p "$TMP/hits"
(
  for i in $(seq 1 15); do
    retrieve "fruit" >"$TMP/hits/$i.json" 2>"$TMP/hits/$i.err"
    echo $? >"$TMP/hits/$i.rc"
  done
) &
loop=$!
built=1
for n in 1 2 3 4 5; do
  write_record fruit "Persimmon, revision $n."
  git -C "$REPO" commit -qam "revision $n"
  if rebuild >/dev/null 2>"$TMP/rebuild-$n.err"; then
    dump_tags "$n"
  else
    nope "rebuild during the retrieval loop ($n): $(cat "$TMP/rebuild-$n.err")"
    built=0
    break
  fi
done
wait "$loop"
if [ "$built" -eq 1 ]; then
  pass "five rebuilds with changed content"
fi
python3 - "$TMP" "$(ls "$TMP"/hits/*.json 2>/dev/null | wc -l | tr -d ' ')" <<'PY'
import glob
import json
import re
import sys

tmp, expected = sys.argv[1], int(sys.argv[2])
generations = [json.load(open(path)) for path in sorted(glob.glob(f"{tmp}/tags-*.json"))]
checked = 0
bad = 0
for path in sorted(glob.glob(f"{tmp}/hits/*.json"), key=lambda p: int(re.search(r"(\d+)\.json$", p).group(1))):
    name = path.rsplit("/", 1)[-1]
    rc_path = path.replace(".json", ".rc")
    try:
        rc = int(open(rc_path).read().strip())
    except OSError:
        continue
    try:
        payload = json.load(open(path))
    except ValueError:
        rc = rc or 1
        payload = {}
    pairs = set()
    hits = payload.get("hits") or []
    for hit in hits:
        found = re.search(r"silex-memory memory/(\S+) @ (\S+)", hit.get("description") or "")
        if found:
            pairs.add((found.group(1), found.group(2)))
    checked += 1
    ok = rc == 0 and hits and pairs
    if ok:
        ok = any(all(gen.get(record) == rev for record, rev in pairs) for gen in generations)
    if not ok:
        bad += 1
        print(f"  {name}: rc={rc} hits={len(hits)} tags={sorted(pairs)}")
print(f"checked {checked} of {expected} retrievals; {bad} did not match a single generation")
raise SystemExit(0 if checked and not bad else 1)
PY
if [ $? -eq 0 ]; then
  pass "every retrieval during the swaps carries one generation's tags"
else
  nope "a retrieval during the swaps mixed generations or failed"
fi

# 4. a retrieval paused while it holds the live database open survives three swaps.
# Its embedding call goes through a proxy that waits 3 s; memU opens the store before embedding
# (memu/app/agentic.py progressive_retrieve), so lsof can see the real memU process holding the file.
python3 "$(dirname "$0")/slow_embed_proxy.py" "$TMP/slow.port" 3 & slow_pid=$!
for _ in $(seq 50); do [ -s "$TMP/slow.port" ] && break; sleep 0.1; done
old_gen=$(cd "$STATE" && cd "$(readlink current)" && pwd -P)
MEMU_DB="$STATE/current/memu.sqlite3" MEMU_BASE_URL="http://127.0.0.1:$(cat "$TMP/slow.port")/v1" \
  "$MEMU_CLAUDE" retrieve "fruit" >"$TMP/paused.json" 2>"$TMP/paused.err" &
pid=$!
held=""
for _ in $(seq 40); do
  held=$(lsof -p "$pid" -Fn 2>/dev/null | sed -n 's/^n//p' | grep '/memu.sqlite3$' | head -1)
  [ -n "$held" ] && break
  sleep 0.05
done
if [ -n "$held" ] && [ "$(dirname "$held")" = "$old_gen" ] && kill -STOP "$pid" 2>/dev/null; then
  for n in 6 7 8; do
    write_record fruit "Persimmon, revision $n."
    git -C "$REPO" commit -qam "revision $n"
    if ! rebuild >/dev/null 2>"$TMP/rebuild-$n.err"; then
      nope "rebuild while a retrieval is paused ($n): $(cat "$TMP/rebuild-$n.err")"
      break
    fi
  done
  swapped=$(cd "$STATE" && cd "$(readlink current)" && pwd -P)
  kill -CONT "$pid" 2>/dev/null
  wait "$pid"
  code=$?
  if [ "$code" -eq 0 ] && [ "$swapped" != "$old_gen" ] && [ -d "$old_gen" ] \
     && python3 -c 'import json,sys;h=json.load(open(sys.argv[1]))["hits"];sys.exit(0 if h else 1)' "$TMP/paused.json"; then
    pass "memU process $pid paused while holding $(basename "$old_gen")/memu.sqlite3, resumed after 3 swaps: exit 0 with hits"
  else
    nope "paused retrieval: exit $code, swapped=$swapped, hits: $(head -c 200 "$TMP/paused.json") $(cat "$TMP/paused.err")"
  fi
else
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
  nope "never saw memU process $pid holding the live generation's memu.sqlite3 (saw: ${held:-nothing})"
fi
kill "$slow_pid" 2>/dev/null; wait "$slow_pid" 2>/dev/null

# 5. report one generation's size.
current=$(readlink "$STATE/current")
size=$(python3 -c 'import os,sys; print(os.path.getsize(sys.argv[1]))' "$STATE/$current/memu.sqlite3")
if [ "${size:-0}" -gt 0 ]; then
  pass "generation memu.sqlite3 is $size bytes"
else
  nope "generation memu.sqlite3 size is ${size:-missing}"
fi

exit "$fail"
