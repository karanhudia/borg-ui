"""The SIGTERM/wait/SIGKILL routine the tracking services share."""

import asyncio
import os
import signal
import sys
import time
from unittest.mock import AsyncMock, MagicMock

import psutil
import pytest
import pytest_asyncio

from app.services.process_cancel import (
    _kill,
    communicate_or_kill,
    end_child,
    terminate_process,
    terminate_tracked_process,
)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_nothing_tracked_is_false_not_an_error():
    """`cancel_watcher` reads a `False` as "not started yet, poll again", so
    an untracked job must come back rather than raise."""
    assert await terminate_tracked_process({}, 7, "prune") is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_process_that_exits_on_sigterm_is_not_killed():
    process = MagicMock()
    process.pid = 111
    process.wait = AsyncMock(return_value=None)

    assert await terminate_tracked_process({7: process}, 7, "prune") is True
    process.terminate.assert_called_once()
    process.kill.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_process_that_ignores_sigterm_is_killed(monkeypatch):
    """The grace period is the only thing standing between a wedged Borg and
    a repository lane held forever, so the SIGKILL escalation has to fire."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.01)
    process = MagicMock()
    process.pid = 222
    waits = [asyncio.Event().wait(), None]

    async def wait():
        result = waits.pop(0)
        if result is None:
            return None
        await result

    process.wait = wait

    assert await terminate_tracked_process({7: process}, 7, "prune") is True
    process.terminate.assert_called_once()
    process.kill.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_process_that_raises_on_terminate_is_false():
    """An already-reaped process raises; the caller keeps polling."""
    process = MagicMock()
    process.pid = 333
    process.terminate.side_effect = ProcessLookupError("no such process")

    assert await terminate_tracked_process({7: process}, 7, "prune") is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_terminate_process_takes_a_process_the_caller_already_holds():
    """The services call this from inside their own run, where the process is
    a local rather than a `running_processes` entry."""
    process = MagicMock()
    process.pid = 444
    process.wait = AsyncMock(return_value=None)

    assert await terminate_process(process, 7, "borg2 check") is True
    process.terminate.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancelled_task_does_not_wait_forever_on_a_wedged_process(monkeypatch):
    """The `except asyncio.CancelledError` handlers used to be `terminate()`
    followed by a bare `await process.wait()`: no timeout and no SIGKILL, so a
    Borg that ignores SIGTERM (it installs a handler to unlock the repository
    cleanly) hung the task and held the lane forever. Going through the shared
    routine gives those paths the escalation."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.01)
    process = MagicMock()
    process.pid = 555
    ignored_sigterm = asyncio.Event()

    async def wait():
        if not process.kill.called:
            await ignored_sigterm.wait()
        return None

    process.wait = wait

    result = await asyncio.wait_for(terminate_process(process, 7, "prune"), timeout=2.0)

    assert result is True
    process.kill.assert_called_once()


