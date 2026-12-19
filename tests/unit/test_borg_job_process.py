"""The shared run of a job's Borg process, against real child processes."""

import asyncio
import os
import signal
import sys
import textwrap

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

import app.services.borg_job_process as module
from app.database.database import JobSessionTurns
from app.services.borg_job_process import (
    BorgJobRuns,
    LogWindow,
    classify_exit,
    end_unread_process,
    run_borg_job_process,
)
from app.services.process_cancel import terminate_tracked_process
from tests.utils.off_loop import ended, until

JOB = 7

# What the children's scripts use: `fill` writes more than a pipe and the
# reader's buffer hold together, `ready` tells the test that the child handles
# SIGTERM as it should, `wait` runs until it is ended.
_PRELUDE = textwrap.dedent(
    """
    import os, signal, sys, time

    def fill(fd, kib=1024):
        for _ in range(kib):
            os.write(fd, b"x" * 1023 + b"\\n")

    def ready():
        open(sys.argv[1], "w").close()

    def wait():
        while True:
            time.sleep(0.02)
    """
)

# Fills the pipe on SIGTERM before it exits, as a Borg that logs while it
# releases its lock.
_LOUD_ON_SIGTERM = """
def stop(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    fill({fd})
    sys.exit(143)
signal.signal(signal.SIGTERM, stop)
ready()
wait()
"""

_IGNORES_SIGTERM = """
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready()
while True:
    fill(1, 1)
    fill(2, 1)
    time.sleep(0.001)
"""


@pytest.fixture
def short_grace(monkeypatch):
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.3)


class Run:
    """One run of the function, and what it was told and called."""

    def __init__(self, tmp_path, session) -> None:
        self.session = session
        self.ready = tmp_path / "ready"
        self.runs = BorgJobRuns()
        self.running = self.runs.running_processes
        self.status = "running"
        self.lines = []
        self.process = None
        self.tracked_at_start = None
        self.last_turns = 0
        self.tasks = []

    async def on_started(self, process) -> None:
        self.process = process
        self.tracked_at_start = self.running.get(JOB)

    def on_line(self, stream, line) -> None:
        self.lines.append((stream, line))

    async def last(self) -> None:
        self.last_turns += 1

    def start(self, script: str, **overrides) -> asyncio.Task:
        code = _PRELUDE + textwrap.dedent(script)
        arguments = {
            "env": dict(os.environ),
            "job_id": JOB,
            "label": "test",
            "runs": self.runs,
            "turns": JobSessionTurns(self.session, job_id=JOB),
            "read_status": lambda: self.status,
            "heartbeat_interval": 0.05,
            "on_started": self.on_started,
            "on_line": self.on_line,
            "last": self.last,
            **overrides,
        }
        task = asyncio.ensure_future(
            run_borg_job_process(
                [sys.executable, "-c", code, str(self.ready)], **arguments
            )
        )
        self.tasks.append(task)
        return task

    async def child_is_ready(self, task) -> None:
        """And the run has got as far as `on_started`."""
        await until(
            lambda: (self.ready.exists() and self.process is not None) or task.done(),
            "the child is ready",
        )
        assert not task.done(), task


@pytest.fixture
async def run(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'turns.db'}")
    session = Session(engine)
    run = Run(tmp_path, session)
    try:
        yield run
    finally:
        for task in run.tasks:
            task.cancel()
        await asyncio.gather(*run.tasks, return_exceptions=True)
        if run.process is not None and run.process.returncode is None:
            run.process.kill()
        session.close()
        engine.dispose()


@pytest.fixture
def handles_sigterm_at_once(run, monkeypatch):
    """The run gets its child only once that handles SIGTERM."""
    start = asyncio.create_subprocess_exec

    async def start_and_wait(*args, **kwargs):
        process = await start(*args, **kwargs)
        run.process = process
        await until(run.ready.exists, "the child is ready")
        return process

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", start_and_wait)


