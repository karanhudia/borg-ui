import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.database.models import Repository, SSHConnection
from app.services.restore_service import RestoreService
from app.services.operations.restore_facade import resolve_restore_job
from tests.utils.operations import seed_job_operation


@pytest.fixture(autouse=True)
def _tmp_path_is_a_mount_point(monkeypatch, tmp_path):
    # Local restores only write under a configured mount point.
    monkeypatch.setattr("app.config.settings.local_mount_points", str(tmp_path))


class AsyncReadStream:
    def __init__(self, chunks=None):
        self._chunks = [
            chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
            for chunk in (chunks or [])
        ]
        self._index = 0

    async def read(self, _size):
        if self._index >= len(self._chunks):
            return b""
        value = self._chunks[self._index]
        self._index += 1
        return value


class AsyncIterStream:
    def __init__(self, lines=None):
        self._lines = [
            line if isinstance(line, bytes) else line.encode("utf-8")
            for line in (lines or [])
        ]
        self._index = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index >= len(self._lines):
            raise StopAsyncIteration
        value = self._lines[self._index]
        self._index += 1
        return value


class FakeStdin:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeRestoreProcess:
    def __init__(self, returncode=0, stderr_chunks=None, stdout_lines=None, pid=1234):
        self.returncode = returncode
        self.stderr = AsyncReadStream(stderr_chunks)
        self.stdout = AsyncIterStream(stdout_lines)
        self.stdin = FakeStdin()
        self.pid = pid
        self.terminated = False
        self.killed = False

    async def wait(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@pytest.fixture
def testing_session_local(db_session):
    return sessionmaker(bind=db_session.get_bind(), autocommit=False, autoflush=False)


@pytest.fixture
def restore_repository(db_session):
    repo = Repository(
        name="Restore Repo",
        path="/tmp/restore-repo",
        encryption="none",
        compression="lz4",
        repository_type="local",
        passphrase="secret",
        bypass_lock=True,
    )
    db_session.add(repo)
    db_session.commit()
    db_session.refresh(repo)
    return repo


@pytest.fixture
def restore_job(db_session, restore_repository, tmp_path):
    """The restore the service drives, through the facade that carries the
    attribute surface it reads (`repository`, `archive`, `destination`)."""
    job = seed_job_operation(
        db_session,
        "restore",
        repository=restore_repository.path,
        archive="archive-1",
        destination=str(tmp_path / "restore-target"),
        status="pending",
    )
    db_session.commit()
    return resolve_restore_job(db_session, job.id)


@pytest.fixture
def restore_operation(db_session, restore_repository, tmp_path, monkeypatch):
    from app.database.models import Operation
    from app.services.operations.details import restore_details

    # Kept apart from the restore target: data_dir is never a valid target.
    monkeypatch.setattr("app.config.settings.data_dir", str(tmp_path / "data"))
    op = Operation(
        repository_id=restore_repository.id,
        kind="restore",
        category="restore",
        status="running",
        trigger="manual",
        priority=0,
        run_id="run-service",
        params={"archive_name": "archive-1", "paths": []},
    )
    db_session.add(op)
    db_session.flush()
    details = restore_details(db_session, op)
    details.archive = "archive-1"
    details.destination = str(tmp_path / "restore-target")
    details.repository_type = "local"
    details.destination_type = "local"
    db_session.commit()
    db_session.refresh(op)
    return op


class TestRestoreServiceRouting:
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_execute_restore_routes_local_to_local(self):
        service = RestoreService()

        with (
            patch.object(
                service, "_execute_local_to_local", new=AsyncMock()
            ) as mock_exec,
            patch.object(service, "_is_agent_restore", return_value=False),
        ):
            await service.execute_restore(1, "/repo", "arch", "/dest")

        mock_exec.assert_awaited_once_with(
            1,
            "/repo",
            "arch",
            "/dest",
            None,
            restore_layout="preserve_path",
            path_metadata=None,
            existing_files="refuse",
            confine_to_mounts=False,
        )

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_execute_restore_routes_ssh_to_local(self):
        service = RestoreService()

        with (
            patch.object(
                service, "_execute_ssh_to_local", new=AsyncMock()
            ) as mock_exec,
            patch.object(service, "_is_agent_restore", return_value=False),
        ):
            await service.execute_restore(
                1,
                "/repo",
                "arch",
                "/dest",
                repository_type="ssh",
                destination_type="local",
            )

        mock_exec.assert_awaited_once()

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize("repository_type", ["local", "ssh"])
    async def test_execute_restore_routes_to_ssh_destination(self, repository_type):
        service = RestoreService()

        with (
            patch.object(
                service, "_execute_local_to_ssh", new=AsyncMock()
            ) as mock_exec,
            patch.object(service, "_is_agent_restore", return_value=False),
        ):
            await service.execute_restore(
                1,
                "/repo",
                "arch",
                "/dest",
                repository_type=repository_type,
                destination_type="ssh",
                destination_connection_id=9,
            )

        mock_exec.assert_awaited_once_with(
            1,
            "/repo",
            "arch",
            "/dest",
            None,
            9,
            restore_layout="preserve_path",
            path_metadata=None,
            existing_files="refuse",
        )

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_execute_restore_marks_unsupported_mode_failed(
        self, testing_session_local, db_session, restore_job
    ):
        service = RestoreService()

        with patch("app.services.restore_service.SessionLocal", testing_session_local):
            await service.execute_restore(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                repository_type="sftp",
                destination_type="ssh",
            )

        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "failed"
        assert "unsupportedExecutionMode" in refreshed.error_message
        verification.close()


class TestRestoreServiceExecution:
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_returns_when_job_missing(self, testing_session_local):
        service = RestoreService()

        with patch("app.services.restore_service.SessionLocal", testing_session_local):
            await service._execute_local_to_local(999, "/repo", "arch", "/dest", None)

        assert service.running_processes == {}

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_ssh_restore_mounts_destination_with_preserve_symlinks(
        self, testing_session_local, db_session, restore_job
    ):
        # Restore-to-SSH must mount the destination faithfully (issue #751, write
        # side): under follow_symlinks borg's attr step fails on every symlink.
        connection = SSHConnection(host="example.com", username="borg", port=22)
        db_session.add(connection)
        db_session.commit()
        db_session.refresh(connection)

        captured = {}

        async def fake_mount(**kwargs):
            captured.update(kwargs)
            return "/tmp/x", []  # empty -> aborts the restore right after the mount

        service = RestoreService()
        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.mount_service.mount_service.mount_ssh_paths_shared",
                new=fake_mount,
            ),
        ):
            try:
                await service._execute_local_to_ssh(
                    restore_job.id,
                    restore_job.repository,
                    "archive-1",
                    "/dest",
                    destination_connection_id=connection.id,
                )
            except Exception:
                pass  # only the mount kwargs matter here

        assert captured.get("preserve_symlinks") is True

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_marks_failed_when_destination_creation_fails(
        self, testing_session_local, restore_job
    ):
        service = RestoreService()

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.Path.mkdir",
                side_effect=PermissionError(
                    "no permission password=destination-secret"
                ),
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "failed"
        assert "failedCreateDestinationDir" in refreshed.error_message
        assert "no permission" in json.loads(refreshed.error_message)["params"]["error"]
        assert "destination-secret" not in refreshed.error_message
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_refuses_destination_in_data_dir(
        self, testing_session_local, restore_job, monkeypatch, tmp_path
    ):
        # The API confines non-admins to the mount points; the service only
        # re-checks that no job writes into the app or its data directory.
        monkeypatch.setattr("app.config.settings.data_dir", str(tmp_path))
        service = RestoreService()

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch("app.services.restore_service.Path.mkdir") as mkdir,
            patch("app.services.restore_service.BorgRouter") as borg_router,
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        mkdir.assert_not_called()
        borg_router.assert_not_called()
        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "failed"
        assert "destinationNotAllowed" in refreshed.error_message
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_reports_why_the_router_refused_it(
        self, testing_session_local, restore_job
    ):
        """Borg 2 does not extract into a directory that holds anything; the
        router refuses such a restore and the job carries its reason, not
        the generic failure."""
        from app.core.borg_errors import RestoreRefused

        detail = {
            "key": "backend.errors.restore.borg2DestinationNotEmpty",
            "params": {"path": restore_job.destination},
        }
        service = RestoreService()

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch.object(service, "_ensure_local_destination"),
            patch("app.services.restore_service.BorgRouter") as borg_router,
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec"
            ) as create_subprocess,
            patch(
                "app.services.restore_service.notification_service.send_restore_failure",
                new=AsyncMock(),
            ) as notify,
        ):
            borg_router.return_value.build_restore_extract_command.side_effect = (
                RestoreRefused(detail)
            )
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        create_subprocess.assert_not_called()
        # an operator who asked to hear about failed restores hears about it
        notify.assert_awaited_once()
        assert json.loads(notify.await_args.args[3]) == detail
        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "failed"
        assert json.loads(refreshed.error_message) == detail
        assert refreshed.completed_at is not None
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_success_updates_job_and_sends_notification(
        self, testing_session_local, restore_job, restore_repository
    ):
        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=0,
            stderr_chunks=[
                json.dumps(
                    {
                        "type": "progress_percent",
                        "current": 10,
                        "total": 20,
                        "info": ["docs/report.txt"],
                        "finished": False,
                    }
                )
                + "\n"
            ],
            stdout_lines=[b"restored\n"],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "completed"
        assert refreshed.progress == 100
        assert refreshed.progress_percent == 100.0
        assert "STDOUT:" in refreshed.logs

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_root_created_destination_inherits_existing_parent_owner(
        self, testing_session_local, restore_job, tmp_path
    ):
        parent = tmp_path / "parent"
        parent.mkdir()
        destination = parent / "new" / "child"
        parent_stat = parent.stat()
        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=0,
            stderr_chunks=[
                b'{"type":"progress_percent","current":1,"total":1,"finished":true}\n'
            ],
            stdout_lines=[b"restored\n"],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch("app.services.restore_service.os.geteuid", return_value=0),
            patch("app.services.restore_service.os.chown") as chown_mock,
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                str(destination),
                None,
            )

        assert destination.exists()
        chown_mock.assert_has_calls(
            [
                call(str(parent / "new"), parent_stat.st_uid, parent_stat.st_gid),
                call(str(destination), parent_stat.st_uid, parent_stat.st_gid),
            ],
            any_order=False,
        )

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_uses_borg2_extract_shape_for_v2_repositories(
        self, testing_session_local, restore_job, restore_repository
    ):
        restore_repository.borg_version = 2
        session = testing_session_local()
        session.merge(restore_repository)
        session.commit()
        session.close()

        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=0,
            stderr_chunks=[
                b'{"type":"progress_percent","current":1,"total":1,"finished":true}\n'
            ],
            stdout_lines=[b"restored\n"],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ) as mock_exec,
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                ["etc/hosts"],
            )

        cmd = mock_exec.call_args.args
        assert cmd[0] == "borg2"
        assert "-r" in cmd
        assert restore_job.repository in cmd
        assert "extract" in cmd
        assert "archive-1" in cmd
        notification_mock.send_restore_success.assert_awaited_once()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_contents_only_adds_strip_components(
        self, testing_session_local, restore_job, restore_repository
    ):
        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=0,
            stderr_chunks=[
                b'{"type":"progress_percent","current":1,"total":1,"finished":true}\n'
            ],
            stdout_lines=[b"restored\n"],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ) as mock_exec,
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                ["home/username/folder1/folder2"],
                restore_layout="contents_only",
                path_metadata=[
                    {"path": "home/username/folder1/folder2", "type": "directory"}
                ],
            )

        cmd = list(mock_exec.call_args.args)
        assert "--strip-components" in cmd
        strip_index = cmd.index("--strip-components")
        assert cmd[strip_index + 1] == "4"

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "returncode,stderr,key,hint",
        [
            (
                1,
                "permission denied\n",
                "restoreFailedZeroFilesPermission",
                "permission denied",
            ),
            (
                104,
                '{"type":"log_message","levelname":"WARNING","msgid":"BackupOSError","message":"Input/output error on /restore/data"}\n',
                "restoreFailedZeroFiles",
                "Input/output error",
            ),
            (
                105,
                '{"type":"log_message","levelname":"WARNING","msgid":"BackupPermissionError","message":"Cannot set attributes on /restore/data"}',
                "restoreFailedZeroFilesPermission",
                "Cannot set attributes",
            ),
            (
                104,
                "failed "
                + "context " * 300
                + "password=hidden-secret final I/O failure\n",
                "restoreFailedZeroFiles",
                "final I/O failure",
            ),
        ],
    )
    async def test_local_restore_warning_with_zero_files_becomes_failed(
        self, testing_session_local, restore_job, returncode, stderr, key, hint
    ):
        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=returncode,
            stderr_chunks=[stderr],
            stdout_lines=[],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "failed"
        detail = json.loads(refreshed.error_message)
        assert detail["key"] == f"backend.errors.service.{key}Details"
        assert detail["params"]["exitCode"] == returncode
        assert hint in detail["params"]["error"]
        assert "hidden-secret" not in refreshed.error_message
        assert len(detail["params"]["error"]) <= 1000
        notification_mock.send_restore_failure.assert_awaited_once()
        notification_mock.send_restore_success.assert_not_awaited()
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_this_machine_root_files_restored_side_by_side(
        self, testing_session_local, restore_job, restore_repository, db_session
    ):
        """Every file was root's, so nothing landed in place; they went next
        to the originals instead, which is a warning, not a failure."""
        restore_repository.system_role = "this_machine"
        db_session.commit()
        service = RestoreService()
        denied = "local/etc/nginx: mkdir: [Errno 13] Permission denied: 'nginx'\n"
        process = FakeRestoreProcess(
            returncode=1, stderr_chunks=[denied], stdout_lines=[]
        )
        entry = {
            "original": "/etc/nginx",
            "restored": "/etc/nginx.restored-2026-11-20",
            "command": "sudo cp -a /etc/nginx.restored-2026-11-20/. /etc/nginx/",
        }
        side_by_side = AsyncMock(return_value=[entry])
        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
            patch.object(RestoreService, "_restore_side_by_side", side_by_side),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                "/",
                ["local/etc/nginx"],
            )

        assert side_by_side.await_args.args[4] == ["local/etc/nginx"]
        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "completed_with_warnings"
        assert refreshed.operation.result["side_by_side"] == [entry]
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_warning_with_files_becomes_completed_with_warnings(
        self, testing_session_local, restore_job
    ):
        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=1,
            stderr_chunks=[
                json.dumps(
                    {
                        "type": "progress_percent",
                        "current": 10,
                        "total": 10,
                        "info": ["docs/report.txt"],
                        "finished": False,
                    }
                )
                + "\n"
            ],
            stdout_lines=[],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "completed_with_warnings"
        assert "restoreCompletedWithWarnings" in refreshed.error_message
        notification_mock.send_restore_success.assert_awaited_once()
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_borg2_restore_warning_counts_files_and_completes_with_warnings(
        self, testing_session_local, restore_job, restore_repository
    ):
        """Borg 2 writes progress_percent records only with --progress. Without
        them no file is counted, and a warning exit reads as a restore that
        extracted nothing."""
        restore_repository.borg_version = 2
        session = testing_session_local()
        session.merge(restore_repository)
        session.commit()
        session.close()

        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=1,
            stderr_chunks=[
                json.dumps(
                    {
                        "type": "progress_percent",
                        "current": 10,
                        "total": 10,
                        "info": ["docs/report.txt"],
                        "finished": False,
                    }
                )
                + "\n"
            ],
            stdout_lines=[],
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ) as mock_exec,
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        cmd = list(mock_exec.call_args.args)
        assert cmd[0] == "borg2"
        assert "--progress" in cmd[: cmd.index("--")]
        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "completed_with_warnings"
        assert refreshed.nfiles == 1
        notification_mock.send_restore_success.assert_awaited_once()
        notification_mock.send_restore_failure.assert_not_awaited()
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_nonwarning_exit_marks_failed(
        self, testing_session_local, restore_job
    ):
        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=2, stderr_chunks=[b"boom\n"], stdout_lines=[]
        )

        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service",
                notification_mock,
            ),
        ):
            await service._execute_local_to_local(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                restore_job.destination,
                None,
            )

        verification = testing_session_local()
        refreshed = resolve_restore_job(verification, restore_job.id)
        assert refreshed.status == "failed"
        assert "restoreFailedExitCode" in refreshed.error_message
        notification_mock.send_restore_failure.assert_awaited_once()
        verification.close()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_local_restore_on_an_operation_writes_the_row_and_its_log_file(
        self, testing_session_local, restore_operation, restore_repository, tmp_path
    ):
        from app.database.models import Operation, OperationRestoreDetails

        service = RestoreService()
        process = FakeRestoreProcess(
            returncode=0,
            stderr_chunks=[
                json.dumps(
                    {
                        "type": "progress_percent",
                        "current": 10,
                        "total": 20,
                        "info": ["docs/report.txt"],
                        "finished": False,
                    }
                )
                + "\n"
            ],
            stdout_lines=[b"restored\n"],
        )
        notification_mock = SimpleNamespace(
            send_restore_success=AsyncMock(return_value=None),
            send_restore_failure=AsyncMock(return_value=None),
        )

        with (
            patch("app.services.restore_service.SessionLocal", testing_session_local),
            patch(
                "app.services.restore_service.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch(
                "app.services.restore_service.notification_service", notification_mock
            ),
        ):
            await service._execute_local_to_local(
                restore_operation.id,
                restore_repository.path,
                "archive-1",
                str(tmp_path / "restore-target"),
                None,
            )

        verification = testing_session_local()
        op = verification.get(Operation, restore_operation.id)
        details = verification.get(OperationRestoreDetails, restore_operation.id)
        assert op.status == "completed"
        assert op.progress_percent == 100.0
        assert op.log_file_path == str(
            tmp_path / "data" / "logs" / f"operation_{op.id}.log"
        )
        assert (
            "STDOUT:"
            in (tmp_path / "data" / "logs" / f"operation_{op.id}.log").read_text()
        )
        assert details.original_size == 20
        assert details.restored_size == 10
        assert details.nfiles == 1
        assert details.current_file == "docs/report.txt"
        notification_mock.send_restore_success.assert_awaited_once()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_agent_terminal_state_lands_on_the_operation(
        self, db_session, restore_operation
    ):
        from app.database.models import Operation
        from app.services.operations.restore_facade import RestoreJobFacade

        service = RestoreService()
        job = RestoreJobFacade(db_session, restore_operation)
        agent_job = SimpleNamespace(
            id=1, status="completed", result={"warning": True, "return_code": 1}
        )
        with patch.object(service, "_collect_agent_job_logs", return_value="agent log"):
            service._apply_agent_restore_terminal(db_session, job, agent_job)
        db_session.commit()

        op = db_session.get(Operation, restore_operation.id)
        assert op.status == "completed_with_warnings"
        assert op.progress_percent == 100.0
        assert json.loads(op.error_message)["params"]["exitCode"] == 1
        assert op.log_file_path is not None
        assert job.logs == "agent log"


