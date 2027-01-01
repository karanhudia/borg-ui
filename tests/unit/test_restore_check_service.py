import os
import re
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker
from structlog.testing import capture_logs

from app.database.models import Repository
from app.services.restore_check_canary import (
    get_legacy_restore_canary_archive_paths,
    get_restore_canary_archive_paths,
)
from app.services.restore_check_service import (
    RestoreCheckService,
    _select_latest_archive,
)
from app.services.operations.job_facade import resolve_maintenance_job
from tests.utils.operations import seed_job_operation


class FakeRestoreCheckProcess:
    def __init__(
        self,
        returncode: int,
        stdout: bytes = b"",
        stderr: bytes = b"",
        pid: int = 4321,
    ):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.pid = pid

    async def communicate(self):
        return self.stdout, self.stderr


class FakeBorgRouter:
    def __init__(self, repository):
        self.repository = repository

    async def list_archives(self, env=None):
        return [{"name": "archive-1", "start": "2026-01-02T00:00:00Z"}]

    def build_restore_extract_command(
        self,
        repository_path,
        archive_name,
        paths,
        remote_path=None,
        bypass_lock=False,
    ):
        return ["borg", "extract", f"{repository_path}::{archive_name}", *paths]


class FakeEmptyArchiveBorgRouter(FakeBorgRouter):
    async def list_archives(self, env=None):
        return []


@pytest.fixture
def testing_session_local(db_session):
    return sessionmaker(bind=db_session.get_bind(), autocommit=False, autoflush=False)


@pytest.fixture
def restore_check_repository(db_session):
    repo = Repository(
        name="Restore Check Repo",
        path="/tmp/restore-check-repo",
        encryption="none",
        compression="lz4",
        repository_type="local",
        bypass_lock=True,
    )
    db_session.add(repo)
    db_session.commit()
    db_session.refresh(repo)
    return repo


@pytest.fixture
def restore_check_job(db_session, restore_check_repository):
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=True,
    )
    db_session.commit()
    db_session.refresh(job)
    return job


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_success_without_borg_output_saves_summary_logs(
    testing_session_local,
    restore_check_repository,
    restore_check_job,
):
    service = RestoreCheckService()
    process = FakeRestoreCheckProcess(returncode=0)

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
    ):
        await service.execute_restore_check(
            restore_check_job.id, restore_check_repository.id
        )

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(
        verification, restore_check_job.id, "restore_check"
    )

    assert refreshed_job.status == "completed"
    assert refreshed_job.has_logs is True
    assert refreshed_job.log_file_path is not None
    log_text = Path(refreshed_job.log_file_path).read_text(encoding="utf-8")
    assert "Archive: archive-1" in log_text
    assert "Mode: Full Archive" in log_text
    assert "Restore verification completed successfully" in log_text
    # spec phase 5: the Borg UI host ran it
    assert refreshed_job.operation.execution_mode == "server"
    assert "agent_id" not in (refreshed_job.operation.params or {})
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_warning_exit_completes_with_warnings(
    testing_session_local,
    restore_check_repository,
    restore_check_job,
):
    service = RestoreCheckService()
    process = FakeRestoreCheckProcess(
        returncode=1,
        stderr=(
            b'{"type":"log_message","levelname":"WARNING","message":"when setting extended '
            b'attribute com.apple.quarantine: [Errno 95] Operation not supported"}\n'
        ),
    )

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
    ):
        await service.execute_restore_check(
            restore_check_job.id, restore_check_repository.id
        )

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(
        verification, restore_check_job.id, "restore_check"
    )
    refreshed_repo = verification.get(Repository, restore_check_repository.id)

    assert refreshed_job.status == "completed_with_warnings"
    assert refreshed_job.progress == 100
    assert "completed with warnings" in refreshed_job.error_message
    assert refreshed_job.has_logs is True
    assert Path(refreshed_job.log_file_path).exists()
    assert refreshed_repo.last_restore_check is not None
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_error_exit_still_fails(
    testing_session_local,
    restore_check_repository,
    restore_check_job,
):
    service = RestoreCheckService()
    process = FakeRestoreCheckProcess(returncode=2, stderr=b"extract failed\n")

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
    ):
        await service.execute_restore_check(
            restore_check_job.id, restore_check_repository.id
        )

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(
        verification, restore_check_job.id, "restore_check"
    )
    refreshed_repo = verification.get(Repository, restore_check_repository.id)

    assert refreshed_job.status == "failed"
    assert refreshed_job.progress == 100
    assert "exit code 2" in refreshed_job.error_message
    assert refreshed_repo.last_restore_check is None
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_success_sends_notification(
    testing_session_local,
    restore_check_repository,
    restore_check_job,
):
    service = RestoreCheckService()
    process = FakeRestoreCheckProcess(returncode=0)

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
        patch(
            "app.services.restore_check_service.NotificationService.send_restore_check_completion",
            new_callable=AsyncMock,
        ) as notify_mock,
    ):
        await service.execute_restore_check(
            restore_check_job.id, restore_check_repository.id
        )

    notify_mock.assert_awaited_once()
    call = notify_mock.await_args.kwargs
    assert call["repository_name"] == restore_check_repository.name
    assert call["status"] == "completed"
    assert call["mode"] == "full_archive"
    assert call["archive_name"] == "archive-1"
    assert call["check_type"] == "manual"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_canary_missing_payload_needs_backup_and_saves_logs(
    testing_session_local,
    db_session,
    restore_check_repository,
):
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=False,
    )
    db_session.commit()
    db_session.refresh(job)

    service = RestoreCheckService()
    process = FakeRestoreCheckProcess(returncode=0, stderr=b"extract completed\n")

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
    ):
        await service.execute_restore_check(job.id, restore_check_repository.id)

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job.id, "restore_check")
    refreshed_repo = verification.get(Repository, restore_check_repository.id)

    assert refreshed_job.status == "needs_backup"
    assert refreshed_job.progress == 100
    assert "Borg UI canary file was not found" in refreshed_job.error_message
    assert refreshed_job.has_logs is True
    assert refreshed_job.log_file_path is not None
    log_text = Path(refreshed_job.log_file_path).read_text(encoding="utf-8")
    assert "extract completed" in log_text
    assert "Borg UI canary file was not found" in log_text
    assert refreshed_repo.last_restore_check is None
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_canary_without_archives_saves_actionable_logs(
    testing_session_local,
    db_session,
    restore_check_repository,
):
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=False,
    )
    db_session.commit()
    db_session.refresh(job)

    service = RestoreCheckService()

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch(
            "app.services.restore_check_service.BorgRouter",
            FakeEmptyArchiveBorgRouter,
        ),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
    ):
        await service.execute_restore_check(job.id, restore_check_repository.id)

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job.id, "restore_check")

    assert refreshed_job.status == "needs_backup"
    assert refreshed_job.progress == 100
    assert "Run a backup" in refreshed_job.error_message
    assert refreshed_job.has_logs is True
    assert refreshed_job.log_file_path is not None
    log_text = Path(refreshed_job.log_file_path).read_text(encoding="utf-8")
    assert "Mode: Canary" in log_text
    assert "Run a backup" in log_text
    verification.close()


class FakeBorg2SeriesRouter(FakeBorgRouter):
    """A Borg 2 series: every archive shares the name, ids differ."""

    captured_extract_archives: list[str] = []

    async def list_archives(self, env=None):
        return [
            {
                "name": "myplan-daily",
                "id": "ab12cd34ef56ab12",
                "start": "2026-01-01T00:00:00Z",
            },
            {
                "name": "myplan-daily",
                "id": "ef56gh78ab12cd34",
                "start": "2026-01-02T00:00:00Z",
            },
        ]

    def build_restore_extract_command(
        self,
        repository_path,
        archive_name,
        paths,
        remote_path=None,
        bypass_lock=False,
    ):
        FakeBorg2SeriesRouter.captured_extract_archives.append(archive_name)
        return ["borg2", "extract", archive_name, *paths]


