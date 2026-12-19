"""Cancels of a backup beyond the courses every operation has, on both Borg
majors: one that reaches a Borg that has finished, one through the operation's
own cancel route, one while Borg writes dense output, and one that comes
before the run has started its Borg.

Cases are named `<major>-backup-<course>`, e.g. `borg1-backup-cancel_dense_output`,
and `<major>-ssh-backup-<course>` on a repository reached over SSH.
"""

from __future__ import annotations

import threading

from tests.borg_ops.client import ApiError
from tests.borg_ops.control import end_process
from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    HOLD_SECONDS,
    OPERATIONS,
    assert_left_clean,
    assert_processes_gone,
    cancel,
    run,
    stale_lock_holders,
    start,
    wait_until,
)

CASE_AXES = {
    "finished": ("backup-cancel_finished", "backup-cancel_finished_warning"),
    "running": ("backup-cancel_operation_route", "backup-cancel_dense_output"),
    "starting": ("backup-cancel_before_borg",),
}

BACKUP = OPERATIONS["backup"]


def ON_SSH(major, finished=None, running=None, starting=None):
    """Over SSH: a cancel that reaches a Borg which has written its archive,
    and one while Borg writes without a pause (not yet for Borg 1, whose
    cancel leaves its ssh behind: README, Limits)."""
    if running == "backup-cancel_dense_output":
        return major != 1
    return finished == "backup-cancel_finished"


def test_cancel_of_a_finished_borg(driver, api, make_repo, borg_control, finished):
    """The archive is written when the cancel arrives, so the job keeps the
    verdict of Borg's exit code."""
    repo = make_repo()
    spec, expected = {}, "completed"
    if finished == "backup-cancel_finished_warning":
        spec, expected = {"exit_code": 1}, "completed_with_warnings"
    control = borg_control(repo, BACKUP.borg_command, hold_at_end=HOLD_SECONDS, **spec)
    job_id = start(driver, BACKUP, repo)
    control.wait_until_finished()
    assert cancel(api, BACKUP, job_id) == 200
    # From the route's answer on, the first final status is the verdict: it does
    # not read cancelled first and change later.
    ended = api.wait_for_end(job_id, timeout=CANCEL_TIMEOUT)
    assert ended["status"] == expected, ended["status"]
    assert_processes_gone(control)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    assert len(driver.list_archives(repo)) == 1
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up
    assert api.operation(job_id)["status"] == expected


def test_cancel_of_a_running_borg(driver, api, make_repo, borg_control, running):
    repo = make_repo()
    dense_output = running == "backup-cancel_dense_output"
    control = borg_control(
        repo, BACKUP.borg_command, hold=HOLD_SECONDS, dense_output=dense_output
    )
    job_id = start(driver, BACKUP, repo)
    control.wait_until_held()
    if dense_output:
        assert cancel(api, BACKUP, job_id) == 200
        api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    else:
        api.post(f"/api/operations/{job_id}/cancel")
        # For a backup the route answers once Borg has ended and the job has
        # its verdict, not when the cancel is noted.
        assert api.operation(job_id)["status"] == "cancelled"
    assert_processes_gone(control, remote=False)
    assert_left_clean(driver, api, repo, control, BACKUP, job_id, 0)


def test_cancel_before_borg_starts(driver, api, make_repo, borg_control, starting):
    """The run is under way and waits for its turn on the repository when the
    cancel arrives: there is no Borg to end yet, and the one the run starts
    afterwards must not make an archive.

    An archive listing has the turn: its Borg is held, and killed once the
    server has taken the cancel."""
    repo = make_repo()
    listing = borg_control(repo, driver.list_command, hold_at_start=HOLD_SECONDS)
    control = borg_control(repo, BACKUP.borg_command, hold=HOLD_SECONDS)
    answers: list[int] = []

    def list_archives() -> None:
        try:
            driver.list_archives(repo)
        except ApiError:
            pass  # its Borg is killed below

    def press() -> None:
        answers.append(cancel(api, BACKUP, job_id))

    def source_size() -> int:
        job = next(job for job in api.backup_jobs() if job["id"] == job_id)
        return job["progress_details"]["total_expected_size"]

    threads = [threading.Thread(target=list_archives, daemon=True)]
    threads[0].start()
    listing.wait_until_started()
    job_id = start(driver, BACKUP, repo)
    # The run measures its sources just before it waits for its turn.
    wait_until(source_size, 60, "the run did not get to its sources")
    assert not control.pids(), "Borg started while the listing had its turn"

    # The answer waits for the run, and the run for the listing.
    threads.append(threading.Thread(target=press, daemon=True))
    threads[1].start()
    wait_until(
        lambda: api.operation(job_id)["cancel_requested"],
        60,
        "the server did not take the cancel",
    )
    listing.release()
    for pid in listing.pids():
        end_process(pid)
    for thread in threads:
        thread.join(timeout=CANCEL_TIMEOUT)
    assert answers == [200]

    ended = api.wait_for_end(job_id, timeout=CANCEL_TIMEOUT)
    assert ended["status"] == "cancelled", ended["status"]
    assert not control.opened_repository(), "the cancelled run's Borg went to work"
    assert_processes_gone(control)
    assert_left_clean(driver, api, repo, control, BACKUP, job_id, 0)