@pytest.fixture
def slow_children(monkeypatch):
    """Every subprocess becomes a `sleep 30` that outlasts the runner's
    timeout; the started processes are collected for the assertions."""
    started = []
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*_args, **kwargs):
        # Borg's ssh goes with it only then
        assert kwargs["start_new_session"] is True
        process = await real_exec(
            "sleep",
            "30",
            stdin=kwargs.get("stdin"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        started.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    yield started
    for process in started:
        if process.returncode is None:
            process.kill()


@pytest.mark.unit
async def test_communicate_or_kill_ends_its_child_on_timeout():
    process = await asyncio.create_subprocess_exec(
        "sleep", "30", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    with pytest.raises(asyncio.TimeoutError):
        await communicate_or_kill(process, timeout=0.2, input=b"")
    # SIGTERM, not SIGKILL: Borg releases its lock on SIGTERM.
    assert process.returncode == -signal.SIGTERM


@pytest.mark.unit
async def test_communicate_or_kill_kills_a_child_that_ignores_sigterm(monkeypatch):
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.2)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
    )
    await process.stdout.readline()
    with pytest.raises(asyncio.TimeoutError):
        await communicate_or_kill(process, timeout=0.2)
    assert process.returncode == -signal.SIGKILL


@pytest.mark.unit
async def test_communicate_or_kill_reaps_a_child_whose_output_filled_the_pipe(
    monkeypatch,
):
    """asyncio reports the exit only once both pipes are closed. A child that
    keeps writing through the SIGTERM grace period fills the reader's buffer,
    the reader pauses, and nothing reads the EOF once `communicate` is
    cancelled; without draining, the reap never returns."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.5)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while True: sys.stdout.write('x' * 65536)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    started = time.monotonic()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(communicate_or_kill(process, timeout=0.5), 10)
        # The 0.5 s deadline plus the grace period, not the 10 s guard.
        assert time.monotonic() - started < 5
        assert process.returncode is not None
    finally:
        if process.returncode is None:
            process.kill()


@pytest.mark.unit
async def test_communicate_or_kill_ends_its_child_on_cancellation():
    process = await asyncio.create_subprocess_exec(
        "sleep", "30", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    task = asyncio.create_task(communicate_or_kill(process, timeout=30, input=b""))
    await asyncio.sleep(0.2)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.returncode is not None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.unit
async def test_a_timed_out_repository_command_ends_its_borg(slow_children, monkeypatch):
    """#1259: the info and archive list routes answered while Borg kept
    running and kept its lock."""
    from app.api import repositories

    monkeypatch.setattr(
        repositories, "_prepare_repository_borg_env", lambda *a, **k: ({}, None)
    )
    with pytest.raises(asyncio.TimeoutError):
        await repositories._run_repository_command(
            MagicMock(), MagicMock(), ["borg", "info"], 0.2
        )
    assert [p.returncode is not None for p in slow_children] == [True]


@pytest.mark.unit
async def test_a_timed_out_borg1_command_ends_its_borg(slow_children):
    from app.core.borg import BorgInterface

    result = await BorgInterface()._execute_command(["borg", "info"], timeout=0.2)
    assert result["success"] is False
    assert [p.returncode is not None for p in slow_children] == [True]


@pytest.mark.unit
async def test_a_timed_out_borg2_command_ends_its_borg(slow_children):
    from app.core.borg2 import Borg2Interface

    result = await Borg2Interface()._run(["borg2", "info"], timeout=0.2)
    assert result["success"] is False
    assert [p.returncode is not None for p in slow_children] == [True]


@pytest.mark.unit
async def test_communicate_or_kill_gives_up_on_a_pipe_a_grandchild_holds(
    monkeypatch,
):
    """A pipe held past SIGKILL must not keep the caller waiting for as long
    as the grandchild lives."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.2)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, subprocess, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "child = subprocess.Popen(['sleep', '30'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
    )
    grandchild = int(await process.stdout.readline())
    started = time.monotonic()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(communicate_or_kill(process, timeout=0.2), 10)
        assert time.monotonic() - started < 5
        assert process.returncode == -signal.SIGKILL
    finally:
        os.kill(grandchild, signal.SIGKILL)


async def _a_child_that_ignores_sigterm():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print(flush=True)\n"
        "time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
    )
    # the handler is in place once the child has written its first line
    await process.stdout.readline()
    return process


@pytest.mark.unit
async def test_a_second_cancellation_does_not_skip_the_sigkill(monkeypatch):
    """A job's task is cancelled while its stop waits out the grace period.
    The stop goes on to SIGKILL; a Borg that ignores SIGTERM would otherwise
    live on, holding its repository lock."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.2)
    process = await _a_child_that_ignores_sigterm()
    try:
        stop = asyncio.ensure_future(terminate_process(process, 7, "prune"))
        await asyncio.sleep(0.05)
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop

        await asyncio.wait_for(process.wait(), 5)
        assert process.returncode == -signal.SIGKILL
    finally:
        if process.returncode is None:
            process.kill()


@pytest.mark.unit
async def test_a_pipe_nobody_reads_does_not_hold_the_stop(monkeypatch):
    """A caller that gave up reading (a timed-out `communicate`) stops the
    process. Borg ignores SIGTERM and goes on writing: asyncio reports its
    exit only once the pipes are closed, and they are not while the unread
    output sits in them, so each wait is bounded."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.2)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print(flush=True)\n"
        "while True: sys.stderr.write('x' * 65535 + '\\n')",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        # a small buffer: the first write leaves the pipe unread
        limit=1024,
    )
    try:
        # the handler is in place once the child has written its first line
        await process.stdout.readline()
        started = time.monotonic()
        result = await asyncio.wait_for(terminate_process(process, 7, "backup"), 10)

        assert result is True
        assert time.monotonic() - started < 5
        assert process.returncode == -signal.SIGKILL
    finally:
        if process.returncode is None:
            process.kill()
        await asyncio.wait_for(process.communicate(), 5)


