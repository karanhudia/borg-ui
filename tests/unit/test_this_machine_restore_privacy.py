"""The outcome of a Borg UI restore stays with admins and the data folder's owner."""

import errno
import json
import os
import stat
from pathlib import Path

import pytest

from app.services import self_restore as sr
from tests.unit.test_self_restore import FakeBorg, _comment, _kit, known  # noqa: F401
from tests.unit.test_self_restore_swap import _apply, _instance, _stage


@pytest.fixture
def umask_022():
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


FAILED = {
    "error": "OSError: /data/borg.db: permission denied",
    "archive": "a",
    "at": "2026-12-01T10:00:00+00:00",
    "recovery_error": "/data/ssh_keys: busy",
    "rollback_dir": "/data/restore-rollback/20261201T100000Z",
}


@pytest.mark.unit
def test_restore_details_are_for_admins_only(
    test_client, admin_headers, auth_headers, tmp_path, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    (tmp_path / "restore-failed.json").write_text(json.dumps(FAILED))

    admin = test_client.get("/api/this-machine", headers=admin_headers).json()
    assert admin["last_restore"]["error"] == FAILED["error"]
    assert admin["last_restore"]["recovery_error"] == FAILED["recovery_error"]
    assert admin["last_restore"]["rollback_dir"] == FAILED["rollback_dir"]

    other = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert other["last_restore"]["status"] == "rolled_back"
    assert other["last_restore"]["at"] == admin["last_restore"]["at"]
    assert other["last_restore"]["error"] is None
    assert other["last_restore"]["recovery_error"] is None
    assert other["last_restore"]["rollback_dir"] is None


@pytest.mark.unit
def test_failed_report_is_owner_only(tmp_path, umask_022):
    data = _instance(tmp_path)
    _stage(data)
    result = _apply(data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert result.status == "rolled_back"
    assert _mode(data / "restore-failed.json") == 0o600


@pytest.mark.unit
def test_applied_report_and_rollback_are_owner_only(tmp_path, umask_022):
    data = _instance(tmp_path)
    _stage(data)
    assert _apply(data).status == "applied"
    assert _mode(data / "restore-applied.json") == 0o600
    (rollback,) = (data / "restore-rollback").iterdir()
    assert _mode(rollback) == 0o700


@pytest.mark.unit
def test_reports_and_rollbacks_from_before_are_tightened_at_start(tmp_path, umask_022):
    data = _instance(tmp_path)
    for name in ("restore-applied.json", "restore-failed.json"):
        (data / name).write_text(json.dumps(FAILED))
        (data / name).chmod(0o644)
    old_rollback = data / "restore-rollback" / "20261201T100000Z"
    old_rollback.mkdir(parents=True, mode=0o755)
    left_over = data / "restore-pending.tmp"
    left_over.mkdir(mode=0o755)
    assert _apply(data).status == "none"
    for name in ("restore-applied.json", "restore-failed.json"):
        assert _mode(data / name) == 0o600
    assert _mode(old_rollback) == 0o700
    assert _mode(left_over) == 0o700


@pytest.mark.unit
def test_a_filesystem_without_modes_does_not_stop_the_restore(
    tmp_path, umask_022, monkeypatch
):
    from app.services import self_restore_swap as sr_swap

    def unsupported(*_args):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(sr_swap.os, "fchmod", unsupported)
    monkeypatch.setattr(sr_swap.os, "chmod", unsupported)
    data = _instance(tmp_path)
    (data / "restore-failed.json").write_text("{}")
    _stage(data)
    assert _apply(data).status == "applied"
    assert json.loads((data / "restore-applied.json").read_text())["archive"] == "a"


@pytest.mark.unit
def test_settling_keeps_the_report_owner_only(test_db, tmp_path, umask_022):
    path = tmp_path / "restore-applied.json"
    path.write_text(json.dumps({"archive": "a", "repository_path": "/repo"}))
    path.chmod(0o644)
    sr.settle_restored_run(test_db, tmp_path)
    assert json.loads(path.read_text())["settled"] is True
    assert _mode(path) == 0o600


@pytest.mark.asyncio
async def test_staged_restore_is_owner_only(known, tmp_path, umask_022):  # noqa: F811
    borg = FakeBorg({"/repo": [("a", "2026-12-01T10:00:00", _comment())]})
    while_extracting = []

    async def runner(cmd, env, cwd=None):
        if cmd[1] == "extract":
            while_extracting.append(_mode(tmp_path / "restore-pending.tmp"))
        return await borg(cmd, env, cwd)

    await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=runner)
    assert while_extracting == [0o700]
    pending = sr.pending_dir(tmp_path)
    assert _mode(pending) == 0o700


@pytest.mark.unit
def test_a_folder_it_cannot_tighten_is_reported(
    tmp_path, umask_022, monkeypatch, caplog
):
    from app.services import self_restore_swap as sr_swap

    def not_owner(path, *_args):
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(sr_swap.os, "chmod", not_owner)
    data = _instance(tmp_path)
    (data / "restore-rollback" / "20261201T100000Z").mkdir(parents=True)
    with caplog.at_level("WARNING"):
        assert _apply(data).status == "none"
    assert "20261201T100000Z" in caplog.text and "owner-only" in caplog.text


@pytest.mark.unit
def test_symlinks_are_left_alone(tmp_path, umask_022):
    data = _instance(tmp_path)
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}")
    elsewhere.chmod(0o644)
    (data / "restore-failed.json").symlink_to(shared)
    (data / "restore-applied.json").symlink_to(elsewhere)
    (data / "restore-pending.tmp").symlink_to(shared)
    (shared / "child").mkdir(mode=0o755)
    (data / "restore-rollback").symlink_to(shared)
    assert _apply(data).status == "none"
    assert _mode(shared) == 0o755 and _mode(elsewhere) == 0o644
    assert _mode(shared / "child") == 0o755


@pytest.mark.unit
def test_tightened_at_start_on_postgres_too(tmp_path, umask_022, monkeypatch):
    from app.config import settings
    from app.database import db_upgrade

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "database_url", "postgresql://u@db/borg")
    report = tmp_path / "restore-failed.json"
    report.write_text(json.dumps(FAILED))
    report.chmod(0o644)
    assert db_upgrade.apply_pending_restore_from_settings().status == "none"
    assert _mode(report) == 0o600


@pytest.mark.unit
def test_an_unreadable_rollback_root_does_not_stop_start(
    tmp_path, umask_022, monkeypatch
):
    from app.services import self_restore_swap as sr_swap

    data = _instance(tmp_path)
    root = data / "restore-rollback"
    root.mkdir()
    real_lstat = sr_swap.os.lstat

    def denied(path, *args, **kwargs):
        if Path(path) == root:
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(sr_swap.os, "lstat", denied)
    sr_swap.tighten_existing(data)


@pytest.mark.unit
def test_a_report_it_cannot_tighten_is_reported(
    tmp_path, umask_022, monkeypatch, caplog
):
    from app.services import self_restore_swap as sr_swap

    def not_owner(*_args):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(sr_swap.os, "fchmod", not_owner)
    path = tmp_path / "restore-applied.json"
    with caplog.at_level("WARNING"):
        sr_swap.write_private(path, "{}")
    assert path.read_text() == "{}"
    assert "restore-applied.json" in caplog.text and "owner-only" in caplog.text
