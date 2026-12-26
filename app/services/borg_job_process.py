"""Run the Borg process of a job: start it, read it, stop it, wait for it.

The services that run Borg for a job keep what is theirs (the command, what a
line means, the verdict) and share this: one reader per pipe, every pipe read
to its end, the heartbeat that hears of a cancel request, the stop of a
cancelled task, a bounded wait for the exit.

The caller gets the exit code and decides what it means for the job:
`classify_exit` is the usual reading of it.
"""

import asyncio
from collections import deque
from typing import Awaitable, Callable, Optional

import structlog

from app.core.borg_errors import is_borg_warning_exit_code
from app.database.database import JobSessionTurns
from app.services.process_cancel import (
    end_child,
    terminate_process,
    terminate_tracked_process,
)

logger = structlog.get_logger()

# Longest line a reader takes. Of a longer one `on_line` gets the end at most,
# and the reading goes on.
LINE_LIMIT = 64 * 1024

# How long a cancelled run still waits for a process that SIGKILL has not
# ended. Without a cancel the run lasts as long as the process.
EXIT_WAIT_SECONDS = 5.0


class BorgJobRuns:
    """The runs of one service: the Borg processes by job id, and which jobs
    were asked to cancel.

    A run begins before it has a process, and a cancel may come that early:
    the mark it leaves ends the process as soon as there is one. Only a job
    with a run under way is marked, and the mark goes with the run, so none
    reaches a later run of the same job."""

    def __init__(self) -> None:
        self.running_processes: dict = {}
        self.active_runs: set = set()
        self.cancel_requested: set = set()

    def begin(self, job_id: int) -> None:
        self.active_runs.add(job_id)

    def end(self, job_id: int) -> None:
        self.active_runs.discard(job_id)
        self.cancel_requested.discard(job_id)

    def request_cancel(self, job_id: int) -> None:
        if job_id in self.active_runs:
            self.cancel_requested.add(job_id)

    async def cancel(self, job_id: int, label: str) -> bool:
        """End the job's process. False while there is none: the run ends it
        once it has started."""
        self.request_cancel(job_id)
        return await terminate_tracked_process(self.running_processes, job_id, label)


