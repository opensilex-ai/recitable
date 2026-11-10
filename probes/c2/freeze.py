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
import os
import shutil
import sys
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


def main(argv: list[str] | None = None) -> int:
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
