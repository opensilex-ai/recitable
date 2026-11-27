"""The Codex section of `memsync status`: every check the plan lists, each a line, FAIL lines deciding the exit code.

It modifies none of config.toml, hooks.json or AGENTS.md. It starts the Codex app-server (which keeps its own logs and
state under the Codex home) and runs the installed hook's self-check, which writes memU mirror files like any retrieval.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import PACKAGE, MemsyncError, command, embedding, index, records

BLOCK_TEMPLATE = PACKAGE / "config" / "codex-block.md"
from . import codex as cx

SELF_CHECK_TIMEOUT = 40


def gate_categories() -> dict[str, str]:
    """A `GateFailure` key to the line `status` prints for it. A function, so each line names this install's command."""
    run = command()
    return {
        "current-missing": "current missing or dangling",
        "index-outside": "index outside the state directory or reached through a symlink",
        "manifest-unreadable": "structure: manifest missing or unreadable",
        "no-fingerprint": f"no embedding fingerprint or memU commit in the manifest; run: {run} rebuild --force",
        "index-other-memu": f"built by another memU version; run: {run} rebuild --force",
        "embedding-disagree": "index and hook settings disagree on the embedding model",
        "memu-changed": f"the memU installation changed since setup; run: {run} setup",
        "db-empty": "structure: database missing or empty",
        "db-tables": "structure: database lacks memU's tables",
    }


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    failed: bool = False

    def ok(self, label: str, detail: str) -> None:
        self.lines.append(f"codex {label}: {detail}")

    def warn(self, label: str, detail: str) -> None:
        self.lines.append(f"codex {label}: WARN {detail}")

    def fail(self, label: str, detail: str) -> None:
        self.failed = True
        self.lines.append(f"codex {label}: FAIL {detail}")


