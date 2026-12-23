"""What a backup's Borg run leaves behind, seen from outside the run: how
Borg is started, the log the backup keeps of it with the hooks around it,
and what Borg still prints after a cancel.

The backups run in the real service against a database, with a Borg the test
drives (`tests/unit/test_backup_progress_off_event_loop.py`).
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

import app.services.backup_service as backup_module
from app.database.models import SystemSettings
from tests.unit.test_backup_progress_off_event_loop import (  # noqa: F401
    Borg,
    _backups,
    _database,
    mqtt,
)
from tests.utils.off_loop import KINDS, until

# The names the backup adds to the environment it inherits.
BORG_ENVIRONMENT = {
    "BORG_EXIT_CODES",
    "BORG_HOSTNAME_IS_UNIQUE",
    "BORG_LOCK_WAIT",
    "BORG_PACK_CACHE_SIZE",
    "BORG_RELOCATED_REPO_ACCESS_IS_OK",
    "BORG_RSH",
    "BORG_STORE_CACHE",
    "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK",
    "RCLONE_CONFIG",
}

# What `borg create --json` prints at its end, one document over many lines.
RESULT_DOCUMENT = json.dumps(
    {
        "archive": {
            "id": "a" * 64,
            "name": "the-archive",
            "stats": {
                "original_size": 7000,
                "compressed_size": 3500,
                "deduplicated_size": 1750,
                "nfiles": 7,
            },
        },
        "repository": {"id": "b" * 64},
    },
    indent=4,
).splitlines()


@pytest.fixture(params=KINDS)
def database(request, tmp_path, monkeypatch):
    yield from _database(request.param, tmp_path, monkeypatch)


@pytest.fixture
async def backups(database, mqtt, tmp_path, monkeypatch):  # noqa: F811
    async for backups in _backups(database, tmp_path, monkeypatch):
        yield backups


def _prints(borg: Borg, *lines: str) -> None:
    for line in lines:
        borg.printed += 1
        borg._lines.put_nowait(line.encode())


def _hooks(service, monkeypatch, *, pre: list[str], post: list[str]) -> None:
    """Pre- and post-backup hooks that ran one script each and printed
    `pre` and `post`."""

    async def execute_hooks(*, hook_type, **kwargs):
        lines = pre if hook_type == "pre-backup" else post
        return {
            "success": True,
            "execution_logs": list(lines),
            "scripts_executed": 1,
            "scripts_failed": 0,
            "using_library": False,
        }

    monkeypatch.setattr(service, "_execute_hooks", execute_hooks)


def _log_save_policy(database, policy: str) -> None:
    with database.sessions() as session:
        session.add(SystemSettings(log_save_policy=policy))
        session.commit()


def _job(database, job_id: int) -> dict:
    with database.sessions() as session:
        job = backup_module.resolve_backup_job(session, job_id)
        return {
            "status": job.status,
            "error_message": job.error_message,
            "logs": job.logs,
            "log_file_path": job.log_file_path,
            "archive_id": job.archive_id,
            "original_size": job.original_size,
            "deduplicated_size": job.deduplicated_size,
            "nfiles": job.nfiles,
        }


def _started_borg(backups) -> tuple[list, dict]:
    [call] = backup_module.asyncio.create_subprocess_exec.call_args_list
    return list(call.args), call.kwargs


# --- how Borg is started ----------------------------------------------------


@pytest.mark.unit
async def test_borg_is_started_with_one_pipe_and_the_borg_environment(
    database, backups, monkeypatch
):
    """Borg's stderr goes into its stdout, in the inherited environment with
    the Borg settings added, without a working directory of its own."""
    for name in BORG_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    job_id, borg, task = await backups.start()
    borg.exits(0)
    await task

    command, options = _started_borg(backups)
    repository = backups.tmp_path / "repo"
    assert command[:4] == ["borg", "--lock-wait", "180", "create"]
    assert any(argument.startswith(f"{repository}::") for argument in command)
    assert command[-1] == str(backups.tmp_path / "repo-source")
    assert options["stdout"] == asyncio.subprocess.PIPE
    assert options["stderr"] == asyncio.subprocess.STDOUT
    assert options["cwd"] is None
    environment = set(options["env"])
    assert environment - set(os.environ) == BORG_ENVIRONMENT
    assert set(os.environ) <= environment


@pytest.mark.unit
async def test_borg_runs_in_the_mount_of_an_ssh_source(database, backups, monkeypatch):
    """An SSH source mounted under one root: Borg runs there, with the
    source's path relative to it, so the archive keeps the source's paths."""
    mount_root = backups.tmp_path / "mounts" / "job"
    mount_root.mkdir(parents=True)

    async def prepared_source_paths(source_paths, job_id, **kwargs):
        return [str(mount_root / "srv/data")], [(str(mount_root), "srv/data")]

    monkeypatch.setattr(backups.service, "_prepare_source_paths", prepared_source_paths)
    job_id, borg, task = await backups.start()
    borg.exits(0)
    await task

    command, options = _started_borg(backups)
    assert command[-1] == "srv/data"
    assert options["cwd"] == str(mount_root)
    assert options["stderr"] == asyncio.subprocess.STDOUT


# --- the log the backup keeps ------------------------------------------------


@pytest.mark.unit
async def test_the_saved_log_holds_the_hooks_around_borgs_output(
    database, backups, monkeypatch
):
    """The log file a backup saves: the pre-backup hooks' lines, Borg's,
    and the post-backup hooks' under a heading, word for word."""
    _log_save_policy(database, "all_jobs")
    _hooks(
        backups.service,
        monkeypatch,
        pre=["pre-backup: one", "pre-backup: two"],
        post=["post-backup: one"],
    )
    job_id, borg, task = await backups.start()
    _prints(borg, "Borg says one", "  Borg says two  ", "")
    await until(lambda: borg.has_read(borg.printed), "the backup reads the lines")
    assert backups.service.get_log_buffer(job_id) == (
        ["pre-backup: one", "pre-backup: two", "Borg says one", "Borg says two", ""],
        True,
    )
    borg.exits(0)
    await task

    job = _job(database, job_id)
    assert job["status"] == "completed"
    log_file = Path(job["log_file_path"])
    assert log_file.parent == backups.service.log_dir
    assert log_file.name.startswith(f"backup_job_{job_id}_")
    assert (
        job["logs"]
        == log_file.read_text()
        == (
            "pre-backup: one\n"
            "pre-backup: two\n"
            "Borg says one\n"
            "Borg says two\n"
            "\n"
            "\n=== Post-backup Hook Logs ===\n"
            "post-backup: one\n"
        )
    )
    assert job_id not in backups.service.log_buffers


