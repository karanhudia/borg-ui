import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

import json
import shlex

from app.database.database import JobLiveValues
from app.database.models import Operation, Repository, SSHConnection, SSHKey
from app.services.operations.backup_facade import resolve_backup_job
from app.services.operations.details import backup_details
from app.services.restore_check_canary import remote_restore_canary_staging
from tests.utils.operations import seed_job_operation
from app.services.remote_backup_service import (
    RemoteBackupService,
    _LINE_LEFT_OUT,
    _LIVE_REMOTE_PROGRESS,
    _MAX_LINE_SIZE,
    _collapse_carriage_returns,
    _lines,
    _apply_created_archive_stats,
    _parse_created_archive_name,
    _redact_command,
)


def _remote_entities(test_db):
    connection = SSHConnection(
        host="docker-host.example",
        username="backup",
        port=2222,
        is_backup_source=True,
        borg_binary_path="/usr/local/bin/borg-wrapper",
    )
    repository = Repository(
        name="Remote Repo",
        path="/repos/remote-direct",
        repository_type="ssh",
        encryption="none",
        remote_path="/usr/lib/borg/borg",
        compression="lz4",
    )
    test_db.add_all([connection, repository])
    test_db.flush()
    job = seed_job_operation(
        test_db,
        "backup",
        repository_id=repository.id,
        status="pending",
        execution_mode="remote_ssh",
        route_strategy="remote_direct",
        total_expected_size=1000,
    )
    repository.connection_id = connection.id
    backup_details(test_db, job).source_ssh_connection_id = connection.id
    test_db.commit()
    test_db.refresh(connection)
    test_db.refresh(repository)
    test_db.refresh(job)
    return connection, repository, job


def test_ssh_connection_defaults_to_path_resolved_borg(test_db):
    connection = SSHConnection(host="path.example", username="backup", port=22)
    test_db.add(connection)
    test_db.flush()

    assert connection.borg_binary_path == "borg"


def test_repository_url_uses_remote_path_for_same_source_connection(test_db):
    connection, repository, _job = _remote_entities(test_db)
    repository.path = "ssh://backup@docker-host.example:2222/repos/remote-direct"
    test_db.commit()

    service = RemoteBackupService()

    assert (
        service._get_repository_url(
            repository, test_db, source_ssh_connection=connection
        )
        == "/repos/remote-direct"
    )


def test_repository_url_keeps_canonical_ssh_url_for_different_connection(test_db):
    connection, repository, _job = _remote_entities(test_db)
    repository.path = "ssh://backup@docker-host.example:2222/repos/remote-direct"
    other_connection = SSHConnection(
        host="source.example",
        username="backup",
        port=22,
        is_backup_source=True,
    )
    test_db.add(other_connection)
    test_db.commit()

    service = RemoteBackupService()

    assert (
        service._get_repository_url(
            repository, test_db, source_ssh_connection=other_connection
        )
        == "ssh://backup@docker-host.example:2222/repos/remote-direct"
    )


@pytest.mark.asyncio
async def test_remote_sudo_command_relies_on_sudoers_env_keep(test_db, monkeypatch):
    connection, repository, _job = _remote_entities(test_db)
    connection.use_sudo = True
    test_db.commit()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    command = await RemoteBackupService()._build_remote_command(
        repository=repository,
        source_ssh_connection=connection,
        archive_name="test",
        source_paths=["/srv/data"],
        exclude_patterns=[],
        borg_binary_path=connection.borg_binary_path,
        use_sudo=True,
    )

    assert "sudo -n -H /usr/local/bin/borg-wrapper create" in command
    assert "--preserve-env" not in command
    assert "BORG_REMOTE_PATH='sudo -n -H /usr/local/bin/borg-wrapper'" in command
    assert "BORG_PASSPHRASE" not in command
    assert "BORG_RSH" not in command


@pytest.mark.asyncio
async def test_build_remote_command_passes_borg_env_through_sudo(test_db, monkeypatch):
    """The documented sudoers env_keep allowlist preserves the required Borg
    variables without allowing the command to override sudo's environment."""
    connection, repository, _job = _remote_entities(test_db)
    repository.encryption = "repokey"
    repository.passphrase = "s3cret pass"
    test_db.commit()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    service = RemoteBackupService()

    with_sudo = await service._build_remote_command(
        repository=repository,
        archive_name="{hostname}-{now}",
        source_paths=["/data"],
        exclude_patterns=[],
        borg_binary_path="/usr/bin/borg",
        use_sudo=True,
        source_ssh_connection=connection,
    )
    without_sudo = await service._build_remote_command(
        repository=repository,
        archive_name="{hostname}-{now}",
        source_paths=["/data"],
        exclude_patterns=[],
        borg_binary_path="/usr/bin/borg",
        use_sudo=False,
        source_ssh_connection=connection,
    )

    env_prefix = (
        "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes "
        "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes "
        "BORG_PASSPHRASE='s3cret pass' "
        "BORG_REMOTE_PATH=/usr/lib/borg/borg "
    )
    assert with_sudo.startswith(env_prefix + "sudo -n -H /usr/bin/borg create ")
    assert "--preserve-env" not in with_sudo
    assert without_sudo.startswith(env_prefix + "/usr/bin/borg create ")
    assert "sudo" not in without_sudo


@pytest.mark.asyncio
async def test_build_remote_command_preserve_env_lists_only_variables_set(
    test_db, monkeypatch
):
    """An unencrypted repository without remote_path sets neither
    BORG_PASSPHRASE nor BORG_REMOTE_PATH, and the preserve list follows."""
    connection, repository, _job = _remote_entities(test_db)
    repository.remote_path = None
    test_db.commit()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    service = RemoteBackupService()

    command = await service._build_remote_command(
        repository=repository,
        archive_name="{hostname}-{now}",
        source_paths=["/data"],
        exclude_patterns=[],
        borg_binary_path="/usr/bin/borg",
        use_sudo=True,
        source_ssh_connection=connection,
    )

    assert "sudo -n -H /usr/bin/borg create " in command
    assert "--preserve-env" not in command
    assert "BORG_PASSPHRASE" not in command
    assert "BORG_REMOTE_PATH" not in command


@pytest.mark.asyncio
async def test_build_remote_command_resolves_default_borg_before_sudo(
    test_db, monkeypatch
):
    """The default Borg command must not depend on sudo's secure_path."""
    connection, repository, _job = _remote_entities(test_db)
    repository.remote_path = None
    test_db.commit()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    command = await RemoteBackupService()._build_remote_command(
        repository=repository,
        archive_name="{hostname}-{now}",
        source_paths=["/data"],
        exclude_patterns=[],
        borg_binary_path="borg",
        use_sudo=True,
        source_ssh_connection=connection,
    )

    assert command.startswith(
        "export BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes "
        "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes && "
        "borg_path=$(command -v borg) && "
        'sudo -n -H "$borg_path" create '
    )


@pytest.mark.asyncio
async def test_execute_remote_backup_supports_legacy_repository_urls_without_backup_source_flag(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    connection.is_backup_source = False
    repository.connection_id = None
    repository.path = "ssh://backup@docker-host.example:2222/repos/remote-direct"
    test_db.commit()
    service = RemoteBackupService()
    commands = []
    connection_id = connection.id
    connection_host = connection.host
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(ssh_connection, command, job_id, db):
        commands.append(command)
        assert ssh_connection.id == connection_id
        # what the progress writes of the stream leave on the job
        running = resolve_backup_job(db, job_id)
        running.original_size = 500
        running.compressed_size = 250
        running.deduplicated_size = 125
        running.nfiles = 7
        db.commit()
        return {
            "success": True,
            "returncode": 0,
            "stdout": json.dumps(
                {"archive": {"name": "docker-host.example-2026-08-20T11:18:00"}}
            ),
            "stderr": "",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    send_success = AsyncMock()
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_success",
        send_success,
    )

    result = await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
        exclude_patterns=[],
        compression="lz4",
    )

    job = resolve_backup_job(test_db, job_id)
    assert result["success"] is True
    assert job.status == "completed"
    assert job.archive_name == "docker-host.example-2026-08-20T11:18:00"
    assert send_success.await_args.args[2] == "docker-host.example-2026-08-20T11:18:00"
    assert job.started_at is not None
    assert job.completed_at is not None
    assert job.remote_hostname == connection_host
    assert job.original_size == 500
    assert job.compressed_size == 250
    assert job.deduplicated_size == 125
    assert job.nfiles == 7
    assert job.progress == 100
    assert job.progress_percent == 100.0
    assert commands
    assert "/usr/local/bin/borg-wrapper create" in commands[0]
    assert "BORG_REMOTE_PATH=/usr/lib/borg/borg" in commands[0]
    assert "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes" in commands[0]
    assert "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes" in commands[0]


