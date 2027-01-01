"""Archive mounts, on both Borg majors, on a local repository and on one
reached over SSH. A mount is no job: the server starts `borg mount -f`, which
stays until the unmount.

Cases are named `<major>-mount-<course>`, e.g. `borg2-ssh-mount-archive`.
"""

from __future__ import annotations

import os
import pwd
import re
import subprocess
import time
from pathlib import Path

import pytest

from tests.borg_ops.client import Api
from tests.borg_ops.drivers import Archive
from tests.borg_ops.scenarios import (
    HOLD_SECONDS,
    OPERATIONS,
    archived_files,
    assert_processes_gone,
    assert_same_files,
    files,
    make_archives,
    run,
    stale_lock_holders,
)

CASE_AXES = {
    "read": ("mount-archive", "mount-repository"),
    "twice": ("mount-second",),
    "busy": ("mount-busy_unmount", "mount-busy_forced_unmount"),
    "failure": ("mount-failure",),
    "timeout": ("mount-timeout", "mount-timeout_repository_open"),
    "unknown": ("mount-unknown_id",),
}


def ON_SSH(major: int, **case: str) -> bool:
    """All but the one that reaches no repository."""
    return "unknown" not in case


# The server looks every five seconds whether the mount is there; a timeout of
# five gives up at the first look.
SHORT_TIMEOUT = 5


def mount_base() -> Path:
    """Where the server mounts archives: `mounts` in its data directory."""
    return Path(os.environ["BORG_OPS_E2E_DATABASE"]).with_name("mounts")


def mounts() -> dict[str, str]:
    """What is mounted there: mount point -> options."""
    found = {}
    with open("/proc/self/mounts", encoding="utf-8") as handle:
        for line in handle:
            _, point, _, options = line.split()[:4]
            point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), point)
            if mount_base() in Path(point).parents:
                found[point] = options
    return found


@pytest.fixture(autouse=True)
def no_mount_left(api: Api):
    """A case that failed leaves no mount to the next one."""
    yield
    try:
        for mount_id in listed(api):
            api.call(
                "POST",
                f"/api/mounts/borg/unmount/{mount_id}",
                params={"force": "true"},
                expected=(200, 404, 500),
            )
    finally:
        for point in mounts():
            subprocess.run(["umount", "-l", point], check=False)
        for left in mount_base().iterdir():
            left.rmdir()


@pytest.fixture
def short_mount_timeout(api: Api):
    before = api.get("/api/settings/system")["settings"]["mount_timeout"]
    api.call("PUT", "/api/settings/system", json={"mount_timeout": SHORT_TIMEOUT})
    yield
    api.call("PUT", "/api/settings/system", json={"mount_timeout": before})


def mount(api: Api, repo, fields: dict, **kwargs) -> dict:
    return api.post("/api/mounts/borg", {"repository_id": repo.id, **fields}, **kwargs)


def unmount(api: Api, mounted: dict, force: bool = False) -> None:
    answer = api.post(
        f"/api/mounts/borg/unmount/{mounted['mount_id']}",
        params={"force": str(force).lower()},
    )
    assert answer["success"] is True, answer


def listed(api: Api) -> dict[str, str]:
    """The mounts the server lists: id -> mount point."""
    return {m["mount_id"]: m["mount_point"] for m in api.get("/api/mounts")}


def assert_nothing_mounted(driver, api, repo, control, archives: int) -> None:
    """No mount, none listed, no mount directory, no process of the mount, no
    stale lock, and a repository the next operation can use."""
    assert mounts() == {}
    assert listed(api) == {}
    assert os.listdir(mount_base()) == []
    assert control.pids(), "the server ran no `mount`"
    assert_processes_gone(control)
    stale = stale_lock_holders(driver, repo)
    assert not stale, f"lock entries of ended processes left: {stale}"
    assert len(driver.list_archives(repo)) == archives
    follow_up = run(driver, api, OPERATIONS["check"], repo)
    assert follow_up["status"] == "completed", follow_up


