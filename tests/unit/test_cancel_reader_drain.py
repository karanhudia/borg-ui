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
from unittest.mock import AsyncMock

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
# exits 143, as Borg does on SIGTERM (exit 0 would mean it finished, #1727).
_LOUD_ON_SIGTERM = textwrap.dedent(
    """
    import os, signal, sys, time

    def stop(signum, frame):
        chunk = b"x" * 1023 + b"\\n"
        for _ in range(1024):
            os.write(int(sys.argv[2]), chunk)
        sys.exit(143)

    signal.signal(signal.SIGTERM, stop)
    os.write(int(sys.argv[2]), b"started\\n")
    open(sys.argv[1], "w").close()
    while True:
        time.sleep(0.05)
    """
)


# A Borg that has finished as the cancel's SIGTERM lands: it prints the
# `create --json` document, and a warning's exit code when asked, and exits
# 0 (#1727).
_ARCHIVE_ID = "a" * 64
_FINISHES_ON_SIGTERM = textwrap.dedent(
    """
    import json, os, signal, sys, time

    WARN = %(warn)r

    def stop(signum, frame):
        fd = int(sys.argv[2])
        if WARN:
            record = {"type": "log_message", "levelname": "WARNING",
                      "message": "terminating with warning status, rc 107"}
            os.write(fd, json.dumps(record).encode() + b"\\n")
        document = {"archive": {"id": "%(archive_id)s", "stats": {"nfiles": 7}}}
        os.write(fd, json.dumps(document, indent=4).encode() + b"\\n")
        sys.exit(0)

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
        self.script = _LOUD_ON_SIGTERM

    async def start(self, *_command, **kwargs):
        kwargs.pop("cwd", None)
        ready = self.tmp_path / f"ready-{len(self.processes)}"
        process = await asyncio.subprocess.create_subprocess_exec(
            sys.executable,
            "-c",
            self.script,
            str(ready),
            str(self.fd),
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


def _seed_backup(database, tmp_path) -> tuple[int, str]:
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
    return job_id, str(repo_path)


async def _cancel_while_borg_runs(database, backups, loud_borgs, job_id, repo_path):
    task = asyncio.ensure_future(
        backups.service.execute_backup(job_id, repo_path, None)
    )
    loud_borgs.tasks.append(task)
    process = await loud_borgs.ready(task)
    database.set_status(job_id, "cancelled")

    await until(lambda: process.returncode is not None, "Borg has been stopped")
    done, _ = await asyncio.wait({task}, timeout=5)
    assert done, "the cancelled backup still waits for its Borg"
    task.result()


@pytest.fixture
def heartbeat_cancel(loud_borgs, monkeypatch):
    monkeypatch.setattr(
        backup_module.asyncio, "create_subprocess_exec", loud_borgs.start
    )
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.05)
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.5)


@pytest.mark.unit
async def test_a_cancelled_backup_ends_when_borg_writes_on_while_it_stops(
    database, backups, loud_borgs, heartbeat_cancel, tmp_path
):
    job_id, repo_path = _seed_backup(database, tmp_path)
    await _cancel_while_borg_runs(database, backups, loud_borgs, job_id, repo_path)
    assert database.job(job_id)["status"] == "cancelled"


@pytest.mark.unit
@pytest.mark.parametrize(
    "warn, status", [(False, "completed"), (True, "completed_with_warnings")]
)
async def test_a_borg_that_finished_as_the_cancel_landed_keeps_its_result(
    database,
    backups,
    loud_borgs,
    heartbeat_cancel,
    tmp_path,
    monkeypatch,
    warn,
    status,
):
    """The heartbeat's cancel reached a Borg that had finished: what it
    printed after the signal is read, so the backup keeps the counters of
    its `create --json` document and a warning it logged (#1727)."""
    loud_borgs.script = _FINISHES_ON_SIGTERM % {"warn": warn, "archive_id": _ARCHIVE_ID}
    monkeypatch.setattr(backups.service, "_update_archive_stats", AsyncMock())
    job_id, repo_path = _seed_backup(database, tmp_path)
    await _cancel_while_borg_runs(database, backups, loud_borgs, job_id, repo_path)
    job = database.job(job_id)
    assert (job["status"], job["nfiles"]) == (status, 7)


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
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", loud_borgs.start)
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
