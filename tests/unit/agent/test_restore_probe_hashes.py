"""#1753: an agent's probe-path restore check compares with the archive."""

import hashlib
import json
import os
import re
import stat
import sys
import threading
from pathlib import Path

import pytest

import agent.borg_ui_agent.repository_ops as repository_ops
from agent.borg_ui_agent.repository_ops import execute_repository_operation_job


class RecordingClient:
    def __init__(self):
        self.logs = []
        self.progress = []
        self.completed = None
        self.failed = None
        self.canceled = False

    def send_log(self, _job_id, *, sequence, message, stream="stdout"):
        self.logs.append((sequence, stream, message))

    def send_progress(self, _job_id, progress):
        self.progress.append(progress)

    def complete_job(self, _job_id, *, result):
        self.completed = result

    def fail_job(self, _job_id, *, error_message, **_report):
        self.failed = error_message

    def cancel_job(self, _job_id):
        self.canceled = True


def _item(path, content=None, **extra):
    if content is None:
        return {"type": "d", "path": path, "size": 0, "sha256": "", **extra}
    return {
        "type": "-",
        "path": path,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        **extra,
    }


FAKE_BORG = """#!{python}
import json, os, sys
from pathlib import Path

state = Path({state!r})
config = json.loads((state / "config.json").read_text())
args = sys.argv[1:]
with (state / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
if "extract" in args:
    for path, content in config["restored"].items():
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    os.chmod(".", config["root_mode"])
    sys.exit(config["extract_rc"])
operands = args[args.index("--") + 1:]
paths = operands[1:]
listing = config["listings"].get(" ".join(paths), [])
if config["list_rc"]:
    print("Repository is locked", file=sys.stderr)
for item in listing:
    print(json.dumps(item))
sys.exit(config["list_rc"])
"""


@pytest.fixture
def run_check(tmp_path):
    """Runs a restore job through a stand-in `borg`: `restored` is what its
    extract writes, `listings` what `list` prints for the paths it is given."""

    def run(
        paths,
        restored,
        listings,
        *,
        extract_rc=0,
        list_rc=0,
        root_mode=0o700,
        borg_version=1,
        should_cancel=None,
        verify=None,
        target=None,
    ):
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "restored": restored,
                    "listings": listings,
                    "extract_rc": extract_rc,
                    "list_rc": list_rc,
                    "root_mode": root_mode,
                }
            )
        )
        borg = tmp_path / "borg"
        borg.write_text(FAKE_BORG.format(python=sys.executable, state=str(tmp_path)))
        borg.chmod(borg.stat().st_mode | stat.S_IXUSR)
        client = RecordingClient()
        job = {
            "id": 7,
            "payload": {
                "job_kind": "repository.restore",
                "repository": {
                    "path": "/agent/repo",
                    "borg_version": borg_version,
                    "borg_binary": str(borg),
                },
                "operation": {
                    "archive": "arch",
                    "paths": paths,
                    "target": target or {"type": "temp"},
                    "verify": verify or {"kind": "probe_hashes", "paths": paths},
                },
            },
        }
        result = execute_repository_operation_job(
            job, client, should_cancel=should_cancel
        )
        calls = [
            json.loads(line)
            for line in (tmp_path / "calls.jsonl").read_text().splitlines()
        ]
        return client, result, calls

    return run


@pytest.mark.unit
@pytest.mark.parametrize("borg_version", [1, 2])
def test_an_intact_restore_is_verified_with_its_counts(run_check, borg_version):
    client, result, calls = run_check(
        ["etc"],
        {"etc/hosts": "127.0.0.1\n"},
        {"etc": [_item("etc"), _item("etc/hosts", b"127.0.0.1\n")]},
        borg_version=borg_version,
    )
    assert result.status == "completed"
    assert client.completed["verification"] == {
        "status": "verified",
        "summary": {
            "files": 1,
            "bytes": 10,
            "missing": 0,
            "mismatched": 0,
            "absent_paths": 0,
        },
    }
    listing = calls[1]
    assert listing[listing.index("list") :] == [
        "list",
        "--json-lines",
        "--format",
        "{size}{sha256}{isoctime}",
        "--",
        "arch" if borg_version == 2 else "/agent/repo::arch",
        "etc",
    ]