@pytest.mark.asyncio
async def test_execute_ssh_command_uses_public_key_only_authentication_options(
    monkeypatch,
):
    service = RemoteBackupService()
    connection = SSHConnection(
        id=7,
        host="truenas.example",
        username="backup",
        port=2222,
        ssh_key_id=42,
    )
    ssh_key = MagicMock(spec=SSHKey)
    job = MagicMock()
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHKey:
            query.filter.return_value.first.return_value = ssh_key
        elif model == Operation:
            query.filter.return_value.first.return_value = job
        return query

    db.query.side_effect = query_side_effect
    captured_cmd: list[str] = []

    process = AsyncMock()
    process.pid = 1234
    process.stdout.read = AsyncMock(return_value=b"")
    process.stderr.read = AsyncMock(return_value=b"")
    process.wait = AsyncMock(return_value=0)

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        captured_cmd.extend(cmd)
        return process

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )

    result = await service._execute_ssh_command(
        ssh_connection=connection,
        command="borg create /repo::archive /data",
        job_id=99,
        db=db,
    )

    assert result["success"] is True
    assert captured_cmd[:3] == ["ssh", "-i", "/tmp/source.key"]
    assert "BatchMode=yes" in captured_cmd
    assert "IdentitiesOnly=yes" in captured_cmd
    assert "PreferredAuthentications=publickey" in captured_cmd
    assert "PasswordAuthentication=no" in captured_cmd
    assert "NumberOfPasswordPrompts=0" in captured_cmd


@pytest.mark.asyncio
async def test_verify_remote_borg_resolves_default_path_before_sudo(monkeypatch):
    service = RemoteBackupService()
    connection = SSHConnection(
        id=7,
        host="truenas.example",
        username="backup",
        port=2222,
        ssh_key_id=42,
        borg_binary_path="borg",
        use_sudo=True,
    )
    ssh_key = MagicMock(spec=SSHKey)
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHConnection:
            query.filter.return_value.first.return_value = connection
        elif model == SSHKey:
            query.filter.return_value.first.return_value = ssh_key
        return query

    db.query.side_effect = query_side_effect
    captured_cmd: list[str] = []
    process = AsyncMock()
    process.communicate = AsyncMock(return_value=(b"borg 1.4.5", b""))
    process.returncode = 0

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        captured_cmd.extend(cmd)
        return process

    monkeypatch.setattr("app.services.remote_backup_service.SessionLocal", lambda: db)
    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )

    result = await service.verify_remote_borg(connection.id)

    assert result == {"installed": True, "version": "1.4.5", "path": "borg"}
    assert captured_cmd[-1] == (
        'borg_path=$(command -v borg) && exec sudo -n -H "$borg_path" --version'
    )


