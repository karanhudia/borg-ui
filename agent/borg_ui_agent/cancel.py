"""Cancelling a running job's process, whatever it prints (0.1.7)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any, Optional

# Advertised by an agent whose jobs of the kinds below stop when they are
# cancelled while their process prints nothing.
CANCEL_CAPABILITY = "jobs.cancel"

# The kinds that end their process on cancel and report `canceled`
# themselves; the session leaves their cancel report to them.
SELF_CANCELLING_JOB_KINDS = frozenset(
    {
        "backup.create",
        "repository.check",
        "repository.prune",
        "repository.compact",
        "repository.restore",
        "repository.restore_dry_run",
        # artifact streams that report their own cancel once Borg ended
        "repository.key_export",
        "repository.extract_archive_file",
        "repository.export_archive_tar",
        "repository.diff",
        "repository.delete_archive",
        "repository.delete_archives",
        "repository.list_archive_contents",
        # also run by the streaming path, which reports its own cancel
        "repository.init",
        "repository.rclone_sync",
        "script.run",
    }
)

# The server reaps an in-flight job after fifteen minutes without activity
# (app/services/agent_job_reaper.py), and a silent Borg reports nothing: a
# reaped job can no longer be cancelled while Borg runs on. The job reports
# an empty progress this often instead.
KEEPALIVE_SECONDS = 60

# After `terminate` returned (it waits up to ten seconds for the leader
# itself), how much longer the worker may still be reading output before
# the whole process group is killed: a wrapper's child that ignores
# SIGTERM would keep the pipes, and the worker, open forever.
KILL_GROUP_AFTER_SECONDS = 10

# How often a running command's cancel poller asks `should_cancel`. The
# check may be a heartbeat request (the polling runtime throttles it to one
# every few seconds itself); on the session transport it reads an event.
CANCEL_POLL_SECONDS = 0.5


def cancel_requested(should_cancel: Optional[Callable[[], bool]]) -> bool:
    """Ask `should_cancel`; a check that fails (the polling runtime's
    heartbeat while the server is unreachable) is unknown, not cancelled."""
    if should_cancel is None:
        return False
    try:
        return bool(should_cancel())
    except Exception:  # noqa: BLE001 - unknown is not cancelled
        return False


def start_cancel_poller(
    process: subprocess.Popen,
    should_cancel: Optional[Callable[[], bool]],
    done: threading.Event,
    terminate: Callable[[subprocess.Popen], Any],
) -> threading.Event:
    """Poll `should_cancel` on its own thread until `done` is set or the
    process exits, and `terminate` the process once a cancel is requested.
    Returns the event the poller sets when it did.

    A thread rather than a check per output line: Borg can be silent for a
    long time (a lock wait, a stalled store, a compact), and a cancel must
    still reach it."""
    cancelled = threading.Event()
    if should_cancel is None:
        return cancelled

    def _poll() -> None:
        while not done.wait(CANCEL_POLL_SECONDS):
            if process.poll() is not None:
                return
            if cancel_requested(should_cancel):
                # The check may have waited on the server while the process
                # ended and was reaped; its pid may belong to another process
                # by now, so only a live one is ended.
                if done.is_set() or process.poll() is not None:
                    return
                cancelled.set()
                terminate(process)
                if not done.wait(KILL_GROUP_AFTER_SECONDS):
                    kill_process_group(process)
                return

    threading.Thread(target=_poll, daemon=True).start()
    return cancelled


def start_keepalive(
    process: subprocess.Popen,
    client: Any,
    job_id: int,
    done: threading.Event,
    *,
    seconds: Optional[float] = None,
) -> None:
    """Report an empty progress for `job_id` every `seconds` (default
    `KEEPALIVE_SECONDS`) until `done` is set or the process exits. A thread
    of its own: on the polling transport a send is an HTTP request with
    retries, which must not hold the cancel poller. A send that fails is
    dropped; the next one is due a period later. No fields: every field the
    progress schema offers is a statistic that would be read as one."""
    interval = seconds if seconds is not None else KEEPALIVE_SECONDS

    def _loop() -> None:
        while not done.wait(interval):
            if process.poll() is not None:
                return
            try:
                client.send_progress(job_id, {})
            except Exception:  # noqa: BLE001 - a keepalive is best effort
                pass

    threading.Thread(target=_loop, daemon=True).start()


def kill_group_after_grace(
    process: subprocess.Popen,
    done: threading.Event,
    killed: Optional[threading.Event] = None,
) -> None:
    """For a process the caller has just terminated: SIGKILL what is left
    of its group when `done` is not set `KILL_GROUP_AFTER_SECONDS` later. A
    child that ignored SIGTERM may keep the pipes, and the worker reading
    them, open for as long as it lives.

    The kill follows the caller's decision to end the job, not the signal:
    a process that exits in the instant before the SIGTERM leaves its
    children without one, and they are killed all the same. The caller has
    taken the job's verdict from the process by then (cancelled, timed out,
    refused), so nothing they would still write counts. The cancel poller
    does the same.

    The group is watched from the start and given up once it is empty: its
    id is free for a new process from then on, so a group found under it
    later is not this one. A process that left nothing behind, and whose
    worker is merely slow to finish, gets no signal at all.

    `killed` is set when the kill is sent, and before it, so a worker
    that the kill releases finds it set."""
    deadline = time.monotonic() + KILL_GROUP_AFTER_SECONDS
    while not done.is_set() and _process_group_alive(process):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            kill_process_group(process, killed)
            return
        if done.wait(min(CANCEL_POLL_SECONDS, remaining)):
            return


def start_leftover_watch(
    process: subprocess.Popen,
    done: threading.Event,
    ended: Optional[threading.Event] = None,
) -> threading.Event:
    """For a worker that reads the process's pipes to their end: a process
    it left behind in its group may hold one of them open long after the
    process itself exited, and with it the worker and the job's report.

    Watch on a thread until `done` is set. Once the process has exited and
    the worker is still not done, give what is left of the group
    `KILL_GROUP_AFTER_SECONDS` to let go (`kill_group_after_grace`, which
    leaves an empty group alone). Returns the event set when the group was
    killed. After an end the agent caused this runs beside the
    terminator's own kill, to the same effect.

    The process's verdict is not touched: everything it wrote was in its
    pipes when it exited, and the worker reads on through the grace. What
    the leftover process would have written later is not the process's
    output; a caller whose output must be the process's alone counts it
    (`pipes.CountedPipe`).

    A process whose worker is done within a poll period of its exit, the
    usual case, is not looked at again, and its group is never probed.
    Otherwise the group is first probed up to a poll period after the
    exit and then once a period, as in `kill_group_after_grace`: a group
    id that became free and was taken again within one period is not told
    from the old one, which no signal sent to a group id can.

    Only a process in the group is reached: one that left it (its own
    session) and holds a pipe keeps the worker as before.

    `ended` is set when the watch stops: while it is not, the group was
    seen alive within a poll period, or the process has not exited."""
    killed = threading.Event()

    def _watch() -> None:
        try:
            while not done.wait(CANCEL_POLL_SECONDS):
                if process.poll() is not None:
                    break
            else:
                return
            kill_group_after_grace(process, done, killed)
        finally:
            if ended is not None:
                ended.set()

    threading.Thread(target=_watch, daemon=True).start()
    return killed


def leftover_killed_line(job_kind: str) -> str:
    """The log line of a job whose worker `start_leftover_watch` released."""
    return (
        f"{job_kind}: a process the command left running was ended "
        f"{KILL_GROUP_AFTER_SECONDS:g}s after the command exited"
    )


def log_leftover_killed(client: Any, job_id: int, sequence: int, job_kind: str) -> None:
    """Send `leftover_killed_line` as a job log line. Best effort: the line
    comes before the job's verdict, which a failed send must not cost."""
    try:
        client.send_log(
            job_id,
            sequence=sequence,
            stream="stderr",
            message=leftover_killed_line(job_kind),
        )
    except Exception:  # noqa: BLE001 - a diagnostic, never the verdict
        pass


