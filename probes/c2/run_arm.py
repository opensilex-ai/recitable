"""Run one C2 arm on the frozen snapshot set.

This is a measurement driver, not shipped capture code.  It seeds an arm state with the
frozen snapshot.json/input-*.json files (the F1 layout), applies the session allowlist
and the fleet-marker turn filter, and calls the shipped `cli.run_capture` unchanged.

The regex arm replaces all five server helpers and `extract.ask`, so it starts no
server.  A quarantined snapshot gets one retry; a snapshot still quarantined is written
to the shared exclusions file and removed from later arms.  The candidate pool is not
read here: report.py rebuilds it from each retained snapshot's merged-*.json.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
from datetime import datetime, timezone
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Sequence

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import common  # noqa: E402

from memsync import records  # noqa: E402
from memsync.capture import cli, extract, server, state, transcripts  # noqa: E402


ARMS = ("current-a", "current-b", "tight", "regex", "typed")
PROMPT_CURRENT = common.REPO / "memsync" / "capture" / "prompt.txt"
PROMPT_TIGHT = HERE / "prompt-tight.txt"
PROMPT_TYPED = HERE / "prompt-typed.txt"
MARKERS = HERE / "fleet_markers.txt"
REGEX_PATTERNS = HERE / "regex_patterns.txt"


class _FakeServer:
    def __init__(self, model: str, port: int):
        self.model = model
        self.model_digest = "d" * 64
        self.port = port

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _load_fake() -> None:
    """Tests only: let tests/capture_driver.py install its fake server and scripted ask."""
    if not os.environ.get("CAPTURE_FAKE_CALLS"):
        raise common.C2Error("fake-needs-CAPTURE_FAKE_CALLS")
    path = common.REPO / "tests" / "capture_driver.py"
    spec = importlib.util.spec_from_file_location("c2_fake_capture_driver", path)
    if spec is None or spec.loader is None:
        raise common.C2Error("fake-driver-missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)


def _read_manifest(frozen: Path) -> dict:
    manifest = common.read_json(Path(frozen) / "manifest.json")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise common.C2Error("manifest")
    counts = manifest.get("counts")
    if not isinstance(counts, dict) or not isinstance(counts.get("expected"), dict) or not isinstance(counts.get("actual"), dict):
        raise common.C2Error("manifest-counts")
    if counts["expected"] != counts["actual"]:
        raise common.C2Error("manifest-counts-differ")
    if not isinstance(manifest.get("commit"), str) or not isinstance(manifest.get("code_identity"), str):
        raise common.C2Error("manifest-provenance")
    return manifest


def _snapshot_meta(path: Path) -> state.SnapshotMeta:
    data = common.read_json(path)
    try:
        return state.SnapshotMeta.from_json(data)
    except (TypeError, KeyError):
        raise common.C2Error("snapshot-json") from None


def _copy_checked(src: Path, dst: Path, expected: dict[str, str], rel: str) -> None:
    if dst.exists():
        if common.sha256_file(dst) != expected.get(rel):
            raise common.C2Error("seed-hash")
        return
    if rel not in expected:
        raise common.C2Error("seed-manifest-missing")
    common.copy_private(src, dst)
    if common.sha256_file(dst) != expected[rel]:
        raise common.C2Error("seed-hash")


def seed(c2_root: Path, frozen: Path, lay: state.Layout, commit: str = "test",
         code_identity: str = "test") -> dict:
    """Copy only allowlisted snapshots, and verify every copied frozen file by sha256."""
    manifest = _read_manifest(frozen)
    if manifest.get("code_identity") != code_identity:
        raise common.C2Error("manifest-identity-mismatch")
    allow = common.load_allowlist(c2_root)
    allow_set = set(allow)
    seeded_tkeys: list[str] = []
    seeded_skeys: list[str] = []
    seeded_chunks = 0
    seeded_inputs = 0
    skipped_tkeys = 0
    skipped_snapshots = 0
    frozen_snaps = Path(frozen) / "snapshots"
    for tdir in sorted(p for p in frozen_snaps.iterdir() if p.is_dir()):
        if tdir.name not in allow_set:
            skipped_tkeys += 1
            skipped_snapshots += sum(1 for p in tdir.iterdir() if p.is_dir())
            continue
        seeded_tkeys.append(tdir.name)
        for sdir in sorted(p for p in tdir.iterdir() if p.is_dir()):
            snap_src = sdir / "snapshot.json"
            if not snap_src.is_file():
                raise common.C2Error("snapshot-json-missing")
            meta = _snapshot_meta(snap_src)
            seeded_skeys.append(meta.skey)
            seeded_chunks += len(meta.chunks)
            out_dir = lay.snapshot_dir(tdir.name, meta.skey)
            common.ensure_private_dir(out_dir, c2_root)
            _copy_checked(snap_src, out_dir / "snapshot.json", manifest["files"],
                          common.target_rel(tdir.name, sdir.name, "snapshot.json"))
            for src in sorted(sdir.glob("input-*.json")):
                rel = common.target_rel(tdir.name, sdir.name, src.name)
                _copy_checked(src, out_dir / src.name, manifest["files"], rel)
                seeded_inputs += 1
    # A changed allowlist or a stale freeze must not leave an old transcript in the arm.
    if lay.snapshots.is_dir():
        seeded_set = set(seeded_skeys)
        for tdir in list(p for p in lay.snapshots.iterdir() if p.is_dir()):
            if tdir.name not in allow_set:
                shutil.rmtree(tdir)
                continue
            for sdir in list(p for p in tdir.iterdir() if p.is_dir()):
                if sdir.name not in seeded_set:
                    shutil.rmtree(sdir)
            if not any(tdir.iterdir()):
                tdir.rmdir()
    return {
        "tkeys": seeded_tkeys,
        "skeys": seeded_skeys,
        "chunks": seeded_chunks,
        "inputs": seeded_inputs,
        "allowlist_tkeys": len(allow),
        "skipped_tkeys": skipped_tkeys,
        "skipped_snapshots": skipped_snapshots,
    }


def _excluded(c2_root: Path) -> dict[str, dict]:
    data = common.read_json(Path(c2_root) / "exclusions.json", {"skeys": {}})
    if not isinstance(data, dict) or not isinstance(data.get("skeys"), dict):
        return {}
    return {str(k): v for k, v in data["skeys"].items() if isinstance(v, dict)}


def _write_excluded(c2_root: Path, exclusions: dict[str, dict]) -> None:
    common.write_json(Path(c2_root) / "exclusions.json", {"version": 1, "skeys": dict(sorted(exclusions.items()))})


def _remove_excluded(lay: state.Layout, exclusions: dict[str, dict]) -> None:
    if not lay.snapshots.is_dir():
        return
    for tdir in list(p for p in lay.snapshots.iterdir() if p.is_dir()):
        for sdir in list(p for p in tdir.iterdir() if p.is_dir()):
            if sdir.name in exclusions:
                shutil.rmtree(sdir)
        if not any(tdir.iterdir()):
            tdir.rmdir()


def _static_filter_counts(lay: state.Layout, markers: list[re.Pattern[str]]) -> dict[str, int]:
    counts: dict[str, int] = {"user_turns": 0, "dropped": 0}
    if not lay.snapshots.is_dir():
        return counts
    for sdir in sorted(lay.snapshots.glob("*/*")):
        if not sdir.is_dir():
            continue
        for path in sorted(sdir.glob("input-*.json")):
            data = common.read_json(path)
            if not isinstance(data, list):
                continue
            for turn in data:
                if not isinstance(turn, dict) or turn.get("role") != "user" or not isinstance(turn.get("text"), str):
                    continue
                counts["user_turns"] += 1
                for index, pattern in enumerate(markers):
                    if pattern.search(turn["text"]):
                        counts["dropped"] += 1
                        key = f"marker_{index}"
                        counts[key] = counts.get(key, 0) + 1
                        break
    return counts


def _filter_wrapper(base: Callable[..., extract.Answer], markers: list[re.Pattern[str]]) -> Callable[..., extract.Answer]:
    def wrapped(settings, lay, url, model, turns: Sequence[state.Turn], env_extra=None):
        kept = []
        for turn in turns:
            if turn.role == "user" and any(pattern.search(turn.text) for pattern in markers):
                continue
            kept.append(turn)
        if not any(t.role == "user" for t in kept):
            return extract.Answer("ok", "", (), {}, "", 0, 0, "", 0.0)
        return base(settings, lay, url, model, tuple(kept), env_extra)

    return wrapped


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[。！？])|(?<=[.!?])\s+|\n+", text) if part.strip()]


def _regex_ask(patterns: list[re.Pattern[str]], counter: list[int], counts: dict[str, int]) -> Callable[..., extract.Answer]:
    def ask(settings, lay, url, model, turns: Sequence[state.Turn], env_extra=None):
        proposals: list[state.Proposal] = []
        for turn in turns:
            if turn.role != "user" or len(turn.text) > 300:
                continue
            counts["regex_turns"] = counts.get("regex_turns", 0) + 1
            for sentence in _sentences(turn.text):
                if not any(pattern.search(sentence) for pattern in patterns):
                    continue
                counter[0] += 1
                name = f"regex-{counter[0]}"
                description = sentence[:80]
                where = f"regex proposal {name}"
                try:
                    record = records.validate_fields("memory", name, description, "capture regex", sentence, where)
                except Exception:
                    counts["regex_dropped"] = counts.get("regex_dropped", 0) + 1
                    continue
                proposals.append(state.Proposal(name=record.name, description=record.description, body=record.body))
                counts["regex_matches"] = counts.get("regex_matches", 0) + 1
        return extract.Answer("ok", "", tuple(proposals), {}, "", 0, 0, "", 0.0)

    return ask


@contextmanager
def _running(lay, settings):
    yield _FakeServer(settings.model, int(settings.port))


def _install_regex(patterns: list[re.Pattern[str]], counter: list[int], counts: dict[str, int]) -> None:
    server.running = _running
    server.check = lambda s: None
    server.log_size = lambda s: 0
    server.truncated_since = lambda s, offset: False
    server.peak_rss_mb = lambda s: 0
    extract.ask = _regex_ask(patterns, counter, counts)


def _run(settings: state.Settings, home: Path, out: Callable[[str], None]) -> int:
    return cli.run_capture(settings, home=home, since=None, idle=0, budget=14400, out=out)


def _quarantined(lay: state.Layout) -> list[tuple[str, str]]:
    return state.snapshots_in(lay, "quarantined")


def _complete(lay: state.Layout, exclusions: dict[str, dict]) -> bool:
    if not lay.snapshots.is_dir():
        return True
    for tdir in (p for p in lay.snapshots.iterdir() if p.is_dir()):
        for sdir in (p for p in tdir.iterdir() if p.is_dir()):
            if sdir.name in exclusions:
                continue
            if not (sdir / "done.json").is_file():
                return False
    return True


def _meta(c2_root: Path, arm: str, seeded: dict, filter_counts: dict, exclusions: dict[str, dict],
          complete: bool, codes: list[int], prompt: str, pool_count: int, commit: str,
          code_identity: str, pins: dict[str, str], guard: str, prompt_sha256: str,
          regex_counts: dict[str, int] | None = None) -> None:
    excluded_chunks = 0
    for skey, info in exclusions.items():
        try:
            excluded_chunks += int(info.get("chunks") or 0)
        except (TypeError, ValueError):
            pass
    common.write_json(common.arm_dir(c2_root, arm) / "meta.json", {
        "version": 1,
        "arm": arm,
        "commit": commit,
        "code_identity": code_identity,
        "pins": pins,
        "guard": guard,
        "prompt": prompt,
        "prompt_sha256": prompt_sha256,
        "seeded": seeded,
        "filter": dict(sorted(filter_counts.items())),
        "excluded_skeys": sorted(exclusions),
        "excluded_chunks": excluded_chunks,
        "seeded_chunks": int(seeded.get("chunks") or 0),
        "complete": bool(complete),
        "pool_candidates": int(pool_count),
        "run_codes": codes,
        "regex": dict(sorted((regex_counts or {}).items())),
    })


def build_pool(arm: Path, exclusions: dict[str, dict]) -> list[dict]:
    """The arm's retained candidate pool, rebuilt from merged files, never candidates/."""
    import report as report_mod

    return report_mod.build_pool(arm, exclusions)