@pytest.mark.unit
def test_a_changed_byte_fails_with_the_file_named(run_check):
    client, result, _calls = run_check(
        ["etc"],
        {"etc/hosts": "127.0.0.2\n"},
        {"etc": [_item("etc/hosts", b"127.0.0.1\n")]},
    )
    # the job ran through; its verdict is in the verification
    assert result.status == "completed"
    verification = client.completed["verification"]
    assert verification["status"] == "failed"
    assert verification["message"] == (
        "Probe path verification failed: 1 file(s) with content that differs"
    )
    assert verification["problems"] == ["Content differs from the archive: etc/hosts"]
    assert verification["summary"]["mismatched"] == 1


@pytest.mark.unit
def test_a_probe_path_not_in_the_archive_fails_despite_the_warning_exit(run_check):
    client, _result, _calls = run_check(["srv/data"], {}, {}, extract_rc=1)
    verification = client.completed["verification"]
    assert verification["status"] == "failed"
    assert verification["problems"] == ["Not in the archive: srv/data"]
    assert client.completed["warning"] is True


@pytest.mark.unit
def test_problem_lines_are_capped(run_check):
    client, _result, _calls = run_check(
        ["d"], {}, {"d": [_item(f"d/f{i}", b"x") for i in range(30)]}
    )
    verification = client.completed["verification"]
    assert len(verification["problems"]) == 21
    assert verification["problems"][-1] == "... and 10 more"
    assert verification["summary"]["missing"] == 30


@pytest.mark.unit
def test_a_failed_listing_is_no_verified_check(run_check):
    client, _result, _calls = run_check(["etc"], {"etc/hosts": "x"}, {}, list_rc=2)
    verification = client.completed["verification"]
    assert verification["status"] == "failed"
    assert verification["message"] == (
        "Could not list the probe paths in the archive (exit code 2)"
    )
    assert "summary" not in verification
    sequences = [sequence for sequence, _stream, _message in client.logs]
    assert sequences == sorted(set(sequences))
    assert any("Repository is locked" in message for _s, _st, message in client.logs)


@pytest.mark.unit
def test_a_hard_link_is_compared_with_an_original_outside_the_probe(run_check):
    client, _result, calls = run_check(
        ["b"],
        {"b/link": "shared\n"},
        {
            "b": [
                {
                    "type": "-",
                    "path": "b/link",
                    "size": 0,
                    "sha256": "",
                    "source": "a/original",
                }
            ],
            "pf:a/original": [_item("a/original", b"shared\n")],
        },
    )
    assert client.completed["verification"]["status"] == "verified"
    assert calls[2][-1] == "pf:a/original"


@pytest.mark.unit
def test_hard_link_originals_are_listed_in_batches(run_check, monkeypatch):
    monkeypatch.setattr(repository_ops, "PROBE_SOURCES_PER_LISTING", 2)
    names = ["1", "2", "3"]
    client, _result, calls = run_check(
        ["b"],
        {f"b/{name}": "shared" for name in names},
        {
            "b": [
                {"type": "-", "path": f"b/{name}", "size": 0, "source": f"a/{name}"}
                for name in names
            ],
            "pf:a/1 pf:a/2": [_item("a/1", b"shared"), _item("a/2", b"shared")],
            "pf:a/3": [_item("a/3", b"shared")],
        },
    )
    assert client.completed["verification"]["status"] == "verified"
    assert len(calls) == 4


@pytest.mark.unit
def test_two_names_listed_alike_need_two_restored_files(tmp_path):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / "name-?").write_bytes(b"same")
    listing = [_item("name-?", b"same"), _item("name-?", b"else")]
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert result.problems