# --- reading -----------------------------------------------------------------


@pytest.mark.unit
async def test_both_pipes_are_read_to_their_end(run):
    """A child that fills stdout, then stderr, ends: neither pipe is left
    for it to block on."""
    task = run.start("fill(1); fill(2); sys.exit(3)")

    assert await ended(task, "the run ends") == 3
    streams = [stream for stream, _ in run.lines]
    assert (streams.count("stdout"), streams.count("stderr")) == (1024, 1024)
    assert run.process.stdout.at_eof() and run.process.stderr.at_eof()
    assert run.last_turns == 1


@pytest.mark.unit
async def test_lines_arrive_decoded_and_stripped(run):
    task = run.start(r"os.write(2, b'  one \xff\n\ntwo')")

    assert await ended(task, "the run ends") == 0
    assert run.lines == [("stderr", "one �"), ("stderr", ""), ("stderr", "two")]


@pytest.mark.unit
async def test_a_line_over_the_limit_does_not_stop_the_reading(run):
    """What follows is read, and the child can end."""
    with capture_logs() as logs:
        task = run.start(
            """
            os.write(2, b"y" * (3 * 1024 * 1024) + b"\\n")
            fill(2)
            os.write(2, b"the end\\n")
            """
        )
        assert await ended(task, "the run ends") == 0

    assert run.lines[-1] == ("stderr", "the end")
    assert any(
        entry["event"] == "Line over the limit, not read whole" for entry in logs
    )


@pytest.mark.unit
async def test_a_line_handler_that_raises_costs_its_lines_only(run):
    """The pipe is read on, or the child would block on it; the process is
    untracked as after any run."""

    def on_line(stream, line):
        if line.startswith("x"):
            raise KeyError("no such field")
        run.on_line(stream, line)

    with capture_logs() as logs:
        task = run.start("fill(2); os.write(2, b'the end\\n')", on_line=on_line)
        assert await ended(task, "the run ends") == 0

    assert run.lines == [("stderr", "the end")]
    assert run.running == {}
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert "no such field" in warning["error"]


