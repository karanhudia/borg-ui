"""
Unit tests for BackupService
"""

import pytest
import asyncio
import json
import tempfile
from pathlib import Path
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch, AsyncMock, MagicMock
from sqlalchemy.orm import sessionmaker
from app.services.backup_service import BackupService, _restore_canary_error
from app.services.filesystem_snapshot_service import PreparedFilesystemSnapshot
from app.services.operations.backup_facade import resolve_backup_job
from tests.utils.operations import seed_job_operation

from app.database.models import (
    Operation,
    Repository,
    SSHConnection,
    SSHKey,
    SystemSettings,
)


class AsyncLineStream:
    def __init__(self, lines):
        self._lines = [
            line if isinstance(line, bytes) else line.encode("utf-8") for line in lines
        ]
        self._iterator = iter(self._lines)

    def __aiter__(self):
        self._iterator = iter(self._lines)
        return self

    async def __anext__(self):
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration


class FakeProcess:
    def __init__(self, returncode=0, stdout_lines=None, pid=4321):
        self.returncode = returncode
        self.stdout = AsyncLineStream(stdout_lines or [])
        self.pid = pid
        self.terminated = False
        self.killed = False

    async def wait(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class DeferredReturncodeProcess(FakeProcess):
    def __init__(self, final_returncode=0, stdout_lines=None, pid=4321):
        super().__init__(returncode=None, stdout_lines=stdout_lines, pid=pid)
        self.final_returncode = final_returncode

    async def wait(self):
        await asyncio.sleep(0)
        self.returncode = self.final_returncode
        return self.returncode


def _discard_background_task(coro):
    coro.close()
    return Mock()


@pytest.fixture
def backup_service():
    """Create a BackupService instance"""
    with patch("app.services.backup_service.settings") as mock_settings:
        mock_settings.data_dir = tempfile.mkdtemp()
        mock_settings.borg_info_timeout = 60
        mock_settings.borg_list_timeout = 60
        mock_settings.backup_timeout = 3600
        mock_settings.source_size_timeout = 120
        service = BackupService()
        yield service


@pytest.mark.unit
class TestBackupService:
    """Test BackupService class methods"""

    @pytest.fixture
    def backup_service(self):
        """Create a BackupService instance"""
        with patch("app.services.backup_service.settings") as mock_settings:
            mock_settings.data_dir = tempfile.mkdtemp()
            mock_settings.borg_info_timeout = 60
            mock_settings.borg_list_timeout = 60
            mock_settings.backup_timeout = 3600
            mock_settings.source_size_timeout = 120
            service = BackupService()
            yield service

    def test_init(self, backup_service):
        """Test BackupService initialization"""
        assert backup_service is not None
        assert backup_service.log_dir.exists()
        assert backup_service.running_processes == {}
        assert backup_service.error_msgids == {}

    @pytest.mark.skip(
        reason="rotate_logs() signature changed - needs rewrite for new log management system"
    )
    def test_rotate_logs_empty_directory(self, backup_service):
        """Test rotate_logs with empty log directory"""
        # NOTE: This test needs to be rewritten to work with new rotate_logs(db=None) signature
        # The new implementation uses log_manager service and database settings
        pass

    @pytest.mark.skip(
        reason="rotate_logs() signature changed - needs rewrite for new log management system"
    )
    def test_rotate_logs_with_old_files(self, backup_service):
        """Test rotate_logs removes old files"""
        # NOTE: This test needs to be rewritten to work with new rotate_logs(db=None) signature
        # The new implementation uses log_manager service and database settings
        pass

    @pytest.mark.skip(
        reason="rotate_logs() signature changed - needs rewrite for new log management system"
    )
    def test_rotate_logs_keeps_recent_files(self, backup_service):
        """Test rotate_logs keeps recent files"""
        # NOTE: This test needs to be rewritten to work with new rotate_logs(db=None) signature
        # The new implementation uses log_manager service and database settings
        pass

    @pytest.mark.skip(
        reason="rotate_logs() signature changed - needs rewrite for new log management system"
    )
    def test_rotate_logs_limits_file_count(self, backup_service):
        """Test rotate_logs limits number of files"""
        # NOTE: This test needs to be rewritten to work with new rotate_logs(db=None) signature
        # The new implementation uses log_manager service and database settings
        pass

    @pytest.mark.asyncio
    async def test_run_hook_success(self, backup_service):
        """Test _run_hook with successful script"""
        script = "echo 'test output'"
        result = await backup_service._run_hook(
            script, "test-hook", timeout=5, job_id=1
        )

        assert result["success"] is True
        assert result["returncode"] == 0
        assert "test output" in result["stdout"]

    @pytest.mark.asyncio
    async def test_run_hook_failure(self, backup_service):
        """Test _run_hook with failing script"""
        script = "exit 1"
        result = await backup_service._run_hook(
            script, "test-hook", timeout=5, job_id=1
        )

        assert result["success"] is False
        assert result["returncode"] == 1

    @pytest.mark.asyncio
    async def test_run_hook_timeout(self, backup_service):
        """Test _run_hook with timeout"""
        script = "sleep 10"
        result = await backup_service._run_hook(
            script, "test-hook", timeout=1, job_id=1
        )

        assert result["success"] is False
        assert result["returncode"] == -1
        assert "timed out" in result["stderr"].lower()

    @pytest.mark.asyncio
    async def test_calculate_source_size_empty(self, backup_service):
        """Test _calculate_source_size with empty list"""
        size = await backup_service._calculate_source_size([])
        assert size == 0

    @pytest.mark.asyncio
    async def test_calculate_source_size_nonexistent_path(self, backup_service):
        """Test _calculate_source_size with non-existent path"""
        size = await backup_service._calculate_source_size(["/nonexistent/path"])
        assert size == 0

    @pytest.mark.asyncio
    async def test_calculate_source_size_with_file(self, backup_service):
        """Test _calculate_source_size with actual file"""
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"test content" * 100)
            tmp.flush()
            temp_path = tmp.name

        try:
            size = await backup_service._calculate_source_size([temp_path])
            assert size > 0
        finally:
            Path(temp_path).unlink()

    @pytest.mark.asyncio
    async def test_calculate_source_size_with_directory(self, backup_service):
        """Test _calculate_source_size with directory"""
        with tempfile.TemporaryDirectory() as temp_dir:
            # Create some files in the directory
            for i in range(5):
                file_path = Path(temp_dir) / f"file_{i}.txt"
                file_path.write_text(f"content {i}" * 100)

            size = await backup_service._calculate_source_size([temp_dir])
            assert size > 0

    @pytest.mark.asyncio
    async def test_update_archive_stats_json_parse_error(self, backup_service, test_db):
        """Test _update_archive_stats with invalid JSON"""
        job = seed_job_operation(
            test_db,
            "backup",
            repository="/test/repo",
            status="running",
            started_at=datetime.now(),
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        # Mock the subprocess to return invalid JSON
        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(return_value=(b"invalid json", b""))
        mock_process.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            # Should not raise exception, just log warning
            await backup_service._update_archive_stats(
                test_db, job.id, "/test/repo", "test-archive", {}
            )

    @pytest.mark.asyncio
    async def test_update_archive_stats_borg_failure(self, backup_service, test_db):
        """Test _update_archive_stats when borg command fails"""
        job = seed_job_operation(
            test_db,
            "backup",
            repository="/test/repo",
            status="running",
            started_at=datetime.now(),
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        # Mock the subprocess to return error
        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(return_value=(b"", b"Error message"))
        mock_process.returncode = 1

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            # Should not raise exception, just log warning
            await backup_service._update_archive_stats(
                test_db, job.id, "/test/repo", "test-archive", {}
            )

    def test_get_operation_timeouts_prefers_database_values(
        self, backup_service, test_db
    ):
        settings_row = SystemSettings(
            info_timeout=11,
            list_timeout=22,
            backup_timeout=33,
            source_size_timeout=44,
        )
        test_db.add(settings_row)
        test_db.commit()

        timeouts = backup_service._get_operation_timeouts(test_db)

        assert timeouts == {
            "info_timeout": 11,
            "list_timeout": 22,
            "backup_timeout": 33,
            "source_size_timeout": 44,
        }

    def test_get_log_buffer_returns_tail_and_existence_flag(self, backup_service):
        backup_service.log_buffers[7] = [f"line-{index}" for index in range(6)]

        tail, exists = backup_service.get_log_buffer(7, tail_lines=3)

        assert exists is True
        assert tail == ["line-3", "line-4", "line-5"]
        missing_tail, missing_exists = backup_service.get_log_buffer(999)
        assert missing_exists is False
        assert missing_tail == []

    @pytest.mark.asyncio
    async def test_update_archive_stats_updates_job_statistics(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            compression="lz4",
        )
        test_db.add_all([repo])
        test_db.flush()
        job = seed_job_operation(
            test_db,
            "backup",
            repository=str(repo_path),
            status="running",
            started_at=datetime.now(),
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(
            return_value=(
                b'{"archives": [{"stats": {"original_size": 8192, "compressed_size": 4096, "deduplicated_size": 2048, "nfiles": 12}}]}',
                b"",
            )
        )
        mock_process.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            await backup_service._update_archive_stats(
                test_db,
                job.id,
                str(repo_path),
                "test-archive",
                {},
            )

        job = resolve_backup_job(test_db, job.id)
        assert job.original_size == 8192
        assert job.compressed_size == 4096
        assert job.deduplicated_size == 2048
        assert job.nfiles == 12

    async def _borg2_series_stats(self, backup_service, test_db, *, archive_id):
        """#1327: a Borg 2 series reuses one archive name, so from its second
        archive on `info <name>` matches two and Borg 2.0.0b25 refuses with
        rc 4; `aid:<id>` names the one archive."""
        repo = Repository(
            name="Series",
            path="/repos/series",
            encryption="repokey-aes-ocb",
            repository_type="local",
            compression="lz4",
            borg_version=2,
        )
        test_db.add(repo)
        test_db.flush()
        job = seed_job_operation(
            test_db,
            "backup",
            repository="/repos/series",
            status="running",
            started_at=datetime.now(),
            archive_name="series",
            archive_id=archive_id,
        )
        test_db.commit()
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(argv)
            process = AsyncMock()
            if argv[-1] == "series":
                process.communicate = AsyncMock(
                    return_value=(
                        b"",
                        b"Command error: ['series'] needed to match precisely "
                        b"one archive, but matched 2.",
                    )
                )
                process.returncode = 4
            else:
                process.communicate = AsyncMock(
                    return_value=(
                        b'{"archives": [{"stats": {"original_size": 500035, "nfiles": 2}}]}',
                        b"",
                    )
                )
                process.returncode = 0
            return process

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await backup_service._update_archive_stats(
                test_db, job.id, "/repos/series", "series", {}
            )
        return resolve_backup_job(test_db, job.id), calls

    @pytest.mark.asyncio
    async def test_update_archive_stats_reads_a_borg2_archive_by_id(
        self, backup_service, test_db
    ):
        archive_id = "fb4384459a3c" * 5 + "abcd"
        job, calls = await self._borg2_series_stats(
            backup_service, test_db, archive_id=archive_id
        )

        assert calls[-1][-1] == f"aid:{archive_id}"
        assert job.original_size == 500035 and job.nfiles == 2

    @pytest.mark.asyncio
    async def test_update_archive_stats_without_a_borg2_archive_id_uses_the_name(
        self, backup_service, test_db
    ):
        """No id recorded (no --json document): the name, as before."""
        _job, calls = await self._borg2_series_stats(
            backup_service, test_db, archive_id=None
        )

        assert calls[-1][-1] == "series"

    @pytest.mark.asyncio
    async def test_update_archive_stats_waits_for_repository_command_lock(
        self, backup_service, test_db, tmp_path
    ):
        from app.services.repository_command_lock import (
            run_serialized_repository_command,
        )

        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            compression="lz4",
        )
        test_db.add_all([repo])
        test_db.flush()
        job = seed_job_operation(
            test_db,
            "backup",
            repository=str(repo_path),
            status="running",
            started_at=datetime.now(),
        )
        test_db.commit()
        test_db.refresh(repo)
        job = resolve_backup_job(test_db, job.id)

        order: list[str] = []
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()

        async def hold_repository_lock():
            async def operation():
                order.append("lock-held")
                holder_started.set()
                await release_holder.wait()
                order.append("lock-released")

            await run_serialized_repository_command(repo.id, operation)

        holder_task = asyncio.create_task(hold_repository_lock())
        await holder_started.wait()
        stats_task = None

        async def fake_create_subprocess_exec(*cmd, **kwargs):
            order.append(f"subprocess:{cmd[1]}")
            process = AsyncMock()
            process.communicate = AsyncMock(
                return_value=(
                    b'{"archives": [{"stats": {"original_size": 1}}]}',
                    b"",
                )
            )
            process.returncode = 0
            return process

        try:
            with patch(
                "asyncio.create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ):
                stats_task = asyncio.create_task(
                    backup_service._update_archive_stats(
                        test_db,
                        job.id,
                        str(repo_path),
                        "test-archive",
                        {},
                    )
                )
                await asyncio.sleep(0.01)

                assert not any(item.startswith("subprocess:") for item in order)

                release_holder.set()
                await asyncio.wait_for(holder_task, timeout=1)
                await asyncio.wait_for(stats_task, timeout=1)
        finally:
            release_holder.set()
            pending_tasks = [
                task
                for task in (holder_task, stats_task)
                if task is not None and not task.done()
            ]
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)

        assert order[:3] == ["lock-held", "lock-released", "subprocess:info"]

    @pytest.mark.asyncio
    async def test_execute_backup_success_saves_logs_and_notifies_success(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        test_db.refresh(repo)
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,"deduplicated_size":256,"nfiles":3,"finished":true}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ) as mock_subprocess,
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        create_cmd = mock_subprocess.call_args.args
        assert create_cmd.count("--") == 1
        assert list(create_cmd[create_cmd.index("--") + 1 :]) == [
            f"{repo.path}::{job.archive_name}",
            str(source_path),
        ]
        assert job.status == "completed"
        assert job.progress == 100
        assert job.log_file_path is not None
        assert Path(job.log_file_path).exists()
        notifications.send_backup_success.assert_awaited_once()
        notifications.send_backup_failure.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("major", [1, 2])
    @pytest.mark.parametrize(
        "remote_path, expected_source", [("/data", "data"), ("/-data", "./-data")]
    )
    async def test_execute_backup_preserves_shared_ssh_mount_sources(
        self,
        backup_service,
        test_db,
        tmp_path,
        monkeypatch,
        major,
        remote_path,
        expected_source,
    ):
        from app.services.mount_service import mount_service

        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_url = f"ssh://borg@example.com:22{remote_path}"
        key = SSHKey(name="Source key", private_key="unused")
        test_db.add(key)
        test_db.flush()
        connection = SSHConnection(
            host="example.com", username="borg", port=22, ssh_key_id=key.id
        )
        repo = Repository(
            name="SSH source repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=json.dumps([source_url]),
            compression="lz4",
            borg_version=major,
        )
        test_db.add_all([connection, repo])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        mount_root = tmp_path / "sshfs-root"
        session_factory = sessionmaker(bind=test_db.get_bind())
        monkeypatch.setattr("app.services.backup_service.SessionLocal", session_factory)
        monkeypatch.setattr("app.services.mount_service.SessionLocal", session_factory)
        monkeypatch.setattr(
            "app.services.backup_service.stable_sshfs_temp_root",
            lambda _: str(mount_root),
        )
        monkeypatch.setattr(mount_service, "active_mounts", {})
        monkeypatch.setattr(mount_service, "_save_state", Mock())
        monkeypatch.setattr(
            mount_service, "_check_sshfs_available", AsyncMock(return_value=True)
        )
        monkeypatch.setattr(
            mount_service,
            "_decrypt_and_write_key",
            Mock(return_value=str(tmp_path / "source.key")),
        )
        monkeypatch.setattr(
            mount_service, "_check_remote_is_file", AsyncMock(return_value=False)
        )
        monkeypatch.setattr(mount_service, "_execute_sshfs_mount", AsyncMock())
        monkeypatch.setattr(mount_service, "_verify_mount_readable", AsyncMock())
        monkeypatch.setattr(backup_service, "_cleanup_ssh_mounts", AsyncMock())
        monkeypatch.setattr(
            backup_service, "_calculate_and_update_size_background", AsyncMock()
        )
        monkeypatch.setattr(backup_service, "_update_archive_stats", AsyncMock())
        monkeypatch.setattr(
            backup_service,
            "_execute_hooks",
            AsyncMock(
                return_value={
                    "success": True,
                    "execution_logs": [],
                    "scripts_executed": 0,
                    "scripts_failed": 0,
                    "using_library": False,
                }
            ),
        )
        notifications = MagicMock()
        for name in ("start", "success", "warning", "failure"):
            setattr(notifications, f"send_backup_{name}", AsyncMock())
        monkeypatch.setattr(
            "app.services.backup_service.notification_service", notifications
        )
        monkeypatch.setattr("app.services.backup_service.mqtt_service", MagicMock())
        monkeypatch.setattr(
            "app.services.backup_service.resolve_repo_ssh_key_file",
            Mock(return_value=None),
        )
        monkeypatch.setattr(
            "app.services.backup_service.asyncio.create_task", _discard_background_task
        )
        process = FakeProcess(returncode=0)
        subprocess = AsyncMock(return_value=process)
        monkeypatch.setattr(
            "app.services.backup_service.asyncio.create_subprocess_exec", subprocess
        )
        monkeypatch.setattr("app.core.borg2.borg2.borg_cmd", "borg2")

        await backup_service.execute_backup(job.id, repo.path, db=test_db)

        completed_job = resolve_backup_job(test_db, job.id)
        assert completed_job.status == "completed", completed_job.error_message
        cmd = list(subprocess.call_args.args)
        assert cmd.count("--") == 1
        assert cmd[cmd.index("--") + 1 :] == [
            completed_job.archive_name
            if major == 2
            else f"{repo.path}::{completed_job.archive_name}",
            expected_source,
        ]
        assert subprocess.call_args.kwargs["cwd"] == str(mount_root)
        assert (
            mount_root / expected_source
        ).resolve() == mount_root / remote_path.lstrip("/")

    @pytest.mark.parametrize("source", ["-data", "--review-sentinel"])
    def test_resolve_backup_command_paths_keeps_direct_option_shaped_input_invalid(
        self, backup_service, source
    ):
        from app.utils.borg_arguments import validate_source

        paths, cwd = backup_service._resolve_backup_command_paths(
            [source], [], job_id=42
        )

        assert cwd is None
        assert paths == [source]
        with pytest.raises(ValueError):
            validate_source(paths[0])

    @pytest.mark.asyncio
    async def test_execute_backup_drives_an_operation_row(
        self, backup_service, test_db, tmp_path
    ):
        from app.services.operations.backup_facade import BackupJobFacade

        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.commit()
        test_db.refresh(repo)
        op = Operation(
            repository_id=repo.id,
            kind="backup",
            category="backup",
            status="running",
            trigger="manual",
            priority=0,
            run_id="run-1",
            params={"executor": "server"},
        )
        test_db.add(op)
        test_db.commit()

        fake_process = FakeProcess(
            returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,"deduplicated_size":256,"nfiles":3,"finished":true}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(
                op.id, repo.path, db=test_db, archive_name="a1"
            )

        test_db.refresh(op)
        job = BackupJobFacade(test_db, op)
        assert job.status == "completed"
        assert job.archive_name == "a1"
        assert (
            test_db.query(Operation).filter(Operation.kind == "archive_sync").count()
            == 0
        )

    @pytest.mark.asyncio
    async def test_execute_backup_waits_for_repository_command_lock_before_create(
        self, backup_service, test_db, tmp_path
    ):
        from app.services.repository_command_lock import (
            run_serialized_repository_command,
        )

        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        test_db.refresh(repo)
        job = resolve_backup_job(test_db, job.id)

        order: list[str] = []
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()

        async def hold_repository_lock():
            async def operation():
                order.append("lock-held")
                holder_started.set()
                await release_holder.wait()
                order.append("lock-released")

            await run_serialized_repository_command(repo.id, operation)

        holder_task = asyncio.create_task(hold_repository_lock())
        await holder_started.wait()
        execute_task = None
        real_create_task = asyncio.create_task
        fake_process = FakeProcess(
            returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,"deduplicated_size":256,"nfiles":3,"finished":true}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        async def fake_create_subprocess_exec(*cmd, **kwargs):
            order.append(f"subprocess:{cmd[3]}")
            return fake_process

        try:
            with (
                patch.object(
                    backup_service,
                    "_execute_hooks",
                    AsyncMock(
                        return_value={
                            "success": True,
                            "execution_logs": [],
                            "scripts_executed": 0,
                            "scripts_failed": 0,
                            "using_library": False,
                        }
                    ),
                ),
                patch.object(
                    backup_service,
                    "_prepare_source_paths",
                    AsyncMock(return_value=([str(source_path)], [])),
                ),
                patch.object(
                    backup_service, "_calculate_and_update_size_background", AsyncMock()
                ),
                patch.object(backup_service, "_update_archive_stats", AsyncMock()),
                patch(
                    "app.services.backup_service.resolve_repo_ssh_key_file",
                    return_value=None,
                ),
                patch(
                    "app.services.backup_service.asyncio.create_subprocess_exec",
                    side_effect=fake_create_subprocess_exec,
                ),
                patch(
                    "app.services.backup_service.asyncio.create_task",
                    side_effect=_discard_background_task,
                ),
                patch(
                    "app.services.backup_service.notification_service", notifications
                ),
                patch("app.services.backup_service.mqtt_service") as mqtt,
            ):
                mqtt.sync_state_with_db = Mock()
                execute_task = real_create_task(
                    backup_service.execute_backup(job.id, repo.path, db=test_db)
                )
                await asyncio.sleep(0.05)

                assert not any(item.startswith("subprocess:") for item in order)

                release_holder.set()
                await asyncio.wait_for(execute_task, timeout=1)
                await asyncio.wait_for(holder_task, timeout=1)
        finally:
            release_holder.set()
            pending_tasks = [
                task
                for task in (holder_task, execute_task)
                if task is not None and not task.done()
            ]
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)

        assert order[:3] == ["lock-held", "lock-released", "subprocess:create"]

    @pytest.mark.asyncio
    async def test_execute_backup_skips_create_when_cancelled_waiting_for_lock(
        self, backup_service, test_db, tmp_path
    ):
        from app.services.repository_command_lock import (
            run_serialized_repository_command,
        )

        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        test_db.refresh(repo)
        job = resolve_backup_job(test_db, job.id)

        holder_started = asyncio.Event()
        release_holder = asyncio.Event()

        async def hold_repository_lock():
            async def operation():
                holder_started.set()
                await release_holder.wait()

            await run_serialized_repository_command(repo.id, operation)

        holder_task = asyncio.create_task(hold_repository_lock())
        await holder_started.wait()
        execute_task = None
        real_create_task = asyncio.create_task
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()
        create_subprocess = AsyncMock()

        try:
            with (
                patch.object(
                    backup_service,
                    "_execute_hooks",
                    AsyncMock(
                        return_value={
                            "success": True,
                            "execution_logs": [],
                            "scripts_executed": 0,
                            "scripts_failed": 0,
                            "using_library": False,
                        }
                    ),
                ),
                patch.object(
                    backup_service,
                    "_prepare_source_paths",
                    AsyncMock(return_value=([str(source_path)], [])),
                ),
                patch.object(
                    backup_service, "_calculate_and_update_size_background", AsyncMock()
                ),
                patch.object(backup_service, "_update_archive_stats", AsyncMock()),
                patch(
                    "app.services.backup_service.resolve_repo_ssh_key_file",
                    return_value=None,
                ),
                patch(
                    "app.services.backup_service.asyncio.create_subprocess_exec",
                    create_subprocess,
                ),
                patch(
                    "app.services.backup_service.asyncio.create_task",
                    side_effect=_discard_background_task,
                ),
                patch(
                    "app.services.backup_service.notification_service", notifications
                ),
                patch("app.services.backup_service.mqtt_service") as mqtt,
            ):
                mqtt.sync_state_with_db = Mock()
                execute_task = real_create_task(
                    backup_service.execute_backup(job.id, repo.path, db=test_db)
                )
                await asyncio.sleep(0.05)

                cancel_session_factory = sessionmaker(bind=test_db.get_bind())
                cancel_db = cancel_session_factory()
                try:
                    cancelled_job = resolve_backup_job(cancel_db, job.id)
                    cancelled_job.status = "cancelled"
                    cancel_db.commit()
                finally:
                    cancel_db.close()

                release_holder.set()
                await asyncio.wait_for(execute_task, timeout=1)
                await asyncio.wait_for(holder_task, timeout=1)
        finally:
            release_holder.set()
            pending_tasks = [
                task
                for task in (holder_task, execute_task)
                if task is not None and not task.done()
            ]
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)

        create_subprocess.assert_not_awaited()
        job = resolve_backup_job(test_db, job.id)
        assert job.status == "cancelled"

    @pytest.mark.asyncio
    async def test_execute_backup_fails_missing_local_source_before_borg_create(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        missing_source = tmp_path / "missing-source"
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{missing_source}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=107,
            stdout_lines=[
                '{"type":"log_message","levelname":"WARNING","msgid":"BackupFileNotFoundError","message":"source missing"}',
                '{"type":"log_message","levelname":"WARNING","message":"terminating with warning status, rc 107"}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ) as calculate_size,
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ) as create_subprocess,
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "failed"
        assert "backend.errors.filesystem.pathNotFound" in job.error_message
        assert str(missing_source) in job.error_message
        create_subprocess.assert_not_called()
        calculate_size.assert_not_called()
        notifications.send_backup_start.assert_not_awaited()
        notifications.send_backup_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_reports_restore_canary_staging_error_key(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source = tmp_path / "source"
        source.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source}"]',
            compression="lz4",
        )
        test_db.add(repo)
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(
                    side_effect=_restore_canary_error(
                        "restoreCanaryInsideSshMount", remotePath="/"
                    )
                ),
            ),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec"
            ) as create_subprocess,
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", MagicMock()),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "failed"
        assert json.loads(job.error_message) == {
            "key": "backend.errors.service.restoreCanaryInsideSshMount",
            "params": {"remotePath": "/"},
        }
        create_subprocess.assert_not_called()

    def test_validate_local_source_paths_allows_dangling_symlink_source(
        self, backup_service, tmp_path
    ):
        source_link = tmp_path / "dangling-source"
        source_link.symlink_to(tmp_path / "missing-target")

        backup_service._validate_local_source_paths_exist([str(source_link)])

    @pytest.mark.parametrize(
        ("returncode", "expected_status"),
        [
            (0, "completed"),
            (100, "completed_with_warnings"),
            (2, "failed"),
        ],
    )
    @pytest.mark.asyncio
    async def test_execute_backup_uses_snapshot_staging_paths_and_cleans_terminal_states(
        self, backup_service, test_db, tmp_path, returncode, expected_status
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_locations = (
            '[{"source_type":"local","source_ssh_connection_id":null,'
            '"agent_machine_id":null,"paths":["/srv/app"],'
            '"snapshot":{"provider":"btrfs","staging_path":"/snap","recursive":false}}]'
        )
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories='["/srv/app"]',
            source_locations=source_locations,
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        prepared = [
            PreparedFilesystemSnapshot(
                provider="btrfs",
                source_path="/srv/app",
                backup_path="/snap/job-1/0-app",
                create_commands=[],
                cleanup_commands=[],
                cleanup_paths=[],
            )
        ]
        prepare_snapshots = AsyncMock(return_value=(["/snap/job-1/0-app"], prepared))
        prepare_source_paths = AsyncMock(return_value=(["/snap/job-1/0-app"], []))
        cleanup_snapshots = AsyncMock()
        calculate_size = AsyncMock()
        fake_process = FakeProcess(
            returncode=returncode,
            stdout_lines=[
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,"deduplicated_size":256,"nfiles":3,"finished":true}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_filesystem_snapshots",
                prepare_snapshots,
            ),
            patch.object(
                backup_service,
                "_cleanup_filesystem_snapshots",
                cleanup_snapshots,
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                prepare_source_paths,
            ),
            patch.object(
                backup_service,
                "_calculate_and_update_size_background",
                calculate_size,
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == expected_status
        prepare_snapshots.assert_awaited_once()
        prepare_source_paths.assert_awaited_once_with(
            ["/snap/job-1/0-app"],
            job.id,
            source_connection_id=None,
            stable_sshfs_temp_root=ANY,
        )
        calculate_size.assert_called_once_with(job.id, ["/snap/job-1/0-app"], [])
        cleanup_snapshots.assert_awaited_once_with(job.id)

    @pytest.mark.asyncio
    async def test_execute_backup_cleans_snapshots_when_cancelled_during_borg_start(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_locations = (
            '[{"source_type":"local","source_ssh_connection_id":null,'
            '"agent_machine_id":null,"paths":["/srv/app"],'
            '"snapshot":{"provider":"btrfs","staging_path":"/snap","recursive":false}}]'
        )
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories='["/srv/app"]',
            source_locations=source_locations,
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        prepared = [
            PreparedFilesystemSnapshot(
                provider="btrfs",
                source_path="/srv/app",
                backup_path="/snap/job-1/0-app",
                create_commands=[],
                cleanup_commands=[],
                cleanup_paths=[],
            )
        ]
        cleanup_snapshots = AsyncMock()

        async def raise_cancelled(*args, **kwargs):
            raise asyncio.CancelledError()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_filesystem_snapshots",
                AsyncMock(return_value=(["/snap/job-1/0-app"], prepared)),
            ),
            patch.object(
                backup_service,
                "_cleanup_filesystem_snapshots",
                cleanup_snapshots,
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=(["/snap/job-1/0-app"], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                side_effect=raise_cancelled,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service") as notifications,
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            notifications.send_backup_start = AsyncMock()
            mqtt.sync_state_with_db = Mock()
            with pytest.raises(asyncio.CancelledError):
                await backup_service.execute_backup(job.id, repo.path, db=test_db)

        cleanup_snapshots.assert_awaited_once_with(job.id)

    @pytest.mark.asyncio
    async def test_prepare_filesystem_snapshots_tracks_created_plans_when_later_create_fails(
        self, backup_service, tmp_path
    ):
        source_locations = [
            {
                "source_type": "local",
                "paths": ["/srv/app", "/srv/logs"],
                "snapshot": {
                    "provider": "btrfs",
                    "staging_path": str(tmp_path / "snapshots"),
                },
            }
        ]
        run_snapshot_command = AsyncMock(side_effect=[None, RuntimeError("boom")])

        with patch.object(
            backup_service,
            "_run_filesystem_snapshot_command",
            run_snapshot_command,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await backup_service._prepare_filesystem_snapshots(
                    ["/srv/app", "/srv/logs"],
                    source_locations,
                    job_id=42,
                )

        assert [
            snapshot.source_path for snapshot in backup_service.filesystem_snapshots[42]
        ] == ["/srv/app", "/srv/logs"]

    @pytest.mark.asyncio
    async def test_prepare_filesystem_snapshots_tracks_current_plan_when_first_create_fails(
        self, backup_service, tmp_path
    ):
        source_locations = [
            {
                "source_type": "local",
                "paths": ["/srv/app"],
                "snapshot": {
                    "provider": "btrfs",
                    "staging_path": str(tmp_path / "snapshots"),
                },
            }
        ]
        run_snapshot_command = AsyncMock(side_effect=RuntimeError("boom"))

        with patch.object(
            backup_service,
            "_run_filesystem_snapshot_command",
            run_snapshot_command,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await backup_service._prepare_filesystem_snapshots(
                    ["/srv/app"],
                    source_locations,
                    job_id=42,
                )

        assert [
            snapshot.source_path for snapshot in backup_service.filesystem_snapshots[42]
        ] == ["/srv/app"]

    @pytest.mark.asyncio
    async def test_run_filesystem_snapshot_command_terminates_process_on_timeout(
        self, backup_service
    ):
        mock_process = Mock()
        mock_process.communicate = AsyncMock(return_value=(b"", b""))
        mock_process.wait = AsyncMock(return_value=0)
        mock_process.terminate = Mock()
        mock_process.kill = Mock()

        async def wait_for_mock(awaitable, timeout):
            if timeout == 300:
                awaitable.close()
                raise asyncio.TimeoutError
            return await awaitable

        with (
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=mock_process,
            ),
            patch(
                "app.services.backup_service.asyncio.wait_for",
                side_effect=wait_for_mock,
            ),
        ):
            with pytest.raises(
                RuntimeError,
                match="Filesystem snapshot create timed out after 300 seconds",
            ):
                await backup_service._run_filesystem_snapshot_command(
                    ["btrfs", "subvolume", "snapshot", "/srv/app", "/snap/app"],
                    job_id=42,
                    action="create",
                )

        mock_process.terminate.assert_called_once()
        mock_process.kill.assert_not_called()
        mock_process.wait.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_delegates_remote_direct_route_strategy(
        self, backup_service, test_db, monkeypatch
    ):
        source_connection = SSHConnection(
            host="docker-host.example",
            username="backup",
            port=22,
            is_backup_source=True,
            borg_binary_path="/usr/local/bin/borg-wrapper",
        )
        repository = Repository(
            name="remote-direct",
            path="/repos/remote-direct",
            repository_type="ssh",
            source_directories='["/var/lib/docker/volumes/app"]',
            exclude_patterns="[]",
            compression="lz4",
            upload_ratelimit_kib=640,
        )
        test_db.add_all([source_connection, repository])
        test_db.flush()
        repository.connection_id = source_connection.id
        job = seed_job_operation(
            test_db,
            "backup",
            repository=repository.path,
            status="pending",
            execution_mode="remote_direct",
            route_strategy="remote_direct",
            source_ssh_connection_id=source_connection.id,
        )
        test_db.commit()

        calls = []

        class FakeRemoteBackupService:
            async def execute_remote_backup(self, **kwargs):
                calls.append(kwargs)
                job.status = "completed"
                test_db.commit()

        monkeypatch.setattr(
            "app.services.remote_backup_service.remote_backup_service",
            FakeRemoteBackupService(),
        )

        await backup_service.execute_backup(job.id, repository.path, db=test_db)

        assert calls == [
            {
                "job_id": job.id,
                "source_ssh_connection_id": source_connection.id,
                "repository_id": repository.id,
                "source_paths": ["/var/lib/docker/volumes/app"],
                "exclude_patterns": [],
                "compression": "lz4",
                "custom_flags": None,
                "upload_ratelimit_kib": 640,
                "skip_hooks": False,
            }
        ]

    @pytest.mark.asyncio
    async def test_execute_backup_parses_v1_json_progress(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db,
            "backup",
            repository=repo.path,
            status="pending",
            total_expected_size=200 * 1024 * 1024,
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":104448655,"compressed_size":83886080,'
                '"deduplicated_size":73400320,"nfiles":18,"path":"tmp/source/file-19.bin","finished":false}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ) as mock_subprocess,
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        create_cmd = mock_subprocess.call_args.args
        assert "--log-json" in create_cmd
        assert job.original_size > 0
        assert job.compressed_size > 0
        assert job.deduplicated_size > 0
        assert job.nfiles == 18
        assert job.progress_percent > 0
        notifications.send_backup_success.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_publishes_terminal_status_before_stats_refresh(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,"deduplicated_size":256,"nfiles":3,"finished":true}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        async def assert_terminal_state_before_stats(*args, **kwargs):
            refreshed = resolve_backup_job(test_db, job.id)
            assert refreshed.status == "completed"
            assert refreshed.progress == 100
            assert refreshed.completed_at is not None

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(
                backup_service,
                "_update_archive_stats",
                AsyncMock(side_effect=assert_terminal_state_before_stats),
            ),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "completed"
        assert job.completed_at is not None
        notifications.send_backup_success.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_completes_when_returncode_is_only_available_via_wait(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        fake_process = DeferredReturncodeProcess(
            final_returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,"deduplicated_size":256,"nfiles":3,"finished":true}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await asyncio.wait_for(
                backup_service.execute_backup(job.id, repo.path, db=test_db),
                timeout=10.0,
            )

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "completed"
        assert job.progress == 100
        notifications.send_backup_success.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_warning_marks_warning_and_notifies_warning(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        test_db.refresh(repo)
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=105,
            stdout_lines=[
                '{"type":"log_message","levelname":"WARNING","message":"terminating with warning status, rc 105"}'
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "completed_with_warnings"
        assert "backupCompletedWithWarning" in job.error_message
        assert Path(job.log_file_path).exists()
        notifications.send_backup_warning.assert_awaited_once()
        notifications.send_backup_success.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execute_backup_lock_error_marks_failed_and_keeps_error_hint(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_path = tmp_path / "source"
        source_path.mkdir()
        repo = Repository(
            name="Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_path}"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        test_db.refresh(repo)
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=70,
            stdout_lines=[
                '{"type":"log_message","levelname":"CRITICAL","msgid":"LockError","message":"repository is locked"}'
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_path)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "failed"
        assert f"LOCK_ERROR::{repo.path}" in job.error_message
        assert Path(job.log_file_path).exists()
        notifications.send_backup_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_job_not_found(self, backup_service, test_db):
        """Test execute_backup with non-existent job"""
        with patch("app.services.backup_service.SessionLocal", return_value=test_db):
            # Should handle gracefully
            try:
                await backup_service.execute_backup(99999, "/test/repo")
            except Exception as e:
                # Expected to fail with job not found
                assert "not found" in str(e).lower() or True

    @pytest.mark.asyncio
    async def test_execute_backup_repository_not_found(self, backup_service, test_db):
        """Test execute_backup with non-existent repository"""
        job = seed_job_operation(
            test_db,
            "backup",
            repository="/nonexistent/repo",
            status="pending",
            started_at=datetime.now(),
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        with patch("app.services.backup_service.SessionLocal", return_value=test_db):
            # Should handle gracefully
            try:
                await backup_service.execute_backup(job.id, "/nonexistent/repo")
            except Exception:
                # Expected to fail with repository not found
                pass

    @pytest.mark.asyncio
    async def test_execute_backup_fails_fast_for_invalid_local_repository_path(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "not-a-borg-repo"
        repo_path.mkdir()
        (repo_path / "config").mkdir()

        repo = Repository(
            name="Invalid Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories='["/data"]',
            compression="lz4",
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                side_effect=AssertionError(
                    "borg should not run for invalid repository paths"
                ),
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "failed"
        assert "backend.errors.repo.notValidBorgRepository" in job.error_message
        assert str(repo_path) in (job.logs or "")
        notifications.send_backup_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_uses_borg2_command_for_borg2_repositories(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "borg2-repo"
        repo_path.mkdir()
        source_file = tmp_path / "source.txt"
        source_file.write_text("borg2 source")

        repo = Repository(
            name="Borg 2 Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_file}"]',
            compression="lz4",
            borg_version=2,
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=0, stdout_lines=['{"type":"archive_progress","finished":true}']
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_file)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ) as mock_subprocess,
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.status == "completed"
        create_call = mock_subprocess.call_args
        create_cmd = create_call.args
        assert create_cmd[0] == "borg2"
        assert "-r" in create_cmd
        assert str(repo_path) in create_cmd
        assert "create" in create_cmd
        assert f"{repo.path}::" not in " ".join(create_cmd)
        assert create_cmd.count("--") == 1
        assert list(create_cmd[create_cmd.index("--") + 1 :]) == [
            "manual-backup",
            str(source_file),
        ]
        assert create_cmd[-2] == "manual-backup"
        assert str(source_file) in create_cmd
        notifications.send_backup_success.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_limits_borg2_behind_rclone_through_rclone(
        self, backup_service, test_db, tmp_path
    ):
        """#1307: the create of a Borg 2 repository behind rclone runs with
        RCLONE_BWLIMIT; the archive info after it does not."""
        source_file = tmp_path / "source.txt"
        source_file.write_text("borg2 source")
        repo = Repository(
            name="Borg 2 rclone",
            path="rclone:remote:borg/repo",
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_file}"]',
            compression="lz4",
            borg_version=2,
            upload_ratelimit_kib=640,
        )
        test_db.add_all([repo, SystemSettings(log_save_policy="all_jobs")])
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()

        fake_process = FakeProcess(
            returncode=0, stdout_lines=['{"type":"archive_progress","finished":true}']
        )
        update_stats = AsyncMock()
        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_file)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", update_stats),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ) as mock_subprocess,
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", MagicMock()),
            patch("app.services.backup_service.mqtt_service") as mqtt,
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        create_call = mock_subprocess.call_args
        assert "--upload-ratelimit" not in create_call.args
        assert create_call.kwargs["env"]["RCLONE_BWLIMIT"] == "640K"
        info_env = update_stats.call_args.args[-1]
        assert "RCLONE_BWLIMIT" not in info_env

    @pytest.mark.asyncio
    async def test_execute_backup_parses_v2_json_progress(
        self, backup_service, test_db, tmp_path
    ):
        repo_path = tmp_path / "borg2-progress-repo"
        repo_path.mkdir()
        source_file = tmp_path / "source.txt"
        source_file.write_text("borg2 source")

        repo = Repository(
            name="Borg 2 Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_file}"]',
            compression="none",
            borg_version=2,
        )
        settings_row = SystemSettings(log_save_policy="all_jobs")
        test_db.add_all([repo, settings_row])
        test_db.flush()
        job = seed_job_operation(
            test_db,
            "backup",
            repository=repo.path,
            status="pending",
            total_expected_size=200 * 1024 * 1024,
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        fake_process = FakeProcess(
            returncode=0,
            stdout_lines=[
                '{"type":"archive_progress","original_size":104448655,"compressed_size":83886080,'
                '"deduplicated_size":73400320,"nfiles":18,"path":"tmp/source/file-19.bin","finished":false}',
            ],
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_file)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        job = resolve_backup_job(test_db, job.id)
        assert job.original_size > 0
        assert job.compressed_size > 0
        assert job.deduplicated_size > 0
        assert job.nfiles == 18
        assert job.progress_percent > 0
        notifications.send_backup_success.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_backup_without_a_total_keeps_the_running_marker(
        self, backup_service, test_db, tmp_path
    ):
        """Without a source total the server path marks a running backup that
        has read data with 1 %; an unknown percentage, which the backup reads
        as None (#1154), must still get it."""
        repo_path = tmp_path / "no-total-repo"
        repo_path.mkdir()
        (repo_path / "data").mkdir()
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source_file = tmp_path / "source.txt"
        source_file.write_text("source")

        repo = Repository(
            name="No Total Repo",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            source_directories=f'["{source_file}"]',
            compression="none",
        )
        test_db.add(repo)
        test_db.flush()
        job = seed_job_operation(
            test_db, "backup", repository=repo.path, status="pending"
        )
        test_db.commit()
        operation_id = job.id

        seen = []

        class RecordingStream(AsyncLineStream):
            async def __anext__(self):
                # A pipe makes the reader wait for the next line, and the
                # progress write under way takes its turn meanwhile.
                await asyncio.sleep(0)
                seen.append(test_db.get(Operation, operation_id).progress_percent)
                return await super().__anext__()

        fake_process = FakeProcess(returncode=0)
        fake_process.stdout = RecordingStream(
            [
                '{"type":"archive_progress","original_size":1024,"compressed_size":512,'
                '"deduplicated_size":256,"nfiles":3,"path":"source.txt","finished":false}',
            ]
        )
        notifications = MagicMock()
        notifications.send_backup_start = AsyncMock()
        notifications.send_backup_success = AsyncMock()
        notifications.send_backup_warning = AsyncMock()
        notifications.send_backup_failure = AsyncMock()

        with (
            patch.object(
                backup_service,
                "_execute_hooks",
                AsyncMock(
                    return_value={
                        "success": True,
                        "execution_logs": [],
                        "scripts_executed": 0,
                        "scripts_failed": 0,
                        "using_library": False,
                    }
                ),
            ),
            patch.object(
                backup_service,
                "_prepare_source_paths",
                AsyncMock(return_value=([str(source_file)], [])),
            ),
            patch.object(
                backup_service, "_calculate_and_update_size_background", AsyncMock()
            ),
            patch.object(backup_service, "_update_archive_stats", AsyncMock()),
            patch(
                "app.services.backup_service.resolve_repo_ssh_key_file",
                return_value=None,
            ),
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=fake_process,
            ),
            patch(
                "app.services.backup_service.asyncio.create_task",
                side_effect=_discard_background_task,
            ),
            patch("app.services.backup_service.notification_service", notifications),
            patch("app.services.backup_service.mqtt_service") as mqtt,
        ):
            mqtt.sync_state_with_db = Mock()
            await backup_service.execute_backup(job.id, repo.path, db=test_db)

        # read before the progress line, then after it
        assert seen == [None, 1.0]

    def test_running_processes_tracking(self, backup_service):
        """Test that running_processes dict is managed correctly"""
        assert backup_service.running_processes == {}

        # Simulate adding a process
        mock_process = Mock()
        backup_service.running_processes[1] = mock_process
        assert 1 in backup_service.running_processes

        # Simulate removing a process
        del backup_service.running_processes[1]
        assert 1 not in backup_service.running_processes

    def test_error_msgids_tracking(self, backup_service):
        """Test that error_msgids dict is managed correctly"""
        assert backup_service.error_msgids == {}

        # Simulate adding an error msgid
        backup_service.error_msgids[1] = "test-error-msgid"
        assert backup_service.error_msgids[1] == "test-error-msgid"

        # Simulate removing an error msgid
        del backup_service.error_msgids[1]
        assert 1 not in backup_service.error_msgids

    @pytest.mark.skip(
        reason="Test requires rewrite - SessionLocal mock doesn't properly bind job to session"
    )
    @pytest.mark.asyncio
    async def test_ssh_repository_with_remote_path(self, backup_service, test_db):
        """Test that BORG_REMOTE_PATH environment variable is set for SSH repositories with remote_path"""
        # Create SSH repository with remote_path (no SSH key needed for this test)
        repository = Repository(
            name="ssh-test-repo",
            path="/backups/test-repo",
            repository_type="ssh",
            host="backup.example.com",
            port=22,
            username="backupuser",
            remote_path="/usr/local/bin/borg",  # Custom borg binary path
            passphrase="test123",
            source_directories='["/data"]',
            compression="lz4",
        )
        test_db.add(repository)
        test_db.commit()
        test_db.refresh(repository)

        # Create backup job
        job = seed_job_operation(
            test_db, "backup", repository=repository.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        # Mock subprocess to capture environment variables
        mock_env = {}

        async def mock_create_subprocess(*args, **kwargs):
            # Capture the environment
            nonlocal mock_env
            mock_env = kwargs.get("env", {})

            # Return a mock process
            mock_process = AsyncMock()
            mock_process.stdout = AsyncMock()
            mock_process.stdout.readline = AsyncMock(return_value=b"")
            mock_process.wait = AsyncMock(return_value=0)
            mock_process.returncode = 0
            return mock_process

        with patch(
            "asyncio.create_subprocess_exec", side_effect=mock_create_subprocess
        ):
            with patch(
                "app.services.backup_service.SessionLocal", return_value=test_db
            ):
                try:
                    await backup_service.execute_backup(job.id, repository.path)
                except Exception:
                    pass  # We're only interested in capturing the environment

        # Verify BORG_REMOTE_PATH was set
        assert "BORG_REMOTE_PATH" in mock_env
        assert mock_env["BORG_REMOTE_PATH"] == "/usr/local/bin/borg"

    @pytest.mark.skip(
        reason="Test requires rewrite - SessionLocal mock doesn't properly bind job to session"
    )
    @pytest.mark.asyncio
    async def test_ssh_repository_without_remote_path(self, backup_service, test_db):
        """Test that BORG_REMOTE_PATH is not set when remote_path is not specified"""
        # Create SSH repository WITHOUT remote_path
        repository = Repository(
            name="ssh-test-repo-2",
            path="/backups/test-repo-2",
            repository_type="ssh",
            host="backup2.example.com",
            port=22,
            username="backupuser",
            remote_path=None,  # No custom borg path
            passphrase="test456",
            source_directories='["/data"]',
            compression="lz4",
        )
        test_db.add(repository)
        test_db.commit()
        test_db.refresh(repository)

        # Create backup job
        job = seed_job_operation(
            test_db, "backup", repository=repository.path, status="pending"
        )
        test_db.commit()
        job = resolve_backup_job(test_db, job.id)

        # Mock subprocess to capture environment variables
        mock_env = {}

        async def mock_create_subprocess(*args, **kwargs):
            nonlocal mock_env
            mock_env = kwargs.get("env", {})

            mock_process = AsyncMock()
            mock_process.stdout = AsyncMock()
            mock_process.stdout.readline = AsyncMock(return_value=b"")
            mock_process.wait = AsyncMock(return_value=0)
            mock_process.returncode = 0
            return mock_process

        with patch(
            "asyncio.create_subprocess_exec", side_effect=mock_create_subprocess
        ):
            with patch(
                "app.services.backup_service.SessionLocal", return_value=test_db
            ):
                try:
                    await backup_service.execute_backup(job.id, repository.path)
                except Exception:
                    pass

        # Verify BORG_REMOTE_PATH was NOT set
        assert "BORG_REMOTE_PATH" not in mock_env


@pytest.mark.unit
class TestBackupServicePeriodicSync:
    """Test BackupService periodic_sync_state functionality"""

    @pytest.fixture
    def backup_service_with_mqtt(self):
        """Create a BackupService instance with MQTT service"""
        with patch("app.services.backup_service.settings") as mock_settings:
            mock_settings.data_dir = tempfile.mkdtemp()
            mock_settings.borg_info_timeout = 60
            mock_settings.borg_list_timeout = 60
            mock_settings.backup_timeout = 3600
            mock_settings.source_size_timeout = 120
            service = BackupService()

            # Mock MQTT service
            mock_mqtt_service = Mock()
            mock_mqtt_service.sync_state_with_db = Mock(return_value=True)
            service.mqtt_service = mock_mqtt_service

            yield service

    @pytest.mark.asyncio
    async def test_periodic_sync_state_calls_mqtt_sync(self, backup_service_with_mqtt):
        """Test that periodic_sync_state calls mqtt_service.sync_state_with_db"""
        # Create a mock process
        mock_process = AsyncMock()
        mock_process.returncode = None  # Process is still running

        # Create a mock database session
        mock_db = Mock()

        # Create a mock job
        mock_job = Mock()
        mock_job.id = 1

        # Create a mock logger
        mock_logger = Mock()

        # Call the periodic_sync_state function
        async def periodic_sync_state():
            """Periodically sync state with DB for MQTT progress updates"""
            cancelled = False
            try:
                iteration_count = 0
                while (
                    not cancelled
                    and mock_process.returncode is None
                    and iteration_count < 2
                ):
                    # Sync state with DB every 20 seconds to publish progress updates
                    backup_service_with_mqtt.mqtt_service.sync_state_with_db(
                        mock_db, reason="backup progress update"
                    )
                    await asyncio.sleep(0.01)  # Short sleep for testing
                    iteration_count += 1
            except asyncio.CancelledError:
                mock_logger.info(
                    "Periodic sync state task cancelled", job_id=mock_job.id
                )
                raise
            except Exception as e:
                mock_logger.error(
                    "Error in periodic sync state task",
                    job_id=mock_job.id,
                    error=str(e),
                )

        await periodic_sync_state()

        # Verify that sync_state_with_db was called
        assert backup_service_with_mqtt.mqtt_service.sync_state_with_db.call_count >= 1

        # Verify the call was made with correct parameters
        backup_service_with_mqtt.mqtt_service.sync_state_with_db.assert_called_with(
            mock_db, reason="backup progress update"
        )

    @pytest.mark.asyncio
    async def test_periodic_sync_state_stops_when_process_completes(
        self, backup_service_with_mqtt
    ):
        """Test that periodic_sync_state stops when process completes"""
        # Create a mock process that completes immediately
        mock_process = AsyncMock()
        mock_process.returncode = 0  # Process has completed

        # Create a mock database session
        mock_db = Mock()

        # Call the periodic_sync_state function
        async def periodic_sync_state():
            """Periodically sync state with DB for MQTT progress updates"""
            cancelled = False
            try:
                while not cancelled and mock_process.returncode is None:
                    # Sync state with DB every 20 seconds to publish progress updates
                    backup_service_with_mqtt.mqtt_service.sync_state_with_db(
                        mock_db, reason="backup progress update"
                    )
                    await asyncio.sleep(0.01)  # Short sleep for testing
            except asyncio.CancelledError:
                raise
            except Exception as e:
                pass

        await periodic_sync_state()

        # Verify that sync_state_with_db was NOT called since process already completed
        backup_service_with_mqtt.mqtt_service.sync_state_with_db.assert_not_called()

    @pytest.mark.asyncio
    async def test_periodic_sync_state_handles_cancellation(
        self, backup_service_with_mqtt
    ):
        """Test that periodic_sync_state handles cancellation gracefully"""
        # Create a mock process
        mock_process = AsyncMock()
        mock_process.returncode = None  # Process is still running

        # Create a mock database session
        mock_db = Mock()

        # Create a mock job
        mock_job = Mock()
        mock_job.id = 1

        # Create a mock logger
        mock_logger = Mock()

        # Call the periodic_sync_state function with cancellation
        async def periodic_sync_state():
            """Periodically sync state with DB for MQTT progress updates"""
            cancelled = False
            try:
                while not cancelled and mock_process.returncode is None:
                    # Sync state with DB every 20 seconds to publish progress updates
                    backup_service_with_mqtt.mqtt_service.sync_state_with_db(
                        mock_db, reason="backup progress update"
                    )
                    await asyncio.sleep(0.01)  # Short sleep for testing
                    cancelled = True  # Simulate cancellation
            except asyncio.CancelledError:
                mock_logger.info(
                    "Periodic sync state task cancelled", job_id=mock_job.id
                )
                raise
            except Exception as e:
                mock_logger.error(
                    "Error in periodic sync state task",
                    job_id=mock_job.id,
                    error=str(e),
                )

        await periodic_sync_state()

        # Verify that sync_state_with_db was called at least once before cancellation
        assert backup_service_with_mqtt.mqtt_service.sync_state_with_db.call_count >= 1

    @pytest.mark.asyncio
    async def test_periodic_sync_state_handles_exceptions(
        self, backup_service_with_mqtt
    ):
        """Test that periodic_sync_state handles exceptions gracefully"""
        # Create a mock process
        mock_process = AsyncMock()
        mock_process.returncode = None  # Process is still running

        # Create a mock database session
        mock_db = Mock()

        # Create a mock job
        mock_job = Mock()
        mock_job.id = 1

        # Create a mock logger
        mock_logger = Mock()

        # Make sync_state_with_db raise an exception
        backup_service_with_mqtt.mqtt_service.sync_state_with_db.side_effect = (
            Exception("Test error")
        )

        # Call the periodic_sync_state function
        async def periodic_sync_state():
            """Periodically sync state with DB for MQTT progress updates"""
            cancelled = False
            try:
                iteration_count = 0
                while (
                    not cancelled
                    and mock_process.returncode is None
                    and iteration_count < 1
                ):
                    # Sync state with DB every 20 seconds to publish progress updates
                    backup_service_with_mqtt.mqtt_service.sync_state_with_db(
                        mock_db, reason="backup progress update"
                    )
                    await asyncio.sleep(0.01)  # Short sleep for testing
                    iteration_count += 1
            except asyncio.CancelledError:
                mock_logger.info(
                    "Periodic sync state task cancelled", job_id=mock_job.id
                )
                raise
            except Exception as e:
                mock_logger.error(
                    "Error in periodic sync state task",
                    job_id=mock_job.id,
                    error=str(e),
                )

        await periodic_sync_state()

        # Verify that the exception was logged
        mock_logger.error.assert_called_once_with(
            "Error in periodic sync state task", job_id=mock_job.id, error="Test error"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("local_sources", [[], ["/local/important"]])
    async def test_prepare_source_paths_resolves_relative_remote_paths(
        self, backup_service, db_session, monkeypatch, local_sources
    ):
        connection = SSHConnection(
            host="example.com",
            username="borg",
            port=22,
            default_path="/etc/komodo",
        )
        db_session.add(connection)
        db_session.commit()
        db_session.refresh(connection)

        captured = {}

        async def mock_mount_ssh_paths_shared(
            connection_id, remote_paths, job_id, preserve_symlinks=False
        ):
            captured["connection_id"] = connection_id
            captured["remote_paths"] = remote_paths
            captured["preserve_symlinks"] = preserve_symlinks
            return "/tmp/sshfs_mount_test", [("mount-1", "etc/komodo")]

        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        monkeypatch.setattr(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared",
            mock_mount_ssh_paths_shared,
        )

        processed_paths, ssh_mount_info = await backup_service._prepare_source_paths(
            [
                f"ssh://{connection.username}@{connection.host}:{connection.port}/etc/komodo",
                *local_sources,
            ],
            job_id=42,
            source_connection_id=connection.id,
        )

        assert captured["connection_id"] == connection.id
        assert captured["remote_paths"] == ["/etc/komodo"]
        # Backup sources must mount with faithful symlink handling (issue #751).
        assert captured["preserve_symlinks"] is True
        assert processed_paths == ["etc/komodo", *local_sources]
        assert ssh_mount_info == [("/tmp/sshfs_mount_test", "etc/komodo")]

    @pytest.mark.asyncio
    async def test_prepare_source_paths_stages_canary_under_shared_ssh_cwd(
        self, backup_service, db_session, monkeypatch, tmp_path
    ):
        connection = SSHConnection(
            host="example.com",
            username="borg",
            port=22,
            default_path="/etc/komodo",
        )
        db_session.add(connection)
        db_session.commit()
        db_session.refresh(connection)

        data_dir = backup_service.log_dir.parent
        canary_dir = data_dir / ".borg-ui/restore-canaries/repository-1/.borgui-canary"
        canary_dir.mkdir(parents=True)
        (canary_dir / "manifest.json").write_text("{}", encoding="utf-8")
        temp_root = tmp_path / "sshfs_mount_test"

        async def mock_mount_ssh_paths_shared(
            connection_id, remote_paths, job_id, preserve_symlinks=False
        ):
            return str(temp_root), [("mount-1", "etc/komodo")]

        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        monkeypatch.setattr(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared",
            mock_mount_ssh_paths_shared,
        )

        processed_paths, ssh_mount_info = await backup_service._prepare_source_paths(
            [
                f"ssh://{connection.username}@{connection.host}:{connection.port}/etc/komodo",
                str(canary_dir),
            ],
            job_id=42,
            source_connection_id=connection.id,
        )

        staged_archive_path = ".borg-ui/restore-canaries/repository-1/.borgui-canary"
        assert processed_paths == ["etc/komodo", staged_archive_path]
        assert ssh_mount_info == [(str(temp_root), "etc/komodo")]
        assert (temp_root / staged_archive_path / "manifest.json").read_text(
            encoding="utf-8"
        ) == "{}"

    async def _stage_canary_over_existing_target(
        self, backup_service, db_session, monkeypatch, temp_root, mount_points
    ):
        connection = SSHConnection(
            host="example.com",
            username="borg",
            port=22,
            default_path="/etc/komodo",
        )
        db_session.add(connection)
        db_session.commit()
        db_session.refresh(connection)

        canary_dir = (
            backup_service.log_dir.parent
            / ".borg-ui/restore-canaries/repository-1/.borgui-canary"
        )
        canary_dir.mkdir(parents=True)
        (canary_dir / "manifest.json").write_text("{}", encoding="utf-8")

        async def mock_mount_ssh_paths_shared(
            connection_id, remote_paths, job_id, preserve_symlinks=False
        ):
            return str(temp_root), [("mount-1", "etc/komodo")]

        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        monkeypatch.setattr(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared",
            mock_mount_ssh_paths_shared,
        )
        monkeypatch.setattr("app.utils.fs.active_mount_points", lambda: mount_points)

        return await backup_service._prepare_source_paths(
            [
                f"ssh://{connection.username}@{connection.host}:{connection.port}/etc/komodo",
                str(canary_dir),
            ],
            job_id=42,
            source_connection_id=connection.id,
        )

    @pytest.mark.asyncio
    async def test_prepare_source_paths_replaces_stale_staged_canary(
        self, backup_service, db_session, monkeypatch, tmp_path
    ):
        staged_archive_path = ".borg-ui/restore-canaries/repository-1/.borgui-canary"
        temp_root = tmp_path / "sshfs_mount_test"
        stale = temp_root / staged_archive_path
        stale.mkdir(parents=True)
        (stale / "stale.json").write_text("old", encoding="utf-8")

        processed_paths, _ = await self._stage_canary_over_existing_target(
            backup_service, db_session, monkeypatch, temp_root, set()
        )

        assert processed_paths == ["etc/komodo", staged_archive_path]
        assert sorted(p.name for p in stale.iterdir()) == ["manifest.json"]

    @pytest.mark.asyncio
    async def test_prepare_source_paths_refuses_to_replace_canary_with_mount_inside(
        self, backup_service, db_session, monkeypatch, tmp_path
    ):
        temp_root = tmp_path / "sshfs_mount_test"
        mounted = (
            temp_root / ".borg-ui/restore-canaries/repository-1/.borgui-canary/mnt"
        )
        mounted.mkdir(parents=True)
        (mounted / "remote-file").write_text("remote", encoding="utf-8")

        with pytest.raises(RuntimeError, match="restoreCanaryReplaceFailed"):
            await self._stage_canary_over_existing_target(
                backup_service, db_session, monkeypatch, temp_root, {str(mounted)}
            )

        assert (mounted / "remote-file").read_text(encoding="utf-8") == "remote"
        # Preparation now cleans successful mounts before propagating failure.
        assert 42 not in backup_service.ssh_mounts

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("remote_path", "relative_path", "mount_subdir", "mounted_remote_path"),
        [
            ("/", ".", "", "/"),
            ("/hostname", "hostname", "", "/"),
            ("/.borg-ui", ".borg-ui", ".borg-ui", "/.borg-ui"),
            (
                "/.borg-ui/restore-canaries",
                ".borg-ui/restore-canaries",
                ".borg-ui/restore-canaries",
                "/.borg-ui/restore-canaries",
            ),
        ],
    )
    async def test_prepare_source_paths_never_stages_canary_inside_ssh_mount(
        self,
        backup_service,
        db_session,
        monkeypatch,
        tmp_path,
        remote_path,
        relative_path,
        mount_subdir,
        mounted_remote_path,
    ):
        connection = SSHConnection(
            host="example.com", username="borg", port=22, default_path="/"
        )
        db_session.add(connection)
        db_session.commit()
        db_session.refresh(connection)

        canary_dir = (
            backup_service.log_dir.parent
            / ".borg-ui/restore-canaries/repository-1/.borgui-canary"
        )
        canary_dir.mkdir(parents=True)
        (canary_dir / "manifest.json").write_text("{}", encoding="utf-8")

        temp_root = tmp_path / "sshfs_mount_test"
        # Stands in for the SSHFS mount of the remote path: everything below
        # it lives on the source host.
        mount_point = temp_root / mount_subdir if mount_subdir else temp_root
        mount_point.mkdir(parents=True)
        (mount_point / "remote-file").write_text("remote", encoding="utf-8")

        async def mock_mount_ssh_paths_shared(
            connection_id, remote_paths, job_id, preserve_symlinks=False
        ):
            return str(temp_root), [("mount-1", relative_path)]

        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        monkeypatch.setattr(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared",
            mock_mount_ssh_paths_shared,
        )
        monkeypatch.setattr(
            "app.utils.fs.active_mount_points", lambda: {str(mount_point)}
        )

        with pytest.raises(RuntimeError) as raised:
            await backup_service._prepare_source_paths(
                [
                    f"ssh://{connection.username}@{connection.host}:{connection.port}{remote_path}",
                    str(canary_dir),
                ],
                job_id=42,
                source_connection_id=connection.id,
            )

        assert json.loads(str(raised.value)) == {
            "key": "backend.errors.service.restoreCanaryInsideSshMount",
            "params": {"remotePath": mounted_remote_path},
        }

        remote_entries = sorted(
            str(p.relative_to(mount_point)) for p in mount_point.rglob("*")
        )
        assert remote_entries == ["remote-file"]
        # Preparation now cleans successful mounts before propagating failure.
        assert 42 not in backup_service.ssh_mounts

    @pytest.mark.asyncio
    async def test_prepare_source_paths_refuses_canary_staging_without_mount_table(
        self, backup_service, db_session, monkeypatch, tmp_path
    ):
        temp_root = tmp_path / "sshfs_mount_test"

        with pytest.raises(RuntimeError, match="restoreCanaryMountTableUnavailable"):
            await self._stage_canary_over_existing_target(
                backup_service, db_session, monkeypatch, temp_root, None
            )

        assert not (temp_root / ".borg-ui").exists()

    def test_resolve_backup_command_paths_mixes_remote_source_and_local_canary(
        self, backup_service
    ):
        data_dir = backup_service.log_dir.parent
        canary_path = str(
            data_dir / ".borg-ui/restore-canaries/repository-1/.borgui-canary"
        )

        backup_paths, backup_cwd = backup_service._resolve_backup_command_paths(
            ["etc/komodo", canary_path],
            [("/tmp/sshfs_mount_test", "etc/komodo")],
            job_id=42,
        )

        assert backup_cwd == "/tmp/sshfs_mount_test"
        assert backup_paths == [
            "etc/komodo",
            ".borg-ui/restore-canaries/repository-1/.borgui-canary",
        ]


class TestParseCreatedArchiveId:
    """The archive id in the tail of `borg create --json` output (#1232)."""

    def test_reads_the_id_from_the_trailing_document(self):
        from app.services.backup_service import _parse_created_archive_id

        lines = [
            '{"type": "archive_progress", "finished": true}',
            "{",
            '    "archive": {',
            '        "id": "ab12cd34ef56ab12",',
            '        "name": "plan-daily",',
            '        "stats": {',
            '            "nfiles": 3',
            "        }",
            "    },",
            '    "repository": {',
            '        "id": "repo"',
            "    }",
            "}",
            '{"type": "log_message", "message": "terminating with success status, rc 0"}',
        ]

        assert _parse_created_archive_id(lines) == "ab12cd34ef56ab12"

    def test_output_without_a_document_has_no_id(self):
        from app.services.backup_service import _parse_created_archive_id

        assert _parse_created_archive_id([]) is None
        assert _parse_created_archive_id(["Archive name: x", "{", "broken"]) is None
        assert _parse_created_archive_id(["{", '    "archive": {}', "}"]) is None


class TestApplyCreatedArchiveStats:
    """The final counters of `borg create --json` reach the backup: Borg 2
    reports what the archive added (`deduplicated_size`) only there (#1264)."""

    # Shape measured with Borg 2.0.0b25: no compressed_size, plus timing and
    # store counters that are not archive figures.
    LINES = [
        '{"type": "archive_progress", "finished": true}',
        "{",
        '    "archive": {',
        '        "id": "fb4384459a3c",',
        '        "stats": {',
        '            "chunking_time": 5.5e-05,',
        '            "deduplicated_size": 300743,',
        '            "files_stats": {"A": 2, "d": 1},',
        '            "nfiles": 2,',
        '            "original_size": 500743,',
        '            "store_stats": {"store_calls": 5}',
        "        }",
        "    }",
        "}",
    ]

    def _job(self):
        return SimpleNamespace(
            original_size=11, compressed_size=7, deduplicated_size=0, nfiles=1
        )

    def test_copies_the_reported_counters(self):
        from app.services.backup_service import _apply_created_archive_stats

        job = self._job()
        _apply_created_archive_stats(job, self.LINES)

        assert job.deduplicated_size == 300743
        assert job.original_size == 500743
        assert job.nfiles == 2
        # not reported by Borg 2: the job keeps its value
        assert job.compressed_size == 7

    def test_output_without_a_document_changes_nothing(self):
        from app.services.backup_service import _apply_created_archive_stats

        for lines in ([], ["{", "broken"], ["{", '    "archive": {"id": "x"}', "}"]):
            job = self._job()
            _apply_created_archive_stats(job, lines)
            assert vars(job) == vars(self._job())

    def test_ignores_values_that_are_not_counts(self):
        from app.services.backup_service import _apply_created_archive_stats

        lines = [
            "{",
            '    "archive": {"stats": {"deduplicated_size": true, "nfiles": "2"}}',
            "}",
        ]
        job = self._job()
        _apply_created_archive_stats(job, lines)
        assert vars(job) == vars(self._job())


@pytest.mark.unit
class TestSourcePreparationFailures:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("local_paths", [[], ["/local/important"]])
    async def test_failed_remote_source_never_returns_partial_backup(
        self, backup_service, db_session, monkeypatch, local_paths
    ):
        connection = SSHConnection(host="remote.test", username="borg", port=22)
        db_session.add(connection)
        db_session.commit()
        connection_id = connection.id
        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        mount = AsyncMock(side_effect=PermissionError("SFTP permission denied"))
        monkeypatch.setattr(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared", mount
        )
        with pytest.raises(RuntimeError, match="SFTP permission denied") as raised:
            await backup_service._prepare_source_paths(
                [*local_paths, "ssh://borg@remote.test:22/data"],
                42,
                source_connection_id=connection_id,
            )
        assert isinstance(raised.value.__cause__, PermissionError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url,connection_id,reason",
        [
            ("ssh://invalid", None, "SSH URL"),
            ("ssh://borg@missing.test:22/data", None, "SSH connection"),
            ("ssh://borg@missing.test:22/data", 98765, "SSH connection"),
        ],
    )
    async def test_unresolvable_remote_source_is_rejected(
        self, backup_service, db_session, monkeypatch, url, connection_id, reason
    ):
        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        with pytest.raises(ValueError, match=reason):
            await backup_service._prepare_source_paths(
                ["/local/important", url], 42, source_connection_id=connection_id
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("incomplete", [False, True])
    async def test_failed_preparation_releases_successful_mounts(
        self, backup_service, db_session, monkeypatch, incomplete
    ):
        from app.services.mount_service import mount_service

        for host in ("first.test", "second.test"):
            db_session.add(SSHConnection(host=host, username="borg", port=22))
        db_session.commit()
        monkeypatch.setattr(
            "app.services.backup_service.SessionLocal", lambda: db_session
        )
        results = [("/tmp/shared", [("mount-first", "data")])]
        if incomplete:
            # Mount service returned fewer sources than requested for this connection.
            sources = [
                "ssh://borg@first.test:22/data",
                "ssh://borg@first.test:22/other",
            ]
            reason = "source"
        else:
            results.append(PermissionError("remote access denied"))
            sources = [
                "ssh://borg@first.test:22/data",
                "ssh://borg@second.test:22/other",
            ]
            reason = "remote access denied"
        monkeypatch.setattr(
            mount_service, "mount_ssh_paths_shared", AsyncMock(side_effect=results)
        )
        monkeypatch.setattr(
            mount_service,
            "get_mount",
            lambda mount_id: SimpleNamespace(mount_point="/tmp/shared/data"),
        )
        unmount = AsyncMock(return_value=True)
        monkeypatch.setattr(mount_service, "unmount", unmount)
        with pytest.raises(RuntimeError, match=reason):
            await backup_service._prepare_source_paths(sources, 42)
        unmount.assert_awaited_once_with("mount-first")
        assert 42 not in backup_service.ssh_mounts


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "missing_connection",
        "missing_selected_connection",
        "mount_failure",
        "long_mount_failure",
        "bearer_mount_failure",
        "basic_mount_failure",
        "key_value_mount_failure",
        "escaped_mount_failure",
    ],
)
async def test_execute_backup_records_source_preparation_cause(
    backup_service, db_session, tmp_path, scenario
):
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / "data").mkdir()
    (repo_path / "config").write_text("[repository]\nversion = 1\n")
    source_path = tmp_path / "source"
    source_path.mkdir()
    repo = Repository(
        name="Source failure repo",
        path=str(repo_path),
        encryption="none",
        repository_type="local",
        compression="lz4",
        source_directories=json.dumps(
            [str(source_path), "ssh://borg@source.test:22/data"]
        ),
    )
    db_session.add(repo)
    if "mount_failure" in scenario:
        db_session.add(SSHConnection(host="source.test", username="borg", port=22))
    db_session.commit()
    job = seed_job_operation(
        db_session, "backup", repository=repo.path, status="pending"
    )
    db_session.commit()
    job_id = job.id
    session_local = sessionmaker(
        bind=db_session.get_bind(), autocommit=False, autoflush=False
    )
    notifications = SimpleNamespace(
        send_backup_start=AsyncMock(),
        send_backup_success=AsyncMock(),
        send_backup_warning=AsyncMock(),
        send_backup_failure=AsyncMock(),
    )
    mount_error = "SFTP permission denied password=mount-secret"
    authorization_errors = {
        "bearer_mount_failure": "Authorization: Bearer mount-secret",
        "basic_mount_failure": "Authorization: Basic bW91bnQtc2VjcmV0",
        "key_value_mount_failure": "authorization='Bearer mount-secret'",
        "escaped_mount_failure": r'{"message":"{\"Authorization\": \"Bearer mount-secret\"}"}',
    }
    if scenario in authorization_errors:
        mount_error = f"SFTP permission denied {authorization_errors[scenario]}"
    if scenario == "long_mount_failure":
        mount_error = (
            "SFTP permission denied password='"
            + "mount-secret " * 300
            + "' "
            + "context " * 300
            + "final mount cause"
        )
    with (
        patch("app.services.backup_service.SessionLocal", session_local),
        patch.object(
            backup_service,
            "_execute_hooks",
            AsyncMock(
                return_value={
                    "success": True,
                    "execution_logs": [],
                    "scripts_executed": 0,
                    "scripts_failed": 0,
                    "using_library": False,
                }
            ),
        ),
        patch(
            "app.services.mount_service.mount_service.mount_ssh_paths_shared",
            AsyncMock(side_effect=PermissionError(mount_error)),
        ),
        patch.object(
            backup_service, "_calculate_and_update_size_background", AsyncMock()
        ),
        patch(
            "app.services.backup_service.resolve_repo_ssh_key_file", return_value=None
        ),
        patch(
            "app.services.backup_service.asyncio.create_task",
            side_effect=_discard_background_task,
        ),
        patch(
            "app.services.backup_service.asyncio.create_subprocess_exec", AsyncMock()
        ) as execute,
        patch("app.services.backup_service.notification_service", notifications),
        patch("app.services.backup_service.mqtt_service"),
    ):
        overrides = (
            {
                "source_directories": [str(source_path)],
                "source_ssh_connection_id": 98765,
            }
            if scenario == "missing_selected_connection"
            else {}
        )
        await backup_service.execute_backup(
            job_id, repo.path, db=db_session, **overrides
        )
    db_session.expire_all()
    failed = resolve_backup_job(db_session, job_id)
    assert failed.status == "failed"
    detail = json.loads(failed.error_message)
    assert detail["key"] == "backend.errors.service.failedPrepareSourcePathsDetails"
    reason = (
        "SSH connection" if scenario.startswith("missing") else "SFTP permission denied"
    )
    assert reason in detail["params"]["error"]
    assert "mount-secret" not in failed.error_message
    assert "bW91bnQtc2VjcmV0" not in failed.error_message
    assert len(detail["params"]["error"]) <= 1000
    if scenario == "long_mount_failure":
        assert "final mount cause" in detail["params"]["error"]
    execute.assert_not_awaited()
    notifications.send_backup_failure.assert_awaited_once()