class TestArchiveSelector:
    def test_borg2_series_archives_are_addressed_by_aid(self):
        from app.services.restore_check_service import _get_archive_selector

        repo = Repository(borg_version=2)
        archive = {"name": "myplan-daily", "id": "ab12cd34ef56ab12"}

        assert _get_archive_selector(archive, repo) == "aid:ab12cd34ef56ab12"

    def test_borg2_without_id_falls_back_to_the_name(self):
        from app.services.restore_check_service import _get_archive_selector

        repo = Repository(borg_version=2)

        assert _get_archive_selector({"name": "solo"}, repo) == "solo"

    def test_borg1_keeps_the_unique_name(self):
        from app.services.restore_check_service import _get_archive_selector

        repo = Repository(borg_version=1)
        archive = {"name": "backup-2026-01-01", "id": "ab12cd34ef56ab12"}

        assert _get_archive_selector(archive, repo) == "backup-2026-01-01"

    def test_string_entries_pass_through(self):
        from app.services.restore_check_service import _get_archive_selector

        assert (
            _get_archive_selector("backup-1", Repository(borg_version=2)) == "backup-1"
        )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_borg2_restore_check_extracts_by_aid_selector(
    db_session, testing_session_local
):
    # A series name matches every archive in the series - borg refuses the
    # extract (#863). The check must address the LATEST archive by aid:.
    repo = Repository(
        name="Borg2 Series Repo",
        path="/tmp/restore-check-b2",
        encryption="none",
        compression="lz4",
        repository_type="local",
        bypass_lock=True,
        borg_version=2,
    )
    db_session.add(repo)
    db_session.commit()
    db_session.refresh(repo)
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
        full_archive=True,
    )
    db_session.commit()
    db_session.refresh(job)

    service = RestoreCheckService()
    process = FakeRestoreCheckProcess(returncode=0)
    FakeBorg2SeriesRouter.captured_extract_archives = []

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorg2SeriesRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
    ):
        await service.execute_restore_check(job.id, repo.id)

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job.id, "restore_check")

    # The newest archive of the series, addressed by id - never by the name.
    assert FakeBorg2SeriesRouter.captured_extract_archives == ["aid:ef56gh78ab12cd34"]
    assert refreshed_job.status == "completed"
    # The job row keeps the human-readable series name for display.
    assert refreshed_job.archive_name == "myplan-daily"
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancelled_canary_check_does_not_start_the_legacy_extract(
    testing_session_local,
    db_session,
    restore_check_repository,
):
    """Killing the first extract makes it fail, which would start the
    legacy-path extract after the cancel watcher has already returned."""
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=False,
    )
    db_session.commit()
    db_session.refresh(job)

    service = RestoreCheckService()
    extracts = []

    async def killed_extract(*args, **kwargs):
        extracts.append(args)
        # the cancel lands while the first extract runs and kills it
        service.cancelled_jobs.add(job.id)
        return FakeRestoreCheckProcess(returncode=-15)

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            side_effect=killed_extract,
        ),
    ):
        await service.execute_restore_check(job.id, restore_check_repository.id)

    assert len(extracts) == 1
    assert job.id not in service.cancelled_jobs


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancelled_check_whose_extract_warned_is_not_a_success(
    testing_session_local,
    db_session,
    restore_check_repository,
):
    """The cancel lands as the first extract ends with a warning and no
    canary: the check verified nothing, so it neither completes nor
    records a restore check on the repository."""
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=False,
    )
    db_session.commit()
    db_session.refresh(job)

    service = RestoreCheckService()

    async def warned_extract(*args, **kwargs):
        service.cancelled_jobs.add(job.id)
        return FakeRestoreCheckProcess(returncode=1)

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            side_effect=warned_extract,
        ),
    ):
        await service.execute_restore_check(job.id, restore_check_repository.id)

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job.id, "restore_check")
    refreshed_repo = verification.get(Repository, restore_check_repository.id)
    assert refreshed_job.status == "cancelled"
    assert refreshed_job.error_message == "Restore verification cancelled"
    assert refreshed_repo.last_restore_check is None
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_agent_keepalive_holds_off_the_stall_timeout(db_session, monkeypatch):
    """A silent extract reports only an empty progress (agent 0.1.7), which
    moves nothing but `updated_at`; it is not a stalled one."""
    import asyncio
    from datetime import datetime, timedelta

    from app.database.models import AgentJob
    from app.services import restore_check_service as module

    from app.core.security import get_password_hash
    from app.database.models import AgentMachine

    agent_machine = AgentMachine(
        name="keepalive-agent",
        agent_id="agt_keepalive",
        token_hash=get_password_hash("secret"),
        token_prefix="secret",
        status="online",
        capabilities=[],
    )
    db_session.add(agent_machine)
    db_session.commit()
    job = AgentJob(
        agent_machine_id=agent_machine.id,
        job_type="repository",
        status="running",
        payload={"job_kind": "repository.restore"},
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db_session.add(job)
    db_session.commit()
    monkeypatch.setattr(module, "_AGENT_OP_STALL_TIMEOUT_SECONDS", 0.3)

    async def silent_agent():
        stamp = datetime.utcnow()
        for _ in range(8):
            await asyncio.sleep(0.1)
            stamp += timedelta(seconds=1)
            db_session.query(AgentJob).filter(AgentJob.id == job.id).update(
                {AgentJob.updated_at: stamp}, synchronize_session=False
            )
            db_session.commit()
        db_session.query(AgentJob).filter(AgentJob.id == job.id).update(
            {AgentJob.status: "completed", AgentJob.result: {"verified": True}},
            synchronize_session=False,
        )
        db_session.commit()

    agent = asyncio.create_task(silent_agent())
    result = await RestoreCheckService()._await_agent_operation(
        db_session, job.id, poll_interval_seconds=0.05
    )
    await agent

    assert result == {"verified": True}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_check_cancelled_before_its_first_extract_runs_none(
    testing_session_local,
    db_session,
    restore_check_repository,
):
    """The cancel may land while the check lists archives, before any
    process is tracked; no extract may start after it."""
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=False,
    )
    db_session.commit()
    db_session.refresh(job)
    service = RestoreCheckService()

    class CancelWhileListing(FakeBorgRouter):
        async def list_archives(self, env=None):
            await service.cancel_restore_check(job.id)
            return await super().list_archives(env=env)

    extract = AsyncMock()
    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", CancelWhileListing),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            extract,
        ),
    ):
        await service.execute_restore_check(job.id, restore_check_repository.id)

    extract.assert_not_awaited()
    assert service.cancelled_jobs == set()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_while_the_extract_starts_terminates_it(
    testing_session_local,
    db_session,
    restore_check_repository,
):
    """The process is tracked only once it exists, so a cancel during its
    start finds nothing to terminate; the extract must not run on. Its exit
    is only seen once its pipes are read."""
    import asyncio

    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=restore_check_repository.id,
        repository_path=restore_check_repository.path,
        status="pending",
        full_archive=True,
    )
    db_session.commit()
    db_session.refresh(job)
    service = RestoreCheckService()
    starting = asyncio.Event()
    cancelled = asyncio.Event()
    pipes_read = asyncio.Event()
    events = []

    class LiveProcess(FakeRestoreCheckProcess):
        def terminate(self):
            events.append("terminate")
            self.returncode = -15

        async def wait(self):
            await pipes_read.wait()
            return self.returncode

        async def communicate(self):
            events.append("communicate")
            pipes_read.set()
            return await super().communicate()

    async def paused_start(*args, **kwargs):
        starting.set()
        await cancelled.wait()
        return LiveProcess(returncode=0)

    async def cancel_during_start():
        await starting.wait()
        assert await service.cancel_restore_check(job.id) is False
        cancelled.set()

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorgRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            side_effect=paused_start,
        ),
    ):
        await asyncio.wait_for(
            asyncio.gather(
                service.execute_restore_check(job.id, restore_check_repository.id),
                cancel_during_start(),
            ),
            timeout=2,
        )

    assert events == ["terminate", "communicate"]
    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.status == "cancelled"
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_for_a_check_not_running_is_not_remembered():
    service = RestoreCheckService()

    await service.cancel_restore_check(4242)

    assert service.cancelled_jobs == set()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capabilities, status, message, expected",
    [
        # the agent stops Borg on a cancel: it is asked to, and the stop is
        # marked as the server's
        (["jobs.cancel"], "running", None, ("cancel_requested", "abandoned", 1)),
        # a user's cancel is already on its way: only sent again, its
        # provenance kept
        (
            ["jobs.cancel"],
            "cancel_requested",
            "Cancelled by user",
            ("cancel_requested", "Cancelled by user", 1),
        ),
        # an agent before `jobs.cancel` would report `canceled` at once and
        # let a silent Borg run on: its job stays live, nothing is sent
        ([], "running", None, ("running", None, 0)),
    ],
)
async def test_keepalives_alone_do_not_hold_a_job_forever(
    db_session, monkeypatch, capabilities, status, message, expected
):
    """A hung but live process keeps reporting keepalives; without progress
    the wait still ends."""
    import asyncio
    from datetime import datetime, timedelta

    from fastapi import HTTPException

    from app.core.security import get_password_hash
    from app.database.models import AgentJob, AgentMachine
    from app.services import restore_check_service as module

    agent_machine = AgentMachine(
        name="hung-agent",
        agent_id="agt_hung",
        token_hash=get_password_hash("secret"),
        token_prefix="secret",
        status="online",
        capabilities=capabilities,
    )
    db_session.add(agent_machine)
    db_session.commit()
    job = AgentJob(
        agent_machine_id=agent_machine.id,
        job_type="repository",
        status=status,
        error_message=message,
        payload={"job_kind": "repository.restore"},
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db_session.add(job)
    db_session.commit()
    monkeypatch.setattr(module, "_AGENT_OP_STALL_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(module, "_AGENT_OP_NO_PROGRESS_MAX_SECONDS", 0.5)
    stop = asyncio.Event()

    async def keepalives():
        stamp = datetime.utcnow()
        while not stop.is_set():
            await asyncio.sleep(0.1)
            stamp += timedelta(seconds=1)
            db_session.query(AgentJob).filter(AgentJob.id == job.id).update(
                {AgentJob.updated_at: stamp}, synchronize_session=False
            )
            db_session.commit()

    agent = asyncio.create_task(keepalives())
    dispatch = AsyncMock(return_value=True)
    try:
        with (
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
                dispatch,
            ),
            pytest.raises(HTTPException) as timed_out,
        ):
            await RestoreCheckService()._await_agent_operation(
                db_session, job.id, poll_interval_seconds=0.05
            )
    finally:
        stop.set()
        await agent

    assert timed_out.value.status_code == 504
    # the agent is asked to stop rather than left running on a failed row,
    # and the stop is marked as the server's, not a user's cancel
    from app.services.operations.executors.maintenance import (
        AGENT_WAIT_ABANDONED_MESSAGE,
    )

    db_session.expire_all()
    stopped = db_session.get(AgentJob, job.id)
    want_status, want_message, dispatched = expected
    if want_message == "abandoned":
        want_message = AGENT_WAIT_ABANDONED_MESSAGE
    assert stopped.status == want_status
    assert stopped.error_message == want_message
    assert dispatch.await_count == dispatched


def test_select_latest_archive_targets_a_named_archive():
    """A plan's post-backup restore check names the archive it just wrote;
    a newer archive from another writer must not be picked instead. For a
    Borg 2 series (one shared name) the newest of the series wins."""
    archives = [
        {"name": "plan-a", "id": "1", "start": "2026-09-28T10:00:00"},
        {"name": "plan-a", "id": "2", "start": "2026-09-28T11:00:00"},
        {"name": "other", "id": "3", "start": "2026-09-28T12:00:00"},
    ]

    assert _select_latest_archive(archives)["id"] == "3"
    assert _select_latest_archive(archives, "plan-a")["id"] == "2"
    assert _select_latest_archive(archives, "gone") is None


def test_select_latest_archive_targets_the_recorded_archive_id():
    """Two plans writing the same Borg 2 series: the check picks the archive
    its own backup made, not the newer one the other plan wrote (#1232),
    and picks nothing when that archive is gone."""
    archives = [
        {"name": "shared-series", "id": "1", "start": "2026-09-28T10:00:00"},
        {"name": "shared-series", "id": "2", "start": "2026-09-28T11:00:00"},
    ]

    assert _select_latest_archive(archives, "shared-series", "1")["id"] == "1"
    assert _select_latest_archive(archives, "shared-series", "gone") is None
    # Without a recorded id the newest of the name still wins.
    assert _select_latest_archive(archives, "shared-series")["id"] == "2"


def _borg2_repo(db_session, path: str, **columns) -> Repository:
    repo = Repository(
        name=path.rsplit("/", 1)[-1],
        path=path,
        encryption="none",
        compression="lz4",
        repository_type="local",
        bypass_lock=True,
        borg_version=2,
        **columns,
    )
    db_session.add(repo)
    db_session.commit()
    db_session.refresh(repo)
    return repo


def contextlib_exit_stack(patches):
    stack = ExitStack()
    for entry in patches:
        stack.enter_context(entry)
    return stack


def _local_borg2_patches(testing_session_local, process):
    return (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch("app.services.restore_check_service.BorgRouter", FakeBorg2SeriesRouter),
        patch(
            "app.services.restore_check_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch("app.services.restore_check_service.cleanup_temp_key_file"),
        patch(
            "app.services.restore_check_service.get_process_start_time",
            return_value=123456,
        ),
        patch(
            "app.services.restore_check_service.asyncio.create_subprocess_exec",
            return_value=process,
        ),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_backup_check_extracts_the_archive_its_backup_made(
    db_session, testing_session_local
):
    """Two plans share the series "myplan-daily"; the other plan's newer
    archive is listed, but the check extracts the one this backup recorded."""
    repo = _borg2_repo(db_session, "/tmp/restore-check-b2-own")
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
        full_archive=True,
        archive_name="myplan-daily",
        archive_id="ab12cd34ef56ab12",
    )
    db_session.commit()
    db_session.refresh(job)
    FakeBorg2SeriesRouter.captured_extract_archives = []

    with contextlib_exit_stack(
        _local_borg2_patches(testing_session_local, FakeRestoreCheckProcess(0))
    ):
        await RestoreCheckService().execute_restore_check(job.id, repo.id)

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert FakeBorg2SeriesRouter.captured_extract_archives == ["aid:ab12cd34ef56ab12"]
    assert refreshed.status == "completed"
    assert refreshed.archive_name == "myplan-daily"
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_backup_check_fails_when_its_archive_is_gone(
    db_session, testing_session_local
):
    """The recorded archive is not listed: the check fails and names it;
    the newest archive of the series is never verified in its place."""
    repo = _borg2_repo(db_session, "/tmp/restore-check-b2-gone")
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
        full_archive=True,
        archive_name="myplan-daily",
        archive_id="0000000000000000",
    )
    db_session.commit()
    db_session.refresh(job)
    FakeBorg2SeriesRouter.captured_extract_archives = []

    with contextlib_exit_stack(
        _local_borg2_patches(testing_session_local, FakeRestoreCheckProcess(0))
    ):
        await RestoreCheckService().execute_restore_check(job.id, repo.id)

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert FakeBorg2SeriesRouter.captured_extract_archives == []
    assert refreshed.status == "failed"
    assert "0000000000000000" in refreshed.error_message
    assert "No other archive was verified" in refreshed.error_message
    verification.close()


def _agent_series_listing():
    return [
        {
            "name": "myplan-daily",
            "id": "ab12cd34ef56ab12",
            "time": "2026-01-01T00:00:00",
        },
        {
            "name": "myplan-daily",
            "id": "ef56gh78ab12cd34",
            "time": "2026-01-02T00:00:00",
        },
    ]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "archive_id, want_selector, want_status",
    [
        ("ab12cd34ef56ab12", "aid:ab12cd34ef56ab12", "completed"),
        ("0000000000000000", None, "failed"),
    ],
)
async def test_an_agent_post_backup_check_targets_the_recorded_archive(
    db_session, testing_session_local, archive_id, want_selector, want_status
):
    """The agent path selects by the recorded id too: it restores that
    archive on the node, or fails without restoring another one."""
    from app.services.restore_check_service import RestoreCheckService as Service

    repo = _borg2_repo(db_session, "/tmp/restore-check-b2-agent", executor_type="agent")
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
        full_archive=True,
        archive_name="myplan-daily",
        archive_id=archive_id,
    )
    db_session.commit()
    db_session.refresh(job)

    queued: list[dict] = []

    def fake_queue(db, repository, *, job_kind, operation=None, **kwargs):
        queued.append(operation)
        return type(
            "AgentJobStub",
            (),
            {"id": 4242, "agent_machine_id": repository.agent_machine_id},
        )()

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch.object(
            Service,
            "_agent_list_archives",
            AsyncMock(return_value=_agent_series_listing()),
        ),
        patch.object(
            Service,
            "_await_agent_operation",
            AsyncMock(return_value={"verified": True}),
        ),
        patch.object(Service, "_append_agent_logs"),
        patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            fake_queue,
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            AsyncMock(),
        ),
    ):
        await Service().execute_restore_check(job.id, repo.id)

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert [op["archive"] for op in queued] == (
        [want_selector] if want_selector else []
    )
    assert refreshed.status == want_status
    if want_status == "failed":
        assert archive_id in refreshed.error_message
    verification.close()


