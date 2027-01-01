"""Spec 2026-12-15 phase 4: restored probe paths against the archive's hashes."""

import hashlib
import json
import os
import re
import sys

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


@pytest.mark.unit
def test_pattern_probes_compare_what_borg_selected(restored):
    """Borg matched the pattern when it listed: every listed item counts
    (CodeRabbit on #1754)."""
    items = [_item("etc/nginx/nginx.conf", b"worker_processes 1;\n")]
    result = compare_restored_probe_paths(items, ["sh:etc/**/*.conf"], restored)
    assert result.problems == []
    assert result.files == 1


@pytest.mark.unit
def test_a_pattern_probe_that_selects_nothing_fails(restored):
    result = compare_restored_probe_paths([], ["sh:srv/*.db"], restored)
    assert result.problems == ["Not in the archive: sh:srv/*.db"]


@pytest.mark.unit
@pytest.mark.parametrize("probe", ["./etc/nginx", "etc//nginx/", "/etc/./nginx"])
def test_literal_probes_are_normalized_like_borg(restored, probe):
    result = compare_restored_probe_paths(_archive()[:4], [probe], restored)
    assert result.problems == []
    assert result.files == 2


@pytest.mark.unit
@pytest.mark.skipif(
    sys.platform == "darwin", reason="APFS refuses names that are not UTF-8"
)
def test_a_borg2_name_that_is_not_utf8_is_read_from_path_b64(tmp_path):
    import base64
    import os

    from app.services.restore_check_probe import parse_archive_items

    name = b"etc/a\xff"
    target = tmp_path / os.fsdecode(name)
    target.parent.mkdir()
    target.write_bytes(b"x")
    line = json.dumps(
        {
            **_item("etc/a?", b"x"),
            "path_b64": base64.b64encode(name).decode(),
        }
    )
    result = compare_restored_probe_paths(parse_archive_items(line), ["etc"], tmp_path)
    assert result.problems == [] and result.files == 1


def _link(path, source):
    # how Borg 1 lists a hard link: no chunks of its own
    return {"type": "-", "path": path, "size": 0, "sha256": "", "source": source}


@pytest.mark.unit
def test_a_borg1_hard_link_is_compared_with_its_original(tmp_path):
    from app.services.restore_check_probe import link_sources_to_resolve

    (tmp_path / "b").mkdir()
    (tmp_path / "b/link").write_bytes(b"tampered\n")
    items = [_link("b/link", "a/master")]
    assert link_sources_to_resolve(items) == ["a/master"]
    master = [_item("a/master", b"same content\n")]

    result = compare_restored_probe_paths(items, ["b"], tmp_path, masters=master)
    assert result.mismatched == ["b/link"]

    (tmp_path / "b/link").write_bytes(b"same content\n")
    result = compare_restored_probe_paths(items, ["b"], tmp_path, masters=master)
    assert result.problems == [] and result.files == 1


@pytest.mark.unit
def test_a_hard_link_whose_original_is_listed_needs_no_second_listing(tmp_path):
    from app.services.restore_check_probe import link_sources_to_resolve

    items = [_item("a/master", b"x"), _link("a/link", "a/master")]
    assert link_sources_to_resolve(items) == []
    (tmp_path / "a").mkdir()
    (tmp_path / "a/master").write_bytes(b"x")
    (tmp_path / "a/link").write_bytes(b"x")
    result = compare_restored_probe_paths(items, ["a"], tmp_path)
    assert result.problems == [] and result.files == 2


@pytest.mark.unit
def test_a_hard_link_whose_original_is_not_found_fails(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "b/link").write_bytes(b"x")
    result = compare_restored_probe_paths(
        [_link("b/link", "a/master")], ["b"], tmp_path
    )
    assert result.mismatched == ["b/link"]