@pytest.mark.unit
def test_equal_files_listed_alike_are_told_apart_by_their_change_time(tmp_path):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / "name-?").write_bytes(b"same")
    listing = [
        _item("name-?", b"same") | {"isoctime": f"2026-12-23T10:00:00.00000{n}"}
        for n in (1, 2)
    ]
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert result.missing == ["name-?"]


@pytest.mark.unit
def test_a_symlink_listed_alike_does_not_hide_a_restored_file(tmp_path, unshown):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    root = tmp_path / "restore"
    (root / unshown(0)).mkdir(parents=True)
    (root / unshown(0) / "file").write_bytes(b"content")
    (tmp_path / "file").write_bytes(b"content")
    (root / "name-?").symlink_to(tmp_path)
    listing = [_item("name-?/file", b"content")]
    assert compare_restored_probe_paths(listing, ["."], root).problems == []

    (root / unshown(0) / "file").unlink()
    result = compare_restored_probe_paths(listing, ["."], root)
    assert result.missing == ["name-?/file"]


@pytest.mark.unit
def test_a_file_listed_twice_takes_no_other_file(tmp_path, unshown):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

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
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / unshown(1)).write_bytes(b"second")
    listing = [_item("name-?", b"first"), _item("name-?", b"second")]
    result = compare_restored_probe_paths(listing, ["."], tmp_path)
    assert (result.missing, result.mismatched) == (["name-?"], [])


@pytest.mark.unit
def test_a_file_listed_twice_is_one_restored_file(tmp_path, unshown):
    """Borg lists a file once for each source that holds it."""
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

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
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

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
def test_an_original_whose_name_is_not_utf8_is_matched():
    from agent.borg_ui_agent.restore_probe import (
        link_sources_to_resolve,
        source_pattern,
    )

    link = {"path": "b", "type": "h", "source": "a?"}
    assert link_sources_to_resolve([link, _item("a?", b"x")]) == ["a?"]
    assert source_pattern("a/-b*c") == "pf:a/-b*c"
    pattern = source_pattern("a/b*c.?")
    assert pattern.startswith("re:")
    assert re.search(pattern[3:], os.fsdecode(b"a/b*c.\xff"))
    assert not re.search(pattern[3:], "a/bxc.y")
    assert not re.search(pattern[3:], "x/a/b*c.y")


@pytest.mark.unit
def test_a_file_listed_exactly_stands_for_no_other_name(tmp_path, unshown):
    """Borg 2 lists the bytes of a name, beside a literal `?` that is lost."""
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / unshown(0)).write_bytes(b"same")
    listing = [_item(unshown(0), b"same"), _item("name-?", b"same")]
    for items in (listing, listing[::-1]):
        result = compare_restored_probe_paths(items, ["."], tmp_path)
        assert result.missing == ["name-?"]
        assert result.files == 1


