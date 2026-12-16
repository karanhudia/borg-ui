"""A cancelled backup ends even when Borg writes on while it stops.

The heartbeat's cancel ends the process (SIGTERM, SIGKILL after the grace),
and the job then waits for it. asyncio reports the exit only once both pipes
are closed, so the pipe must go on being read until it is: a Borg that logs
more on its way out than the pipe and the reader's buffer hold would
otherwise leave the job waiting for good, with the repository lock taken.
"""

import asyncio
import importlib
import json
import sys
import textwrap

import pytest

import app.services.backup_service as backup_module
from app.database.models import Repository
from app.services.operations.job_facade import resolve_maintenance_job
from tests.unit.test_backup_progress_off_event_loop import (  # noqa: F401
    _backups,
    _database,
    mqtt,
)
from tests.utils.off_loop import until
from tests.utils.operations import seed_job_operation

# Prints one line and marks itself ready once it handles SIGTERM, then waits
# to be stopped; on SIGTERM it writes far more than a pipe and the
# StreamReader buffer hold to the stream the job reads (fd argv[2]) before it
# exits with argv[3]: 143 is how Borg reports a SIGTERM, 0 a Borg that had
# finished before the signal reached it. Last it writes the result document
# `borg create --json` ends with.
_LOUD_ON_SIGTERM = textwrap.dedent(
    """
    import os, signal, sys, time

    def stop(signum, frame):
        chunk = b"x" * 1023 + b"\\n"
        for _ in range(1024):
            os.write(int(sys.argv[2]), chunk)
        os.write(
            int(sys.argv[2]),
            b'{\\n"archive": {"id": "finished", "stats": {"nfiles": 7}}\\n}\\n',
        )
        sys.exit(int(sys.argv[3]))

    signal.signal(signal.SIGTERM, stop)
    os.write(int(sys.argv[2]), b"started\\n")
    open(sys.argv[1], "w").close()
    while True:
        time.sleep(0.05)
    """
)


class LoudBorgs:
    """Starts the Borg above in place of the real one, and ends what a
    failing test leaves running."""

    def __init__(self, tmp_path) -> None:
        self.tmp_path = tmp_path
        self.processes = []
        self.tasks = []
        # the stream the job reads: stdout, or stderr for the services that
        # read only that one
        self.fd = 1
        self.exit_code = 143

    async def start(self, *_command, **kwargs):
        kwargs.pop("cwd", None)
        ready = self.tmp_path / f"ready-{len(self.processes)}"
        process = await asyncio.subprocess.create_subprocess_exec(
            sys.executable,
            "-c",
            _LOUD_ON_SIGTERM,
            str(ready),
            str(self.fd),
            str(self.exit_code),
            **kwargs,
        )
        process.ready = ready
        self.processes.append(process)
        return process

    async def ready(self, task):
        """The job's Borg runs and handles SIGTERM."""
        await until(
            lambda: (
                (self.processes and self.processes[0].ready.exists()) or task.done()
            ),
            "Borg runs",
        )
        assert not task.done(), task
        return self.processes[0]

    async def end(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for process in self.processes:
            if process.returncode is None:
                process.kill()
                await process.wait()


@pytest.fixture
async def loud_borgs(tmp_path):
    borgs = LoudBorgs(tmp_path)
    try:
        yield borgs
    finally:
        await borgs.end()


@pytest.fixture
def database(tmp_path, monkeypatch):
    yield from _database("sqlite", tmp_path, monkeypatch)


@pytest.fixture
async def backups(database, mqtt, tmp_path, monkeypatch):  # noqa: F811
    async for backups in _backups(database, tmp_path, monkeypatch):
        yield backups


async def _start_backup(
    database, backups, loud_borgs, tmp_path, monkeypatch, wait_ready=True
):
    """A backup whose Borg runs and handles SIGTERM, and the task running it."""
    monkeypatch.setattr(
        backup_module.asyncio, "create_subprocess_exec", loud_borgs.start
    )
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.05)
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.5)

    repo_path = tmp_path / "repo"
    (repo_path / "data").mkdir(parents=True)
    (repo_path / "config").write_text("[repository]\nversion = 1\n")
    source = tmp_path / "source"
    source.mkdir()
    with database.sessions() as session:
        session.add(
            Repository(
                name="repo",
                path=str(repo_path),
                encryption="none",
                repository_type="local",
                source_directories=json.dumps([str(source)]),
                compression="lz4",
            )
        )
        session.flush()
        job_id = seed_job_operation(
            session, "backup", repository=str(repo_path), status="pending"
        ).id
        session.commit()

    service = backups.service
    task = asyncio.ensure_future(service.execute_backup(job_id, str(repo_path), None))
    loud_borgs.tasks.append(task)
    if not wait_ready:
        return job_id, task, None
    process = await loud_borgs.ready(task)
    return job_id, task, process


async def _ended(task, process):
    await until(lambda: process.returncode is not None, "Borg has been stopped")
    done, _ = await asyncio.wait({task}, timeout=5)
    assert done, "the cancelled backup still waits for its Borg"
    task.result()