@pytest.mark.unit
async def test_a_process_still_running_after_sigkill_is_false(monkeypatch):
    """A Borg stuck in uninterruptible I/O outlives SIGKILL for a while; the
    stop says so rather than report it ended, and `cancel_watcher` polls
    again."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.01)
    process = MagicMock()
    process.pid = 666
    process.returncode = None

    async def wait():
        await asyncio.Event().wait()

    process.wait = wait

    assert await terminate_process(process, 7, "check") is False
    process.kill.assert_called_once()


# A command and the child it starts, as Borg and its ssh. The child notes a
# SIGTERM instead of ending on it, and ends by itself after 30 s.
_CHILD = """
import pathlib, signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: pathlib.Path(sys.argv[1]).touch())
print("ready", flush=True)
for _ in range(300):
    time.sleep(0.1)
"""
_LEADER = """
import os, signal, subprocess, sys, time
on_term = signal.SIG_IGN if sys.argv[1] == "ignores" else lambda *_: os._exit(0)
signal.signal(signal.SIGTERM, on_term)
child = subprocess.Popen([sys.executable, "-c", sys.argv[2], sys.argv[3]])
print(child.pid, flush=True)
time.sleep(30)
"""


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _gone(pid: int) -> bool:
    for _ in range(100):
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


@pytest_asyncio.fixture
async def start_with_child(monkeypatch, tmp_path):
    """Start a leader that "ignores" or "obeys" SIGTERM and its child; return
    the process and the child's pid."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.3)
    started = []

    async def start(on_sigterm: str, own_session: bool = True):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _LEADER,
            on_sigterm,
            _CHILD,
            str(tmp_path / "child-got-sigterm"),
            stdout=asyncio.subprocess.PIPE,
            start_new_session=own_session,
        )
        lines = [await asyncio.wait_for(process.stdout.readline(), 10) for _ in "ab"]
        child = next(int(line) for line in lines if line.strip().isdigit())
        started.append((process, child))
        return process, child

    yield start
    for process, child in started:
        if process.returncode is None:
            process.kill()
        if _alive(child):
            os.kill(child, signal.SIGKILL)
        await asyncio.wait_for(process.communicate(), 5)


async def _terminate(process) -> None:
    await terminate_process(process, 7, "check")


@pytest.mark.unit
@pytest.mark.parametrize("stop", [_terminate, end_child])
async def test_the_kill_takes_what_the_process_started(
    start_with_child, tmp_path, stop
):
    """The SIGTERM is for the process alone: Borg needs its ssh to release
    its lock."""
    process, child = await start_with_child("ignores")
    await asyncio.wait_for(stop(process), 10)
    assert process.returncode == -signal.SIGKILL
    assert await _gone(child)
    assert not (tmp_path / "child-got-sigterm").exists()


@pytest.mark.unit
async def test_a_second_cancellation_does_not_spare_the_child(start_with_child):
    process, child = await start_with_child("ignores")
    stop = asyncio.ensure_future(_terminate(process))
    await asyncio.sleep(0.05)
    stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert await _gone(child)


@pytest.mark.unit
@pytest.mark.parametrize("stop", [_terminate, end_child])
async def test_a_child_that_outlives_its_leader_is_killed(start_with_child, stop):
    """The leader ends on SIGTERM; its child holds the output pipe open."""
    process, child = await start_with_child("obeys")
    await asyncio.wait_for(stop(process), 10)
    assert process.returncode == 0
    assert await _gone(child)


@pytest.mark.unit
@pytest.mark.parametrize("stop", [_terminate, end_child])
async def test_no_group_is_signalled_for_a_process_in_the_servers_group(
    start_with_child, monkeypatch, stop
):
    killpg = MagicMock()
    monkeypatch.setattr("app.services.process_cancel.os.killpg", killpg)
    process, child = await start_with_child("ignores", own_session=False)
    await asyncio.wait_for(stop(process), 10)
    assert process.returncode == -signal.SIGKILL
    assert _alive(child)
    killpg.assert_not_called()


@pytest.mark.unit
async def test_an_empty_group_is_not_signalled(monkeypatch):
    """Nor one whose id went to another process after the group had emptied,
    nor the group of a process that is not a child of the server."""
    process = await asyncio.create_subprocess_exec("true", start_new_session=True)
    await process.wait()
    _kill(process)

    other = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        _kill(MagicMock(pid=other.pid, returncode=0))
        await asyncio.sleep(0.2)
        assert other.returncode is None
        with monkeypatch.context() as patched:
            patched.setattr("app.services.process_cancel.os.getpid", lambda: 1)
            _kill(MagicMock(pid=other.pid, returncode=None))
        await asyncio.sleep(0.2)
        assert other.returncode is None
    finally:
        other.kill()
        await other.wait()