def our_entry_in(config_toml: Path) -> tuple[dict | None, int | None]:
    """Our hook entry as config.toml defines it, with its group index, read from the file without the app-server."""
    if not config_toml.is_file():
        return None, None
    try:
        data = tomllib.loads(config_toml.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    groups = (data.get("hooks") or {}).get("UserPromptSubmit") or []
    for position, group in enumerate(groups if isinstance(groups, list) else []):
        for item in (group.get("hooks") or []) if isinstance(group, dict) else []:
            if isinstance(item, dict) and cx.is_ours(item.get("command")):
                return item, position
    return None, None


def content_failure(hook, generation: Path, entries: list[records.Entry]) -> str | None:
    """Each row's description and each memory record's segment texts against the tree; None when they agree."""
    with hook.open_readonly(generation / "memu.sqlite3") as conn:
        rows = {(track, name): (file_id, description) for file_id, track, name, description in conn.execute("SELECT id, track, name, description FROM memu_recall_files")}
        for entry in entries:
            key = (entry.record.track, entry.record.name)
            if key not in rows:
                return "records"
            file_id, description = rows[key]
            if description != entry.tagged_description():
                return "description"
            if entry.record.track == "memory":
                stored = {text for (text,) in conn.execute("SELECT text FROM memu_recall_file_segments WHERE recall_file_id = ?", (file_id,))}
                if stored != set(records.segment_texts("memory", entry.record.name, entry.tagged_description(), entry.record.body)):
                    return "segments"
    return None


def structure_category(hook, settings, memu_env, generation: Path, dim_hint: int | None) -> str | None:
    """The hook's own gate on G, then the sub-category of a structure failure from the same function it uses."""
    try:
        hook.gate(settings, memu_env, generation)
    except hook.GateFailure as failure:
        if failure.key != "db-structure":
            return gate_categories().get(failure.key, failure.key)
        try:
            manifest = hook.parse_manifest(json.loads((generation / "manifest.json").read_text(encoding="utf-8")))
            with hook.open_readonly(generation / "memu.sqlite3") as conn:
                category = hook.structure_failure(conn, manifest.records, manifest.fingerprint.dim)
        except sqlite3.Error as error:
            category = f"sqlite ({error})"
        except (OSError, ValueError, AttributeError):
            category = "manifest"
        return f"structure: {category or 'unknown'}"
    return None


def check_context_limit(report: Report, version: Path, entry: dict) -> None:
    """The entry's additionalContextLimit must cover the budget and the warning allowance of the hook installed in `version`."""
    try:
        installed_hook = cx.load_module("installed_codex_prompt_hook", version / "codex_prompt_hook.py")
        needed = cx.context_limit(json.loads((version / "settings.json").read_text(encoding="utf-8"))["prompt_budget"], installed_hook.warning_allowance())
    except (OSError, ValueError, KeyError, TypeError, SyntaxError):
        return
    limit = entry.get("additionalContextLimit")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < needed:
        report.fail("context limit", f"additionalContextLimit is {limit!r}, below the {needed} the installed hook can emit; rerun setup")
    else:
        report.ok("context limit", f"additionalContextLimit {limit} covers the {needed} the installed hook can emit")


def run(state: Path, store: Path, home: Path, codex_home: Path, out: Report | None = None) -> Report:
    report = out or Report()
    installed_json = home / ".memu" / "codex-hook" / "installed.json"
    record = None
    if installed_json.is_file():
        try:
            record = cx.read_json(installed_json)
        except (OSError, ValueError):
            report.fail("installed.json", f"unreadable: {installed_json}")
            return report
        if not isinstance(record, dict):
            report.fail("installed.json", f"unreadable: not a JSON object: {installed_json}")
            return report
        for key in ("codex", "python"):
            if not (isinstance(record.get(key), str) and record[key]):
                found = repr(record[key]) if key in record else "missing"
                report.fail("installed.json", f"{key} is {found}, not a non-empty string: {installed_json}; rerun setup")
                return report
        recorded = (record.get("home"), record.get("codex_home"), record.get("state_dir"))
        current = (os.path.realpath(home), os.path.realpath(codex_home), os.path.realpath(state))
        if recorded != current:
            report.fail("home", f"installed for {recorded}, inspecting {current}")
            return report
    agents_md = codex_home / "AGENTS.md"
    agents_unreadable = False
    try:
        agents_text = agents_md.read_text(encoding="utf-8", errors="replace") if agents_md.is_file() else ""
    except OSError as error:
        agents_text, agents_unreadable = "", True
        report.fail("block", f"unreadable: {agents_md} ({error.strerror or error})")
    block_module = cx.load_bin("install_block")
    block = block_module.current_block(agents_text)
    entry, group_index = our_entry_in(codex_home / "config.toml")
    if block is None and entry is None and record is None:
        report.ok("host", "not installed")
        return report
    hook = cx.hook_module()
    if record is None:
        report.warn("install", "incomplete; rerun setup")
    if agents_unreadable:
        pass
    elif block is None:
        report.fail("block", f"missing from {agents_md} (entry without block); rerun setup")
    else:
        try:
            expected = block_module.rendered(str(BLOCK_TEMPLATE), command())
        except OSError as error:
            report.fail("block", f"template unreadable: {BLOCK_TEMPLATE} ({error.strerror or error})")
        else:
            if block != expected:
                report.fail("block", "differs from memsync/config/codex-block.md; rerun setup")
            else:
                report.ok("block", "ok")
    found, unreadable = cx.residue(codex_home)
    for item in found:
        report.fail("memU residue", f"{item}; remove memU's own Codex integration (C10)")
    for path, reason in unreadable:
        report.fail("memU residue", f"unknown: {path} unreadable ({reason}); fix its permissions")
    codex = cx.find_codex(record.get("codex") if record else None)
    if entry is None:
        report.fail("entry", "no silex-memory hook in config.toml (block without entry); rerun setup")
        return report
    entry_command = entry.get("command", "")
    version = cx.version_dir_of(entry_command)
    if version is None or not version.is_dir():
        report.fail("entry", f"version directory missing for command {entry_command!r}; rerun setup")
        return report
    report.ok("entry", f"group {group_index}, version {version.name}")
    if entry.get("async"):
        report.fail("entry", "async, must be synchronous")
    if hook.files_match(version):
        report.ok("version digest", "ok")
        check_context_limit(report, version, entry)
    else:
        report.fail("version digest", f"{version.name} does not match its files; rerun setup")
    try:
        settings = hook.load_settings(version)
        memu_env = hook.load_memu_env(version)
    except (OSError, ValueError) as error:
        report.fail("version files", f"unreadable: {error}")
        return report
    python = record.get("python") if record else cx.interpreter_of(entry_command)
    try:
        runs = subprocess.run([python, "-I", "-c", "pass"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        runs = False
    if runs:
        report.ok("interpreter", python)
    else:
        report.fail("interpreter", f"memU's venv Python {python} is missing or unusable; rerun setup")
    try:
        differs = (version / "codex_prompt_hook.py").read_bytes() != cx.HOOK_SOURCE.read_bytes()
    except OSError:
        report.fail("installed hook", f"unreadable: {version / 'codex_prompt_hook.py'}; rerun setup")
    else:
        if differs:
            report.warn("installed hook", "differs from the repo source; rerun setup to install the new version")
    others = sorted(p.name for p in version.parent.glob("v-*") if p != version)
    report.ok("unreferenced versions", ", ".join(others) if others else "none")
    sessions = Path(settings.sessions_dir)
    sizes = []
    try:
        listed = list(sessions.iterdir()) if sessions.is_dir() else []
    except OSError as error:
        report.fail("session state", f"unreadable ({error.strerror or error}): {sessions}")
    else:
        for entry_path in listed:
            try:
                info = entry_path.stat()
            except OSError:
                continue
            sizes.append(info.st_size if entry_path.is_file() else 0)
        report.ok("session state", f"{len(sizes)} files, {sum(sizes)} bytes")
    if codex is None:
        report.fail("codex", "not found (PATH, /opt/homebrew/bin, /usr/local/bin, ~/.local/bin); hooks/list unknown")
    else:
        feature = cx.hooks_feature_enabled(codex, codex_home, home)
        if feature is True:
            report.ok("hooks feature", "enabled")
        else:
            report.fail("hooks feature", "unknown" if feature is None else "disabled; run: codex features enable hooks")
        version_now = cx.codex_version(codex)
        if record and version_now != record.get("codex_version"):
            report.warn("codex version", f"{version_now} differs from {record.get('codex_version')} at setup; memory may be silently off until probes/p_orca_codex.sh is rerun")
        else:
            report.ok("codex version", version_now or "unknown")
        try:
            with cx.AppServer(codex, codex_home, home) as server:
                listing = server.request("hooks/list", {"cwds": [str(home)]})
        except (cx.AppServerError, OSError) as error:
            report.fail("hooks/list", f"unknown: {error}")
            listing = None
        if listing is not None:
            ours = cx.our_entries(listing)
            if len(ours) != 1:
                report.fail("hooks/list", f"{len(ours)} silex-memory entries loaded, expected 1; rerun setup")
            else:
                item = ours[0]
                problems = [w for w in cx.listing_warnings(listing) if str(version) in w] + cx.listing_errors(listing)
                if item.get("trustStatus") != "trusted" or item.get("source") != "user" or item.get("async") is not False or item.get("command") != entry_command or problems:
                    report.fail("hooks/list", f"trust {item.get('trustStatus')}, source {item.get('source')}, async {item.get('async')}, key {item.get('key')}, problems {problems}; rerun setup to re-trust")
                else:
                    report.ok("hooks/list", f"trusted, key {item.get('key', '').rsplit(':', 2)[-2:]}")
            foreign = [h for h in cx.hook_entries(listing) if not cx.is_ours(h.get("command"))]
            report.ok("other UserPromptSubmit entries", ", ".join(f"{Path(h.get('sourcePath', '?')).name} {h.get('trustStatus')}" for h in foreign) if foreign else "none")
            for warning in cx.listing_warnings(listing):
                report.ok("hooks/list warning", warning)
        render = cx.prompt_input(codex, codex_home, home)
        if render is None:
            report.fail("offered skills", "unknown: codex debug prompt-input failed, hung or gave no JSON message list")
        else:
            skills = cx.offered_skills(render)
            exposed = [f"{root}/{rel}" for root, rel in skills or [] if rel.split("/")[0] == "memu-retrieve" or "/memu-retrieve/" in f"/{rel}"]
            if exposed:
                report.fail("offered skills", f"memu-retrieve offered from {', '.join(exposed)}; remove it")
            elif not skills and (cx.skill_dirs(codex_home / "skills") or cx.skill_dirs(home / ".agents" / "skills")):
                report.warn("offered skills", "Codex lists no skills although skill directories exist; skills may be disabled in Codex's configuration")
            else:
                report.ok("offered skills", f"{len(skills or [])} listed, no memu-retrieve")
    for path in settings.exposure_paths:
        if os.path.lexists(path):
            report.fail("exposure", f"{path} exists; remove it")
    config_path = embedding.config_env_path()
    config = {}
    config_unreadable = False
    try:
        config = embedding.read_config_env(config_path) if config_path.is_file() else {}
    except MemsyncError as error:
        config_unreadable = True
        report.fail("embedding profile", f"unreadable: {error}")
    profile = (memu_env["MEMU_EMBED_PROVIDER"], memu_env["MEMU_EMBED_MODEL"], memu_env["MEMU_BASE_URL"])
    if config_unreadable:
        pass
    elif profile != (config.get("MEMU_EMBED_PROVIDER"), config.get("MEMU_EMBED_MODEL"), config.get("MEMU_BASE_URL")):
        report.fail("embedding profile", f"hook memu.env {profile} differs from {config_path}; rerun setup")
    else:
        report.ok("embedding profile", f"{profile[0]} {profile[1]} at {profile[2]}")
    installed_commit = embedding.commit_in(Path(settings.direct_url))
    pinned = embedding.pinned_memu_commit()
    if installed_commit != settings.memu_commit:
        report.fail("memU commit", f"installed {installed_commit} differs from the hook's {settings.memu_commit}: the memU installation changed since setup; rerun setup")
    elif installed_commit != pinned:
        report.fail("memU commit", f"installed {installed_commit} is not the pinned {pinned}; rerun setup")
    else:
        report.ok("memU commit", installed_commit)
    manifest = index.current_manifest(state)
    if manifest is None:
        report.fail("fingerprint", "no readable current manifest")
    elif manifest.fingerprint is None or manifest.memu_commit is None:
        report.fail("fingerprint", f"manifest records no embedding fingerprint or memU commit; run: {command()} rebuild --force")
    else:
        try:
            live = embedding.fingerprint(config) if config else None
        except MemsyncError as error:
            live = None
            report.fail("fingerprint", f"embedding endpoint unreachable or unconfigured: {error}")
        if live is not None:
            if live != manifest.fingerprint:
                report.fail("fingerprint", f"index {manifest.fingerprint.model} dim {manifest.fingerprint.dim} probe {manifest.fingerprint.probe_sha256[:12]} differs from the live endpoint ({live.model} dim {live.dim} probe {live.probe_sha256[:12]}); run: {command()} rebuild --force")
            else:
                report.ok("fingerprint", f"matches the live endpoint (dim {live.dim})")
        if manifest.memu_commit != installed_commit:
            report.fail("index memU commit", f"index built by {manifest.memu_commit}, installed {installed_commit}; run: {command()} rebuild --force")
    stale = False
    unreadable = False
    entries: list[records.Entry] = []
    try:
        entries = records.scan(store)
        stale = manifest is None or manifest.digest != records.digest(entries)
    except MemsyncError as error:
        unreadable = stale = True
        report.fail("records", str(error))
    if unreadable:
        report.fail("index", "unknown (records unreadable)")
    elif stale:
        report.fail("index", f"stale: the manifest's record digest differs from the tree; run: {command()} rebuild")
    probes = [e.record.key for e in entries if e.record.name.startswith("silex-probe-")]
    if probes:
        report.warn("probe records", "; ".join(f"{command()} forget {key}" for key in probes))
    try:
        generation = hook.resolve_current(settings)
    except hook.GateFailure as failure:
        report.fail("index", gate_categories()[failure.key])
        report.fail("retrieval", "not run")
        return report
    category = structure_category(hook, settings, memu_env, generation, None)
    if category is None and not stale:
        try:
            content = content_failure(hook, generation, entries)
        except sqlite3.Error:
            content = "sqlite"
        if content:
            category = f"segments: {content}"
    if category:
        report.fail("index", f"failed ({category})")
        report.fail("retrieval", "not run")
        return report
    if not unreadable:
        report.ok("index", "ok")
    try:
        proc = subprocess.run(
            [settings.python, "-I", str(version / "codex_prompt_hook.py"), "silex-memory-self-check", str(generation)],
            env={"HOME": str(home), "PATH": settings.child_path},
            capture_output=True,
            timeout=SELF_CHECK_TIMEOUT,
        )
        outcome = json.loads(proc.stdout.decode("utf-8"))
        ok = proc.returncode == 0 and outcome.get("outcome") == "ok"
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        ok, outcome = False, {"category": "self-check did not answer"}
    if ok:
        report.ok("retrieval", "ok (no records)" if not entries and not unreadable else "ok")
    else:
        report.fail("retrieval", f"failed ({outcome.get('category')})")
    return report
