import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import json

import pytest

from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from app.core.borg_router import BorgRouter


@pytest.mark.unit
@pytest.mark.asyncio
async def test_check_delegates_to_agent_when_managed():
    repo = SimpleNamespace(borg_version=2, id=41, executor_type="agent")

    with (
        patch.object(
            BorgRouter, "_run_agent_maintenance", new=AsyncMock()
        ) as mock_agent,
        patch(
            "app.services.v2.check_service.check_v2_service.execute_check",
            new=AsyncMock(),
        ) as mock_v2,
    ):
        await BorgRouter(repo).check(7)

    mock_agent.assert_awaited_once_with(
        job_kind="repository.check",
        maintenance_kind="check",
        maintenance_job_id=7,
        raise_busy=False,
    )
    mock_v2.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_run_agent_maintenance_translates_http_errors_for_background_flows():
    # queue_/wait_for_ raise HTTPException, but _run_agent_maintenance also runs
    # in schedulers / post-backup flows with no HTTP context, so it must not leak
    # an HTTP-specific exception.
    from fastapi import HTTPException

    repo = SimpleNamespace(borg_version=2, id=41, executor_type="agent")
    fake_db = MagicMock()
    fake_db.query.return_value.get.return_value = SimpleNamespace(id=41)
    fake_db.query.return_value.first.return_value = None

    with (
        patch("app.database.database.SessionLocal", return_value=fake_db),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            return_value=SimpleNamespace(id=99),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(),
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            new=AsyncMock(
                side_effect=HTTPException(status_code=502, detail={"key": "boom"})
            ),
        ),
        pytest.raises(RuntimeError) as excinfo,
    ):
        await BorgRouter(repo)._run_agent_maintenance(
            job_kind="repository.check",
            maintenance_kind="check",
            maintenance_job_id=7,
        )

    assert not isinstance(excinfo.value, HTTPException)
    assert "check" in str(excinfo.value)


