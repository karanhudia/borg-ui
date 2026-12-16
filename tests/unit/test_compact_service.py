"""Borg 1 compact from start to verdict, with a child process for Borg."""

import asyncio
import json
import signal
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app.services.compact_service as module
from app.database.models import Repository
from app.services.operations.job_facade import resolve_maintenance_job
from tests.unit.test_maintenance_progress_off_event_loop import MaintenanceDatabase
from tests.utils.off_loop import databases, ended, until
from tests.utils.operations import seed_job_operation

_PRELUDE = textwrap.dedent(
    """
    import json, os, signal, sys, time

    def fill(fd):
        for _ in range(1024):
            os.write(fd, b"x" * 1023 + b"\\n")

    def progress(current, total=100, message="Compacting", finished=False):
        line = json.dumps({
            "type": "progress_percent", "message": message, "current": current,
            "total": total, "finished": finished,
        })
        os.write(2, line.encode() + b"\\n")
    """
)

# Reports that it handles SIGTERM, and fills a pipe before it exits on it.
_LOUD_ON_SIGTERM = """
def stop(*_):
    fill(1)
    fill(2)
    sys.exit(143)
signal.signal(signal.SIGTERM, stop)
open(sys.argv[1], "w").close()
while True:
    time.sleep(0.02)
"""


class Compacts:
    """One repository, and jobs on it whose Borg is a script."""

    def __init__(self, database, service, tmp_path, monkeypatch) -> None:
        self.database = database
        self.service = service
        self.ready = tmp_path / "ready"
        self.processes = []
        self.tasks = []
        self._start = asyncio.create_subprocess_exec
        self._monkeypatch = monkeypatch

    def seed(self) -> tuple[int, int]:
        with self.database.sessions() as session:
            repository = Repository(
                name="repo",
                path="/tmp/compact-repo",
                encryption="none",
                repository_type="local",
                borg_version=1,
            )
            session.add(repository)
            session.flush()
            job_id = seed_job_operation(
                session, "compact", repository_id=repository.id, status="pending"
            ).id
            session.commit()
            return job_id, repository.id

    async def start_borg(self, script: str, **kwargs):
        process = await self._start(
            sys.executable,
            "-c",
            _PRELUDE + textwrap.dedent(script),
            str(self.ready),
            **kwargs,
        )
        self.processes.append(process)
        return process

    def run(self, script: str, start=None) -> tuple[int, asyncio.Task]:
        async def start_script(*_command, **kwargs):
            return await self.start_borg(script, **kwargs)

        self._monkeypatch.setattr(
            module.asyncio, "create_subprocess_exec", start or start_script
        )
        job_id, repository_id = self.seed()
        task = asyncio.ensure_future(
            self.service.execute_compact(job_id, repository_id)
        )
        self.tasks.append(task)
        return job_id, task

    def job(self, job_id: int) -> dict:
        with self.database.sessions() as session:
            job = resolve_maintenance_job(session, job_id, "compact")
            return {
                "status": job.status,
                "progress": job.progress,
                "progress_message": job.progress_message,
                "error_message": job.error_message,
                "log": job.log_file_path and Path(job.log_file_path).read_text(),
                "process_pid": job.process_pid,
            }


@pytest.fixture
async def compacts(tmp_path, monkeypatch):
    settings = MagicMock()
    settings.data_dir = str(tmp_path)
    monkeypatch.setattr(module, "settings", settings)
    monkeypatch.setattr(module, "build_repository_borg_env", lambda *a, **k: ({}, None))
    for database in databases("sqlite", tmp_path, cls=MaintenanceDatabase):
        monkeypatch.setattr(module, "SessionLocal", database.sessions)
        compacts = Compacts(database, module.CompactService(), tmp_path, monkeypatch)
        try:
            yield compacts
        finally:
            for task in compacts.tasks:
                task.cancel()
            await asyncio.gather(*compacts.tasks, return_exceptions=True)
            for process in compacts.processes:
                if process.returncode is None:
                    process.kill()


# --- the verdict and the saved log -------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "exit_code, status, progress, progress_message, error_message",
    [
        (0, "completed", 100, "Compact completed successfully", None),
        (
            1,
            "completed_with_warnings",
            100,
            "Compact completed with warnings (exit code 1)",
            "Compact completed with warnings (exit code 1)",
        ),
        (
            105,
            "completed_with_warnings",
            100,
            "Compact completed with warnings (exit code 105)",
            "Compact completed with warnings (exit code 105)",
        ),
        (2, "failed", 42, "Compacting (42/100)", "Compact failed with exit code 2"),
    ],
)
async def test_the_row_after_borg_ended(
    compacts, exit_code, status, progress, progress_message, error_message
):
    job_id, task = compacts.run(f"progress(42); sys.exit({exit_code})")
    await ended(task, "the compact ends")

    job = compacts.job(job_id)
    assert job["status"] == status
    assert job["progress"] == progress
    assert job["progress_message"] == progress_message
    assert job["error_message"] == error_message
    assert job["process_pid"] == compacts.processes[0].pid
    assert json.loads(job["log"])["current"] == 42