@pytest.mark.asyncio
async def test_execute_remote_backup_keeps_completed_status_when_success_notification_fails(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(*args, **kwargs):
        return {
            "success": True,
            "returncode": 0,
            "stdout": "{}",
            "stderr": "",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_success",
        AsyncMock(side_effect=RuntimeError("notification failed")),
    )

    result = await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert result["success"] is True
    assert job.status == "completed"
    assert job.error_message is None


@pytest.mark.asyncio
async def test_execute_remote_backup_records_failure_on_same_job_row(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(*args, **kwargs):
        return {
            "success": False,
            "returncode": 2,
            "stdout": "",
            "stderr": "changed file",
            "error": "Remote backup failed with exit code 2",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_failure",
        AsyncMock(),
    )

    result = await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert result["success"] is False
    assert job.status == "failed"
    assert job.completed_at is not None
    assert job.error_message == "Remote backup failed with exit code 2"


@pytest.mark.asyncio
async def test_execute_remote_backup_rejects_different_source_and_repository_connections(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    other_connection = SSHConnection(host="other.example", username="backup", port=22)
    test_db.add(other_connection)
    test_db.flush()
    repository.connection_id = other_connection.id
    test_db.commit()

    service = RemoteBackupService()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    with pytest.raises(Exception, match="same SSH connection"):
        await service.execute_remote_backup(
            job_id=job.id,
            source_ssh_connection_id=connection.id,
            repository_id=repository.id,
            source_paths=["/var/lib/data"],
        )


@pytest.mark.asyncio
async def test_execute_remote_backup_keeps_failed_status_when_failure_notification_fails(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(*args, **kwargs):
        return {
            "success": False,
            "returncode": 2,
            "stdout": "",
            "stderr": "changed file",
            "error": "Remote backup failed with exit code 2",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_failure",
        AsyncMock(side_effect=RuntimeError("notification failed")),
    )

    result = await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert result["success"] is False
    assert job.status == "failed"
    assert job.error_message == "Remote backup failed with exit code 2"


def test_progress_counters_a_column_cannot_take_are_left_out(test_db):
    """A progress report is taken as far as its columns can hold it: a
    counter that is no number, negative or too large keeps its last value."""
    job = seed_job_operation(test_db, "backup", repository="/repo", status="running")
    test_db.commit()
    job = resolve_backup_job(test_db, job.id)
    live = JobLiveValues(job, *_LIVE_REMOTE_PROGRESS)
    live.total_expected_size = 1000
    reports = [
        {"original_size": 100, "compressed_size": 50, "nfiles": 3},
        {
            "original_size": 2**63,
            "compressed_size": "60",
            "deduplicated_size": -1,
            "nfiles": 2**31,
        },
    ]

    for report in reports:
        RemoteBackupService._apply_progress_json(job.id, report, live)
    live.apply_to(job)
    test_db.commit()

    assert (job.original_size, job.compressed_size, job.nfiles) == (100, 50, 3)
    assert job.deduplicated_size in (0, None)
    assert job.progress == 10


@pytest.mark.asyncio
async def test_progress_from_json_only_sets_percent_with_known_total(test_db):
    job_without_total = seed_job_operation(
        test_db, "backup", repository="/repo", status="running"
    )
    job_with_total = seed_job_operation(
        test_db,
        "backup",
        repository="/repo",
        status="running",
        total_expected_size=1000,
    )
    test_db.add_all([job_without_total, job_with_total])
    test_db.commit()

    for job_id in (job_without_total.id, job_with_total.id):
        job = resolve_backup_job(test_db, job_id)
        live = JobLiveValues(job, *_LIVE_REMOTE_PROGRESS)
        live.total_expected_size = job.total_expected_size
        RemoteBackupService._apply_progress_json(
            job_id,
            {
                "original_size": 500,
                "compressed_size": 250,
                "deduplicated_size": 125,
                "nfiles": 7,
            },
            live,
        )
        live.apply_to(job)
    test_db.commit()

    test_db.refresh(job_without_total)
    test_db.refresh(job_with_total)
    without_total = resolve_backup_job(test_db, job_without_total.id)
    with_total = resolve_backup_job(test_db, job_with_total.id)
    assert without_total.original_size == 500
    assert without_total.compressed_size == 250
    assert without_total.deduplicated_size == 125
    assert without_total.nfiles == 7
    # no total, no proportion: unknown, not 0 % (#1154)
    assert without_total.progress is None
    assert without_total.progress_percent is None
    assert with_total.progress == 50
    assert with_total.progress_percent == 50.0


@pytest.mark.asyncio
async def test_execute_remote_backup_records_warning_exit_as_completed_with_warnings(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(*args, **kwargs):
        return {
            "success": False,
            "returncode": 1,
            "stdout": json.dumps({"archive": {"name": "host-2026-08-20T11:18:00"}}),
            "stderr": "BackupFileNotFoundError: /etc/dangling-symlink",
            "error": "Remote backup failed with exit code 1",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    send_warning = AsyncMock()
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_warning",
        send_warning,
    )

    result = await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert result["success"] is True
    assert job.status == "completed_with_warnings"
    assert job.progress == 100
    assert job.progress_percent == 100.0
    assert job.completed_at is not None
    assert job.archive_name == "host-2026-08-20T11:18:00"
    assert json.loads(job.error_message) == {
        "key": "backend.errors.service.backupCompletedWithWarning",
        "params": {"exitCode": 1},
    }
    send_warning.assert_awaited_once()
    assert send_warning.await_args.args[2] == "host-2026-08-20T11:18:00"


@pytest.mark.asyncio
async def test_execute_ssh_command_reports_transport_facts_only(monkeypatch):
    """_execute_ssh_command must not classify warnings - the exit code may be
    the remote shell's (127 = borg missing), so the caller decides."""
    service = RemoteBackupService()
    connection = SSHConnection(
        id=7,
        host="truenas.example",
        username="backup",
        port=2222,
        ssh_key_id=42,
    )
    ssh_key = MagicMock(spec=SSHKey)
    job = MagicMock()
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHKey:
            query.filter.return_value.first.return_value = ssh_key
        elif model == Operation:
            query.filter.return_value.first.return_value = job
        return query

    db.query.side_effect = query_side_effect

    process = AsyncMock()
    process.pid = 1234
    process.stdout.read = AsyncMock(return_value=b"")
    process.stderr.read = AsyncMock(return_value=b"")

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )

    for returncode in (0, 1, 104, 127, 2):
        process.wait = AsyncMock(return_value=returncode)
        result = await service._execute_ssh_command(
            ssh_connection=connection,
            command="borg create /repo::archive /data",
            job_id=99,
            db=db,
        )
        assert result["success"] is (returncode == 0), returncode
        assert "warning" not in result
        if returncode == 0:
            assert result["error"] is None
        else:
            assert (
                result["error"] == f"Remote backup failed with exit code {returncode}"
            )


@pytest.mark.asyncio
async def test_execute_remote_backup_treats_shell_127_as_failure(test_db, monkeypatch):
    """Exit 127 is the remote shell's 'command not found' - inside borg's
    modern warning range, but no archive was written. Must stay a failure."""
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(*args, **kwargs):
        return {
            "success": False,
            "returncode": 127,
            "stdout": "",
            "stderr": "bash: line 1: /usr/local/bin/borg-wrapper: command not found",
            "error": "Remote backup failed with exit code 127",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    send_failure = AsyncMock()
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_failure",
        send_failure,
    )

    result = await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert result["success"] is False
    assert job.status == "failed"
    assert job.archive_name is None
    assert job.error_message == "Remote backup failed with exit code 127"
    send_failure.assert_awaited_once()


def test_parse_created_archive_name():
    stdout = json.dumps(
        {
            "archive": {"name": "host-2026-08-20T11:18:00", "id": "ceb0dfe2"},
            "repository": {"location": "ssh://backup@host/repo"},
        },
        indent=4,
    )
    assert _parse_created_archive_name(stdout) == "host-2026-08-20T11:18:00"
    assert _parse_created_archive_name("") is None
    assert _parse_created_archive_name(None) is None
    assert _parse_created_archive_name("not json") is None
    assert _parse_created_archive_name(json.dumps({"archive": {}})) is None
    assert _parse_created_archive_name(json.dumps(["archive"])) is None
    assert _parse_created_archive_name("[" * 100_000) is None


def test_final_counters_a_column_cannot_take_are_left_out():
    """The backup's final record does not depend on the counters: one that
    is negative or too large for its column keeps the backup's value."""
    job = MagicMock(original_size=1, compressed_size=2, deduplicated_size=3, nfiles=4)
    stats = {
        "original_size": 2**63,
        "compressed_size": -1,
        "deduplicated_size": 2**63 - 1,
        "nfiles": 2**31,
    }

    _apply_created_archive_stats(job, json.dumps({"archive": {"stats": stats}}))

    assert (job.original_size, job.compressed_size) == (1, 2)
    assert (job.deduplicated_size, job.nfiles) == (2**63 - 1, 4)


def test_redact_command_masks_every_shape_shlex_quote_produces():
    for passphrase in ["simple", "s3cret pass", "it's", "a'b'c", 'x"y', "ends with '"]:
        command = (
            f"BORG_RELOCATED_REPO_ACCESS_IS_OK=yes "
            f"BORG_PASSPHRASE={shlex.quote(passphrase)} "
            f"BORG_REMOTE_PATH=/usr/bin/borg /usr/bin/borg create repo::a /data"
        )
        assert _redact_command(command) == (
            "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes BORG_PASSPHRASE=*** "
            "BORG_REMOTE_PATH=/usr/bin/borg /usr/bin/borg create repo::a /data"
        ), passphrase

    untouched = (
        "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes /usr/bin/borg create repo::a /data"
    )
    assert _redact_command(untouched) == untouched


def test_redact_command_is_idempotent():
    """Output is redacted at capture and again at transcript assembly; the
    second pass must leave already-masked text untouched (it used to eat the
    character after the mask, e.g. the colon of a shell error)."""
    once = _redact_command("bash: BORG_PASSPHRASE='s3cret pass': command not found")

    assert once == "bash: BORG_PASSPHRASE=***: command not found"
    assert _redact_command(once) == once


def test_collapse_carriage_returns_keeps_the_final_state():
    assert (
        _collapse_carriage_returns("Initializing\r 12% done\r 80%\rWARNING: changed\n")
        == "WARNING: changed"
    )
    assert _collapse_carriage_returns("plain line\n") == "plain line"
    assert _collapse_carriage_returns("\r\r\n") == ""


@pytest.mark.asyncio
async def test_execute_ssh_command_collapses_progress_and_names_the_failure_cause(
    monkeypatch,
):
    service = RemoteBackupService()
    connection = SSHConnection(
        id=7, host="truenas.example", username="backup", port=2222, ssh_key_id=42
    )
    ssh_key = MagicMock(spec=SSHKey)
    job = MagicMock()
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHKey:
            query.filter.return_value.first.return_value = ssh_key
        elif model == Operation:
            query.filter.return_value.first.return_value = job
        return query

    db.query.side_effect = query_side_effect

    process = AsyncMock()
    process.pid = 1234
    process.stdout.read = AsyncMock(return_value=b"")
    process.stderr.read = AsyncMock(
        side_effect=[
            b"Initializing cache\r 12% done\r 80% done\rWARNING: file changed\n",
            b"Cannot acquire a passphrase: BORG_PASSPHRASE is not set.\n",
            b"",
        ]
    )
    process.wait = AsyncMock(return_value=2)

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )

    result = await service._execute_ssh_command(
        ssh_connection=connection,
        command="borg create /repo::archive /data",
        job_id=99,
        db=db,
    )

    assert result["success"] is False
    assert result["stderr"] == (
        "WARNING: file changed\nCannot acquire a passphrase: BORG_PASSPHRASE is not set."
    )
    assert result["error"] == (
        "Remote backup failed with exit code 2: "
        "Cannot acquire a passphrase: BORG_PASSPHRASE is not set."
    )


@pytest.mark.asyncio
async def test_execute_ssh_command_redacts_the_failure_cause_before_truncating(
    monkeypatch,
):
    """A shell echoing a long quoted BORG_PASSPHRASE= assignment must not leak
    part of it through the 300-character cut - redaction runs first."""
    service = RemoteBackupService()
    connection = SSHConnection(
        id=7, host="truenas.example", username="backup", port=2222, ssh_key_id=42
    )
    ssh_key = MagicMock(spec=SSHKey)
    job = MagicMock()
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHKey:
            query.filter.return_value.first.return_value = ssh_key
        elif model == Operation:
            query.filter.return_value.first.return_value = job
        return query

    db.query.side_effect = query_side_effect
    passphrase = "p" * 400
    echoed = (
        f"bash: BORG_PASSPHRASE={shlex.quote(passphrase + ' x')}: command not found\n"
    )

    process = AsyncMock()
    process.pid = 1234
    process.stdout.read = AsyncMock(return_value=b"")
    process.stderr.read = AsyncMock(side_effect=[echoed.encode(), b""])
    process.wait = AsyncMock(return_value=127)

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )

    result = await service._execute_ssh_command(
        ssh_connection=connection,
        command="borg create /repo::archive /data",
        job_id=99,
        db=db,
    )

    assert result["error"] == (
        "Remote backup failed with exit code 127: "
        "bash: BORG_PASSPHRASE=***: command not found"
    )
    assert "ppp" not in result["error"]
    # Redaction happens at capture, so the retained stderr (the transcript
    # source) never holds the raw passphrase either.
    assert result["stderr"] == "bash: BORG_PASSPHRASE=***: command not found"
    assert "ppp" not in result["stderr"]


@pytest.mark.asyncio
async def test_failed_remote_backup_stores_redacted_transcript_in_log_file(
    test_db, monkeypatch, tmp_path
):
    """Default policy (failed_and_warnings): a failed job gets a per-job log
    file with the command (passphrase masked), borg's stderr and stdout -
    what the local path has always produced."""
    connection, repository, job = _remote_entities(test_db)
    repository.encryption = "repokey"
    repository.passphrase = "s3cret pass"
    test_db.commit()
    service = RemoteBackupService()
    service.log_dir = tmp_path
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id

    async def fake_execute_ssh_command(ssh_connection, command, job_id, db):
        assert "BORG_PASSPHRASE='s3cret pass'" in command
        # The executor redacts both streams at capture, so its result never
        # carries the raw value - the stub models that contract, and the
        # transcript's second redaction pass must leave the mask untouched.
        return {
            "success": False,
            "returncode": 2,
            "stdout": "",
            "stderr": (
                "bash: BORG_PASSPHRASE=***: command not found\n"
                "Cannot acquire a passphrase: BORG_PASSPHRASE is not set."
            ),
            "error": (
                "Remote backup failed with exit code 2: "
                "bash: BORG_PASSPHRASE=***: command not found"
            ),
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_failure",
        AsyncMock(),
    )

    await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert job.status == "failed"
    assert job.log_file_path and job.log_file_path.startswith(str(tmp_path))
    content = open(job.log_file_path).read()
    # `logs` reads through the file the row names (spec 6.1).
    assert job.logs == content
    assert content.startswith("$ BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes ")
    assert "BORG_PASSPHRASE=***" in content
    # neither the command line nor a shell echoing it may leak the value
    assert "s3cret pass" not in content
    assert "s3cret pass" not in job.error_message
    assert job.error_message.endswith("bash: BORG_PASSPHRASE=***: command not found")
    assert "/usr/local/bin/borg-wrapper create" in content
    assert "/var/lib/docker/volumes/app" in content
    assert "Cannot acquire a passphrase: BORG_PASSPHRASE is not set." in content


@pytest.mark.asyncio
async def test_successful_remote_backup_keeps_transcript_in_job_row_per_policy(
    test_db, monkeypatch, tmp_path
):
    """Default policy keeps no per-job file in the service's log directory for
    a clean success; the transcript still lands in the operation's own log
    file, which is where the Activity view reads it (spec 6.1)."""
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    service.log_dir = log_dir
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id
    stats = json.dumps({"archive": {"name": "host-2026-08-20T11:18:00"}})

    async def fake_execute_ssh_command(*args, **kwargs):
        return {"success": True, "returncode": 0, "stdout": stats, "stderr": ""}

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_success",
        AsyncMock(),
    )

    await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection_id,
        repository_id=repository_id,
        source_paths=["/var/lib/docker/volumes/app"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert job.status == "completed"
    assert list(log_dir.iterdir()) == []
    assert job.log_file_path.endswith(f"operation_{job_id}.log")
    assert job.logs.startswith("$ BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes ")
    assert stats in job.logs


@pytest.mark.asyncio
async def test_execute_ssh_command_never_returns_or_logs_the_passphrase(monkeypatch):
    """A remote shell error can echo the whole command line — including the
    BORG_PASSPHRASE assignment — on either stream. Both streams are redacted
    at capture, so neither the returned output nor anything handed to the
    logger ever carries the secret."""
    secret = "hunter2-super-secret"
    echoed = f"sh: 1: BORG_PASSPHRASE={shlex.quote(secret)} borg: not found"

    service = RemoteBackupService()
    connection = SSHConnection(
        id=7, host="truenas.example", username="backup", port=2222, ssh_key_id=42
    )
    ssh_key = MagicMock(spec=SSHKey)
    job = MagicMock()
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHKey:
            query.filter.return_value.first.return_value = ssh_key
        elif model == Operation:
            query.filter.return_value.first.return_value = job
        return query

    db.query.side_effect = query_side_effect

    process = AsyncMock()
    process.pid = 1234
    process.stdout.read = AsyncMock(side_effect=[echoed.encode(), b""])
    process.stderr.read = AsyncMock(side_effect=[echoed.encode(), b""])
    process.wait = AsyncMock(return_value=127)

    log_records: list[tuple] = []

    class RecordingLogger:
        def __getattr__(self, level):
            def record(*args, **kwargs):
                log_records.append((level, args, kwargs))

            return record

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )
    monkeypatch.setattr("app.services.remote_backup_service.logger", RecordingLogger())

    result = await service._execute_ssh_command(
        ssh_connection=connection,
        command=f"BORG_PASSPHRASE={shlex.quote(secret)} borg create /repo::a /data",
        job_id=99,
        db=db,
    )

    for field in ("stdout", "stderr", "error"):
        assert secret not in (result[field] or ""), field
    # The mask proves redaction ran (rather than the lines being dropped).
    assert "BORG_PASSPHRASE=***" in result["stdout"]
    assert "BORG_PASSPHRASE=***" in result["stderr"]
    assert secret not in repr(log_records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "custom_flags",
    [
        "--stats; id",
        "--stats && id",
        "--stats\nid",
        "--rsh='sh -c id'",
        "$(id)",
        "--stats id",
    ],
)
async def test_build_remote_command_rejects_disallowed_custom_flags(
    test_db, monkeypatch, custom_flags
):
    connection, repository, _job = _remote_entities(test_db)
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    with pytest.raises(ValueError):
        await RemoteBackupService()._build_remote_command(
            repository=repository,
            source_ssh_connection=connection,
            archive_name="test",
            source_paths=["/srv/data"],
            exclude_patterns=[],
            custom_flags=custom_flags,
            borg_binary_path=connection.borg_binary_path,
            use_sudo=True,
        )


@pytest.mark.asyncio
async def test_build_remote_command_quotes_allowed_custom_flags(test_db, monkeypatch):
    connection, repository, _job = _remote_entities(test_db)
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    command = await RemoteBackupService()._build_remote_command(
        repository=repository,
        source_ssh_connection=connection,
        archive_name="test",
        source_paths=["/srv/data"],
        exclude_patterns=[],
        custom_flags="--one-file-system --comment='nightly $(id)'",
        borg_binary_path=connection.borg_binary_path,
    )

    assert "--one-file-system '--comment=nightly $(id)'" in command
    assert shlex.split(command).count("--comment=nightly $(id)") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pre_exit,continue_on_failure,skip_on_failure,borg_exit,post_exit,want_status,want_lines",
    [
        (0, False, False, 0, 0, "completed", ["pre", "borg", "success"]),
        (0, False, False, 1, 0, "completed_with_warnings", ["pre", "borg", "warning"]),
        (0, False, False, 2, 0, "failed", ["pre", "borg", "failure"]),
        (2, False, False, 0, 0, "failed", ["pre", "failure"]),
        (2, True, False, 0, 0, "completed", ["pre", "borg", "success"]),
        (2, False, True, 0, 0, "skipped", ["pre", "skipped"]),
        (0, False, False, 0, 2, "failed", ["pre", "borg", "success"]),
    ],
)
async def test_remote_backup_hooks_surround_borg_and_control_outcome(
    test_db,
    monkeypatch,
    tmp_path,
    pre_exit,
    continue_on_failure,
    skip_on_failure,
    borg_exit,
    post_exit,
    want_status,
    want_lines,
):
    """Omitting hooks, running Borg early, or ignoring hook policies breaks this."""
    connection, repository, job = _remote_entities(test_db)
    job_id, connection_id, repository_id = job.id, connection.id, repository.id
    marker = tmp_path / "hook-order"
    quoted = shlex.quote(str(marker))
    repository.pre_backup_script = f"echo pre >> {quoted}; exit {pre_exit}"
    repository.post_backup_script = (
        f'echo "$BORG_UI_BACKUP_STATUS" >> {quoted}; exit {post_exit}'
    )
    repository.continue_on_hook_failure = continue_on_failure
    repository.skip_on_hook_failure = skip_on_failure
    test_db.commit()
    service = RemoteBackupService()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    async def borg(**kwargs):
        with marker.open("a") as output:
            output.write("borg\n")
        return {
            "success": borg_exit == 0,
            "returncode": borg_exit,
            "stdout": json.dumps({"archive": {"name": "test-archive"}})
            if borg_exit < 2
            else "",
            "stderr": "borg output",
            "error": "borg failed" if borg_exit else None,
        }

    notifications = []

    async def notify(**kwargs):
        notifications.append((kwargs["job"].status, marker.read_text().splitlines()))

    monkeypatch.setattr(service, "_execute_ssh_command", borg)
    monkeypatch.setattr(service, "_send_completion_notification", notify)
    await service.execute_remote_backup(job_id, connection_id, repository_id, ["/data"])
    saved = resolve_backup_job(test_db, job_id)
    assert saved.status == want_status
    assert marker.read_text().splitlines() == want_lines
    assert notifications == (
        [] if want_status == "skipped" else [(want_status, want_lines)]
    )
    assert saved.completed_at is not None
    if borg_exit < 2 and "borg" in want_lines:
        assert saved.archive_name == "test-archive"
    log_text = (
        Path(saved.log_file_path).read_text() if saved.log_file_path else saved.logs
    )
    assert "INLINE PRE-BACKUP SCRIPT" in log_text
    assert "INLINE POST-BACKUP SCRIPT" in log_text


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_hooks", [False, True])
async def test_remote_backup_respects_explicit_skip_hooks(
    test_db, monkeypatch, tmp_path, skip_hooks
):
    from app.services.backup_service import backup_service

    connection, repository, job = _remote_entities(test_db)
    job_id, repository_path = job.id, repository.path
    marker = tmp_path / "hooks"
    repository.pre_backup_script = f"echo pre >> {shlex.quote(str(marker))}"
    repository.post_backup_script = f"echo post >> {shlex.quote(str(marker))}"
    test_db.commit()
    service = RemoteBackupService()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr("app.services.backup_service.SessionLocal", lambda: test_db)
    monkeypatch.setattr(
        "app.services.remote_backup_service.remote_backup_service", service
    )
    monkeypatch.setattr(service, "_send_completion_notification", AsyncMock())
    monkeypatch.setattr(
        service,
        "_execute_ssh_command",
        AsyncMock(
            return_value={
                "success": True,
                "returncode": 0,
                "stdout": json.dumps({"archive": {"name": "archive"}}),
                "stderr": "",
            }
        ),
    )
    await backup_service.execute_backup(job_id, repository_path, skip_hooks=skip_hooks)
    assert resolve_backup_job(test_db, job_id).status == "completed"
    assert (marker.read_text().splitlines() if marker.exists() else []) == (
        [] if skip_hooks else ["pre", "post"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "continue_on_error,skip_on_failure,want_status,want_lines",
    [
        (True, False, "completed", ["pre", "borg", "success"]),
        (False, False, "failed", ["pre", "failure"]),
        (False, True, "skipped", ["pre", "skipped"]),
    ],
)
async def test_remote_library_hooks_honor_assignment_policy(
    test_db,
    monkeypatch,
    tmp_path,
    continue_on_error,
    skip_on_failure,
    want_status,
    want_lines,
):
    from app.config import settings
    from app.database.models import Script, RepositoryScript, ScriptExecution

    connection, repository, job = _remote_entities(test_db)
    job_id, connection_id, repository_id = job.id, connection.id, repository.id
    marker = tmp_path / "library-hooks"
    quoted = shlex.quote(str(marker))
    for name, hook_type, content in [
        ("pre", "pre-backup", f"echo pre >> {quoted}; exit 2"),
        ("post", "post-backup", f'echo "$BORG_UI_BACKUP_STATUS" >> {quoted}'),
    ]:
        script = Script(name=name, file_path=f"remote-{name}.sh", category="custom")
        test_db.add(script)
        test_db.flush()
        script_path = Path(settings.data_dir) / "scripts" / script.file_path
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(content)
        test_db.add(
            RepositoryScript(
                repository_id=repository_id,
                script_id=script.id,
                hook_type=hook_type,
                enabled=True,
                continue_on_error=continue_on_error,
                skip_on_failure=skip_on_failure if name == "pre" else False,
                custom_run_on="always",
            )
        )
    test_db.commit()
    service = RemoteBackupService()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_send_completion_notification", AsyncMock())

    async def borg(**kwargs):
        with marker.open("a") as output:
            output.write("borg\n")
        return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(service, "_execute_ssh_command", borg)
    await service.execute_remote_backup(job_id, connection_id, repository_id, ["/data"])
    assert resolve_backup_job(test_db, job_id).status == want_status
    assert marker.read_text().splitlines() == want_lines
    assert (
        test_db.query(ScriptExecution)
        .filter(ScriptExecution.operation_id == job_id)
        .count()
        == 2
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("continue_on_hook_failure", [False, True])
async def test_remote_skip_after_a_hard_failure_fails_the_backup(
    test_db, monkeypatch, tmp_path, continue_on_hook_failure
):
    # #1645: the earlier failure is not hidden by the later skip, and the
    # backup still does not run
    from app.config import settings
    from app.database.models import Script, RepositoryScript

    connection, repository, job = _remote_entities(test_db)
    job_id, connection_id, repository_id = job.id, connection.id, repository.id
    repository.continue_on_hook_failure = continue_on_hook_failure
    marker = tmp_path / "library-hooks"
    quoted = shlex.quote(str(marker))
    for order, (name, hook_type, content, policy) in enumerate(
        [
            ("hard", "pre-backup", f"echo hard >> {quoted}; exit 2", {}),
            (
                "skip",
                "pre-backup",
                f"echo skip >> {quoted}; exit 2",
                {"skip_on_failure": True},
            ),
            ("post", "post-backup", f'echo "$BORG_UI_BACKUP_STATUS" >> {quoted}', {}),
        ],
        start=1,
    ):
        script = Script(name=name, file_path=f"remote-{name}.sh", category="custom")
        test_db.add(script)
        test_db.flush()
        script_path = Path(settings.data_dir) / "scripts" / script.file_path
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(content)
        test_db.add(
            RepositoryScript(
                repository_id=repository_id,
                script_id=script.id,
                hook_type=hook_type,
                execution_order=order,
                enabled=True,
                continue_on_error=False,
                custom_run_on="always",
                **policy,
            )
        )
    test_db.commit()
    service = RemoteBackupService()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    notify = AsyncMock()
    monkeypatch.setattr(service, "_send_completion_notification", notify)

    async def borg(**kwargs):
        with marker.open("a") as output:
            output.write("borg\n")
        return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(service, "_execute_ssh_command", borg)
    await service.execute_remote_backup(job_id, connection_id, repository_id, ["/data"])
    job = resolve_backup_job(test_db, job_id)
    assert job.status == "failed"
    assert "preBackupHooksFailed" in job.error_message
    assert marker.read_text().splitlines() == ["hard", "skip", "skipped"]
    notify.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["build", "ssh", "cancel"])
async def test_remote_failure_after_pre_hooks_runs_cleanup_once(
    test_db, monkeypatch, tmp_path, failure_point
):
    import asyncio

    connection, repository, job = _remote_entities(test_db)
    job_id, connection_id, repository_id = job.id, connection.id, repository.id
    marker = tmp_path / "cleanup"
    quoted = shlex.quote(str(marker))
    repository.pre_backup_script = f"echo pre >> {quoted}"
    repository.post_backup_script = f'echo "$BORG_UI_BACKUP_STATUS" >> {quoted}'
    test_db.commit()
    service = RemoteBackupService()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    error = (
        asyncio.CancelledError()
        if failure_point == "cancel"
        else RuntimeError("remote broke")
    )
    monkeypatch.setattr(
        service,
        "_build_remote_command" if failure_point == "build" else "_execute_ssh_command",
        AsyncMock(side_effect=error),
    )
    with pytest.raises(type(error)):
        await service.execute_remote_backup(
            job_id, connection_id, repository_id, ["/data"]
        )
    assert marker.read_text().splitlines() == ["pre", "failure"]
    assert resolve_backup_job(test_db, job_id).status == "failed"


@pytest.mark.asyncio
async def test_build_remote_command_stages_restore_canary_on_the_remote_host(
    test_db, monkeypatch
):
    connection, repository, _job = _remote_entities(test_db)
    repository.restore_check_canary_enabled = True
    test_db.commit()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    canary_staging = remote_restore_canary_staging(repository)

    command = await RemoteBackupService()._build_remote_command(
        repository=repository,
        source_ssh_connection=connection,
        archive_name="{hostname}-{now}",
        source_paths=["/srv/data"],
        exclude_patterns=[],
        borg_binary_path=connection.borg_binary_path,
        use_sudo=False,
        canary_staging=canary_staging,
    )

    archive_root = f".borg-ui/restore-canaries/repository-{repository.id}"
    canary_dir = f"{archive_root}/.borgui-canary"
    assert command.startswith(f'mkdir -p "$HOME/{archive_root}/.borgui-canary"')
    assert " | base64 -d > " in command
    assert f'cd "$HOME" && ' in command
    # The canary is handed to borg relative to $HOME, so it archives under the
    # hidden namespace the restore check extracts.
    sources = command.split(" -- ", 1)[1]
    assert archive_root in sources
    assert ".borgui-canary" in sources
    assert "/srv/data" in sources


@pytest.mark.asyncio
async def test_build_remote_command_stages_canary_before_sudo(test_db, monkeypatch):
    connection, repository, _job = _remote_entities(test_db)
    repository.restore_check_canary_enabled = True
    test_db.commit()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    canary_staging = remote_restore_canary_staging(repository)

    command = await RemoteBackupService()._build_remote_command(
        repository=repository,
        source_ssh_connection=connection,
        archive_name="{hostname}-{now}",
        source_paths=["/srv/data"],
        exclude_patterns=[],
        borg_binary_path="borg",
        use_sudo=True,
        canary_staging=canary_staging,
    )

    # Staging and the cd run as the SSH user, ahead of the sudo chain.
    assert command.index("base64 -d") < command.index("sudo -n -H")
    assert command.index("&& cd ") < command.index("sudo -n -H")
    assert "sudo -n -H" in command


@pytest.mark.asyncio
async def test_build_remote_command_without_canary_has_no_staging(test_db, monkeypatch):
    connection, repository, _job = _remote_entities(test_db)
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )

    command = await RemoteBackupService()._build_remote_command(
        repository=repository,
        source_ssh_connection=connection,
        archive_name="{hostname}-{now}",
        source_paths=["/srv/data"],
        exclude_patterns=[],
        borg_binary_path=connection.borg_binary_path,
        use_sudo=False,
        canary_staging=None,
    )

    assert "base64" not in command
    assert "&& cd " not in command
    assert ".borg-ui/restore-canaries" not in command