@pytest.mark.unit
def test_an_original_whose_name_is_not_utf8_is_matched():
    """Borg 1 lists such a name with a `?` for each byte it cannot show, and
    the listed name then names nothing in the archive."""
    from app.services.restore_check_probe import (
        link_sources_to_resolve,
        source_pattern,
    )

    link = _link("b", "a?")
    assert link_sources_to_resolve([link, _item("a?", b"x")]) == ["a?"]
    assert source_pattern("a/-b*c") == "pf:a/-b*c"
    pattern = source_pattern("a/b*c.?")
    assert pattern.startswith("re:")
    assert re.search(pattern[3:], os.fsdecode(b"a/b*c.\xff"))
    assert not re.search(pattern[3:], "a/bxc.y")
    assert not re.search(pattern[3:], "x/a/b*c.y")


@pytest.mark.unit
def test_each_pattern_probe_is_checked_on_its_own(restored):
    """CodeRabbit on #1754: one probe's items do not show another matched."""
    items = [_item("etc/hosts", b"127.0.0.1 localhost\n")]
    result = compare_restored_probe_paths(
        items,
        ["etc/hosts", "sh:srv/*.db", "sh:etc/*"],
        restored,
        unmatched_patterns=["sh:srv/*.db"],
    )
    assert result.problems == ["Not in the archive: sh:srv/*.db"]


@pytest.mark.unit
@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any mode")
def test_restored_files_without_read_permission_are_still_compared(tmp_path):
    """Extract keeps the archived modes: a mode-000 file in a mode-000
    directory is made readable, not reported missing (CodeRabbit on #1754)."""
    (tmp_path / "d").mkdir()
    (tmp_path / "d/secret").write_bytes(b"x")
    (tmp_path / "d/secret").chmod(0)
    (tmp_path / "d").chmod(0)
    try:
        result = compare_restored_probe_paths(
            [_item("d", kind="d"), _item("d/secret", b"x")], ["d"], tmp_path
        )
    finally:
        (tmp_path / "d").chmod(0o700)
    assert result.problems == [] and result.files == 1


@pytest.fixture(params=["bytes", "stand-in"])
def unshown(request, monkeypatch):
    """A name whose last character a Borg 1 listing gives as `?`. APFS takes
    only UTF-8, so the stand-in runs everywhere and the bytes on Linux."""
    from app.services import restore_check_probe

    if request.param == "bytes":
        if sys.platform == "darwin":
            pytest.skip("APFS refuses names that are not UTF-8")
        return lambda number: os.fsdecode(b"name-" + bytes([0xF0 + number]))
    monkeypatch.setattr(
        restore_check_probe,
        "_printable",
        lambda line: line.replace("x", "?").replace("y", "?"),
        raising=False,
    )
    return lambda number: "name-" + "xy"[number]


@pytest.mark.unit
def test_a_borg1_name_that_is_not_utf8_is_found(tmp_path, unshown):
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / unshown(0)).write_bytes(b"first")
    listing = [_item("etc", kind="d"), _item("etc/name-?", b"first")]
    assert compare_restored_probe_paths(listing, ["etc"], tmp_path).problems == []

    (tmp_path / "etc" / unshown(0)).write_bytes(b"wrong")
    result = compare_restored_probe_paths(listing, ["etc"], tmp_path)
    assert result.mismatched == ["etc/name-?"]


@pytest.mark.unit
@pytest.mark.parametrize("lost", [None, "literal", 0, 1])
def test_names_listed_alike_are_each_compared(tmp_path, unshown, lost):
    """No restored file stands for two listed ones."""
    names = {"literal": "name-?", 0: unshown(0), 1: unshown(1)}
    contents = {"literal": b"first", 0: b"second", 1: b"other"}
    (tmp_path / "etc").mkdir()
    for key, name in names.items():
        if key != lost:
            (tmp_path / "etc" / name).write_bytes(contents[key])
    listing = [_item("etc/name-?", content) for content in contents.values()]
    result = compare_restored_probe_paths(listing, ["etc"], tmp_path)
    assert bool(result.problems) is (lost is not None)
    assert len(result.missing) == (0 if lost is None else 1)


@pytest.mark.unit
def test_two_names_listed_alike_need_two_restored_files(tmp_path):
    (tmp_path / "name-?").write_bytes(b"same")
    listing = [_item("name-?", b"same"), _item("name-?", b"else")]
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert result.problems


