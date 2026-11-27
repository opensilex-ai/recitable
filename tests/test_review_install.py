"""T4: the review agents' installer (pinned bundle with the review files, hashed venv, two LaunchAgents), the bundle
runner's refusal of a modified bundle, and an accept applied by code running from a read-only bundle elsewhere.

Every install goes to a temporary HOME and a launchctl recorder; the venv step is a fake that records the pip command,
so nothing reaches launchd or the network. The real ~/.memu and ~/.codex are never opened.
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from memsync import EXIT_INVALID, EXIT_NO_STORE, MemsyncError  # noqa: E402
from memsync.review import state  # noqa: E402
from reviewfixtures import Review, candidate_body  # noqa: E402

DAILY = "ai.opensilex.silex-memory.review-daily"
LISTENER = "ai.opensilex.silex-memory.review-listener"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "memsync" / "bin" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = _load("install_review_agents")
capture_run = _load("capture_run")


def _writable(root: Path) -> None:
    """Bundles are 0500/0400; open them up for cleanup without following a symlink out of the tree."""
    for directory, _dirs, files in os.walk(root):
        os.chmod(directory, 0o700)
        for name in files:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o600)


@pytest.fixture
def base(tmp_path):
    yield tmp_path
    _writable(tmp_path)


class FakeVenv:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[1:3] == ["-m", "venv"]:
            staging = Path(argv[3])
            (staging / "bin").mkdir(parents=True)
            (staging / "bin" / "python").write_text("placeholder interpreter")
            (staging / "lib" / "site-packages").mkdir(parents=True)
        else:
            (Path(argv[0]).parent.parent / "lib" / "site-packages" / "lark_oapi.txt").write_text("1.7.5")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _recorder(base: Path) -> str:
    script = base / "launchctl"
    script.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{base}/launchctl.log"\n'
                      'if [ "$1" = print ]; then code=${FAKE_PRINT_EXIT:-113}; '
                      '[ "$code" = 113 ] && printf \'Could not find service "%s" in domain\\n\' "${2##*/}" >&2; exit "$code"; fi\n')
    script.chmod(0o755)
    return str(script)


def _paired_state(base: Path, checkout: Path, **values) -> Path:
    state_dir = base / "silex"
    review = Review(state_dir)
    review.config(channel="lark", app_id="cli_test", open_id="ou_1", repo=str(checkout), **values)
    (checkout / ".git").mkdir(exist_ok=True)
    (state_dir / "store.json").write_text(json.dumps({"path": str(checkout)}))
    return state_dir


def _install(base: Path, state_dir: Path, venv: FakeVenv | None = None):
    home = base / "home"
    home.mkdir(exist_ok=True)
    return installer.install(ROOT, state_dir, sys.executable, "qwen2.5:14b", home, _recorder(base),
                             run=venv or FakeVenv(), path_env="/opt/test/bin:/usr/bin:/bin"), home


def test_install_refuses_a_config_that_disagrees_with_the_pointer(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout, hour=7)
    other = base / "other"
    (other / ".git").mkdir(parents=True)
    (state_dir / "store.json").write_text(json.dumps({"path": str(other)}))
    with pytest.raises(MemsyncError) as caught:
        _install(base, state_dir, FakeVenv())
    assert caught.value.code == EXIT_INVALID and str(other) in str(caught.value)


def test_install_refuses_when_this_machine_has_no_store(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout, hour=7)
    (state_dir / "store.json").unlink()
    with pytest.raises(MemsyncError) as caught:
        _install(base, state_dir, FakeVenv())
    assert caught.value.code == EXIT_NO_STORE


def test_install_builds_a_verified_bundle_a_hashed_venv_and_both_agents(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout, hour=7)
    venv = FakeVenv()
    result, home = _install(base, state_dir, venv)
    bundle = result["bundle"]
    assert bundle.parent == state_dir / "review" / "agent"
    settings = json.loads((bundle / "settings.json").read_text())
    assert capture_run.verify(bundle, settings) is None
    for rel in ("memsync/review/judge.sb", "memsync/review/requirements-lark.txt", "memsync/bin/review_run.py",
                "memsync/bin/capture_run.py", "memsync/capture/prompt.txt", "memsync/review/lark.py",
                "memsync/review/listener.py", "memsync/config/memu_schema.json"):
        assert rel in settings["files"], rel
    assert settings["repo"] == str(checkout) and settings["root"] == str(bundle)
    assert settings["tool"] == str(ROOT)
    assert (bundle / "memsync" / "bin" / "review_run.py").stat().st_mode & 0o777 == 0o400
    assert bundle.stat().st_mode & 0o777 == 0o500
    pip = venv.calls[1]
    assert pip[1:4] == ["-m", "pip", "install"] and "--require-hashes" in pip and "--no-deps" in pip
    assert pip[-2:] == ["-r", str(bundle / "memsync" / "review" / "requirements-lark.txt")]
    python = result["venv"] / "bin" / "python"
    assert result["venv"].parent == state_dir / "review" / "venv"
    daily = plistlib.loads((home / "Library/LaunchAgents" / f"{DAILY}.plist").read_bytes())
    listen = plistlib.loads((home / "Library/LaunchAgents" / f"{LISTENER}.plist").read_bytes())
    runner = str(bundle / "memsync" / "bin" / "review_run.py")
    assert daily["ProgramArguments"] == [str(python), "-I", "-B", runner, "daily"]
    assert daily["StartCalendarInterval"] == {"Hour": 7, "Minute": 0} and "KeepAlive" not in daily
    assert listen["ProgramArguments"] == [str(python), "-I", "-B", runner, "listen"]
    assert listen["KeepAlive"] is True and "StartCalendarInterval" not in listen
    assert daily["EnvironmentVariables"] == {"PATH": "/opt/test/bin:/usr/bin:/bin"}
    log = (base / "launchctl.log").read_text().splitlines()
    uid = os.getuid()
    assert log == [f"print gui/{uid}/ai.opensilex.silex-memory.evolve-listener",
                   f"print gui/{uid}/{DAILY}", f"print gui/{uid}/{LISTENER}",
                   f"bootout gui/{uid}/{DAILY}", f"bootstrap gui/{uid} {home}/Library/LaunchAgents/{DAILY}.plist",
                   f"bootout gui/{uid}/{LISTENER}",
                   f"bootstrap gui/{uid} {home}/Library/LaunchAgents/{LISTENER}.plist"]
    identity = json.loads((state_dir / "review" / "agent" / "identity.json").read_text())
    assert identity["bundle"] == settings["digest"] and identity["venv"] == result["venv"].name
    assert result["changed"] == [DAILY, LISTENER]


def test_a_second_install_changes_nothing(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    first, _home = _install(base, state_dir)
    (base / "launchctl.log").unlink()
    venv = FakeVenv()
    second, _home = _install(base, state_dir, venv)
    assert second["bundle"] == first["bundle"] and second["venv"] == first["venv"]
    # The only launchctl call is the read-only check that no evolve listener is loaded.
    assert second["changed"] == [] and venv.calls == []
    assert (base / "launchctl.log").read_text().splitlines() == [f"print gui/{os.getuid()}/ai.opensilex.silex-memory.evolve-listener"]


def test_install_refuses_before_pairing(base):
    state_dir = base / "silex"
    Review(state_dir).config(channel="lark", open_id=None)
    with pytest.raises(installer.InstallError) as caught:
        _install(base, state_dir)
    assert "review pair first" in str(caught.value)
    assert not (state_dir / "review" / "agent").exists()


def test_install_refuses_while_the_evolve_listener_is_installed(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    plist = base / "home" / "Library" / "LaunchAgents" / "ai.opensilex.silex-memory.evolve-listener.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("x")
    with pytest.raises(installer.InstallError) as caught:
        _install(base, state_dir)
    assert "evolve Lark listener" in str(caught.value) and "without --lark" in str(caught.value)
    assert not (state_dir / "review" / "agent").exists()


def test_install_refuses_while_the_evolve_listener_is_loaded_without_its_plist(base, monkeypatch):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    monkeypatch.setenv("FAKE_PRINT_EXIT", "0")
    with pytest.raises(installer.InstallError) as caught:
        _install(base, state_dir)
    assert "evolve Lark listener" in str(caught.value)
    assert not (state_dir / "review" / "agent").exists()
    assert not (base / "home" / "Library" / "LaunchAgents" / f"{DAILY}.plist").exists()


def test_install_leaves_a_foreign_plist_under_a_review_label_alone(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    plist = base / "home" / "Library" / "LaunchAgents" / f"{DAILY}.plist"
    plist.parent.mkdir(parents=True)
    foreign = plistlib.dumps({"Label": DAILY, "ProgramArguments": ["/bin/sh", "-c", "true"]})
    plist.write_bytes(foreign)
    with pytest.raises(installer.InstallError, match="is not ours"):
        _install(base, state_dir)
    assert plist.read_bytes() == foreign
    assert not (state_dir / "review" / "agent").exists()
    log = base / "launchctl.log"
    assert "bootout" not in (log.read_text() if log.exists() else "")


def test_a_failed_pip_install_leaves_no_venv(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)

    class FailingPip(FakeVenv):
        def __call__(self, argv, **kwargs):
            if "pip" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "ERROR: hash mismatch")
            return super().__call__(argv, **kwargs)

    with pytest.raises(installer.InstallError) as caught:
        _install(base, state_dir, FailingPip())
    assert "hash mismatch" in str(caught.value)
    assert list((state_dir / "review" / "venv").iterdir()) == []


def test_remove_boots_out_both_agents_and_keeps_the_bundle(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    result, home = _install(base, state_dir)
    removed = installer.remove(home, _recorder(base), state_dir)
    assert [path.name for path in removed] == [f"{DAILY}.plist", f"{LISTENER}.plist"]
    assert not any(path.exists() for path in removed) and result["bundle"].is_dir()


def test_remove_keeps_both_plists_when_a_job_stays_loaded(base, monkeypatch):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    _result, home = _install(base, state_dir)
    monkeypatch.setenv("FAKE_PRINT_EXIT", "0")
    with pytest.raises(installer.InstallError, match="may still be loaded"):
        installer.remove(home, _recorder(base), state_dir)
    plists = home / "Library" / "LaunchAgents"
    assert (plists / f"{DAILY}.plist").exists() and (plists / f"{LISTENER}.plist").exists()


def test_the_runner_refuses_a_modified_bundle(base):
    checkout = base / "checkout"
    checkout.mkdir()
    state_dir = _paired_state(base, checkout)
    result, home = _install(base, state_dir)
    target = result["bundle"] / "memsync" / "review" / "apply.py"
    target.chmod(0o600)
    target.write_text(target.read_text() + "\n# changed\n")
    proc = subprocess.run([sys.executable, "-I", "-B", str(result["bundle"] / "memsync" / "bin" / "review_run.py"), "listen"],
                          capture_output=True, text=True, env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                          timeout=60)
    assert proc.returncode == 2 and proc.stderr.strip() == "review: FAIL modified-bundle"
    assert (state_dir / "review" / "agent.log").read_text() == "review: FAIL modified-bundle\n"


DRIVER = textwrap.dedent("""
    import json, sys
    from pathlib import Path

    bundle = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(bundle))
    import memsync
    assert bundle in Path(memsync.__file__).resolve().parents, memsync.__file__
    from memsync import __main__ as cli
    from memsync.review import layout, listener
    from memsync.review.lark import LarkChannel

    class Channel(LarkChannel):
        def update(self, ref, view):
            print("updated", ref)

    lay = layout(cli.state_dir())
    config = json.loads((lay.root / "config.json").read_text())
    applied = listener.work(lay, Channel(None, config["open_id"], lay=lay), repo=cli.review_repo(Path(config["repo"])))
    print("applied", applied)