@pytest.mark.asyncio
async def test_execute_remote_backup_includes_canary_when_canary_mode_enabled(
    test_db, monkeypatch
):
    connection, repository, job = _remote_entities(test_db)
    repository.restore_check_canary_enabled = True
    test_db.commit()
    service = RemoteBackupService()
    commands = []

    async def fake_execute_ssh_command(ssh_connection, command, job_id, db):
        commands.append(command)
        return {
            "success": True,
            "returncode": 0,
            "stdout": json.dumps(
                {"archive": {"name": "docker-host.example-2026-10-28T09:00:00"}}
            ),
            "stderr": "",
        }

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_success",
        AsyncMock(),
    )

    result = await service.execute_remote_backup(
        job_id=job.id,
        source_ssh_connection_id=connection.id,
        repository_id=repository.id,
        source_paths=["/var/lib/docker/volumes/app"],
        exclude_patterns=[],
        compression="lz4",
    )

    assert result["success"] is True
    assert commands
    full_canary_path = (
        f".borg-ui/restore-canaries/repository-{repository.id}/.borgui-canary"
    )
    assert f'cd "$HOME" && ' in commands[0]
    assert " | base64 -d > " in commands[0]
    # Assert the full canary path including the repository-specific directory
    assert full_canary_path in commands[0].split(" -- ", 1)[1]
    # Verify the archive_root segment precedes .borgui-canary
    assert (
        f".borg-ui/restore-canaries/repository-{repository.id}/.borgui-canary"
        in commands[0].split(" -- ", 1)[1]
    )


