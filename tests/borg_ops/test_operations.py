"""Backup, check, compact, prune, delete and restore on both Borg majors, each
through six courses: success, Borg warning, Borg error, a cancel while Borg is
still starting, a cancel while Borg holds the repository, and a second
cancel then.

Cases are named `<major>-<operation>-<course>`, e.g. `borg2-prune-warning`,
and `<major>-ssh-<operation>-<course>` on a repository reached over SSH.
"""

from __future__ import annotations

from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    HOLD_SECONDS,
    OPERATIONS,
    assert_backups_marked,
    assert_left_clean,
    assert_processes_gone,
    assert_restored,
    cancel,
    make_archives,
    overlapping_cancels,
    run,
    stale_lock_holders,
    start,
)

COURSES = (
    "success",
    "warning",
    "failure",
    "early_cancel",
    "cancel_mid_run",
    "second_cancel",
)

# `<operation>-<course>` for every course an operation runs.
CASES = tuple(
    f"{name}-{course}"
    for name, op in OPERATIONS.items()
    for course in COURSES
    if course not in op.left_out
)

CASE_AXES = {"case": CASES}

# On a repository reached over SSH: whether Borg's end reaches the job, and
# whether a cancel ends Borg, its ssh and the remote side. A warning or a
# cancel before Borg has connected takes the same path as locally.
SSH_COURSES = ("success", "failure", "cancel_mid_run", "second_cancel")
CANCELS = ("cancel_mid_run", "second_cancel")


def ON_SSH(major, case):
    operation, course = case.split("-", 1)
    # Restore over SSH is not covered yet.
    if operation == "restore":
        return False
    # Not yet for Borg 1: a cancel leaves its ssh behind (README, Limits).
    if major == 1 and course in CANCELS:
        return False
    return course in SSH_COURSES


def test_operation(driver, api, make_repo, borg_control, case):
    operation, course = case.split("-", 1)
    op = OPERATIONS[operation]
    repo = make_repo()
    newest = make_archives(driver, api, repo, op.archives_before)
    archives = driver.list_archives(repo)
    before = len(archives)

    if course in ("success", "warning", "failure"):
        expected = {
            "success": "completed",
            "warning": "completed_with_warnings",
            "failure": "failed",
        }[course]
        # Without an exit code the instruction only records that Borg ran.
        spec = {}
        if course != "success":
            spec["exit_code"] = 1 if course == "warning" else 2
        control = borg_control(repo, op.borg_command, **spec)
        finished = run(driver, api, op, repo)
        assert control.pids(), f"the server ran no `{op.borg_command}`"
        assert finished["status"] == expected, finished["status"]
        if course != "failure":
            left = driver.list_archives(repo)
            assert len(left) == op.archives_after(before)
            if operation == "prune":
                # keep-last 1: the archive that stays is the newest one
                assert [archive.ref for archive in left] == [newest]
            assert_backups_marked(
                driver,
                api,
                repo,
                removed=[archive for archive in archives if archive not in left],
            )
            if operation == "restore":
                assert_restored(repo)
        # A job that ended by itself leaves no process and no stale lock.
        assert_processes_gone(control)
        stale = stale_lock_holders(driver, repo)
        assert not stale, f"lock entries of ended processes left: {stale}"
        return

    if course == "early_cancel":
        control = borg_control(repo, op.borg_command, hold_at_start=HOLD_SECONDS)
        job_id = start(driver, op, repo)
        control.wait_until_started()
    else:
        control = borg_control(repo, op.borg_command, hold=HOLD_SECONDS)
        job_id = start(driver, op, repo)
        control.wait_until_held()
    if course == "second_cancel":
        # A second press without waiting for the first one's answer. Either
        # may find the job already ended (409); neither may fail otherwise.
        answers = overlapping_cancels(api, op, job_id)
        assert 200 in answers and set(answers) <= {200, 409}, answers
    else:
        assert cancel(api, op, job_id) == 200
    # Not the first status the job ends with: a service may record its killed
    # process as failed before the executor writes the cancel over it.
    api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    assert_processes_gone(control, remote=False)
    assert_left_clean(driver, api, repo, control, op, job_id, before)