def _retries_path(c2_root: Path, arm: str) -> Path:
    return common.arm_dir(c2_root, arm) / "retries.json"


def _read_retries(c2_root: Path, arm: str) -> dict[str, int]:
    data = common.read_json(_retries_path(c2_root, arm), {"version": 1, "retried": {}})
    if not isinstance(data, dict) or not isinstance(data.get("retried"), dict):
        raise common.C2Error("retries")
    out: dict[str, int] = {}
    for key, value in data["retried"].items():
        if isinstance(key, str) and isinstance(value, int) and value >= 1:
            out[key] = value
    return out


def _write_retries(c2_root: Path, arm: str, retried: dict[str, int]) -> None:
    common.write_json(_retries_path(c2_root, arm), {"version": 1, "retried": dict(sorted(retried.items()))})


def _remove_arm_exclusions(c2_root: Path, arm: str) -> set[str]:
    path = Path(c2_root) / "exclusions.json"
    data = common.read_json(path, {"version": 1, "skeys": {}})
    if not isinstance(data, dict):
        data = {"version": 1, "skeys": {}}
    skeks = data.get("skeys")
    if not isinstance(skeks, dict):
        skeks = {}
        data["skeys"] = skeks
    removed = {key for key, info in skeks.items()
               if isinstance(info, dict) and info.get("arm") == arm}
    if removed:
        for key in removed:
            del skeks[key]
        common.write_json(path, data)
    return removed