@pytest.mark.unit
async def test_a_cancelled_backup_ends_when_borg_writes_on_while_it_stops(
    database, backups, loud_borgs, tmp_path, monkeypatch
):
    job_id, task, process = await _start_backup(
        database, backups, loud_borgs, tmp_path, monkeypatch
    )
    database.set_status(job_id, "cancelled")

    await _ended(task, process)
    assert database.job(job_id)["status"] == "cancelled"


@pytest.mark.unit
@pytest.mark.parametrize(
    "exit_code, status",
    [(143, "cancelled"), (0, "completed"), (107, "completed_with_warnings")],
)
@pytest.mark.parametrize("cancel", ["route", "heartbeat"])
async def test_a_cancelled_backup_ends_as_borg_exit_code_says(
    database, backups, loud_borgs, tmp_path, monkeypatch, exit_code, status, cancel
):
    """Only a Borg the signal stopped makes a cancelled backup (#1727). One
    that had finished before the signal reached it, with or without a
    warning, has written its archive, and the row says so."""
    loud_borgs.exit_code = exit_code
    job_id, task, process = await _start_backup(
        database, backups, loud_borgs, tmp_path, monkeypatch
    )
    if cancel == "route":
        # the cancel route ends the tracked Borg before it writes anything
        assert await backups.service.cancel_backup(job_id) is True
    else:
        database.set_status(job_id, "cancelled")

    await _ended(task, process)
    job = database.job(job_id)
    assert job["status"] == status
    if status != "cancelled":
        # a cancel does not cost a finished archive its result document
        assert job["nfiles"] == 7


@pytest.mark.unit
async def test_a_cancel_just_before_borg_starts_stops_it(
    database, backups, loud_borgs, tmp_path, monkeypatch
):
    """The cancel lands after the run's last look and before Borg is
    tracked: nothing is there to stop yet, so the run ends Borg as soon as
    it tracks it rather than letting it write an archive (#1727)."""
    start = loud_borgs.start
    cancels = []

    async def cancel_then_start(*command, **kwargs):
        for job_id in list(backups.service.active_runs):
            cancels.append(await backups.service.cancel_backup(job_id))
        process = await start(*command, **kwargs)
        await until(process.ready.exists, "Borg handles SIGTERM")
        return process

    monkeypatch.setattr(loud_borgs, "start", cancel_then_start)
    job_id, task, _ = await _start_backup(
        database, backups, loud_borgs, tmp_path, monkeypatch, wait_ready=False
    )

    done, _ = await asyncio.wait({task}, timeout=10)
    assert done, "the backup still runs the Borg it was cancelled before"
    task.result()
    assert cancels == [False]
    assert database.job(job_id)["status"] == "cancelled"


_MAINTENANCE = [
    # (module, service class, extra arguments, job kind, stream read)
    ("app.services.prune_service", "PruneService", (0, 7, 4, 6, 0, 1), "prune", 1),
    ("app.services.check_service", "CheckService", (), "check", 2),
    ("app.services.compact_service", "CompactService", (), "compact", 2),
    (
        "app.services.delete_archive_service",
        "DeleteArchiveService",
        ("archive",),
        "delete_archive",
        2,
    ),
    ("app.services.v2.check_service", "CheckV2Service", (), "check", 2),
    ("app.services.v2.compact_service", "CompactV2Service", (), "compact", 2),
    (
        "app.services.v2.prune_service",
        "PruneV2Service",
        (0, 7, 4, 6, 0, 1),
        "prune",
        1,
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(
    "module_name, class_name, arguments, kind, fd",
    _MAINTENANCE,
    ids=[c for _, c, *_ in _MAINTENANCE],
)
async def test_a_cancelled_maintenance_job_reads_its_pipe_to_the_end(
    database, loud_borgs, monkeypatch, module_name, class_name, arguments, kind, fd
):
    """The maintenance jobs wait for the exit only while there is no return
    code, so a pipe left unread does not hold them; it is read to its end all
    the same, and the process's transport closes with it."""
    module = importlib.import_module(module_name)
    loud_borgs.fd = fd
    monkeypatch.setattr(module, "SessionLocal", database.sessions)
    monkeypatch.setattr(module, "build_repository_borg_env", lambda *a, **k: ({}, None))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", loud_borgs.start)
    monkeypatch.setattr(module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.05)
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.5)

    borg_version = 2 if ".v2." in module_name else 1
    with database.sessions() as session:
        repo = Repository(
            name="repo",
            path="/tmp/cancel-drain-repo",
            encryption="repokey",
            repository_type="local",
            borg_version=borg_version,
        )
        session.add(repo)
        session.flush()
        repo_id = repo.id
        job_id = seed_job_operation(
            session,
            kind,
            repository_id=repo_id,
            repository_path=repo.path,
            status="pending",
        ).id
        session.commit()

    service = getattr(module, class_name)()
    run = next(
        getattr(service, name) for name in dir(service) if name.startswith("execute_")
    )
    task = asyncio.ensure_future(run(job_id, repo_id, *arguments))
    loud_borgs.tasks.append(task)
    process = await loud_borgs.ready(task)
    with database.sessions() as session:
        resolve_maintenance_job(session, job_id, kind).status = "cancelled"
        session.commit()

    done, _ = await asyncio.wait({task}, timeout=5)
    assert done, f"the cancelled {kind} still waits for its Borg"
    task.result()
    pipe = process.stdout if fd == 1 else process.stderr
    assert pipe.at_eof(), "the pipe was left unread"
