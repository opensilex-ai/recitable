"""Freeze copies exactly the two input files, with modes, counts and a sha256 manifest."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

import common  # noqa: E402
import freeze  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "c2" / "frozen"


def test_freeze_fixture_copy_and_manifest(tmp_path):
    dest = tmp_path / "c2" / "frozen"
    counts = freeze.freeze(FIXTURE / "snapshots", dest, 4, 8, commit="abc")
    assert counts == {"snapshots": 4, "inputs": 8}
    manifest = json.loads((dest / "manifest.json").read_text())
    assert manifest["commit"] == "abc"
    assert manifest["counts"] == {"expected": {"snapshots": 4, "inputs": 8},
                                  "actual": {"snapshots": 4, "inputs": 8}}
    assert len(manifest["snapshots"]) == 4
    assert len(manifest["files"]) == 12
    assert dest.stat().st_mode & 0o777 == 0o700
    for rel, digest in manifest["files"].items():
        path = dest / rel
        assert path.is_file()
        assert path.stat().st_mode & 0o777 == 0o600
        assert len(digest) == 64
    assert not list(dest.rglob("done.json"))
    assert not list(dest.rglob("merged-*.json"))


def test_freeze_refuses_a_wrong_count_without_a_dest(tmp_path):
    dest = tmp_path / "frozen"
    with pytest.raises(Exception):
        freeze.freeze(FIXTURE / "snapshots", dest, 3, 8)
    assert not dest.exists()
    with pytest.raises(Exception):
        freeze.freeze(FIXTURE / "snapshots", dest, 4, 7)
    assert not dest.exists()


def test_freeze_defaults_are_the_real_counts():
    assert freeze.DEFAULT_EXPECT_SNAPSHOTS == 35
    assert freeze.DEFAULT_EXPECT_INPUTS == 133


def test_freeze_count_failure_does_not_print_sentinel(tmp_path):
    import io
    from contextlib import redirect_stderr, redirect_stdout
    import common

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = common.top_level(lambda: freeze.freeze(FIXTURE / "snapshots", tmp_path / "frozen", 3, 8))
    assert code == 1
    assert "SENTINEL-c2-7f3a9e" not in out.getvalue() + err.getvalue()


def test_freeze_manifest_records_code_identity(tmp_path):
    dest = tmp_path / "c2" / "frozen"
    freeze.freeze(FIXTURE / "snapshots", dest, 4, 8, commit="c", code_identity="identity")
    manifest = json.loads((dest / "manifest.json").read_text())
    assert manifest["commit"] == "c" and manifest["code_identity"] == "identity"
    assert (dest.parent).stat().st_mode & 0o777 == 0o700


def _rebind_source(tmp_path: Path) -> Path:
    source = tmp_path / "old"
    freeze.freeze(FIXTURE / "snapshots", source / "frozen", 4, 8,
                  commit="old-commit", code_identity="old-identity")
    common.copy_private(FIXTURE / "allowlist.json", source / "allowlist.json")
    common.write_json(source / "recall.json", {
        "facts": [{"id": f"R{n:02d}", "fact": f"fact {n}"} for n in range(1, 21)],
        "allowlist_sha256": common.sha256_file(source / "allowlist.json"),
    })
    return source


def _tree_state(root: Path) -> dict[str, tuple[int, bytes | None]]:
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_mode & 0o777,
            path.read_bytes() if path.is_file() else None,
        )
        for path in [root, *sorted(root.rglob("*"))]
    }


def test_rebind_provenance_hashes_modes_and_source_unchanged(tmp_path):
    source = _rebind_source(tmp_path)
    manifest_path = source / "frozen" / "manifest.json"
    # The provenance hash must cover the original bytes, not re-serialized JSON.
    manifest_path.write_bytes(b" \n" + manifest_path.read_bytes())
    old_manifest = common.read_json(manifest_path)
    manifest_sha256 = common.sha256_file(manifest_path)
    before = _tree_state(source)
    dest = tmp_path / "new"

    counts = freeze.rebind(source, dest, commit="new-commit", code_identity="new-identity")

    assert counts == {"snapshots": 4, "inputs": 8}
    manifest = common.read_json(dest / "frozen" / "manifest.json")
    assert manifest["commit"] == "new-commit"
    assert manifest["code_identity"] == "new-identity"
    assert manifest["rebound_from"] == {
        "manifest_sha256": manifest_sha256,
        "code_identity": "old-identity",
        "commit": "old-commit",
    }
    for key in ("snapshots", "files", "counts"):
        assert manifest[key] == old_manifest[key]
    for rel, digest in manifest["files"].items():
        assert common.sha256_file(dest / "frozen" / rel) == digest
    for name in ("recall.json", "allowlist.json"):
        assert common.sha256_file(dest / name) == common.sha256_file(source / name)
    for path in [dest, *dest.rglob("*")]:
        assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)
    assert not list(dest.glob(".rebind.tmp-*"))
    assert _tree_state(source) == before


@pytest.mark.parametrize("damage", ["changed", "missing", "extra"])
def test_rebind_refuses_damaged_frozen_tree_without_partial_dest(tmp_path, damage):
    source = _rebind_source(tmp_path)
    manifest = common.read_json(source / "frozen" / "manifest.json")
    rel = next(rel for rel in sorted(manifest["files"]) if Path(rel).name.startswith("input-"))
    victim = source / "frozen" / rel
    if damage == "changed":
        data = bytearray(victim.read_bytes())
        data[0] ^= 1
        victim.write_bytes(data)
    elif damage == "missing":
        victim.unlink()
    else:
        common.write_bytes(victim.parent / "extra.json", b"{}\n")
    before = _tree_state(source)
    dest = tmp_path / "new"

    with pytest.raises(common.C2Error, match="rebind-hash" if damage == "changed" else "rebind-files-differ"):
        freeze.rebind(source, dest)

    assert not (dest / "frozen").exists()
    assert not list(dest.glob(".rebind.tmp-*"))
    assert _tree_state(source) == before


def test_rebind_refuses_existing_frozen_dest_without_changes(tmp_path):
    source = _rebind_source(tmp_path)
    dest = tmp_path / "new"
    common.write_bytes(dest / "frozen" / "keep.json", b"keep these bytes\n")
    before_source = _tree_state(source)
    before_dest = _tree_state(dest)

    with pytest.raises(common.C2Error, match="dest-exists"):
        freeze.rebind(source, dest)

    assert _tree_state(source) == before_source
    assert _tree_state(dest) == before_dest


@pytest.mark.parametrize("name", ["recall.json", "allowlist.json"])
def test_rebind_refuses_existing_input_in_dest_without_changes(tmp_path, name):
    source = _rebind_source(tmp_path)
    dest = tmp_path / "new"
    common.write_bytes(dest / name, b"keep these bytes\n")
    before_source = _tree_state(source)
    before_dest = _tree_state(dest)

    with pytest.raises(common.C2Error, match="dest-exists"):
        freeze.rebind(source, dest)

    assert _tree_state(source) == before_source
    assert _tree_state(dest) == before_dest


@pytest.mark.parametrize("nested", [False, True])
def test_rebind_refuses_writing_under_source(tmp_path, nested):
    source = _rebind_source(tmp_path)
    before = _tree_state(source)
    dest = source / "new" if nested else source

    with pytest.raises(common.C2Error, match="rebind-root-overlap"):
        freeze.rebind(source, dest)

    assert _tree_state(source) == before


@pytest.mark.parametrize("name", ["recall.json", "allowlist.json"])
def test_rebind_missing_auxiliary_file_leaves_no_frozen_dest(tmp_path, name):
    source = _rebind_source(tmp_path)
    (source / name).unlink()
    before = _tree_state(source)
    dest = tmp_path / "new"

    with pytest.raises(common.C2Error, match="rebind-input-missing"):
        freeze.rebind(source, dest)

    assert not (dest / "frozen").exists()
    assert not list(dest.glob(".rebind.tmp-*"))
    assert _tree_state(source) == before


@pytest.mark.parametrize("name", ["input-0.json", "recall.json", "allowlist.json"])
def test_rebind_checks_copied_bytes_and_cleans_up(tmp_path, monkeypatch, name):
    source = _rebind_source(tmp_path)
    before = _tree_state(source)
    dest = tmp_path / "new"
    copy_private = common.copy_private

    def corrupt_copy(src: Path, dst: Path) -> None:
        copy_private(src, dst)
        if dst.name == name:
            dst.write_bytes(dst.read_bytes() + b"x")

    monkeypatch.setattr(common, "copy_private", corrupt_copy)
    with pytest.raises(common.C2Error, match="rebind-hash" if name.startswith("input-") else "rebind-input-hash"):
        freeze.rebind(source, dest)

    assert not (dest / "frozen").exists()
    assert not (dest / "recall.json").exists()
    assert not (dest / "allowlist.json").exists()
    assert not list(dest.glob(".rebind.tmp-*"))
    assert _tree_state(source) == before


def test_rebind_main_checks_preconditions_on_new_root(tmp_path, monkeypatch):
    source = _rebind_source(tmp_path)
    dest = tmp_path / "new"
    calls = []

    def preconditions(c2_root: Path, capture_root: Path = common.CAPTURE_ROOT) -> dict:
        calls.append((c2_root, capture_root))
        return {"commit": "current-commit", "code_identity": "current-identity"}

    monkeypatch.setattr(common, "preconditions", preconditions)
    assert freeze.main(["rebind", "--source", str(source), "--dest", str(dest)]) == 0
    assert calls == [(dest, common.CAPTURE_ROOT)]
    manifest = common.read_json(dest / "frozen" / "manifest.json")
    assert manifest["commit"] == "current-commit"
    assert manifest["code_identity"] == "current-identity"


def test_rebind_main_skip_preconditions_uses_git_provenance(tmp_path, monkeypatch):
    source = _rebind_source(tmp_path)
    dest = tmp_path / "new"
    checks = []

    def provenance(check: bool = True) -> dict:
        checks.append(check)
        return {"commit": "current-commit", "code_identity": "current-identity"}

    def forbidden(*args, **kwargs):
        raise AssertionError("preconditions should be skipped")

    monkeypatch.setattr(common, "git_provenance", provenance)
    monkeypatch.setattr(common, "preconditions", forbidden)
    assert freeze.main(["rebind", "--source", str(source), "--dest", str(dest),
                        "--skip-preconditions"]) == 0
    assert checks == [False]
    manifest = common.read_json(dest / "frozen" / "manifest.json")
    assert manifest["commit"] == "current-commit"
    assert manifest["code_identity"] == "current-identity"


def test_freeze_main_without_subcommand_keeps_existing_behavior(tmp_path, monkeypatch):
    dest = tmp_path / "c2" / "frozen"
    monkeypatch.setattr(common, "git_provenance",
                        lambda check=True: {"commit": "current-commit", "code_identity": "current-identity"})
    assert freeze.main(["--source", str(FIXTURE / "snapshots"), "--dest", str(dest),
                        "--expect-snapshots", "4", "--expect-inputs", "8",
                        "--skip-preconditions"]) == 0
    manifest = common.read_json(dest / "manifest.json")
    assert manifest["commit"] == "current-commit"
    assert manifest["code_identity"] == "current-identity"
    assert "rebound_from" not in manifest
    assert manifest["counts"]["actual"] == {"snapshots": 4, "inputs": 8}
