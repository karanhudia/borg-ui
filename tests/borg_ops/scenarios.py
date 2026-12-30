"""Steps the test files share. Major-independent: they use only the driver
interface and the shared API client."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TypeVar

from tests.borg_ops.client import Api, ApiError
from tests.borg_ops.control import BorgControl, alive
from tests.borg_ops.drivers import Archive, BorgDriver, Repo

T = TypeVar("T")

# How long a held Borg command waits. Far longer than any cancel needs, so a
# cancel that does not stop Borg shows as a job that is still running.
HOLD_SECONDS = 600
CANCEL_TIMEOUT = 60
# How long the `borg serve` of an SSH repository may take to notice that its
# client has gone, once it is not busy with a call.
REMOTE_END_TIMEOUT = 30


@dataclass(frozen=True)
class Operation:
    name: str
    kind: str  # the operation kind the job lists and their cancel route use
    borg_command: str  # the Borg subcommand the server runs for it
    archives_before: int  # archives the repository needs first
    start: Callable[[BorgDriver, Repo], int]
    archives_after: Callable[[int], int]  # archive count after a success
    # Courses of the operation table this operation does not run, each with
    # the reason beside the operation.
    left_out: frozenset[str] = field(default_factory=frozenset)


def restore_destination(repo: Repo) -> Path:
    """Where a case restores to: beside the repository, in the case's work
    directory. The server creates it."""
    return Path(repo.path).with_name("restore")


def files(root: Path) -> dict[str, bytes]:
    """Every file below `root` with its content, by its path there."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def restored_files(repo: Repo) -> dict[str, bytes]:
    """What the restores of the case wrote, by path below the destination."""
    destination = restore_destination(repo)
    return files(destination) if destination.exists() else {}


def assert_restored(repo: Repo) -> None:
    """The destination holds the case's source tree (`make_repo`, beside the
    repository) under its full path, file by file with its content, and
    nothing else."""
    source = Path(repo.path).with_name("src")
    assert_same_files(archived_files(source), restored_files(repo), "destination")


def archived_files(source: Path) -> dict[str, bytes]:
    """What an archive of `source`, made now, holds: each file under its full
    path."""
    prefix = source.as_posix().lstrip("/") + "/"
    return {prefix + name: content for name, content in files(source).items()}


def assert_same_files(
    expected: dict[str, bytes], found: dict[str, bytes], where: str
) -> None:
    """`found` is `expected`, file by file with its content, and nothing else."""
    assert expected, "the case has no source files to compare with"
    missing = sorted(expected.keys() - found.keys())
    extra = sorted(found.keys() - expected.keys())
    changed = sorted(
        name for name in expected.keys() & found.keys() if expected[name] != found[name]
    )
    assert not (missing or extra or changed), (
        f"{where}: missing {missing}, unexpected {extra}, other content {changed}"
    )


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
        Operation(
            name="restore",
            kind="restore",
            borg_command="extract",
            archives_before=1,
            start=lambda driver, repo: driver.start_restore(
                repo, driver.list_archives(repo)[0], restore_destination(repo)
            ),
            archives_after=lambda before: before,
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


def assert_processes_gone(
    control: BorgControl, *extra_pids: int, remote: bool = True
) -> None:
    """A job that has ended has no process of its own left: no Borg and no
    `ssh` on the server, and (unless `remote` is False) no `borg serve` on
    the other side of an SSH repository once it has seen its client go."""
    left = [pid for pid in (*control.pids(), *extra_pids) if alive(pid)]
    assert not left, f"processes still running after the job ended: {describe(left)}"
    if remote:
        assert_remote_gone(control)


def describe(pids: list[int]) -> str:
    """PIDs with the start of their command lines, for a failure message."""
    named = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                argv = handle.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            argv = "?"
        named.append(f"{pid} ({argv[:80].strip()})")
    return ", ".join(named)


def assert_remote_gone(control: BorgControl) -> None:
    if control.over_ssh:
        # A serve the shim never saw would pass the check below unseen.
        assert control.remote_pids(), (
            "no `borg serve` on the SSH side ran through the suite's shim"
        )
    deadline = time.monotonic() + REMOTE_END_TIMEOUT
    while left := [pid for pid in control.remote_pids() if alive(pid)]:
        assert time.monotonic() < deadline, (
            f"the `borg serve` on the SSH side did not end after its client within "
            f"{REMOTE_END_TIMEOUT} s: {describe(left)}"
        )
        time.sleep(0.05)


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
    repository the next operation can use.

    A `borg serve` on the other side of an SSH repository may still be busy
    with the call it was in, and keep its lock until then: Borg 1 runs a
    repository check or a compaction there in one call, and notices that the
    client has gone only after it. To the server that is a lock someone else
    holds. The hold stands for that call: once released, the serve has to end
    by itself and leave no lock behind."""
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    # The repository's running jobs cover check, compact and prune; a backup
    # is in the backup job list. A delete or a restore is in neither: its
    # own status, which the case has read already, is all there is.
    running = api.running_jobs(repo.id)
    running_ids = [
        job["id"] for job in running.values() if isinstance(job, dict) and "id" in job
    ]
    assert job_id not in running_ids, running
    if operation.kind == "backup":
        listed = [job for job in api.backup_jobs() if job["id"] == job_id]
        assert [job["status"] for job in listed] == ["cancelled"], listed
    # What reads the repository comes after the remote side has let it go.
    control.release()
    assert_remote_gone(control)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    assert len(driver.list_archives(repo)) == archives_before
    assert_backups_marked(driver, api, repo, removed=[])
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up