# -- #1534: restore checks of a managed agent's repository ---------------------


@pytest.fixture
def agent_restore_check(db_session):
    """An agent-run repository with a queued restore check on it."""
    import json

    from app.core.security import get_password_hash
    from app.database.models import AgentMachine

    agent = AgentMachine(
        name="check-agent",
        agent_id="agt_check",
        token_hash=get_password_hash("secret"),
        token_prefix="secret",
        status="online",
        capabilities=["repository.list_archives", "repository.restore", "jobs.cancel"],
    )
    db_session.add(agent)
    db_session.commit()
    repo = Repository(
        name="Agent Restore Check Repo",
        path="/agent/restore-check-repo",
        encryption="none",
        compression="lz4",
        repository_type="local",
        executor_type="agent",
        execution_target="agent",
        agent_machine_id=agent.id,
        source_directories=json.dumps(["/data"]),
        restore_check_canary_enabled=True,
    )
    db_session.add(repo)
    db_session.commit()
    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
    )
    db_session.commit()
    return agent, repo, job


async def _run_agent_restore_check(
    session_local, db_session, repo, job, agent_ends, list_archives=None
):
    """Run the check while `agent_ends` plays the agent (and the user) on the
    restore job the check queued. Returns the notification mock."""
    import asyncio
    from functools import partial

    from app.database.models import AgentJob

    service = RestoreCheckService()
    service._agent_list_archives = list_archives or AsyncMock(
        return_value=[{"name": "archive-1", "start": "2026-01-02T00:00:00Z"}]
    )
    service._await_agent_operation = partial(
        service._await_agent_operation, poll_interval_seconds=0.02
    )
    notify = AsyncMock()

    async def agent_side():
        while True:
            await asyncio.sleep(0.02)
            db_session.expire_all()
            agent_job = db_session.query(AgentJob).first()
            if agent_job is not None:
                await agent_ends(agent_job)
                db_session.commit()
                return

    with (
        patch("app.services.restore_check_service.SessionLocal", session_local),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            AsyncMock(),
        ),
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
            AsyncMock(return_value=True),
        ),
        patch(
            "app.services.restore_check_service.NotificationService"
            ".send_restore_check_completion",
            notify,
        ),
    ):
        agent = asyncio.create_task(agent_side())
        try:
            await asyncio.wait_for(service.execute_restore_check(job.id, repo.id), 10)
            # a check that ended before it queued a job leaves nothing to find
            await asyncio.wait_for(agent, 10)
        finally:
            agent.cancel()
            await asyncio.gather(agent, return_exceptions=True)
    return notify


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("taken", ["queued", "running"])
async def test_a_cancelled_agent_restore_check_ends_cancelled_and_notifies_nobody(
    testing_session_local, db_session, agent_restore_check, taken
):
    """As on the server path (#1534): a user's cancel is not a failure. The
    agent job ends `canceled`, off the queue or stopped by the agent, and the
    check must not record `failed` or send a failure notification."""
    from app.services.operations.executors.maintenance import (
        cancel_agent_operation_job,
    )

    _agent, repo, job = agent_restore_check

    async def user_cancels(agent_job):
        assert agent_job.payload["operation"]["maintenance_job"]["id"] == job.id
        if taken == "running":
            agent_job.status = "running"
            db_session.commit()
        # the runner's canceller for an agent-run operation
        assert await cancel_agent_operation_job(db_session, repo, job.id)
        db_session.refresh(agent_job)
        if taken == "running":
            assert agent_job.status == "cancel_requested"
            agent_job.status = "canceled"  # the agent stopped Borg and says so
        assert agent_job.status == "canceled"

    notify = await _run_agent_restore_check(
        testing_session_local, db_session, repo, job, user_cancels
    )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.status == "cancelled"
    assert refreshed.error_message == "Restore verification cancelled"
    assert refreshed.completed_at is not None
    assert Path(refreshed.log_file_path).read_text().splitlines()[-1] == (
        "Restore verification cancelled"
    )
    assert verification.get(Repository, repo.id).last_restore_check is None
    notify.assert_not_awaited()
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failed", "stopped_by_the_server"])
async def test_an_agent_restore_check_that_failed_still_notifies(
    testing_session_local, db_session, agent_restore_check, ending
):
    """Only a cancel is silent. A failed extract is a failure, and so is the
    job this service asked the agent to stop when its own wait ended: the
    agent's `canceled` then confirms that stop, not a user's cancel."""
    from app.services.operations.executors.maintenance import (
        AGENT_WAIT_ABANDONED_MESSAGE,
    )

    _agent, repo, job = agent_restore_check

    async def agent_reports(agent_job):
        if ending == "failed":
            agent_job.status = "failed"
            agent_job.error_message = "borg extract exited with code 2"
        else:
            agent_job.status = "canceled"
            agent_job.error_message = AGENT_WAIT_ABANDONED_MESSAGE

    notify = await _run_agent_restore_check(
        testing_session_local, db_session, repo, job, agent_reports
    )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.status == "failed"
    assert refreshed.error_message.startswith(
        "Restore verification failed on the agent"
    )
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["status"] == "failed"
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_agent_restore_check_records_the_agent_it_ran_on(
    testing_session_local, db_session, agent_restore_check
):
    """Spec phase 5: the row keeps the agent's id and its name as it was,
    so a later rename or delete does not rewrite the evidence."""
    agent, repo, job = agent_restore_check

    async def agent_fails(agent_job):
        agent_job.status = "failed"
        agent_job.error_message = "borg extract exited with code 2"

    await _run_agent_restore_check(
        testing_session_local, db_session, repo, job, agent_fails
    )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.operation.execution_mode == "agent"
    assert refreshed.operation.params["agent_id"] == agent.id
    assert refreshed.operation.params["agent_name"] == "check-agent"
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_recorded_agent_is_the_one_the_restore_is_queued_on(
    testing_session_local, db_session, agent_restore_check
):
    """The repository moved to another agent while the archives were listed:
    the restore runs there, and the evidence must say so (CodeRabbit on
    #1752)."""
    from app.core.security import get_password_hash
    from app.database.models import AgentJob, AgentMachine

    first, repo, job = agent_restore_check
    second = AgentMachine(
        name="second-agent",
        agent_id="agt_second",
        token_hash=get_password_hash("secret"),
        token_prefix="second",
        status="online",
        capabilities=first.capabilities,
    )
    db_session.add(second)
    db_session.commit()

    async def listing_while_the_repository_moves(_db, repository):
        repository.agent_machine_id = second.id
        _db.commit()
        return [{"name": "archive-1", "start": "2026-01-02T00:00:00Z"}]

    async def agent_fails(agent_job):
        agent_job.status = "failed"
        agent_job.error_message = "borg extract exited with code 2"

    await _run_agent_restore_check(
        testing_session_local,
        db_session,
        repo,
        job,
        agent_fails,
        list_archives=listing_while_the_repository_moves,
    )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert verification.query(AgentJob).one().agent_machine_id == second.id
    assert refreshed.operation.params["agent_id"] == second.id
    assert refreshed.operation.params["agent_name"] == "second-agent"
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [None, "another agent", "check-agent"])
async def test_a_resumed_check_keeps_the_agent_it_records(
    testing_session_local, db_session, agent_restore_check, recorded
):
    """A check taken up after a restart with nothing recorded reads the agent
    from its kept job, and the record survives the agent wait (CodeRabbit
    on #1752)."""
    import asyncio
    from functools import partial

    from app.database.models import AgentJob

    agent, repo, job = agent_restore_check
    job.archive_name = "archive-1"
    if recorded == "another agent":
        # the first process stopped before the queued job's agent was saved
        job.params = {
            **(job.params or {}),
            "agent_id": agent.id + 1,
            "agent_name": "old",
        }
    elif recorded:
        # same agent: the name saved then stands, whatever it is called now
        job.params = {
            **(job.params or {}),
            "agent_id": agent.id,
            "agent_name": "then",
        }
    db_session.commit()
    kept = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status="completed",
        payload={"operation": {"paths": ["etc"]}},
        result={},
    )
    db_session.add(kept)
    db_session.commit()

    service = RestoreCheckService()
    service._await_agent_operation = partial(
        service._await_agent_operation, poll_interval_seconds=0.02
    )
    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch(
            "app.services.restore_check_service.NotificationService"
            ".send_restore_check_completion",
            AsyncMock(),
        ),
    ):
        await asyncio.wait_for(
            service.execute_restore_check(job.id, repo.id, kept_agent_job_id=kept.id),
            10,
        )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.operation.execution_mode == "agent"
    assert refreshed.operation.params["agent_id"] == agent.id
    assert refreshed.operation.params["agent_name"] == (
        "then" if recorded == "check-agent" else "check-agent"
    )
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("warning", [False, True])
async def test_an_agent_canary_check_asks_for_both_locations_with_one_pattern(
    testing_session_local, db_session, agent_restore_check, warning
):
    """Borg warns about every path it does not find, and an archive holds the
    canary at one location only (#1747). One pattern for both warns when
    neither is there, so a warning on a verified canary is a real one."""
    _agent, repo, job = agent_restore_check
    locations = [
        *get_restore_canary_archive_paths(repo),
        *get_legacy_restore_canary_archive_paths(repo),
    ]

    operations = []

    async def agent_reports(agent_job):
        operations.append(agent_job.payload["operation"])
        agent_job.status = "completed"
        agent_job.result = {
            "return_code": 1 if warning else 0,
            "warning": warning,
            "verification": {
                "status": "verified",
                "verified_files": [".borgui-canary/README.txt"],
            },
        }

    notify = await _run_agent_restore_check(
        testing_session_local, db_session, repo, job, agent_reports
    )

    [operation] = operations
    [pattern] = operation["paths"]
    assert pattern.startswith("re:")
    for location in locations:
        assert re.search(pattern.removeprefix("re:"), f"{location}/manifest.json")
    assert operation["verify"]["manifest_candidates"] == [
        f"{location}/manifest.json" for location in locations
    ]
    want_status = "completed_with_warnings" if warning else "completed"
    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.status == want_status
    log_lines = Path(refreshed.log_file_path).read_text().splitlines()
    assert f"Restore paths: {', '.join(locations)}" in log_lines
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["status"] == want_status
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("stages_canary", [True, False, None])
async def test_a_missing_canary_names_an_agent_that_does_not_add_it(
    testing_session_local, db_session, agent_restore_check, stages_canary
):
    """Another backup does not help while the agent leaves the canary out of
    its backups (an agent before `backup.restore_canary`, or one whose
    Borg 1 is older than 1.4); the verdict says so instead of asking for
    one. An agent that does not report its Borg 1 version decides at each
    backup (`None`): the verdict asks for a backup and names the Borg it
    takes."""
    from app.services.repository_executor import RESTORE_CANARY_CAPABILITY

    agent, repo, job = agent_restore_check
    if stages_canary is not False:
        agent.capabilities = [*agent.capabilities, RESTORE_CANARY_CAPABILITY]
    if stages_canary:
        agent.borg_versions = [{"major": 1, "version": "1.4.5"}]
    db_session.commit()
    agents_message = (
        "The Borg UI canary file was not found in the latest archive. "
        "Run a backup while canary mode is enabled, then run this restore "
        "check again."
    )

    async def agent_reports(agent_job):
        assert agent_job.payload["operation"]["verify"]["kind"] == "canary"
        agent_job.status = "completed"
        agent_job.result = {
            "return_code": 1,
            "warning": True,
            "verification": {"status": "needs_backup", "message": agents_message},
        }

    notify = await _run_agent_restore_check(
        testing_session_local, db_session, repo, job, agent_reports
    )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.status == "needs_backup"
    if stages_canary:
        assert refreshed.error_message == agents_message
    elif stages_canary is None:
        assert refreshed.error_message.startswith(agents_message)
        assert "Borg 1.4 or newer" in refreshed.error_message
        assert "backup's log" in refreshed.error_message
    else:
        assert "agent does not add it to backups" in refreshed.error_message
        assert "Update the agent" in refreshed.error_message
    notify.assert_awaited_once()
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_archive_listing_waits_for_the_configured_list_timeout(
    db_session, agent_restore_check
):
    """The check's listing has the bound of every other archive listing: a
    repository whose list takes longer than two minutes is not failed for
    it."""
    from app.database.models import SystemSettings

    _agent, repo, _job = agent_restore_check
    db_session.add(SystemSettings(list_timeout=900))
    db_session.commit()
    wait = AsyncMock(return_value={"data": {"archives": [{"name": "archive-1"}]}})

    with (
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            AsyncMock(),
        ),
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            wait,
        ),
    ):
        archives = await RestoreCheckService()._agent_list_archives(db_session, repo)

    assert archives == [{"name": "archive-1"}]
    assert wait.await_args.kwargs["timeout_seconds"] == 900