@pytest.mark.unit
def test_equal_files_listed_alike_are_told_apart_by_their_change_time(tmp_path):
    (tmp_path / "name-?").write_bytes(b"same")
    listing = [
        _item("name-?", b"same") | {"isoctime": f"2026-12-23T10:00:00.00000{n}"}
        for n in (1, 2)
    ]
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert result.missing == ["name-?"]


@pytest.mark.unit
def test_a_file_listed_twice_takes_no_other_file(tmp_path, unshown):
    for number in (0, 1):
        (tmp_path / unshown(number)).write_bytes(b"same")
    first, second = (
        _item("name-?", b"same") | {"isoctime": f"2026-12-23T10:00:00.00000{n}"}
        for n in (1, 2)
    )
    for listing in ([first, first, second], [first, second, first]):
        result = compare_restored_probe_paths(listing, ["."], tmp_path)
        assert result.problems == []
        assert result.files == 2


@pytest.mark.unit
def test_a_lost_file_is_not_compared_with_one_listed_alike(tmp_path, unshown):
    (tmp_path / unshown(1)).write_bytes(b"second")
    listing = [_item("name-?", b"first"), _item("name-?", b"second")]
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert (result.missing, result.mismatched) == (["name-?"], [])


@pytest.mark.unit
def test_a_file_listed_twice_is_one_restored_file(tmp_path, unshown):
    """Borg lists a file once for each source that holds it."""
    for name in ("page?a=1", unshown(0)):
        (tmp_path / name).write_bytes(b"same")
    (tmp_path / "plain").write_bytes(b"same")
    names = ("page?a=1", "name-?", "plain")
    listing = [_item(name, b"same") for name in names] * 2
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert result.problems == []
    assert (result.files, result.bytes) == (3, 12)


@pytest.mark.unit
def test_a_hard_link_matches_either_original_listed_alike(tmp_path):
    for name in ("name-?", "link"):
        (tmp_path / name).write_bytes(b"first")
    link = _item("link") | {"type": "h", "size": 0, "sha256": "", "source": "name-?"}
    originals = [_item("name-?", b"first"), _item("name-?", b"longer")]
    for masters in (originals, originals[::-1]):
        result = compare_restored_probe_paths([link], ["link"], tmp_path, masters)
        assert result.problems == []
        assert result.bytes == 5

    (tmp_path / "link").write_bytes(b"wrong")
    result = compare_restored_probe_paths([link], ["link"], tmp_path, originals)
    assert result.mismatched == ["link"]


@pytest.mark.unit
def test_a_file_listed_exactly_stands_for_no_other_name(tmp_path, unshown):
    """Borg 2 lists the bytes of a name, beside a literal `?` that is lost."""
    (tmp_path / unshown(0)).write_bytes(b"same")
    listing = [_item(unshown(0), b"same"), _item("name-?", b"same")]
    for items in (listing, listing[::-1]):
        result = compare_restored_probe_paths(items, ["."], tmp_path)
        assert result.missing == ["name-?"]
        assert result.files == 1


@pytest.mark.unit
def test_a_readable_file_that_refuses_a_chmod_is_compared(restored, monkeypatch):
    """Borg restores the immutable flag, and such a file refuses any chmod."""

    def refuse(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    (restored / "etc").chmod(0o500)  # a missing bit, so that a chmod is tried
    monkeypatch.setattr(os, "chmod", refuse)
    result = compare_restored_probe_paths(_archive(), ["etc"], restored)
    assert result.problems == []


@pytest.mark.unit
def test_problem_lines_can_be_written_to_the_log(tmp_path):
    """Borg 2 gives the exact bytes of a name, which UTF-8 cannot hold."""
    name = os.fsdecode(b"etc/a\xff")
    result = compare_restored_probe_paths([_item(name, b"x")], ["etc"], tmp_path)
    assert result.missing == [name]
    "\n".join(result.log_lines()).encode("utf-8")
