import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, mock_open, patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.database.models import Repository
from app.services.operations.job_facade import resolve_maintenance_job
from app.database.models import OperationBackupDetails
from tests.utils.operations import seed_job_operation
from app.services.delete_archive_service import (
    DeleteArchiveService,
    get_process_start_time,
)


class AsyncLineStream:
    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        async def generator():
            for line in self._lines:
                yield line

        return generator()


class FakeProcess:
    def __init__(self, pid=1234, returncode=0, stderr_lines=None):
        self.pid = pid
        self.returncode = returncode
        self.stderr = AsyncLineStream(stderr_lines or [])

    async def wait(self):
        await asyncio.sleep(0)
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


@pytest.fixture
def delete_service(tmp_path):
    with patch("app.services.delete_archive_service.settings") as mock_settings:
        mock_settings.data_dir = str(tmp_path)
        yield DeleteArchiveService()


@pytest.mark.unit
def test_get_process_start_time_parses_proc_stat():
    proc_stat = (
        "1234 (borg delete) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 98765 20"
    )
    with patch("builtins.open", mock_open(read_data=proc_stat)):
        assert get_process_start_time(1234) == 98765


@pytest.mark.unit
def test_get_process_start_time_returns_zero_on_error():
    with patch("builtins.open", side_effect=OSError("missing")):
        assert get_process_start_time(999) == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_execute_delete_marks_missing_repository_failed(
    delete_service, db_session_commit
):
    # No repository: `operations.repository_id` is a real foreign key, so the
    # "repository is gone" case is a row that names none.
    job = seed_job_operation(
        db_session_commit,
        "delete_archive",
        repository_id=None,
        archive_name="daily-1",
        status="pending",
    )
    db_session_commit.commit()
    db_session_commit.refresh(job)
    job_id = job.id

    with patch(
        "app.services.delete_archive_service.SessionLocal",
        return_value=db_session_commit,
    ):
        await delete_service.execute_delete(job_id, 999, "daily-1")

    refreshed = resolve_maintenance_job(db_session_commit, job_id, "delete_archive")
    assert refreshed.status == "failed"
    assert "Repository not found" in refreshed.error_message
    assert refreshed.completed_at is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_execute_delete_completes_and_persists_logs(
    delete_service, db_session_commit
):
    repo = Repository(
        name="Repo", path="/tmp/repo", encryption="none", repository_type="local"
    )
    db_session_commit.add(repo)
    db_session_commit.commit()
    db_session_commit.refresh(repo)

    job = seed_job_operation(
        db_session_commit,
        "delete_archive",
        repository_id=repo.id,
        archive_name="daily-1",
        status="pending",
    )
    # the backup that created the archive: its row must survive the delete
    backup = seed_job_operation(
        db_session_commit,
        "backup",
        repository_id=repo.id,
        status="completed",
        archive_name="daily-1",
    )
    db_session_commit.add_all([job, backup])
    db_session_commit.commit()
    db_session_commit.refresh(job)
    job_id, backup_id = job.id, backup.id

    process = FakeProcess(returncode=0, stderr_lines=[b"deleting archive\n", b"done\n"])
    execution = AsyncMock(return_value=process)

    with (
        patch(
            "app.services.delete_archive_service.SessionLocal",
            return_value=db_session_commit,
        ),
        patch(
            "app.services.delete_archive_service.asyncio.create_subprocess_exec",
            new=execution,
        ),
        patch(
            "app.services.delete_archive_service.get_process_start_time",
            return_value=555,
        ),
    ):
        await delete_service.execute_delete(job_id, repo.id, "daily-1")

    # Options end with "--" before the archive operand.
    cmd = list(execution.await_args.args)
    assert cmd[cmd.index("--") + 1 :] == ["/tmp/repo::daily-1"]
    refreshed = resolve_maintenance_job(db_session_commit, job_id, "delete_archive")
    assert refreshed.status == "completed"
    assert refreshed.progress == 100
    assert refreshed.has_logs is True
    assert refreshed.log_file_path is not None
    backup_row = db_session_commit.get(OperationBackupDetails, backup_id)
    assert backup_row is not None and backup_row.archive_pruned_at is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_execute_delete_marks_warning_exit_codes(
    delete_service, db_session_commit
):
    repo = Repository(
        name="Repo", path="/tmp/repo", encryption="none", repository_type="local"
    )
    db_session_commit.add(repo)
    db_session_commit.commit()
    db_session_commit.refresh(repo)

    job = seed_job_operation(
        db_session_commit,
        "delete_archive",
        repository_id=repo.id,
        archive_name="daily-1",
        status="pending",
    )
    db_session_commit.add(job)
    db_session_commit.commit()
    db_session_commit.refresh(job)
    job_id = job.id

    process = FakeProcess(returncode=100, stderr_lines=[b"warning line\n"])

    with (
        patch(
            "app.services.delete_archive_service.SessionLocal",
            return_value=db_session_commit,
        ),
        patch(
            "app.services.delete_archive_service.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ),
        patch(
            "app.services.delete_archive_service.get_process_start_time",
            return_value=123,
        ),
    ):
        await delete_service.execute_delete(job_id, repo.id, "daily-1")

    refreshed = resolve_maintenance_job(db_session_commit, job_id, "delete_archive")
    assert refreshed.status == "completed_with_warnings"
    assert "exit code 100" in refreshed.error_message


class RunningProcess:
    """A Borg that runs until it is told to exit."""

    def __init__(self, pid=4321):
        self.pid = pid
        self.returncode = None
        self.signals = []
        self._exited = asyncio.Event()
        self.stderr = self

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._exited.wait()
        raise StopAsyncIteration

    async def wait(self):
        await self._exited.wait()
        return self.returncode

    def terminate(self):
        self.signals.append("TERM")

    def kill(self):
        self.signals.append("KILL")
        self.exit(-9)

    def exit(self, returncode):
        if self.returncode is None:
            self.returncode = returncode
            self._exited.set()


def _other_session(session):
    return sessionmaker(autocommit=False, autoflush=False, bind=session.get_bind())()


async def _start_tracked_delete(delete_service, session, process):
    """A delete whose Borg is `process`, started and tracked."""
    repo = Repository(
        name="Repo", path="/tmp/repo", encryption="none", repository_type="local"
    )
    session.add(repo)
    session.commit()
    session.refresh(repo)
    job = seed_job_operation(
        session,
        "delete_archive",
        repository_id=repo.id,
        archive_name="daily-1",
        status="pending",
    )
    session.commit()
    session.refresh(job)
    job_id = job.id

    async def run():
        with (
            patch(
                "app.services.delete_archive_service.SessionLocal",
                return_value=session,
            ),
            patch(
                "app.services.delete_archive_service.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=process),
            ),
            patch(
                "app.services.delete_archive_service.get_process_start_time",
                return_value=123,
            ),
        ):
            await delete_service.execute_delete(job_id, repo.id, "daily-1")

    run_task = asyncio.create_task(run())
    for _ in range(500):
        if job_id in delete_service.running_processes:
            break
        await asyncio.sleep(0.01)
    assert job_id in delete_service.running_processes
    return job_id, run_task


def _status(session, job_id):
    session.expire_all()
    return resolve_maintenance_job(session, job_id, "delete_archive").status


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_delete_ends_borg_before_the_job_reads_cancelled(
    delete_service, db_session_commit
):
    process = RunningProcess()
    job_id, run_task = await _start_tracked_delete(
        delete_service, db_session_commit, process
    )
    canceller, reader = (
        _other_session(db_session_commit),
        _other_session(db_session_commit),
    )
    try:
        # the caller hands over a session that holds a connection
        canceller.execute(text("SELECT 1"))
        cancel_task = asyncio.create_task(
            delete_service.cancel_delete(job_id, canceller)
        )
        await asyncio.sleep(0.2)

        # Borg has the signal and still runs: neither the cancel nor the row
        # says it is over, and the wait holds no connection.
        assert process.signals == ["TERM"]
        assert not cancel_task.done()
        assert not canceller.in_transaction()
        assert _status(reader, job_id) == "running"

        process.exit(-15)
        assert await cancel_task is True
        await run_task

        assert _status(reader, job_id) == "cancelled"
        job = resolve_maintenance_job(reader, job_id, "delete_archive")
        assert job.progress_message == "Archive deletion cancelled"
        assert job.completed_at is not None
        assert job_id not in delete_service.running_processes
        assert job_id not in delete_service.cancel_requested
    finally:
        process.exit(-9)
        await asyncio.gather(run_task, return_exceptions=True)
        canceller.close()
        reader.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_second_cancel_delete_while_borg_is_ending_is_harmless(
    delete_service, db_session_commit
):
    process = RunningProcess()
    job_id, run_task = await _start_tracked_delete(
        delete_service, db_session_commit, process
    )
    canceller, reader = (
        _other_session(db_session_commit),
        _other_session(db_session_commit),
    )
    try:
        first = asyncio.create_task(delete_service.cancel_delete(job_id, canceller))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(delete_service.cancel_delete(job_id, canceller))
        await asyncio.sleep(0.05)
        assert not first.done() and not second.done()

        process.exit(-15)
        assert await first is True
        assert await second is True
        await run_task

        assert "KILL" not in process.signals
        assert _status(reader, job_id) == "cancelled"
    finally:
        process.exit(-9)
        await asyncio.gather(run_task, return_exceptions=True)
        canceller.close()
        reader.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_delete_marks_the_row_when_no_process_is_tracked(
    delete_service, db_session
):
    """Borg is not spawned yet: the run's heartbeat reads the mark."""
    job = seed_job_operation(
        db_session,
        "delete_archive",
        repository_id=1,
        archive_name="daily-1",
        status="running",
        started_at=datetime.utcnow(),
    )
    db_session.commit()
    db_session.refresh(job)

    assert await delete_service.cancel_delete(job.id, db_session) is False

    db_session.refresh(job)
    assert job.status == "cancelled"
    assert job.id not in delete_service.cancel_requested

    # A caller that asks again is told the same until Borg is tracked, and
    # then ends it.
    assert await delete_service.cancel_delete(job.id, db_session) is False
    process = RunningProcess()
    delete_service.running_processes[job.id] = process
    again = asyncio.create_task(delete_service.cancel_delete(job.id, db_session))
    await asyncio.sleep(0.05)
    assert process.signals == ["TERM"] and not again.done()
    process.exit(-15)
    assert await again is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_delete_after_borg_ended_sends_no_signal(
    delete_service, db_session
):
    job = seed_job_operation(
        db_session,
        "delete_archive",
        repository_id=1,
        archive_name="daily-1",
        status="running",
        started_at=datetime.utcnow(),
    )
    db_session.commit()
    db_session.refresh(job)
    process = RunningProcess()
    process.exit(0)
    delete_service.running_processes[job.id] = process

    assert await delete_service.cancel_delete(job.id, db_session) is False

    assert process.signals == []
    assert job.id not in delete_service.cancel_requested


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_that_finished_before_the_cancel_signal_keeps_its_verdict(
    delete_service, db_session_commit
):
    """Borg deleted the archive and exits 0 although it was signalled: the
    job completed, and the backup of the archive is marked."""
    process = RunningProcess()
    job_id, run_task = await _start_tracked_delete(
        delete_service, db_session_commit, process
    )
    canceller, reader = (
        _other_session(db_session_commit),
        _other_session(db_session_commit),
    )
    try:
        cancel_task = asyncio.create_task(
            delete_service.cancel_delete(job_id, canceller)
        )
        await asyncio.sleep(0.05)
        assert process.signals == ["TERM"]

        process.exit(0)
        assert await cancel_task is True
        await run_task

        assert _status(reader, job_id) == "completed"
    finally:
        process.exit(-9)
        await asyncio.gather(run_task, return_exceptions=True)
        canceller.close()
        reader.close()