class _Chunks:
    """A stream that hands out the chunks it was given, then ends."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = list(chunks)

    async def read(self, size: int = -1) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


async def _read_lines(*chunks: bytes, overwritten: bool = False) -> list[bytes]:
    return [line async for line in _lines(_Chunks(*chunks), overwritten=overwritten)]


@pytest.mark.asyncio
async def test_lines_are_put_together_across_chunks():
    assert await _read_lines(b"first\nsec", b"ond\n", b"\nlast") == [
        b"first",
        b"second",
        b"",
        b"last",
    ]
    # a character and a line end may be cut by a chunk's end
    assert await _read_lines("ä".encode()[:1], "ä".encode()[1:] + b"\r", b"\n") == [
        "ä".encode() + b"\r"
    ]
    assert await _read_lines() == []


@pytest.mark.asyncio
async def test_lines_keep_only_the_final_state_of_an_overwritten_line():
    """Progress that ends in carriage returns does not pile up while its
    line has not ended; what the line shows at its end is what
    `_collapse_carriage_returns` keeps of it."""
    progress = [f"{n} files".ljust(80).encode() + b"\r" for n in range(1000)]

    lines = await _read_lines(
        *progress, b" " * 80 + b"\r", b"WARNING: changed\n", overwritten=True
    )

    assert len(lines) == 1
    assert len(lines[0]) < 200
    assert _collapse_carriage_returns(lines[0].decode()) == "WARNING: changed"

    lines = await _read_lines(*progress, b" " * 80 + b"\r\n", overwritten=True)
    assert _collapse_carriage_returns(lines[0].decode()) == "999 files"

    # a stream that is not collapsed is passed on as it came
    assert await _read_lines(b"one\rtwo\r", b"three\n") == [b"one\rtwo\rthree"]


@pytest.mark.asyncio
async def test_lines_hold_a_passphrase_assignment_whole():
    """A passphrase may hold a carriage return. An unfinished line with an
    assignment is not shortened, so that the redaction finds all of it."""
    chunks = (b"shown\rBORG_PASSPHRASE='one\rsecond\r", b"third' borg: failed\n")

    lines = await _read_lines(*chunks, overwritten=True)

    assert lines == [b"".join(chunks)[:-1]]
    assert _redact_command(lines[0].decode()) == (
        "shown\rBORG_PASSPHRASE=*** borg: failed"
    )


@pytest.mark.asyncio
async def test_a_line_over_the_limit_is_left_out_as_a_whole():
    """No part of it is passed on: a part could hold a part of a passphrase
    assignment, which nothing would redact. The lines around it are kept."""
    chunk = b"x" * (64 * 1024)
    too_long = [chunk] * (_MAX_LINE_SIZE // len(chunk) + 2)

    lines = await _read_lines(
        b"before\n", *too_long, b"BORG_PASSPHRASE='sec", b"ret'\nafter\n"
    )
    assert lines == [b"before", _LINE_LEFT_OUT, b"after"]

    assert await _read_lines(b"before\n", *too_long) == [b"before", _LINE_LEFT_OUT]
    # the line's end comes with the chunk that takes it over the limit
    assert await _read_lines(*too_long[:-2], chunk + b"\nafter\n") == [
        _LINE_LEFT_OUT,
        b"after",
    ]


def _ssh_process(monkeypatch, *, stdout=(), stderr=(), returncode=0):
    """`_execute_ssh_command` against a process that prints these chunks."""
    job = MagicMock()
    db = MagicMock()

    def query_side_effect(model):
        query = MagicMock()
        if model == SSHKey:
            query.filter.return_value.first.return_value = MagicMock(spec=SSHKey)
        elif model == Operation:
            query.filter.return_value.first.return_value = job
        return query

    db.query.side_effect = query_side_effect
    process = AsyncMock()
    process.pid = 1234
    process.stdout.read = AsyncMock(side_effect=[*stdout, b""])
    process.stderr.read = AsyncMock(side_effect=[*stderr, b""])
    process.wait = AsyncMock(return_value=returncode)
    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )
    connection = SSHConnection(
        id=7, host="source.example", username="backup", port=22, ssh_key_id=42
    )
    return RemoteBackupService()._execute_ssh_command(
        ssh_connection=connection,
        command="borg create --json --log-json /repo::archive /data",
        job_id=99,
        db=db,
    )


def _log_json(**record) -> bytes:
    return json.dumps(record).encode() + b"\n"


@pytest.mark.asyncio
async def test_execute_ssh_command_keeps_log_messages_as_text(monkeypatch):
    """With --log-json stderr is one object per line. What Borg logged is
    kept as the text it would have printed, so are the files `--list` reports,
    and the last line names the failure; progress is not kept, a record of
    any other kind stays as it came, and so does a line that cannot be read
    as JSON."""
    result = await _ssh_process(
        monkeypatch,
        stderr=[
            _log_json(type="archive_progress", nfiles=3, original_size=30),
            _log_json(
                type="progress_message", message="Saving files cache", operation=2
            ),
            _log_json(
                type="log_message",
                levelname="WARNING",
                name="borg.archiver",
                message="/data/file: file changed while we backed it up",
            ),
            b"Warning: Permanently added 'source.example' to known hosts.\n",
            _log_json(type="file_status", status="M", path="data/changed file"),
            _log_json(type="archive_progress", finished=True),
            _log_json(type="progress_percent", current=1, total=2, finished=False),
            _log_json(type="error", message="snapshot failed"),
            b'{"type": "error", "nested": ' + b"[" * 100_000 + b"\n",
            _log_json(
                type="log_message",
                levelname="ERROR",
                name="borg.archiver",
                msgid="Archive.AlreadyExists",
                message="Archive a already exists",
            ),
        ],
        returncode=2,
    )

    assert result["stderr"].split("\n") == [
        "/data/file: file changed while we backed it up",
        "Warning: Permanently added 'source.example' to known hosts.",
        "M data/changed file",
        '{"type": "error", "message": "snapshot failed"}',
        '{"type": "error", "nested": ' + "[" * 100_000,
        "Archive a already exists",
    ]
    assert result["error"] == (
        "Remote backup failed with exit code 2: Archive a already exists"
    )


@pytest.mark.asyncio
async def test_execute_ssh_command_keeps_text_that_can_be_written(monkeypatch):
    """Borg names a path that is not UTF-8 with escapes JSON reads as
    characters no file takes, and JSON can name a NUL, which no text column
    takes. The stored output can be written all the same."""
    result = await _ssh_process(
        monkeypatch,
        stderr=[
            b'{"type": "file_status", "status": "A", "path": "data/caf\\udce9"}\n',
            b'{"type": "log_message", "message": "data/caf\\udce9: changed"}\n',
            b'{"type": "log_message", "message": "data/a\\u0000b: changed"}\n',
        ],
    )

    assert result["stderr"].split("\n") == [
        "A data/caf?",
        "data/caf?: changed",
        "data/a?b: changed",
    ]
    result["stderr"].encode("utf-8")


@pytest.mark.asyncio
async def test_execute_ssh_command_redacts_a_passphrase_inside_a_log_message(
    monkeypatch,
):
    """A quoted passphrase is escaped inside the JSON line; it is redacted
    in the message, where it reads as the shell wrote it."""
    assignment = "BORG_PASSPHRASE=" + shlex.quote("pass \"word's")
    result = await _ssh_process(
        monkeypatch,
        stderr=[
            _log_json(
                type="log_message",
                levelname="ERROR",
                message=f"sh: {assignment} borg: command not found",
            )
        ],
        returncode=127,
    )

    assert result["stderr"] == "sh: BORG_PASSPHRASE=*** borg: command not found"
    assert "word" not in json.dumps(result)


@pytest.mark.parametrize("chunks", [1, 2])
@pytest.mark.asyncio
async def test_execute_ssh_command_redacts_a_line_before_collapsing_it(
    monkeypatch, chunks
):
    """A quoted passphrase can hold a carriage return. The line is redacted
    as it came and collapsed after that, also when it comes in two reads."""
    assignment = "BORG_PASSPHRASE=" + shlex.quote("pass\rword")
    line = f"progress\rsh: {assignment} borg: command not found\n".encode()
    cut = line.index(b"word") - 1 if chunks == 2 else len(line)
    result = await _ssh_process(
        monkeypatch,
        stderr=[part for part in (line[:cut], line[cut:]) if part],
        returncode=127,
    )

    assert result["stderr"] == "sh: BORG_PASSPHRASE=*** borg: command not found"
    assert "word" not in json.dumps(result)


@pytest.mark.parametrize("indent", [4, None])
@pytest.mark.asyncio
async def test_execute_remote_backup_records_the_final_counters_of_the_archive(
    test_db, monkeypatch, tmp_path, indent
):
    """The result document Borg prints with --json carries what the archive
    holds in the end; the job and its notification get it."""
    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    service.log_dir = tmp_path
    job_id = job.id
    document = json.dumps(
        {
            "archive": {
                "name": "host-2026-08-20T11:18:00",
                "stats": {
                    "original_size": 4000,
                    "compressed_size": 3000,
                    "deduplicated_size": 2000,
                    "nfiles": 12,
                },
            }
        },
        indent=indent,
    )

    async def fake_execute_ssh_command(*args, **kwargs):
        return {"success": True, "returncode": 0, "stdout": document, "stderr": ""}

    notified = AsyncMock()
    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        "app.services.remote_backup_service.notification_service.send_backup_success",
        notified,
    )

    await service.execute_remote_backup(
        job_id=job_id,
        source_ssh_connection_id=connection.id,
        repository_id=repository.id,
        source_paths=["/data"],
    )

    job = resolve_backup_job(test_db, job_id)
    assert job.status == "completed"
    assert (job.original_size, job.compressed_size) == (4000, 3000)
    assert (job.deduplicated_size, job.nfiles) == (2000, 12)
    assert notified.await_args.kwargs["stats"] == {
        "original_size": 4000,
        "compressed_size": 3000,
        "deduplicated_size": 2000,
    }
    assert notified.await_args.kwargs["nfiles"] == 12


@pytest.mark.asyncio
async def test_execute_remote_backup_records_failure_after_a_database_error(
    test_db, monkeypatch
):
    """A database error leaves the session in a failed transaction. The
    post-backup hooks still run and the failure is still written: without a
    rollback first, the hooks failed on the session, that write failed too,
    and the job kept its last state."""
    from app.services.backup_service import backup_service

    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    connection_id = connection.id
    repository_id = repository.id
    job_id = job.id
    post_hooks = []

    async def fake_execute_ssh_command(ssh_connection, command, job_id, db):
        db.add(SSHConnection(id=connection_id, host="clash", username="x"))
        db.flush()

    async def fake_post_hooks(db, repository, job_id, logs, backup_result):
        # The hooks read and record their scripts on the job's session.
        stored = db.query(Repository).filter(Repository.id == repository.id).one()
        post_hooks.append((stored.id, backup_result))
        return ""

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        backup_service,
        "_execute_hooks",
        AsyncMock(
            return_value={"success": True, "scripts_executed": 1, "execution_logs": []}
        ),
    )
    monkeypatch.setattr(
        backup_service, "_run_post_hooks_after_early_exit", fake_post_hooks
    )

    with pytest.raises(IntegrityError) as raised:
        await service.execute_remote_backup(
            job_id=job_id,
            source_ssh_connection_id=connection_id,
            repository_id=repository_id,
            source_paths=["/var/lib/docker/volumes/app"],
        )

    job = resolve_backup_job(test_db, job_id)
    assert job.status == "failed"
    assert job.completed_at is not None
    assert job.error_message == str(raised.value)
    assert post_hooks == [(repository_id, "failure")]


@pytest.mark.asyncio
async def test_execute_ssh_command_leaves_a_usable_session_after_a_database_error(
    test_db, monkeypatch
):
    """A database error inside the command is returned as a failed result;
    the caller goes on with the session (post-backup hooks, the job's
    state), so it is rolled back rather than left in a failed transaction."""
    connection, _repository, _job = _remote_entities(test_db)
    key = SSHKey(name="key", public_key="ssh-ed25519 AAAA", private_key="x")
    test_db.add(key)
    test_db.flush()
    connection.ssh_key_id = key.id
    test_db.commit()
    connection_id = connection.id
    service = RemoteBackupService()

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        test_db.add(SSHConnection(id=connection_id, host="clash", username="x"))
        test_db.flush()

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.host_key_ssh_opts", lambda *args: []
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )

    result = await service._execute_ssh_command(
        ssh_connection=connection, command="borg create", job_id=99, db=test_db
    )

    assert result["success"] is False
    assert test_db.query(SSHConnection).count() == 1


@pytest.mark.asyncio
async def test_execute_ssh_command_ends_borg_when_it_fails_after_the_start(
    monkeypatch,
):
    """A database error once Borg runs fails the command; Borg is ended and
    no longer tracked rather than left running behind the failed job, while
    the caller's post-backup hooks run."""
    from sqlalchemy.exc import OperationalError

    from tests.utils.off_loop import Process

    service = RemoteBackupService()
    connection = SSHConnection(id=7, host="h.example", username="b", ssh_key_id=42)
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = MagicMock(
        spec=SSHKey
    )
    process = Process()
    process.stdin = MagicMock()
    reached = []

    def locked(*args):
        reached.append(True)
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.host_key_ssh_opts", lambda *args: []
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )
    monkeypatch.setattr("app.services.remote_backup_service.resolve_backup_job", locked)

    result = await service._execute_ssh_command(
        ssh_connection=connection, command="borg create", job_id=99, db=db
    )

    assert result["success"] is False
    assert reached
    assert process.terminated
    assert 99 not in service.running_processes