# -- #1787: another listing of the repository is already running ---------------


@pytest.fixture
def running_listing(db_session, agent_restore_check):
    """The listing a backup's index follow-up runs when the check starts."""
    from app.database.models import AgentJob

    agent, repo, _job = agent_restore_check
    listing = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status="claimed",
        payload={
            "job_kind": "repository.list_archives",
            "repository": {"id": repo.id, "path": repo.path},
        },
    )
    db_session.add(listing)
    db_session.commit()
    return listing


def _agent_lists(archives):
    """The agent's side of the check's own listing."""
    stack = ExitStack()
    stack.enter_context(
        patch(
            "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
            AsyncMock(),
        )
    )
    stack.enter_context(
        patch(
            "app.services.repository_executor.wait_for_agent_repository_operation_job",
            AsyncMock(return_value={"data": {"archives": archives}}),
        )
    )
    return stack


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_restore_check_waits_for_a_running_listing(
    db_session, agent_restore_check, running_listing
):
    import asyncio

    _agent, repo, job = agent_restore_check
    service = RestoreCheckService()

    with _agent_lists([{"name": "archive-1"}]):
        check = asyncio.create_task(
            service._agent_list_archives_in_turn(
                db_session, repo, job.id, poll_interval_seconds=0.01
            )
        )
        await asyncio.sleep(0.05)
        assert not check.done()
        running_listing.status = "completed"
        db_session.commit()
        archives = await asyncio.wait_for(check, 5)

    assert archives == [{"name": "archive-1"}]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "moment", ["between two tries", "before a list", "before an error"]
)
async def test_agent_restore_check_sees_a_cancel_whenever_it_comes(
    db_session, agent_restore_check, moment
):
    _agent, repo, job = agent_restore_check
    service = RestoreCheckService()
    tries = []

    async def list_archives(_db, _repository):
        tries.append(moment)
        if moment == "between two tries" and len(tries) == 1:
            raise HTTPException(
                status_code=409,
                detail={
                    "key": "backend.errors.jobs.repositoryOperationActive",
                    "params": {
                        "active_operation": "repository.list_archives",
                        "requested_operation": "repository.list_archives",
                    },
                },
            )
        service.cancelled_jobs.add(job.id)
        if moment == "before an error":
            raise HTTPException(status_code=502, detail="agent went away")
        return [{"name": "archive-1"}]

    async def cancel_during_the_pause(_seconds):
        service.cancelled_jobs.add(job.id)

    with (
        patch.object(service, "_agent_list_archives", list_archives),
        patch(
            "app.services.restore_check_service.asyncio.sleep", cancel_during_the_pause
        ),
    ):
        archives = await service._agent_list_archives_in_turn(db_session, repo, job.id)

    assert archives is None
    assert len(tries) == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_restore_check_gives_up_on_a_listing_that_does_not_end(
    db_session, agent_restore_check, running_listing, monkeypatch
):
    monkeypatch.setattr(
        "app.services.restore_check_service.TRANSIENT_READ_WAIT_SECONDS", 0.05
    )
    _agent, repo, job = agent_restore_check

    with (
        _agent_lists([]),
        capture_logs() as logs,
        pytest.raises(HTTPException) as refused,
    ):
        await RestoreCheckService()._agent_list_archives_in_turn(
            db_session, repo, job.id, poll_interval_seconds=0.01
        )

    assert refused.value.status_code == 409
    # One line when the wait starts, not one per try, and one when it ends.
    waits = [line["event"] for line in logs if "archive listing" in line["event"]]
    assert waits == [
        "Restore check waits for the running archive listing",
        "Restore check gave up waiting for the running archive listing",
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_restore_check_does_not_wait_for_a_write(
    db_session, agent_restore_check, monkeypatch
):
    _agent, repo, job = agent_restore_check
    seed_job_operation(
        db_session,
        "prune",
        repository_id=repo.id,
        repository_path=repo.path,
        status="running",
    )
    db_session.commit()
    sleep = AsyncMock()
    monkeypatch.setattr("app.services.restore_check_service.asyncio.sleep", sleep)

    with _agent_lists([]), pytest.raises(HTTPException) as refused:
        await RestoreCheckService()._agent_list_archives_in_turn(
            db_session, repo, job.id
        )

    assert refused.value.detail["params"]["active_operation"] == "prune"
    sleep.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", ["operation", "plan run"])
async def test_a_cancel_while_a_listing_runs_ends_the_agent_restore_check(
    testing_session_local, db_session, agent_restore_check, running_listing, cancelled
):
    import asyncio

    from app.services.backup_plan_execution_service import (
        backup_plan_execution_service,
    )
    from app.services.operations.runner import operation_runner

    _agent, repo, job = agent_restore_check
    notify = AsyncMock()
    plan_run = cancelled == "plan run"

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch(
            "app.services.restore_check_service.NotificationService"
            ".send_restore_check_completion",
            notify,
        ),
        patch.object(
            operation_runner, "cancel_requested", set() if plan_run else {job.id}
        ),
        patch.object(
            backup_plan_execution_service, "_is_run_cancelled", return_value=plan_run
        ),
        patch(
            "app.services.backup_plan_execution_service"
            ".RESTORE_CHECK_CANCEL_POLL_SECONDS",
            0.01,
        ),
    ):
        await asyncio.wait_for(
            backup_plan_execution_service._restore_check_until_cancelled(
                db_session, repo, job.id, run_id=1
            ),
            timeout=10,
        )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert refreshed.status == "cancelled"
    notify.assert_not_awaited()
    verification.close()


