"""Freeze the exact snapshot inputs T8 fed the model.

The frozen tree keeps only `snapshot.json` and `input-*.json`, because a snapshot dir
with only those is "unfinished" and `run_capture` re-extracts exactly those chunks
(plan F1).  Results, merged files, done markers and failures are deliberately left
behind: the retest must re-run the model, not reuse T8's answers.

The count is a guard, not a guess: the real corpus is 35 snapshots / 133 inputs
(F6).  Tests pass a smaller expected pair and tmp roots.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import common  # noqa: E402

DEFAULT_EXPECT_SNAPSHOTS = 35
DEFAULT_EXPECT_INPUTS = 133


def freeze(source: Path, dest: Path, expected_snapshots: int = DEFAULT_EXPECT_SNAPSHOTS,
           expected_inputs: int = DEFAULT_EXPECT_INPUTS, commit: str = "test",
           code_identity: str = "test") -> dict:
    source = Path(source)
    dest = Path(dest)
    if source.is_symlink() or not source.is_dir():
        raise common.C2Error("source-missing")
    if dest.name != "frozen":
        raise common.C2Error("dest-not-frozen")
    if dest.is_symlink():
        raise common.C2Error("dest-symlink")
    temp = dest.parent / f".{dest.name}.tmp-{os.getpid()}"
    if temp.exists():
        shutil.rmtree(temp)
    common.ensure_private_dir(temp, dest.parent)
    frozen_snapshots = temp / "snapshots"
    common.ensure_private_dir(frozen_snapshots, dest.parent)
    files: dict[str, str] = {}
    snapshots: list[str] = []
    inputs = 0
    for tdir in sorted(p for p in source.iterdir() if p.is_dir()):
        for sdir in sorted(p for p in tdir.iterdir() if p.is_dir()):
            snap = sdir / "snapshot.json"
            if not snap.is_file():
                raise common.C2Error("snapshot-json-missing")
            rel_dir = common.snapshot_rel(tdir.name, sdir.name)
            out_dir = frozen_snapshots / tdir.name / sdir.name
            common.ensure_private_dir(out_dir, dest.parent)
            for src in [snap, *sorted(sdir.glob("input-*.json"))]:
                if not src.is_file():
                    continue
                rel = f"{rel_dir}/{src.name}"
                dst = frozen_snapshots / tdir.name / sdir.name / src.name
                common.copy_private(src, dst)
                files[rel] = common.sha256_file(dst)
                if src.name.startswith("input-") and src.name.endswith(".json"):
                    inputs += 1
            snapshots.append(rel_dir)
    manifest = {
        "version": 1,
        "commit": commit,
        "code_identity": code_identity,
        "snapshots": sorted(snapshots),
        "files": dict(sorted(files.items())),
        "counts": {"expected": {"snapshots": expected_snapshots, "inputs": expected_inputs},
                   "actual": {"snapshots": len(snapshots), "inputs": inputs}},
    }
    common.write_json(temp / "manifest.json", manifest)
    if len(snapshots) != expected_snapshots or inputs != expected_inputs:
        shutil.rmtree(temp)
        raise common.C2Error(
            f"expected {expected_snapshots} snapshots / {expected_inputs} inputs, "
            f"got {len(snapshots)} / {inputs}"
        )
    if dest.exists():
        shutil.rmtree(dest)
    os.replace(temp, dest)
    return {"snapshots": len(snapshots), "inputs": inputs}


def rebind(source: Path, dest: Path, commit: str = "test",
           code_identity: str = "test") -> dict:
    """Copy an existing frozen corpus into a new root, without reading live inputs."""
    source = Path(source)
    dest = Path(dest)
    if source.is_symlink() or not source.is_dir():
        raise common.C2Error("source-missing")
    if dest.is_symlink():
        raise common.C2Error("dest-symlink")
    source_root = source.resolve()
    dest_root = dest.resolve()
    if dest_root.is_relative_to(source_root) or source_root.is_relative_to(dest_root):
        raise common.C2Error("rebind-root-overlap")
    if dest.exists() and not dest.is_dir():
        raise common.C2Error("dest-not-dir")
    frozen = dest / "frozen"
    if frozen.exists() or frozen.is_symlink():
        raise common.C2Error("dest-exists")
    if any((dest / name).exists() or (dest / name).is_symlink() for name in ("recall.json", "allowlist.json")):
        raise common.C2Error("dest-exists")
    old_frozen = source / "frozen"
    if old_frozen.is_symlink() or not old_frozen.is_dir():
        raise common.C2Error("source-missing")
    manifest_path = old_frozen / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise common.C2Error("manifest")
    manifest_bytes = manifest_path.read_bytes()
    try:
        manifest = json.loads(manifest_bytes)
    except (ValueError, UnicodeDecodeError):
        raise common.C2Error("manifest") from None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise common.C2Error("manifest")
    if not isinstance(manifest.get("snapshots"), list):
        raise common.C2Error("manifest")
    if not isinstance(manifest.get("commit"), str) or not isinstance(manifest.get("code_identity"), str):
        raise common.C2Error("manifest-provenance")
    counts = manifest.get("counts")
    if not isinstance(counts, dict):
        raise common.C2Error("manifest-counts")
    for key in ("expected", "actual"):
        group = counts.get(key)
        if not isinstance(group, dict) or not all(
                isinstance(group.get(name), int) and group[name] >= 0
                for name in ("snapshots", "inputs")):
            raise common.C2Error("manifest-counts")

    common.ensure_private_dir(dest)
    temp = Path(tempfile.mkdtemp(prefix=".rebind.tmp-", dir=dest))
    try:
        common.ensure_private_dir(temp, dest)
        staged_frozen = temp / "frozen"
        common.ensure_private_dir(staged_frozen, dest)
        copied: dict[str, str] = {}
        for src in sorted(old_frozen.rglob("*")):
            if src.is_symlink():
                raise common.C2Error("rebind-symlink")
            rel = src.relative_to(old_frozen)
            dst = staged_frozen / rel
            if src.is_dir():
                common.ensure_private_dir(dst, dest)
            elif src.is_file():
                if src == manifest_path:
                    continue
                common.copy_private(src, dst)
                copied[rel.as_posix()] = common.sha256_file(dst)
            else:
                raise common.C2Error("rebind-file")
        if set(copied) != set(manifest["files"]):
            raise common.C2Error("rebind-files-differ")
        if copied != manifest["files"]:
            raise common.C2Error("rebind-hash")

        rebound = {
            **manifest,
            "commit": commit,
            "code_identity": code_identity,
            "rebound_from": {
                "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
                "code_identity": manifest["code_identity"],
                "commit": manifest["commit"],
            },
        }
        common.write_json(staged_frozen / "manifest.json", rebound)
        for name in ("recall.json", "allowlist.json"):
            src = source / name
            if src.is_symlink() or not src.is_file():
                raise common.C2Error("rebind-input-missing")
            digest = common.sha256_file(src)
            common.copy_private(src, temp / name)
            if common.sha256_file(temp / name) != digest:
                raise common.C2Error("rebind-input-hash")

        if frozen.exists() or frozen.is_symlink():
            raise common.C2Error("dest-exists")
        for name in ("recall.json", "allowlist.json"):
            os.replace(temp / name, dest / name)
        os.replace(staged_frozen, frozen)
    finally:
        shutil.rmtree(temp)
    return {"snapshots": counts["actual"]["snapshots"], "inputs": counts["actual"]["inputs"]}


def _rebind_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="rebind a frozen C2 corpus", prog="freeze.py rebind")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--skip-preconditions", action="store_true", help="tests only")
    args = parser.parse_args(argv)
    if args.skip_preconditions:
        prov = common.git_provenance(check=False)
    else:
        prov = common.preconditions(args.dest)
    counts = rebind(args.source, args.dest, commit=prov["commit"], code_identity=prov["code_identity"])
    common.out(f"frozen: {counts['snapshots']} snapshots, {counts['inputs']} inputs")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "rebind":
        return _rebind_main(argv[1:])
    parser = argparse.ArgumentParser(description="freeze the T8 snapshot inputs")
    parser.add_argument("--source", type=Path, default=common.CAPTURE_ROOT / "snapshots")
    parser.add_argument("--dest", type=Path, default=common.FROZEN)
    parser.add_argument("--expect-snapshots", type=int, default=DEFAULT_EXPECT_SNAPSHOTS)
    parser.add_argument("--expect-inputs", type=int, default=DEFAULT_EXPECT_INPUTS)
    parser.add_argument("--skip-preconditions", action="store_true", help="tests only")
    args = parser.parse_args(argv)
    if args.skip_preconditions:
        prov = common.git_provenance(check=False)
    else:
        prov = common.preconditions(args.dest.parent, args.source.parent)
    counts = freeze(args.source, args.dest, args.expect_snapshots, args.expect_inputs, commit=prov["commit"],
                    code_identity=prov["code_identity"])
    common.out(f"frozen: {counts['snapshots']} snapshots, {counts['inputs']} inputs")
    return 0


if __name__ == "__main__":
    raise SystemExit(common.top_level(lambda: main()))
