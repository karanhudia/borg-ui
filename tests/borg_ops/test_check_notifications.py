"""Who hears of a check, on both Borg majors: a check that failed sends one
notification where the major sends any, a check the user cancelled sends none.

Cases are named `<major>-notify-check-<course>`, e.g. `borg1-notify-check-cancel`.
"""

from __future__ import annotations

from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    HOLD_SECONDS,
    OPERATIONS,
    cancel,
    make_archives,
    run,
    start,
)

CASE_AXES = {"course": ("notify-check-failure", "notify-check-cancel")}

CHECK = OPERATIONS["check"]


def test_check_notification(driver, api, make_repo, borg_control, notified, course):
    repo = make_repo()
    make_archives(driver, api, repo, CHECK.archives_before)
    received = notified(repo)

    if course == "notify-check-failure":
        control = borg_control(repo, CHECK.borg_command, exit_code=2)
        finished = run(driver, api, CHECK, repo)
        assert finished["status"] == "failed", finished["status"]
        expected = ["check_failed"] if driver.notifies_of_failed_checks else []
    else:
        control = borg_control(repo, CHECK.borg_command, hold=HOLD_SECONDS)
        job_id = start(driver, CHECK, repo)
        control.wait_until_held()
        assert cancel(api, CHECK, job_id) == 200
        api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
        expected = []

    # The job may read its end before its notification is out. The next check
    # on the repository starts after both, and sends none when it succeeds.
    control.release()
    follow_up = run(driver, api, CHECK, repo)
    assert follow_up["status"] == "completed", follow_up
    assert [event["event_type"] for event in received] == expected