class TestRestoreServiceCancellation:
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_cancel_restore_returns_false_when_job_not_running(self):
        service = RestoreService()

        assert await service.cancel_restore(999) is False

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_cancel_restore_terminates_process_gracefully(self):
        service = RestoreService()
        process = FakeRestoreProcess()
        process.wait = AsyncMock(return_value=0)
        service.running_processes[7] = process

        result = await service.cancel_restore(7)

        assert result is True
        assert process.terminated is True
        process.wait.assert_awaited_once()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_cancel_restore_force_kills_after_timeout(self):
        service = RestoreService()
        process = FakeRestoreProcess()
        process.wait = AsyncMock(return_value=0)
        service.running_processes[9] = process

        timeout_then_success = [asyncio.TimeoutError(), None]

        async def fake_wait_for(awaitable, timeout):
            outcome = timeout_then_success.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return await awaitable

        with patch(
            "app.services.restore_service.asyncio.wait_for", side_effect=fake_wait_for
        ):
            result = await service.cancel_restore(9)

        assert result is True
        assert process.terminated is True
        assert process.killed is True

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_cancel_restore_returns_false_on_exception(self):
        service = RestoreService()
        process = Mock()
        process.terminate.side_effect = RuntimeError("bad")
        service.running_processes[5] = process

        assert await service.cancel_restore(5) is False


