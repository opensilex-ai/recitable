#!/bin/bash
# C1 setup: seed the probe records, memU home/state, shim, instructions and config.
#
# Usage: setup.sh <nonce>
#
# Defaults are the real paths from the plan.  Tests set C1_ROOT and the C1_*_SOURCE
# / C1_MEMU_CLAUDE_CODE variables; C1_SETUP_FAKE=1 skips the real rebuild/smoke,
# while C1_MEMSYNC_REBUILD can substitute a synthetic rebuild command.
set -euo pipefail
umask 077

usage() {
  echo "usage: $0 <nonce>" >&2
  exit 2
}
die() {
  echo "setup: $*" >&2
  exit 1
}

[ "$#" -eq 1 ] || usage
NONCE=$1
[[ "$NONCE" =~ ^[a-z0-9]{4,16}$ ]] || die "nonce must match [a-z0-9]{4,16}"

REPO=${C1_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
ROOT=${C1_ROOT:-"$HOME/.memu/silex-c1"}
RUN="$ROOT/run-$NONCE"
CONFIG="$ROOT/claude-config"
SHIM_REAL=${C1_MEMU_CLAUDE_CODE:-$HOME/.local/bin/memu-claude-code}
CONFIG_ENV_SOURCE=${C1_CONFIG_ENV_SOURCE:-"$HOME/.memu/config.env"}
SKILL_SOURCE=${C1_SKILL_SOURCE:-"$HOME/.claude/skills/memu-retrieve/SKILL.md"}
PYTHON=${C1_PYTHON:-python3}
FAKE=${C1_SETUP_FAKE:-0}

[ -d "$REPO/memsync" ] || die "missing $REPO/memsync"
[ -f "$REPO/probes/c1/tasks.json" ] || die "missing tasks.json"
[ -f "$CONFIG_ENV_SOURCE" ] || die "missing config.env source: $CONFIG_ENV_SOURCE"
[ -f "$SKILL_SOURCE" ] || die "missing skill source: $SKILL_SOURCE"

# One shared clean-tree check and commit record.  The live setup must not copy a
# dirty checkout into the probe records repo.
PROV=$("$PYTHON" - "$REPO" <<'PY'
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "probes" / "c2"))
import common
print(json.dumps(common.git_provenance(Path(sys.argv[1]), check=True)))
PY
)
[ -n "$PROV" ] || die "no provenance"

mkdir -p "$ROOT"
ROOT=$(cd "$ROOT" && pwd)
RUN="$ROOT/run-$NONCE"
CONFIG="$ROOT/claude-config"
[ ! -e "$RUN" ] || die "run dir already exists: $RUN"
mkdir -p "$RUN"/{records,state,home/.memu,bin,work,tmp,out,retrieve,records/config}
: > "$RUN/shim.log"
: > "$RUN/hook.log"
chmod 600 "$RUN/shim.log" "$RUN/hook.log"

"$PYTHON" - "$RUN/provenance.json" "$PROV" <<'PY'
import json
import sys
from pathlib import Path
record = json.loads(sys.argv[2])
Path(sys.argv[1]).write_text(json.dumps({"version": 1, "commit": record["commit"],
                                         "code_identity": record["code_identity"]}) + "\n", encoding="utf-8")
PY
chmod 600 "$RUN/provenance.json"

CLAUDE_SOURCE=${C1_CLAUDE_BIN:-"$HOME/.local/bin/claude"}
CLAUDE_BIN=$("$PYTHON" - "$CLAUDE_SOURCE" <<'PY'
import os, sys
print(os.path.realpath(sys.argv[1]))
PY
)
[ -x "$CLAUDE_BIN" ] || die "Claude binary not found or not executable: $CLAUDE_SOURCE"
printf '%s\n' "$CLAUDE_BIN" > "$RUN/claude-bin"
chmod 600 "$RUN/claude-bin"
if [ "$FAKE" != "1" ] || [ "${C1_SKIP_CLAUDE_EXEC:-0}" != "1" ]; then
  /usr/bin/sandbox-exec -D HOME_DIR="$HOME" -D MEMU_DIR="$HOME/.memu" -D C1_DIR="$ROOT" \
    -f "$REPO/probes/c1/claude.sb" "$CLAUDE_BIN" --version >/dev/null 2>&1 \
    || die "claude.sb does not allow the resolved Claude binary: $CLAUDE_BIN"