class _UnendingProcess:
    """An SSH client that ignores SIGTERM. With `dies_on_kill` SIGKILL ends
    it, but its pipes stay open, so `wait()` never returns."""

    pid = 4321

    def __init__(self, dies_on_kill: bool) -> None:
        self.returncode = None
        self.dies_on_kill = dies_on_kill
        self.killed = False
        self.stdin = MagicMock()

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        self.killed = True
        if self.dies_on_kill:
            self.returncode = -9

    async def wait(self):
        await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("dies_on_kill", [True, False])
async def test_execute_ssh_command_bounds_the_wait_for_a_failed_borg_to_end(
    monkeypatch, dies_on_kill
):
    """The wait for a failed command's process to end is bounded, so the
    caller's post-backup hooks are not held by a pipe nobody reads. A
    process that did not end stays tracked, so that a cancel can end it."""
    from sqlalchemy.exc import OperationalError

    import app.services.process_cancel as process_cancel

    service = RemoteBackupService()
    connection = SSHConnection(id=7, host="h.example", username="b", ssh_key_id=42)
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = MagicMock(
        spec=SSHKey
    )
    process = _UnendingProcess(dies_on_kill)

    def locked(*args):
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(process_cancel, "_GRACE_SECONDS", 0.01)
    monkeypatch.setattr("app.services.remote_backup_service._END_SECONDS", 0.05)
    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.host_key_ssh_opts", lambda *args: []
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )
    monkeypatch.setattr("app.services.remote_backup_service.resolve_backup_job", locked)

    result = await asyncio.wait_for(
        service._execute_ssh_command(
            ssh_connection=connection, command="borg create", job_id=99, db=db
        ),
        5,
    )

    assert result["success"] is False
    assert process.killed
    assert (99 in service.running_processes) is not dies_on_kill