@pytest.mark.unit
def test_a_readable_file_that_refuses_a_chmod_is_compared(tmp_path, monkeypatch):
    """Borg restores the immutable flag, and such a file refuses any chmod."""
    from agent.borg_ui_agent import restore_probe

    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/hosts").write_bytes(b"x")
    (tmp_path / "etc").chmod(0o500)  # a missing bit, so that a chmod is tried

    def refuse(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(restore_probe.os, "chmod", refuse)
    result = restore_probe.compare_restored_probe_paths(
        [_item("etc/hosts", b"x")], ["etc"], tmp_path
    )
    assert result.problems == []
    assert result.files == 1


@pytest.fixture(params=["bytes", "stand-in"])
def unshown(request, monkeypatch):
    """A name whose last character a Borg 1 listing gives as `?`. APFS takes
    only UTF-8, so the stand-in runs everywhere and the bytes on Linux."""
    from agent.borg_ui_agent import restore_probe

    if request.param == "bytes":
        if sys.platform == "darwin":
            pytest.skip("APFS refuses names that are not UTF-8")
        return lambda number: os.fsdecode(b"name-" + bytes([0xF0 + number]))
    monkeypatch.setattr(
        restore_probe,
        "_printable",
        lambda line: line.replace("x", "?").replace("y", "?"),
    )
    return lambda number: "name-" + "xy"[number]


@pytest.mark.unit
def test_a_borg1_name_that_is_not_utf8_is_found(tmp_path, unshown):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / unshown(0)).write_bytes(b"first")
    listing = [_item("etc"), _item("etc/name-?", b"first")]
    assert compare_restored_probe_paths(listing, ["etc"], tmp_path).problems == []

    (tmp_path / "etc" / unshown(0)).write_bytes(b"wrong")
    result = compare_restored_probe_paths(listing, ["etc"], tmp_path)
    assert result.mismatched == ["etc/name-?"]


@pytest.mark.unit
@pytest.mark.parametrize("lost", [None, "literal", 0, 1])
def test_names_listed_alike_are_each_compared(tmp_path, unshown, lost):
    """No restored file stands for two listed ones."""
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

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
def test_a_directory_whose_name_is_not_utf8_is_descended(tmp_path, unshown):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / unshown(0)).mkdir()
    (tmp_path / unshown(0) / "file").write_bytes(b"content")
    listing = [_item("name-?"), _item("name-?/file", b"content")]
    result = compare_restored_probe_paths(listing, ["name-?"], tmp_path)
    assert result.problems == []
    assert result.files == 1


@pytest.mark.unit
def test_a_stop_ends_the_preparation_too(tmp_path):
    from agent.borg_ui_agent.restore_probe import (
        ComparisonStopped,
        compare_restored_probe_paths,
    )

    sealed = tmp_path / "sealed"
    sealed.write_bytes(b"x")
    sealed.chmod(0)
    stop = threading.Event()
    stop.set()
    with pytest.raises(ComparisonStopped):
        compare_restored_probe_paths([], ["sealed"], tmp_path, stop=stop)
    assert stat.S_IMODE(sealed.stat().st_mode) == 0


@pytest.mark.unit
def test_a_pattern_beside_another_probe_is_listed_on_its_own(run_check):
    items = [_item("etc/hosts", b"x")]
    client, _result, calls = run_check(
        ["etc/hosts", "sh:srv/*.db"],
        {"etc/hosts": "x"},
        {"etc/hosts sh:srv/*.db": items, "sh:srv/*.db": []},
    )
    assert client.completed["verification"]["problems"] == [
        "Not in the archive: sh:srv/*.db"
    ]
    assert "--format" not in calls[2]


@pytest.mark.unit
@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any mode")
def test_a_restore_root_without_access_is_opened(run_check):
    client, _result, _calls = run_check(
        ["etc"],
        {"etc/hosts": "x"},
        {"etc": [_item("etc/hosts", b"x")]},
        root_mode=0,
    )
    assert client.completed["verification"]["status"] == "verified"


@pytest.mark.unit
@pytest.mark.parametrize("probe", ["link/secret", "../secret"])
def test_nothing_outside_the_restore_directory_is_read(tmp_path, probe):
    from agent.borg_ui_agent.restore_probe import compare_restored_probe_paths

    (tmp_path / "secret").write_bytes(b"outside")
    root = tmp_path / "restore"
    root.mkdir()
    (root / "link").symlink_to(tmp_path)
    result = compare_restored_probe_paths([_item(probe, b"outside")], [probe], root)
    assert result.missing == [probe]
    assert result.files == 0


