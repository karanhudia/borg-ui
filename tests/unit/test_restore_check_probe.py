"""Spec 2026-12-15 phase 4: restored probe paths against the archive's hashes."""

import hashlib
import json

import pytest

from app.services.restore_check_probe import compare_restored_probe_paths


def _item(path, content=None, kind="-"):
    if content is None:
        return {"type": kind, "path": path, "size": 0, "sha256": ""}
    return {
        "type": "-",
        "path": path,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


@pytest.fixture
def restored(tmp_path):
    (tmp_path / "etc/nginx/sites").mkdir(parents=True)
    (tmp_path / "etc/nginx/nginx.conf").write_bytes(b"worker_processes 1;\n")
    (tmp_path / "etc/nginx/sites/app").write_bytes(b"server {}\n")
    (tmp_path / "etc/hosts").write_bytes(b"127.0.0.1 localhost\n")
    return tmp_path


def _archive():
    return [
        _item("etc/nginx", kind="d"),
        _item("etc/nginx/nginx.conf", b"worker_processes 1;\n"),
        _item("etc/nginx/sites", kind="d"),
        _item("etc/nginx/sites/app", b"server {}\n"),
        _item("etc/hosts", b"127.0.0.1 localhost\n"),
    ]


@pytest.mark.unit
def test_an_intact_restore_passes_and_directories_recurse(restored):
    result = compare_restored_probe_paths(
        _archive(), ["etc/nginx", "/etc/hosts"], restored
    )
    assert result.problems == []
    assert result.summary() == {
        "files": 3,
        "bytes": 20 + 10 + 20,
        "missing": 0,
        "mismatched": 0,
        "absent_paths": 0,
    }


@pytest.mark.unit
def test_a_changed_byte_and_a_changed_size_fail(restored):
    (restored / "etc/hosts").write_bytes(b"127.0.0.2 localhost\n")
    (restored / "etc/nginx/sites/app").write_bytes(b"server { }\n")
    result = compare_restored_probe_paths(_archive(), ["etc"], restored)
    assert result.summary()["mismatched"] == 2
    assert "Content differs from the archive: etc/hosts" in result.problems
    assert "Content differs from the archive: etc/nginx/sites/app" in result.problems


@pytest.mark.unit
def test_missing_files_and_directories_fail(restored):
    (restored / "etc/nginx/nginx.conf").unlink()
    (restored / "etc/nginx/sites/app").unlink()
    (restored / "etc/nginx/sites").rmdir()
    result = compare_restored_probe_paths(_archive(), ["etc/nginx"], restored)
    assert result.summary()["missing"] == 3
    assert "Missing after restore: etc/nginx/sites" in result.problems


@pytest.mark.unit
def test_a_probe_path_not_in_the_archive_fails(restored):
    result = compare_restored_probe_paths(
        _archive(), ["etc/nginx", "srv/data", "etc/ngin"], restored
    )
    assert result.summary()["absent_paths"] == 2
    assert "Not in the archive: srv/data" in result.problems
    # a prefix of a name is not the path
    assert "Not in the archive: etc/ngin" in result.problems


@pytest.mark.unit
def test_problem_lines_are_capped(tmp_path):
    items = [_item(f"d/f{i}", b"x") for i in range(30)]
    result = compare_restored_probe_paths(items, ["d"], tmp_path)
    lines = result.log_lines()
    assert len([line for line in lines if line.startswith("Missing")]) == 20
    assert "... and 10 more" in lines


@pytest.mark.unit
def test_parse_listing_skips_noise():
    from app.services.restore_check_probe import parse_archive_items

    lines = "\n".join(
        [json.dumps(_item("a", b"1")), "", "not json", json.dumps({"x": 1})]
    )
    assert [i["path"] for i in parse_archive_items(lines)] == ["a"]
