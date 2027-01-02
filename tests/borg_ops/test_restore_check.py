"""The server's restore check on both Borg majors, in its three modes: the
canary files, probe paths compared with the archive's own listing, and the
whole archive; and a cancel while Borg extracts or lists.

Cases are named `<major>-restore_check-<mode>-<course>`, e.g.
`borg2-restore_check-canary-cancel_extract`, and with `ssh` after the major on
a repository reached over SSH.
"""

from __future__ import annotations

import os
import signal
from pathlib import Path

from tests.borg_ops.control import BorgControl
from tests.borg_ops.drivers import Repo
from tests.borg_ops.scenarios import (
    CANCEL_TIMEOUT,
    HOLD_SECONDS,
    OPERATIONS,
    Operation,
    archived_files,
    assert_left_clean,
    assert_processes_gone,
    assert_same_files,
    cancel,
    files,
    make_archives,
    run,
    stale_lock_holders,
    start,
    wait_until,
)

CASE_AXES = {
    "canary": ("restore_check-canary-success",),
    "probe": (
        "restore_check-probe_paths-success",
        "restore_check-probe_paths-absent",
        "restore_check-probe_paths-listing_failure",
    ),
    "hard_link": ("restore_check-probe_paths-hard_link",),
    "full": (
        "restore_check-full_archive-success",
        "restore_check-full_archive-warning",
        "restore_check-full_archive-failure",
    ),
    "cancelled": (
        "restore_check-canary-cancel_extract",
        "restore_check-probe_paths-cancel_extract",
        "restore_check-probe_paths-cancel_listing",
        "restore_check-full_archive-cancel_extract",
    ),
}


def ON_SSH(major, **case):
    """The modes and the cancels; the other courses take the same path as
    locally."""
    [name] = case.values()
    course = name.rsplit("-", 1)[1]
    return course == "success" or course.startswith("cancel")


def restore_check(paths: tuple[str, ...] = (), full_archive: bool = False) -> Operation:
    return Operation(
        name="restore_check",
        kind="restore_check",
        borg_command="extract",
        archives_before=1,
        start=lambda driver, repo: driver.start_restore_check(
            repo, paths, full_archive
        ),
        archives_after=lambda before: before,
    )


def restore_dirs(repo: Repo) -> list[Path]:
    """The temporary directories of the repository's restore checks, in the
    server's data directory."""
    data_dir = Path(os.environ["BORG_OPS_E2E_DATABASE"]).parent
    return list(data_dir.glob(f"restore-check-{repo.id}-*"))


def probe_tree(workdir: Path) -> tuple[tuple[str, ...], dict[str, bytes]]:
    """Adds a directory to the case's sources. Returns probe paths (that
    directory and one file) and the files they name, a part of the archive."""
    source = workdir / "src"
    (source / "part" / "below").mkdir(parents=True)
    (source / "part" / "one.txt").write_bytes(b"one\n")
    (source / "part" / "below" / "two.bin").write_bytes(bytes(range(256)) * 40)
    root = source.as_posix().lstrip("/")
    probes = (f"{root}/part", f"{root}/file-0.txt")
    named = {
        path: content
        for path, content in archived_files(source).items()
        if path.startswith(probes)
    }
    return probes, named


def start_until_listing(
    driver, repo: Repo, op: Operation, borg_control, **listing
) -> tuple[int, BorgControl]:
    """Start a probe-path check and instruct the listing it makes after its
    extract. The extract is held until then: on Borg 1 the check's earlier
    listing of the repository's archives is a `list` as well. So is what the
    server runs for its index after a backup, which has to be over first."""
    wait_until(
        lambda: (
            not driver.api.get(
                "/api/operations/",
                params={"repository_id": repo.id, "status": ["queued", "running"]},
            )["items"]
        ),
        60,
        "the work after the backup did not end",
    )
    extract = borg_control(repo, op.borg_command, hold=HOLD_SECONDS)
    job_id = start(driver, op, repo)
    extract.wait_until_held()
    control = borg_control(repo, "list", **listing)
    extract.release()
    return job_id, control


def assert_ended_clean(driver, repo: Repo, control: BorgControl) -> None:
    """What a check that ended by itself leaves: no process, no stale lock
    and no restored files."""
    assert_processes_gone(control)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    assert restore_dirs(repo) == []


