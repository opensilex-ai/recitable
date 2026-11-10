"""Freeze copies exactly the two input files, with modes, counts and a sha256 manifest."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes" / "c2"))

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
