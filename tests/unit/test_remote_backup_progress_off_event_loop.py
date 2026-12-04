"""A remote backup writes its progress off the event loop.

While Borg runs on the remote host, every progress report it printed was
written on the loop with the job's own session, after a query for the job: a
write lock held elsewhere, a locked row or a pool with no free connection then
held every request of the process until it was free. Now one write is under
way at a time, and the newest values follow it.

The waits are laid out as in `tests/utils/off_loop.py`: no test depends on
how long anything takes. The tests run on SQLite and, with
BORG_TEST_POSTGRES_URL set, on PostgreSQL.
"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

import app.services.remote_backup_service as remote_module
from app.database.models import Repository, SSHConnection, SSHKey
from app.services.operations.backup_facade import resolve_backup_job
from app.services.remote_backup_service import RemoteBackupService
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

EXPECTED_SIZE = 100_000


class RemoteBackupDatabase(Database):
    def job(self, job_id: int) -> dict:
        """The backup as another connection sees it."""
        with Session(self.side) as session:
            job = resolve_backup_job(session, job_id)
            return {"nfiles": job.nfiles, "progress_percent": job.progress_percent}


def _database(request, tmp_path, lock_wait_seconds=20):
    yield from databases(
        request.param, tmp_path, lock_wait_seconds, cls=RemoteBackupDatabase
    )


@pytest.fixture(params=KINDS)
def database(request, tmp_path):
    yield from _database(request, tmp_path)


@pytest.fixture(params=KINDS)
def impatient_database(request, tmp_path):
    """The app's connections give up on a lock after a second."""
    yield from _database(request, tmp_path, IMPATIENT_SECONDS)


class RemoteBackups:
    """The SSH command of a remote backup, run by the real service against
    `database`, with a Borg the test drives."""

    def __init__(self, database, tmp_path) -> None:
        self.database = database
        self.tmp_path = tmp_path
        self.service = RemoteBackupService()
        self.process = None
        self.task = None
        self.session = None

    def ssh(self, *command, **kwargs) -> Process:
        return self.process

    async def start(self):
        """A remote backup up to the point where its Borg runs."""
        with self.database.sessions() as session:
            key = SSHKey(name="key", public_key="ssh-ed25519 AAAA", private_key="x")
            session.add(key)
            session.flush()
            connection = SSHConnection(
                host="backup-source", username="user", ssh_key_id=key.id
            )
            repository = Repository(
                name="repo",
                path="/repos/remote",
                encryption="none",
                repository_type="ssh",
                compression="lz4",
            )
            session.add_all([connection, repository])
            session.flush()
            connection_id = connection.id
            job_id = seed_job_operation(
                session,
                "backup",
                repository="/repos/remote",
                status="running",
                total_expected_size=EXPECTED_SIZE,
            ).id
            session.commit()
        self.process = Process()
        self.session = self.database.sessions()
        connection = self.session.get(SSHConnection, connection_id)
        self.task = asyncio.ensure_future(
            self.service._execute_ssh_command(
                connection,
                "borg create --progress --json --log-json",
                job_id,
                self.session,
            )
        )
        await until(
            lambda: self.process.stderr.asked == 1 or self.task.done(),
            "the backup reads Borg's output",
        )
        assert not self.task.done(), self.task
        return job_id, self.process, self.task

    async def end(self) -> None:
        if self.process is not None:
            self.process.exits()
        if self.task is not None:
            if not self.task.done():
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.session is not None:
            self.session.close()


async def _backups(database, tmp_path, monkeypatch):
    backups = RemoteBackups(database, tmp_path)
    key_file = tmp_path / "key"

    def key_to_file(ssh_key):
        key_file.write_text("key")
        return str(key_file)

    monkeypatch.setattr(remote_module, "write_ssh_key_to_tempfile", key_to_file)
    monkeypatch.setattr(remote_module, "host_key_ssh_opts", lambda *args: [])
    monkeypatch.setattr(
        remote_module.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=backups.ssh),
    )
    try:
        yield backups
    finally:
        await backups.end()


@pytest.fixture
async def backups(database, tmp_path, monkeypatch):
    async for backups in _backups(database, tmp_path, monkeypatch):
        yield backups


@pytest.fixture
async def impatient_backups(impatient_database, tmp_path, monkeypatch):
    async for backups in _backups(impatient_database, tmp_path, monkeypatch):
        yield backups


def _prints_progress(process: Process, files: int) -> None:
    process.stderr.prints(
        json.dumps(
            {
                "type": "archive_progress",
                "original_size": files * 1000,
                "compressed_size": files * 500,
                "deduplicated_size": files * 250,
                "nfiles": files,
            }
        ).encode()
    )


async def _prints_until_written(process, database, job_id, at_least: int) -> int:
    """Borg prints progress, `at_least` and then more, until a write of
    the backup has carried `at_least` or more; what it printed last is returned."""
    deadline = asyncio.get_running_loop().time() + 20
    files = at_least
    while True:
        _prints_progress(process, files)
        await until(
            lambda: process.stderr.has_read(process.stderr.printed),
            "the backup reads the line",
        )
        if (database.job(job_id)["nfiles"] or 0) >= at_least:
            return files
        assert asyncio.get_running_loop().time() < deadline, "never written"
        await asyncio.sleep(0.005)
        files += 1


def _written(files: int) -> dict:
    return {"nfiles": files, "progress_percent": min(100.0, float(files))}