def test_mount_read_unmount(
    driver, api, make_repo, workdir, borg_control, location, read
):
    """One of two archives, or the whole repository with both: what each
    archive holds is readable through the mount, and the unmount leaves
    nothing."""
    repo = make_repo()
    whole = read == "mount-repository"
    source = workdir / "src"
    make_archives(driver, api, repo, 1)
    first = driver.list_archives(repo)[0]
    held = {first: archived_files(source)}
    (source / "later.txt").write_text("only in the second archive\n", encoding="utf-8")
    time.sleep(1.1)  # Borg 1 archive names carry the second
    finished = run(driver, api, OPERATIONS["backup"], repo)
    assert finished["status"] == "completed", finished
    for archive in driver.list_archives(repo):
        held.setdefault(archive, archived_files(source))
    assert len(held) == 2, held.keys()
    if not whole:
        held = {first: held[first]}
    control = borg_control(repo, "mount")  # only records the processes

    mounted = mount(api, repo, {} if whole else driver.mount_fields(first))
    point = mounted["mount_point"]
    options = mounts()[point].split(",")
    assert "ro" in options, options
    # Borg UI's own user made the mount, not root.
    server_uid = pwd.getpwnam(os.environ["BORG_OPS_E2E_SERVER_USER"]).pw_uid
    assert f"user_id={server_uid}" in options, options
    assert listed(api) == {mounted["mount_id"]: point}
    single = api.get(f"/api/mounts/{mounted['mount_id']}")
    assert (single["mount_point"], single["repository_id"]) == (point, repo.id)

    found = files(Path(point))
    for archive, expected in held.items():
        below = driver.mounted_at(archive, whole)
        prefix = f"{below}/" if below else ""
        # Taken out of `found`: what no archive accounts for is left over.
        part = {
            name[len(prefix) :]: found.pop(name)
            for name in list(found)
            if name.startswith(prefix)
        }
        assert_same_files(expected, part, f"mount of {archive}")
    assert not found, f"files of no archive in the mount: {sorted(found)}"

    unmount(api, mounted)
    assert_nothing_mounted(driver, api, repo, control, 2)


def test_second_mount_of_an_archive(
    driver, api, make_repo, workdir, borg_control, location, twice
):
    """It gets a mount point of its own, and the first one's unmount leaves it
    readable."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    archive = driver.list_archives(repo)[0]
    control = borg_control(repo, "mount")
    first = mount(api, repo, driver.mount_fields(archive))
    second = mount(api, repo, driver.mount_fields(archive))
    points = {m["mount_id"]: m["mount_point"] for m in (first, second)}
    assert len(set(points.values())) == 2, points
    assert mounts().keys() == set(points.values())
    assert listed(api) == points

    unmount(api, first)
    assert mounts().keys() == {second["mount_point"]}
    assert listed(api) == {second["mount_id"]: second["mount_point"]}
    root = Path(second["mount_point"]) / driver.mounted_at(archive, False)
    assert_same_files(archived_files(workdir / "src"), files(root), "second mount")

    unmount(api, second)
    assert_nothing_mounted(driver, api, repo, control, 1)


def test_unmount_while_a_file_is_open(
    driver, api, make_repo, borg_control, location, busy
):
    """The server ends Borg first and detaches a mount that is still in use,
    with and without `force`. The reader then gets an I/O error."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    archive = driver.list_archives(repo)[0]
    control = borg_control(repo, "mount")
    mounted = mount(api, repo, driver.mount_fields(archive))
    held = next(Path(mounted["mount_point"]).rglob("file-0.txt"))
    descriptor = os.open(held, os.O_RDONLY)
    try:
        unmount(api, mounted, force=busy == "mount-busy_forced_unmount")
        assert_nothing_mounted(driver, api, repo, control, 1)
        with pytest.raises(OSError):
            os.read(descriptor, 1 << 20)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass  # its file system is gone


def test_mount_borg_refuses(driver, api, make_repo, borg_control, location, failure):
    """An archive the repository does not have: Borg ends with an error."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    control = borg_control(repo, "mount")
    missing = Archive(name="no-such-archive", ref="0" * 64)
    answer = mount(api, repo, driver.mount_fields(missing), expected=(500,))
    assert answer["detail"]["key"] == "backend.errors.mounts.failedMountArchive"
    assert "Borg mount failed" in answer["detail"]["params"]["error"], answer
    assert_nothing_mounted(driver, api, repo, control, 1)


def test_mount_that_does_not_come_up(
    driver, api, make_repo, borg_control, short_mount_timeout, location, timeout
):
    """Borg takes longer than the mount timeout: it waits at its start, or
    with the repository open and locked."""
    repo = make_repo()
    make_archives(driver, api, repo, 1)
    archive = driver.list_archives(repo)[0]
    opened = timeout == "mount-timeout_repository_open"
    hold = "hold" if opened else "hold_at_start"
    control = borg_control(repo, "mount", **{hold: HOLD_SECONDS})
    answer = mount(api, repo, driver.mount_fields(archive), expected=(500,))
    assert answer["detail"]["key"] == "backend.errors.mounts.failedMountArchive"
    assert "Mount timeout" in answer["detail"]["params"]["error"], answer
    assert control.opened_repository() == opened
    if not opened:
        # Borg never got to ssh, so there is no `borg serve` to look for.
        control.over_ssh = False
    # On Borg 1 the hold is in the `borg serve`, which notices that its client
    # has gone once its call is done: released here, as after a cancel.
    assert_processes_gone(control, remote=False)
    control.release()
    assert_nothing_mounted(driver, api, repo, control, 1)


def test_unmount_of_an_unknown_id(driver, api, unknown):
    answer = api.post("/api/mounts/borg/unmount/no-such-mount", expected=(404,))
    assert answer["detail"]["key"] == "backend.errors.mounts.mountNotFound"