""")


def test_an_accept_from_a_read_only_bundle_elsewhere_writes_into_the_configured_checkout(base):
    from clirepo import CliRepo

    cli = CliRepo()
    try:
        state_dir = cli.state
        review = Review(state_dir)
        review.config(channel="lark", app_id="cli_test", open_id="ou_1", repo=str(cli.repo))
        result, _home = _install(base, state_dir)
        bundle = result["bundle"]
        assert cli.repo not in bundle.parents and bundle not in cli.repo.parents
        candidate = review.candidate(*candidate_body(1), name="bundle-accept")
        review.verdict(candidate, keep=True)
        digest = review.digest(shown=(candidate.id,), ref="om_card")
        state.enqueue(review.lay, state.Press("ev_bundle", "ou_1", "om_card", digest.id, "accept_shown"))
        before = sorted(str(path.relative_to(bundle)) for path in bundle.rglob("*"))
        driver = base / "driver.py"
        driver.write_text(DRIVER)
        proc = subprocess.run([sys.executable, "-I", "-B", str(driver), str(bundle)], capture_output=True, text=True,
                              env={**cli.env, "MEMSYNC_STATE": str(state_dir)}, cwd=str(base), timeout=120)
        assert proc.returncode == 0, proc.stderr
        assert "applied 1" in proc.stdout and "updated om_card" in proc.stdout
        done = state.read_done(review.lay, "ev_bundle")
        assert done["outcome"] == "accepted" and done["rebuild_failed"] is False, proc.stdout
        written = cli.repo / "memory" / "bundle-accept.md"
        assert written.is_file() and "The fact number 1." in written.read_text()
        assert sorted(str(path.relative_to(bundle)) for path in bundle.rglob("*")) == before
        assert not (bundle / "memory").exists()
        assert ["memory", "bundle-accept"] in cli.manifest()["records"]
    finally:
        _writable(cli.base)
        cli.close()


def test_venv_only_builds_the_venv_before_pairing_and_the_install_reuses_it(base):
    state_dir = base / "silex"
    venv = FakeVenv()
    python = installer.venv_python(ROOT, state_dir, sys.executable, run=venv)
    assert python.parent.parent.parent == state_dir / "review" / "venv" and python.is_file()
    assert venv.calls[1][-2:] == ["-r", str(ROOT / "memsync" / "review" / "requirements-lark.txt")]
    assert not (state_dir / "review" / "agent").exists()
    checkout = base / "checkout"
    checkout.mkdir()
    Review(state_dir).config(channel="lark", app_id="cli_test", open_id="ou_1", repo=str(checkout))
    (checkout / ".git").mkdir()
    (state_dir / "store.json").write_text(json.dumps({"path": str(checkout)}))
    second = FakeVenv()
    result, _home = _install(base, state_dir, second)
    assert result["venv"] / "bin" / "python" == python and second.calls == []


def test_venv_only_prints_just_the_python_path(base, monkeypatch, capsys):
    real = installer.build_venv
    monkeypatch.setattr(installer, "build_venv", lambda *args, **kwargs: real(*args, **{**kwargs, "run": FakeVenv()}))
    monkeypatch.setattr(installer.Path, "home", classmethod(lambda cls: base / "home"))
    monkeypatch.setenv("SILEX_MEMORY_LAUNCHCTL", _recorder(base))
    state_dir = base / "silex"
    assert installer.main(["--venv-only", "--state", str(state_dir), "--interpreter", sys.executable]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and Path(out[0]).is_file() and Path(out[0]).name == "python"
    assert Path(out[0]).parents[2] == Path(os.path.realpath(state_dir)) / "review" / "venv"
    assert not (base / "launchctl.log").exists() and not (base / "home" / "Library").exists()


SETUP = ROOT / "memsync" / "bin" / "setup-machine.sh"
FAKE_MAIN = """import os, sys
from pathlib import Path
with open(os.environ["STEP_LOG"], "a") as log:
    log.write(f"check {' '.join(sys.argv[1:])} cwd={os.getcwd()}\\n")
