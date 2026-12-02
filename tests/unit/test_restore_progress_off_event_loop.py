"""A running restore writes its progress off the event loop, to a local
destination and to one over SSH.

While Borg extracts, a restore wrote its progress every two seconds on the
loop with the job's own session: a write lock held elsewhere, a locked row or
a pool with no free connection then held every request of the process until
it was free.

The waits are laid out as in `tests/utils/off_loop.py`: no test depends on
how long anything takes. The tests run on SQLite and, with
BORG_TEST_POSTGRES_URL set, on PostgreSQL.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

import app.services.restore_service as restore_module
from app.database.models import Repository, SSHConnection
from app.services.operations.restore_facade import resolve_restore_job
from app.services.restore_service import RestoreService
from tests.utils.off_loop import (
    IMPATIENT_SECONDS,
    KINDS,
    Database,
    Process,
    a_while,
    databases,
    ended,
    every_thread_is_free,
    until,
    warnings,
)
from tests.utils.operations import seed_job_operation

ARCHIVE = "archive-1"
TOTAL = 1_000_000


class RestoreDatabase(Database):
    def job(self, job_id: int) -> dict:
        """The restore as another connection sees it."""
        with Session(self.side) as session:
            job = resolve_restore_job(session, job_id)
            return {"status": job.status, "restored_size": job.restored_size}

    def stored_progress(self, job_id: int):
        """The progress as the row has it, not as the job reads it."""
        with Session(self.side) as session:
            return resolve_restore_job(session, job_id).operation.progress_percent


def _database(request, tmp_path, monkeypatch, lock_wait_seconds=20):
    for database in databases(
        request.param, tmp_path, lock_wait_seconds, cls=RestoreDatabase
    ):
        monkeypatch.setattr(restore_module, "SessionLocal", database.sessions)
        yield database


@pytest.fixture(params=KINDS)
def database(request, tmp_path, monkeypatch):
    yield from _database(request, tmp_path, monkeypatch)


@pytest.fixture(params=KINDS)
def impatient_database(request, tmp_path, monkeypatch):
    """The app's connections give up on a lock after a second."""
    yield from _database(request, tmp_path, monkeypatch, IMPATIENT_SECONDS)


@pytest.fixture(params=["local", "ssh"])
def destination(request) -> str:
    return request.param


class Restores:
    """Restores run by the real service against `database`, each with a
    Borg the test drives."""

    def __init__(self, database, destination: str, tmp_path) -> None:
        self.database = database
        self.destination = destination
        self.tmp_path = tmp_path
        self.service = RestoreService()
        self.process = None
        self.task = None
        # connections the app held when it started Borg
        self.checked_out_at_start = []

    def borg(self, *command, **kwargs) -> Process:
        self.checked_out_at_start.append(self.database.engine.pool.checkedout())
        return self.process

    async def start(self):
        """A restore up to the point where its Borg runs."""
        repo_path = str(self.tmp_path / "repo")
        with self.database.sessions() as session:
            session.add(
                Repository(
                    name="repo",
                    path=repo_path,
                    encryption="none",
                    repository_type="local",
                    compression="lz4",
                )
            )
            connection = SSHConnection(host="restore-target", username="user")
            session.add(connection)
            session.flush()
            connection_id = connection.id
            job_id = seed_job_operation(
                session,
                "restore",
                repository=repo_path,
                archive=ARCHIVE,
                destination=str(self.tmp_path / "destination"),
                status="pending",
            ).id
            session.commit()
        self.process = Process()
        if self.destination == "local":
            run = self.service._execute_local_to_local(
                job_id, repo_path, ARCHIVE, str(self.tmp_path / "destination")
            )
        else:
            run = self.service._execute_local_to_ssh(
                job_id,
                repo_path,
                ARCHIVE,
                "/remote/destination",
                destination_connection_id=connection_id,
            )
        self.task = asyncio.ensure_future(run)
        await until(
            lambda: self.process.stderr.asked == 1 or self.task.done(),
            "the restore reads Borg's output",
        )
        assert not self.task.done(), self.task
        return job_id, self.process, self.task

    async def end(self) -> None:
        if self.process is not None:
            self.process.exits()
        if self.task is not None and not self.task.done():
            self.task.cancel()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)