def _restore_check_patches(testing_session_local, create_subprocess_exec):
    stack = ExitStack()
    for target, kwargs in [
        ("SessionLocal", {"new": testing_session_local}),
        ("BorgRouter", {"new": FakeBorgRouter}),
        ("build_repository_borg_env", {"return_value": ({}, None)}),
        ("cleanup_temp_key_file", {}),
        ("get_process_start_time", {"return_value": 123456}),
        ("asyncio.create_subprocess_exec", {"side_effect": create_subprocess_exec}),
    ]:
        stack.enter_context(
            patch(f"app.services.restore_check_service.{target}", **kwargs)
        )
    return stack


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
async def test_restore_check_removes_restored_directories_with_restricted_modes(
    testing_session_local,
    restore_check_repository,
    restore_check_job,
):
    restore_dirs = []

    async def extract_restricted_tree(*_cmd, cwd, **_kwargs):
        restore_dirs.append(Path(cwd))
        private = Path(cwd) / "host" / "test-source" / "private-directory"
        private.mkdir(parents=True)
        (private / "nested.txt").write_text("Restricted directory test")
        private.chmod(0o000)
        return FakeRestoreCheckProcess(returncode=0)

    with _restore_check_patches(testing_session_local, extract_restricted_tree):
        await RestoreCheckService().execute_restore_check(
            restore_check_job.id, restore_check_repository.id
        )

    assert restore_dirs and not restore_dirs[0].exists()
    verification = testing_session_local()
    job = resolve_maintenance_job(verification, restore_check_job.id, "restore_check")
    assert job.status == "completed"
    log_text = Path(job.log_file_path).read_text(encoding="utf-8")
    assert "could not fully remove" not in log_text
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_check_logs_a_warning_when_cleanup_fails(
    testing_session_local,
    restore_check_repository,
    restore_check_job,
):
    restore_dirs = []

    async def extract(*_cmd, cwd, **_kwargs):
        restore_dirs.append(cwd)
        return FakeRestoreCheckProcess(returncode=0)

    with (
        _restore_check_patches(testing_session_local, extract),
        patch(
            "app.services.restore_check_service.remove_tree_permission_aware",
            return_value=False,
        ),
    ):
        await RestoreCheckService().execute_restore_check(
            restore_check_job.id, restore_check_repository.id
        )

    verification = testing_session_local()
    job = resolve_maintenance_job(verification, restore_check_job.id, "restore_check")
    assert job.status == "completed"
    log_text = Path(job.log_file_path).read_text(encoding="utf-8")
    assert (
        "Warning: could not fully remove temporary restore directory "
        f"{restore_dirs[0]}" in log_text
    )
    verification.close()
    Path(restore_dirs[0]).rmdir()


