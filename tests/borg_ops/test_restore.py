"""Restores beyond the courses every operation has, on both Borg majors: one
from an encrypted repository, and the cancels only a restore has (one that
reaches a Borg which has restored every file, one through the operation's
own cancel route, one through the restore's own cancel route, and one
while Borg writes dense output), and a restore whose Borg writes dense
output and then ends as usual.

Cases are named `<major>-restore-<course>`, e.g. `borg2-restore-cancel_finished`.
"""

from __future__ import annotations

import time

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
    "running": (
        "restore-cancel_operation_route",
        "restore-cancel_restore_route",
        "restore-cancel_dense_output",
    ),
    "dense": ("restore-dense_output",),
}

# Seconds Borg writes without a pause before it extracts.
DENSE_SECONDS = 1
# Longest the server may take to answer meanwhile.
ANSWER_SECONDS = 5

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
    """The cancel while Borg holds the repository: through the two routes the
    job lists do not send, `/api/operations/{id}/cancel`, which notes the
    cancel for the run, and `/api/restore/cancel/{id}`, which ends Borg
    itself and writes `cancelled` on the job; and through the job lists'
    route while Borg writes without a pause, and a megabyte more once the
    signal has reached it, which it gets through only if the server reads
    on."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    dense_output = running == "restore-cancel_dense_output"
    control = borg_control(
        repo, RESTORE.borg_command, hold=HOLD_SECONDS, dense_output=dense_output
    )
    job_id = start(driver, RESTORE, repo)
    control.wait_until_held()
    if running == "restore-cancel_operation_route":
        answer = api.post(f"/api/operations/{job_id}/cancel")
        assert answer == {"status": "cancel_requested"}, answer
    elif running == "restore-cancel_restore_route":
        answer = api.post(f"/api/restore/cancel/{job_id}")
        assert answer["process_terminated"] is True, answer
    else:
        assert cancel(api, RESTORE, job_id) == 200
    api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    assert_processes_gone(control)
    assert_left_clean(driver, api, repo, control, RESTORE, job_id, 1)
    # Also after the follow-up check, when the run has long ended.
    assert api.operation(job_id)["status"] == "cancelled"


def test_restore_with_dense_output(driver, api, make_repo, borg_control, dense):
    """Borg writes without a pause, as a warning per file does, then extracts
    and ends with exit code 0. The job completes, and the server answers
    while Borg writes and right after it has ended."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    control = borg_control(
        repo, RESTORE.borg_command, hold=DENSE_SECONDS, dense_output=True
    )
    job_id = start(driver, RESTORE, repo)
    control.wait_until_held()

    slowest = 0.0
    deadline = time.monotonic() + CANCEL_TIMEOUT
    answers_after_end = 0
    # Two answers after the job has ended: the one that sees the end, and
    # one more once the run has written its last values.
    while answers_after_end < 2:
        assert time.monotonic() < deadline, (
            f"job {job_id} still running after {CANCEL_TIMEOUT} s"
        )
        asked = time.monotonic()
        status = api.get(f"/api/operations/{job_id}", timeout=ANSWER_SECONDS)["status"]
        slowest = max(slowest, time.monotonic() - asked)
        if status not in ("pending", "running"):
            answers_after_end += 1
        time.sleep(0.2)

    assert status == "completed", status
    assert slowest < ANSWER_SECONDS, slowest
    assert_restored(repo)
    assert_processes_gone(control)