def _agent_job_row(db_session, status, *, capabilities=("jobs.cancel",)):
    from datetime import datetime

    from app.core.security import get_password_hash
    from app.database.models import AgentJob, AgentMachine

    agent = AgentMachine(
        name=f"restore-agent-{status}",
        agent_id=f"agt_restore_{status}",
        token_hash=get_password_hash("secret"),
        token_prefix="secret",
        status="online",
        capabilities=list(capabilities),
    )
    db_session.add(agent)
    db_session.commit()
    job = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status=status,
        payload={"job_kind": "repository.restore"},
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db_session.add(job)
    db_session.commit()
    return job


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_agent_restore_takes_a_queued_job_off_the_queue(
    testing_session_local, db_session
):
    """No agent picks up a `cancel_requested` job, so one nobody took is
    cancelled outright instead of waiting for the stall timeout."""
    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "queued")
    service = RestoreService()
    service.agent_restore_jobs[7] = job.id
    dispatch = AsyncMock(return_value=True)

    with (
        patch("app.services.restore_service.SessionLocal", testing_session_local),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            dispatch,
        ),
    ):
        assert await service.cancel_restore(7) is True

    db_session.expire_all()
    assert db_session.get(AgentJob, job.id).status == "canceled"
    dispatch.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_agent_restore_asks_the_agent_that_took_the_job(
    testing_session_local, db_session
):
    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "running")
    service = RestoreService()
    service.agent_restore_jobs[8] = job.id
    dispatch = AsyncMock(return_value=True)

    with (
        patch("app.services.restore_service.SessionLocal", testing_session_local),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            dispatch,
        ),
    ):
        assert await service.cancel_restore(8) is True

    db_session.expire_all()
    assert db_session.get(AgentJob, job.id).status == "cancel_requested"
    dispatch.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_retry_does_not_count_as_agent_activity(
    testing_session_local, db_session
):
    """The watcher asks again while the command does not reach the agent;
    a write each time would hold off the stall timer and the reaper."""
    from datetime import datetime

    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "running")
    service = RestoreService()
    service.agent_restore_jobs[9] = job.id

    with (
        patch("app.services.restore_service.SessionLocal", testing_session_local),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            AsyncMock(return_value=False),
        ),
    ):
        assert await service.cancel_restore(9) is False
        db_session.query(AgentJob).filter(AgentJob.id == job.id).update(
            {AgentJob.updated_at: datetime(2026, 1, 1)}, synchronize_session=False
        )
        db_session.commit()
        assert await service.cancel_restore(9) is False

    db_session.expire_all()
    stored = db_session.get(AgentJob, job.id)
    assert stored.status == "cancel_requested"
    assert stored.updated_at == datetime(2026, 1, 1)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_finished_restore_job_gets_no_cancel_command(
    testing_session_local, db_session
):
    job = _agent_job_row(db_session, "completed")
    service = RestoreService()
    service.agent_restore_jobs[10] = job.id
    dispatch = AsyncMock(return_value=True)

    with (
        patch("app.services.restore_service.SessionLocal", testing_session_local),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            dispatch,
        ),
    ):
        assert await service.cancel_restore(10) is False

    dispatch.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "after_the_read, after_the_write, stored, cancelled, commanded",
    [
        ("completed", None, "completed", False, False),
        ("queued", None, "canceled", True, False),
        ("queued", "claimed", "cancel_requested", True, True),
        (None, "queued", "canceled", True, False),
        (None, "completed", "completed", False, False),
    ],
    ids=[
        "verdict",
        "requeue",
        "requeue-and-reclaim",
        "requeue-over-the-request",
        "verdict-over-the-request",
    ],
)
async def test_a_cancel_overtaken_after_its_read_does_not_overwrite(
    testing_session_local,
    db_session,
    after_the_read,
    after_the_write,
    stored,
    cancelled,
    commanded,
):
    """The cancel read `running`; before it wrote, the agent's completion
    committed, or a heartbeat put the job back on the queue. The verdict
    stands; the queued job is cancelled so it cannot run later; one an agent
    claimed again meanwhile is still asked to stop. The same holds when a
    writer that read the job earlier lands over the request."""
    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "running")
    service = RestoreService()
    service.agent_restore_jobs[11] = job.id
    dispatch = AsyncMock(return_value=True)

    def overtake(status):
        other = testing_session_local()
        try:
            other.query(AgentJob).filter(AgentJob.id == job.id).update(
                {AgentJob.status: status}, synchronize_session=False
            )
            other.commit()
        finally:
            other.close()

    def session_whose_read_is_overtaken():
        session = testing_session_local()
        refresh, commit = session.refresh, session.commit
        commits = []

        def refresh_then_overtake(instance, *args, **kwargs):
            refresh(instance, *args, **kwargs)
            session.refresh = refresh
            if after_the_read:
                overtake(after_the_read)

        def commit_then_overtake():
            commit()
            commits.append(1)
            # the second commit is the write decided from the overtaken read
            if after_the_write and len(commits) == 2:
                overtake(after_the_write)

        session.refresh = refresh_then_overtake
        session.commit = commit_then_overtake
        return session

    with (
        patch(
            "app.services.restore_service.SessionLocal",
            session_whose_read_is_overtaken,
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            dispatch,
        ),
    ):
        assert await service.cancel_restore(11) is cancelled

    db_session.expire_all()
    assert db_session.get(AgentJob, job.id).status == stored
    assert dispatch.await_count == (1 if commanded else 0)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stall_timeout_yields_to_a_verdict_that_landed_first(
    testing_session_local, db_session
):
    """The wait read `running`; the agent's completion committed before the
    timeout wrote. The verdict stands, the timeout does nothing."""
    from sqlalchemy.orm import sessionmaker

    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "running")
    stale = db_session.get(AgentJob, job.id)
    assert stale.status == "running"
    other = sessionmaker(bind=db_session.get_bind())()
    try:
        other.query(AgentJob).filter(AgentJob.id == job.id).update(
            {AgentJob.status: "completed"}, synchronize_session=False
        )
        other.commit()
    finally:
        other.close()

    stopped = await RestoreService()._stop_stalled_agent_job(
        db_session, stale, "agent did not complete the restore in time"
    )

    assert stopped is False
    db_session.expire_all()
    assert db_session.get(AgentJob, job.id).status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stall_timeout_leaves_the_job_of_an_agent_that_cannot_stop_it(
    testing_session_local, db_session
):
    """An agent before `jobs.cancel` reports `canceled` at once and lets a
    silent Borg run on: its job stays live, so admission keeps counting the
    work, and no cancel is sent. A verdict that landed first still stands."""
    from sqlalchemy.orm import sessionmaker

    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "running", capabilities=())
    stale = db_session.get(AgentJob, job.id)
    dispatch = AsyncMock(return_value=True)
    with patch(
        "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
        dispatch,
    ):
        stopped = await RestoreService()._stop_stalled_agent_job(
            db_session, stale, "agent did not complete the restore in time"
        )
        assert stopped is True
        db_session.expire_all()
        assert db_session.get(AgentJob, job.id).status == "running"

        other = sessionmaker(bind=db_session.get_bind())()
        try:
            other.query(AgentJob).filter(AgentJob.id == job.id).update(
                {AgentJob.status: "completed"}, synchronize_session=False
            )
            other.commit()
        finally:
            other.close()
        assert (
            await RestoreService()._stop_stalled_agent_job(
                db_session, stale, "agent did not complete the restore in time"
            )
            is False
        )
    dispatch.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stall_timeout_only_resends_a_cancel_already_asked_for(
    testing_session_local, db_session
):
    from app.database.models import AgentJob

    job = _agent_job_row(db_session, "cancel_requested")
    row = db_session.get(AgentJob, job.id)
    row.error_message = "Cancelled by user"
    db_session.commit()
    before = row.updated_at
    dispatch = AsyncMock(return_value=True)
    with patch(
        "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
        dispatch,
    ):
        stopped = await RestoreService()._stop_stalled_agent_job(
            db_session, row, "agent did not complete the restore in time"
        )

    assert stopped is True
    dispatch.assert_awaited_once()
    db_session.expire_all()
    row = db_session.get(AgentJob, job.id)
    assert row.status == "cancel_requested"
    assert row.error_message == "Cancelled by user"
    assert row.updated_at == before


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "returncode,restored_file,large_output",
    [
        (2, False, False),
        (104, False, False),
        (105, False, False),
        (0, False, False),
        (105, True, False),
        (0, False, True),
    ],
)
async def test_ssh_destination_failure_and_partial_restore_verdicts(
    testing_session_local,
    db_session,
    restore_job,
    tmp_path,
    returncode,
    restored_file,
    large_output,
):
    connection = SSHConnection(host="remote.test", username="borg", port=22)
    db_session.add(connection)
    db_session.commit()
    connection_id = connection.id
    progress = (
        '{"type":"progress_percent","current":1,"total":2,"info":["restored.txt"],"finished":false}\n'
        if restored_file
        else ""
    )
    process = FakeRestoreProcess(
        returncode=returncode,
        stderr_chunks=([b"x" * 1024 + b"\n"] * 10000 if large_output else [])
        + [
            progress
            + '{"type":"log_message","levelname":"WARNING","message":"Input/output error password=private-secret"}'
        ],
    )
    notifications = SimpleNamespace(
        send_restore_success=AsyncMock(), send_restore_failure=AsyncMock()
    )
    with (
        patch("app.services.restore_service.SessionLocal", testing_session_local),
        patch(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared",
            AsyncMock(return_value=(str(tmp_path), [("ssh-mount", "remote-target")])),
        ),
        patch(
            "app.services.mount_service.mount_service.unmount", AsyncMock()
        ) as unmount,
        patch(
            "app.services.restore_service.asyncio.create_subprocess_exec",
            AsyncMock(return_value=process),
        ),
        patch("app.services.restore_service.notification_service", notifications),
    ):
        import tracemalloc

        if large_output:
            tracemalloc.start()
        try:
            await RestoreService()._execute_local_to_ssh(
                restore_job.id,
                restore_job.repository,
                restore_job.archive,
                "/remote/destination",
                destination_connection_id=connection_id,
            )
        finally:
            if large_output:
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
        if large_output:
            # Keep the captured lines and bounded tail, without allocating a
            # second complete diagnostic string for a successful extraction.
            assert peak < 1025 * 10000 * 1.75
    verification = testing_session_local()
    job = resolve_restore_job(verification, restore_job.id)
    assert "private-secret" not in job.logs
    assert "Input/output error" in job.logs
    if returncode == 0 or restored_file:
        assert job.status == (
            "completed" if returncode == 0 else "completed_with_warnings"
        )
        notifications.send_restore_failure.assert_not_awaited()
        notifications.send_restore_success.assert_awaited_once()
        unmount.assert_awaited_once_with("ssh-mount")
        verification.close()
        return
    assert job.status == "failed"
    detail = json.loads(job.error_message)
    if returncode == 2:
        assert detail["key"] == "backend.errors.service.restoreFailedExitCodeDetails"
    else:
        assert "ZeroFiles" in detail["key"]
    assert detail["params"]["exitCode"] == returncode
    assert "Input/output error" in detail["params"]["error"]
    assert "private-secret" not in job.error_message
    notifications.send_restore_failure.assert_awaited_once()
    notifications.send_restore_success.assert_not_awaited()
    unmount.assert_awaited_once_with("ssh-mount")
    verification.close()


