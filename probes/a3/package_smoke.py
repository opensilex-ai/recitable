"""A3 proof: build the package, install it as a newcomer would, and check every contract the layout change touched.

Usage: python3 -I probes/a3/package_smoke.py <repo> <a3-commit> [--keep]

Everything lives under one temporary directory: HOMEs, uv tool dirs, stores and state. The real HOME, ~/.memu,
~/.claude, ~/.codex and launchd are never touched (a recorder stands in for launchctl). Network: hatchling, memU's pinned
commit and the hashed lark-oapi wheels. Needs uv, git and a local Ollama with nomic-embed-text.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

BASE_COMMIT = "4178292"
PRIVATE = ("logs/", "tests/", "probes/", "docs/", "TODO.md")
RESULTS: list[str] = []


class Failed(Exception):
    pass


def check(ok: bool, what: str, detail: str = "") -> None:
    RESULTS.append(f"{'PASS' if ok else 'FAIL'} {what}")
    print(RESULTS[-1], flush=True)
    if not ok:
        raise Failed(f"{what}: {detail}"[:4000])


def run(argv, env=None, cwd="/", stdin=None, timeout=900) -> subprocess.CompletedProcess:
    return subprocess.run([str(a) for a in argv], env=env, cwd=cwd, input=stdin, capture_output=True, text=True,
                          timeout=timeout)


class Box:
    def __init__(self, root: Path, repo: Path, commit: str):
        self.root, self.repo, self.commit = root, repo, commit
        self.tools, self.bin = root / "tools", root / "bin"
        self.memu_venv = self.tools / "memu-cli"
        self.memu_python = self.memu_venv / "bin" / "python"
        self.entry = self.tools / "recitable" / "bin" / "memsync"
        self.launchctl = root / "launchctl"
        self.launchctl.write_text("#!/bin/sh\necho \"$*\" >> \"$(dirname \"$0\")/launchctl.log\"\nexit 0\n")
        self.launchctl.chmod(0o755)

    def env(self, home: Path, **extra) -> dict:
        path = f"{self.bin}:{self.memu_venv / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env = {"HOME": str(home), "PATH": path, "UV_TOOL_DIR": str(self.tools), "UV_TOOL_BIN_DIR": str(self.bin),
               "LANG": "en_US.UTF-8", "SILEX_MEMORY_LAUNCHCTL": str(self.launchctl),
               "SILEX_MEMORY_BIN_DIR": str(self.root / "linkbin"), "MEMSYNC_MEMU": str(self.memu_venv / "bin" / "memu"),
               "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        cache = os.environ.get("UV_CACHE_DIR")
        if cache:
            env["UV_CACHE_DIR"] = cache
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def home(self, name: str) -> Path:
        home = self.root / name
        home.mkdir(parents=True, exist_ok=True)
        return home

    def site(self) -> Path:
        proc = run([self.tools / "recitable" / "bin" / "python", "-I", "-c",
                    "import memsync; print(memsync.TOOL)"])
        return Path(proc.stdout.strip())


def export(box: Box, commit: str, paths: list[str], dest: Path, allowed: tuple[str, ...]) -> None:
    archive = box.root / f"{dest.name}.tar"
    with open(archive, "wb") as out:
        subprocess.run(["git", "-C", box.repo, "archive", commit, *paths], stdout=out, check=True)
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        stray = [n for n in names if not n.startswith(allowed)]
        check(not stray, f"archive {commit} {' '.join(paths)} holds only {allowed}", str(stray))
        dest.mkdir(parents=True)
        tar.extractall(dest, filter="data")


def build(box: Box) -> tuple[Path, Path]:
    src = box.root / "src"
    export(box, box.commit, ["memsync", "pyproject.toml", "README.md", "LICENSE"], src,
           ("memsync", "pyproject.toml", "README.md", "LICENSE"))
    proc = run(["uv", "build", "--out-dir", box.root / "dist"], env=box.env(box.home("home-build")), cwd=src)
    check(proc.returncode == 0, "uv build", proc.stderr)
    wheel = next((box.root / "dist").glob("*.whl"))
    sdist = next((box.root / "dist").glob("*.tar.gz"))
    names = zipfile.ZipFile(wheel).namelist() + [n.split("/", 1)[-1] for n in tarfile.open(sdist).getnames()]
    leaked = [n for n in names if n.startswith(PRIVATE)]
    check(not leaked, "(a) sdist and wheel hold no logs/, tests/, probes/, docs/ or TODO.md", str(leaked))
    check("memsync/bin/setup-machine.sh" in zipfile.ZipFile(wheel).namelist(), "(a) the wheel ships memsync/bin")
    bumped = box.root / "src-bumped"
    shutil.copytree(src, bumped)
    toml = bumped / "pyproject.toml"
    toml.write_text(toml.read_text().replace('version = "0.1.0"', 'version = "0.1.1"'))
    proc = run(["uv", "build", "--wheel", "--out-dir", box.root / "dist-bumped"], env=box.env(box.home("home-build")),
               cwd=bumped)
    check(proc.returncode == 0, "uv build 0.1.1", proc.stderr)
    return wheel, next((box.root / "dist-bumped").glob("*.whl"))


def install_memu(box: Box) -> None:
    commit = run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                  "from memsync.embedding import MEMU_COMMIT; print(MEMU_COMMIT)", box.root / "src"]).stdout.strip()
    proc = run(["uv", "tool", "install", "--python", "3.12", f"git+https://github.com/NevaMind-AI/memU@{commit}"],
               env=box.env(box.home("home-build")))
    check(proc.returncode == 0 and box.memu_python.exists(), f"memU {commit[:7]} installed once for every step",
          proc.stderr)


def step_b(box: Box, wheel: Path) -> None:
    proc = run(["uv", "tool", "install", wheel], env=box.env(box.home("home-build")))
    check(proc.returncode == 0 and box.entry.exists(), "(b) uv tool install of the wheel", proc.stderr)
    home = box.home("home-b")
    proc = run([box.bin / "memsync", "--help"], env=box.env(home))
    check(proc.returncode == 0 and "setup" in proc.stdout, "(b) memsync --help from /", proc.stderr)
    proc = run([box.bin / "memsync", "status"], env=box.env(home))
    check(f"run: {box.entry} init" in proc.stdout + proc.stderr, "(b) status names the absolute entry path in its remedy",
          proc.stdout + proc.stderr)


def step_d(box: Box, bumped: Path) -> None:
    home = box.home("home-d")
    site = box.site()
    claude = home / ".claude" / "CLAUDE.md"
    claude.parent.mkdir(parents=True)
    block = [box.tools / "recitable" / "bin" / "python", site / "memsync" / "bin" / "install_block.py",
             site / "memsync" / "config" / "claude-block.md", claude, str(box.entry)]
    first = run(block, env=box.env(home))
    check(first.returncode == 0 and str(box.entry) in claude.read_text(), "(d) block names the entry path",
          first.stdout + first.stderr)
    proc = run(["uv", "tool", "install", "--force", bumped], env=box.env(box.home("home-build")))
    check(proc.returncode == 0, "(d) reinstall 0.1.1", proc.stderr)
    version = run([box.entry, "status"], env=box.env(home)).stdout
    check("recitable 0.1.1" in version, "(d) status reports 0.1.1", version)
    command = run([box.tools / "recitable" / "bin" / "python", "-I", "-c", "import memsync; print(memsync.command())"],
                  env=box.env(home)).stdout.strip()
    check(command == str(box.entry), "(d) the entry path is unchanged by the upgrade", command)
    site = box.site()
    block[1:3] = [site / "memsync" / "bin" / "install_block.py", site / "memsync" / "config" / "claude-block.md"]
    second = run(block, env=box.env(home))
    check(second.returncode == 0 and "current" in second.stdout + second.stderr, "(d) the block is still current",
          second.stdout + second.stderr)


def step_setup(box: Box) -> Path:
    home = box.home("home-s")
    store = box.root / "store-s"
    proc = run([box.entry, "setup", "--store", store], env=box.env(home), timeout=1800)
    (box.root / "e2e-setup.txt").write_text(proc.stdout + proc.stderr)
    check(proc.returncode == 0, "(e2e) memsync setup --store from the installed entry point", proc.stdout + proc.stderr)
    text = (home / ".claude" / "CLAUDE.md").read_text()
    check(f"{box.entry} remember" in text, "(e2e) the CLAUDE.md block names the absolute entry path", text)
    proc = run([box.entry, "status"], env=box.env(home))
    (box.root / "e2e-status.txt").write_text(proc.stdout + proc.stderr)
    fails = [line for line in proc.stdout.splitlines() if "FAIL" in line]
    check(proc.returncode == 0 and not fails, "(e2e) status reports no FAIL", "\n".join(fails) or proc.stderr)
    check("capture: not set up" in proc.stdout, "(e2e) capture is reported not installed", proc.stdout)
    return home


def fixture(box: Box, home: Path, name: str) -> Path:
    """A HOME with a store, its pointer and an index (by setup), plus a terminal-channel review config."""
    state = home / ".memu" / "silex"
    pointer = json.loads((state / "store.json").read_text())["path"]
    review = state / "review"
    review.mkdir(parents=True, exist_ok=True)
    (review / "config.json").write_text(json.dumps({"app_id": "cli_fixture", "open_id": "ou_fixture",
                                                    "repo": pointer, "channel": "terminal"}))
    return state


def old_install(box: Box, home: Path, state: Path) -> None:
    old = box.root / "old"
    export(box, BASE_COMMIT, ["bin", "config", "memsync"], old, ("bin", "config", "memsync"))
    for script in ("install_capture_agent.py", "install_review_agents.py"):
        proc = run([sys.executable, old / "bin" / script, "--interpreter", box.memu_python, "--state", state],
                   env=box.env(home), timeout=1800)
        check(proc.returncode == 0, f"(e) base-layout {script} installs", proc.stdout + proc.stderr)


def plist_runner(home: Path, label: str) -> Path:
    data = plistlib.loads((home / "Library" / "LaunchAgents" / f"{label}.plist").read_bytes())
    return Path([a for a in data["ProgramArguments"] if a.endswith("_run.py")][0])


def lines(proc, prefix: str) -> list[str]:
    return [line for line in proc.stdout.splitlines() if line.startswith(prefix)]


def step_e_and_c(box: Box, home: Path, state: Path) -> dict:
    old_install(box, home, state)
    check(plist_runner(home, "ai.opensilex.silex-memory.capture").parent.name == "bin"
          and plist_runner(home, "ai.opensilex.silex-memory.capture").parent.parent.name.startswith("v-"),
          "(e) the base layout's plist runs <bundle>/bin/capture_run.py")
    before = run([box.entry, "status"], env=box.env(home))
    agent, bundle = lines(before, "capture agent:"), lines(before, "capture bundle:")
    check(agent and "FAIL" not in agent[0], "(e) status recognizes the pre-A3 capture agent", "\n".join(agent))
    check(bundle and "WARN" in bundle[0] and "differs" in bundle[0], "(e) the pre-A3 bundle is intact and WARNs, not FAILs",
          "\n".join(bundle))
    site = box.site()
    python = box.tools / "recitable" / "bin" / "python"
    check(run([python, "-I", "-c", "import memsync; from memsync.capture import state; "
               "state.bundle_files(memsync.TOOL, state.CAPTURE_DATA + ('memsync/review/judge.sb', "
               "'memsync/review/requirements-lark.txt', 'memsync/config/memu_schema.json'))"]).returncode == 0,
          "(c) every file of both bundle recipes exists in the installed package")
    for script in ("install_capture_agent.py", "install_review_agents.py"):
        proc = run([python, site / "memsync" / "bin" / script, "--interpreter", box.memu_python, "--state", state],
                   env=box.env(home), timeout=1800)
        check(proc.returncode == 0, f"(c) {script} runs from site-packages", proc.stdout + proc.stderr)
    capture_runner = plist_runner(home, "ai.opensilex.silex-memory.capture")
    review_runner = plist_runner(home, "ai.opensilex.silex-memory.review-daily")
    found = {}
    for name, runner in (("capture", capture_runner), ("review", review_runner)):
        bundle_dir = runner.parents[2]
        settings = json.loads((bundle_dir / "settings.json").read_text())
        check(runner.parent == bundle_dir / "memsync" / "bin", f"(e) the {name} plist runs memsync/bin/ in its bundle",
              str(runner))
        check(Path(settings["tool"]) == site, f"(e) the {name} settings record tool = site-packages", settings["tool"])
        verify = run([python, "-I", "-c", "import importlib.util, json, sys; from pathlib import Path; "
                      "b = Path(sys.argv[1]); s = importlib.util.spec_from_file_location('r', b / 'memsync/bin/capture_run.py'); "
                      "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                      "print(m.verify(b.resolve(), json.loads((b / 'settings.json').read_text())))", bundle_dir])
        check(verify.stdout.strip() == "None", f"(c) the new {name} bundle passes its runner's verify", verify.stdout + verify.stderr)
        found[name] = (bundle_dir, settings)
    after = run([box.entry, "status"], env=box.env(home))
    bundle = lines(after, "capture bundle:")
    check(bundle and "WARN" not in bundle[0] and "FAIL" not in bundle[0], "(e) after the new installers the bundle line is OK",
          "\n".join(bundle))
    return found


FAKE_OLLAMA = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"message": {"role": "assistant", "content": json.dumps({"memories": []})}, "done": True,
                           "done_reason": "stop", "prompt_eval_count": 10, "eval_count": 5}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
server = HTTPServer(("127.0.0.1", 0), H)
print(server.server_address[1], flush=True)
server.serve_forever()
'''

CHILDREN = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path
from memsync.capture import confine, extract, server, state
bundle, url = Path(sys.argv[1]), sys.argv[2]
settings = state.Settings.from_json(json.loads((bundle / "settings.json").read_text()))
lay = state.layout(settings.state, settings.repo)
lay.root.mkdir(parents=True, exist_ok=True)
answer = extract.ask(settings, lay, url, settings.model, (state.Turn("user", "I indent with tabs.", "h" * 16),))
print("EXTRACT", answer.kind, answer.reason)
print("PYCACHE", len(list(bundle.rglob("__pycache__"))))
argv = ["/usr/bin/sandbox-exec", "-p", confine.server_profile(settings.ollama_home, lay.root, settings.protected,
        settings.models_dir), settings.interpreter, "-I", "-B", str(bundle / server.GUARD), "/bin/sleep", "60"]
guard = subprocess.Popen(argv, stdin=subprocess.PIPE, start_new_session=True)
deadline = time.time() + 15
while time.time() < deadline:
    out = subprocess.run(["/bin/ps", "-o", "pid=,command=", "-g", str(guard.pid)], capture_output=True, text=True).stdout
    if "/bin/sleep 60" in out:
        break
    time.sleep(0.2)
print("SLEEP_SEEN", "/bin/sleep 60" in out)
guard.stdin.close()
try:
    guard.wait(15)
    ended = True
except subprocess.TimeoutExpired:
    ended = False
left = subprocess.run(["/bin/ps", "-o", "pid=,command=", "-g", str(guard.pid)], capture_output=True, text=True).stdout
print("GUARD_ENDED", ended, "GROUP_LEFT", "/bin/sleep 60" in left)
'''


def step_f(box: Box, home: Path, found: dict) -> None:
    capture_bundle, capture_settings = found["capture"]
    review_bundle, review_settings = found["review"]
    proc = run([capture_settings["interpreter"], "-I", "-B", capture_bundle / "memsync/bin/capture_run.py", "--help"],
               env=box.env(home))
    check(proc.returncode == 0 and "usage" in proc.stdout.lower(), "(f) capture_run.py --help after verification",
          proc.stdout + proc.stderr)
    proc = run([review_settings["interpreter"], "-I", "-B", review_bundle / "memsync/bin/review_run.py", "bogus"],
               env=box.env(home))
    check("review: FAIL usage" in proc.stderr and "modified-bundle" not in proc.stderr,
          "(f) review_run.py verifies, then refuses only the usage", proc.stderr)
    fake = subprocess.Popen([sys.executable, "-I", "-c", FAKE_OLLAMA], stdout=subprocess.PIPE, text=True)
    try:
        port = fake.stdout.readline().strip()
        proc = run([box.tools / "recitable" / "bin" / "python", "-I", "-c", CHILDREN, capture_bundle,
                    f"http://localhost:{port}/"], env=box.env(home), timeout=120)
    finally:
        fake.terminate()
    out = proc.stdout
    (box.root / "children.txt").write_text(out + proc.stderr)
    check("EXTRACT ok" in out, "(f) the extraction child runs from the bundle under its sandbox", out + proc.stderr)
    check("PYCACHE 0" in out, "(f) the extraction child writes no bytecode", out)
    check("SLEEP_SEEN True" in out and "GUARD_ENDED True GROUP_LEFT False" in out,
          "(f) the server guard ends its child when stdin closes", out + proc.stderr)


def step_g(box: Box) -> None:
    home = box.home("home-g")
    deny = '(version 1)(allow default)(deny process-exec (literal "/usr/bin/security"))'
    proc = run(["/usr/bin/sandbox-exec", "-p", deny, box.entry, "review", "pair"], env=box.env(home), timeout=1800)
    (box.root / "review-pair.txt").write_text(proc.stdout + proc.stderr)
    check("review: running in " in proc.stderr, "(g) review pair re-runs itself in the review venv", proc.stderr)
    check(proc.returncode == 2 and "review pair needs --app-id" in proc.stderr,
          "(g) the child reaches the command's own argument check", proc.stderr)
    check("security" not in proc.stderr.lower(), "(g) no keychain access was attempted", proc.stderr)


def step_h(box: Box) -> None:
    edit = box.root / "edit"
    export(box, box.commit, ["memsync", "pyproject.toml", "README.md", "LICENSE"], edit,
           ("memsync", "pyproject.toml", "README.md", "LICENSE"))
    tools, bin_dir = box.root / "tools-e", box.root / "bin-e"
    env = box.env(box.home("home-h"), UV_TOOL_DIR=tools, UV_TOOL_BIN_DIR=bin_dir)
    proc = run(["uv", "tool", "install", "--editable", edit], env=env)
    check(proc.returncode == 0, "(h) uv tool install --editable", proc.stderr)
    proc = run([bin_dir / "memsync", "--help"], env=env)
    check(proc.returncode == 0, "(h) memsync --help from / (editable)", proc.stderr)
    proc = run([tools / "recitable" / "bin" / "python", "-I", "-c",
                "import memsync; print(memsync.command()); print(memsync.PACKAGE)"], env=env)
    command, package = (proc.stdout.splitlines() + ["", ""])[:2]
    check(command == str(tools / "recitable" / "bin" / "memsync"), "(h) command() is the editable entry path", command)
    check(Path(package) == (edit / "memsync").resolve(), "(h) PACKAGE resolves into the source copy", package)


def step_i(box: Box, wheel: Path) -> None:
    for flags in ([], ["--no-cache"], ["--cache-dir", str(box.root / "uvx-cache")]):
        home = box.home(f"home-i{len(flags)}")
        proc = run(["uvx", *flags, "--from", wheel, "memsync", "setup"], env=box.env(home), timeout=600)
        check(proc.returncode != 0 and "uv tool install" in proc.stderr and not (home / ".claude").exists(),
              f"(i) uvx {' '.join(flags) or '(default)'} setup refuses and writes no block", proc.stdout + proc.stderr)


def main(argv: list[str]) -> int:
    repo, commit = Path(argv[0]).resolve(), argv[1]
    root = Path(tempfile.mkdtemp(prefix="a3-smoke-")).resolve()
    box = Box(root, repo, commit)
    print(f"smoke root: {root}", flush=True)
    try:
        wheel, bumped = build(box)
        install_memu(box)
        step_b(box, wheel)
        step_d(box, bumped)
        home = step_setup(box)
        state = fixture(box, home, "home-s")
        found = step_e_and_c(box, home, state)
        step_f(box, home, found)
        step_g(box)
        step_h(box)
        step_i(box, wheel)
    except Failed as error:
        print(f"package_smoke: FAIL {error}", flush=True)
        return 1
    finally:
        (root / "results.txt").write_text("\n".join(RESULTS) + "\n")
        if "--keep" not in argv:
            shutil.rmtree(root, ignore_errors=True)
    print(f"package_smoke: ALL PASS ({len(RESULTS)} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