def _process_group_alive(process: subprocess.Popen) -> bool:
    if os.name != "posix":
        return False
    try:
        os.killpg(process.pid, 0)
    except OSError:
        return False
    return True


def _process_group_has_live_members(process: subprocess.Popen) -> bool:
    """After SIGKILL, distinguish live group members from Linux zombies."""
    if not _process_group_alive(process):
        return False
    # Linux keeps a killed child as a zombie until its parent reaps it.
    # killpg(0) still sees that group, but the child cannot touch the
    # restored files any more. Inspect /proc so a zombie does not hold a
    # restore hook's cancellation report forever.
    if os.path.isdir("/proc"):
        uncertain = False
        try:
            entries = os.scandir("/proc")
        except OSError:
            return True
        with entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry.name}/stat", "rb") as stat:
                        fields = stat.read().rsplit(b") ", 1)[1].split()
                except FileNotFoundError:
                    continue
                except (OSError, IndexError):
                    uncertain = True
                    continue
                if len(fields) < 3:
                    uncertain = True
                    continue
                if fields[2] == str(process.pid).encode() and fields[0] not in (
                    b"Z",
                    b"X",
                    b"x",
                ):
                    return True
        return uncertain
    return True


def wait_for_process_group_stop(
    process: subprocess.Popen, *, timeout_seconds: float = KILL_GROUP_AFTER_SECONDS
) -> bool:
    """Wait a bounded time for every live member of this job's group to stop."""
    deadline = time.monotonic() + timeout_seconds
    clear_scans = 0
    while True:
        if not _process_group_alive(process):
            return True
        if _process_group_has_live_members(process):
            clear_scans = 0
        else:
            # A descendant can fork after scandir buffered its parent. A
            # second scan catches a new member before a cancel is reported.
            clear_scans += 1
            if clear_scans >= 2:
                return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(CANCEL_POLL_SECONDS, remaining))


def kill_process_group(
    process: subprocess.Popen, sent: Optional[threading.Event] = None
) -> None:
    """SIGKILL what is left of the process's group. The callers start their
    command in a session of its own, so the group id is the leader's pid.
    While a member lives the kernel does not hand that pid out again, so the
    group is signalled only if it still exists; an empty group has nothing
    left to kill, and its pid may already belong to a new process. (The two
    calls leave a window of one system call.)

    `sent` is set if the group was signalled: before the signal, so that
    whoever it releases finds the event set, and taken back if the signal
    found no group."""
    if os.name != "posix":
        try:
            process.kill()
        except OSError:
            pass
        return
    try:
        os.killpg(process.pid, 0)
    except OSError:
        return  # no member left
    if sent is not None:
        sent.set()
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        if sent is not None:
            sent.clear()
