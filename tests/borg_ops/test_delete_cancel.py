"""A cancel of an archive delete that reaches a Borg which has done its work,
on both Borg majors.

Borg 2 frees the space of a deleted archive only with a compact, which the
server runs after the delete; a cancel that came first must keep it from
starting. Borg 1 has no such second command: the case shows that its job, too,
ends `cancelled` with the archive gone.

Cases are named `<major>-delete-<course>`, e.g. `borg2-delete-cancel_finished`.
"""

from __future__ import annotations

from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    HOLD_SECONDS,
    OPERATIONS,
    assert_backups_marked,
    assert_processes_gone,
    cancel,
    make_archives,
    run,
    stale_lock_holders,
    start,
)

CASE_AXES = {"finished": ("delete-cancel_finished",)}

DELETE = OPERATIONS["delete"]


def test_cancel_of_a_finished_delete(driver, api, make_repo, borg_control, finished):
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    [archive] = driver.list_archives(repo)
    control = borg_control(repo, DELETE.borg_command, hold_at_end=HOLD_SECONDS)
    compact = borg_control(repo, "compact", hold=HOLD_SECONDS)
    job_id = start(driver, DELETE, repo)
    control.wait_until_finished()
    assert cancel(api, DELETE, job_id) == 200

    # Not the first status the job ends with: the service records the
    # delete's verdict before the executor writes the cancel over it.
    api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    assert not compact.pids(), "a compact was started after the cancel"
    assert_processes_gone(control)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    # Borg had removed the archive before the cancel reached it.
    assert driver.list_archives(repo) == []
    assert_backups_marked(driver, api, repo, removed=[archive])
    control.release()
    compact.release()
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up
