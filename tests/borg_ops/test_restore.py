"""Restores beyond the courses every operation has, on both Borg majors: one
from an encrypted repository, and the cancels only a restore has (one that
reaches a Borg which has restored every file, one through the operation's
own cancel route, and one through the restore's own cancel route).

Cases are named `<major>-restore-<course>`, e.g. `borg2-restore-cancel_finished`.
"""

from __future__ import annotations

from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    HOLD_SECONDS,
    OPERATIONS,
    assert_left_clean,
    assert_processes_gone,
    assert_restored,
    cancel,
    make_archives,
    run,
    stale_lock_holders,
    start,
)

CASE_AXES = {
    "encrypted": ("restore-encrypted",),
    "finished": ("restore-cancel_finished",),
    "running": ("restore-cancel_operation_route", "restore-cancel_restore_route"),
}

RESTORE = OPERATIONS["restore"]


def test_restore_from_an_encrypted_repository(
    driver, api, make_repo, borg_control, encrypted
):
    """A repokey repository: the server hands Borg the passphrase, and the
    restore ends as one from the major's default repository does."""
    repo = make_repo(encrypted=True)
    make_archives(driver, api, repo, 1)
    control = borg_control(repo, RESTORE.borg_command)  # only records Borg's PIDs
    finished = run(driver, api, RESTORE, repo)
    assert control.pids(), "the server ran no `extract`"
    assert finished["status"] == "completed", finished["status"]
    assert_restored(repo)
    assert_processes_gone(control)


def test_cancel_of_a_finished_restore(driver, api, make_repo, borg_control, finished):
    """Borg has written every file when the cancel arrives. The job ends
    `cancelled`, as a delete does, and the files stay."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    control = borg_control(repo, RESTORE.borg_command, hold_at_end=HOLD_SECONDS)
    job_id = start(driver, RESTORE, repo)
    control.wait_until_finished()
    assert cancel(api, RESTORE, job_id) == 200

    # Not the first status the job ends with: the service records Borg's
    # verdict before the executor writes the cancel over it.
    api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    assert_processes_gone(control)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    assert_restored(repo)
    assert len(driver.list_archives(repo)) == 1
    control.release()
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up
    assert api.operation(job_id)["status"] == "cancelled"


def test_cancel_of_a_running_restore(driver, api, make_repo, borg_control, running):
    """The cancel while Borg holds the repository, through the two routes the
    job lists do not send: `/api/operations/{id}/cancel`, which notes the
    cancel for the run, and `/api/restore/cancel/{id}`, which ends Borg
    itself and writes `cancelled` on the job."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    control = borg_control(repo, RESTORE.borg_command, hold=HOLD_SECONDS)
    job_id = start(driver, RESTORE, repo)
    control.wait_until_held()
    if running == "restore-cancel_operation_route":
        answer = api.post(f"/api/operations/{job_id}/cancel")
        assert answer == {"status": "cancel_requested"}, answer
    else:
        answer = api.post(f"/api/restore/cancel/{job_id}")
        assert answer["process_terminated"] is True, answer
    api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    assert_processes_gone(control)
    assert_left_clean(driver, api, repo, control, RESTORE, job_id, 1)
    # Also after the follow-up check, when the run has long ended.
    assert api.operation(job_id)["status"] == "cancelled"