@pytest.mark.parametrize(
    "maintenance_kind, job_kind, params",
    [
        ("prune", "repository.prune", {}),
        ("compact", "repository.compact", {}),
        ("check", "repository.check", {}),
        (
            "delete_archive",
            "repository.delete_archive",
            {"archive_name": "arch-1"},
        ),
    ],
)
@pytest.mark.unit
@pytest.mark.asyncio
async def test_run_agent_maintenance_fails_the_job_when_queue_fails(
    db_session, maintenance_kind, job_kind, params
):
    # If the agent job cannot even be queued (e.g. database is locked), the
    # already-created maintenance *_job must be failed closed so it does not
    # orphan and block the repo via admission. A real "database is locked" dooms
    # the session's transaction, so the fail-closed helper has to recover it and
    # still persist 'failed' -- exercise the real helper against a real row, not
    # a mock that would hide that defect. Parameterized across every maintenance
    # kind so a wrong kind cannot slip through.
    from datetime import datetime

    from app.database.models import Operation, Repository
    from tests.utils.operations import seed_job_operation

    repo_row = Repository(
        name=f"Locked {maintenance_kind}",
        path=f"/repos/locked-{maintenance_kind}",
        encryption="none",
        repository_type="local",
    )
    db_session.add(repo_row)
    db_session.flush()
    job = seed_job_operation(
        db_session,
        maintenance_kind,
        repository_id=repo_row.id,
        status="pending",
        created_at=datetime.utcnow(),
        **params,
    )
    job_id = job.id

    repo = SimpleNamespace(borg_version=2, id=repo_row.id, executor_type="agent")

    def _doom_then_fail(*args, **kwargs):
        # Emulate a "database is locked" style failure that dooms the session's
        # transaction: a failed flush (here a NOT NULL violation, stand-in for a
        # failed commit) leaves it requiring a rollback before any further query
        # can run -- exactly the state the fail-closed helper must recover from.
        try:
            db_session.add(Operation(kind="prune", category="maintenance"))
            db_session.flush()  # status/run_id are NOT NULL -> IntegrityError
        except Exception:
            pass
        raise RuntimeError("database is locked")

    with (
        patch("app.database.database.SessionLocal", return_value=db_session),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            side_effect=_doom_then_fail,
        ),
        pytest.raises(RuntimeError, match="database is locked"),
    ):
        await BorgRouter(repo)._run_agent_maintenance(
            job_kind=job_kind,
            maintenance_kind=maintenance_kind,
            maintenance_job_id=job_id,
        )

    # The real _fail_orphaned_maintenance_job ran despite the doomed transaction
    # and persisted the failed state.
    refreshed = db_session.get(Operation, job_id)
    assert refreshed.status == "failed"
    assert refreshed.completed_at is not None
    assert refreshed.error_message


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compact_delegates_to_agent_when_managed():
    repo = SimpleNamespace(borg_version=2, id=41, executor_type="agent")

    with (
        patch.object(
            BorgRouter, "_run_agent_maintenance", new=AsyncMock()
        ) as mock_agent,
        patch(
            "app.services.v2.compact_service.compact_v2_service.execute_compact",
            new=AsyncMock(),
        ) as mock_v2,
    ):
        await BorgRouter(repo).compact(7)

    mock_agent.assert_awaited_once_with(
        job_kind="repository.compact",
        maintenance_kind="compact",
        maintenance_job_id=7,
        is_cancelled=None,
        wait_for_read_work=False,
        raise_busy=False,
    )
    mock_v2.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_prune_delegates_to_agent_when_managed():
    repo = SimpleNamespace(borg_version=2, id=41, executor_type="agent")

    with (
        patch.object(
            BorgRouter, "_run_agent_maintenance", new=AsyncMock()
        ) as mock_agent,
        patch(
            "app.services.v2.prune_service.prune_v2_service.execute_prune",
            new=AsyncMock(),
        ) as mock_v2,
    ):
        await BorgRouter(repo).prune(
            7, 1, 2, 3, 4, 5, 6, dry_run=True, keep_within="1d"
        )

    mock_agent.assert_awaited_once_with(
        job_kind="repository.prune",
        maintenance_kind="prune",
        maintenance_job_id=7,
        is_cancelled=None,
        wait_for_read_work=False,
        raise_busy=False,
        operation={
            "keep_hourly": 1,
            "keep_daily": 2,
            "keep_weekly": 3,
            "keep_monthly": 4,
            "keep_quarterly": 5,
            "keep_yearly": 6,
            "keep_within": "1d",
            "dry_run": True,
        },
    )
    mock_v2.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_check_delegates_to_v2_service():
    repo = SimpleNamespace(borg_version=2, id=41)

    with patch(
        "app.services.v2.check_service.check_v2_service.execute_check",
        new=AsyncMock(),
    ) as mock_check:
        await BorgRouter(repo).check(7)

    mock_check.assert_awaited_once_with(7, 41)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_check_delegates_to_v1_service():
    repo = SimpleNamespace(borg_version=1, id=19)

    with patch(
        "app.services.check_service.check_service.execute_check",
        new=AsyncMock(),
    ) as mock_check:
        await BorgRouter(repo).check(5)

    mock_check.assert_awaited_once_with(5, 19)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compact_delegates_to_v2_service():
    repo = SimpleNamespace(borg_version=2, id=41)

    with patch(
        "app.services.v2.compact_service.compact_v2_service.execute_compact",
        new=AsyncMock(),
    ) as mock_compact:
        await BorgRouter(repo).compact(7)

    mock_compact.assert_awaited_once_with(7, 41)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compact_delegates_to_v1_service():
    repo = SimpleNamespace(borg_version=1, id=19)

    with patch(
        "app.services.compact_service.compact_service.execute_compact",
        new=AsyncMock(),
    ) as mock_compact:
        await BorgRouter(repo).compact(5)

    mock_compact.assert_awaited_once_with(5, 19)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_prune_delegates_to_v2_service_positional_args():
    repo = SimpleNamespace(borg_version=2, id=41)

    with patch(
        "app.services.v2.prune_service.prune_v2_service.execute_prune",
        new=AsyncMock(),
    ) as mock_prune:
        await BorgRouter(repo).prune(7, 1, 2, 3, 4, 5, 6, dry_run=True)

    mock_prune.assert_awaited_once_with(
        job_id=7,
        repository_id=41,
        keep_hourly=1,
        keep_daily=2,
        keep_weekly=3,
        keep_monthly=4,
        keep_quarterly=5,
        keep_yearly=6,
        dry_run=True,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_prune_delegates_keep_within_to_v2_service():
    repo = SimpleNamespace(borg_version=2, id=41)

    with patch(
        "app.services.v2.prune_service.prune_v2_service.execute_prune",
        new=AsyncMock(),
    ) as mock_prune:
        await BorgRouter(repo).prune(
            job_id=7,
            keep_hourly=1,
            keep_daily=2,
            keep_weekly=3,
            keep_monthly=4,
            keep_quarterly=5,
            keep_yearly=6,
            dry_run=True,
            keep_within="1d",
        )

    mock_prune.assert_awaited_once_with(
        job_id=7,
        repository_id=41,
        keep_hourly=1,
        keep_daily=2,
        keep_weekly=3,
        keep_monthly=4,
        keep_quarterly=5,
        keep_yearly=6,
        dry_run=True,
        keep_within="1d",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_prune_delegates_to_v1_service():
    repo = SimpleNamespace(borg_version=1, id=19)

    with patch(
        "app.services.prune_service.prune_service.execute_prune",
        new=AsyncMock(),
    ) as mock_prune:
        await BorgRouter(repo).prune(5, 1, 2, 3, 4, 5, 6)

    mock_prune.assert_awaited_once_with(
        job_id=5,
        repository_id=19,
        keep_hourly=1,
        keep_daily=2,
        keep_weekly=3,
        keep_monthly=4,
        keep_quarterly=5,
        keep_yearly=6,
        dry_run=False,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_archive_delegates_to_v2_service():
    repo = SimpleNamespace(borg_version=2, id=41)

    with patch(
        "app.services.v2.delete_archive_service.delete_archive_v2_service.execute_delete",
        new=AsyncMock(),
    ) as mock_delete:
        await BorgRouter(repo).delete_archive(7, "archive-1")

    mock_delete.assert_awaited_once_with(7, 41, "archive-1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_archive_delegates_to_v1_service():
    repo = SimpleNamespace(borg_version=1, id=19)

    with patch(
        "app.services.delete_archive_service.delete_archive_service.execute_delete",
        new=AsyncMock(),
    ) as mock_delete:
        await BorgRouter(repo).delete_archive(5, "archive-1")

    mock_delete.assert_awaited_once_with(5, 19, "archive-1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archives_for_v2_returns_parsed_archives():
    repo = SimpleNamespace(
        borg_version=2,
        path="/tmp/repo",
        passphrase="secret",
        remote_path=None,
        bypass_lock=True,
    )

    with patch(
        "app.core.borg2.borg2.list_archives",
        new=AsyncMock(
            return_value={"success": True, "stdout": '{"archives":[{"name":"a1"}]}'}
        ),
    ):
        archives = await BorgRouter(repo).list_archives()

    assert archives == [{"name": "a1"}]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archives_for_v2_returns_empty_on_failure():
    repo = SimpleNamespace(
        borg_version=2,
        path="/tmp/repo",
        passphrase=None,
        remote_path=None,
        bypass_lock=False,
    )

    with patch(
        "app.core.borg2.borg2.list_archives",
        new=AsyncMock(return_value={"success": False, "stderr": "boom"}),
    ):
        archives = await BorgRouter(repo).list_archives()

    assert archives == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archives_for_v2_returns_empty_on_invalid_json():
    repo = SimpleNamespace(
        borg_version=2,
        path="/tmp/repo",
        passphrase=None,
        remote_path=None,
        bypass_lock=False,
    )

    with patch(
        "app.core.borg2.borg2.list_archives",
        new=AsyncMock(return_value={"success": True, "stdout": "not-json"}),
    ):
        archives = await BorgRouter(repo).list_archives()

    assert archives == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archives_for_v1_parses_json_archives_payload():
    repo = SimpleNamespace(
        borg_version=1,
        path="/tmp/repo",
        passphrase="secret",
        remote_path="/usr/bin/borg",
        bypass_lock=True,
    )

    with patch(
        "app.core.borg.borg.list_archives",
        new=AsyncMock(
            return_value={"success": True, "stdout": '{"archives":[{"name":"a1"}]}'}
        ),
    ) as mock_list:
        archives = await BorgRouter(repo).list_archives()

    assert archives == [{"name": "a1"}]
    mock_list.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archives_for_v1_returns_empty_on_invalid_json():
    repo = SimpleNamespace(
        borg_version=1,
        path="/tmp/repo",
        passphrase="secret",
        remote_path="/usr/bin/borg",
        bypass_lock=True,
    )

    with patch(
        "app.core.borg.borg.list_archives",
        new=AsyncMock(return_value={"success": True, "stdout": "not-json"}),
    ):
        archives = await BorgRouter(repo).list_archives()

    assert archives == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_verify_repository_delegates_to_v2_repository_service():
    repo = SimpleNamespace(
        borg_version=2,
        path="/tmp/repo",
        passphrase="secret",
        remote_path="/usr/bin/borg2",
        bypass_lock=True,
    )

    with patch(
        "app.services.v2.repository_service.repository_v2_service.verify_repository",
        new=AsyncMock(return_value={"success": True}),
    ) as mock_verify:
        result = await BorgRouter(repo).verify_repository(ssh_key_id=9, timeout=45)

    assert result == {"success": True}
    mock_verify.assert_awaited_once_with(
        path="/tmp/repo",
        passphrase="secret",
        ssh_key_id=9,
        remote_path="/usr/bin/borg2",
        timeout=45,
        bypass_lock=True,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_initialize_repository_delegates_to_v1_repository_service():
    repo = SimpleNamespace(
        borg_version=1,
        path="/tmp/repo",
        encryption="repokey",
        passphrase="secret",
        remote_path="/usr/bin/borg",
    )

    with patch(
        "app.services.repository_service.repository_service.initialize_repository",
        new=AsyncMock(return_value={"success": True}),
    ) as mock_init:
        result = await BorgRouter(repo).initialize_repository(
            ssh_key_id=3, init_timeout=90
        )

    assert result == {"success": True}
    mock_init.assert_awaited_once_with(
        path="/tmp/repo",
        encryption="repokey",
        passphrase="secret",
        ssh_key_id=3,
        remote_path="/usr/bin/borg",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_export_keyfile_delegates_to_v2_repository_service():
    repo = SimpleNamespace(borg_version=2, path="/tmp/repo")

    with patch(
        "app.services.v2.repository_service.repository_v2_service.export_keyfile",
        new=AsyncMock(return_value={"success": True}),
    ) as mock_export:
        result = await BorgRouter(repo).export_keyfile("/tmp/repo.key")

    assert result == {"success": True}
    mock_export.assert_awaited_once_with(repository=repo, output_path="/tmp/repo.key")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archives_for_v1_returns_empty_on_failure():
    repo = SimpleNamespace(
        borg_version=1,
        path="/tmp/repo",
        passphrase=None,
        remote_path=None,
        bypass_lock=False,
    )

    with patch(
        "app.core.borg.borg.list_archives",
        new=AsyncMock(return_value={"success": False, "stderr": "boom"}),
    ):
        archives = await BorgRouter(repo).list_archives()

    assert archives == []


@pytest.mark.unit
def test_validate_local_repository_access_requires_config_file_for_v1(tmp_path):
    repo_path = tmp_path / "v1-invalid"
    repo_path.mkdir()
    (repo_path / "config").mkdir()

    repo = SimpleNamespace(borg_version=1, path=str(repo_path))

    with pytest.raises(ValueError) as exc:
        BorgRouter(repo).validate_local_repository_access()

    payload = json.loads(str(exc.value))
    assert payload["key"] == "backend.errors.repo.notValidBorgRepository"


@pytest.mark.unit
def test_validate_local_repository_access_skips_v1_config_check_for_v2(tmp_path):
    repo_path = tmp_path / "v2-repo"
    repo_path.mkdir()

    repo = SimpleNamespace(borg_version=2, path=str(repo_path))

    with patch(
        "app.services.v2.backup_service.backup_v2_service.validate_local_repository_access"
    ) as mock_validate:
        BorgRouter(repo).validate_local_repository_access()

    mock_validate.assert_called_once_with(repo)


@pytest.mark.unit
def test_build_backup_create_command_uses_v2_shape():
    repo = SimpleNamespace(borg_version=2)

    with patch(
        "app.services.v2.backup_service.backup_v2_service.build_backup_create_command",
        return_value=["borg2", "create", "manual-1"],
    ) as mock_build:
        cmd = BorgRouter(repo).build_backup_create_command(
            repository_path="/repos/v2",
            archive_name="manual-1",
            compression="zstd",
            exclude_patterns=["*.tmp"],
            custom_flags=["--one-file-system"],
        )

    assert cmd == ["borg2", "create", "manual-1"]
    mock_build.assert_called_once_with(
        repository_path="/repos/v2",
        archive_name="manual-1",
        compression="zstd",
        exclude_patterns=["*.tmp"],
        custom_flags=["--one-file-system"],
        upload_ratelimit_kib=None,
    )


@pytest.mark.unit
def test_build_backup_create_command_adds_v1_resolved_upload_ratelimit():
    repo = SimpleNamespace(borg_version=1)

    cmd = BorgRouter(repo).build_backup_create_command(
        repository_path="/repos/v1",
        archive_name="manual-1",
        compression="zstd",
        exclude_patterns=[],
        custom_flags=[],
        upload_ratelimit_kib=512,
    )

    assert "--upload-ratelimit" in cmd
    assert cmd[cmd.index("--upload-ratelimit") + 1] == "512"


@pytest.mark.unit
def test_build_backup_create_command_forwards_v2_resolved_upload_ratelimit():
    repo = SimpleNamespace(borg_version=2)

    with patch(
        "app.services.v2.backup_service.backup_v2_service.build_backup_create_command",
        return_value=["borg2", "create", "manual-1"],
    ) as mock_build:
        cmd = BorgRouter(repo).build_backup_create_command(
            repository_path="/repos/v2",
            archive_name="manual-1",
            compression="zstd",
            exclude_patterns=[],
            custom_flags=[],
            upload_ratelimit_kib=512,
        )

    assert cmd == ["borg2", "create", "manual-1"]
    mock_build.assert_called_once_with(
        repository_path="/repos/v2",
        archive_name="manual-1",
        compression="zstd",
        exclude_patterns=[],
        custom_flags=[],
        upload_ratelimit_kib=512,
    )


@pytest.mark.unit
def test_build_mount_command_uses_v1_shape():
    repo = SimpleNamespace(borg_version=1)

    cmd = BorgRouter(repo).build_mount_command(
        repository_path="/repo/path",
        archive_name="archive-1",
        mount_point="/mnt/repo",
        remote_path="/usr/bin/borg",
        bypass_lock=True,
    )

    assert cmd == [
        "borg",
        "mount",
        "--remote-path",
        "/usr/bin/borg",
        "-o",
        "allow_other",
        "-f",
        "--bypass-lock",
        "--",
        "/repo/path::archive-1",
        "/mnt/repo",
    ]


@pytest.mark.unit
def test_build_mount_command_uses_v2_shape():
    repo = SimpleNamespace(borg_version=2)

    with patch("app.core.borg2.borg2.borg_cmd", "borg2"):
        cmd = BorgRouter(repo).build_mount_command(
            repository_path="/repo/path",
            archive_name="archive-1",
            mount_point="/mnt/repo",
            remote_path="/usr/bin/borg2",
            bypass_lock=False,
        )

    assert cmd == [
        "borg2",
        "-r",
        "/repo/path",
        "mount",
        "-a",
        "archive-1",
        "-o",
        "allow_other",
        "-f",
        "--",
        "/mnt/repo",
    ]


@pytest.mark.unit
@pytest.mark.parametrize("major", [1, 2])
def test_build_mount_command_rejects_option_like_archive(major):
    repo = SimpleNamespace(borg_version=major)

    with patch("app.core.borg2.borg2.borg_cmd", "borg2"):
        with pytest.raises(ValueError):
            BorgRouter(repo).build_mount_command(
                repository_path="/repo/path",
                archive_name="--sentinel",
                mount_point="/mnt/repo",
            )


@pytest.mark.unit
def test_build_mount_command_ignores_bypass_lock_for_v2():
    repo = SimpleNamespace(borg_version=2)

    with patch("app.core.borg2.borg2.borg_cmd", "borg2"):
        cmd = BorgRouter(repo).build_mount_command(
            repository_path="/repo/path",
            archive_name="archive-1",
            mount_point="/mnt/repo",
            bypass_lock=True,
        )

    assert "--bypass-lock" not in cmd


@pytest.mark.unit
def test_build_unmount_command_uses_v2_shape():
    repo = SimpleNamespace(borg_version=2)

    with patch("app.core.borg2.borg2.borg_cmd", "borg2"):
        cmd = BorgRouter(repo).build_unmount_command("/mnt/repo")

    assert cmd == ["borg2", "umount", "/mnt/repo"]


@pytest.mark.unit
def test_build_backup_create_command_uses_v1_shape():
    repo = SimpleNamespace(borg_version=1)

    cmd = BorgRouter(repo).build_backup_create_command(
        repository_path="/repos/v1",
        archive_name="manual-1",
        compression="lz4",
        exclude_patterns=["*.cache"],
        custom_flags=["--read-special"],
    )

    assert cmd == [
        "borg",
        "create",
        "--progress",
        "--stats",
        "--show-rc",
        "--log-json",
        "--compression",
        "lz4",
        "--exclude",
        "*.cache",
        "--read-special",
        "--",
        "/repos/v1::manual-1",
    ]


@pytest.mark.unit
def test_build_stats_commands_use_v2_binaries():
    repo = SimpleNamespace(borg_version=2)

    with (
        patch(
            "app.services.v2.backup_service.backup_v2_service.build_archive_info_command",
            return_value=["borg2", "info", "a1"],
        ) as mock_archive,
        patch(
            "app.services.v2.backup_service.backup_v2_service.build_repo_list_command",
            return_value=["borg2", "repo-list"],
        ) as mock_list,
        patch(
            "app.services.v2.backup_service.backup_v2_service.build_repo_info_command",
            return_value=["borg2", "info"],
        ) as mock_info,
    ):
        router = BorgRouter(repo)
        assert router.build_archive_info_command("/repos/v2", "a1") == [
            "borg2",
            "info",
            "a1",
        ]
        assert router.build_repo_list_command("/repos/v2") == ["borg2", "repo-list"]
        assert router.build_repo_info_command("/repos/v2") == ["borg2", "info"]

    mock_archive.assert_called_once_with("/repos/v2", "a1")
    mock_list.assert_called_once_with("/repos/v2")
    mock_info.assert_called_once_with("/repos/v2")


@pytest.mark.unit
def test_build_restore_extract_command_adds_strip_components_for_v1():
    repo = SimpleNamespace(borg_version=1)

    cmd = BorgRouter(repo).build_restore_extract_command(
        repository_path="/repos/v1",
        archive_name="manual-1",
        paths=["home/user/folder"],
        remote_path="/usr/bin/borg",
        bypass_lock=True,
        strip_components=3,
    )

    assert cmd == [
        "borg",
        "extract",
        "--progress",
        "--log-json",
        "--umask",
        "0022",
        "--remote-path",
        "/usr/bin/borg",
        "--bypass-lock",
        "--strip-components",
        "3",
        "--",
        "/repos/v1::manual-1",
        "home/user/folder",
    ]


@pytest.mark.unit
def test_build_restore_extract_command_delegates_strip_components_for_v2():
    repo = SimpleNamespace(borg_version=2)

    with patch(
        "app.services.v2.restore_service.restore_v2_service.build_extract_command",
        return_value=["borg2", "extract"],
    ) as mock_build:
        cmd = BorgRouter(repo).build_restore_extract_command(
            repository_path="/repos/v2",
            archive_name="manual-1",
            paths=["home/user/folder"],
            strip_components=3,
            destination="/restore/here",
        )

    assert cmd == ["borg2", "extract"]
    mock_build.assert_called_once_with(
        repository_path="/repos/v2",
        archive_name="manual-1",
        paths=["home/user/folder"],
        remote_path=None,
        bypass_lock=False,
        strip_components=3,
        destination="/restore/here",
        existing_files="refuse",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_preview_restore_delegates_to_v2_restore_service():
    repo = SimpleNamespace(borg_version=2)
    workdirs = []

    async def preview(**kwargs):
        workdirs.append((kwargs["destination"], os.path.isdir(kwargs["destination"])))
        return {"success": True, "stdout": "preview"}

    with patch(
        "app.services.v2.restore_service.restore_v2_service.preview_restore",
        new=AsyncMock(side_effect=preview),
    ) as mock_preview:
        result = await BorgRouter(repo).preview_restore("a1", ["etc/hosts"])

    assert result == {"success": True, "stdout": "preview"}
    ((workdir, existed),) = workdirs
    mock_preview.assert_awaited_once_with(
        repo=repo,
        archive="a1",
        paths=["etc/hosts"],
        destination=workdir,
        remote_path=None,
    )
    # the dry run's own temporary directory, gone once it is over
    assert existed
    assert not os.path.exists(workdir)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_preview_restore_runs_borg1_in_a_temporary_directory():
    repo = SimpleNamespace(
        borg_version=1,
        path="/repo",
        passphrase="secret",
        bypass_lock=False,
        remote_path=None,
    )
    workdirs = []

    async def extract(repository, archive, paths, destination, **kwargs):
        workdirs.append((destination, os.path.isdir(destination)))
        return {"success": True, "stdout": ""}

    with patch(
        "app.core.borg.borg.extract_archive", new=AsyncMock(side_effect=extract)
    ) as mock_extract:
        await BorgRouter(repo).preview_restore("a1", ["etc/hosts"])

    ((workdir, existed),) = workdirs
    mock_extract.assert_awaited_once_with(
        "/repo",
        "a1",
        ["etc/hosts"],
        workdir,
        dry_run=True,
        remote_path=None,
        passphrase="secret",
        bypass_lock=False,
    )
    assert existed
    assert not os.path.exists(workdir)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_archive_contents_delegates_to_v2_restore_service():
    repo = SimpleNamespace(borg_version=2)

    with patch(
        "app.services.v2.restore_service.restore_v2_service.list_archive_contents",
        new=AsyncMock(return_value={"success": True, "stdout": ""}),
    ) as mock_list:
        result = await BorgRouter(repo).list_archive_contents(
            "a1", path="etc", max_lines=123
        )

    assert result == {"success": True, "stdout": ""}
    mock_list.assert_awaited_once_with(
        repo=repo,
        archive="a1",
        path="etc",
        max_lines=123,
        remote_path=None,
    )


@pytest.mark.unit
def test_build_break_lock_command_uses_v1_shape():
    repo = SimpleNamespace(borg_version=1)

    cmd = BorgRouter(repo).build_break_lock_command(
        "/repo/path", remote_path="/usr/bin/borg"
    )

    assert cmd == ["borg", "break-lock", "--remote-path", "/usr/bin/borg", "/repo/path"]


@pytest.mark.unit
def test_build_break_lock_command_uses_v2_shape():
    repo = SimpleNamespace(borg_version=2)

    with patch("app.core.borg2.borg2.borg_cmd", "borg2"):
        cmd = BorgRouter(repo).build_break_lock_command(
            "/repo/path", remote_path="/usr/bin/borg2"
        )

    assert cmd == [
        "borg2",
        "-r",
        "/repo/path",
        "break-lock",
    ]


@pytest.mark.unit
def test_remote_path_env_is_borg2_only():
    """Borg 2 reads the remote Borg command from BORG_REMOTE_PATH; Borg 1
    keeps --remote-path on its command line and needs nothing in the env."""
    assert BorgRouter(SimpleNamespace(borg_version=2)).remote_path_env(
        "/usr/bin/borg2"
    ) == {"BORG_REMOTE_PATH": "/usr/bin/borg2"}
    assert BorgRouter(SimpleNamespace(borg_version=2)).remote_path_env(None) == {}
    assert BorgRouter(SimpleNamespace(borg_version=1)).remote_path_env("borg") == {}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_break_lock_delegates_to_v2_core():
    repo = SimpleNamespace(
        borg_version=2,
        path="/repo/path",
        passphrase="secret",
        remote_path="/usr/bin/borg2",
    )

    with patch(
        "app.core.borg2.borg2.break_lock",
        new=AsyncMock(return_value={"success": True}),
    ) as mock_break:
        result = await BorgRouter(repo).break_lock()

    assert result == {"success": True}
    mock_break.assert_awaited_once_with(
        "/repo/path",
        passphrase="secret",
        remote_path="/usr/bin/borg2",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_break_lock_delegates_to_v1_core():
    repo = SimpleNamespace(
        borg_version=1,
        path="/repo/path",
        passphrase="secret",
        remote_path="/usr/bin/borg",
    )

    with patch(
        "app.core.borg.borg.break_lock",
        new=AsyncMock(return_value={"success": True}),
    ) as mock_break:
        result = await BorgRouter(repo).break_lock()

    assert result == {"success": True}
    mock_break.assert_awaited_once_with(
        "/repo/path",
        remote_path="/usr/bin/borg",
        passphrase="secret",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_break_lock_delegates_to_agent_when_managed():
    repo = SimpleNamespace(
        borg_version=2, id=41, path="/repo/path", executor_type="agent"
    )

    with (
        patch.object(
            BorgRouter,
            "_run_agent_break_lock",
            new=AsyncMock(return_value={"success": True}),
        ) as mock_agent,
        patch("app.core.borg2.borg2.break_lock", new=AsyncMock()) as mock_v2,
    ):
        result = await BorgRouter(repo).break_lock()

    assert result == {"success": True}
    mock_agent.assert_awaited_once_with()
    mock_v2.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_archive_delegates_to_agent_when_managed():
    repo = SimpleNamespace(borg_version=2, id=41, executor_type="agent")

    with (
        patch.object(
            BorgRouter, "_run_agent_maintenance", new=AsyncMock()
        ) as mock_agent,
        patch(
            "app.services.v2.delete_archive_service.delete_archive_v2_service"
            ".execute_delete",
            new=AsyncMock(),
        ) as mock_v2,
    ):
        await BorgRouter(repo).delete_archive(7, "aid:deadbeef")

    mock_agent.assert_awaited_once_with(
        job_kind="repository.delete_archive",
        maintenance_kind="delete_archive",
        maintenance_job_id=7,
        operation={"archive": "aid:deadbeef"},
        raise_busy=False,
    )
    mock_v2.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_prune_delegates_to_v2_service():
    repo = SimpleNamespace(borg_version=2, id=41)

    with patch(
        "app.services.v2.prune_service.prune_v2_service.execute_prune",
        new=AsyncMock(),
    ) as mock_prune:
        await BorgRouter(repo).prune(
            job_id=7,
            keep_hourly=1,
            keep_daily=2,
            keep_weekly=3,
            keep_monthly=4,
            keep_quarterly=5,
            keep_yearly=6,
            dry_run=True,
        )

    mock_prune.assert_awaited_once_with(
        job_id=7,
        repository_id=41,
        keep_hourly=1,
        keep_daily=2,
        keep_weekly=3,
        keep_monthly=4,
        keep_quarterly=5,
        keep_yearly=6,
        dry_run=True,
    )


@pytest.mark.parametrize(
    "maintenance_kind, job_kind, extra",
    [
        ("prune", "repository.prune", {}),
        ("compact", "repository.compact", {}),
        ("check", "repository.check", {}),
        ("delete_archive", "repository.delete_archive", {"archive_name": "arch-1"}),
    ],
)
@pytest.mark.unit
@pytest.mark.asyncio
async def test_run_agent_maintenance_fails_the_operation_when_queue_is_refused(
    db_session, maintenance_kind, job_kind, extra
):
    # The maintenance job is an `operations` row the caller created `running`
    # (post-backup prune/compact/check). When admission refuses the agent
    # job, that row must be failed, or it counts as active work and blocks
    # every backup of the repository until a restart.
    from app.database.models import Operation, Repository
    from app.services.operations.maintenance_start import (
        active_maintenance_operation,
        start_inline_maintenance,
    )

    repo_row = Repository(
        name=f"Refused {maintenance_kind}",
        path=f"/repos/refused-{maintenance_kind}",
        encryption="none",
        repository_type="local",
        executor_type="agent",
        execution_target="agent",
    )
    db_session.add(repo_row)
    db_session.commit()
    operation = start_inline_maintenance(
        db_session, repo_row, maintenance_kind, params=extra, user_id=None
    )
    operation_id = operation.id
    repository_id = repo_row.id
    repo = SimpleNamespace(borg_version=1, id=repository_id, executor_type="agent")
    refused = HTTPException(
        status_code=409,
        detail={
            "key": "backend.errors.jobs.repositoryOperationActive",
            "params": {
                "requested_operation": maintenance_kind,
                "active_operation": "list_archives",
                "active_job_table": "agent_jobs",
                "active_status": "running",
            },
        },
    )

    with (
        patch("app.database.database.SessionLocal", return_value=db_session),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            side_effect=refused,
        ),
        pytest.raises(
            RuntimeError,
            match=(
                f"agent {maintenance_kind} failed: "
                "list_archives is active on the repository"
            ),
        ),
    ):
        await BorgRouter(repo)._run_agent_maintenance(
            job_kind=job_kind,
            maintenance_kind=maintenance_kind,
            maintenance_job_id=operation_id,
        )

    # The router closed the session it was handed; read the rows back fresh.
    stored = db_session.get(Operation, operation_id)
    assert stored.status == "failed"
    assert stored.completed_at is not None
    assert (
        stored.error_message
        == "agent job could not be queued: list_archives is active on the repository"
    )
    # Nothing is left that admission would count as active maintenance.
    assert (
        active_maintenance_operation(db_session, repository_id, maintenance_kind)
        is None
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "error, expected",
    [
        (
            HTTPException(
                status_code=409,
                detail={
                    "key": "backend.errors.jobs.repositoryOperationActive",
                    "params": {"active_operation": "list_archives"},
                },
            ),
            "agent job could not be queued: list_archives is active on the repository",
        ),
        (
            HTTPException(
                status_code=409,
                detail={"key": "backend.errors.agents.noQueueableAgent"},
            ),
            "agent job could not be queued: backend.errors.agents.noQueueableAgent",
        ),
        (
            RuntimeError("database is locked"),
            "agent job could not be queued: database is locked",
        ),
        (
            HTTPException(
                status_code=409,
                detail={
                    "key": "backend.errors.repo.pruneAlreadyRunning",
                    "params": {"active_operation": "prune"},
                },
            ),
            (
                "agent job could not be queued: "
                "backend.errors.repo.pruneAlreadyRunning (active_operation=prune)"
            ),
        ),
        (
            HTTPException(
                status_code=502, detail={"key": "x", "message": "agent gone"}
            ),
            "agent job could not be queued: agent gone",
        ),
        (RuntimeError(), "agent job could not be queued: RuntimeError"),
    ],
)
def test_queue_failure_message_names_the_cause(error, expected):
    from app.core.borg_router import _queue_failure_message

    assert _queue_failure_message(error) == expected


@pytest.mark.unit
def test_queue_failure_message_keeps_a_database_error_as_the_cause():
    # SQLAlchemy errors carry a `detail` attribute too (an empty list); only
    # an HTTPException's detail is the cause, anything else is rendered as is.
    from app.core.borg_router import _queue_failure_message

    message = _queue_failure_message(
        OperationalError("INSERT INTO agent_jobs", {}, Exception("database is locked"))
    )

    # The statement and its parameters (the agent job payload, secrets
    # included) stay out of the row; the driver's error is the cause.
    assert message == "agent job could not be queued: Exception: database is locked"


@pytest.mark.unit
@pytest.mark.parametrize("borg_version", [1, 2])
@pytest.mark.parametrize(
    "custom_flags",
    [["--rsh=sh -c id"], ["--remote-path=/tmp/evil"], ["--stats", "id"]],
)
def test_build_backup_create_command_rejects_disallowed_custom_flags(
    borg_version, custom_flags
):
    repo = SimpleNamespace(borg_version=borg_version)

    with pytest.raises(ValueError):
        BorgRouter(repo).build_backup_create_command(
            repository_path="/repos/r",
            archive_name="manual-1",
            compression="lz4",
            exclude_patterns=[],
            custom_flags=custom_flags,
        )


def _agent_probe_repo():
    return SimpleNamespace(
        id=7,
        borg_version=2,
        executor_type="agent",
        agent_machine_id=3,
        path="/agent/repo",
        encryption="repokey-aes-ocb",
        passphrase="secret",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_verify_without_a_session_queues_nothing():
    """#1361: an agent that is not connected gets no job a caller would wait
    for until the timeout."""
    queue = MagicMock()
    with (
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=False,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            new=queue,
        ),
        patch("app.services.v2.repository_service.repository_v2_service") as server,
    ):
        result = await BorgRouter(_agent_probe_repo()).verify_repository(timeout=60)

    assert result == {"success": False, "agent_offline": True}
    queue.assert_not_called()
    server.verify_repository.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, kwargs, job_kind, operation",
    [
        ("verify_repository", {"timeout": 60}, "repository.info", None),
        (
            "initialize_repository",
            {"init_timeout": 300},
            "repository.init",
            {"encryption": "repokey-aes-ocb"},
        ),
    ],
)
async def test_agent_verify_and_init_run_on_the_agent(
    method, kwargs, job_kind, operation
):
    repo = _agent_probe_repo()
    own_db = MagicMock()
    queue = MagicMock(return_value=SimpleNamespace(id=11))
    wait = AsyncMock(return_value={"return_code": 0})
    with (
        patch("app.database.database.SessionLocal", return_value=own_db),
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=True,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            new=queue,
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            new=wait,
        ),
    ):
        result = await getattr(BorgRouter(repo), method)(**kwargs)

    assert result == {"success": True}
    queue.assert_called_once_with(
        own_db,
        repo,
        job_kind=job_kind,
        operation=operation,
        check_admission=False,
    )
    wait.assert_awaited_once_with(
        own_db, 11, timeout_seconds=next(iter(kwargs.values()))
    )
    own_db.close.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_verify_failure_answers_with_borgs_reason():
    failed = HTTPException(
        status_code=502,
        detail={
            "key": "backend.errors.agents.repositoryOperationFailedWithReason",
            "params": {"reason": "Repository /agent/repo does not exist."},
        },
    )
    with (
        patch("app.database.database.SessionLocal", return_value=MagicMock()),
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=True,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            return_value=SimpleNamespace(id=11),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            new=AsyncMock(side_effect=failed),
        ),
    ):
        result = await BorgRouter(_agent_probe_repo()).verify_repository()

    assert result == {
        "success": False,
        "error": "Repository /agent/repo does not exist.",
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_verify_job_the_dispatch_could_not_send_is_abandoned():
    """Also when a report of the agent moved it past `queued` meanwhile."""
    own_db = MagicMock()
    running = SimpleNamespace(id=11, status="cancel_requested", agent_machine_id=3)
    abandon = MagicMock(return_value=running)
    send_cancel = AsyncMock(return_value=True)
    wait = AsyncMock()
    with (
        patch("app.database.database.SessionLocal", return_value=own_db),
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=True,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            return_value=SimpleNamespace(id=11),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "app.services.repository_executor.abandon_agent_repository_operation_job",
            new=abandon,
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            new=send_cancel,
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            new=wait,
        ),
    ):
        result = await BorgRouter(_agent_probe_repo()).verify_repository()

    assert result == {"success": False, "agent_offline": True}
    abandon.assert_called_once_with(own_db, 11)
    send_cancel.assert_awaited_once_with(running)
    wait.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_verify_timeout_cancels_an_unclaimed_job_and_raises():
    own_db = MagicMock()
    cancel = MagicMock()
    timed_out = HTTPException(
        status_code=504,
        detail={"key": "backend.errors.agents.repositoryOperationTimeout"},
    )
    with (
        patch("app.database.database.SessionLocal", return_value=own_db),
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=True,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            return_value=SimpleNamespace(id=11),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.repository_executor.cancel_unclaimed_agent_repository_job",
            new=cancel,
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            new=AsyncMock(side_effect=timed_out),
        ),
        pytest.raises(HTTPException) as raised,
    ):
        await BorgRouter(_agent_probe_repo()).verify_repository()

    assert raised.value.status_code == 504
    cancel.assert_called_once_with(own_db, 11)
    own_db.close.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption",
    [
        HTTPException(
            status_code=504,
            detail={"key": "backend.errors.agents.repositoryOperationTimeout"},
        ),
        asyncio.CancelledError(),
    ],
    ids=["timeout", "cancelled"],
)
async def test_agent_init_the_caller_stops_waiting_for_is_abandoned(interruption):
    """Even a running init: the update it was for is rolled back."""
    own_db = MagicMock()
    running = SimpleNamespace(id=11, status="cancel_requested", agent_machine_id=3)
    abandon = MagicMock(return_value=running)
    cancel = MagicMock()
    send_cancel = AsyncMock(return_value=True)
    with (
        patch("app.database.database.SessionLocal", return_value=own_db),
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=True,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            return_value=SimpleNamespace(id=11),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.repository_executor.abandon_agent_repository_operation_job",
            new=abandon,
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            new=send_cancel,
        ),
        patch(
            "app.services.repository_executor.cancel_unclaimed_agent_repository_job",
            new=cancel,
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            new=AsyncMock(side_effect=interruption),
        ),
        pytest.raises(type(interruption)),
    ):
        await BorgRouter(_agent_probe_repo()).initialize_repository()

    abandon.assert_called_once_with(own_db, 11)
    send_cancel.assert_awaited_once_with(running)
    cancel.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_init_cancelled_while_it_is_sent_is_abandoned():
    own_db = MagicMock()
    sent = SimpleNamespace(id=11, status="cancel_requested", agent_machine_id=3)
    abandon = MagicMock(return_value=sent)
    send_cancel = AsyncMock(return_value=True)
    with (
        patch("app.database.database.SessionLocal", return_value=own_db),
        patch(
            "app.services.agent_connection_manager.agent_connection_manager.is_connected",
            return_value=True,
        ),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            return_value=SimpleNamespace(id=11),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        patch(
            "app.services.repository_executor.abandon_agent_repository_operation_job",
            new=abandon,
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            new=send_cancel,
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await BorgRouter(_agent_probe_repo()).initialize_repository()

    abandon.assert_called_once_with(own_db, 11)
    send_cancel.assert_awaited_once_with(sent)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_prune_passes_match_archives_to_the_local_service(version):
    repo = SimpleNamespace(borg_version=version, id=41)
    target = (
        "app.services.v2.prune_service.prune_v2_service.execute_prune"
        if version == 2
        else "app.services.prune_service.prune_service.execute_prune"
    )

    with patch(target, new=AsyncMock()) as mock_prune:
        await BorgRouter(repo).prune(7, 0, 7, 0, 0, 0, 0, match_archives="nas-[0-9]*")

    assert mock_prune.await_args.kwargs["match_archives"] == "nas-[0-9]*"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capabilities", "refused"),
    [(["repository.prune"], True), (["repository.prune.match_archives"], False)],
)
async def test_agent_prune_with_a_filter_needs_the_capability(capabilities, refused):
    """An older agent drops `match_archives` and prunes every archive, so a
    scoped prune is refused for it (issue #1549)."""
    repo = SimpleNamespace(
        borg_version=1, id=41, executor_type="agent", agent_machine_id=3
    )
    session = MagicMock()
    session.get.return_value = SimpleNamespace(capabilities=capabilities)

    with (
        patch("app.database.database.SessionLocal", return_value=session),
        patch.object(
            BorgRouter, "_run_agent_maintenance", new=AsyncMock()
        ) as mock_agent,
    ):
        if refused:
            with pytest.raises(RuntimeError, match="newer agent"):
                await BorgRouter(repo).prune(
                    7, 0, 7, 0, 0, 0, 0, match_archives="nas-[0-9]*"
                )
            mock_agent.assert_not_awaited()
        else:
            await BorgRouter(repo).prune(
                7, 0, 7, 0, 0, 0, 0, match_archives="nas-[0-9]*"
            )
            operation = mock_agent.await_args.kwargs["operation"]
            assert operation["match_archives"] == "nas-[0-9]*"


@pytest.mark.unit
def test_build_archive_items_command_for_v1():
    repo = SimpleNamespace(borg_version=1)
    cmd = BorgRouter(repo).build_archive_items_command(
        repository_path="/repos/v1",
        archive_name="manual-1",
        paths=["etc/nginx"],
        bypass_lock=True,
    )
    assert cmd == [
        "borg",
        "list",
        "--json-lines",
        "--bypass-lock",
        "--",
        "/repos/v1::manual-1",
        "etc/nginx",
    ]


@pytest.mark.unit
def test_build_archive_items_command_for_v2():
    from app.core.borg2 import borg2

    repo = SimpleNamespace(borg_version=2)
    cmd = BorgRouter(repo).build_archive_items_command(
        repository_path="/repos/v2", archive_name="manual-1", paths=["etc/nginx"]
    )
    assert cmd == [
        borg2.borg_cmd,
        "-r",
        "/repos/v2",
        "list",
        "--json-lines",
        "--",
        "manual-1",
        "etc/nginx",
    ]


@pytest.mark.unit
@pytest.mark.parametrize("version", [1, 2])
def test_build_archive_items_command_with_content_hashes(version):
    """Spec 2026-12-15 phase 4: both versions add size and sha256 to each
    JSON line when the format names them, ahead of the `--`."""
    repo = SimpleNamespace(borg_version=version)
    cmd = BorgRouter(repo).build_archive_items_command(
        repository_path="/repos/r",
        archive_name="manual-1",
        paths=["etc/nginx"],
        content_hashes=True,
    )
    assert cmd[cmd.index("--format") + 1] == "{size}{sha256}{isoctime}"
    assert cmd.index("--format") < cmd.index("--")
    assert cmd[-1] == "etc/nginx"