@pytest.mark.unit
async def test_the_child_runs_in_the_working_directory_it_is_given(run, tmp_path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    task = run.start("print(os.getcwd(), flush=True)", cwd=str(workdir))

    assert await ended(task, "the run ends") == 0
    assert run.lines == [("stdout", os.path.realpath(workdir))]


@pytest.mark.unit
async def test_merged_stderr_keeps_the_order_the_child_wrote_in(run):
    """One pipe for both: the lines come in the order they were written, as
    "stdout", and the pipe is read to its end."""
    task = run.start(
        """
        os.write(1, b"one\\n")
        os.write(2, b"two\\n")
        os.write(1, b"three\\n")
        fill(2)
        os.write(1, b"the end\\n")
        """,
        merge_stderr=True,
    )

    assert await ended(task, "the run ends") == 0
    assert run.process.stderr is None
    assert run.process.stdout.at_eof()
    assert run.lines[:3] == [("stdout", "one"), ("stdout", "two"), ("stdout", "three")]
    assert run.lines[-1] == ("stdout", "the end")
    assert len(run.lines) == 3 + 1024 + 1
    assert run.last_turns == 1


# --- cancelling --------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("fd", [1, 2])
async def test_a_cancel_read_by_the_heartbeat_ends_a_child_that_writes(run, fd):
    """The child writes without a pause. What it prints after the cancel is
    read and dropped."""
    task = run.start(f"ready()\nwhile True:\n    fill({fd}, 1)")
    await run.child_is_ready(task)
    run.status = "cancelled"

    assert await ended(task, "the run ends") == -signal.SIGTERM
    assert run.running == {}
    assert run.process.stdout.at_eof() and run.process.stderr.at_eof()


@pytest.mark.unit
@pytest.mark.parametrize("fd", [1, 2])
async def test_a_child_that_fills_a_pipe_on_sigterm_is_not_killed(run, fd):
    """Borg logs and releases its lock on SIGTERM: with the pipe read it gets
    to its own exit code."""
    task = run.start(_LOUD_ON_SIGTERM.format(fd=fd))
    await run.child_is_ready(task)
    run.status = "cancelled"

    assert await ended(task, "the run ends") == 143
    assert run.lines == [], "printed after the cancel"


@pytest.mark.unit
@pytest.mark.parametrize("merge_stderr", [False, True])
async def test_lines_after_a_cancel_go_to_their_own_handler(run, merge_stderr):
    """A child that still prints when the cancel reaches it, as a Borg that
    had finished: those lines are not parsed as before, and not lost."""
    after = []
    task = run.start(
        """
        os.write(1, b"before\\n")
        def stop(*_):
            fill(1, 2)
            os.write(2, b"done\\n")
            sys.exit(0)
        signal.signal(signal.SIGTERM, stop)
        ready()
        wait()
        """,
        merge_stderr=merge_stderr,
        on_line_after_cancel=lambda stream, line: after.append((stream, line)),
    )
    await run.child_is_ready(task)
    await until(lambda: run.lines, "the first line is read")
    run.status = "cancelled"

    assert await ended(task, "the run ends") == 0
    assert run.lines == [("stdout", "before")]
    stream_of_done = "stdout" if merge_stderr else "stderr"
    assert sorted(after) == sorted(
        [("stdout", "x" * 1023)] * 2 + [(stream_of_done, "done")]
    )


@pytest.mark.unit
async def test_a_child_on_one_pipe_that_fills_it_on_sigterm_ends(run):
    task = run.start(_LOUD_ON_SIGTERM.format(fd=2), merge_stderr=True)
    await run.child_is_ready(task)
    run.status = "cancelled"

    assert await ended(task, "the run ends") == 143
    assert run.lines == [], "printed after the cancel"
    assert run.process.stdout.at_eof()


@pytest.mark.unit
async def test_a_task_cancelled_again_while_it_stops_still_kills_the_child(
    run, monkeypatch
):
    """The second cancel comes while the stop waits out SIGTERM's grace: the
    task ends at once, and the child that ignores SIGTERM is killed all the
    same, as a shutdown that gives up waiting must not leave Borg running."""
    # Long enough that the second cancel surely comes before the SIGKILL.
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 2.0)
    task = run.start(_IGNORES_SIGTERM, heartbeat_interval=3600)
    await run.child_is_ready(task)
    with capture_logs() as logs:
        task.cancel()
        await until(
            lambda: any(entry["event"] == "Ending process" for entry in logs),
            "the stop has begun",
        )
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the run ends")
    assert run.process.returncode is None, "the second cancel came too late"
    await until(lambda: run.process.returncode is not None, "the child is killed")
    assert run.process.returncode == -signal.SIGKILL
    assert run.running == {}


@pytest.mark.unit
async def test_a_cancelled_task_on_one_pipe_leaves_no_child(run, short_grace):
    task = run.start(_IGNORES_SIGTERM, heartbeat_interval=3600, merge_stderr=True)
    await run.child_is_ready(task)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the run ends")
    assert run.process.returncode == -signal.SIGKILL
    assert run.running == {}


@pytest.mark.unit
async def test_a_child_that_ignores_sigterm_is_killed(run, short_grace):
    task = run.start(_IGNORES_SIGTERM)
    await run.child_is_ready(task)
    run.status = "cancelled"

    assert await ended(task, "the run ends") == -signal.SIGKILL