@pytest.mark.unit
async def test_a_log_not_saved_as_a_file_is_kept_on_the_job(
    database, backups, monkeypatch
):
    """By the default policy a clean backup keeps no file of its own: its
    log, the hooks' lines around Borg's, is kept on the job."""
    _hooks(
        backups.service,
        monkeypatch,
        pre=["pre-backup: one"],
        post=["post-backup: one", "post-backup: two"],
    )
    job_id, borg, task = await backups.start()
    _prints(borg, "Borg says one")
    borg.exits(0)
    await task

    job = _job(database, job_id)
    assert job["status"] == "completed"
    assert Path(job["log_file_path"]).parent != backups.service.log_dir
    assert job["logs"] == (
        "pre-backup: one\nBorg says one\npost-backup: one\npost-backup: two"
    )
    assert list(backups.service.log_dir.iterdir()) == []


# --- what Borg prints after a cancel -----------------------------------------


class BorgThatFinishesFirst(Borg):
    """A Borg that has written its archive when the signal comes: it prints
    its result document and exits with 0."""

    def terminate(self) -> None:
        self.terminated = True
        _prints(self, *RESULT_DOCUMENT)
        self.exits(0)


@pytest.mark.unit
async def test_a_borg_that_finished_before_the_cancel_keeps_its_archive(
    database, backups, monkeypatch
):
    """The heartbeat reads the cancel and Borg is signalled, but it has
    finished: what it prints then is read and kept, and the backup records
    the archive its result document names."""
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)
    job_id, borg, task = await backups.start()
    borg.__class__ = BorgThatFinishesFirst
    _prints(borg, "Borg says one")
    await until(lambda: borg.has_read(borg.printed), "the backup reads the line")

    database.set_status(job_id, "cancelled")
    await task

    assert borg.terminated
    job = _job(database, job_id)
    assert job["status"] == "completed"
    assert job["error_message"] is None
    assert job["archive_id"] == "a" * 64
    assert (job["original_size"], job["deduplicated_size"], job["nfiles"]) == (
        7000,
        1750,
        7,
    )
    assert job["logs"].splitlines() == [
        "Borg says one",
        *(line.strip() for line in RESULT_DOCUMENT),
    ]


