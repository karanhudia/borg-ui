"""A server restore of an rclone repository, from the operation's details row
to the Borg command. Borg opens a cached repository at its local cache folder
and a direct Borg 2 one at its `rclone:` URL."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import os
import pytest
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database.models import (
    Operation,
    RcloneRemote,
    Repository,
    RepositoryStorage,
    SSHConnection,
)
from app.services.operations.details import restore_details
from app.services.operations.executors import restore as executor
from app.services.operations.restore_facade import (
    RestoreJobFacade,
    resolve_restore_job,
)
from tests.unit.test_restore_service import FakeRestoreProcess


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("destination_type", ["local", "ssh"])
@pytest.mark.parametrize("kind", ["cached", "direct"])
async def test_a_server_restore_of_an_rclone_repository_runs_borg(
    db_session, tmp_path, monkeypatch, kind, destination_type
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "local_mount_points", str(tmp_path))
    sessions = sessionmaker(bind=db_session.get_bind(), autoflush=False)

    path = str(tmp_path / "cache") if kind == "cached" else "rclone:cloud:borg/repo"
    repository = Repository(
        name="Cloud repo",
        path=path,
        encryption="none",
        repository_type="rclone",
        borg_version=1 if kind == "cached" else 2,
    )
    connection = SSHConnection(host="remote.test", username="borg", port=22)
    db_session.add_all([repository, connection])
    db_session.flush()
    if kind == "cached":
        remote = RcloneRemote(name="cloud", provider="s3")
        db_session.add(remote)
        db_session.flush()
        db_session.add(
            RepositoryStorage(
                repository_id=repository.id,
                backend="rclone",
                rclone_remote_id=remote.id,
                rclone_remote_path="borg/repo",
                cache_path=path,
                sync_status="current",
            )
        )
    operation = Operation(
        repository_id=repository.id,
        kind="restore",
        category="restore",
        status="running",
        trigger="manual",
        priority=0,
        run_id="run-rclone",
        params={"archive_name": "archive-1", "paths": []},
    )
    db_session.add(operation)
    db_session.flush()
    details = restore_details(db_session, operation)
    details.archive = "archive-1"
    details.destination = str(tmp_path / "target")
    details.destination_type = destination_type
    if destination_type == "ssh":
        details.destination_connection_id = connection.id
    details.repository_type = repository.repository_type
    db_session.commit()

    mount = AsyncMock(return_value=(str(tmp_path), [("mount-1", "mounted")]))
    started_in = []

    def start(*_args, cwd, **_kwargs):
        # A confined restore names the opened folder, open only until the end.
        started_in.append(os.path.realpath(cwd))
        return FakeRestoreProcess(
            stderr_chunks=[
                '{"type":"progress_percent","current":1,"total":1,'
                '"info":["etc/hosts"],"finished":false}\n'
            ]
        )

    borg = AsyncMock(side_effect=start)
    notifications = SimpleNamespace(
        send_restore_success=AsyncMock(), send_restore_failure=AsyncMock()
    )
    ctx = SimpleNamespace(operation_id=operation.id, cancelled=lambda: False)
    with (
        patch("app.services.restore_service.SessionLocal", sessions),
        patch("app.services.restore_service.asyncio.create_subprocess_exec", borg),
        patch("app.services.restore_service.notification_service", notifications),
        patch("app.services.mount_service.mount_service.mount_ssh_paths_shared", mount),
        patch("app.services.mount_service.mount_service.unmount", AsyncMock()),
        patch("app.core.borg2.borg2.borg_cmd", "borg2"),
    ):
        await executor._execute_restore(
            ctx, repository, RestoreJobFacade(db_session, operation), operation.params
        )

    with sessions() as check:
        job = resolve_restore_job(check, operation.id)
        assert (job.status, job.error_message) == ("completed", None)

    command = borg.await_args.args
    if kind == "cached":
        assert command[0] == "borg"
        assert f"{path}::archive-1" in command
    else:
        assert command[0] == "borg2"
        assert command[command.index("-r") + 1] == path
        # the rclone Borg 2 starts finds the managed remotes
        assert borg.await_args.kwargs["env"]["RCLONE_CONFIG"].startswith(
            str(settings.rclone_config_root)
        )
    folder = "target" if destination_type == "local" else "mounted"
    assert started_in == [os.path.realpath(tmp_path / folder)]
    assert mount.await_count == (1 if destination_type == "ssh" else 0)
