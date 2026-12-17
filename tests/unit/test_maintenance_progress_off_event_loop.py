"""A running check, compact, prune or archive delete does its periodic
database work off the event loop, on Borg 1 and Borg 2 (the archive delete
has a service of its own on Borg 1 only).

While Borg runs, check and compact write their progress every few seconds,
and all of them read their status for a cancel request. That ran on the loop
with the job's own session: a write lock held elsewhere, a locked row or a
pool with no free connection then held every request of the process until it
was free.

The waits are laid out as in `tests/utils/off_loop.py`: no test depends on
how long anything takes. The tests run on SQLite and, with
BORG_TEST_POSTGRES_URL set, on PostgreSQL.
"""

import asyncio
import json
import threading
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

import app.services.check_service as check_v1
import app.services.compact_service as compact_v1
import app.services.delete_archive_service as delete_v1
import app.services.prune_service as prune_v1
import app.services.v2.check_service as check_v2
import app.services.v2.compact_service as compact_v2
import app.services.v2.prune_service as prune_v2
from app.database.models import Repository
from app.services.borg_job_record import JobWrites
from app.services.operations.job_facade import resolve_maintenance_job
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


@dataclass(frozen=True)
class Service:
    """One of the services, as the tests drive it."""

    name: str
    module: object
    service_class: str
    operation: str
    borg_version: int
    writes_progress: bool

    def __str__(self) -> str:
        return self.name

    def run(self, service, job_id: int, repository_id: int):
        if self.operation == "prune":
            return service.execute_prune(job_id, repository_id, 0, 1, 0, 0, 0, 0)
        if self.operation == "delete_archive":
            return service.execute_delete(job_id, repository_id, ARCHIVE)
        return getattr(service, f"execute_{self.operation}")(job_id, repository_id)

    def prints_progress(self, process: Process, step: int) -> None:
        """A line the job reads; for check and compact one with progress."""
        if self.operation == "prune":
            process.stdout.prints(f"Keeping archive: archive-{step}".encode())
            return
        if self.operation == "delete_archive":
            process.stderr.prints(f"Deleting segment {step}".encode())
            return
        process.stderr.prints(
            json.dumps(
                {
                    "type": "progress_percent",
                    "message": "Working",
                    "operation": 2,
                    "current": step,
                    "total": 1000,
                    "finished": False,
                }
            ).encode()
        )

    def reads(self, process: Process):
        """The output the test prints on."""
        return process.stdout if self.operation == "prune" else process.stderr


SERVICES = [
    Service("check-1", check_v1, "CheckService", "check", 1, True),
    Service("check-2", check_v2, "CheckV2Service", "check", 2, True),
    Service("compact-1", compact_v1, "CompactService", "compact", 1, True),
    Service("compact-2", compact_v2, "CompactV2Service", "compact", 2, True),
    Service("prune-1", prune_v1, "PruneService", "prune", 1, False),
    Service("prune-2", prune_v2, "PruneV2Service", "prune", 2, False),
    Service("delete-1", delete_v1, "DeleteArchiveService", "delete_archive", 1, False),
]
WRITING = [service for service in SERVICES if service.writes_progress]
ARCHIVE = "archive-1"


def _message(step: int) -> str:
    return f"Working ({step}/1000)"


class MaintenanceDatabase(Database):
    def job(self, job_id: int, operation: str) -> dict:
        """The job as another connection sees it."""
        with Session(self.side) as session:
            job = resolve_maintenance_job(session, job_id, operation)
            return {"status": job.status, "progress_message": job.progress_message}

    def stored_progress(self, job_id: int, operation: str):
        """The progress as the row has it, not as the job reads it."""
        with Session(self.side) as session:
            job = resolve_maintenance_job(session, job_id, operation)
            return job.operation.progress_percent

    def set_status(self, job_id: int, operation: str, status: str) -> None:
        with Session(self.side) as session:
            resolve_maintenance_job(session, job_id, operation).status = status
            session.commit()