print("review check: FAIL index: fake" if os.environ["FAKE_CHECK_EXIT"] != "0" else "review check: ok   index: fake")
sys.exit(int(os.environ["FAKE_CHECK_EXIT"]))
"""
FAKE_INSTALLER = """import os, sys
from pathlib import Path
with open(os.environ["STEP_LOG"], "a") as log:
    log.write(f"installer {' '.join(sys.argv[1:])}\\n")
if "--venv-only" in sys.argv:
    if os.environ.get("FAKE_VENV_FAIL"):
        print("setup: review agents install failed: hash mismatch", file=sys.stderr)
        sys.exit(1)
    python = Path(os.environ["FAKE_REVIEW_VENV"]) / "bin" / "review-python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text(f"#!/bin/bash\\necho \\"review-python $*\\" >> \\"$STEP_LOG\\"\\nexec {sys.executable} \\"$@\\"\\n")
    python.chmod(0o755)
    print(python)
"""


class ReviewStep:
    """setup-machine.sh's review_step and review_verdict in a harness, with a fake checkout and installer."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.repo = base / "repo"
        (self.repo / "memsync" / "bin").mkdir(parents=True)
        (self.repo / "memsync" / "__init__.py").write_text("")
        (self.repo / "memsync" / "__main__.py").write_text(FAKE_MAIN)
        (self.repo / "memsync" / "bin" / "install_review_agents.py").write_text(FAKE_INSTALLER)
        self.log = base / "steps.log"

    def run(self, *, review: bool = True, check_exit: int = 0, venv_fails: bool = False):
        text = SETUP.read_text()
        functions = []
        for name in ("review_step", "review_verdict"):
            start = text.index(f"\n{name}() {{") + 1
            functions.append(text[start:text.index("\n}\n", start) + 3])
        harness = self.base / "harness.sh"
        harness.write_text("\n".join(["set -u", "say() { printf 'setup: %s\\n' \"$*\"; }",
                                      "die() { printf 'setup: %s\\n' \"$*\" >&2; exit 1; }", *functions,
                                      "REVIEW_FAILED=0", "review_step", 'printf "HARNESS-END\\n"', "review_verdict",
                                      ""]))
        stubs = self.base / "stubs"
        stubs.mkdir(exist_ok=True)
        if not (stubs / "python3").exists():
            (stubs / "python3").symlink_to(sys.executable)
        env = {"HOME": str(self.base / "home"), "PATH": f"{stubs}:/usr/bin:/bin", "ROOT": str(self.repo), "PY": "python3",
               "VENV": str(self.base / "memu-venv"), "REVIEW": "1" if review else "0", "STEP_LOG": str(self.log),
               "FAKE_REVIEW_VENV": str(self.base / "review-venv"), "FAKE_CHECK_EXIT": str(check_exit),
               **({"FAKE_VENV_FAIL": "1"} if venv_fails else {})}
        return subprocess.run(["/bin/bash", str(harness)], env=env, capture_output=True, text=True, timeout=120)

    def steps(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


def test_setup_review_runs_the_check_in_the_review_venv_then_installs(base):
    step = ReviewStep(base)
    proc = step.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    interpreter = f"--interpreter {base / 'memu-venv' / 'bin' / 'python'}"
    assert step.steps() == [f"installer --venv-only {interpreter}",
                            "review-python -m memsync review --check",
                            f"check review --check cwd={step.repo}",
                            f"installer {interpreter}"]
    assert "review check: ok   index: fake" in proc.stdout and "review agents installed" in proc.stdout


def test_setup_review_installs_nothing_when_the_check_fails(base):
    step = ReviewStep(base)
    proc = step.run(check_exit=1)
    assert proc.returncode == 1
    assert [line.split()[0] for line in step.steps()] == ["installer", "review-python", "check"]
    assert "review check: FAIL index: fake" in proc.stdout and "agents not installed" in proc.stdout
    assert "the review agents are not installed" in proc.stderr and "HARNESS-END" in proc.stdout


def test_setup_review_stops_before_the_check_when_the_venv_cannot_be_built(base):
    step = ReviewStep(base)
    proc = step.run(venv_fails=True)
    assert proc.returncode == 1
    assert step.steps() == [f"installer --venv-only --interpreter {base / 'memu-venv' / 'bin' / 'python'}"]
    assert "hash mismatch" in proc.stderr and "review environment failed" in proc.stdout


def test_setup_without_review_touches_nothing(base):
    step = ReviewStep(base)
    proc = step.run(review=False)
    assert proc.returncode == 0 and step.steps() == []


def test_the_runner_refuses_a_bundle_without_settings_before_reading_their_state(base):
    bundle = base / "bundle"
    (bundle / "memsync" / "bin").mkdir(parents=True)
    (bundle / "memsync" / "bin" / "review_run.py").write_bytes((ROOT / "memsync" / "bin" / "review_run.py").read_bytes())
    (bundle / "memsync" / "bin" / "capture_run.py").write_text(
        "def read_settings(bundle):\n    return None\n\n"
        "def _state_of(settings):\n    raise TypeError('settings are required')\n\n"
        "def verify(bundle, settings):\n    return None\n")
    state_dir = base / "silex"
    proc = subprocess.run([sys.executable, "-I", "-B", str(bundle / "memsync" / "bin" / "review_run.py"), "daily"],
                          capture_output=True, text=True, timeout=60,
                          env={"HOME": str(base), "MEMSYNC_STATE": str(state_dir), "PATH": "/usr/bin:/bin"})
    assert proc.returncode == 2 and proc.stderr.strip() == "review: FAIL modified-bundle", proc.stderr
    assert (state_dir / "review" / "agent.log").read_text() == "review: FAIL modified-bundle\n"
