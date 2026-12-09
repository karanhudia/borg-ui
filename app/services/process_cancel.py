"""Shared subprocess cancellation for the services that track their own process.

Every service that keeps a `running_processes` map cancelled it the same way:
SIGTERM, wait up to five seconds, SIGKILL. `cancel_watcher` in the maintenance
executor reads a `False` as "nothing tracked yet, poll again", so an untracked
job is a warning and not an error.

`label` is what the logs call the process ("prune", "borg2 prune"), which is
the only thing that differed between the copies.
"""

import asyncio
from typing import Optional, Tuple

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
    try:
        process.kill()
    except ProcessLookupError:
        pass
    if not await _exited_within(process, _GRACE_SECONDS):
        logger.warning(
            "Killed process still holds its pipes open",
            job_id=job_id,
            kind=label,
            pid=process.pid,
        )
    return process.returncode is not None


async def _exited_within(process, seconds: float) -> bool:
    try:
        await asyncio.wait_for(process.wait(), seconds)
        return True
    except asyncio.TimeoutError:
        return False


async def end_unread_process(process, job_id: int, label: str) -> None:
    """End a process whose output nobody reads any more: the stop a job
    hands to `JobSessionTurns.follow`, which has cancelled the coroutines
    that read the pipes by the time it awaits this. `terminate_process`
    would wait for the exit with the pipes unread, and asyncio reports an
    exit only once both pipes are closed: a Borg that goes on writing while
    it shuts down fills a pipe nobody empties, and that wait never ends.
    Here the pipes are drained while waiting and each wait is bounded
    (`_end_child`)."""
    # The cancelled readers end at the loop's next turn, and a pipe takes
    # one reader at a time.
    await asyncio.sleep(0)
    logger.info("Ending process", job_id=job_id, kind=label, pid=process.pid)
    await _end_child(process)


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


async def communicate_or_kill(
    process: asyncio.subprocess.Process,
    *,
    timeout: Optional[float],
    input: Optional[bytes] = None,
) -> Tuple[bytes, bytes]:
    """`communicate` with a deadline that also ends the child.

    `wait_for` only cancels the wait: a timed-out or cancelled Borg would
    otherwise keep running, and keep its repository lock, after the caller
    has given up on it (#1259).
    """
    try:
        return await asyncio.wait_for(process.communicate(input=input), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await asyncio.shield(_end_child(process))
        raise


async def _end_child(process: asyncio.subprocess.Process) -> None:
    """SIGTERM, which Borg answers by releasing its lock, then SIGKILL after
    the grace period.

    The pipes are drained while waiting: asyncio reports the exit only once
    both are closed, and a reader paused on a full buffer stops reading when
    `communicate` is cancelled, so `wait()` alone could never return. A pipe a
    grandchild still holds (Borg's ssh inherits its stderr) can outlive even
    SIGKILL, so that wait is bounded too.
    """
    for send_signal in (process.terminate, process.kill):
        try:
            send_signal()
        except ProcessLookupError:
            # Already gone; raising here would replace the timeout or the
            # cancellation with an OSError.
            pass
        try:
            await asyncio.wait_for(_drain_and_wait(process), _GRACE_SECONDS)
            return
        except asyncio.TimeoutError:
            pass
    logger.warning("Killed process still holds its pipes open", pid=process.pid)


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
