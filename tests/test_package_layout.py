"""A3: what ships inside the package, where each runtime anchor points, and what the sdist may hold (offline)."""

from __future__ import annotations

import importlib.util
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import memsync  # noqa: E402
from memsync import codex, codex_status, index  # noqa: E402
from memsync.capture import server, state, status  # noqa: E402

PACKAGE, TOOL = memsync.PACKAGE, memsync.TOOL


def load(name: str):
    return codex.load_module(f"layout_{name}", PACKAGE / "bin" / f"{name}.py")


def fresh_extract():
    """A private copy of memsync.capture.extract: another test's driver replaces `extract.ask` for its own process."""
    spec = importlib.util.spec_from_file_location("memsync.capture._layout_extract", PACKAGE / "capture" / "extract.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class LayoutTest(unittest.TestCase):
    def test_both_bundle_recipes_find_every_file_inside_the_package(self):
        review = load("install_review_agents")
        files = state.bundle_files(TOOL, (*state.CAPTURE_DATA, *review.REVIEW_DATA))
        for rel in ("memsync/bin/capture_run.py", "memsync/bin/capture_extract.py", "memsync/bin/capture_server_guard.py",
                    "memsync/bin/review_run.py", "memsync/capture/prompt.txt", "memsync/review/judge.sb",
                    "memsync/review/requirements-lark.txt", "memsync/config/memu_schema.json"):
            self.assertIn(rel, files)
        self.assertTrue(all(rel.startswith("memsync/") for rel in files))

    def test_package_resources_resolve_inside_the_package(self):
        resources = {
            "index schema": index.SCHEMA_PATH,
            "codex hook source": codex.HOOK_SOURCE,
            "codex block template": codex_status.BLOCK_TEMPLATE,
            "status runner": Path(status._runner().__file__),
            "setup script": PACKAGE / "bin" / "setup-machine.sh",
        }
        for name, path in resources.items():
            with self.subTest(name=name):
                self.assertTrue(path.is_file(), path)
                self.assertIn(PACKAGE, path.resolve().parents)
        self.assertEqual(Path(codex.load_bin("install_block").__file__).parent, PACKAGE / "bin")

    def test_each_installer_imports_from_the_tool_root(self):
        for name in ("install_capture_agent", "install_review_agents", "install_codex_hook", "codex_setup_guard"):
            with self.subTest(name=name):
                self.assertEqual(load(name).REPO, TOOL)

    def test_bundle_paths_lie_under_the_runner_dir_inside_the_bundle(self):
        bundle = Path("/state/capture/agent/v-0123")
        self.assertEqual(state.RUNNER_DIR, Path("memsync/bin"))
        self.assertEqual(server.GUARD.parent, state.RUNNER_DIR)
        capture = load("install_capture_agent").plist_for(bundle, "/py")["ProgramArguments"][3]
        self.assertEqual(Path(capture), bundle / state.RUNNER_DIR / "capture_run.py")
        review = load("install_review_agents").plists(bundle, Path("/py"), 9, "/usr/bin:/bin")
        for plist in review.values():
            self.assertEqual(Path(plist["ProgramArguments"][3]).parent, bundle / state.RUNNER_DIR)
        seen = {}

        def child(argv, *args):
            seen["argv"] = argv
            raise RuntimeError("stop before running anything")

        settings = mock.Mock(root=str(bundle), interpreter="/py", protected=())
        fresh = fresh_extract()
        with mock.patch.object(fresh.confine, "run_child", side_effect=child), \
                mock.patch.object(fresh.confine, "client_profile", return_value="(version 1)"):
            with self.assertRaises(RuntimeError):
                fresh.ask(settings, mock.Mock(root=Path("/state/capture")), "http://localhost:1", "m", ())
        script = Path(seen["argv"][seen["argv"].index("-B") + 1])
        self.assertEqual(script, bundle / state.RUNNER_DIR / "capture_extract.py")

    def test_the_sdist_holds_only_the_package_readme_licence_and_manifest(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertEqual(project["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"],
                         ["memsync", "README.md", "LICENSE", "pyproject.toml"])
        self.assertEqual(project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"], ["memsync"])
        self.assertEqual(project["project"]["scripts"], {"memsync": "memsync.__main__:main"})
        self.assertFalse((ROOT / "bin").exists() or (ROOT / "config").exists(), "nothing ships from the old root dirs")


if __name__ == "__main__":
    unittest.main()


class RemedyTest(unittest.TestCase):
    """Every runtime remedy names this install's command, so it works from any directory (code gate round 1)."""

    # The `other` refusal names the command uv tool install will put on PATH. Lark card text is read on a phone,
    # where no install-specific command can run.
    ALLOWED = {
        "memsync/__main__.py": ("with uv tool install, then run memsync setup",),
        "memsync/review/lark.py": ("需要在终端处理（memsync inbox）",),
        "memsync/review/apply.py": ("use memsync inbox in the terminal",),
        "memsync/review/channel.py": ("发布请在终端运行 memsync publish",),
    }

    def test_no_string_in_the_package_hard_codes_a_bare_memsync_command(self):
        sys.path.insert(0, str(ROOT / "tests"))
        try:
            import remedy_codemod
        finally:
            sys.path.pop(0)
        offenders = []
        for path in sorted(PACKAGE.rglob("*.py")):
            rel = path.relative_to(TOOL).as_posix()
            if rel == "memsync/bin/codex_prompt_hook.py":
                continue
            source = path.read_text()
            for allowed in self.ALLOWED.get(rel, ()):
                source = source.replace(allowed, "")
            if remedy_codemod.rewrite(source)[1]:
                offenders.append(rel)
        self.assertEqual(offenders, [])

    def test_a_source_install_names_its_checkout_and_interpreter(self):
        from memsync.capture import cli as capture_cli

        intent = state.Intent("c1", "memory/fruit.md", "sha", "", False)
        with mock.patch.object(memsync, "how_installed", return_value="source"):
            accept, forget = capture_cli._resolve_commands(intent)
        prefix = f"cd {TOOL} && {sys.executable} -m memsync"
        self.assertEqual(accept, f"{prefix} inbox accept c1")
        self.assertEqual(forget, f"{prefix} forget memory/fruit, then {prefix} inbox abandon c1")

    def test_no_function_shadows_command_while_calling_it(self):
        import ast

        shadowed = []
        for path in sorted(PACKAGE.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                names = {a.arg for a in node.args.args + node.args.kwonlyargs}
                names |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                calls = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "command"
                            for n in ast.walk(node))
                if "command" in names and calls:
                    shadowed.append(f"{path.relative_to(TOOL)}:{node.lineno} {node.name}")
        self.assertEqual(shadowed, [])
