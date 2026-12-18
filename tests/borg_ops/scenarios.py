"""Steps the test files share. Major-independent: they use only the driver
interface and the shared API client."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

from tests.borg_ops.client import Api, ApiError
from tests.borg_ops.control import BorgControl, alive
from tests.borg_ops.drivers import Archive, BorgDriver, Repo

T = TypeVar("T")

# How long a held Borg command waits. Far longer than any cancel needs, so a
# cancel that does not stop Borg shows as a job that is still running.
HOLD_SECONDS = 600
CANCEL_TIMEOUT = 60


@dataclass(frozen=True)
class Operation:
    name: str
    kind: str  # the operation kind the job lists and their cancel route use
    borg_command: str  # the Borg subcommand the server runs for it
    archives_before: int  # archives the repository needs first
    start: Callable[[BorgDriver, Repo], int]
    archives_after: Callable[[int], int]  # archive count after a success


# `start` goes through the driver instance, so each major runs its own route.
OPERATIONS = {
    op.name: op
    for op in (
        Operation(
            name="backup",
            kind="backup",
            borg_command="create",
            archives_before=0,
            start=lambda driver, repo: driver.start_backup(repo),
            archives_after=lambda before: before + 1,
        ),
        Operation(
            name="check",
            kind="check",
            borg_command="check",
            archives_before=1,
            start=lambda driver, repo: driver.start_check(repo),
            archives_after=lambda before: before,
        ),
        Operation(
            name="compact",
            kind="compact",
            borg_command="compact",
            archives_before=1,
            start=lambda driver, repo: driver.start_compact(repo),
            archives_after=lambda before: before,
        ),
        Operation(
            name="prune",
            kind="prune",
            borg_command="prune",
            archives_before=2,
            start=lambda driver, repo: driver.start_prune(repo),
            archives_after=lambda before: 1,
        ),
        Operation(
            name="delete",
            kind="delete_archive",
            borg_command="delete",
            archives_before=1,
            start=lambda driver, repo: driver.start_delete(
                repo, driver.list_archives(repo)[0]
            ),
            archives_after=lambda before: before - 1,
        ),
    )
}


def wait_until(condition, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"{what} within {timeout:.0f} s"
        time.sleep(0.05)


def when_free(request: Callable[[], T], timeout: float = 60) -> T:
    """Make a request that needs the repository to itself. After a backup the
    server refreshes the archive index and its retention comparison for a few
    seconds and refuses new work on the repository with 409 meanwhile; that
    is waited out."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return request()
        except ApiError as error:
            if error.status_code != 409 or time.monotonic() > deadline:
                raise
            time.sleep(1)


def start(driver: BorgDriver, op: Operation, repo: Repo) -> int:
    return when_free(lambda: op.start(driver, repo))


def run(driver: BorgDriver, api: Api, op: Operation, repo: Repo) -> dict:
    return api.wait_for_end(start(driver, op, repo))


def make_archives(driver: BorgDriver, api: Api, repo: Repo, count: int) -> str | None:
    """Back up `count` times; return the ref of the newest archive."""
    backup = OPERATIONS["backup"]
    newest = None
    for index in range(count):
        if index:
            time.sleep(1.1)  # Borg 1 archive names carry the second
        known = {archive.ref for archive in driver.list_archives(repo)}
        finished = run(driver, api, backup, repo)
        assert finished["status"] == "completed", finished
        added = [a.ref for a in driver.list_archives(repo) if a.ref not in known]
        assert len(added) == 1, f"one backup added {len(added)} archives"
        newest = added[0]
    assert len(driver.list_archives(repo)) == count
    return newest


def assert_backups_marked(
    driver: BorgDriver, api: Api, repo: Repo, removed: list[Archive]
) -> None:
    """The backup jobs of the archives in `removed` say that their archive is
    gone, and no other backup job of the repository does."""
    marked = [
        job["archive_name"]
        for job in api.backup_jobs()
        if job["repository"] == repo.path and job["archive_pruned_at"]
    ]
    expected = [archive.name for archive in removed]
    if not driver.marks_backups_of_removed_archives:
        expected = []
    assert sorted(marked) == sorted(expected)


def cancel(api: Api, op: Operation, job_id: int) -> int:
    return api.cancel(op.kind, job_id).status_code


def overlapping_cancels(api: Api, op: Operation, job_id: int) -> list[int]:
    """Two cancel requests for one job, sent together from two threads. How
    far the server's handling of them overlaps is the server's own matter
    (most cancels answer at once); the test's part is not to wait for the
    first answer before the second request."""
    answers: list[int] = []
    errors: list[BaseException] = []

    def press() -> None:
        try:
            answers.append(cancel(api, op, job_id))
        except BaseException as error:  # reported by the caller's thread
            errors.append(error)

    first = threading.Thread(target=press, daemon=True)
    first.start()
    press()
    first.join(timeout=CANCEL_TIMEOUT)
    assert not first.is_alive(), "the first cancel got no answer"
    if errors:
        raise errors[0]
    return answers


def stale_lock_holders(driver: BorgDriver, repo: Repo) -> list[int]:
    """Lock entries whose process no longer runs. The server reads the
    repository on its own after a job (archive list, info), so a lock of a
    live process is no fault; an entry is stale only if it is still there,
    with its process gone, a second later."""
    dead = {pid for pid in driver.lock_holders(repo) if not alive(pid)}
    if not dead:
        return []
    time.sleep(1)
    return sorted(p for p in driver.lock_holders(repo) if p in dead and not alive(p))


def assert_processes_gone(control: BorgControl, *extra_pids: int) -> None:
    """A job that has ended has no process of its own left."""
    left = [pid for pid in (*control.pids(), *extra_pids) if alive(pid)]
    assert not left, f"processes still running after the job ended: {left}"


def assert_left_clean(
    driver: BorgDriver,
    api: Api,
    repo: Repo,
    control: BorgControl,
    operation: Operation,
    job_id: int,
    archives_before: int,
) -> None:
    """What else a cancelled job must have left: no stale lock, no listing
    that still shows it as running, the archives as they were, and a
    repository the next operation can use."""
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    # The repository's running jobs cover check, compact and prune; a backup
    # is in the backup job list. A delete is in neither: its own status,
    # which the case has read already, is all there is.
    running = api.running_jobs(repo.id)
    running_ids = [
        job["id"] for job in running.values() if isinstance(job, dict) and "id" in job
    ]
    assert job_id not in running_ids, running
    if operation.kind == "backup":
        listed = [job for job in api.backup_jobs() if job["id"] == job_id]
        assert [job["status"] for job in listed] == ["cancelled"], listed
    assert len(driver.list_archives(repo)) == archives_before
    assert_backups_marked(driver, api, repo, removed=[])
    control.release()
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up
