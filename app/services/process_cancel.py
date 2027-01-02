"""Shared subprocess cancellation for the services that track their own process.

Every service that keeps a `running_processes` map cancelled it the same way:
SIGTERM, wait up to five seconds, SIGKILL. `cancel_watcher` in the maintenance
executor reads a `False` as "nothing tracked yet, poll again", so an untracked
job is a warning and not an error.

`label` is what the logs call the process ("prune", "borg2 prune"), which is
the only thing that differed between the copies.
"""

import asyncio
import os
import signal
from typing import Optional, Tuple

import psutil
import structlog

logger = structlog.get_logger()

_GRACE_SECONDS = 5.0


async def terminate_tracked_process(
    running_processes: dict, job_id: int, label: str
) -> bool:
    """Terminate the tracked process for `job_id`, if there is one."""
    process = running_processes.get(job_id)
    if process is None:
        logger.warning("No running process found for job", job_id=job_id, kind=label)
        return False
    return await terminate_process(process, job_id, label)


async def terminate_process(process, job_id: int, label: str) -> bool:
    """Terminate a process a caller already holds.

    The services call this from inside their own run, where the process is a
    local; `terminate_tracked_process` is the same thing reached through the
    `running_processes` map, which is what an outside canceller has.

    The escalation runs shielded: a second cancellation of the caller while it
    waits out the grace period must not skip the SIGKILL. Each wait is bounded
    because asyncio reports the exit only once both pipes are closed, and a
    pipe nobody reads any more stays open after the process is gone. The
    pipes are not drained here: the caller's own reader may still be reading
    them, and a pipe takes one reader at a time.
    """
    try:
        process.terminate()
        logger.info(
            "Sent SIGTERM to process", job_id=job_id, kind=label, pid=process.pid
        )
        stop = asyncio.ensure_future(_kill_after_grace(process, job_id, label))
        _stops.add(stop)
        stop.add_done_callback(_stops.discard)
        return await asyncio.shield(stop)
    except Exception as e:
        logger.error(
            "Failed to cancel process", job_id=job_id, kind=label, error=str(e)
        )
        return False


# The shielded escalations a cancelled caller has stopped waiting for.
_stops: set = set()


async def _kill_after_grace(process, job_id: int, label: str) -> bool:
    """True once the process has exited; an exited process whose pipes are
    still open has its return code."""
    if await _exited_within(process, _GRACE_SECONDS):
        return True
    logger.warning(
        "Process did not terminate, sending SIGKILL",
        job_id=job_id,
        kind=label,
        pid=process.pid,
    )
    _kill(process)
    if not await _exited_within(process, _GRACE_SECONDS):
        logger.warning(
            "Killed process still holds its pipes open",
            job_id=job_id,
            kind=label,
            pid=process.pid,
        )
    return process.returncode is not None


def _kill(process) -> None:
    """SIGKILL, for a process that leads a session of its own together with
    what it started.

    Borg starts the ssh of an `ssh://` repository. Killed alone it leaves
    that ssh behind, and with it the remote `borg serve` and its lock. So the
    commands that may open such a repository are started with
    `start_new_session`, and the kill goes to their process group. SIGTERM
    does not: Borg needs its ssh to release the lock.
    """
    try:
        if _leads_live_group(process):
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError):
        # Nothing left to kill; macOS answers EPERM for a group of zombies.
        pass


def _leads_live_group(process) -> bool:
    """Whether this process is a child of the server that leads a session, and
    so a process group, of its own, and that group still has members.

    A process started without a session of its own is in the server's group,
    which must not be signalled. Asked of the system at the time of the kill,
    so it holds however the process was started.
    """
    pid = process.pid
    try:
        if process.returncode is None:
            return os.getsid(pid) == pid and psutil.Process(pid).ppid() == os.getpid()
        # It has exited. Its id is not given to a new process while its
        # group has members: a process with that id is another one.
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            os.killpg(pid, 0)
            return True
    except (OSError, psutil.Error):
        return False


async def _exited_within(process, seconds: float) -> bool:
    try:
        await asyncio.wait_for(process.wait(), seconds)
        return True
    except asyncio.TimeoutError:
        return False


async def communicate_or_kill(
    process: asyncio.subprocess.Process,
    *,
    timeout: Optional[float],
    input: Optional[bytes] = None,
    whole_group: bool = False,
) -> Tuple[bytes, bytes]:
    """`communicate` with a deadline that also ends the child.

    `wait_for` only cancels the wait: a timed-out or cancelled Borg would
    otherwise keep running, and keep its repository lock, after the caller
    has given up on it (#1259). `whole_group` as in `end_child`.
    """
    try:
        return await asyncio.wait_for(process.communicate(input=input), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await asyncio.shield(end_child(process, whole_group=whole_group))
        raise


async def end_child(
    process: asyncio.subprocess.Process, *, whole_group: bool = False
) -> None:
    """SIGTERM, which Borg answers by releasing its lock, then SIGKILL after
    the grace period.

    The pipes are drained while waiting: asyncio reports the exit only once
    both are closed, and a reader paused on a full buffer stops reading when
    `communicate` is cancelled, so `wait()` alone could never return. A pipe a
    grandchild outside the killed group still holds can outlive even SIGKILL,
    so that wait is bounded too.

    `whole_group` is for a script, started with `start_new_session`: the
    SIGTERM goes to the commands it is running too, and the wait is for all
    of them, since a shell ends at once and leaves its command behind. A
    script that has already ended by itself keeps what it left running.
    """
    if whole_group and process.returncode is not None:
        return
    terminate = (
        (lambda: _terminate_group(process)) if whole_group else process.terminate
    )
    for send_signal in (terminate, lambda: _kill(process)):
        try:
            send_signal()
        except ProcessLookupError:
            # Already gone; raising here would replace the timeout or the
            # cancellation with an OSError.
            pass
        try:
            await asyncio.wait_for(_ended(process, whole_group), _GRACE_SECONDS)
            return
        except asyncio.TimeoutError:
            pass
    logger.warning("Killed process still holds its pipes open", pid=process.pid)


def _terminate_group(process) -> None:
    try:
        if _leads_live_group(process):
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except (ProcessLookupError, PermissionError):
        # as in `_kill`
        pass


async def _ended(process: asyncio.subprocess.Process, whole_group: bool) -> None:
    await _drain_and_wait(process)
    while whole_group and _leads_live_group(process):
        await asyncio.sleep(0.05)


async def _drain_and_wait(process: asyncio.subprocess.Process) -> None:
    async def discard(pipe: asyncio.StreamReader) -> None:
        try:
            while await pipe.read(65536):
                pass
        except RuntimeError:
            # Another coroutine still reads this pipe (a pipe takes one
            # reader at a time): it is being emptied, which is all that
            # the wait for the exit needs.
            pass

    pipes = [discard(p) for p in (process.stdout, process.stderr) if p is not None]
    await asyncio.gather(*pipes, process.wait())
