"""Pre- and post-restore hooks from the script library, on both Borg majors:
a hook that succeeds, one that fails, and a cancel that ends a running
pre-restore hook.

A pre-restore hook that fails fails the restore before Borg starts. A
post-restore hook runs after Borg and hears how the restore went; one that
fails turns a restore that went well into `failed`, and the files stay.

Cases are named `<major>-<hook>-<course>`, e.g. `borg1-pre-restore-failure`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

from tests.borg_ops.control import alive, end_process
from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    OPERATIONS,
    assert_left_clean,
    assert_processes_gone,
    assert_restored,
    cancel,
    make_archives,
    restored_files,
    start,
    wait_until,
)
from tests.borg_ops.test_backup_hooks import (
    attach_hook,
    hook_script,
    hook_that_looks_for,
    hook_with_child,
    wait_for_marker,
)

CASE_AXES = {
    "hook": ("pre-restore", "post-restore"),
    "course": ("success", "failure"),
    "pre_cancel": ("pre-restore-cancel",),
}

RESTORE = OPERATIONS["restore"]

# status the job ends with, and whether Borg ran
EXPECTED = {
    ("pre-restore", "success"): ("completed", True),
    ("pre-restore", "failure"): ("failed", False),
    ("post-restore", "success"): ("completed", True),
    ("post-restore", "failure"): ("failed", True),
}


def test_restore_hook(driver, api, make_repo, borg_control, workdir, hook, course):
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    marker = workdir / "hook.marker"
    heard = workdir / "hook.heard"
    when = hook.split("-")[0]  # pre or post
    script = hook_script(when, course, marker, None)
    if when == "post":
        script = script.replace(
            "#!/bin/sh\n", f'#!/bin/sh\necho "$BORG_UI_RESTORE_STATUS" > {heard}\n', 1
        )
    attach_hook(api, repo, when, script, operation="restore")
    borg = borg_control(repo, RESTORE.borg_command)  # only records Borg's PIDs
    status, borg_ran = EXPECTED[(hook, course)]

    job_id = start(driver, RESTORE, repo)
    wait_until(lambda: wait_for_marker(marker) == "done", 60, "the hook did not end")
    # Not wait_for_end: the job reads completed while a post-restore hook
    # still runs, and that hook's failure arrives after it.
    api.wait_for_status(job_id, status)
    if status == "completed":
        # Completed is what Borg's end wrote, before the hooks' verdict.
        wait_until(lambda: run_finished(job_id), 60, "the run did not finish")
        assert api.operation(job_id)["status"] == "completed"
    assert bool(borg.pids()) == borg_ran
    if borg_ran:
        assert_restored(repo)
    else:
        assert restored_files(repo) == {}
    if when == "post":
        assert heard.read_text().split() == ["success"]
    assert_processes_gone(borg)
    assert len(driver.list_archives(repo)) == 1


def test_cancel_during_pre_restore_hook(
    driver, api, make_repo, borg_control, workdir, pre_cancel
):
    """The cancel arrives while the pre-restore hook runs and ends it with the
    command it is running: Borg never starts, nothing is restored, and the job
    ends `cancelled`. The post-restore hook still runs, only after that, and
    hears a failure, as after a cancelled backup."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    marker, command, heard = (
        workdir / f"hook.{name}" for name in ("marker", "child", "heard")
    )
    attach_hook(api, repo, "pre", hook_with_child(marker, command), operation="restore")
    attach_hook(
        api,
        repo,
        "post",
        hook_that_looks_for(marker, command, heard, "BORG_UI_RESTORE_STATUS"),
        operation="restore",
    )
    borg = borg_control(repo, RESTORE.borg_command)  # only records Borg's PIDs
    job_id = start(driver, RESTORE, repo)
    pids = int(wait_for_marker(marker)), int(wait_for_marker(command))
    try:
        assert all(map(alive, pids)), "the hook ended before the cancel"
        assert cancel(api, RESTORE, job_id) == 200
        wait_until(
            lambda: not any(map(alive, pids)), CANCEL_TIMEOUT, "the hook was not ended"
        )
        assert marker.read_text().strip() == str(pids[0]), "the hook ran to its end"
        finished = api.wait_for_end(job_id, timeout=CANCEL_TIMEOUT)
        assert finished["status"] == "cancelled", finished["status"]
        assert wait_for_marker(heard) == "failure ended"
        assert not borg.pids(), "the server started Borg after the cancel"
        assert restored_files(repo) == {}
        assert_processes_gone(borg)
        assert_left_clean(driver, api, repo, borg, RESTORE, job_id, 1)
    finally:
        for pid in pids:
            end_process(pid)


def run_finished(job_id: int) -> bool:
    """Whether the run of a restore that went well is over: the runner writes
    the restore's count into the operation's result last. Not in the API, so
    read from the server's database."""
    with closing(sqlite3.connect(os.environ["BORG_OPS_E2E_DATABASE"])) as db:
        row = db.execute("SELECT result FROM operations WHERE id = ?", (job_id,))
        (result,) = row.fetchone()
    return "nfiles" in json.loads(result or "{}")
