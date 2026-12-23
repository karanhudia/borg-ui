"""Restoring root-owned files next to the originals (This machine, Task 2.4)."""

import json
import os
from datetime import date
from pathlib import Path

import pytest

from app.services import side_by_side_restore as sbs
from app.services.restore_output import RestoreOutput

DAY = date(2026, 11, 20)


def _json_warning(message: str) -> str:
    return json.dumps(
        {"type": "log_message", "levelname": "WARNING", "message": message}
    )


def _denied_paths(lines: list[str]) -> list[str]:
    output = RestoreOutput()
    for line in lines:
        output.add_stderr(line)
    return output.denied_paths()


@pytest.mark.unit
def test_denied_paths_from_plain_and_json_output():
    lines = [
        "local/etc/nginx: mkdir: [Errno 13] Permission denied: 'nginx'",
        _json_warning("local/root/.ssh/id_ed25519: open: [Errno 13] Permission denied"),
        '{"type": "progress_percent", "current": 1}',
        "local/etc/nginx: mkdir: [Errno 13] Permission denied: 'nginx'",
    ]
    assert _denied_paths(lines) == ["local/etc/nginx", "local/root/.ssh/id_ed25519"]


@pytest.mark.unit
def test_nested_denials_collapse_to_the_outer_one():
    assert sbs.collapse(
        ["local/etc/nginx/a.conf", "local/etc/nginx", "local/etc/x"]
    ) == [
        "local/etc/nginx",
        "local/etc/x",
    ]


def _host(tmp_path: Path) -> Path:
    host = tmp_path / "local"
    (host / "etc/nginx").mkdir(parents=True)
    (host / "etc/nginx/nginx.conf").write_text("old\n")
    return host


def _fake_extract(files: dict[str, str]):
    """Writes what Borg would extract for a member into the given folder."""
    calls = []

    async def extract(member: str, into: Path) -> int:
        calls.append(member)
        for rel, content in files.items():
            if rel == member or rel.startswith(member + "/"):
                target = into / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
        return 0

    extract.calls = calls
    return extract


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restores_next_to_the_original(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "from snapshot\n"})

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )

    assert [{k: r[k] for k in ("original", "restored")} for r in result] == [
        {"original": "/etc/nginx", "restored": "/etc/nginx.restored-2026-11-20"}
    ]
    assert result[0]["command"] == (
        "sudo cp -a --no-preserve=ownership --remove-destination /etc/nginx.restored-2026-11-20/. /etc/nginx/"
    )
    restored = host / "etc/nginx.restored-2026-11-20/nginx.conf"
    assert restored.read_text() == "from snapshot\n"
    assert (host / "etc/nginx/nginx.conf").read_text() == "old\n"
    # No temp folder left behind next to the original.
    assert sorted(p.name for p in (host / "etc").iterdir()) == [
        "nginx",
        "nginx.restored-2026-11-20",
    ]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.skipif(os.geteuid() == 0, reason="root writes through chmod 555")
async def test_falls_back_to_the_snapshot_folder(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "from snapshot\n"})
    os.chmod(host / "etc", 0o555)
    try:
        result = await sbs.restore_side_by_side(
            ["local/etc/nginx"],
            destination=tmp_path,
            host_root=host,
            fallback_root=host / "var/backups/borg-ui-restored",
            today=DAY,
            extract=extract,
        )
    finally:
        os.chmod(host / "etc", 0o755)
    assert result[0]["restored"] == "/var/backups/borg-ui-restored/2026-11-20/etc/nginx"
    assert (
        host / "var/backups/borg-ui-restored/2026-11-20/etc/nginx/nginx.conf"
    ).read_text() == "from snapshot\n"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_single_file_gets_a_file_copy_command(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "from snapshot\n"})
    result = await sbs.restore_side_by_side(
        ["local/etc/nginx/nginx.conf"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    assert result[0]["command"] == (
        "sudo cp -a --no-preserve=ownership --remove-destination"
        " /etc/nginx/nginx.conf.restored-2026-11-20 /etc/nginx/nginx.conf"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_second_restore_the_same_day_does_not_overwrite(tmp_path):
    host = _host(tmp_path)
    (host / "etc/nginx.restored-2026-11-20").mkdir()
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "x\n"})
    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    assert result[0]["restored"] == "/etc/nginx.restored-2026-11-20-2"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_extract_is_left_out_and_cleaned_up(tmp_path):
    host = _host(tmp_path)

    async def failing(member: str, into: Path) -> int:
        (into / "partial").write_text("x")
        return 2

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=failing,
    )
    assert result == []
    assert sorted(p.name for p in (host / "etc").iterdir()) == ["nginx"]