@pytest.mark.unit
async def test_the_saved_log_is_the_last_1000_lines_of_stderr(compacts):
    job_id, task = compacts.run(
        """
        print("on stdout", flush=True)
        for i in range(1500):
            os.write(2, f"line {i}\\n".encode())
        """
    )
    await ended(task, "the compact ends")

    assert compacts.job(job_id)["log"].split("\n") == [
        f"line {i}" for i in range(500, 1500)
    ]


@pytest.mark.unit
async def test_a_compact_that_fills_stdout_ends(compacts):
    job_id, task = compacts.run("fill(1); os.write(2, b'done\\n')")
    await ended(task, "the compact ends")

    job = compacts.job(job_id)
    assert (job["status"], job["log"]) == ("completed", "done")


# --- a cancel during the start -----------------------------------------------


@pytest.mark.unit
async def test_a_cancel_before_borg_starts_ends_it_at_once(compacts, monkeypatch):
    """The cancel finds no process and says so; the run ends Borg once it
    has started it, without a heartbeat and while the output is read. The
    verdict stays Borg's exit code: the runner makes `cancelled` of it."""
    monkeypatch.setattr(module, "CANCELLATION_HEARTBEAT_INTERVAL", 3600)
    cancels = []

    async def cancel_then_start(*_command, **kwargs):
        [job_id] = compacts.service.active_runs
        cancels.append(await compacts.service.cancel_compact(job_id))
        process = await compacts.start_borg(_LOUD_ON_SIGTERM, **kwargs)
        await until(compacts.ready.exists, "Borg handles SIGTERM")
        return process

    job_id, task = compacts.run("", start=cancel_then_start)
    await ended(task, "the compact ends")

    assert cancels == [False]
    assert compacts.processes[0].returncode == 143
    job = compacts.job(job_id)
    assert job["status"] == "failed"
    assert job["error_message"] == "Compact failed with exit code 143"
    assert not compacts.service.active_runs
    assert not compacts.service.cancel_requested


@pytest.mark.unit
async def test_borg_is_tracked_before_its_pid_is_stored(compacts, monkeypatch):
    tracked = []

    def start_time(pid):
        tracked.append(
            [process.pid for process in compacts.service.running_processes.values()]
            == [pid]
        )

    monkeypatch.setattr(module, "get_process_start_time", start_time)
    _, task = compacts.run("pass")
    await ended(task, "the compact ends")

    assert tracked == [True]
    assert not compacts.service.running_processes


@pytest.mark.unit
async def test_borg_is_ended_when_its_pid_cannot_be_stored(compacts, monkeypatch):
    """A job that reads `failed` must not leave a Borg behind that holds the
    repository."""

    commit = module.commit_with_retry

    async def fail_to_store_the_pid(db, **kwargs):
        if kwargs["action"] == "compact_store_pid":
            raise RuntimeError("the row is gone")
        await commit(db, **kwargs)

    monkeypatch.setattr(module, "commit_with_retry", fail_to_store_the_pid)
    job_id, task = compacts.run("time.sleep(60)")
    await ended(task, "the compact ends")

    assert compacts.processes[0].returncode == -signal.SIGTERM
    job = compacts.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", "the row is gone")
    assert not compacts.service.running_processes


@pytest.mark.unit
async def test_no_mark_outlives_a_run_that_failed(compacts):
    async def cancel_then_fail(*_command, **_kwargs):
        [job_id] = compacts.service.active_runs
        await compacts.service.cancel_compact(job_id)
        assert compacts.service.cancel_requested == {job_id}
        raise OSError("no such binary")

    job_id, task = compacts.run("", start=cancel_then_fail)
    await ended(task, "the compact ends")

    assert compacts.job(job_id)["error_message"] == "no such binary"
    assert not compacts.service.active_runs
    assert not compacts.service.cancel_requested


@pytest.mark.unit
async def test_a_cancel_without_a_run_leaves_no_mark(compacts):
    """It would end a later run of the same job."""
    assert await compacts.service.cancel_compact(7) is False
    assert not compacts.service.cancel_requested