class Jobs:
    """Jobs of one service run against `database`, each with a Borg the test
    drives."""

    def __init__(self, database, kind: Service, service, tmp_path) -> None:
        self.database = database
        self.kind = kind
        self.service = service
        self.tmp_path = tmp_path
        self.processes = {}
        self.tasks = []

    def process_for(self, *command, **kwargs) -> Process:
        [process] = [
            process
            for path, process in self.processes.items()
            if path in map(str, command) or f"{path}::{ARCHIVE}" in map(str, command)
        ]
        return process

    async def start(self, name: str = "repo"):
        """A job up to the point where its Borg runs."""
        repo_path = str(self.tmp_path / name)
        with self.database.sessions() as session:
            repository = Repository(
                name=name,
                path=repo_path,
                encryption="none",
                repository_type="local",
                compression="lz4",
                borg_version=self.kind.borg_version,
            )
            session.add(repository)
            session.flush()
            repository_id = repository.id
            job_id = seed_job_operation(
                session,
                self.kind.operation,
                repository_id=repository_id,
                status="pending",
            ).id
            session.commit()
        process = self.processes[repo_path] = Process()
        task = asyncio.ensure_future(self.kind.run(self.service, job_id, repository_id))
        self.tasks.append(task)
        reads = self.kind.reads(process)
        await until(
            lambda: reads.asked == 1 or task.done(), "the job reads Borg's output"
        )
        assert not task.done(), task
        return job_id, process, task

    async def end(self) -> None:
        for process in self.processes.values():
            process.exits()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class Heartbeats:
    """The heartbeat's reads: in which thread, and when one waits or fails."""

    def __init__(self, module, monkeypatch) -> None:
        self.threads = []
        self.begun = []
        self.ended = []
        self.failing = threading.Event()
        self.failed = 0
        self.waiting = threading.Event()
        self.go_on = threading.Event()
        self.go_on.set()
        read = module.refresh_job

        def refresh(db, job):
            self.begun.append(threading.get_ident())
            try:
                if self.failing.is_set():
                    self.failed += 1
                    raise OperationalError(
                        "SELECT", {}, Exception("the database is away")
                    )
                if not self.go_on.is_set():
                    self.waiting.set()
                    assert self.go_on.wait(30)
                read(db, job)
                self.threads.append(threading.get_ident())
            finally:
                self.ended.append(threading.get_ident())

        monkeypatch.setattr(module, "refresh_job", refresh)


@pytest.fixture(params=SERVICES, ids=str)
def kind(request) -> Service:
    return request.param


def _database(request, tmp_path, monkeypatch, lock_wait_seconds=20):
    for database in databases(
        request.param, tmp_path, lock_wait_seconds, cls=MaintenanceDatabase
    ):
        for module in (
            check_v1,
            check_v2,
            compact_v1,
            compact_v2,
            prune_v1,
            prune_v2,
            delete_v1,
        ):
            monkeypatch.setattr(module, "SessionLocal", database.sessions)
        yield database


@pytest.fixture(params=KINDS)
def database(request, tmp_path, monkeypatch):
    yield from _database(request, tmp_path, monkeypatch)


@pytest.fixture(params=KINDS)
def impatient_database(request, tmp_path, monkeypatch):
    """The app's connections give up on a lock after a second."""
    yield from _database(request, tmp_path, monkeypatch, IMPATIENT_SECONDS)


@pytest.fixture
def heartbeats(kind, monkeypatch) -> Heartbeats:
    return Heartbeats(kind.module, monkeypatch)


async def _jobs(database, kind, tmp_path, monkeypatch):
    module = kind.module
    data_dir = tmp_path / "data-dir"
    data_dir.mkdir(exist_ok=True)
    settings = MagicMock()
    settings.data_dir = str(data_dir)
    monkeypatch.setattr(module, "settings", settings)
    monkeypatch.setattr(
        module, "build_repository_borg_env", lambda *args, **kwargs: ({}, None)
    )
    for name in ("get_process_start_time", "_get_process_start_time"):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, lambda pid: None)
    if kind.borg_version == 2:
        monkeypatch.setattr(module, "_get_borg2_binary", lambda: "borg2")
        monkeypatch.setattr(module, "ensure_borg2_repository_url", lambda path: None)
    if hasattr(module, "NotificationService"):
        notifications = MagicMock()
        notifications.send_check_completion = AsyncMock()
        monkeypatch.setattr(module, "NotificationService", notifications)
    service = getattr(module, kind.service_class)()
    jobs = Jobs(database, kind, service, tmp_path)
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=jobs.process_for),
    )
    try:
        yield jobs
    finally:
        await jobs.end()


