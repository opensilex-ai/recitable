#!/bin/bash
# A5 T4 probe: setup --dry-run, setup and uninstall in throwaway homes. Proves every path setup changes is a listed
# registry path, and that uninstall leaves only kept entries. uv's cache and managed Pythons live in the workdir, outside
# the measured homes. Every leg but codex runs under p_fresh_home.sh's sandbox profile (writes to the real home and
# /opt/homebrew denied). The codex leg cannot: the hook's own sandbox-exec fails with "sandbox_apply: Operation not
# permitted" inside that profile, so its self-check fails. It runs unsandboxed in its throwaway home instead, and a guard
# hashes every registry path of the real home before and after it; any difference fails the leg.
# Usage: bash probes/p_uninstall_fresh.sh --workdir <new empty directory> [--break registry|codex-unlisted] [--legs a,b]
set -uo pipefail

die() { printf 'p_uninstall_fresh: %s\n' "$*" >&2; exit 2; }
usage() { die "usage: bash probes/p_uninstall_fresh.sh --workdir <new empty directory> [--break registry|codex-unlisted] [--legs base,codex,agents,partial,import-copy,staging]"; }

ORIG_ARGS=("$@")
BREAK=""
WORK=""
LEGS="base,codex,agents,partial,import-copy,staging"
while [ $# -gt 0 ]; do
  case "$1" in
    --break) [ $# -ge 2 ] || usage; BREAK=$2; shift ;;
    --workdir) [ $# -ge 2 ] || usage; WORK=$2; shift ;;
    --legs) [ $# -ge 2 ] || usage; LEGS=$2; shift ;;
    *) usage ;;
  esac
  shift