@pytest.mark.unit
async def test_a_second_cancel_while_the_first_ends_the_child(run, tmp_path):
    """Both find the child, which is held until the second has signalled it
    too. The run ends once, with the child's own exit code."""
    stopping, go_on = tmp_path / "stopping", tmp_path / "go-on"
    task = run.start(
        f"""
        def stop(*_):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            open({str(stopping)!r}, "w").close()
            while not os.path.exists({str(go_on)!r}):
                time.sleep(0.01)
            fill(2)
            sys.exit(143)
        signal.signal(signal.SIGTERM, stop)
        ready()
        wait()
        """
    )
    await run.child_is_ready(task)
    cancels = [
        asyncio.ensure_future(terminate_tracked_process(run.running, JOB, "test"))
    ]
    await until(stopping.exists, "the first cancel has reached the child")
    cancels.append(
        asyncio.ensure_future(terminate_tracked_process(run.running, JOB, "test"))
    )
    await asyncio.sleep(0.05)
    go_on.touch()

    assert await asyncio.gather(*cancels) == [True, True]
    assert await ended(task, "the run ends") == 143


@pytest.mark.unit
async def test_a_cancelled_task_leaves_no_child(run, short_grace):
    """Its readers are gone, the child writes on and ignores SIGTERM."""
    task = run.start(_IGNORES_SIGTERM, heartbeat_interval=3600)
    await run.child_is_ready(task)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the run ends")
    assert run.process.returncode == -signal.SIGKILL
    assert run.running == {}


# --- a cancel during the start -----------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("fd", [1, 2])
async def test_a_cancel_before_the_start_ends_the_child_at_once(
    run, handles_sigterm_at_once, fd
):
    """No heartbeat comes to the rescue here. The child fills a pipe on its
    way out, so it has to be ended beside the readers, not before them."""
    run.runs.cancel_requested.add(JOB)
    task = run.start(
        _LOUD_ON_SIGTERM.format(fd=fd),
        heartbeat_interval=3600,
    )

    assert await ended(task, "the run ends") == 143


@pytest.mark.unit
async def test_the_process_is_tracked_before_on_started(run):
    task = run.start("pass")

    assert await ended(task, "the run ends") == 0
    assert run.tracked_at_start is run.process
    assert run.running == {}


@pytest.mark.unit
@pytest.mark.parametrize("cancel_requested", [False, True])
async def test_a_failing_on_started_ends_the_child(
    run, handles_sigterm_at_once, cancel_requested
):
    """Also one that fills its pipes on the way out, and one a cancel is
    already ending."""

    async def on_started(process):
        run.process = process
        raise RuntimeError("the row is gone")

    if cancel_requested:
        run.runs.cancel_requested.add(JOB)
    task = run.start(
        """
        def stop(*_):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            fill(1)
            fill(2)
            sys.exit(143)
        signal.signal(signal.SIGTERM, stop)
        ready()
        wait()
        """,
        on_started=on_started,
    )

    with pytest.raises(RuntimeError, match="the row is gone"):
        await ended(task, "the run ends")
    assert run.process.returncode == 143
    assert run.running == {}


@pytest.mark.unit
async def test_a_task_cancelled_in_on_started_leaves_no_child(run):
    async def on_started(process):
        run.process = process
        await asyncio.Event().wait()

    task = run.start("ready()\nwait()", on_started=on_started)
    await run.child_is_ready(task)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the run ends")
    assert run.process.returncode == -signal.SIGTERM
    assert run.running == {}


# --- the end -----------------------------------------------------------------


@pytest.mark.unit
async def test_the_wait_for_an_exit_that_is_not_reported_is_bounded(
    run, short_grace, monkeypatch
):
    """Both pipes are closed and SIGKILL has not ended the child in time: the
    job goes on without an exit code."""
    monkeypatch.setattr(module, "EXIT_WAIT_SECONDS", 0.05)

    class Stuck:
        pid = 1
        returncode = None

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self):
            await asyncio.Event().wait()

        def terminate(self):
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        def kill(self):
            pass

    async def start(*args, **kwargs):
        return Stuck()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", start)
    run.status = "cancelled"
    task = run.start("")
    try:
        assert await ended(task, "the run ends") is None
    finally:
        run.process = None