def _mark_recompute(c2_root: Path, current_arm: str, removed: set[str]) -> None:
    if not removed:
        return
    for path in Path(c2_root).glob("arm-*/meta.json"):
        if path.parent.name == f"arm-{current_arm}":
            continue
        meta = common.read_json(path, {})
        if isinstance(meta, dict) and set(meta.get("excluded_skeys") or []) & removed:
            meta["recompute_required"] = True
            common.write_json(path, meta)


def run_arm(c2_root: Path, capture_root: Path, frozen: Path, arm: str, fake: bool = False,
            guard: Callable[[], dict[str, str]] | None = None, commit: str = "test",
            code_identity: str = "test") -> dict:
    # The frozen corpus was projected before snapshots carried a rule mark, and capture discards or refuses an open
    # snapshot older than the current rule. This replay is deliberate, so it runs under the rule of the corpus.
    current, transcripts.PROJECTION_RULE = transcripts.PROJECTION_RULE, 0
    try:
        return _run_arm(c2_root, capture_root, frozen, arm, fake=fake, guard=guard, commit=commit,
                        code_identity=code_identity)
    finally:
        transcripts.PROJECTION_RULE = current


def _run_arm(c2_root: Path, capture_root: Path, frozen: Path, arm: str, fake: bool = False,
            guard: Callable[[], dict[str, str]] | None = None, commit: str = "test",
            code_identity: str = "test") -> dict:
    if arm not in ARMS:
        raise common.C2Error("unknown-arm")
    c2_root = Path(c2_root)
    frozen = Path(frozen)
    if fake:
        _load_fake()
    settings = common.arm_settings(c2_root, arm)
    common.assert_arm(settings, c2_root)
    arm_path = common.arm_dir(c2_root, arm)
    existing = common.read_json(arm_path / "meta.json")
    if isinstance(existing, dict) and existing.get("code_identity") != code_identity:
        raise common.C2Error("arm-identity-mismatch")
    guard_record = common.read_json(arm_path / "guard.json", {})
    failed = ((isinstance(existing, dict) and existing.get("guard") == "failed")
              or (isinstance(guard_record, dict) and guard_record.get("guard") == "failed"))
    other_arms = [path.parent.name[4:] for path in Path(c2_root).glob("arm-*/meta.json")
                  if path.parent.name != f"arm-{arm}"]
    pins = common.check_pins(c2_root, other_arms, frozen, code_identity)
    binding = {"version": 1, "code_identity": code_identity, "pins": pins}
    binding_path = arm_path / "binding.json"
    existing_binding = common.read_json(binding_path)
    if isinstance(existing_binding, dict) and existing_binding != binding:
        raise common.C2Error("arm-binding-mismatch")
    common.write_json(binding_path, binding)
    before = {} if fake else (guard or common.realhome_fingerprint)()
    guard_before_path = arm_path / "guard-before.json"
    persisted = common.read_json(guard_before_path)
    if failed or persisted is None:
        common.write_json(guard_before_path, before)
    elif persisted != before:
        common.write_json(arm_path / "guard.json", {"guard": "failed"})
        raise common.C2Error("arm-guard-baseline")
    lay = state.layout(settings.state, settings.repo)
    try:
        if failed:
            discard = arm_path / f"discarded-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
            common.ensure_private_dir(discard, arm_path)
            if lay.root.exists():
                shutil.move(str(lay.root), str(discard / "capture"))
            retries_path = _retries_path(c2_root, arm)
            if retries_path.exists():
                shutil.move(str(retries_path), str(discard / "retries.json"))
            _mark_recompute(c2_root, arm, _remove_arm_exclusions(c2_root, arm))
        seeded = seed(c2_root, frozen, lay, commit, code_identity)
        exclusions = _excluded(c2_root)
        _remove_excluded(lay, exclusions)
        markers = common.load_markers(MARKERS)
        filter_counts = _static_filter_counts(lay, markers)
        regex_counts: dict[str, int] = {}
        if arm == "regex":
            patterns = common.load_patterns(REGEX_PATTERNS)
            _install_regex(patterns, [0], regex_counts)
            extract.ask = _filter_wrapper(extract.ask, markers)
            prompt = "regex"
        else:
            if arm == "tight":
                extract.PROMPT_PATH = PROMPT_TIGHT
                prompt = "tight"
            elif arm == "typed":
                extract.PROMPT_PATH = PROMPT_TYPED
                prompt = "typed"
            else:
                extract.PROMPT_PATH = PROMPT_CURRENT
                prompt = "current"
            extract.ask = _filter_wrapper(extract.ask, markers)
        prompt_sha256 = extract.prompt_sha256()
        home = common.arm_dir(c2_root, arm) / "home"
        common.ensure_private_dir(home, c2_root)
        out = common.out
        codes: list[int] = [_run(settings, home, out)]
        retried = _read_retries(c2_root, arm)
        while True:
            todo = [(tkey, skey) for tkey, skey in _quarantined(lay) if skey not in retried]
            if not todo:
                break
            for tkey, skey in todo:
                cli.retry(settings, skey, out)
                retried[skey] = retried.get(skey, 0) + 1
                _write_retries(c2_root, arm, retried)
            codes.append(_run(settings, home, out))
        still = _quarantined(lay)
        new = dict(exclusions)
        for tkey, skey in still:
            if skey in new:
                continue
            meta = state.read_snapshot(lay, tkey, skey)
            new[skey] = {"tkey": tkey, "chunks": len(meta.chunks) if meta is not None else 0, "arm": arm}
        if new != exclusions:
            _write_excluded(c2_root, new)
        _remove_excluded(lay, new)
        arm_path = common.arm_dir(c2_root, arm)
        pool = build_pool(arm_path, new)
        complete = _complete(lay, new) and all(code == 0 for code in codes)
        guard_ok = True
        if not fake:
            guard_ok = before == (guard or common.realhome_fingerprint)()
        _meta(c2_root, arm, seeded, filter_counts, new, bool(complete and guard_ok), codes, prompt,
              len(pool), commit, code_identity, pins, "ok" if guard_ok else "failed", prompt_sha256,
              regex_counts)
        common.write_json(arm_path / "guard.json", {"guard": "ok" if guard_ok else "failed"})
        if not guard_ok:
            raise common.C2Error(f"realhome-changed:{arm}")
        common.out(
            f"arm {arm}: candidates {len(pool)} complete {int(complete)} "
            f"excluded {len(new)} runs {len(codes)}"
        )
        return {"arm": arm, "complete": bool(complete and guard_ok), "excluded": sorted(new), "codes": codes,
                "pool": len(pool), "guard": "ok"}
    except BaseException:
        common.write_json(arm_path / "guard.json", {"guard": "failed"})
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="run one C2 capture arm")
    parser.add_argument("arm", choices=ARMS)
    parser.add_argument("--c2-root", type=Path, default=common.C2_ROOT)
    parser.add_argument("--capture-root", type=Path, default=common.CAPTURE_ROOT)
    parser.add_argument("--frozen", type=Path, default=None)
    parser.add_argument("--skip-preconditions", action="store_true", help="tests only")
    parser.add_argument("--fake", action="store_true", help="tests only: tests/capture_driver.py")
    args = parser.parse_args(argv)
    frozen = args.frozen or (args.c2_root / "frozen")
    if args.skip_preconditions:
        prov = common.git_provenance(check=False)
    else:
        prov = common.preconditions(args.c2_root, args.capture_root)
    result = run_arm(args.c2_root, args.capture_root, frozen, args.arm, args.fake, commit=prov["commit"],
                     code_identity=prov["code_identity"])
    if not result["complete"] or any(code != 0 for code in result["codes"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(common.top_level(lambda: main()))