done
[ -n "$WORK" ] || usage
case "$BREAK" in ""|registry|codex-unlisted) ;; *) die "--break takes registry or codex-unlisted" ;; esac
WORK=$(python3 -I -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$WORK") || die "cannot resolve $WORK"
if [ -e "$WORK" ]; then
  [ -d "$WORK" ] || die "$WORK exists and is not a directory"
  [ -z "$(ls -A "$WORK")" ] || die "$WORK exists and is not empty"
fi
REAL_HOME=$(python3 -I -c 'import os,pwd;print(pwd.getpwuid(os.getuid()).pw_dir)') || die "cannot read the real home"
case "$REAL_HOME/" in "$WORK"/*) die "$WORK is inside the real home, which this probe denies writes to" ;; esac
SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")

PROFILE="(version 1)
(allow default)
(deny file-write* (subpath \"$REAL_HOME\") (subpath \"/opt/homebrew\"))
(deny file-read* (subpath \"$REAL_HOME/.memu\") (subpath \"$REAL_HOME/.claude\") (subpath \"$REAL_HOME/.codex\")
                 (subpath \"$REAL_HOME/.ssh\") (subpath \"$REAL_HOME/.config\") (subpath \"$REAL_HOME/Library/Keychains\"))"

REPO=$(cd "$(dirname "$0")/.." && pwd)
BASE_PATH=/opt/homebrew/bin:/usr/bin:/bin
mkdir -p "$WORK/logs" "$WORK/homes" "$WORK/tools" "$WORK/git-home" "$WORK/uv-cache" "$WORK/uv-python" || die "cannot create $WORK"

p_git() { env -i PATH="$BASE_PATH" HOME="$WORK/git-home" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git "$@"; }

make_copy() {
  local dir=$1
  mkdir -p "$dir" || return 1
  p_git -C "$REPO" archive HEAD .gitignore memsync | tar -x -C "$dir" || return 1
  if [ "$BREAK" = registry ]; then
    python3 -I - "$dir/memsync/footprint.py" <<'PY' || return 1
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '"index": [s / "gen", s / "current"]'
if text.count(old) != 1:
    sys.exit(1)
open(path, "w", encoding="utf-8").write(text.replace(old, '"index": [s / "current"]'))
PY
  fi
  p_git -C "$dir" init -q -b main && p_git -C "$dir" add -A \
    && p_git -c user.name=p_uninstall -c user.email=p_uninstall@localhost -C "$dir" commit -q -m "tool copy"
}

TOOL="$WORK/tools/tool"
make_copy "$TOOL" || die "cannot build the tool copy from HEAD"
printf 'tool copy of %s at %s%s\n' "$REPO" "$(p_git -C "$REPO" rev-parse --short HEAD)" "${BREAK:+ (break: $BREAK)}"

cat > "$WORK/driver.py" <<'PY'
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

WORK, TOOL, BREAK, LEGS = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4].split(",")
BASE_PATH = "/opt/homebrew/bin:/usr/bin:/bin"
FAILED = []
LINE = re.compile(r"^(create|change|already|trash|maybe \(.*?\)|skip \(.*?\)) (\S+) (/\S+)")
CODEX_ALLOW = ("tmp", ".tmp", "installation_id", "skills", "skills/.system", ".sandbox_migration", "shell_snapshots")
CODEX_SQLITE = re.compile(r"^[a-z]+_\d+\.sqlite(-shm|-wal)?$")


class Home:
    def __init__(self, name: str, codex: bool = False):
        self.root = WORK / "homes" / name
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        for d in (self.home / "tmp", self.bin):
            d.mkdir(parents=True)
        if codex:
            (self.home / ".codex").mkdir()
            (self.home / ".codex" / "config.toml").write_text("[features]\nhooks = true\n")
        self.log = WORK / "logs" / f"{name}.log"

    def env(self, **extra) -> dict:
        return {"PATH": BASE_PATH, "HOME": str(self.home), "TMPDIR": str(self.home / "tmp"), "LANG": "en_US.UTF-8",
                "UV_CACHE_DIR": str(WORK / "uv-cache"), "UV_PYTHON_INSTALL_DIR": str(WORK / "uv-python"),
                "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "SILEX_MEMORY_BIN_DIR": str(self.bin), **extra}

    def run(self, argv: list, **extra) -> subprocess.CompletedProcess:
        proc = subprocess.run(argv, cwd=TOOL, env=self.env(**extra), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=3600)
        with open(self.log, "a", encoding="utf-8") as log:
            log.write(f"== {' '.join(map(str, argv))} (exit {proc.returncode})\n{proc.stdout}{proc.stderr}\n")
        return proc

    def memsync(self, *args, **extra) -> subprocess.CompletedProcess:
        return self.run(["python3", "-m", "memsync", *args], **extra)

    def roots(self) -> list[Path]:
        return [self.home, self.bin]

    def snapshot(self) -> dict:
        found = {}
        for root in self.roots():
            for dirpath, dirnames, filenames in os.walk(root):
                here = Path(dirpath)
                if here == self.home / "tmp":
                    dirnames[:] = []
                    continue
                for name in dirnames + filenames:
                    p = here / name
                    st = p.lstat()
                    if p.is_symlink():
                        found[p] = ("link", os.readlink(p))
                    elif p.is_dir():
                        found[p] = ("dir", oct(st.st_mode & 0o7777))
                    else:
                        found[p] = ("file", oct(st.st_mode & 0o7777), hashlib.sha256(p.read_bytes()).hexdigest())
        return found

    def allowed(self, p: Path) -> bool:
        codex = self.home / ".codex"
        if p == self.home / ".zsh_history" or p.name.startswith(".zcompdump") and p.parent == self.home:
            return True
        if codex not in p.parents:
            return False
        rel = p.relative_to(codex).as_posix()
        top = rel.split("/")[0]
        if rel in CODEX_ALLOW or top in ("tmp", ".tmp", "shell_snapshots") or rel.startswith("skills/.system/") or CODEX_SQLITE.match(rel):
            return True
        return False


def changed(a: dict, b: dict) -> set:
    return {p for p in set(a) | set(b) if a.get(p) != b.get(p)}


def listed_paths(output: str) -> dict:
    out = {}
    for line in output.splitlines():
        m = LINE.match(line)
        if m:
            out[Path(m.group(3))] = (m.group(1), m.group(2))
    return out


def as_patterns(listed) -> set:
    """Listed paths, with the backup stamp placeholder as a glob."""
    return {Path(str(p).replace("YYYYMMDDTHHMMSSZ", "*")) for p in listed}


def uncovered(paths: set, cover: set, snap: dict) -> list[Path]:
    """Changed paths no listed path covers. A directory counts as listed only when it has changed paths beneath it
    and every non-directory among them is covered; an empty new directory is not excused."""
    import fnmatch
    def covered(p: Path) -> bool:
        return any(p == c or c in p.parents or ("*" in c.name and p.parent == c.parent and fnmatch.fnmatchcase(p.name, c.name)) for c in cover)
    left = {p for p in paths if not covered(p)}
    bad_files = {p for p in left if snap.get(p, ("",))[0] != "dir"}
    bad_dirs = {d for d in left - bad_files if not any(d in q.parents for q in paths) or any(d in q.parents for q in bad_files)}
    return sorted(bad_files | bad_dirs)


def same_toml(before: str | None, path: Path) -> bool:
    """config.toml after uninstall may keep an empty [hooks] header (plan: Codex removal); compare it as TOML."""
    import tomllib
    if before is None or not path.is_file():
        return False
    def norm(text):
        data = tomllib.loads(text)
        if data.get("hooks") == {}:
            del data["hooks"]
        return data
    return norm(before) == norm(path.read_text())


def keep_paths(h: Home) -> set:
    proc = h.run(["python3", "-c", "import json; from memsync import footprint as f; ctx=f.context(); "
                  "print(json.dumps([str(p) for e in f.ENTRIES if e.disposition == 'keep' for p in f.paths(e, ctx)]))"])
    return {Path(p) for p in json.loads(proc.stdout or "[]")}


class Check:
    def __init__(self, leg: str):
        self.leg, self.problems = leg, []

    def need(self, ok: bool, what: str):
        if not ok:
            self.problems.append(what)
        return ok


def full_cycle(h: Home, c: Check, flags=()):
    config = h.home / ".codex" / "config.toml"
    config_before = config.read_text() if config.is_file() else None
    s0 = h.snapshot()
    dry = h.memsync("setup", "--dry-run", *flags)
    c.need(dry.returncode == 0, f"setup --dry-run exited {dry.returncode}")
    s1 = h.snapshot()
    c.need(not changed(s0, s1), f"setup --dry-run changed {sorted(map(str, changed(s0, s1)))[:5]}")
    listed = listed_paths(dry.stdout)
    c.need(bool(listed), "setup --dry-run listed no paths")
    setup = h.memsync("setup", *flags)
    if not c.need(setup.returncode == 0, f"setup exited {setup.returncode}"):
        return None
    if BREAK == "codex-unlisted" and (h.home / ".codex").is_dir():
        (h.home / ".codex" / "silex-memory-unlisted").write_text("standing in for an installer file with no row\n")
    s2 = h.snapshot()
    diff = {p for p in changed(s0, s2) if not h.allowed(p)}
    for p in uncovered(diff, as_patterns(listed), s2):
        c.need(False, f"unlisted path {p}")
    for p, (verb, ident) in listed.items():
        if verb == "create":
            c.need(p in s2, f"listed create {ident} {p} does not exist after setup")
    preview = h.memsync("uninstall")
    c.need(preview.returncode == 0, f"uninstall (preview) exited {preview.returncode}")
    s3 = h.snapshot()
    c.need(not {p for p in changed(s2, s3) if not h.allowed(p)}, "uninstall without --yes changed the home")
    gone = h.memsync("uninstall", "--yes")
    c.need(gone.returncode == 0, f"uninstall --yes exited {gone.returncode}")
    c.need("PASS uninstall: nothing removable of ours remains" in gone.stdout, "uninstall --yes printed no PASS line")
    s4 = h.snapshot()
    kept = keep_paths(h)
    left = {p for p in changed(s0, s4) if not h.allowed(p) and not (p == config and same_toml(config_before, config))}
    for p in uncovered(left, kept, s4):
        c.need(False, f"after uninstall, {p} differs from the first snapshot and is no kept entry")
    again = h.memsync("uninstall", "--yes")
    c.need(again.returncode == 0, f"second uninstall --yes exited {again.returncode}")
    s5 = h.snapshot()
    c.need(not {p for p in changed(s4, s5) if not h.allowed(p)}, f"second uninstall changed {sorted(map(str, changed(s4, s5)))[:5]}")
    c.need(not any(line.startswith("removed ") for line in again.stdout.splitlines()), "second uninstall removed something")
    re_setup = h.memsync("setup", *flags)
    c.need(re_setup.returncode == 0, f"setup after uninstall exited {re_setup.returncode}")
    return gone


def leg_base():
    c = Check("base")
    full_cycle(Home("base"), c)
    return c


def real_home_fingerprint() -> dict:
    """Hashes of every registry path of the real home (the hook's runtime sessions/ and tmp/ excluded): the guard that
    stands in for the sandbox around the unsandboxed codex leg."""
    real = os.environ["REAL_HOME"]
    env = {"PATH": BASE_PATH, "HOME": real, "LANG": "en_US.UTF-8"}
    proc = subprocess.run(["python3", "-I", "-c", "import json, sys; sys.path.insert(0, '.'); from memsync import footprint as f; "
                           "ctx = f.context(); print(json.dumps([str(p) for e in f.ENTRIES if e.disposition == 'remove' or e.id == 'memu-config' for p in f.paths(e, ctx)]))"],
                          cwd=TOOL, env=env, capture_output=True, text=True)
    out = {}
    for name in json.loads(proc.stdout or "[]"):
        root = Path(name)
        for p in [root] + (sorted(root.rglob("*")) if root.is_dir() and not root.is_symlink() else []):
            rel = p.relative_to(root).parts if p != root else ()
            if rel[:1] in (("sessions",), ("tmp",)):
                continue
            if p.is_symlink():
                out[str(p)] = "link:" + os.readlink(p)
            elif p.is_file():
                out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
            elif p.is_dir():
                out[str(p)] = "dir"
    return out


def leg_codex():
    c = Check("codex")
    before = real_home_fingerprint()
    c.need(bool(before), "could not fingerprint the real home's registry paths")
    h = Home("codex", codex=True)
    gone = full_cycle(h, c)
    if gone is not None:
        c.need("removed codex-entry" in gone.stdout, "uninstall did not report removing codex-entry")
    after = real_home_fingerprint()
    moved = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    c.need(not moved, f"the unsandboxed leg changed real-home paths: {moved[:5]}")
    return c


RECORDER = """#!/bin/bash
printf "%s\\n" "$*" >> "$RECORD"
if [ "$1" = print ]; then printf 'Could not find service "%s" in domain for user gui: 501\\n' "${2##*/}" >&2; exit 113; fi
"""


def leg_agents():
    c = Check("agents")
    h = Home("agents")
    if not c.need(h.memsync("setup").returncode == 0, "base setup failed"):
        return c
    recorder = h.root / "launchctl"
    recorder.write_text(RECORDER)
    recorder.chmod(0o755)
    record = h.root / "launchctl.log"
    venv_python = subprocess.run(["uv", "tool", "dir"], env=h.env(), capture_output=True, text=True).stdout.strip() + "/memu-cli/bin/python"
    store = json.loads((h.home / ".memu/silex/store.json").read_text())["path"]
    review = h.home / ".memu/silex/review"
    review.mkdir(parents=True, exist_ok=True)
    (review / "config.json").write_text(json.dumps({"app_id": "cli_probe", "open_id": "ou_probe", "repo": store}))
    a0 = h.snapshot()
    extra = {"SILEX_MEMORY_LAUNCHCTL": str(recorder), "RECORD": str(record)}
    for script in ("install_capture_agent.py", "install_review_agents.py"):
        proc = h.run(["python3", f"memsync/bin/{script}", "--interpreter", venv_python], **extra)
        c.need(proc.returncode == 0, f"{script} exited {proc.returncode}")
    a1 = h.snapshot()
    dry = h.memsync("setup", "--dry-run", "--capture", "--review")
    listed = listed_paths(dry.stdout)
    for p in uncovered({p for p in changed(a0, a1) if not h.allowed(p)}, as_patterns(listed), a1):
        c.need(False, f"unlisted agent path {p}")
    gone = h.memsync("uninstall", "--yes", **extra)
    c.need(gone.returncode == 0, f"uninstall --yes exited {gone.returncode}")
    c.need("PASS uninstall" in gone.stdout, "no PASS line")
    for sub in ("capture/agent", "review/agent", "review/venv"):
        c.need(not (h.home / ".memu/silex" / sub).exists(), f"{sub} survived")
    plists = h.home / "Library/LaunchAgents"
    c.need(not plists.exists() or not any(plists.glob("ai.opensilex.silex-memory.*.plist")), "a plist survived")
    calls = record.read_text().splitlines() if record.exists() else []
    for label in ("capture", "review-daily", "review-listener"):
        c.need(any(line.startswith("print ") and line.endswith(f"ai.opensilex.silex-memory.{label}") for line in calls), f"no verified unload of {label}")
    return c


def leg_partial():
    c = Check("partial")
    h = Home("partial")
    claude = h.home / ".claude" / "CLAUDE.md"
    claude.parent.mkdir()
    claude.write_text("mine\n<!-- silex-memory:begin -->\n<!-- silex-memory:begin -->\n")
    setup = h.memsync("setup")
    c.need(setup.returncode != 0, "setup did not stop at the malformed block")
    c.need(not (h.home / ".memu/silex/store.json").exists(), "setup reached init")
    gone = h.memsync("uninstall", "--yes")
    c.need(gone.returncode == 1, f"uninstall --yes exited {gone.returncode}, wanted 1")
    c.need("FAIL claude-block" in gone.stdout + gone.stderr, "no FAIL claude-block line")
    pth = list((h.home / ".local/share/uv/tools/memu-cli/lib").glob("python3.*/site-packages/memu_offline.pth"))
    c.need(not pth, "the receipt-listed .pth survived")
    claude.write_text("mine\n")
    again = h.memsync("uninstall", "--yes")
    c.need(again.returncode == 0 and "PASS uninstall" in again.stdout, f"rerun after the fix exited {again.returncode}")
    c.need(not (h.home / ".memu/silex/store.json").exists(), "a store pointer appeared")
    return c


def leg_import_copy():
    c = Check("import-copy")
    h = Home("import-copy")
    copy = h.home / ".agents/skills/memu-retrieve"
    copy.mkdir(parents=True)
    (copy / "SKILL.md").write_text("---\nname: memu-retrieve\n---\nsomething else entirely\n")
    setup = h.memsync("setup")
    c.need(setup.returncode != 0, "setup did not stop at the foreign import copy")
    c.need((h.home / ".memu/silex/store.json").exists(), "setup stopped before init")
    gone = h.memsync("uninstall", "--yes")
    c.need(gone.returncode == 0 and "PASS uninstall" in gone.stdout, f"uninstall --yes exited {gone.returncode}")
    c.need(copy.is_dir(), "the foreign copy was touched")
    return c


def leg_staging():
    c = Check("staging")
    h = Home("staging")
    target = h.home / "custom-store"
    setup = h.memsync("setup", "--store", str(target), MEMSYNC_CRASH_AT="init-after-stage")
    c.need(setup.returncode != 0, "setup did not crash at init-after-stage")
    staged = sorted(h.home.glob("custom-store.tmp-*"))
    if not c.need(len(staged) == 1, f"found {len(staged)} staged clones"):
        return c
    before = {p: v for p, v in h.snapshot().items() if staged[0] == p or staged[0] in p.parents}
    gone = h.memsync("uninstall", "--yes")
    c.need(gone.returncode == 0 and "PASS uninstall" in gone.stdout, f"uninstall --yes exited {gone.returncode}")
    after = {p: v for p, v in h.snapshot().items() if staged[0] == p or staged[0] in p.parents}
    c.need(before == after, "the staged clone changed")
    c.need("init --store" in gone.stdout, "no staging caveat line")
    return c


LEG_FUNCS = {"base": leg_base, "codex": leg_codex, "agents": leg_agents, "partial": leg_partial,
             "import-copy": leg_import_copy, "staging": leg_staging}
for name in LEGS:
    check = LEG_FUNCS[name]()
    if check.problems:
        FAILED.append(name)
        print(f"FAIL {name}: " + "; ".join(check.problems[:8]))
    else:
        print(f"PASS {name}")
sys.exit(1 if FAILED else 0)
PY

RC=0
SANDBOXED=$(printf '%s' "$LEGS" | tr ',' '\n' | grep -vx codex | paste -sd, -)
if printf '%s' ",$LEGS," | grep -q ',codex,'; then
  env -i PATH="$BASE_PATH" HOME="$WORK/git-home" LANG=en_US.UTF-8 REAL_HOME="$REAL_HOME" \
    python3 -I "$WORK/driver.py" "$WORK" "$TOOL" "$BREAK" codex || RC=1
fi
if [ -n "$SANDBOXED" ]; then
  /usr/bin/sandbox-exec -p "$PROFILE" env -i PATH="$BASE_PATH" HOME="$WORK/git-home" LANG=en_US.UTF-8 \
    python3 -I "$WORK/driver.py" "$WORK" "$TOOL" "$BREAK" "$SANDBOXED" || RC=1
fi
[ "$RC" = 0 ] && echo "ALL PASS" || echo "FAILED"
exit "$RC"
