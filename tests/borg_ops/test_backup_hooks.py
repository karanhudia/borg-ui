"""Pre- and post-backup hooks from the script library, on both Borg majors:
a hook that succeeds, one that fails, a cancel while the hook runs, and a
pre-backup hook that skips the backup.

A cancel during a pre-backup hook cancels the backup and ends the hook with
the command it is running. A post-backup hook
runs after the backup is done: the job reads `completed` by then, a cancel
is refused, and the hook is left to end by itself.

Cases are named `<major>-<hook>-<course>`, e.g. `borg1-pre-cancel`.
"""

from __future__ import annotations

import time
import uuid

from tests.borg_ops.control import alive, end_process
from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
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
    "hook": ("pre", "post"),
    "course": ("success", "failure", "cancel"),
    "child": ("pre-cancel_child",),
    "skip": ("pre-skip", "pre-failure_then_skip"),
}

BACKUP = OPERATIONS["backup"]

# status the job ends with, archives in the repository
EXPECTED = {
    ("pre", "success"): ("completed", 1),
    ("pre", "failure"): ("failed", 0),
    ("post", "success"): ("completed", 1),
    ("post", "failure"): ("failed", 1),
}


def hook_script(hook: str, course: str, marker, release) -> str:
    """The hook writes its PID when it starts and `done` when it ends."""
    if course == "cancel" and hook == "pre":
        # Becomes the long sleep, so that PID is the process to end.
        return f"#!/bin/sh\necho $$ > {marker}\nexec sleep 600\n"
    if course == "cancel":
        # Runs until the test lets it go (at most a minute), then ends by
        # itself: the test decides how long the hook is under way.
        wait = f"n=0\nwhile [ ! -e {release} ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done"
        return f"#!/bin/sh\necho $$ > {marker}\n{wait}\necho done > {marker}\n"
    if course == "failure":
        body, code = "echo 'hook failed on purpose' >&2", 3
    else:
        body, code = "echo 'hook line one'; echo 'hook line two'", 0
    return f"#!/bin/sh\necho $$ > {marker}\n{body}\necho done > {marker}\nexit {code}\n"


def hook_with_child(marker, child) -> str:
    """A hook that runs a command of five minutes, far longer than a case
    waits for its end. The command writes its PID to `child`. Its output goes
    elsewhere, so the hook's pipes say nothing about it."""
    command = f"sh -c 'echo $$ > {child}; exec sleep 300' > /dev/null 2>&1"
    return f"#!/bin/sh\necho $$ > {marker}\n{command}\necho done > {marker}\n"


def hook_that_looks_for(marker, child, heard, variable: str) -> str:
    """A post hook that writes the result it is told and whether the shell or
    the command of `hook_with_child` still runs when it starts."""
    return (
        "#!/bin/sh\nstate=ended\n"
        f"for pid in $(cat {marker} {child}); do\n"
        "  status=/proc/$pid/status\n"
        # a zombie has ended
        "  if [ -e $status ] && ! grep -q '^State:.*Z' $status; then state=running; fi\n"
        "done\n"
        f'echo "${variable} $state" > {heard}\n'
    )


def attach_hook(
    api, repo, hook: str, content: str, operation: str = "backup", **assignment
) -> None:
    """Assign a new library script to `repo` as its `<hook>-<operation>` hook."""
    script = api.post(
        "/api/scripts",
        {
            "name": f"borg-ops-e2e {hook} {uuid.uuid4().hex[:8]}",
            "content": content,
            "timeout": 900,
            "run_on": "always",
        },
        expected=(201,),
    )
    api.post(
        f"/api/repositories/{repo.id}/scripts",
        {
            "script_id": script["id"],
            "hook_type": f"{hook}-{operation}",
            "continue_on_error": False,
            **assignment,
        },
    )


def wait_for_marker(marker, timeout: float = 60) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.exists() and marker.read_text().strip():
            return marker.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"the hook did not start within {timeout:.0f} s")


def test_backup_hook(driver, api, make_repo, borg_control, workdir, hook, course):
    repo = make_repo()
    marker = workdir / "hook.marker"
    release = workdir / "hook.release"
    attach_hook(api, repo, hook, hook_script(hook, course, marker, release))
    borg = borg_control(repo, BACKUP.borg_command)  # only records Borg's PIDs
    job_id = start(driver, BACKUP, repo)

    if course != "cancel":
        status, archives = EXPECTED[(hook, course)]
        wait_until(
            lambda: wait_for_marker(marker) == "done", 60, "the hook did not end"
        )
        # Not wait_for_end: the job reads completed while a post-backup hook
        # still runs, and that hook's failure arrives after it.
        api.wait_for_status(job_id, status)
        assert len(driver.list_archives(repo)) == archives
        assert bool(borg.pids()) == bool(archives)
        return

    hook_pid = int(wait_for_marker(marker))
    try:
        assert alive(hook_pid), "the hook ended before the cancel could be sent"
        if hook == "post":
            cancel_refused_during_post_hook(
                driver, api, repo, borg, job_id, hook_pid, marker, release
            )
            return
        archives = len(driver.list_archives(repo))
        assert cancel(api, BACKUP, job_id) == 200
        finished = api.wait_for_end(job_id, timeout=CANCEL_TIMEOUT)
        assert finished["status"] == "cancelled", finished["status"]
        # The cancel ends the hook script, which may take a moment longer
        # than the job needs to read cancelled. Borg never started.
        wait_until(
            lambda: not alive(hook_pid), CANCEL_TIMEOUT, "the hook was not ended"
        )
        assert_processes_gone(borg)
        assert_left_clean(driver, api, repo, borg, BACKUP, job_id, archives)
    finally:
        end_process(hook_pid)