@pytest.mark.unit
def test_a_destination_the_user_chose_is_not_touched(run_check, tmp_path):
    """The comparison opens the modes of what it reads: only in a throwaway
    directory."""
    destination = tmp_path / "destination"
    destination.mkdir()
    client, _result, calls = run_check(
        ["etc"],
        {"etc/hosts": "x"},
        {},
        root_mode=0o750,
        target={"type": "path", "path": str(destination)},
    )
    assert client.completed["verification"]["status"] == "failed"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o750
    assert len(calls) == 1


@pytest.mark.unit
def test_a_cancel_while_hashing_reports_cancelled(run_check, monkeypatch):
    from agent.borg_ui_agent import restore_probe

    hashing = threading.Event()
    original = restore_probe._sha256

    def sha256(path, stop):
        hashing.set()
        assert stop.wait(10)
        return original(path, stop)

    monkeypatch.setattr(restore_probe, "_sha256", sha256)
    client, result, _calls = run_check(
        ["etc"],
        {"etc/hosts": "x"},
        {"etc": [_item("etc/hosts", b"x")]},
        should_cancel=hashing.is_set,
    )
    assert result.status == "canceled"
    assert client.canceled
    assert client.completed is None


@pytest.mark.unit
def test_the_comparison_reports_a_keepalive(run_check, monkeypatch):
    from agent.borg_ui_agent import restore_probe

    client_seen = threading.Event()
    original = restore_probe._sha256
    monkeypatch.setattr(repository_ops, "PROBE_KEEPALIVE_SECONDS", 0.01)
    monkeypatch.setattr(repository_ops, "CANCEL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        RecordingClient, "send_progress", lambda *_args: client_seen.set()
    )

    def sha256(path, stop):
        assert client_seen.wait(10)
        return original(path, stop)

    monkeypatch.setattr(restore_probe, "_sha256", sha256)
    client, _result, _calls = run_check(
        ["etc"], {"etc/hosts": "x"}, {"etc": [_item("etc/hosts", b"x")]}
    )
    assert client.completed["verification"]["status"] == "verified"


@pytest.mark.unit
def test_the_agent_advertises_the_capability_the_server_asks_for():
    from agent.borg_ui_agent.runtime import get_capabilities
    from app.services.repository_executor import RESTORE_PROBE_HASHES_CAPABILITY

    assert RESTORE_PROBE_HASHES_CAPABILITY in get_capabilities()


def _tree(root: Path) -> list[dict]:
    (root / "etc").mkdir(parents=True)
    (root / "etc/same").write_bytes(b"same")
    (root / "etc/differs").write_bytes(b"other")
    (root / "etc/link").write_bytes(b"same")
    (root / "etc/sealed").write_bytes(b"sealed")
    (root / "etc/sealed").chmod(0)
    return [
        _item("etc"),
        _item("etc/same", b"same"),
        _item("etc/differs", b"else!"),
        _item("etc/gone", b"gone"),
        _item("etc/sealed", b"sealed"),
        {"type": "h", "path": "etc/link", "size": 0, "source": "etc/same"},
        {"type": "h", "path": "etc/same", "size": 0, "source": "etc/unknown"},
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    "probes, unmatched",
    [
        (["etc"], None),
        (["/etc//./"], None),
        (["etc", "srv", "etc/sam"], None),
        (["sh:etc/*"], None),
        (["etc", "sh:srv/*"], ["sh:srv/*"]),
        (["."], None),
    ],
)
def test_the_agent_copy_agrees_with_the_server(tmp_path, probes, unmatched):
    from agent.borg_ui_agent import restore_probe
    from app.services import restore_check_probe

    outcomes = []
    for index, module in enumerate((restore_probe, restore_check_probe)):
        root = tmp_path / str(index)
        listing = "\n".join(map(json.dumps, _tree(root)))
        items = module.parse_archive_items(listing + "\nnot json")
        result = module.compare_restored_probe_paths(items, probes, root, [], unmatched)
        outcomes.append(
            (
                module.link_sources_to_resolve(items),
                result.summary(),
                result.problems,
            )
        )
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][1]["mismatched"] == 2