# --- the loop runs while the backup waits ------------------------------------


@pytest.mark.unit
async def test_the_loop_runs_while_a_progress_write_waits_for_a_lock(database, backups):
    """Another writer holds SQLite's write lock, or on PostgreSQL the locks
    of the backup's rows: the write waits in a thread and the backup goes on
    reading Borg's output."""
    job_id, process, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        _prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        assert held.still_held(), "the progress write waited on the loop"

        _prints_progress(process, 2)
        await until(lambda: process.stderr.has_read(2), "the backup reads on")
        assert held.still_held()
        assert not database.job(job_id)["nfiles"]
    finally:
        held.release()

    await until(
        lambda: database.job(job_id) == _written(2), "the newest progress is written"
    )
    process.exits(0)
    assert (await task)["success"] is True


@pytest.mark.unit
async def test_the_newest_progress_follows_the_write_under_way(database, backups):
    """Lines keep coming while a write waits: the backup has one write under
    way, not one per line. When that one has ended the newest values are
    written, also when Borg prints nothing more for a while."""
    job_id, process, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        for files in range(1, 11):
            _prints_progress(process, files)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        await until(
            lambda: process.stderr.has_read(10) or not held.still_held(),
            "the backup has read every line",
        )
        await a_while()

        assert held.still_held(), "the progress write waited on the loop"
        assert database.statements.writes_under_way() == 1
    finally:
        held.release()

    # Borg is silent now, and still runs
    await until(
        lambda: database.job(job_id) == _written(10), "the newest progress is written"
    )
    assert not task.done()
    process.exits(0)
    assert (await task)["success"] is True


@pytest.mark.unit
async def test_a_remote_backup_holds_no_connection_while_borg_runs(database, backups):
    job_id, process, task = await backups.start()
    await until(
        lambda: database.engine.pool.checkedout() == 0,
        "the backup has given its connection back",
    )
    written = await _prints_until_written(process, database, job_id, 1)
    await until(
        lambda: database.job(job_id) == _written(written),
        "what it printed last is written: no write is under way or to follow",
    )
    await until(
        lambda: database.engine.pool.checkedout() == 0,
        "the backup holds no connection between two writes",
    )
    await a_while()
    assert database.engine.pool.checkedout() == 0

    process.exits(0)
    assert (await task)["success"] is True


@pytest.mark.unit
async def test_no_statement_runs_on_the_loop_while_borg_runs(database, backups):
    """Neither the progress writes nor a query for the job per line."""
    job_id, process, task = await backups.start()
    database.statements.watch_from_the_loop()

    written = await _prints_until_written(process, database, job_id, 1)
    await _prints_until_written(process, database, job_id, written + 1)
    on_loop = database.statements.stop_watching()

    assert on_loop == []
    assert database.statements.checkouts_on_loop == 0

    process.exits(0)
    assert (await task)["success"] is True


# --- best effort --------------------------------------------------------------


@pytest.mark.unit
async def test_a_failed_progress_write_does_not_fail_the_backup(
    impatient_database, impatient_backups
):
    """The lock outlasts the wait of the backup's connection, so the write
    fails. The backup goes on and the next write carries the newer values."""
    database, backups = impatient_database, impatient_backups
    job_id, process, task = await backups.start()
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
        result = await task

    assert result["success"] is True
    assert database.job(job_id) == _written(written)
    failed = [
        warning
        for warning in warnings(logs)
        if warning["event"] == "Job's periodic database turn failed"
    ]
    assert len(failed) == 1
    assert failed[0]["job_id"] == job_id
    assert "OperationalError" in failed[0]["reason"]


# --- order against what the backup writes next -------------------------------


@pytest.mark.unit
async def test_a_cancelled_remote_backup_ends_after_its_write_under_way(
    database, backups
):
    """The task is cancelled while a progress write waits for a lock. It
    ends only when that write and the one to follow it have ended, and
    nothing of the backup is written after the task has ended: what handles
    the cancellation writes the job's state on the same session next."""
    job_id, process, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        _prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        _prints_progress(process, 2)
        await until(lambda: process.stderr.has_read(2), "the backup reads on")

        task.cancel()
        await a_while()
        assert not task.done()
        assert held.still_held(), "the progress write waited on the loop"
    finally:
        held.release()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count
    assert database.job(job_id) == _written(2)

    await every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


@pytest.mark.unit
async def test_a_stream_that_fails_ends_the_command_while_borg_still_runs(
    database, backups
):
    """Reading stdout fails while Borg runs on and stderr stays open. The
    command fails at once, as it did: it does not wait for a stream that may
    never end. The write under way has ended before. Stderr is read on, as
    the other stream was, so that Borg is not held by a pipe nobody reads;
    the progress it still prints is not written."""
    job_id, process, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        _prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        process.stdout.breaks(OSError("the stream broke"))
        await a_while()
        assert not task.done()
        assert held.still_held(), "the progress write waited on the loop"
    finally:
        held.release()

    result = await ended(task, "the command ends while stderr is still open")
    statements_when_it_ended = database.statements.count
    assert result["success"] is False
    assert result["error"] == "the stream broke"
    assert process.returncode is None
    assert database.job(job_id) == _written(1)

    _prints_progress(process, 2)
    await until(lambda: process.stderr.has_read(2), "stderr is read on")
    await every_thread_is_free()
    assert database.statements.count == statements_when_it_ended