async def run_borg_job_process(
    cmd: list[str],
    *,
    env: dict,
    job_id: int,
    label: str,
    runs: BorgJobRuns,
    turns: JobSessionTurns,
    read_status: Callable[[], str],
    heartbeat_interval: float,
    on_line: Callable[[str, str], None],
    on_started: Optional[
        Callable[[asyncio.subprocess.Process], Awaitable[None]]
    ] = None,
    last: Optional[Callable[[], Awaitable[None]]] = None,
    cwd: Optional[str] = None,
    merge_stderr: bool = False,
    on_line_after_cancel: Optional[Callable[[str, str], None]] = None,
) -> Optional[int]:
    """Run `cmd` for the job and return its exit code, None for a cancelled
    one that even SIGKILL has not ended in time.

    `runs` holds the process for an outside canceller, from the moment it
    exists until this ends. A job already marked there has its process ended as
    soon as it is tracked.

    `on_started(process)` is awaited before the job's first turn, so it may
    use the job's session; the process is ended if it raises.

    `on_line(stream, line)` gets each line of "stdout" and "stderr", decoded
    and stripped, on the event loop. One that raises is logged and costs that
    line only: a pipe nobody reads would hold Borg.

    Every `heartbeat_interval` seconds `read_status()` is called in a turn;
    "cancelled" ends the process, and the lines it still prints go to
    `on_line_after_cancel`, or are dropped without one. `last()` is the job's
    last turn (`JobSessionTurns.follow`). `label` is what the logs call the
    process.

    `cwd` is the process's working directory. With `merge_stderr` its stderr
    goes into stdout, one pipe whose lines keep the order the process wrote
    them in, all as "stdout"."""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,
        cwd=cwd,
        limit=LINE_LIMIT,
    )
    runs.running_processes[job_id] = process
    # Beside the readers, not before them: the exit is reported only once both
    # pipes have been read to their end.
    early_stop = None
    if job_id in runs.cancel_requested:
        early_stop = asyncio.ensure_future(terminate_process(process, job_id, label))

    cancelled = False

    async def watch_for_cancel() -> None:
        nonlocal cancelled
        async for _ in heartbeats_while_running(process, heartbeat_interval):
            if await turns.heartbeat(read_status) == "cancelled":
                logger.info("Job cancelled, ending Borg", job_id=job_id, kind=label)
                cancelled = True
                await terminate_process(process, job_id, label)
                return

    async def read_to_end(stream: str, pipe: asyncio.StreamReader) -> None:
        handler_failed = False
        lines = aiter(pipe)
        while True:
            try:
                raw = await anext(lines)
            except StopAsyncIteration:
                return
            except ValueError:
                logger.warning(
                    "Line over the limit, not read whole",
                    job_id=job_id,
                    kind=label,
                    stream=stream,
                )
                continue
            handle = on_line_after_cancel if cancelled else on_line
            if handle is None:
                continue
            try:
                handle(stream, raw.decode("utf-8", errors="replace").strip())
            except Exception as exc:
                if not handler_failed:
                    logger.warning(
                        "Could not handle a line of Borg's output",
                        job_id=job_id,
                        kind=label,
                        stream=stream,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                handler_failed = True

    async def stop() -> None:
        await end_unread_process(process, job_id, label)

    try:
        try:
            if on_started is not None:
                await on_started(process)
        except BaseException:
            # Nobody would follow it, and it holds the repository's lock.
            await stop()
            raise
        readers = [read_to_end("stdout", process.stdout)]
        if not merge_stderr:
            readers.append(read_to_end("stderr", process.stderr))
        await turns.follow(watch_for_cancel(), *readers, stop=stop, last=last)
        await _wait_for_exit(process, job_id, label)
        return process.returncode
    finally:
        runs.running_processes.pop(job_id, None)
        if early_stop is not None:
            await early_stop


async def end_unread_process(process, job_id: int, label: str) -> None:
    """End a process whose output nobody reads any more: the stop a job
    hands to `JobSessionTurns.follow`, which has cancelled the coroutines
    that read the pipes by the time it awaits this. `terminate_process`
    would wait for the exit with the pipes unread, and asyncio reports an
    exit only once both pipes are closed: a Borg that goes on writing while
    it shuts down fills a pipe nobody empties, and that wait never ends.
    Here the pipes are drained while waiting and each wait is bounded
    (`end_child`).

    The stop runs shielded: a further cancellation of the job's task ends the
    wait for it, not the SIGKILL that may still have to follow."""
    stop = asyncio.ensure_future(_end_unread(process, job_id, label))
    _stops.add(stop)
    stop.add_done_callback(_stops.discard)
    await asyncio.shield(stop)


# The stops a cancelled task has stopped waiting for.
_stops: set = set()


async def _end_unread(process, job_id: int, label: str) -> None:
    # The cancelled readers end at the loop's next turn, and a pipe takes
    # one reader at a time.
    await asyncio.sleep(0)
    logger.info("Ending process", job_id=job_id, kind=label, pid=process.pid)
    await end_child(process)


async def heartbeats_while_running(process, interval_seconds: float):
    """Yield once every `interval_seconds` for as long as `process` runs, and
    end when it has ended. A heartbeat that sleeps its interval out keeps
    the job that waits for it from finishing for up to that long after its
    process. One wait on the process for all the intervals: each cancelled
    `process.wait()` would leave a waiter behind until the process ends."""
    ended = asyncio.ensure_future(process.wait())
    try:
        while process.returncode is None:
            done, _ = await asyncio.wait({ended}, timeout=interval_seconds)
            if done:
                return
            yield
    finally:
        ended.cancel()


async def _wait_for_exit(process, job_id: int, label: str) -> None:
    if process.returncode is not None:
        return
    try:
        await asyncio.wait_for(process.wait(), EXIT_WAIT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning(
            "Process has not exited, no longer waiting",
            job_id=job_id,
            kind=label,
            pid=process.pid,
        )


def classify_exit(returncode: Optional[int], *, cancelled: bool = False) -> str:
    """The job status Borg's exit code stands for."""
    if cancelled:
        return "cancelled"
    if returncode == 0:
        return "completed"
    if is_borg_warning_exit_code(returncode):
        return "completed_with_warnings"
    return "failed"


class LogWindow:
    """The lines a job's saved log keeps: the first `head` and the last
    `tail`, or all of them without one. Where it keeps both, a marker says how
    many lines fell out between them."""

    def __init__(self, *, head: int = 0, tail: Optional[int]) -> None:
        self._head_size = head
        self._head: list[str] = []
        self._tail: deque[str] = deque(maxlen=tail)
        self._dropped = 0

    def append(self, line: str) -> None:
        if len(self._head) < self._head_size:
            self._head.append(line)
            return
        if len(self._tail) == self._tail.maxlen:
            self._dropped += 1
        self._tail.append(line)

    def __len__(self) -> int:
        return len(self._head) + len(self._tail)

    def lines(self) -> list[str]:
        marker = []
        if self._head and self._dropped:
            marker = [f"... {self._dropped} lines omitted ..."]
        return [*self._head, *marker, *self._tail]