fi

cp -R "$REPO/memsync" "$RUN/records/"
cp "$REPO/memsync/config/memu_schema.json" "$RUN/records/config/"
find "$RUN/records" -name __pycache__ -prune -exec rm -rf {} +

# The 100 records: 36 task records and 64 distractors, all nonce-substituted.
"$PYTHON" - "$NONCE" "$REPO/probes/c1/tasks.json" "$REPO/probes/c1/distractors.json" "$RUN/records/memory" <<'PY'
import json
import sys
from pathlib import Path

nonce, tasks_path, distractors_path, out = sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])


def fill(text: str) -> str:
    return text.replace("{nonce}", nonce)


records = json.loads(Path(tasks_path).read_text(encoding="utf-8"))["records"]
records += json.loads(Path(distractors_path).read_text(encoding="utf-8"))["records"]
out.mkdir(parents=True, exist_ok=True)
for record in records:
    name = f"silex-probe-c1-{nonce}-{record['key']}"
    description = fill(record["description"])
    body = fill(record["body"])
    source = f"c1-probe-{nonce}"
    text = f"---\ndescription: {description}\nsource: {source}\n---\n{body}\n"
    (out / f"{name}.md").write_text(text, encoding="utf-8")
if len(records) != 100:
    raise SystemExit(f"expected 100 records, got {len(records)}")
PY

# A committed records repo, like tests/e2e_two_machines.sh, so tags carry a revision.
GIT=(env GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git -C "$RUN/records")
"${GIT[@]}" init -q
"${GIT[@]}" add -A
"${GIT[@]}" -c user.name="C1 Probe" -c user.email="c1@example.invalid" -c commit.gpgsign=false \
  commit -qm "C1 probe $NONCE"

cp "$CONFIG_ENV_SOURCE" "$RUN/home/.memu/config.env"
chmod 600 "$RUN/home/.memu/config.env"

# The shim must exist before the smoke check.
cat > "$RUN/bin/memu-claude-code" <<SH
#!/bin/bash
set -euo pipefail
umask 077
RUN="\$(cd "\$(dirname "\$0")/.." && pwd)"
export HOME="\$RUN/home"
export MEMU_CONFIG_ENV="\$RUN/home/.memu/config.env"
export MEMU_DB="\$RUN/state/current/memu.sqlite3"
cell="\${C1_CELL:-setup}"
attempt="\${C1_ATTEMPT:-1}"
label="\$cell a\$attempt"
printf '%s %s\n' "\$label" "\$*" >> "\$RUN/shim.log"
mkdir -p "\$RUN/retrieve"
n=1
while [ -e "\$RUN/retrieve/\$cell-a\$attempt-\$\$-\$n.json" ]; do n=\$((n+1)); done
out="\$RUN/retrieve/\$cell-a\$attempt-\$\$-\$n.json"
exec > >(tee "\$out")
set +e
"$SHIM_REAL" "\$@"
rc=\$?
printf '%s rc=%s\n' "\$label" "\$rc" >> "\$RUN/shim.log"
exit "\$rc"
SH
chmod 700 "$RUN/bin/memu-claude-code"

if [ "$FAKE" != "1" ]; then
  MEMU_ENV=(env -u MEMU_MEMORY_MODE -u MEMU_EMBED_PROVIDER -u MEMU_EMBED_MODEL -u MEMU_BASE_URL
    -u MEMU_HTTP_PROXY HOME="$RUN/home" MEMSYNC_STATE="$RUN/state"
    MEMU_CONFIG_ENV="$RUN/home/.memu/config.env")
  if [ -n "${C1_MEMSYNC_MEMU:-}" ]; then
    MEMU_ENV+=(MEMSYNC_MEMU="$C1_MEMSYNC_MEMU")
  fi
  if [ -n "${C1_MEMSYNC_REBUILD:-}" ]; then
    RUN="$RUN" C1_NONCE="$NONCE" "$C1_MEMSYNC_REBUILD"
  else
    ( cd "$RUN/records" && "${MEMU_ENV[@]}" "$PYTHON" -m memsync rebuild )
  fi
  [ -f "$RUN/state/current/manifest.json" ] || die "memsync rebuild produced no manifest"
  "$PYTHON" - "$NONCE" "$RUN/state/current/manifest.json" "$RUN/records" \
    "$RUN/bin/memu-claude-code" "$RUN" "$REPO/probes/c1/tasks.json" <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path