def test_cancel_ends_the_command_of_a_pre_backup_hook(
    driver, api, make_repo, borg_control, workdir, child
):
    """The cancel ends the command the pre-backup hook is running too, and
    the post-backup hook starts only after that."""
    repo = make_repo()
    marker, command, heard = (
        workdir / f"hook.{name}" for name in ("marker", "child", "heard")
    )
    attach_hook(api, repo, "pre", hook_with_child(marker, command))
    attach_hook(
        api,
        repo,
        "post",
        hook_that_looks_for(marker, command, heard, "BORG_UI_BACKUP_STATUS"),
    )
    borg = borg_control(repo, BACKUP.borg_command)  # only records Borg's PIDs
    job_id = start(driver, BACKUP, repo)
    pids = int(wait_for_marker(marker)), int(wait_for_marker(command))
    try:
        assert all(map(alive, pids)), "the hook ended before the cancel"
        assert cancel(api, BACKUP, job_id) == 200
        assert wait_for_marker(heard) == "failure ended"
        assert not any(map(alive, pids)), "the cancel left a part of the hook"
        assert marker.read_text().strip() == str(pids[0]), "the hook ran to its end"
        finished = api.wait_for_end(job_id, timeout=CANCEL_TIMEOUT)
        assert finished["status"] == "cancelled", finished["status"]
        assert_processes_gone(borg)
        assert_left_clean(driver, api, repo, borg, BACKUP, job_id, 0)
    finally:
        for pid in pids:
            end_process(pid)


def cancel_refused_during_post_hook(
    driver, api, repo, borg, job_id, hook_pid, marker, release
) -> None:
    """The backup is done when its post-backup hook starts: the job reads
    completed, a cancel is refused and leaves the hook alone, and the hook
    ends by itself."""
    assert api.operation(job_id)["status"] == "completed"
    # Both cancel routes: the one the job lists send and the operation's own.
    assert cancel(api, BACKUP, job_id) == 409
    answer = api.call(
        "POST", f"/api/operations/{job_id}/cancel", expected=range(200, 500)
    )
    assert answer.status_code == 409, answer.status_code
    assert alive(hook_pid), "the refused cancel ended the hook"
    assert marker.read_text().strip() != "done", "the hook ended during the cancel"

    release.touch()
    wait_until(lambda: marker.read_text().strip() == "done", 30, "the hook did not end")
    wait_until(lambda: not alive(hook_pid), 30, "the hook process did not exit")
    # The hook's result is in once the next operation can start; the job
    # must still read completed then.
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up
    assert api.operation(job_id)["status"] == "completed"
    assert len(driver.list_archives(repo)) == 1
    assert_processes_gone(borg, hook_pid)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"


def test_skipped_backup(driver, api, make_repo, borg_control, workdir, skip):
    """A pre-backup hook marked as skip that fails: no backup is made. The job
    reads skipped, or failed if a hook that does not allow a failure failed
    before it. The post-backup hook hears `skipped` either way."""
    repo = make_repo()
    failed, skipped, heard = (
        workdir / f"{name}.marker" for name in ("failed", "skipped", "heard")
    )
    if skip == "pre-failure_then_skip":
        attach_hook(api, repo, "pre", hook_script("pre", "failure", failed, None))
    attach_hook(
        api,
        repo,
        "pre",
        hook_script("pre", "failure", skipped, None),
        execution_order=2,
        skip_on_failure=True,
    )
    attach_hook(
        api,
        repo,
        "post",
        f'#!/bin/sh\necho "$BORG_UI_BACKUP_STATUS" >> {heard}\n',
    )
    borg = borg_control(repo, BACKUP.borg_command)  # only records Borg's PIDs

    finished = run(driver, api, BACKUP, repo)
    expected = "failed" if skip == "pre-failure_then_skip" else "skipped"
    assert finished["status"] == expected, finished["status"]
    assert failed.exists() == (skip == "pre-failure_then_skip")
    assert skipped.read_text().strip() == "done"
    assert heard.read_text().split() == ["skipped"]
    assert not borg.pids(), "the server started Borg"
    assert driver.list_archives(repo) == []