def test_canary(driver, api, make_repo, borg_control, canary):
    """An archive made before the canary mode was on holds no canary: the
    check asks for a backup. It completes on the next backup's archive."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    control = borg_control(repo, "extract")  # only records Borg's PIDs
    op = restore_check()
    first = run(driver, api, op, repo)
    assert (first["status"], first["skip_reason"]) == ("skipped", "needs_backup")
    assert_ended_clean(driver, repo, control)

    backup = run(driver, api, OPERATIONS["backup"], repo)
    assert backup["status"] == "completed", backup
    second = run(driver, api, op, repo)
    assert second["status"] == "completed", second
    assert_ended_clean(driver, repo, control)


def test_probe_paths(driver, api, make_repo, borg_control, workdir, probe):
    repo = make_repo()
    probes, named = probe_tree(workdir)
    make_archives(driver, api, repo, 1)
    course = probe.rsplit("-", 1)[1]
    if course == "listing_failure":
        op = restore_check(probes)
        job_id, control = start_until_listing(
            driver, repo, op, borg_control, exit_code=2
        )
        finished = api.wait_for_end(job_id)
        assert finished["status"] == "failed", finished
        assert "Could not list the probe paths" in finished["error_message"], finished
        assert_ended_clean(driver, repo, control)
        return

    absent = ()
    if course == "absent":
        absent = (f"{probes[0]}/no-such-file",)
    control = borg_control(repo, "extract")
    finished = run(driver, api, restore_check((*probes, *absent)), repo)
    assert control.pids(), "the server ran no `extract`"
    assert finished["status"] == ("failed" if absent else "completed"), finished
    assert finished["result"]["probe_verification"] == {
        "files": len(named),
        "bytes": sum(map(len, named.values())),
        "missing": 0,
        "mismatched": 0,
        "absent_paths": len(absent),
    }
    assert_ended_clean(driver, repo, control)


def test_hard_link_to_a_name_that_is_not_utf8(
    driver, api, make_repo, borg_control, workdir, hard_link
):
    """One file under two names that are not UTF-8, each in a directory of
    its own. Borg 1 stores the content with the one it reads first and the
    other as a link to it. Which one that is depends on the file system, so
    each directory is checked: for one of them the original is outside."""
    repo = make_repo()
    source = workdir / "src"
    content = b"one content, two names\n"
    names = [
        os.fsencode(source / directory) + b"/name-\xff.txt" for directory in ("a", "b")
    ]
    for name in names:
        os.mkdir(os.path.dirname(name))
    Path(os.fsdecode(names[0])).write_bytes(content)
    os.link(names[0], names[1])
    make_archives(driver, api, repo, 1)
    control = borg_control(repo, "extract")

    root = source.as_posix().lstrip("/")
    for directory in ("a", "b"):
        finished = run(driver, api, restore_check((f"{root}/{directory}",)), repo)
        assert finished["status"] == "completed", finished["error_message"]
        counts = finished["result"]["probe_verification"]
        assert (counts["files"], counts["bytes"]) == (1, len(content)), counts
    assert_ended_clean(driver, repo, control)


def test_full_archive(driver, api, make_repo, borg_control, workdir, full):
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    op = restore_check(full_archive=True)
    course = full.rsplit("-", 1)[1]
    if course == "success":
        # Borg has written every file, and the check has not yet removed them.
        control = borg_control(repo, op.borg_command, hold_at_end=HOLD_SECONDS)
        job_id = start(driver, op, repo)
        control.wait_until_finished()
        [restored] = restore_dirs(repo)
        assert_same_files(
            archived_files(workdir / "src"), files(restored), "restore directory"
        )
        [borg] = control.recorded_pids()
        os.kill(borg, signal.SIGTERM)  # ends the wait: Borg exits with 0
        finished = api.wait_for_end(job_id)
        expected = "completed"
    else:
        exit_code, expected = {
            "warning": (1, "completed_with_warnings"),
            "failure": (2, "failed"),
        }[course]
        control = borg_control(repo, op.borg_command, exit_code=exit_code)
        finished = run(driver, api, op, repo)
        assert control.pids(), "the server ran no `extract`"
    assert finished["status"] == expected, finished
    assert_ended_clean(driver, repo, control)


def test_cancel(driver, api, make_repo, borg_control, workdir, cancelled):
    """The cancel while Borg extracts, or while it lists the probe paths
    afterwards: a cancelled check has verified nothing and leaves none of the
    files it had restored."""
    _, mode, window = cancelled.split("-")
    repo = make_repo()
    probes, _named = probe_tree(workdir)
    make_archives(driver, api, repo, 1)
    if mode == "probe_paths":
        op = restore_check(probes)
    else:
        op = restore_check(full_archive=mode == "full_archive")

    if window == "cancel_listing":
        job_id, control = start_until_listing(
            driver, repo, op, borg_control, hold=HOLD_SECONDS
        )
    else:
        control = borg_control(repo, op.borg_command, hold=HOLD_SECONDS)
        job_id = start(driver, op, repo)
    control.wait_until_held()
    [restored] = restore_dirs(repo)
    if window == "cancel_listing":
        assert any(restored.rglob("*")), "the listing ran before the extract"

    assert cancel(api, op, job_id) == 200
    ended = api.wait_for_status(job_id, "cancelled", timeout=CANCEL_TIMEOUT)
    assert "probe_verification" not in (ended["result"] or {}), ended
    assert_processes_gone(control, remote=False)
    assert restore_dirs(repo) == []
    if window == "cancel_extract":
        # The canary's second location is not tried after a cancel.
        assert len(control.recorded_pids()) == 1
    assert_left_clean(driver, api, repo, control, op, job_id, 1)
    assert api.operation(job_id)["status"] == "cancelled"
