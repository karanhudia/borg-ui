"""The check, compact, prune and delete services from start to verdict, with
a child process for Borg. What `run_borg_job_process` does by itself is in
`test_borg_job_process.py`."""

import asyncio
import json
import signal
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

import app.services.borg_job_record as borg_job_record
import app.services.check_service as check_v1
import app.services.compact_service as compact_v1
import app.services.delete_archive_service as delete_v1
import app.services.prune_service as prune_v1
import app.services.v2.check_service as check_v2
import app.services.v2.compact_service as compact_v2
import app.services.v2.delete_archive_service as delete_v2
import app.services.v2.prune_service as prune_v2
from app.database.models import Operation, OperationBackupDetails, Repository
from app.services.operations.job_facade import resolve_maintenance_job
from tests.unit.test_maintenance_progress_off_event_loop import MaintenanceDatabase
from tests.utils.off_loop import databases, ended, until, warnings
from tests.utils.operations import seed_job_operation

_PRELUDE = textwrap.dedent(
    """
    import json, os, signal, sys, time

    # the Borg command this script stands for
    BORG = sys.argv[2:]

    def fill(fd):
        for _ in range(1024):
            os.write(fd, b"x" * 1023 + b"\\n")

    def progress(current, total=100, message="Working", finished=False):
        line = json.dumps({
            "type": "progress_percent", "message": message, "current": current,
            "total": total, "finished": finished,
        })
        os.write(2, line.encode() + b"\\n")

    def log(message):
        line = json.dumps({
            "type": "log_message", "levelname": "INFO", "message": message,
        })
        os.write(2, line.encode() + b"\\n")

    def err(*lines):
        os.write(2, "".join(line + "\\n" for line in lines).encode())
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


# The archive the delete removes, and the prune where a test has Borg say so.
ARCHIVE = "old"
_PRUNED = f"Pruning archive: {ARCHIVE}   Mon, 2026-07-20 03:00:00 [aa00] (1/1)"


@dataclass(frozen=True)
class Service:
    """One of the services, as the tests drive it."""

    name: str
    module: object
    service_class: str
    operation: str
    borg_version: int
    # what the row reads after Borg has reported 42 of 100, None for a service
    # that follows no progress
    progress_at_42: int | None
    # what its `execute_...` takes after the job and the repository
    arguments: tuple = ()

    def __str__(self) -> str:
        return self.name

    @property
    def title(self) -> str:
        return self.operation.capitalize()

    @property
    def verb(self) -> str:
        """As in `execute_...` and `cancel_...`."""
        return self.operation.removesuffix("_archive")


SERVICES = [
    Service("check-1", check_v1, "CheckService", "check", 1, 71),
    Service("check-2", check_v2, "CheckV2Service", "check", 2, 42),
    Service("compact-1", compact_v1, "CompactService", "compact", 1, 42),
    Service("compact-2", compact_v2, "CompactV2Service", "compact", 2, 21),
    Service("prune-1", prune_v1, "PruneService", "prune", 1, None, (0, 7, 4, 6, 0, 1)),
    Service(
        "prune-2", prune_v2, "PruneV2Service", "prune", 2, None, (0, 7, 4, 6, 0, 1)
    ),
    Service(
        "delete-1",
        delete_v1,
        "DeleteArchiveService",
        "delete_archive",
        1,
        None,
        (ARCHIVE,),
    ),
    # Two Borg runs in one job: the delete, then a compact.
    Service(
        "delete-2",
        delete_v2,
        "DeleteArchiveV2Service",
        "delete_archive",
        2,
        None,
        (ARCHIVE,),
    ),
]
WITH_PROGRESS = [kind.name for kind in SERVICES if kind.progress_at_42 is not None]
# The prunes and Borg 2's delete store no PID.
WITH_PID = [
    kind.name
    for kind in SERVICES
    if kind.operation != "prune" and kind.name != "delete-2"
]


def only(*names):
    """Run a test for these services alone."""
    return pytest.mark.parametrize(
        "kind",
        [kind for kind in SERVICES if kind.name in names],
        ids=str,
        indirect=True,
    )


class Runs:
    """One repository, and jobs on it whose Borg is a script."""

    def __init__(self, database, kind, service, tmp_path, monkeypatch) -> None:
        self.database = database
        self.kind = kind
        self.service = service
        self.notify = AsyncMock()
        self.ready = tmp_path / "ready"
        self.commands = []
        self.processes = []
        self.tasks = []
        self.backup_id = None
        self._start = asyncio.create_subprocess_exec
        self._monkeypatch = monkeypatch

    def seed(self, status="pending", **job) -> tuple[int, int]:
        with self.database.sessions() as session:
            repository = Repository(
                name="repo",
                path="/tmp/maintained-repo",
                encryption="none",
                repository_type="local",
                borg_version=self.kind.borg_version,
            )
            session.add(repository)
            session.flush()
            self.backup_id = seed_job_operation(
                session,
                "backup",
                repository_id=repository.id,
                status="completed",
                archive_name=ARCHIVE,
            ).id
            job_id = seed_job_operation(
                session,
                self.kind.operation,
                repository_id=repository.id,
                status=status,
                **job,
            ).id
            session.commit()
            return job_id, repository.id

    async def start_borg(self, script: str, *command, **kwargs):
        process = await self._start(
            sys.executable,
            "-c",
            _PRELUDE + textwrap.dedent(script),
            str(self.ready),
            *command,
            **kwargs,
        )
        self.processes.append(process)
        return process

    def run(
        self, script: str, start=None, repository_id=None, options=None, **job
    ) -> tuple[int, asyncio.Task]:
        async def start_script(*command, **kwargs):
            self.commands.append(command)
            return await self.start_borg(script, *command, **kwargs)

        self._monkeypatch.setattr(
            asyncio, "create_subprocess_exec", start or start_script
        )
        job_id, seeded_id = self.seed(**job)
        execute = getattr(self.service, f"execute_{self.kind.verb}")
        task = asyncio.ensure_future(
            execute(
                job_id,
                repository_id or seeded_id,
                *self.kind.arguments,
                **(options or {}),
            )
        )
        self.tasks.append(task)
        return job_id, task

    async def cancel(self, job_id: int) -> bool:
        cancel = getattr(self.service, f"cancel_{self.kind.verb}")
        if self.kind.module is not delete_v1:
            return await cancel(job_id)
        with self.database.sessions() as session:
            return await cancel(job_id, session)

    def set_status(self, job_id: int, status: str) -> None:
        with self.database.sessions() as session:
            job = resolve_maintenance_job(session, job_id, self.kind.operation)
            job.status = status
            session.commit()

    def job(self, job_id: int) -> dict:
        with self.database.sessions() as session:
            job = resolve_maintenance_job(session, job_id, self.kind.operation)
            log_file = job.log_file_path
            log = Path(log_file).read_text() if log_file else None
            return {
                "status": job.status,
                "progress": job.progress,
                "progress_message": job.progress_message,
                "error_message": job.error_message,
                "completed": job.completed_at is not None,
                "completed_at": job.completed_at,
                "log": log,
                "log_name": Path(log_file).name if log_file else None,
                "has_logs": job.has_logs,
                "process_pid": job.process_pid,
                "stats": job.stats,
            }

    def stamped(self) -> bool:
        """Whether the repository knows of a check or compact that ended."""
        with self.database.sessions() as session:
            repository = session.query(Repository).one()
            return getattr(repository, f"last_{self.kind.operation}") is not None

    def marked_at(self):
        """When the backup job's archive was removed, None while it was not."""
        with self.database.sessions() as session:
            return session.get(OperationBackupDetails, self.backup_id).archive_pruned_at

    def repository_size(self) -> tuple:
        with self.database.sessions() as session:
            repository = session.query(Repository).one()
            return repository.total_size_bytes, repository.total_size_source

    def fail_commits(self, error: Exception, when, times: int | None = None) -> list:
        """Raise `error` from the commits of an operation that `when` holds
        for, the first `times` of them; the list gets one entry for each."""
        failed = []

        def before_commit(session):
            if times is not None and len(failed) >= times:
                return
            if any(isinstance(row, Operation) and when(row) for row in session.dirty):
                failed.append(error)
                raise error

        event.listen(self.database.sessions, "before_commit", before_commit)
        return failed

    def left_nothing(self) -> bool:
        """Neither the process nor a mark outlives its run."""
        return not (
            self.service.running_processes
            or self.service.runs.active_runs
            or self.service.runs.cancel_requested
        )


@pytest.fixture(params=SERVICES, ids=str)
def kind(request) -> Service:
    return request.param


@pytest.fixture
async def runs(kind, tmp_path, monkeypatch):
    module = kind.module
    settings = MagicMock()
    settings.data_dir = str(tmp_path)
    monkeypatch.setattr(module, "settings", settings)
    monkeypatch.setattr(module, "build_repository_borg_env", lambda *a, **k: ({}, None))
    if kind.borg_version == 2:
        monkeypatch.setattr(module, "_get_borg2_binary", lambda: "borg2")
        monkeypatch.setattr(module, "ensure_borg2_repository_url", lambda path: None)
    for database in databases("sqlite", tmp_path, cls=MaintenanceDatabase):
        monkeypatch.setattr(module, "SessionLocal", database.sessions)
        service = getattr(module, kind.service_class)()
        runs = Runs(database, kind, service, tmp_path, monkeypatch)
        if hasattr(module, "NotificationService"):
            monkeypatch.setattr(
                module.NotificationService, "send_check_completion", runs.notify
            )
        try:
            yield runs
        finally:
            for task in runs.tasks:
                task.cancel()
            await asyncio.gather(*runs.tasks, return_exceptions=True)
            for process in runs.processes:
                if process.returncode is None:
                    process.kill()


# --- the verdict and the saved log -------------------------------------------


@pytest.mark.unit
@only(*WITH_PROGRESS)
@pytest.mark.parametrize(
    "exit_code, status, message",
    [
        (0, "completed", "completed successfully"),
        (1, "completed_with_warnings", "completed with warnings (exit code 1)"),
        (105, "completed_with_warnings", "completed with warnings (exit code 105)"),
        (2, "failed", "failed with exit code 2"),
    ],
)
async def test_the_row_after_borg_ended(kind, runs, exit_code, status, message):
    job_id, task = runs.run(f"progress(42); sys.exit({exit_code})")
    await ended(task, "the job ends")

    job = runs.job(job_id)
    message = f"{kind.title} {message}"
    assert job["status"] == status
    if status == "failed":
        assert job["progress"] == kind.progress_at_42
        assert job["progress_message"] == "Working (42/100)"
    else:
        assert job["progress"] == 100
        assert job["progress_message"] == message
    assert job["error_message"] == (None if status == "completed" else message)
    assert job["completed"]
    assert job["process_pid"] == runs.processes[0].pid
    assert json.loads(job["log"])["current"] == 42
    assert runs.stamped() is (status != "failed")


@pytest.mark.unit
@only(*WITH_PROGRESS)
async def test_the_row_after_a_cancel_the_heartbeat_read(kind, runs, monkeypatch):
    monkeypatch.setattr(kind.module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.05)
    job_id, task = runs.run(
        "progress(42); open(sys.argv[1], 'w').close(); time.sleep(60)"
    )
    await until(runs.ready.exists, "Borg runs")
    runs.set_status(job_id, "cancelled")
    await ended(task, "the job ends")

    assert runs.processes[0].returncode == -signal.SIGTERM
    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("cancelled", None)
    assert job["progress"] == kind.progress_at_42
    assert job["progress_message"] == "Working (42/100)"
    assert job["completed"]
    assert json.loads(job["log"])["current"] == 42
    assert not runs.stamped()
    runs.notify.assert_not_awaited()


@pytest.mark.unit
@only("check-1", "check-2", "compact-1")
async def test_the_saved_log_is_the_last_1000_lines_of_stderr(runs):
    job_id, task = runs.run(
        """
        print("on stdout", flush=True)
        for i in range(1500):
            os.write(2, f"line {i}\\n".encode())
        """
    )
    await ended(task, "the job ends")

    assert runs.job(job_id)["log"].split("\n") == [
        f"line {i}" for i in range(500, 1500)
    ]


@pytest.mark.unit
@only("check-1", "check-2")
@pytest.mark.parametrize(
    "exit_code, message",
    [
        (0, "Partial repository check completed successfully"),
        (1, "Check completed with warnings (exit code 1)"),
    ],
)
async def test_a_partial_check(kind, runs, exit_code, message):
    """Only Borg 2's check says in its message that it was a partial one."""
    job_id, task = runs.run(f"sys.exit({exit_code})", max_duration=600)
    await ended(task, "the check ends")

    command = list(runs.commands[0])
    at = command.index("--repository-only")
    assert command[at : at + 3] == ["--repository-only", "--max-duration", "600"]
    if kind.borg_version == 1 and exit_code == 0:
        message = "Check completed successfully"
    assert runs.job(job_id)["progress_message"] == message
    assert runs.stamped()


@pytest.mark.unit
@only("check-1")
@pytest.mark.parametrize(
    "exit_code, notified",
    [
        (0, [("completed", None)]),
        (1, []),
        (2, [("failed", "Check failed with exit code 2")]),
    ],
)
async def test_who_hears_of_a_check(runs, exit_code, notified):
    """A check that ended with warnings sends no notification."""
    _, task = runs.run(f"sys.exit({exit_code})", scheduled_check=True)
    await ended(task, "the check ends")

    sent = [call.kwargs for call in runs.notify.await_args_list]
    assert [(each["status"], each["error_message"]) for each in sent] == notified
    assert all(each["check_type"] == "scheduled" for each in sent)


_STATISTICS = """
log("Repository size is 502000 B in 6 objects.")
log("Compaction saved 1000 B.")
"""


@pytest.mark.unit
@only("compact-2")
@pytest.mark.parametrize("where", ["first", "last"])
async def test_a_long_compact_keeps_its_statistics_and_both_ends_of_its_log(
    runs, where
):
    """The statistics count wherever they are in what the log keeps."""
    lines = """
for i in range(6000):
    os.write(2, f"line {i}\\n".encode())
"""
    script = _STATISTICS + lines if where == "first" else lines + _STATISTICS
    job_id, task = runs.run(script)
    await ended(task, "the compact ends")

    job = runs.job(job_id)
    assert job["status"] == "completed"
    assert job["stats"]["repository_size"] == 502_000
    assert job["stats"]["compaction_saved"] == 1000
    assert runs.repository_size() == (502_000, "compact_stats")

    log = job["log"].split("\n")
    assert len(log) == 1000 + 1 + 4000
    assert log[1000] == "... 1002 lines omitted ..."
    if where == "first":
        assert (log[999], log[1001], log[-1]) == ("line 997", "line 2000", "line 5999")
    else:
        assert (log[0], log[999], log[1001]) == ("line 0", "line 999", "line 2002")


@pytest.mark.unit
@only("compact-2")
@pytest.mark.parametrize("exit_code, missed", [(0, 1), (1, 1), (2, 0)])
async def test_a_compact_without_statistics_says_so(runs, exit_code, missed):
    with capture_logs() as logs:
        _, task = runs.run(f"log('Compacting'); sys.exit({exit_code})")
        await ended(task, "the compact ends")

    events = [entry["event"] for entry in warnings(logs)]
    assert events.count("Borg2 compact reported no statistics") == missed
    assert runs.repository_size() == (None, None)


@pytest.mark.unit
async def test_only_borg_1_is_told_how_long_to_wait_for_the_lock(
    kind, runs, monkeypatch
):
    env = {"BORG_LOCK_WAIT": "20"}
    monkeypatch.setattr(
        kind.module, "build_repository_borg_env", lambda *a, **k: (env, None)
    )
    _, task = runs.run("pass")
    await ended(task, "the job ends")

    assert ("--lock-wait" in runs.commands[0]) is (kind.borg_version == 1)


@pytest.mark.unit
@only("check-2", "compact-2")
async def test_borg_2_s_first_progress_is_written_at_once(kind, runs, monkeypatch):
    monkeypatch.setattr(kind.module, "PROGRESS_WRITE_INTERVAL", 3600)
    job_id, task = runs.run("progress(42); time.sleep(60)")
    await until(
        lambda: (
            runs.job(job_id)["progress_message"] == "Working (42/100)" or task.done()
        ),
        "the first progress is written",
    )
    assert not task.done()


@pytest.mark.unit
@only(*(kind.name for kind in SERVICES if kind.operation != "prune"))
async def test_a_borg_that_fills_stdout_ends(kind, runs):
    job_id, task = runs.run("fill(1); os.write(2, b'done\\n')")
    await ended(task, "the job ends")

    job = runs.job(job_id)
    # Borg 2's delete saves no log
    log = None if kind.name == "delete-2" else "done"
    assert (job["status"], job["log"]) == ("completed", log)


# --- prune and delete: the verdict, the log and the mark on the backup job ---


@pytest.mark.unit
@only("prune-1")
@pytest.mark.parametrize(
    "exit_code, status, message",
    [
        (0, "completed", None),
        (
            105,
            "completed_with_warnings",
            "Prune completed with warnings (exit code 105)",
        ),
        (2, "failed", "Prune failed with exit code 2"),
    ],
)
async def test_the_row_after_a_prune(runs, exit_code, status, message):
    job_id, task = runs.run(f"err({_PRUNED!r}); sys.exit({exit_code})")
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == (status, message)
    assert job["completed"]
    assert job["log"] == f"[stderr] {_PRUNED}"
    assert runs.marked_at() == (None if status == "failed" else job["completed_at"])


@pytest.mark.unit
@only("prune-1")
@pytest.mark.parametrize("dry_run", [False, True])
async def test_what_the_log_of_a_prune_keeps(runs, dry_run):
    """Both streams without their empty lines: the last 1000 of a prune, every
    one of a dry run. A name whose line has left the log counts all the same."""
    job_id, task = runs.run(
        f"""
        print({_PRUNED!r}, flush=True)
        print(" ", flush=True)
        time.sleep(0.3)
        for i in range(1500):
            err(f"line {{i}}", "")
        """,
        options={"dry_run": dry_run},
    )
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    lines = [f"[stdout] {_PRUNED}", *(f"[stderr] line {i}" for i in range(1500))]
    assert job["log"].split("\n") == (lines if dry_run else lines[-1000:])
    assert job["completed"]
    assert runs.marked_at() == (None if dry_run else job["completed_at"])


@pytest.mark.unit
@only("prune-2")
@pytest.mark.parametrize(
    "exit_code, status, progress, message",
    [
        (0, "completed", 100, "Prune completed successfully"),
        (
            1,
            "completed_with_warnings",
            100,
            "Prune completed with warnings (exit code 1)",
        ),
        (
            107,
            "completed_with_warnings",
            100,
            "Prune completed with warnings (exit code 107)",
        ),
        (2, "failed", 10, "Prune failed"),
    ],
)
async def test_the_row_after_a_borg_2_prune(runs, exit_code, status, progress, message):
    """A failure carries all of stderr, the log stdout and then stderr. Its
    backup jobs stay unmarked: the name is that of a series."""
    job_id, task = runs.run(
        f"""
        err("first", "", "second")
        print("\\n" + {_PRUNED!r}, flush=True)
        sys.exit({exit_code})
        """
    )
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    errors = {"completed": None, "failed": "first\n\nsecond"}
    assert (job["status"], job["error_message"]) == (
        status,
        errors.get(status, message),
    )
    assert (job["progress"], job["progress_message"]) == (progress, message)
    assert job["completed"]
    assert job["log"] == f"{_PRUNED}\n\nfirst\n\nsecond"
    assert job["log_name"] == f"prune_job_{job_id}.log"
    assert runs.marked_at() is None


@pytest.mark.unit
@only("prune-2")
@pytest.mark.parametrize(
    "script, error, log",
    [
        ("print('on stdout', flush=True)", "on stdout", "on stdout"),
        ("pass", "Prune failed", None),
    ],
    ids=["stdout", "nothing"],
)
async def test_a_borg_2_prune_that_failed_without_stderr(runs, script, error, log):
    job_id, task = runs.run(f"{script}; sys.exit(2)")
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", error)
    assert (job["log"], job["has_logs"]) == (log, log is not None)


@pytest.mark.unit
@only("prune-2")
async def test_a_borg_2_prune_keeps_all_of_both_streams(runs):
    """More than a pipe holds on each of them, and nothing is capped."""
    job_id, task = runs.run("fill(1); fill(2); sys.exit(2)")
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    lines = "\n".join(["x" * 1023] * 1024)
    assert job["error_message"] == lines
    assert job["log"] == f"{lines}\n\n{lines}"


@pytest.mark.unit
@only("prune-2")
async def test_output_that_is_not_utf_8_does_not_fail_a_borg_2_prune(runs):
    job_id, task = runs.run("os.write(1, b'pruned caf\\xe9\\n')")
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("completed", None)
    assert job["log"] == "pruned caf\ufffd"


@pytest.mark.unit
@only("prune-2")
async def test_a_borg_2_prune_s_log_outlives_a_failed_wait_for_a_connection(
    kind, runs, monkeypatch
):
    check_out = kind.module.check_out_off_loop

    async def fail_after_borg(db):
        if runs.processes:
            raise RuntimeError("no connection")
        await check_out(db)

    monkeypatch.setattr(kind.module, "check_out_off_loop", fail_after_borg)
    job_id, task = runs.run("print('pruned', flush=True)")
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", "no connection")
    assert (runs.service.log_dir / f"prune_job_{job_id}.log").read_text() == "pruned"


@pytest.mark.unit
@only("prune-2")
async def test_a_borg_2_prune_whose_task_is_cancelled_leaves_no_borg(runs):
    """It would hold the repository's lock with nobody waiting for it."""
    _, task = runs.run(_LOUD_ON_SIGTERM)
    await until(
        lambda: runs.ready.exists() and runs.service.running_processes, "Borg runs"
    )
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert runs.processes[0].returncode == 143
    assert runs.left_nothing()


@pytest.mark.unit
@only("prune-2")
@pytest.mark.parametrize("cancel", ["read from the row", "through the service"])
async def test_what_a_cancelled_borg_2_prune_still_prints(
    kind, runs, monkeypatch, cancel
):
    """It is dropped once the run has read the cancel from the row, and kept
    when the cancel came through the service."""
    monkeypatch.setattr(kind.module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.05)
    job_id, task = runs.run(
        """
        def stop(*_):
            err("stopping")
            sys.exit(143)
        signal.signal(signal.SIGTERM, stop)
        err("pruning")
        open(sys.argv[1], "w").close()
        while True:
            time.sleep(0.02)
        """
    )
    await until(
        lambda: runs.ready.exists() and runs.service.running_processes, "Borg runs"
    )
    if cancel == "read from the row":
        runs.set_status(job_id, "cancelled")
        verdict = ("cancelled", None, "pruning")
    else:
        assert await runs.cancel(job_id) is True
        verdict = ("failed", "pruning\nstopping", "pruning\nstopping")
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"], job["log"]) == verdict


@pytest.mark.unit
@only("delete-1")
@pytest.mark.parametrize(
    "exit_code, status, progress, message, error",
    [
        (0, "completed", 100, "Archive old deleted successfully", None),
        (
            105,
            "completed_with_warnings",
            100,
            "Archive old deleted with warnings (exit code 105)",
            "Archive deletion completed with warnings (exit code 105)\n\n{lines}",
        ),
        (2, "failed", 50, "Archive deletion failed", "{lines}"),
    ],
)
async def test_the_row_after_a_delete(
    runs, exit_code, status, progress, message, error
):
    """The error carries the last 50 lines, the log all of them."""
    job_id, task = runs.run(
        f"""
        for i in range(1500):
            err(f"line {{i}}", "")
        sys.exit({exit_code})
        """
    )
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    lines = [f"line {i}" for i in range(1500)]
    if error is not None:
        error = error.format(lines="\n".join(lines[-50:]))
    assert (job["status"], job["error_message"]) == (status, error)
    assert (job["progress"], job["progress_message"]) == (progress, message)
    assert job["process_pid"] == runs.processes[0].pid
    assert job["log"].split("\n") == lines
    assert job["completed"]
    assert runs.marked_at() == (None if status == "failed" else job["completed_at"])


@pytest.mark.unit
@pytest.mark.parametrize(
    "exit_code, status",
    [(0, "completed"), (105, "completed_with_warnings"), (2, "failed")],
)
async def test_a_log_that_cannot_be_saved_keeps_borg_s_verdict(
    kind, runs, exit_code, status
):
    runs.service.log_dir = runs.service.log_dir / "missing"
    job_id, task = runs.run(
        f"""
        err("what borg said")
        sys.exit({exit_code})
        """
    )
    await ended(task, "the job ends")

    job = runs.job(job_id)
    assert (job["status"], job["completed"]) == (status, True)
    assert "No such file" not in (job["error_message"] or "")


@pytest.mark.unit
@only("prune-1", "prune-2")
async def test_a_dry_run_whose_log_cannot_be_saved_has_failed(runs):
    """The preview reads the log: without it, it would show no archive."""
    runs.service.log_dir = runs.service.log_dir / "missing"
    job_id, task = runs.run(f"print({_PRUNED!r})", options={"dry_run": True})
    await ended(task, "the prune ends")

    job = runs.job(job_id)
    assert job["status"] == "failed"
    assert "No such file" in job["error_message"]


@pytest.mark.unit
async def test_what_the_row_says_of_a_log_that_could_not_be_saved(kind, runs):
    """The deletes and Borg 2's prune leave it to the server's log; Borg 2's
    delete saves none."""
    runs.service.log_dir = runs.service.log_dir / "missing"
    job_id, task = runs.run("err('what borg said')")
    await ended(task, "the job ends")

    log = runs.job(job_id)["log"]
    if kind.name in ("delete-1", "delete-2", "prune-2"):
        assert log is None
    else:
        assert log.startswith("Failed to save logs: ")


# --- the last writes ---------------------------------------------------------


@pytest.mark.unit
async def test_the_end_of_a_job_survives_a_locked_database(kind, runs):
    """The lock rolls the session back, and what the job had set with it."""
    locked = runs.fail_commits(
        OperationalError("COMMIT", {}, Exception("database is locked")),
        lambda row: row.completed_at is not None,
        times=2,
    )
    script = "err('what borg said'); sys.exit(1)"
    if kind.name == "compact-2":
        script = _STATISTICS + script
    job_id, task = runs.run(script)
    await ended(task, "the job ends")

    assert len(locked) == 2
    job = runs.job(job_id)
    assert job["status"] == "completed_with_warnings"
    assert "with warnings (exit code 1)" in job["error_message"]
    assert job["completed"]
    if kind.name == "delete-2":
        assert "what borg said" in job["error_message"]
    else:
        assert "what borg said" in job["log"]
    if kind.name != "prune-1":
        assert job["progress"] == 100
        assert "with warnings (exit code 1)" in job["progress_message"]
    if kind.operation in ("check", "compact"):
        assert runs.stamped()
    if kind.name == "compact-2":
        assert job["stats"]["repository_size"] == 502_000
        assert runs.repository_size() == (502_000, "compact_stats")


@pytest.mark.unit
async def test_a_failure_that_cannot_be_written_ends_the_run_all_the_same(runs):
    async def no_borg(*_command, **_kwargs):
        raise OSError("no such binary")

    failed = runs.fail_commits(
        RuntimeError("the row is gone"), lambda row: row.status == "failed"
    )
    with capture_logs() as logs:
        job_id, task = runs.run("", start=no_borg)
        await ended(task, "the job ends")

    assert len(failed) == 1
    assert runs.job(job_id)["status"] == "running"
    assert "the row is gone" in [entry.get("error") for entry in warnings(logs)]
    runs.notify.assert_not_awaited()
    assert runs.left_nothing()


@pytest.mark.unit
async def test_a_run_that_cannot_read_its_job_ends(kind, runs, monkeypatch):
    """Borg 2's prune and delete ask for the job once more and write the
    failure; the others leave the row to the executor."""
    reads = []

    def read(*job):
        reads.append(job)
        if len(reads) == 1:
            raise RuntimeError("no database")
        return resolve_maintenance_job(*job)

    monkeypatch.setattr(kind.module, "resolve_maintenance_job", read)
    job_id, task = runs.run("", start=_runs_no_borg)
    await ended(task, "the job ends")

    job = runs.job(job_id)
    verdict = ("pending", None)
    if kind.name in ("prune-2", "delete-2"):
        verdict = ("failed", "no database")
    assert (job["status"], job["error_message"]) == verdict
    assert runs.left_nothing()


# Ends with the exit code it is given once it is told to stop.
_STOPS_WITH = """
def stop(*_):
    sys.exit({exit_code})
signal.signal(signal.SIGTERM, stop)
err({pruned!r})
open(sys.argv[1], "w").close()
while True:
    time.sleep(0.02)
"""


@pytest.mark.unit
@only("prune-1", "prune-2", "delete-1")
@pytest.mark.parametrize("exit_code", [0, 143])
async def test_a_cancel_the_heartbeat_read_is_the_verdict(
    kind, runs, monkeypatch, exit_code
):
    """Whatever Borg's exit code."""
    monkeypatch.setattr(kind.module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.05)
    job_id, task = runs.run(_STOPS_WITH.format(exit_code=exit_code, pruned=_PRUNED))
    await until(runs.ready.exists, "Borg runs")
    runs.set_status(job_id, "cancelled")
    await ended(task, "the job ends")

    assert runs.processes[0].returncode == exit_code
    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("cancelled", None)
    assert job["completed"]
    assert _PRUNED in job["log"]
    if kind.module is delete_v1:
        assert job["progress_message"] == "Archive deletion cancelled"
    if kind.module is prune_v2:
        assert job["progress_message"] == "Prune cancelled"
    assert runs.marked_at() is None


@pytest.mark.unit
@only("delete-1")
@pytest.mark.parametrize(
    "exit_code, status",
    [(0, "completed"), (1, "completed_with_warnings"), (143, "cancelled")],
)
async def test_a_delete_that_outran_its_cancel_keeps_its_verdict(
    runs, exit_code, status
):
    job_id, task = runs.run(_STOPS_WITH.format(exit_code=exit_code, pruned=_PRUNED))
    await until(
        lambda: runs.ready.exists() and runs.service.running_processes, "Borg runs"
    )
    assert await runs.cancel(job_id) is True
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert job["status"] == status
    assert job["completed"]
    assert runs.marked_at() == (None if status == "cancelled" else job["completed_at"])


@pytest.mark.unit
@only("delete-1")
async def test_a_row_marked_when_the_archive_was_gone_is_not_the_verdict(
    runs, monkeypatch
):
    """The run's heartbeat has not read the cancel, and Borg has succeeded."""
    monkeypatch.setattr(delete_v1, "CANCELLATION_HEARTBEAT_INTERVAL", 3600)
    job_id, task = runs.run(
        """
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.02)
        """
    )
    await until(lambda: runs.job(job_id)["process_pid"], "Borg's PID is stored")
    runs.set_status(job_id, "cancelled")
    runs.ready.touch()
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert job["status"] == "completed"
    assert job["completed"]
    assert runs.marked_at() == job["completed_at"]


@pytest.mark.unit
@only("delete-1")
async def test_a_cancelled_delete_whose_borg_has_no_exit_code(runs, monkeypatch):
    """The run has given up waiting for a Borg that outlived SIGKILL."""

    async def give_up(*_command, job_id, runs, **_kwargs):
        runs.request_cancel(job_id)

    monkeypatch.setattr(delete_v1, "run_borg_job_process", give_up)
    job_id, task = runs.run("")
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("cancelled", None)
    assert runs.marked_at() is None


@pytest.mark.unit
@only("delete-1")
async def test_a_delete_that_does_not_run_cannot_be_cancelled(runs):
    with pytest.raises(ValueError, match="not found"):
        await runs.cancel(7)
    job_id, _ = runs.seed(status="completed")
    with pytest.raises(ValueError, match="not running"):
        await runs.cancel(job_id)

    assert runs.job(job_id)["status"] == "completed"
    assert not runs.service.runs.cancel_requested


# --- a cancel during the start -----------------------------------------------


@pytest.mark.unit
async def test_a_cancel_before_borg_starts_ends_it_at_once(kind, runs, monkeypatch):
    """The cancel finds no process and says so; the run ends Borg once it
    has started it, without a heartbeat and while the output is read. The
    verdict stays Borg's exit code, and the runner makes `cancelled` of it;
    the Borg 1 delete does so itself. No second Borg is started."""
    monkeypatch.setattr(kind.module, "CANCELLATION_HEARTBEAT_INTERVAL", 3600)
    cancels = []

    async def cancel_then_start(*_command, **kwargs):
        [job_id] = runs.service.runs.active_runs
        cancels.append(await runs.cancel(job_id))
        process = await runs.start_borg(_LOUD_ON_SIGTERM, **kwargs)
        await until(runs.ready.exists, "Borg handles SIGTERM")
        return process

    job_id, task = runs.run("", start=cancel_then_start)
    await ended(task, "the job ends")

    assert cancels == [False]
    assert [process.returncode for process in runs.processes] == [143]
    verdict = ("failed", f"{kind.title} failed with exit code 143")
    if kind.module is delete_v1:
        verdict = ("cancelled", None)
    if kind.module in (prune_v2, delete_v2):
        verdict = ("failed", "\n".join(["x" * 1023] * 1024))
    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == verdict
    runs.notify.assert_not_awaited()
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-1")
async def test_a_delete_reads_running_until_its_borg_has_ended(runs, monkeypatch):
    """A cancel before Borg starts does not write the row. This Borg finishes
    the delete in spite of it: the job completed, and the backup of the
    archive is marked, however many heartbeats came between."""
    beat = 0.05
    monkeypatch.setattr(delete_v1, "CANCELLATION_HEARTBEAT_INTERVAL", beat)
    seen = []

    async def cancel_then_start(*_command, **kwargs):
        [job_id] = runs.service.runs.active_runs
        assert await runs.cancel(job_id) is False
        seen.append(runs.job(job_id)["status"])
        process = await runs.start_borg(
            f"""
            signal.signal(signal.SIGTERM, lambda *_: None)
            open(sys.argv[1], "w").close()
            time.sleep({10 * beat})
            """,
            **kwargs,
        )
        await until(runs.ready.exists, "Borg handles SIGTERM")
        return process

    job_id, task = runs.run("", start=cancel_then_start)
    await ended(task, "the delete ends")

    assert seen == ["running"]
    assert runs.processes[0].returncode == 0
    assert runs.job(job_id)["status"] == "completed"
    assert runs.marked_at() is not None
    assert runs.left_nothing()


@pytest.mark.unit
@only("check-1")
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_check_that_breaks_off_is_reported_unless_cancelled(runs, cancelled):
    async def break_off(*_command, **_kwargs):
        if cancelled:
            [job_id] = runs.service.runs.active_runs
            await runs.cancel(job_id)
        raise OSError("no borg")

    job_id, task = runs.run("", start=break_off)
    await ended(task, "the check ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", "no borg")
    assert runs.notify.await_count == (0 if cancelled else 1)


@pytest.mark.unit
@only(*WITH_PID)
async def test_borg_is_tracked_before_its_pid_is_stored(kind, runs, monkeypatch):
    tracked = []

    def start_time(pid):
        tracked.append(
            [process.pid for process in runs.service.running_processes.values()]
            == [pid]
        )

    private = "_" if kind.borg_version == 2 else ""
    monkeypatch.setattr(kind.module, f"{private}get_process_start_time", start_time)
    _, task = runs.run("pass")
    await ended(task, "the job ends")

    assert tracked == [True]
    assert runs.left_nothing()


@pytest.mark.unit
@only(*WITH_PID)
async def test_borg_is_ended_when_its_pid_cannot_be_stored(kind, runs, monkeypatch):
    """A job that reads `failed` must not leave a Borg behind that holds the
    repository."""

    commit = borg_job_record.commit_with_retry

    async def fail_to_store_the_pid(db, **kwargs):
        if kwargs["action"].endswith("_store_pid"):
            raise RuntimeError("the row is gone")
        await commit(db, **kwargs)

    monkeypatch.setattr(borg_job_record, "commit_with_retry", fail_to_store_the_pid)
    job_id, task = runs.run("time.sleep(60)")
    await ended(task, "the job ends")

    assert runs.processes[0].returncode == -signal.SIGTERM
    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", "the row is gone")
    assert runs.left_nothing()


@pytest.mark.unit
async def test_no_mark_outlives_a_run_that_failed(runs):
    async def cancel_then_fail(*_command, **_kwargs):
        [job_id] = runs.service.runs.active_runs
        await runs.cancel(job_id)
        assert runs.service.runs.cancel_requested == {job_id}
        raise OSError("no such binary")

    job_id, task = runs.run("", start=cancel_then_fail)
    await ended(task, "the job ends")

    assert runs.job(job_id)["error_message"] == "no such binary"
    assert runs.left_nothing()


async def _runs_no_borg(*_command, **_kwargs):
    raise AssertionError("the run starts no Borg")


@pytest.mark.unit
async def test_no_mark_outlives_a_run_without_a_repository(kind, runs, monkeypatch):
    marked = _cancelled_once_the_job_is_read(kind, runs, monkeypatch)
    job_id, task = runs.run("", start=_runs_no_borg, repository_id=999)
    await ended(task, "the job ends")

    assert marked == [job_id]
    assert runs.job(job_id)["error_message"] == "Repository not found (ID: 999)"
    assert runs.left_nothing()


@pytest.mark.unit
@only("check-2", "compact-2", "prune-2", "delete-2")
@pytest.mark.parametrize("left", ["the row is terminal", "another claimed the row"])
async def test_no_mark_outlives_a_run_that_leaves_early(kind, runs, monkeypatch, left):
    status = "completed" if left == "the row is terminal" else "pending"
    monkeypatch.setattr(kind.module, "claim_running", lambda *_args: 0)
    marked = _cancelled_once_the_job_is_read(kind, runs, monkeypatch)
    job_id, task = runs.run("", start=_runs_no_borg, status=status)
    await ended(task, "the job ends")

    assert marked == [job_id]
    assert runs.job(job_id)["status"] == status
    assert runs.left_nothing()


def _cancelled_once_the_job_is_read(kind, runs, monkeypatch) -> list:
    """Leave the mark a cancel leaves once the run has read its job."""
    marked = []

    def read(db, job_id, operation):
        marked.extend(runs.service.runs.active_runs)
        runs.service.runs.cancel_requested.update(marked)
        return resolve_maintenance_job(db, job_id, operation)

    monkeypatch.setattr(kind.module, "resolve_maintenance_job", read)
    return marked


@pytest.mark.unit
@only(*(kind.name for kind in SERVICES if kind.name != "delete-1"))
async def test_a_cancel_without_a_run_leaves_no_mark(runs):
    """It would end a later run of the same job."""
    assert await runs.cancel(7) is False
    assert runs.left_nothing()


# --- Borg 2's delete: two Borg runs in one job --------------------------------

_DELETE_2 = ["borg2", "-r", "/tmp/maintained-repo", "delete", "--", ARCHIVE]
_NOT_COMPACTED = (
    "Archive deleted; the repository was not compacted, its space is not freed"
)
_COMPACT_2 = ["borg2", "-r", "/tmp/maintained-repo", "compact"]


@pytest.mark.unit
@only("delete-2")
@pytest.mark.parametrize(
    "end, status, progress, message, error",
    [
        (
            "sys.exit(0)",
            "completed",
            100,
            "Archive deleted and repository compacted",
            None,
        ),
        (
            "sys.exit(1)",
            "completed_with_warnings",
            100,
            "Archive deleted with warnings (exit code 1)",
            "Archive deletion completed with warnings (exit code 1)\n\n{lines}",
        ),
        (
            "sys.exit(107)",
            "completed_with_warnings",
            100,
            "Archive deleted with warnings (exit code 107)",
            "Archive deletion completed with warnings (exit code 107)\n\n{lines}",
        ),
        ("sys.exit(2)", "failed", 10, "Deleting archive...", "{all}"),
        ("sys.exit(143)", "failed", 10, "Deleting archive...", "{all}"),
        (
            "os.kill(os.getpid(), signal.SIGTERM)",
            "failed",
            10,
            "Deleting archive...",
            "{all}",
        ),
    ],
    ids=["0", "1", "107", "2", "143", "signal"],
)
async def test_the_row_after_a_borg_2_delete(
    runs, end, status, progress, message, error
):
    """A warning still runs the compact and carries the last 50 lines of the
    delete's stderr; an error carries all of it and runs no compact. No log, no
    PID, no mark on the backup job: the name is that of a series."""
    job_id, task = runs.run(
        f"""
        if "compact" in BORG:
            sys.exit(0)
        for i in range(60):
            err(f"line {{i}}")
        {end}
        """
    )
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    lines = [f"line {i}" for i in range(60)]
    if error is not None:
        error = error.format(lines="\n".join(lines[-50:]), all="\n".join(lines))
    assert (job["status"], job["error_message"]) == (status, error)
    assert (job["progress"], job["progress_message"]) == (progress, message)
    assert job["completed"]
    assert (job["log"], job["process_pid"]) == (None, None)
    assert runs.marked_at() is None
    commands = [list(command) for command in runs.commands]
    assert commands == ([_DELETE_2] if status == "failed" else [_DELETE_2, _COMPACT_2])
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
@pytest.mark.parametrize(
    "end, error",
    [
        ("sys.exit(2)", "Archive deletion failed with exit code 2"),
        (
            "os.kill(os.getpid(), signal.SIGTERM)",
            "Archive deletion failed: Borg was ended by signal 15",
        ),
    ],
    ids=["2", "signal"],
)
async def test_a_borg_2_delete_that_failed_without_stderr(runs, end, error):
    """Its row says how Borg ended rather than nothing."""
    job_id, task = runs.run(f"print('on stdout', flush=True); {end}")
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", error)
    assert [list(command) for command in runs.commands] == [_DELETE_2]


@pytest.mark.unit
@only("delete-2")
async def test_a_borg_2_delete_whose_borg_has_no_exit_code_has_failed(
    runs, monkeypatch
):
    """The run has given up waiting for a Borg that had closed its output."""

    async def give_up(*_command, **_kwargs):
        return None

    monkeypatch.setattr(delete_v2, "run_borg_job_process", give_up)
    job_id, task = runs.run("")
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == (
        "failed",
        "Archive deletion failed: Borg did not exit",
    )


@pytest.mark.unit
@only("delete-2")
@pytest.mark.parametrize(
    "exit_code, message",
    [
        (1, "Archive deleted and repository compacted"),
        (2, _NOT_COMPACTED),
    ],
)
async def test_a_borg_2_delete_whose_compact_failed_has_completed(
    runs, exit_code, message
):
    """The archive is gone; the compact's failure is logged, and the job does
    not claim a compact that failed."""
    with capture_logs() as logs:
        job_id, task = runs.run(
            f"""
            if "compact" in BORG:
                err("compact went wrong")
                sys.exit({exit_code})
            """
        )
        await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("completed", None)
    assert (job["progress"], job["progress_message"]) == (100, message)
    [warned] = [
        e for e in warnings(logs) if e["event"] == "Borg2 post-delete compact failed"
    ]
    assert (warned["exit_code"], warned["stderr"]) == (exit_code, "compact went wrong")


@pytest.mark.unit
@only("delete-2")
async def test_a_cancel_during_the_compact_ends_it(runs):
    """The archive is deleted: the job keeps the delete's verdict, and the
    runner makes `cancelled` of it."""
    job_id, task = runs.run(
        f"""
        if "compact" in BORG:
            {_LOUD_ON_SIGTERM.strip().replace(chr(10), chr(10) + " " * 12)}
        """
    )
    await until(
        lambda: runs.ready.exists() and runs.service.running_processes,
        "the compact runs",
    )
    assert await runs.cancel(job_id) is True
    await ended(task, "the delete ends")

    assert [process.returncode for process in runs.processes] == [0, 143]
    job = runs.job(job_id)
    assert (job["status"], job["progress_message"]) == ("completed", _NOT_COMPACTED)
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
async def test_a_borg_2_delete_survives_a_locked_database_between_its_runs(runs):
    locked = runs.fail_commits(
        OperationalError("COMMIT", {}, Exception("database is locked")),
        lambda row: row.progress_percent == 60,
        times=2,
    )
    job_id, task = runs.run("pass")
    await ended(task, "the delete ends")

    assert len(locked) == 2
    job = runs.job(job_id)
    assert (job["status"], job["progress"]) == ("completed", 100)
    assert [list(command) for command in runs.commands] == [_DELETE_2, _COMPACT_2]


@pytest.mark.unit
@only("delete-2")
@pytest.mark.parametrize(
    "path, message",
    [
        (
            "rest://borg@repo.example/backups/one",
            "rest:// repository URLs were removed",
        ),
        ("/tmp/maintained-repo", "No such file"),
    ],
    ids=["refused URL", "no Borg"],
)
async def test_a_borg_2_delete_that_cannot_run_borg_has_failed(
    kind, runs, monkeypatch, path, message
):
    from app.core.borg2 import ensure_borg2_repository_url

    monkeypatch.setattr(
        kind.module, "ensure_borg2_repository_url", ensure_borg2_repository_url
    )
    monkeypatch.setattr(kind.module, "_get_borg2_binary", lambda: "/no/such/borg2")
    original_seed = runs.seed

    def seed(**job):
        job_id, repository_id = original_seed(**job)
        with runs.database.sessions() as session:
            session.get(Repository, repository_id).path = path
            session.commit()
        return job_id, repository_id

    runs.seed = seed
    start = _runs_no_borg if path.startswith("rest") else runs._start
    job_id, task = runs.run("", start=start)
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert job["status"] == "failed"
    assert message in job["error_message"]
    assert job["completed"]
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
async def test_a_cancel_that_reached_a_finished_delete_starts_no_compact(runs):
    """Borg has removed the archive and ends with exit code 0 in spite of the
    signal. The cancel has ended the process; nothing would stop a compact."""
    job_id, task = runs.run(
        """
        if "compact" in BORG:
            sys.exit(0)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        open(sys.argv[1], "w").close()
        while True:
            time.sleep(0.02)
        """
    )
    await until(
        lambda: runs.ready.exists() and runs.service.running_processes, "Borg runs"
    )
    assert await runs.cancel(job_id) is True
    await ended(task, "the delete ends")

    assert [list(command) for command in runs.commands] == [_DELETE_2]
    assert [process.returncode for process in runs.processes] == [0]
    job = runs.job(job_id)
    assert (job["status"], job["progress_message"]) == ("completed", _NOT_COMPACTED)
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
async def test_a_cancel_between_the_two_runs_starts_no_compact(kind, runs, monkeypatch):
    """No process to end: the cancel says so, and the run remembers it."""
    check_out = kind.module.check_out_off_loop
    answers = []

    async def cancel_after_the_delete(db):
        if runs.processes and not answers:
            [job_id] = runs.service.runs.active_runs
            answers.append(await runs.cancel(job_id))
        await check_out(db)

    monkeypatch.setattr(kind.module, "check_out_off_loop", cancel_after_the_delete)
    job_id, task = runs.run("pass")
    await ended(task, "the delete ends")

    assert answers == [False]
    assert [list(command) for command in runs.commands] == [_DELETE_2]
    job = runs.job(job_id)
    assert (job["status"], job["progress_message"]) == ("completed", _NOT_COMPACTED)
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
async def test_a_borg_2_delete_takes_no_option_for_an_archive(kind, runs):
    """An archive name that Borg would read as an option is refused before
    Borg runs."""
    kind = Service(**{**kind.__dict__, "arguments": ("--sentinel",)})
    runs.kind = kind
    job_id, task = runs.run("", start=_runs_no_borg)
    await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["completed"]) == ("failed", True)
    assert job["error_message"] == "archive selector must not start with a hyphen"
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
async def test_a_borg_2_delete_whose_compact_cannot_start_has_completed(runs):
    """The archive is gone: the job keeps the delete's verdict."""

    async def no_compact(*command, **kwargs):
        runs.commands.append(command)
        if "compact" in command:
            raise OSError("no more processes")
        return await runs.start_borg("pass", *command, **kwargs)

    with capture_logs() as logs:
        job_id, task = runs.run("", start=no_compact)
        await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("completed", None)
    assert (job["progress"], job["progress_message"]) == (100, _NOT_COMPACTED)
    [warned] = [
        e for e in warnings(logs) if e["event"] == "Borg2 post-delete compact failed"
    ]
    assert (warned["exit_code"], warned["stderr"]) == (None, "no more processes")
    assert runs.left_nothing()


@pytest.mark.unit
@only("delete-2")
async def test_a_failed_wait_for_a_connection_after_the_compact_is_no_failed_compact(
    kind, runs, monkeypatch
):
    """It is the job's failure, as after the delete."""
    check_out = kind.module.check_out_off_loop

    async def fail_after_the_compact(db):
        if len(runs.processes) == 2:
            raise RuntimeError("no connection")
        await check_out(db)

    monkeypatch.setattr(kind.module, "check_out_off_loop", fail_after_the_compact)
    with capture_logs() as logs:
        job_id, task = runs.run("pass")
        await ended(task, "the delete ends")

    job = runs.job(job_id)
    assert (job["status"], job["error_message"]) == ("failed", "no connection")
    assert "Borg2 post-delete compact failed" not in [
        entry["event"] for entry in warnings(logs)
    ]