@pytest.mark.asyncio
async def test_execute_ssh_command_ends_borg_when_the_rollback_fails(monkeypatch):
    """A rollback that fails too, on a lost connection, does not skip the
    end of the process."""
    from sqlalchemy.exc import OperationalError

    from tests.utils.off_loop import Process

    service = RemoteBackupService()
    connection = SSHConnection(id=7, host="h.example", username="b", ssh_key_id=42)
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = MagicMock(
        spec=SSHKey
    )
    lost = OperationalError("ROLLBACK", {}, Exception("connection lost"))
    db.rollback.side_effect = lost
    process = Process()
    process.stdin = MagicMock()
    reached = []

    def locked(*args):
        reached.append(True)
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(
        "app.services.remote_backup_service.write_ssh_key_to_tempfile",
        lambda key: "/tmp/source.key",
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.host_key_ssh_opts", lambda *args: []
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.asyncio.create_subprocess_exec",
        AsyncMock(return_value=process),
    )
    monkeypatch.setattr(
        "app.services.remote_backup_service.os.unlink", lambda path: None
    )
    monkeypatch.setattr("app.services.remote_backup_service.resolve_backup_job", locked)

    with pytest.raises(OperationalError, match="connection lost"):
        await service._execute_ssh_command(
            ssh_connection=connection, command="borg create", job_id=99, db=db
        )

    assert reached
    assert process.terminated
    assert 99 not in service.running_processes


