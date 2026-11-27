#!/bin/bash
# T2 probe: memU's commit/retrieve seam, its schema, and that nothing leaves the machine.
# Runs under a temp HOME with a scratch MEMU_DB, so it never touches ~/.memu or the live index.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
VENV="$(uv tool dir)/memu-cli"
BIN="$VENV/bin"
T=$(mktemp -d "${TMPDIR:-/tmp}/memu-seam-XXXXXX")
PROXY_PID=""
trap '[ -n "$PROXY_PID" ] && kill "$PROXY_PID" 2>/dev/null; rm -rf "$T"' EXIT

fail=0
check() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fail=1; fi; }

SITE=$("$VENV/bin/python" -I -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])')
check "offline .pth installed in memU's environment" 'cmp -s "$REPO/memsync/config/memu_offline.pth" "$SITE/memu_offline.pth"'

mkdir -p "$T/home"
BASE_ENV=(PATH=/usr/bin:/bin HOME="$T/home" MEMU_DB="$T/db/memu.sqlite3" MEMU_MEMORY_MODE=local
  MEMU_EMBED_PROVIDER=openai MEMU_BASE_URL=http://localhost:11434/v1 MEMU_EMBED_MODEL=nomic-embed-text MEMU_API_KEY=local)
run() { env -i "${BASE_ENV[@]}" "$@"; }

python3 "$REPO/probes/recording_proxy.py" "$T/proxy.log" "$T/proxy.port" & PROXY_PID=$!
for _ in $(seq 50); do [ -s "$T/proxy.port" ] && break; sleep 0.1; done
PORT=$(cat "$T/proxy.port")
PROXY_ENV=(HTTPS_PROXY="http://127.0.0.1:$PORT" HTTP_PROXY="http://127.0.0.1:$PORT" https_proxy="http://127.0.0.1:$PORT"
  http_proxy="http://127.0.0.1:$PORT" NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1)
proxied() { env -i "${BASE_ENV[@]}" "${PROXY_ENV[@]}" "$@"; }
: > "$T/proxy.log"

cat > "$T/payload.json" <<'EOF'
{"recall_files": [
  {"name": "fruit", "track": "memory", "description": "Favourite fruit [silex-memory memory/fruit @ abc1234 · source: probe]", "content": "Persimmon is the favourite fruit.\nIt ripens in autumn."},
  {"name": "fleet", "track": "skill", "description": "How to run the fleet [silex-memory skill/fleet @ abc1234 · source: probe]", "content": "# Steps\n1. Plan"}
]}
EOF
check "(a) memu commit accepts the payload" 'proxied "$BIN/memu" commit "$T/payload.json" > "$T/commit.out" 2>&1'
proxied "$BIN/memu-claude-code" retrieve "what fruit do I like" > "$T/retrieve.json" 2> "$T/retrieve.err"
check "(a) host retrieve returns the record with its tagged description" \
  'python3 -c "import json,sys;h=json.load(open(sys.argv[1]))[\"hits\"];sys.exit(0 if any(\"[silex-memory memory/fruit @ abc1234\" in x.get(\"description\",\"\") for x in h) else 1)" "$T/retrieve.json"'

python3 - "$T/db/memu.sqlite3" "$T/schema.json" <<'EOF'
import json, sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
cols = lambda t: [r[1] for r in db.execute(f"pragma table_info('{t}')")]
tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
schema = {
    "recall_files": {"table": "memu_recall_files", "columns": ["id", "track", "name", "description", "content"]},
    "segments": {"table": "memu_recall_file_segments", "columns": ["recall_file_id", "track", "text"]},
    "resources": {"table": "memu_resources", "columns": ["id"]},
}
for spec in schema.values():
    assert spec["table"] in tables, (spec["table"], tables)
    missing = set(spec["columns"]) - set(cols(spec["table"]))
    assert not missing, (spec["table"], missing)
segments = db.execute("select s.text from memu_recall_file_segments s join memu_recall_files f on f.id = s.recall_file_id where f.name = 'fruit' order by s.text").fetchall()
assert [s[0] for s in segments] == ["It ripens in autumn.", "Persimmon is the favourite fruit."], segments
skill = db.execute("select s.text from memu_recall_file_segments s join memu_recall_files f on f.id = s.recall_file_id where f.name = 'fleet'").fetchall()
assert [s[0] for s in skill] == ["name: fleet\ndescription: How to run the fleet [silex-memory skill/fleet @ abc1234 · source: probe]"], skill
mode = db.execute("pragma journal_mode").fetchone()[0]
schema["observed_journal_mode"] = mode
json.dump(schema, open(sys.argv[2], "w"), indent=2)
print(json.dumps(schema))
EOF
check "(b) schema has the expected tables, columns and segments" '[ -s "$T/schema.json" ]'
if [ -s "$T/schema.json" ] && ! cmp -s "$T/schema.json" "$REPO/memsync/config/memu_schema.json"; then
  cp "$T/schema.json" "$REPO/memsync/config/memu_schema.json"; echo "wrote memsync/config/memu_schema.json"
fi

proxied "$BIN/memu-claude-code" install-instruction --print --skills-dir "$T/home/.claude/skills" > "$T/print.out" 2> "$T/print.err"
proxied "$BIN/memu-claude-code" docs install > "$T/docs.out" 2> "$T/docs.err"
proxied "$BIN/memu" retrieve "fruit" > /dev/null 2>&1
proxied "$BIN/memu" list-files > /dev/null 2>&1
check "(c) zero outbound connections from commit, retrieve, list-files, install-instruction and docs" '[ ! -s "$T/proxy.log" ]'
[ -s "$T/proxy.log" ] && sed 's/^/  outbound: /' "$T/proxy.log"

env -i "${BASE_ENV[@]}" PATH=/usr/bin:/bin "$VENV/bin/python" -I -c 'import memu.hosts.instruction as i; print(i.skill_document("memu-claude-code"))' > "$T/embedded_skill.txt"
check "(e) printed skill equals memU's embedded skill document" \
  'python3 -c "import sys;sys.exit(0 if open(sys.argv[1]).read().strip() in open(sys.argv[2]).read() else 1)" "$T/embedded_skill.txt" "$T/print.out"'

: > "$T/proxy.log"
proxied MEMU_TEMPLATE_BASE_URL=https://memu.pro/sdk/instructions "$BIN/memu-claude-code" install-instruction --print > /dev/null 2>&1
check "(d) negative control: with the switch overridden the proxy records memu.pro" 'grep -q "memu.pro" "$T/proxy.log"'

check "(f) no memU entry in crontab" '! (crontab -l 2>/dev/null | grep -qi memu)'
check "(f) no memU entry in launchctl" '! (launchctl list 2>/dev/null | grep -qi memu)'

[ $fail = 0 ] && echo "p_memu_seam: ALL PASS" || echo "p_memu_seam: FAILURES"
exit $fail
