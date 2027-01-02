"""GHSA-76cj: a non-admin's restore destination is checked again when the
restore starts, and Borg starts in the directory that was checked."""

import asyncio
import os
import sys

import pytest

from app.config import settings
from app.utils import local_paths
from app.utils.local_paths import open_restore_destination


@pytest.fixture
def tree(tmp_path, monkeypatch):
    mount, outside, data = (tmp_path / n for n in ("mount", "outside", "data"))
    for directory in (mount, outside, data):
        directory.mkdir()
    monkeypatch.setattr(settings, "data_dir", str(data))
    monkeypatch.setattr(
        local_paths, "local_mount_roots", lambda: [str(mount.resolve())]
    )
    return mount, outside


@pytest.mark.unit
def test_opens_the_destination_and_creates_what_is_missing(tree):
    mount, _ = tree
    fd = open_restore_destination(str(mount / "a" / "b"))
    try:
        assert os.fstat(fd).st_ino == (mount / "a" / "b").stat().st_ino
    finally:
        os.close(fd)


@pytest.mark.unit
def test_a_link_out_of_the_mounts_is_refused(tree):
    mount, outside = tree
    (mount / "link").symlink_to(outside)
    assert open_restore_destination(str(mount / "link")) is None
    assert open_restore_destination(str(mount / "link" / "new")) is None
    assert list(outside.iterdir()) == []


@pytest.mark.unit
@pytest.mark.parametrize("below", ["", "new"])
def test_a_directory_swapped_for_a_link_after_the_check_is_not_followed(
    tree, monkeypatch, below
):
    mount, outside = tree
    destination = mount / "dest"
    destination.mkdir()
    check = local_paths.is_restore_destination_allowed

    def check_then_swap(*args, **kwargs):
        allowed = check(*args, **kwargs)
        destination.rmdir()
        destination.symlink_to(outside)
        return allowed

    monkeypatch.setattr(local_paths, "is_restore_destination_allowed", check_then_swap)
    with pytest.raises(OSError):
        open_restore_destination(str(destination / below))
    assert list(outside.iterdir()) == []


@pytest.mark.unit
@pytest.mark.skipif(
    not hasattr(os, "O_PATH") or os.geteuid() == 0, reason="needs Linux, not root"
)
def test_a_folder_on_the_way_need_not_be_listable(tree):
    mount, _ = tree
    (mount / "a" / "b").mkdir(parents=True)
    (mount / "a").chmod(0o311)
    try:
        os.close(open_restore_destination(str(mount / "a" / "b")))
    finally:
        (mount / "a").chmod(0o755)


@pytest.mark.unit
def test_an_owner_that_cannot_be_set_does_not_stop_the_restore(tree, monkeypatch):
    mount, _ = tree
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def refuse(*args, **kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(os, "chown", refuse)
    os.close(open_restore_destination(str(mount / "new")))
    assert (mount / "new").is_dir()


@pytest.mark.unit
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc")
@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_a_process_starts_in_the_opened_directory_after_a_swap(tree, loop):
    mount, outside = tree
    destination = mount / "dest"
    fd = open_restore_destination(str(destination))
    destination.rename(mount / "moved")
    destination.symlink_to(outside)

    async def write():
        process = await asyncio.create_subprocess_exec(
            "touch", "restored", cwd=f"/proc/self/fd/{fd}"
        )
        assert await process.wait() == 0

    factory = pytest.importorskip("uvloop").new_event_loop if loop == "uvloop" else None
    try:
        with asyncio.Runner(loop_factory=factory) as runner:
            runner.run(write())
    finally:
        os.close(fd)
    assert (mount / "moved" / "restored").exists()
    assert list(outside.iterdir()) == []


@pytest.mark.unit
@pytest.mark.parametrize(("role", "confined"), [("operator", True), ("admin", False)])
def test_the_request_records_whether_the_requester_is_confined(
    test_client, test_db, tree, role, confined
):
    from app.core.security import create_access_token
    from app.database.models import Operation, Repository, User

    mount, _ = tree
    user = User(
        username="requester",
        password_hash="unused",
        is_active=True,
        role=role,
        all_repositories_role="operator",
    )
    repository = Repository(
        name="r", path="/r", encryption="none", repository_type="local"
    )
    test_db.add_all([user, repository])
    test_db.commit()

    response = test_client.post(
        "/api/restore/start",
        headers={
            "X-Borg-Authorization": "Bearer "
            + create_access_token({"sub": "requester"})
        },
        json={
            "repository": "/r",
            "repository_id": repository.id,
            "archive": "a",
            "paths": [],
            "destination": str(mount),
        },
    )

    assert response.status_code == 200, response.text
    operation = test_db.get(Operation, response.json()["job_id"])
    assert operation.params["confine_to_mounts"] is confined