@pytest.mark.unit
def test_only_original_location_restores_of_this_machine_qualify(test_db, tmp_path):
    from app.database.models import BackupPlan, BackupPlanRepository, Repository

    system = Repository(
        name="Local", path=str(tmp_path / "a"), system_role="this_machine"
    )
    usb = Repository(name="USB", path=str(tmp_path / "b"))
    user = Repository(name="Mine", path=str(tmp_path / "c"))
    plan = BackupPlan(
        name="This machine", system_role="this_machine", source_directories="[]"
    )
    test_db.add_all([system, usb, user, plan])
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=usb.id, execution_order=2
        )
    )
    test_db.commit()

    assert sbs.eligible(test_db, system, "/", 0) is True
    assert sbs.eligible(test_db, usb, "/", 0) is True
    assert sbs.eligible(test_db, user, "/", 0) is False
    assert sbs.eligible(test_db, system, "/restore", 0) is False
    assert sbs.eligible(test_db, system, "/", 2) is False
    assert sbs.eligible(test_db, None, "/", 0) is False


@pytest.mark.unit
def test_denied_path_may_contain_a_colon():
    lines = ["local/etc/app:prod.conf: open: [Errno 13] Permission denied"]
    assert _denied_paths(lines) == ["local/etc/app:prod.conf"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_paths_with_spaces_are_quoted(tmp_path):
    host = tmp_path / "local"
    (host / "srv/my site").mkdir(parents=True)
    extract = _fake_extract({"local/srv/my site/index.html": "x\n"})
    result = await sbs.restore_side_by_side(
        ["local/srv/my site"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    assert result[0]["command"] == (
        "sudo cp -a --no-preserve=ownership --remove-destination"
        " '/srv/my site.restored-2026-11-20/.' '/srv/my site/'"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_dangling_symlink_is_kept_as_a_link(tmp_path):
    host = _host(tmp_path)

    async def extract(member: str, into: Path) -> int:
        link = into / member
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to("/nowhere")
        return 0

    result = await sbs.restore_side_by_side(
        ["local/etc/current"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    assert result[0]["command"] == (
        "sudo cp -a --no-preserve=ownership --remove-destination -T"
        " /etc/current.restored-2026-11-20 /etc/current"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancelled_extract_stops_the_rest(tmp_path):
    host = _host(tmp_path)
    calls = []

    async def killed(member: str, into: Path) -> int:
        calls.append(member)
        return 143  # Borg's exit on SIGTERM

    result = await sbs.restore_side_by_side(
        ["local/etc/a", "local/etc/b"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=killed,
    )
    assert result == [] and calls == ["local/etc/a"]
    assert sorted(p.name for p in (host / "etc").iterdir()) == ["nginx"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_modern_warning_exit_keeps_the_recovery(tmp_path):
    host = _host(tmp_path)
    files = {"local/etc/nginx/nginx.conf": "x\n"}
    inner = _fake_extract(files)

    async def warns(member: str, into: Path) -> int:
        await inner(member, into)
        return 105

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=warns,
    )
    assert [r["restored"] for r in result] == ["/etc/nginx.restored-2026-11-20"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_name_taken_during_the_extract_is_not_replaced(tmp_path):
    """Another restore can finish first and take the name; ours moves on."""
    host = _host(tmp_path)
    taken = host / "etc/nginx.restored-2026-11-20"
    inner = _fake_extract({"local/etc/nginx/nginx.conf": "ours\n"})

    async def slow(member: str, into: Path) -> int:
        taken.mkdir()
        (taken / "theirs").write_text("theirs\n")
        return await inner(member, into)

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=slow,
    )
    assert result[0]["restored"] == "/etc/nginx.restored-2026-11-20-2"
    assert (taken / "theirs").read_text() == "theirs\n"


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["dir", "file"])
def test_the_move_never_replaces_a_name_claimed_at_the_last_moment(
    tmp_path, monkeypatch, kind
):
    """Another process creates the chosen name between the check and the move."""
    wanted = tmp_path / "nginx.restored"
    src = tmp_path / "scratch"
    if kind == "dir":
        src.mkdir()
        (src / "a").write_text("ours\n")
    else:
        src.write_text("ours\n")
    real_free = sbs._free
    calls = []

    def racing_free(path):
        calls.append(path)
        if len(calls) == 1:
            path.write_text("theirs\n")  # claimed after the check
            return path
        return real_free(path)

    monkeypatch.setattr(sbs, "_free", racing_free)
    target = sbs._move_no_replace(src, wanted)
    assert target == tmp_path / "nginx.restored-2"
    assert wanted.read_text() == "theirs\n"
    assert not src.exists()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_missing_original_parent_is_created_first(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/new/sub/app.conf": "x\n"})
    result = await sbs.restore_side_by_side(
        ["local/etc/new/sub/app.conf"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    assert result[0]["command"] == (
        "sudo mkdir -p /etc/new/sub && sudo cp -a --no-preserve=ownership"
        " --remove-destination"
        " /var/backups/borg-ui-restored/2026-11-20/etc/new/sub/app.conf"
        " /etc/new/sub/app.conf"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_move_that_fails_keeps_the_copy(tmp_path, monkeypatch):
    """A filesystem without hard links must not cost the recovered file."""
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "from snapshot\n"})

    def no_links(src, wanted):
        raise PermissionError("hard links not supported")

    monkeypatch.setattr(sbs, "_move_no_replace", no_links)
    result = await sbs.restore_side_by_side(
        ["local/etc/nginx/nginx.conf"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    kept = host / result[0]["restored"].lstrip("/")
    assert kept.read_text() == "from snapshot\n"
    assert ".borg-ui-restore-" in result[0]["restored"]


@pytest.mark.unit
def test_a_failed_hard_link_leaves_the_source_in_place(tmp_path, monkeypatch):
    src = tmp_path / "scratch-file"
    src.write_text("ours\n")

    def no_link(*args, **kwargs):
        raise PermissionError("hard links not supported")

    monkeypatch.setattr(sbs.os, "link", no_link)
    with pytest.raises(PermissionError):
        sbs._move_no_replace(src, tmp_path / "app.conf.restored")
    assert src.read_text() == "ours\n"
    assert not (tmp_path / "app.conf.restored").exists()


@pytest.mark.unit
def test_a_failed_rename_releases_the_claimed_folder(tmp_path, monkeypatch):
    src = tmp_path / "scratch-dir"
    src.mkdir()
    (src / "a").write_text("ours\n")

    def no_rename(*args, **kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(sbs.os, "rename", no_rename)
    with pytest.raises(OSError):
        sbs._move_no_replace(src, tmp_path / "nginx.restored")
    assert (src / "a").read_text() == "ours\n"
    assert not (tmp_path / "nginx.restored").exists()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_hard_link_keeps_the_copy_end_to_end(tmp_path, monkeypatch):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "from snapshot\n"})

    def no_link(*args, **kwargs):
        raise PermissionError("hard links not supported")

    monkeypatch.setattr(sbs.os, "link", no_link)
    result = await sbs.restore_side_by_side(
        ["local/etc/nginx/nginx.conf"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
    )
    assert (host / result[0]["restored"].lstrip("/")).read_text() == "from snapshot\n"


@pytest.mark.unit
def test_owners_from_borg_list_lines():
    lines = [
        '{"path": "local/etc/nginx", "uid": 0, "gid": 0, "type": "d"}',
        "",
        '{"path": "local/etc/nginx/site.conf", "uid": 33, "gid": 33}',
    ]
    assert sbs.owners_from_json_lines(lines) == [
        ("local/etc/nginx", 0, 0),
        ("local/etc/nginx/site.conf", 33, 33),
    ]


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["not json", '{"path": "local/etc/nginx/x"}'])
def test_an_unreadable_owner_record_is_not_skipped(bad):
    with pytest.raises(ValueError):
        sbs.owners_from_json_lines(['{"path": "a", "uid": 0, "gid": 0}', bad])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_other_users_files_get_their_owner_back(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "x\n"})

    async def owners(member: str):
        return [
            ("local/etc/nginx", 0, 0),
            ("local/etc/nginx/nginx.conf", 0, 0),
            ("local/etc/nginx/site one.conf", 33, 33),
            ("local/etc/nginx/b.conf", 1000, 1000),
            ("local/etc/nginx/c.conf", 33, 33),
        ]

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
        owners=owners,
    )
    assert result[0]["command"] == (
        "sudo cp -a --no-preserve=ownership --remove-destination"
        " /etc/nginx.restored-2026-11-20/. /etc/nginx/"
        " && sudo chown -h 33:33 '/etc/nginx/site one.conf' /etc/nginx/c.conf"
        " && sudo chown -h 1000:1000 /etc/nginx/b.conf"
    )
    assert result[0]["owners_unknown"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unknown_owners_still_offer_the_copy(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "x\n"})

    async def broken(member: str):
        raise RuntimeError("borg list exited 2")

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
        owners=broken,
    )
    assert result[0]["command"].startswith("sudo cp -a")
    assert "chown" not in result[0]["command"]
    assert result[0]["owners_unknown"] is True


@pytest.mark.unit
@pytest.mark.parametrize("code", [1, 105, 2])
def test_a_borg_list_that_did_not_exit_cleanly_means_unknown_owners(code):
    with pytest.raises(RuntimeError):
        sbs.owners_from_list_output(code, '{"path": "a", "uid": 0, "gid": 0}\n')
    assert sbs.owners_from_list_output(0, '{"path": "a", "uid": 33, "gid": 33}\n') == [
        ("a", 33, 33)
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_unreadable_record_flags_unknown_owners(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract({"local/etc/nginx/nginx.conf": "x\n"})

    async def partial(member: str):
        return sbs.owners_from_list_output(
            0, '{"path": "a", "uid": 0, "gid": 0}\nbad\n'
        )

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
        owners=partial,
    )
    assert result[0]["owners_unknown"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_during_the_owner_lookup_stops_the_rest(tmp_path):
    host = _host(tmp_path)
    extract = _fake_extract(
        {"local/etc/nginx/nginx.conf": "x\n", "local/etc/ssh/sshd_config": "y\n"}
    )
    asked = []

    async def killed(member: str):
        asked.append(member)
        return sbs.owners_from_list_output(-15, "")

    result = await sbs.restore_side_by_side(
        ["local/etc/nginx", "local/etc/ssh"],
        destination=tmp_path,
        host_root=host,
        fallback_root=host / "var/backups/borg-ui-restored",
        today=DAY,
        extract=extract,
        owners=killed,
    )
    assert asked == ["local/etc/nginx"]
    assert [entry["original"] for entry in result] == ["/etc/nginx"]
    assert result[0]["owners_unknown"] is True


@pytest.mark.unit
def test_a_long_owner_group_is_split_into_bounded_chown_lines(tmp_path):
    items = [(f"local/data/file-{n:06d}", 999, 999) for n in range(20_000)]
    commands = sbs.chown_commands(items, tmp_path, tmp_path)
    assert len(commands) > 1
    assert all(c.startswith("sudo chown -h 999:999 ") for c in commands)
    assert all(len(c) < sbs.CHOWN_BATCH_BYTES + 64 for c in commands)
    paths = [p for c in commands for p in c.split()[4:]]
    assert paths == [f"/local/data/file-{n:06d}" for n in range(20_000)]