# Spec 2026-12-15 phase 4: probe paths compared with the archive's hashes.


class FakeHashingBorgRouter(FakeBorgRouter):
    def build_archive_items_command(
        self,
        repository_path,
        archive_name,
        paths,
        remote_path=None,
        bypass_lock=False,
        content_hashes=False,
    ):
        return ["borg", "list", f"{repository_path}::{archive_name}", *paths]


def _probe_job(db_session, repo, paths):
    import json

    job = seed_job_operation(
        db_session,
        "restore_check",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
        probe_paths=json.dumps(paths),
    )
    db_session.commit()
    return job


def _listing(*items):
    import hashlib
    import json

    return "\n".join(
        json.dumps(
            {
                "type": "-",
                "path": path,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
        for path, content in items
    ).encode()


async def _run_probe_check(session_local, repo, job, restored, listing, rc=0):
    """`restored` is what the extract writes; `listing` what `borg list` says."""
    commands = []

    async def borg(*cmd, cwd=None, **_kwargs):
        commands.append(cmd[1])
        if cmd[1] == "extract":
            for path, content in restored.items():
                target = Path(cwd) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            return FakeRestoreCheckProcess(returncode=rc)
        out = listing(list(cmd[3:])) if callable(listing) else listing
        return FakeRestoreCheckProcess(returncode=0, stdout=out)

    with (
        _restore_check_patches(session_local, borg),
        patch("app.services.restore_check_service.BorgRouter", FakeHashingBorgRouter),
    ):
        await RestoreCheckService().execute_restore_check(job.id, repo.id)

    verification = session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    log_text = Path(refreshed.log_file_path).read_text(encoding="utf-8")
    result = (refreshed.status, refreshed.error_message, refreshed.operation.result)
    verification.close()
    return commands, result, log_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_probe_check_compares_the_restore_with_the_archive(
    testing_session_local, db_session, restore_check_repository
):
    job = _probe_job(db_session, restore_check_repository, ["etc"])
    commands, (status, _error, result), log_text = await _run_probe_check(
        testing_session_local,
        restore_check_repository,
        job,
        {"etc/hosts": b"127.0.0.1\n"},
        _listing(("etc/hosts", b"127.0.0.1\n")),
    )
    assert commands == ["extract", "list"]
    assert status == "completed"
    assert "Verified 1 file(s), 10 bytes against the archive's SHA-256" in log_text
    assert result["probe_verification"]["files"] == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_probe_check_fails_when_restored_content_differs(
    testing_session_local, db_session, restore_check_repository
):
    job = _probe_job(db_session, restore_check_repository, ["etc"])
    _commands, (status, error, result), log_text = await _run_probe_check(
        testing_session_local,
        restore_check_repository,
        job,
        {"etc/hosts": b"127.0.0.2\n"},
        _listing(("etc/hosts", b"127.0.0.1\n")),
    )
    assert status == "failed"
    assert error.startswith("Probe path verification failed")
    assert "Content differs from the archive: etc/hosts" in log_text
    assert result["probe_verification"]["mismatched"] == 1
    db_session.expire_all()
    assert (
        db_session.get(Repository, restore_check_repository.id).last_restore_check
        is None
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_probe_path_missing_from_the_archive_fails_instead_of_warning(
    testing_session_local, db_session, restore_check_repository
):
    job = _probe_job(db_session, restore_check_repository, ["srv/data"])
    # Borg 1 warns "never matched" and exits 1
    _commands, (status, error, _result), log_text = await _run_probe_check(
        testing_session_local, restore_check_repository, job, {}, b"", rc=1
    )
    assert status == "failed"
    assert "1 probe path(s) not in the archive" in error
    assert "Not in the archive: srv/data" in log_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_full_archive_check_lists_nothing(
    testing_session_local, restore_check_repository, restore_check_job
):
    commands, (status, _error, _result), _log = await _run_probe_check(
        testing_session_local, restore_check_repository, restore_check_job, {}, b""
    )
    assert commands == ["extract"]
    assert status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_agent_probe_check_says_content_is_not_compared(
    testing_session_local, db_session, agent_restore_check
):
    _agent, repo, _job = agent_restore_check
    job = _probe_job(db_session, repo, ["etc"])
    _job.status = "completed"  # only one check per repository at a time
    db_session.commit()

    async def agent_restores(agent_job):
        agent_job.status = "completed"
        agent_job.result = {}

    await _run_agent_restore_check(
        testing_session_local, db_session, repo, job, agent_restores
    )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    log_text = Path(refreshed.log_file_path).read_text(encoding="utf-8")
    assert "not compared with the archive by this agent's version" in log_text
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_borg1_hard_link_is_compared_through_its_listed_original(
    testing_session_local, db_session, restore_check_repository
):
    """Borg 1 lists a hard link without its own digest: its original, outside
    the probe path, is listed on its own (CodeRabbit on #1754)."""
    import json

    job = _probe_job(db_session, restore_check_repository, ["b"])
    link = json.dumps(
        {"type": "-", "path": "b/link", "size": 0, "sha256": "", "source": "a/m"}
    ).encode()
    listings = []

    def listing(paths):
        listings.append(paths)
        return link if paths == ["b"] else _listing(("a/m", b"original\n"))

    commands, (status, error, _result), log_text = await _run_probe_check(
        testing_session_local,
        restore_check_repository,
        job,
        {"b/link": b"tampered\n"},
        listing,
    )
    # an original is named exactly: one called `-x` is not an option
    assert listings == [["b"], ["pf:a/m"]]
    assert commands == ["extract", "list", "list"]
    assert status == "failed"
    assert "Content differs from the archive: b/link" in log_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hard_link_originals_are_listed_in_batches(
    testing_session_local, db_session, restore_check_repository, monkeypatch
):
    """One command line does not hold any number of names."""
    import json

    from app.services import restore_check_service

    monkeypatch.setattr(restore_check_service, "PROBE_SOURCES_PER_LISTING", 2)
    job = _probe_job(db_session, restore_check_repository, ["b"])
    links = [
        {"type": "-", "path": f"b/{n}", "size": 0, "sha256": "", "source": f"a/{n}"}
        for n in "123"
    ]
    listings = []

    def listing(paths):
        listings.append(paths)
        if paths == ["b"]:
            return "\n".join(map(json.dumps, links)).encode()
        return _listing(*((path.removeprefix("pf:"), b"same\n") for path in paths))

    _commands, (status, _error, result), _log_text = await _run_probe_check(
        testing_session_local,
        restore_check_repository,
        job,
        {f"b/{n}": b"same\n" for n in "123"},
        listing,
    )
    assert listings == [["b"], ["pf:a/1", "pf:a/2"], ["pf:a/3"]]
    assert status == "completed"
    assert result["probe_verification"]["files"] == 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_probe_comparison_runs_off_the_event_loop(
    testing_session_local, db_session, restore_check_repository
):
    import asyncio
    import threading

    job = _probe_job(db_session, restore_check_repository, ["etc"])
    loop_thread = threading.get_ident()
    seen = []
    from app.services import restore_check_probe

    real = restore_check_probe.compare_restored_probe_paths

    def spy(*args, **kwargs):
        seen.append(threading.get_ident())
        return real(*args, **kwargs)

    with patch("app.services.restore_check_service.compare_restored_probe_paths", spy):
        await _run_probe_check(
            testing_session_local,
            restore_check_repository,
            job,
            {"etc/hosts": b"x"},
            _listing(("etc/hosts", b"x")),
        )
    assert seen and seen[0] != loop_thread
    assert asyncio.get_running_loop()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_resumed_agent_probe_check_says_content_is_not_compared(
    testing_session_local, db_session, agent_restore_check
):
    """CodeRabbit on #1754: the note is in the log of a check taken up after
    a restart too."""
    import asyncio

    from app.database.models import AgentJob
    from app.services.restore_check_service import AGENT_PROBE_NOT_COMPARED

    agent, repo, job = agent_restore_check
    db_session.commit()
    kept = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status="completed",
        payload={"operation": {"paths": ["etc"]}},
        result={},
    )
    db_session.add(kept)
    db_session.commit()

    with (
        patch("app.services.restore_check_service.SessionLocal", testing_session_local),
        patch(
            "app.services.restore_check_service.NotificationService"
            ".send_restore_check_completion",
            AsyncMock(),
        ),
    ):
        await asyncio.wait_for(
            RestoreCheckService().execute_restore_check(
                job.id, repo.id, kept_agent_job_id=kept.id
            ),
            10,
        )

    verification = testing_session_local()
    refreshed = resolve_maintenance_job(verification, job.id, "restore_check")
    assert AGENT_PROBE_NOT_COMPARED in Path(refreshed.log_file_path).read_text()
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_while_hashing_leaves_no_probe_verdict(
    testing_session_local, db_session, restore_check_repository
):
    job = _probe_job(db_session, restore_check_repository, ["etc"])
    from app.services import restore_check_probe

    real = restore_check_probe.compare_restored_probe_paths
    original_init = RestoreCheckService.__init__
    services = []

    def track(self):
        original_init(self)
        services.append(self)

    def cancelled_meanwhile(*args, **kwargs):
        services[0].cancelled_jobs.add(job.id)
        return real(*args, **kwargs)

    with (
        patch.object(RestoreCheckService, "__init__", track),
        patch(
            "app.services.restore_check_service.compare_restored_probe_paths",
            cancelled_meanwhile,
        ),
    ):
        _commands, (status, _error, result), log_text = await _run_probe_check(
            testing_session_local,
            restore_check_repository,
            job,
            {"etc/hosts": b"x"},
            _listing(("etc/hosts", b"y")),
        )
    assert status == "cancelled"
    assert "probe_verification" not in (result or {})
    assert "Content differs" not in log_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_each_of_several_pattern_probes_is_listed_on_its_own(
    testing_session_local, db_session, restore_check_repository
):
    job = _probe_job(db_session, restore_check_repository, ["etc", "sh:srv/*.db"])

    def listing(paths):
        return b"" if paths == ["sh:srv/*.db"] else _listing(("etc/hosts", b"x"))

    _commands, (status, error, _result), log_text = await _run_probe_check(
        testing_session_local,
        restore_check_repository,
        job,
        {"etc/hosts": b"x"},
        listing,
    )
    assert status == "failed"
    assert "Not in the archive: sh:srv/*.db" in log_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_while_hashing_wins_over_a_read_error(
    testing_session_local, db_session, restore_check_repository
):
    """CodeRabbit on #1754: the cancel removed what was being read."""
    job = _probe_job(db_session, restore_check_repository, ["etc"])
    original_init = RestoreCheckService.__init__
    services = []

    def track(self):
        original_init(self)
        services.append(self)

    def cancelled_then_gone(*_args, **_kwargs):
        services[0].cancelled_jobs.add(job.id)
        raise FileNotFoundError("etc/hosts")

    notify = AsyncMock()
    with (
        patch.object(RestoreCheckService, "__init__", track),
        patch(
            "app.services.restore_check_service.compare_restored_probe_paths",
            cancelled_then_gone,
        ),
        patch(
            "app.services.restore_check_service.NotificationService"
            ".send_restore_check_completion",
            notify,
        ),
    ):
        _commands, (status, _error, _result), _log = await _run_probe_check(
            testing_session_local,
            restore_check_repository,
            job,
            {"etc/hosts": b"x"},
            _listing(("etc/hosts", b"x")),
        )
    assert status == "cancelled"
    notify.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_restore_root_is_reopened_before_the_listing(
    testing_session_local, db_session, restore_check_repository
):
    """Borg 1 applies an archived `.` directory's mode to the restore root,
    which the listing runs in (CodeRabbit on #1754)."""
    import stat

    job = _probe_job(db_session, restore_check_repository, ["etc"])
    modes = []

    async def borg(*cmd, cwd=None, **_kwargs):
        if cmd[1] == "extract":
            (Path(cwd) / "etc").mkdir()
            (Path(cwd) / "etc/hosts").write_bytes(b"x")
            Path(cwd).chmod(0)
            return FakeRestoreCheckProcess(returncode=0)
        modes.append(stat.S_IMODE(Path(cwd).stat().st_mode))
        return FakeRestoreCheckProcess(
            returncode=0, stdout=_listing(("etc/hosts", b"x"))
        )

    with (
        _restore_check_patches(testing_session_local, borg),
        patch("app.services.restore_check_service.BorgRouter", FakeHashingBorgRouter),
    ):
        await RestoreCheckService().execute_restore_check(
            job.id, restore_check_repository.id
        )

    assert modes and modes[0] & 0o700 == 0o700
    verification = testing_session_local()
    assert (
        resolve_maintenance_job(verification, job.id, "restore_check").status
        == "completed"
    )
    verification.close()


@pytest.fixture
def agent_probe_check(testing_session_local, db_session, agent_restore_check):
    """Runs a probe check whose agent reports `result`: the queued operation,
    the check as it ended, and its log."""
    from app.services.repository_executor import RESTORE_PROBE_HASHES_CAPABILITY

    agent, repo, other = agent_restore_check
    other.status = "completed"  # only one check per repository at a time

    async def run(result, *, compares=True):
        if compares:
            agent.capabilities = [*agent.capabilities, RESTORE_PROBE_HASHES_CAPABILITY]
        job = _probe_job(db_session, repo, ["etc", "/srv/data"])
        queued = {}

        async def agent_restores(agent_job):
            queued.update(agent_job.payload["operation"])
            agent_job.status = "completed"
            agent_job.result = result

        await _run_agent_restore_check(
            testing_session_local, db_session, repo, job, agent_restores
        )
        db_session.expire_all()
        ended = resolve_maintenance_job(db_session, job.id, "restore_check")
        log_text = Path(ended.log_file_path).read_text(encoding="utf-8")
        last_check = db_session.get(Repository, repo.id).last_restore_check
        return queued, ended, log_text, last_check

    return run


def _counts(**counts):
    return {
        "files": 2,
        "bytes": 30,
        "missing": 0,
        "mismatched": 0,
        "absent_paths": 0,
        **counts,
    }


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("warning", [False, True])
async def test_an_agent_probe_check_stores_the_comparison(agent_probe_check, warning):
    queued, ended, log_text, last_check = await agent_probe_check(
        {
            "warning": warning,
            "verification": {"status": "verified", "summary": _counts()},
        }
    )
    assert queued["verify"] == {"kind": "probe_hashes", "paths": ["etc", "/srv/data"]}
    assert queued["paths"] == ["etc", "/srv/data"]
    assert ended.status == ("completed_with_warnings" if warning else "completed")
    assert ended.operation.result["probe_verification"] == _counts()
    assert "Verified 2 file(s), 30 bytes against the archive's SHA-256" in log_text
    assert "not compared" not in log_text
    assert last_check is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_problem_the_agent_found_fails_the_check(agent_probe_check):
    message = "Probe path verification failed: 1 file(s) with content that differs"
    _queued, ended, log_text, last_check = await agent_probe_check(
        {
            "warning": False,
            "verification": {
                "status": "failed",
                "message": message,
                "problems": ["Content differs from the archive: etc/hosts"],
                "summary": _counts(mismatched=1),
            },
        }
    )
    assert ended.status == "failed"
    assert ended.error_message == message
    assert ended.operation.result["probe_verification"] == _counts(mismatched=1)
    assert "Content differs from the archive: etc/hosts" in log_text
    assert last_check is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_agent_without_the_capability_is_not_asked_to_compare(
    agent_probe_check,
):
    queued, ended, log_text, _last = await agent_probe_check({}, compares=False)
    assert "verify" not in queued
    assert ended.status == "completed"
    assert "verifies the extract only" in log_text
    assert "probe_verification" not in (ended.operation.result or {})


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verification",
    [
        {"status": "verified"},
        {"status": "verified", "summary": {"files": 1}},
        {"status": "verified", "summary": _counts(files="2")},
        {"status": "verified", "summary": _counts(bytes=-1)},
    ],
)
async def test_a_verdict_without_counts_is_not_logged_as_compared(
    agent_probe_check, verification
):
    """An agent that does not know the verify kind answers "verified"."""
    _queued, ended, log_text, _last = await agent_probe_check(
        {"verification": verification}
    )
    assert ended.status == "completed"
    assert "verifies the extract only" in log_text
    assert "against the archive's SHA-256" not in log_text
    assert "probe_verification" not in (ended.operation.result or {})