@pytest.mark.unit
@pytest.mark.parametrize(
    "returncode, status",
    [
        (0, "completed"),
        (1, "completed_with_warnings"),
        (2, "failed"),
        (3, "failed"),
        (99, "failed"),
        (100, "completed_with_warnings"),
        (127, "completed_with_warnings"),
        (128, "failed"),
        (143, "failed"),
        (-15, "failed"),
        (None, "failed"),
    ],
)
def test_classify_exit(returncode, status):
    """Legacy codes (1 warns, 2 fails) and modern ones (100 to 127 warn)."""
    assert classify_exit(returncode) == status
    assert classify_exit(returncode, cancelled=True) == "cancelled"


@pytest.mark.unit
def test_log_window_keeps_the_last_lines():
    window = LogWindow(tail=3)
    for i in range(5):
        window.append(f"line {i}")

    assert window.lines() == ["line 2", "line 3", "line 4"]
    assert len(window) == 3


@pytest.mark.unit
def test_log_window_marks_what_fell_out_between_head_and_tail():
    window = LogWindow(head=2, tail=2)
    for i in range(4):
        window.append(f"line {i}")
    assert window.lines() == ["line 0", "line 1", "line 2", "line 3"]

    for i in range(4, 7):
        window.append(f"line {i}")
    assert window.lines() == [
        "line 0",
        "line 1",
        "... 3 lines omitted ...",
        "line 5",
        "line 6",
    ]
    assert len(window) == 4


# --- ending a process nobody reads any more -----------------------------------


async def _a_child_that_writes_on_through_sigterm():
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while True: sys.stderr.write('x' * 65535 + '\\n')",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _read_lines(pipe, seen: list) -> None:
    async for line in pipe:
        seen.append(len(line))


@pytest.mark.unit
async def test_a_process_nobody_reads_any_more_is_ended_though_it_writes_on(
    monkeypatch,
):
    """A job's task is cancelled: the coroutine that read Borg's output is
    cancelled, then the process is stopped. Borg ignores SIGTERM here and
    goes on writing, so the pipe fills with nobody to empty it, and asyncio
    reports the exit after SIGKILL only once the pipe is closed. The stop
    drains the pipes while it waits."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.5)
    process = await _a_child_that_writes_on_through_sigterm()
    seen = []
    reader = asyncio.ensure_future(_read_lines(process.stderr, seen))
    try:
        await until(lambda: seen, "the child writes")
        # as `JobSessionTurns.follow` does: the reader is cancelled, and the
        # stop is awaited before the reader has ended
        reader.cancel()
        await asyncio.wait_for(end_unread_process(process, 7, "delete_archive"), 10)

        assert process.returncode == -signal.SIGKILL
        assert reader.cancelled()
        assert process.stderr.at_eof()
    finally:
        reader.cancel()
        if process.returncode is None:
            process.kill()


@pytest.mark.unit
async def test_a_pipe_another_coroutine_still_reads_does_not_fail_the_stop(
    monkeypatch,
):
    """A reader that was not cancelled goes on emptying its pipe; the stop
    still ends the process.

    Only the stop is checked. Two coroutines reading one `StreamReader` take
    turns at its single waiter: the reader may find the stop's drain waiting
    and raise `RuntimeError`, or the drain, woken last, may clear the waiter
    the reader has just set, so the reader never sees the end of the pipe.
    Which happens depends on scheduling, so the reader is not awaited."""
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.5)
    process = await _a_child_that_writes_on_through_sigterm()
    seen = []
    reader = asyncio.ensure_future(_read_lines(process.stderr, seen))
    try:
        await until(lambda: seen, "the child writes")
        await asyncio.wait_for(end_unread_process(process, 7, "delete_archive"), 10)

        assert process.returncode == -signal.SIGKILL
    finally:
        reader.cancel()
        if process.returncode is None:
            process.kill()