async def _restores(database, destination, tmp_path, monkeypatch):
    restores = Restores(database, destination, tmp_path)
    monkeypatch.setattr(
        restore_module, "build_repository_borg_env", lambda *args, **kwargs: ({}, None)
    )
    monkeypatch.setattr(
        restore_module.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=restores.borg),
    )
    monkeypatch.setattr(
        restore_module,
        "notification_service",
        SimpleNamespace(
            send_restore_success=AsyncMock(), send_restore_failure=AsyncMock()
        ),
    )
    mount_root = tmp_path / "mounts"
    mount_root.mkdir()
    monkeypatch.setattr(
        "app.services.mount_service.mount_service.mount_ssh_paths_shared",
        AsyncMock(return_value=(str(mount_root), [("ssh-mount", "target")])),
    )
    monkeypatch.setattr("app.services.mount_service.mount_service.unmount", AsyncMock())
    try:
        yield restores
    finally:
        await restores.end()


@pytest.fixture
async def restores(database, destination, tmp_path, monkeypatch):
    async for restores in _restores(database, destination, tmp_path, monkeypatch):
        yield restores


@pytest.fixture
async def impatient_restores(impatient_database, destination, tmp_path, monkeypatch):
    async for restores in _restores(
        impatient_database, destination, tmp_path, monkeypatch
    ):
        yield restores


def _restored(step: int) -> int:
    return step * 1000


def _prints_progress(process: Process, step: int) -> None:
    process.stderr.prints(
        json.dumps(
            {
                "type": "progress_percent",
                "current": _restored(step),
                "total": TOTAL,
                "info": [f"data/file-{step}"],
                "finished": False,
            }
        ).encode()
    )


async def _prints_until_written(process, database, job_id, at_least: int) -> int:
    """Borg prints progress, `at_least` and then more, until a write of
    the restore has carried `at_least` or more; what it printed last is returned."""
    deadline = asyncio.get_running_loop().time() + 20
    step = at_least
    while True:
        _prints_progress(process, step)
        await until(
            lambda: process.stderr.has_read(process.stderr.printed),
            "the restore reads the line",
        )
        if (database.job(job_id)["restored_size"] or 0) >= _restored(at_least):
            return step
        assert asyncio.get_running_loop().time() < deadline, "never written"
        await asyncio.sleep(0.005)
        step += 1


def _write_at_every_line(monkeypatch) -> None:
    monkeypatch.setattr(restore_module, "PROGRESS_WRITE_INTERVAL", 0)


# --- the loop runs while the restore waits -----------------------------------


@pytest.mark.unit
async def test_the_loop_runs_while_a_progress_write_waits_for_a_lock(
    database, restores, monkeypatch
):
    """Another writer holds SQLite's write lock, or on PostgreSQL the locks
    of the restore's rows: the write waits in a thread and the restore goes
    on reading Borg's output."""
    _write_at_every_line(monkeypatch)
    job_id, process, task = await restores.start()
    held = database.hold_writes(job_id)
    try:
        _prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        assert held.still_held(), "the progress write waited on the loop"

        _prints_progress(process, 2)
        await until(lambda: process.stderr.has_read(2), "the restore reads on")
        assert held.still_held()
        assert not database.job(job_id)["restored_size"]
    finally:
        held.release()

    await until(
        lambda: database.job(job_id)["restored_size"] == _restored(2),
        "the newest progress is written",
    )
    process.exits(0)
    await task
    assert database.job(job_id) == {
        "status": "completed",
        "restored_size": _restored(2),
    }


@pytest.mark.unit
async def test_a_restore_holds_no_connection_once_borg_runs(database, restores):
    """Not even the one of its start: it is given back before Borg is
    started."""
    job_id, process, task = await restores.start()
    assert restores.checked_out_at_start == [0]
    await a_while()
    assert database.engine.pool.checkedout() == 0

    process.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"


@pytest.mark.unit
async def test_the_loop_runs_while_a_restore_waits_for_a_connection(
    database, restores, monkeypatch
):
    """Every connection of the pool is held. Between two writes the restore
    holds none itself, so its next write waits for one, in its thread."""
    _write_at_every_line(monkeypatch)
    job_id, process, task = await restores.start()
    held = await database.hold_every_connection()
    try:
        _prints_progress(process, 1)
        _prints_progress(process, 2)
        await until(
            lambda: process.stderr.has_read(2) or not held.still_held(),
            "the restore reads on while it has no connection",
        )
        await a_while()
        assert held.still_held(), "the restore waited for a connection on the loop"
        assert not database.job(job_id)["restored_size"]
    finally:
        held.release()

    await until(
        lambda: database.job(job_id)["restored_size"] == _restored(2),
        "the newest progress is written",
    )
    process.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"