# -- a restore with much output ---------------------------------------------


def _progress_line(path: str, current: int = 1) -> str:
    return json.dumps(
        {
            "type": "progress_percent",
            "current": current,
            "total": 10**9,
            "info": [path],
            "finished": False,
        }
    )


def _warning_line(message: str) -> str:
    return json.dumps(
        {"type": "log_message", "levelname": "WARNING", "message": message}
    )


def _filler(count: int, start: int = 0) -> list[str]:
    # Lines whose cost grows with their number, as a warning per file does.
    return [f"filler line {n:06d} " + "x" * 200 for n in range(start, start + count)]


async def _run_local_restore(
    session_local, restore_job, process, *, destination=None, paths=None
):
    notifications = SimpleNamespace(
        send_restore_success=AsyncMock(return_value=None),
        send_restore_failure=AsyncMock(return_value=None),
    )
    with (
        patch("app.services.restore_service.SessionLocal", session_local),
        patch(
            "app.services.restore_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
        patch("app.services.restore_service.notification_service", notifications),
    ):
        await RestoreService()._execute_local_to_local(
            restore_job.id,
            restore_job.repository,
            restore_job.archive,
            destination or restore_job.destination,
            paths,
        )
    verification = session_local()
    try:
        job = resolve_restore_job(verification, restore_job.id)
        return SimpleNamespace(
            status=job.status,
            error_message=job.error_message,
            logs=job.logs,
            nfiles=job.nfiles,
        )
    finally:
        verification.close()


def _stderr_section(logs: str) -> list[str]:
    section = logs.split("STDERR:\n", 1)[1].split("\n\nLAST WARNINGS AND ERRORS:", 1)[0]
    return section.split("\n\nNOTES:", 1)[0].splitlines()


def _chunks(lines: list[str]) -> list[bytes]:
    # Several lines per read, as a pipe delivers them.
    data = ("\n".join(lines) + "\n").encode()
    return [data[i : i + 8192] for i in range(0, len(data), 8192)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_keeps_a_bounded_window_of_much_output(
    testing_session_local, restore_job
):
    """Far more lines than the window: the log keeps the first and the last
    lines with a marker between them, and a secret in either is redacted."""
    from app.services.restore_output import LOG_HEAD_LINES, LOG_TAIL_LINES

    lines = (
        ["first password=head-secret"] + _filler(20000) + ["last password=tail-secret"]
    )
    process = FakeRestoreProcess(returncode=0, stderr_chunks=_chunks(lines))

    job = await _run_local_restore(testing_session_local, restore_job, process)

    assert job.status == "completed"
    stderr = _stderr_section(job.logs)
    assert len(stderr) == LOG_HEAD_LINES + 1 + LOG_TAIL_LINES
    assert stderr[0] == "first password=***"
    assert stderr[LOG_HEAD_LINES] == (
        f"... {len(lines) - LOG_HEAD_LINES - LOG_TAIL_LINES} lines omitted ..."
    )
    assert stderr[-1] == "last password=***"
    assert "head-secret" not in job.logs
    assert "tail-secret" not in job.logs


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_with_much_output_holds_a_bounded_amount_of_memory(
    testing_session_local, restore_job
):
    import tracemalloc

    lines = _filler(60000)  # about 13 MB
    process = FakeRestoreProcess(returncode=0, stderr_chunks=_chunks(lines))
    chunk_bytes = sum(len(chunk) for chunk in process.stderr._chunks)

    tracemalloc.start()
    try:
        job = await _run_local_restore(testing_session_local, restore_job, process)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert job.status == "completed"
    # The window holds 2000 lines of about 220 bytes; the output is 60000.
    assert peak < chunk_bytes / 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_log_is_built_and_redacted_off_the_event_loop(
    testing_session_local, restore_job
):
    """The redaction of the stored log runs in a worker thread, over a text
    that does not grow with the output."""
    import app.utils.redaction as redaction

    calls = []
    original = redaction.redact_secrets

    def recording(text):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        calls.append((on_loop, len(text or "")))
        return original(text)

    lines = _filler(30000)
    process = FakeRestoreProcess(returncode=0, stderr_chunks=_chunks(lines))
    with patch.object(redaction, "redact_secrets", recording):
        job = await _run_local_restore(testing_session_local, restore_job, process)

    assert job.status == "completed"
    assert calls, "the log was not redacted"
    assert all(not on_loop for on_loop, _ in calls)
    assert max(size for _, size in calls) < 1_000_000


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_event_loop_stays_free_while_a_restore_with_much_output_ends(
    testing_session_local, restore_job
):
    """A ticker on the loop keeps ticking while the restore reads its output
    and ends. The output is read in turns, a few chunks per turn, as a pipe
    gives it."""

    class PipeLikeStream(AsyncReadStream):
        async def read(self, size):
            await asyncio.sleep(0)
            return await super().read(size)

    lines = _filler(60000)
    process = FakeRestoreProcess(returncode=0)
    process.stderr = PipeLikeStream(_chunks(lines))

    loop = asyncio.get_running_loop()
    gaps = []
    done = asyncio.Event()

    async def tick():
        last = loop.time()
        while not done.is_set():
            await asyncio.sleep(0.005)
            now = loop.time()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(tick())
    try:
        job = await _run_local_restore(testing_session_local, restore_job, process)
    finally:
        done.set()
        await ticker

    assert job.status == "completed"
    assert max(gaps) < 0.25


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_diagnostic_and_the_verdict_come_from_the_whole_output(
    testing_session_local, restore_job
):
    """The warning that explains the failure is far outside the log's
    window; the error still names it, redacted."""
    info = [
        json.dumps({"type": "log_message", "levelname": "INFO", "message": line})
        for line in _filler(6500)
    ]
    lines = (
        info[:1500]
        + [_warning_line("Input/output error password=private-secret")]
        + [_progress_line(f"file-{n}") for n in range(3)]
        + info[1500:]
    )
    process = FakeRestoreProcess(returncode=2, stderr_chunks=_chunks(lines))

    job = await _run_local_restore(testing_session_local, restore_job, process)

    assert job.status == "failed"
    detail = json.loads(job.error_message)
    assert detail["key"] == "backend.errors.service.restoreFailedExitCodeDetails"
    assert detail["params"]["exitCode"] == 2
    assert "Input/output error password=***" in detail["params"]["error"]
    assert "private-secret" not in job.error_message
    assert not any("Input/output error" in line for line in _stderr_section(job.logs))
    assert job.nfiles == 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_file_counts_once_over_its_progress_lines(
    testing_session_local, restore_job
):
    lines = [
        _progress_line("docs/a.txt", 1),
        _progress_line("docs/a.txt", 2),
        _progress_line("docs/b.txt", 3),
        _progress_line("docs/b.txt", 4),
        _progress_line("docs/c.txt", 5),
    ]
    process = FakeRestoreProcess(returncode=0, stderr_chunks=_chunks(lines))

    job = await _run_local_restore(testing_session_local, restore_job, process)

    assert job.status == "completed"
    assert job.nfiles == 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_line_over_the_limit_is_left_out_and_marked(
    testing_session_local, restore_job
):
    from app.services.borg_job_process import LINE_LIMIT
    from app.services.restore_output import OVERLONG_MARKER

    huge = "y" * (LINE_LIMIT * 3)
    data = f"before\n{huge}\nafter\n".encode()
    chunks = [data[i : i + 8192] for i in range(0, len(data), 8192)]
    process = FakeRestoreProcess(returncode=0, stderr_chunks=chunks)

    job = await _run_local_restore(testing_session_local, restore_job, process)

    assert job.status == "completed"
    stderr = _stderr_section(job.logs)
    assert stderr == ["before", OVERLONG_MARKER, "after"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_side_by_side_takes_denied_paths_outside_the_log_window(
    testing_session_local, restore_job, restore_repository, db_session
):
    restore_repository.system_role = "this_machine"
    db_session.commit()
    denied = "local/etc/nginx: mkdir: [Errno 13] Permission denied: 'nginx'"
    lines = _filler(1500) + [denied] + _filler(5000, start=1500)
    process = FakeRestoreProcess(returncode=1, stderr_chunks=_chunks(lines))
    side_by_side = AsyncMock(return_value=[])

    with patch.object(RestoreService, "_restore_side_by_side", side_by_side):
        job = await _run_local_restore(
            testing_session_local,
            restore_job,
            process,
            destination="/",
            paths=["local/etc/nginx"],
        )

    assert side_by_side.await_args.args[4] == ["local/etc/nginx"]
    assert denied not in _stderr_section(job.logs)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_warning_outside_the_window_stays_in_the_log(
    testing_session_local, restore_job
):
    info = [
        json.dumps({"type": "log_message", "levelname": "INFO", "message": line})
        for line in _filler(6500)
    ]
    lines = (
        info[:1500]
        + [_warning_line("docs/b.txt: open: [Errno 5] Input/output error")]
        + [_progress_line(f"file-{n}") for n in range(3)]
        + info[1500:]
    )
    process = FakeRestoreProcess(returncode=1, stderr_chunks=_chunks(lines))

    job = await _run_local_restore(testing_session_local, restore_job, process)

    assert job.status == "completed_with_warnings"
    last = job.logs.split("LAST WARNINGS AND ERRORS:\n", 1)[1]
    assert last.splitlines() == ["docs/b.txt: open: [Errno 5] Input/output error"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_paths_beyond_the_side_by_side_limit_are_reported(
    testing_session_local, restore_job, restore_repository, db_session
):
    from app.database.models import Operation
    from app.services.restore_output import DENIED_PATHS_LIMIT

    restore_repository.system_role = "this_machine"
    db_session.commit()
    lines = [
        f"local/f{n}: open: [Errno 13] Permission denied"
        for n in range(DENIED_PATHS_LIMIT + 2)
    ]
    process = FakeRestoreProcess(returncode=1, stderr_chunks=_chunks(lines))
    side_by_side = AsyncMock(return_value=[{"original": "/f0"}])

    with patch.object(RestoreService, "_restore_side_by_side", side_by_side):
        job = await _run_local_restore(
            testing_session_local,
            restore_job,
            process,
            destination="/",
            paths=["local"],
        )

    assert len(side_by_side.await_args.args[4]) == DENIED_PATHS_LIMIT
    verification = testing_session_local()
    op = verification.get(Operation, restore_job.id)
    assert op.result["side_by_side_left_out"] == 2
    verification.close()
    assert "2 more messages of paths Borg could not write" in job.logs


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_while_the_log_is_written_keeps_the_log(
    db_session, restore_operation, tmp_path
):
    import threading

    from app.services.operations.restore_facade import RestoreJobFacade

    job = RestoreJobFacade(db_session, restore_operation)
    started, release = threading.Event(), threading.Event()

    def build():
        started.set()
        release.wait(5)
        return "the log"

    task = asyncio.create_task(job.save_logs(build))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    path = tmp_path / "data" / "logs" / f"operation_{restore_operation.id}.log"
    for _ in range(250):
        if path.exists() and path.read_text() == "the log":
            break
        await asyncio.sleep(0.02)
    assert restore_operation.log_file_path == str(path)
    assert path.read_text() == "the log"