@pytest.fixture
async def jobs(database, kind, tmp_path, monkeypatch):
    async for jobs in _jobs(database, kind, tmp_path, monkeypatch):
        yield jobs


@pytest.fixture
async def impatient_jobs(impatient_database, kind, tmp_path, monkeypatch):
    async for jobs in _jobs(impatient_database, kind, tmp_path, monkeypatch):
        yield jobs


def _heartbeat_often(kind, monkeypatch) -> None:
    monkeypatch.setattr(kind.module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)


def _write_at_every_line(kind, monkeypatch) -> None:
    monkeypatch.setattr(kind.module, "PROGRESS_WRITE_INTERVAL", 0)


async def _prints_until_written(kind, process, database, job_id, at_least: int) -> int:
    """Borg prints progress, `at_least` and then more, until a write of the
    job has carried `at_least` or more; what it printed last is returned. A line that
    comes while the job's previous write is still under way is not written
    by itself: the next one carries the newer values."""
    deadline = asyncio.get_running_loop().time() + 20
    step = at_least
    while True:
        kind.prints_progress(process, step)
        await until(
            lambda: process.stderr.has_read(process.stderr.printed),
            "the job reads the line",
        )
        message = database.job(job_id, kind.operation)["progress_message"] or ""
        if (
            message.startswith("Working (")
            and int(message[9:].split("/")[0]) >= at_least
        ):
            return step
        assert asyncio.get_running_loop().time() < deadline, "never written"
        await asyncio.sleep(0.005)
        step += 1