nonce, manifest_path, records, shim, run, tasks_path = sys.argv[1:7]
manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
if len(manifest.get("records") or []) != 100:
    raise SystemExit(f"manifest has {len(manifest.get('records') or [])} records, not 100")
tasks = json.loads(Path(tasks_path).read_text(encoding="utf-8"))
for record in tasks["records"]:
    name = f"silex-probe-c1-{nonce}-{record['key']}"
    query = record["body"].replace("{nonce}", nonce)
    proc = subprocess.run([shim, "retrieve", query], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "C1_CELL": f"smoke-{record['key']}"})
    if proc.returncode != 0:
        raise SystemExit(f"smoke retrieve failed for {record['key']}")
    try:
        data = json.loads(proc.stdout)
        hits = data["hits"]
    except Exception:
        raise SystemExit(f"smoke retrieve returned no JSON for {record['key']}")
    tag = f"memory/{name}"
    if not any(tag in str(hit.get("description", "")) for hit in hits):
        raise SystemExit(f"smoke retrieve did not return {name}")
PY
  echo "setup: memsync rebuild and smoke check passed"
else
  echo "setup: fake mode; skipped memsync rebuild and smoke check"
fi

# Instructions: the probe records repo in @REPO@ and the shim as the command.
sed -e "s|@REPO@|$RUN/records|g" -e "s|memu-claude-code retrieve|$RUN/bin/memu-claude-code retrieve|g" \
  "$REPO/probes/c1/instructions-S.md" > "$RUN/instructions-S.md"
sed -e "s|@REPO@|$RUN/records|g" -e "s|memu-claude-code retrieve|$RUN/bin/memu-claude-code retrieve|g" \
  "$REPO/probes/c1/instructions-H.md" > "$RUN/instructions-H.md"
sed "s|memu-claude-code retrieve|$RUN/bin/memu-claude-code retrieve|g" \
  "$REPO/memsync/config/claude-block.md" > "$RUN/block.md"
cp "$REPO/probes/c1/push_hook.py" "$RUN/push_hook.py"
chmod 600 "$RUN/instructions-S.md" "$RUN/instructions-H.md" "$RUN/block.md" "$RUN/push_hook.py"

"$PYTHON" - "$RUN/push_hook.py" "$RUN/hook-settings.json" <<'PY'
import json
import sys
from pathlib import Path

hook, out = sys.argv[1], Path(sys.argv[2])
value = {"hooks": {"UserPromptSubmit": [{"hooks": [
    {"type": "command", "command": f"/usr/bin/python3 {hook}", "timeout": 120}]}]}}
out.write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")
PY
chmod 600 "$RUN/hook-settings.json"

# The probe Claude config.  The login state (.claude.json / token) is left alone.
mkdir -p "$CONFIG/skills/memu-retrieve"
"$PYTHON" - "$CONFIG/settings.json" <<'PY'
import json
import sys
from pathlib import Path

Path(sys.argv[1]).write_text(json.dumps({
    "autoMemoryEnabled": False,
    "hooks": {},
    "plugins": [],
}, indent=1) + "\n", encoding="utf-8")
PY
sed "s|memu-claude-code retrieve|$RUN/bin/memu-claude-code retrieve|g" \
  "$SKILL_SOURCE" > "$CONFIG/skills/memu-retrieve/SKILL.md"
grep -Fq "$RUN/bin/memu-claude-code" "$CONFIG/skills/memu-retrieve/SKILL.md" \
  || die "copied SKILL.md does not contain the shim path"
if grep -Eq '(^|[^/])memu-claude-code([[:space:]]|$)' "$CONFIG/skills/memu-retrieve/SKILL.md"; then
  die "copied SKILL.md still contains a bare memu-claude-code command"
fi
chmod 700 "$CONFIG" "$CONFIG/skills" "$CONFIG/skills/memu-retrieve"
chmod 600 "$CONFIG/settings.json" "$CONFIG/skills/memu-retrieve/SKILL.md"

/usr/bin/sandbox-exec -D HOME_DIR="$HOME" -D MEMU_DIR="$HOME/.memu" -D C1_DIR="$ROOT" \
  -f "$REPO/probes/c1/claude.sb" /usr/bin/python3 -c pass \
  || die "sandbox-exec cannot run /usr/bin/python3 under claude.sb"

echo "setup: $RUN"