# --- a cancel after Borg ------------------------------------------------------


class BorgThatIsGone(Borg):
    """As asyncio's process once it has exited and its pipe is closed."""

    def terminate(self) -> None:
        if self.returncode is not None:
            raise ProcessLookupError()
        super().terminate()


@pytest.mark.unit
async def test_a_cancel_during_the_post_backup_hooks_leaves_the_verdict(
    database, backups, monkeypatch
):
    """Borg has ended and the post-backup hooks run when the cancel comes:
    there is no Borg left to stop, the canceller says so, the hooks run to
    their end and the backup keeps Borg's verdict. The run is still under
    way until they have ended."""
    hooks_run, hooks_may_end = asyncio.Event(), asyncio.Event()

    async def execute_hooks(*, hook_type, **kwargs):
        if hook_type == "post-backup":
            hooks_run.set()
            await hooks_may_end.wait()
        return {
            "success": True,
            "execution_logs": [f"{hook_type}: done"],
            "scripts_executed": 1,
            "scripts_failed": 0,
            "using_library": False,
        }

    monkeypatch.setattr(backups.service, "_execute_hooks", execute_hooks)
    job_id, borg, task = await backups.start()
    borg.__class__ = BorgThatIsGone
    borg.exits(0)
    await until(hooks_run.is_set, "the post-backup hooks run")

    assert await backups.service.cancel_backup(job_id) is False
    assert not await backups.service.wait_for_verdict(job_id, timeout=0.05)
    assert not task.done()

    hooks_may_end.set()
    await task
    assert await backups.service.wait_for_verdict(job_id, timeout=0.05)
    job = _job(database, job_id)
    assert job["status"] == "completed"
    assert job["error_message"] is None
    assert job["logs"].splitlines() == ["pre-backup: done", "post-backup: done"]


# --- a line over the reader's limit -------------------------------------------

# Prints a line of 3 MiB, then more than a pipe holds, then a last line, and
# exits.
_LONG_LINE = """
import os
os.write(1, b"y" * (3 * 1024 * 1024) + b"\\n")
for _ in range(1024):
    os.write(1, b"x" * 1023 + b"\\n")
os.write(1, b"the end\\n")
"""


@pytest.mark.unit
async def test_a_line_over_the_limit_does_not_stop_the_backup(
    database, backups, monkeypatch
):
    """Borg prints a line longer than the reader takes. The reading goes on,
    so Borg is not left blocked on a full pipe, and the backup ends with
    what Borg printed after that line."""
    processes = []

    async def start(*command, **kwargs):
        kwargs.pop("cwd", None)
        process = await asyncio.subprocess.create_subprocess_exec(
            sys.executable, "-c", _LONG_LINE, **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(backup_module.asyncio, "create_subprocess_exec", start)
    job_id, borg, task = await backups.start(wait_for_borg=False)
    try:
        await until(task.done, "the backup ends")
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
                # an exit is reported only once the pipe is closed, and a
                # reader that stopped leaves it open
                await asyncio.wait({asyncio.ensure_future(process.wait())}, timeout=5)

    task.result()
    job = _job(database, job_id)
    assert job["status"] == "completed"
    assert job["logs"].splitlines()[-1] == "the end"


class BorgThatOutlivesSigkill(Borg):
    """Closes its pipe on SIGTERM, but neither signal ends it."""

    def terminate(self) -> None:
        self.terminated = True
        self._lines.put_nowait(None)

    def kill(self) -> None:
        pass


@pytest.mark.unit
async def test_a_cancelled_backup_whose_borg_outlives_sigkill_ends_cancelled(
    database, backups, monkeypatch
):
    """The heartbeat reads the cancel and SIGKILL does not end Borg: the
    backup stops waiting for its exit after a bound, and is cancelled."""
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.05)
    monkeypatch.setattr("app.services.borg_job_process.EXIT_WAIT_SECONDS", 0.05)
    job_id, borg, task = await backups.start()
    borg.__class__ = BorgThatOutlivesSigkill

    database.set_status(job_id, "cancelled")
    await until(task.done, "the backup ends")

    task.result()
    assert borg.terminated and borg.returncode is None
    job = _job(database, job_id)
    assert job["status"] == "cancelled"
    assert job_id not in backups.service.running_processes