# --- the loop runs while the job waits ---------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("kind", WRITING, ids=str, indirect=True)
async def test_the_loop_runs_while_a_progress_write_waits_for_a_lock(
    kind, database, jobs, monkeypatch
):
    """Another writer holds SQLite's write lock, or on PostgreSQL the locks
    of the job's rows: the write waits in a thread and the job goes on
    reading Borg's output."""
    _heartbeat_often(kind, monkeypatch)
    _write_at_every_line(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    before = database.job(job_id, kind.operation)["progress_message"]
    held = database.hold_writes(job_id)
    try:
        kind.prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        assert held.still_held(), "the progress write waited on the loop"

        kind.prints_progress(process, 2)
        await until(lambda: process.stderr.has_read(2), "the job reads on meanwhile")
        assert held.still_held()
        assert database.job(job_id, kind.operation)["progress_message"] == before
    finally:
        held.release()

    await until(
        lambda: database.job(job_id, kind.operation)["progress_message"] == _message(2),
        "the newest progress is written",
    )
    process.exits(0)
    await task
    assert database.job(job_id, kind.operation)["status"] == "completed"


@pytest.mark.unit
async def test_the_loop_runs_while_a_heartbeat_waits_for_a_connection(
    kind, database, jobs, heartbeats, monkeypatch
):
    """Every connection of the pool is held. Between two turns the job holds
    none itself, so its heartbeat waits for one, in its thread."""
    _heartbeat_often(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    await until(lambda: len(heartbeats.threads) >= 1, "a heartbeat has read")
    held = await database.hold_every_connection()
    try:
        # A read that has begun and not ended has no connection to query
        # with. It may have begun while the test was still taking them.
        await until(
            lambda: (
                len(heartbeats.begun) > len(heartbeats.ended) or not held.still_held()
            ),
            "a heartbeat reads while no connection is free",
        )
        reads = kind.reads(process)
        kind.prints_progress(process, 1)
        await until(
            lambda: reads.has_read(1) or not held.still_held(),
            "the job reads on while it has no connection",
        )
        await a_while()
        assert held.still_held(), "the heartbeat waited for a connection on the loop"
        assert len(heartbeats.begun) > len(heartbeats.ended)
    finally:
        held.release()

    process.exits(0)
    await task
    assert database.job(job_id, kind.operation)["status"] == "completed"


@pytest.mark.unit
async def test_a_job_holds_no_connection_while_borg_runs(
    kind, database, jobs, heartbeats, monkeypatch
):
    """Looked at between two turns: the next heartbeat waits before its
    read, and the job's turns run one at a time."""
    _heartbeat_often(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    heartbeats.go_on.clear()
    try:
        await until(heartbeats.waiting.is_set, "a heartbeat waits before its read")
        await until(
            lambda: database.engine.pool.checkedout() == 0,
            "the job has given its connection back",
        )
        await a_while()
        assert database.engine.pool.checkedout() == 0
    finally:
        heartbeats.go_on.set()

    process.exits(0)
    await task
    assert database.job(job_id, kind.operation)["status"] == "completed"


@pytest.mark.unit
async def test_no_statement_runs_on_the_loop_while_borg_runs(
    kind, database, jobs, heartbeats, monkeypatch
):
    """Not the progress writes', not the heartbeat's."""
    _heartbeat_often(kind, monkeypatch)
    if kind.writes_progress:
        _write_at_every_line(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    database.statements.watch_from_the_loop()
    loop_thread = threading.get_ident()
    read_before = len(heartbeats.threads)

    if kind.writes_progress:
        written = await _prints_until_written(kind, process, database, job_id, 1)
        await _prints_until_written(kind, process, database, job_id, written + 1)
    await until(
        lambda: len(heartbeats.threads) >= read_before + 3,
        "heartbeats have read meanwhile",
    )
    on_loop = database.statements.stop_watching()

    assert on_loop == []
    assert database.statements.checkouts_on_loop == 0
    assert loop_thread not in heartbeats.threads[read_before:]

    process.exits(0)
    await task
    assert database.job(job_id, kind.operation)["status"] == "completed"


# --- best effort --------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("kind", WRITING, ids=str, indirect=True)
async def test_a_failed_progress_write_does_not_fail_the_job(
    kind, impatient_database, impatient_jobs, monkeypatch
):
    """The lock outlasts the wait of the job's connection, so the write
    fails. The job goes on, the next write carries the newer values, and the
    job ends as Borg ended."""
    database, jobs = impatient_database, impatient_jobs
    _heartbeat_often(kind, monkeypatch)
    _write_at_every_line(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    with capture_logs() as logs:
        held = database.hold_writes(job_id)
        try:
            kind.prints_progress(process, 1)
            await until(
                lambda: warnings(logs) or not held.still_held(),
                "the progress write gave up on the lock",
            )
            assert held.still_held(), "the progress write waited on the loop"
        finally:
            held.release()

        # the next write gets through while Borg still runs
        await _prints_until_written(kind, process, database, job_id, 2)
        process.exits(0)
        await task

    assert database.job(job_id, kind.operation)["status"] == "completed"
    failed = [
        warning
        for warning in warnings(logs)
        if warning["event"] == "Job's periodic database turn failed"
    ]
    assert len(failed) == 1
    assert failed[0]["job_id"] == job_id
    assert "OperationalError" in failed[0]["reason"]


@pytest.mark.unit
async def test_heartbeat_reads_that_keep_failing_are_logged_once(
    kind, database, jobs, heartbeats, monkeypatch
):
    """And a cancel request is heard once the heartbeat reads again."""
    _heartbeat_often(kind, monkeypatch)
    with capture_logs() as logs:
        job_id, process, task = await jobs.start()
        heartbeats.failing.set()
        await until(lambda: heartbeats.failed >= 8, "the heartbeat has failed often")
        database.set_status(job_id, kind.operation, "cancelled")
        await a_while()
        assert not process.terminated

        heartbeats.failing.clear()
        await until(lambda: process.terminated, "the heartbeat hears of the cancel")
        await task

    keeps_missing = [
        warning
        for warning in warnings(logs)
        if warning["event"].startswith("Job's cancellation heartbeat keeps missing")
    ]
    assert len(keeps_missing) == 1
    assert (keeps_missing[0]["job_id"], keeps_missing[0]["misses"]) == (job_id, 3)
    assert "the database is away" in keeps_missing[0]["reason"]
    assert database.job(job_id, kind.operation)["status"] == "cancelled"


# --- order against what the job writes next ---------------------------------


@pytest.mark.unit
async def test_a_cancelled_job_ends_after_its_heartbeat_turn(
    kind, database, jobs, heartbeats, monkeypatch
):
    """The job's task is cancelled while its heartbeat reads in a thread.
    That turn ends with its thread and the task waits for it; Borg is
    terminated at once: it must not run on, with nobody reading its output,
    for as long as a read waits for the database. Nothing of the job runs in
    a thread after the task has ended."""
    _heartbeat_often(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    heartbeats.go_on.clear()
    try:
        await until(heartbeats.waiting.is_set, "the heartbeat reads in its thread")

        task.cancel()
        await until(lambda: process.terminated, "Borg is told to stop")
        await a_while()
        assert not task.done()
    finally:
        heartbeats.go_on.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count

    await every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


@pytest.mark.unit
@pytest.mark.parametrize("kind", WRITING, ids=str, indirect=True)
async def test_a_cancelled_job_ends_after_its_write_under_way(
    kind, database, jobs, monkeypatch
):
    """The job's task is cancelled while a progress write waits for a lock.
    Borg is told to stop at once. The task ends only when that write has
    ended and the last progress is written after it, and nothing of the job
    is written after the task has ended."""
    _heartbeat_often(kind, monkeypatch)
    _write_at_every_line(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    held = database.hold_writes(job_id)
    try:
        kind.prints_progress(process, 1)
        await until(
            lambda: database.statements.writes_under_way() or not held.still_held(),
            "the progress write waits for the lock",
        )
        assert held.still_held(), "the progress write waited on the loop"
        kind.prints_progress(process, 2)
        await until(lambda: process.stderr.has_read(2), "the job reads the line")

        task.cancel()
        await until(
            lambda: process.terminated or not held.still_held(),
            "Borg is told to stop while the write still waits",
        )
        await a_while()
        assert not task.done()
        assert held.still_held()
    finally:
        held.release()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count
    assert database.job(job_id, kind.operation)["progress_message"] == _message(2)
    assert process.terminated

    await every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


# --- what is stored ----------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("kind", WRITING, ids=str, indirect=True)
async def test_a_job_without_progress_stores_the_progress_it_stored_before(
    kind, database, jobs, monkeypatch
):
    """Borg fails before it reports any progress. The stream's last write
    stores the 0 an empty progress reads as, as it did on the loop."""
    _heartbeat_often(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    assert database.stored_progress(job_id, kind.operation) is None

    process.exits(2)
    await task

    assert database.job(job_id, kind.operation)["status"] == "failed"
    assert database.stored_progress(job_id, kind.operation) == 0.0


@pytest.mark.unit
@pytest.mark.parametrize(
    "kind",
    [kind for kind in SERVICES if kind.name == "check-2"],
    ids=str,
    indirect=True,
)
async def test_a_first_message_leaves_the_progress_unknown(
    kind, database, jobs, monkeypatch
):
    """Borg 2's check writes its first log message at once. That write
    carries the message alone: the progress stays empty until Borg reports
    one, or until the stream's last write."""
    _heartbeat_often(kind, monkeypatch)
    job_id, process, task = await jobs.start()

    process.stderr.prints(
        json.dumps(
            {"type": "log_message", "levelname": "INFO", "message": "Starting check"}
        ).encode()
    )
    await until(
        lambda: (
            database.job(job_id, kind.operation)["progress_message"] == "Starting check"
        ),
        "the first message is written",
    )
    assert database.stored_progress(job_id, kind.operation) is None

    process.exits(0)
    await task
    assert database.job(job_id, kind.operation)["status"] == "completed"


@pytest.mark.unit
@pytest.mark.parametrize(
    "kind",
    [kind for kind in SERVICES if kind.name in ("prune-2", "delete-1")],
    ids=str,
    indirect=True,
)
async def test_a_job_cancelled_after_borg_ended_waits_for_its_heartbeat_turn(
    kind, database, jobs, heartbeats, monkeypatch
):
    """Borg 2's prune, or the archive delete, has ended and the job waits for
    its heartbeat, which reads in a thread. The task is cancelled meanwhile: it does not go on
    to write the job's end with the session while that thread still uses
    it, and it ends cancelled, not as if nobody had cancelled it."""
    _heartbeat_often(kind, monkeypatch)
    job_id, process, task = await jobs.start()
    heartbeats.go_on.clear()
    try:
        await until(heartbeats.waiting.is_set, "the heartbeat reads in its thread")
        process.exits(0)
        await a_while()
        assert not task.done()

        task.cancel()
        await a_while()
        assert not task.done()
        assert database.job(job_id, kind.operation)["status"] == "running"
    finally:
        heartbeats.go_on.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count
    assert database.job(job_id, kind.operation)["status"] == "running"

    await every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


# --- the end of the job --------------------------------------------------------


@pytest.mark.unit
async def test_a_job_ends_with_its_process_not_with_its_heartbeat_interval(
    kind, database, jobs, monkeypatch
):
    """The heartbeat waits for its interval or for the end of the process,
    whichever comes first. With an interval that never passes here, a job
    whose heartbeat sleeps it out does not end."""
    monkeypatch.setattr(kind.module, "CANCELLATION_HEARTBEAT_INTERVAL", 3600)
    job_id, process, task = await jobs.start()

    process.exits(0)
    await ended(task, "the job ends when its process has ended")

    assert database.job(job_id, kind.operation)["status"] == "completed"


@pytest.mark.unit
async def test_the_loop_runs_while_the_end_of_a_job_waits_for_a_connection(
    kind, database, jobs, monkeypatch
):
    """The pool is exhausted once Borg and the job's last turn have ended:
    the reads that follow wait for a connection in a thread."""
    run, held = kind.module.run_borg_job_process, []

    async def then_exhaust_the_pool(*command, **options):
        returncode = await run(*command, **options)
        held.append(await database.hold_every_connection())
        return returncode

    monkeypatch.setattr(kind.module, "run_borg_job_process", then_exhaust_the_pool)
    job_id, process, task = await jobs.start()
    process.exits(0)
    await until(lambda: held, "the pool is exhausted")
    try:
        await a_while()
        assert held[0].still_held(), "the job waited for a connection on the loop"
        assert not task.done()
    finally:
        held[0].release()

    await ended(task, "the job ends")
    assert database.job(job_id, kind.operation)["status"] == "completed"


@pytest.mark.unit
@pytest.mark.parametrize("kind", SERVICES[:1], ids=str, indirect=True)
@pytest.mark.parametrize("step", ["write_end", "write_failure"])
async def test_the_loop_runs_while_a_check_waits_to_report_its_end(
    step, kind, database, jobs, monkeypatch
):
    """The pool is exhausted once the end of the check is stored: what the
    notification reads waits for a connection in a thread."""
    write, held = getattr(JobWrites, step), []

    async def then_exhaust_the_pool(*args, **options):
        result = await write(*args, **options)
        held.append(await database.hold_every_connection())
        return result

    monkeypatch.setattr(JobWrites, step, then_exhaust_the_pool)
    status = "completed"
    if step == "write_failure":
        status = "failed"
        monkeypatch.setattr(
            kind.module, "classify_exit", MagicMock(side_effect=OSError("broke off"))
        )
    job_id, process, task = await jobs.start()
    process.exits(0)
    await until(lambda: held, "the pool is exhausted")
    try:
        await a_while()
        assert held[0].still_held(), "the job waited for a connection on the loop"
        assert not task.done()
    finally:
        held[0].release()

    await ended(task, "the job ends")
    assert database.job(job_id, kind.operation)["status"] == status
    [sent] = kind.module.NotificationService.send_check_completion.await_args_list
    assert sent.kwargs["status"] == status


@pytest.mark.unit
@pytest.mark.parametrize("kind", SERVICES[:1], ids=str, indirect=True)
async def test_a_check_keeps_its_verdict_when_it_cannot_report_it(
    kind, database, jobs, monkeypatch
):
    """No connection comes free for the notification."""
    write, check_out = JobWrites.write_end, kind.module.check_out_off_loop
    stored = []

    async def write_end(*args, **options):
        await write(*args, **options)
        stored.append(True)

    async def none_free_after_the_end(db):
        if stored:
            raise PoolTimeoutError("the pool is exhausted")
        await check_out(db)

    monkeypatch.setattr(JobWrites, "write_end", write_end)
    monkeypatch.setattr(kind.module, "check_out_off_loop", none_free_after_the_end)
    job_id, process, task = await jobs.start()
    process.exits(0)
    await ended(task, "the job ends")

    assert database.job(job_id, kind.operation)["status"] == "completed"
    kind.module.NotificationService.send_check_completion.assert_not_awaited()