@pytest.mark.unit
async def test_no_statement_runs_on_the_loop_while_borg_runs(
    database, restores, monkeypatch
):
    _write_at_every_line(monkeypatch)
    job_id, process, task = await restores.start()
    database.statements.watch_from_the_loop()

    written = await _prints_until_written(process, database, job_id, 1)
    await _prints_until_written(process, database, job_id, written + 1)
    on_loop = database.statements.stop_watching()

    assert on_loop == []
    assert database.statements.checkouts_on_loop == 0

    process.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"


# --- best effort --------------------------------------------------------------


@pytest.mark.unit
async def test_a_failed_progress_write_does_not_fail_the_restore(
    impatient_database, impatient_restores, monkeypatch
):
    """The lock outlasts the wait of the restore's connection, so the write
    fails. The restore goes on, the next write carries the newer values, and
    the job ends as Borg ended."""
    database, restores = impatient_database, impatient_restores
    _write_at_every_line(monkeypatch)
    job_id, process, task = await restores.start()
    with capture_logs() as logs:
        held = database.hold_writes(job_id)
        try:
            _prints_progress(process, 1)
            await until(
                lambda: warnings(logs) or not held.still_held(),
                "the progress write gave up on the lock",
            )
            assert held.still_held(), "the progress write waited on the loop"
        finally:
            held.release()

        written = await _prints_until_written(process, database, job_id, 2)
        process.exits(0)
        await task

    assert database.job(job_id) == {
        "status": "completed",
        "restored_size": _restored(written),
    }
    failed = [
        warning
        for warning in warnings(logs)
        if warning["event"] == "Job's periodic database turn failed"
    ]
    assert len(failed) == 1
    assert failed[0]["job_id"] == job_id
    assert "OperationalError" in failed[0]["reason"]


# --- order against what the restore writes next ------------------------------


@pytest.mark.unit
async def test_a_cancelled_restore_ends_after_its_write_under_way(
    database, restores, monkeypatch
):
    """The restore's task is cancelled while a progress write waits for a
    lock. The task ends only when that write and the one to follow it have
    ended, and nothing of the restore is written after the task has ended."""
    _write_at_every_line(monkeypatch)
    job_id, process, task = await restores.start()
    held = database.hold_writes(job_id)
    try:
        _prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        _prints_progress(process, 2)
        await until(lambda: process.stderr.has_read(2), "the restore reads on")

        task.cancel()
        await a_while()
        assert not task.done()
        assert held.still_held(), "the progress write waited on the loop"
    finally:
        held.release()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count
    assert database.job(job_id)["restored_size"] == _restored(2)

    await every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


# --- what is stored ----------------------------------------------------------


@pytest.mark.unit
async def test_a_restore_without_progress_leaves_its_progress_empty(database, restores):
    """Borg fails before it reports any progress. The restore reads an empty
    progress as 0; that 0 is not stored for it."""
    job_id, process, task = await restores.start()

    process.exits(2)
    await task

    assert database.job(job_id)["status"] == "failed"
    assert database.stored_progress(job_id) is None


@pytest.mark.unit
async def test_a_stream_that_fails_fails_the_restore_while_borg_still_runs(
    database, restores, monkeypatch
):
    """Reading stderr fails while Borg runs on and stdout stays open. The
    restore fails at once, as it did, with the progress it had reached: it
    does not wait for a stream that may never end. Stdout is read on, as it
    was, so that Borg is not held by a pipe nobody reads."""
    _write_at_every_line(monkeypatch)
    job_id, process, task = await restores.start()
    await _prints_until_written(process, database, job_id, 1)

    process.stderr.breaks(ValueError("the stream broke"))
    await ended(task, "the restore ends while stdout is still open")

    assert process.returncode is None
    job = database.job(job_id)
    assert job["status"] == "failed"
    assert job["restored_size"] >= _restored(1)

    process.stdout.prints(b"still extracting")
    await until(lambda: process.stdout.has_read(1), "stdout is read on")