@pytest.mark.asyncio
async def test_execute_remote_backup_runs_post_hooks_when_the_rollback_fails(
    test_db, monkeypatch
):
    """A rollback that fails too, on a lost connection, does not skip the
    post-backup hooks: an application a pre-backup script stopped is
    started again."""
    from sqlalchemy.exc import OperationalError

    from app.services.backup_service import backup_service

    connection, repository, job = _remote_entities(test_db)
    service = RemoteBackupService()
    post_hooks = []

    async def fake_execute_ssh_command(*args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("connection lost"))

    async def fake_post_hooks(db, repository, job_id, logs, backup_result):
        post_hooks.append(backup_result)
        return ""

    monkeypatch.setattr(
        "app.services.remote_backup_service.SessionLocal", lambda: test_db
    )
    monkeypatch.setattr(service, "_execute_ssh_command", fake_execute_ssh_command)
    monkeypatch.setattr(
        backup_service,
        "_execute_hooks",
        AsyncMock(
            return_value={"success": True, "scripts_executed": 1, "execution_logs": []}
        ),
    )
    monkeypatch.setattr(
        backup_service, "_run_post_hooks_after_early_exit", fake_post_hooks
    )
    monkeypatch.setattr(
        test_db,
        "rollback",
        MagicMock(side_effect=OperationalError("ROLLBACK", {}, Exception("lost"))),
    )

    with pytest.raises(OperationalError, match="connection lost"):
        await service.execute_remote_backup(
            job_id=job.id,
            source_ssh_connection_id=connection.id,
            repository_id=repository.id,
            source_paths=["/var/lib/docker/volumes/app"],
        )

    assert post_hooks == ["failure"]
