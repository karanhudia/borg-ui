"""The application's data directory stays reserved when the same directory
is also reachable through a second mount, such as the host tree at /local."""

import pytest

from app.config import settings
from app.utils import local_paths
from app.utils.local_paths import (
    is_operator_metadata_path_allowed,
    is_operator_source_allowed,
    is_restore_destination_allowed,
    other_paths_to,
)

# A container with a named volume at /data and the host's root at /local.
NAMED_VOLUME = """\
1525 1202 0:153 / / rw,relatime master:412 - overlay overlay rw,lowerdir=/l
1530 1525 0:157 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
1541 1525 8:1 /var/lib/docker/volumes/borg_borg_data/_data /data rw,relatime master:1 - ext4 /dev/sda1 rw
1542 1525 8:1 / /local rw,relatime master:1 - ext4 /dev/sda1 rw
1543 1525 8:1 /etc/localtime /etc/localtime ro,relatime master:1 - ext4 /dev/sda1 rw
"""


@pytest.mark.unit
def test_a_named_volume_is_found_under_the_host_root():
    assert other_paths_to("/data", NAMED_VOLUME) == [
        "/local/var/lib/docker/volumes/borg_borg_data/_data"
    ]
    assert other_paths_to("/data/ssh_keys", NAMED_VOLUME) == [
        "/local/var/lib/docker/volumes/borg_borg_data/_data/ssh_keys"
    ]


@pytest.mark.unit
def test_a_bind_mount_is_found_under_a_mounted_subtree():
    mounts = (
        "40 30 8:17 /docker/borg-ui/data /data rw - ext4 /dev/sdb1 rw\n"
        "41 30 8:17 /docker /local rw - ext4 /dev/sdb1 rw\n"
        "42 30 8:17 /media /local/media ro - ext4 /dev/sdb1 rw\n"
    )
    assert other_paths_to("/data", mounts) == ["/local/borg-ui/data"]


@pytest.mark.unit
def test_other_filesystems_and_other_subtrees_hold_no_second_path():
    mounts = (
        "40 30 8:17 /docker/borg-ui/data /data rw - ext4 /dev/sdb1 rw\n"
        "41 30 8:33 / /local rw - ext4 /dev/sdc1 rw\n"
        "42 30 8:17 /media /local/media ro - ext4 /dev/sdb1 rw\n"
        "43 30 8:17 /docker/borg-ui/database /local/db rw - ext4 /dev/sdb1 rw\n"
    )
    assert other_paths_to("/data", mounts) == []
    assert other_paths_to("/app", mounts) == []
    assert other_paths_to("/data", "") == []
    assert other_paths_to("/data", "not a mount table\n\n1 2\n") == []


@pytest.mark.unit
def test_the_mount_on_top_counts_and_names_are_unescaped():
    mounts = (
        "40 30 8:17 /old /data rw - ext4 /dev/sdb1 rw\n"
        "41 30 8:17 /my\\040data /data rw - ext4 /dev/sdb1 rw\n"
        "42 30 8:17 / /local/disk\\040one rw - ext4 /dev/sdb1 rw\n"
    )
    assert other_paths_to("/data", mounts) == ["/local/disk one/my data"]


@pytest.mark.unit
def test_a_second_path_hidden_by_another_mount_is_not_reserved():
    data = "40 30 8:17 /srv/data /data rw - ext4 /dev/sdb1 rw\n"
    host = "41 30 8:17 / /local rw - ext4 /dev/sdb1 rw\n"
    over = "42 41 8:33 / /local/srv/data rw - ext4 /dev/sdc1 rw\n"
    assert other_paths_to("/data", data + host + over) == []
    # The host tree mounted over it again shows the directory again.
    assert other_paths_to("/data", data + host + over + host) == ["/local/srv/data"]


@pytest.fixture
def second_mount(tmp_path, monkeypatch):
    """`data` is mounted from the tree that is also mounted at `local`."""
    data = tmp_path / "data"
    local = tmp_path / "local"
    host_view = local / "srv/borg-ui/data"
    for folder in (data, host_view, local / "home/user"):
        folder.mkdir(parents=True)
    table = tmp_path / "mountinfo"
    table.write_text(
        f"40 30 8:17 /srv/borg-ui/data {data} rw - ext4 /dev/sdb1 rw\n"
        f"41 30 8:17 / {local} rw - ext4 /dev/sdb1 rw\n"
    )
    monkeypatch.setattr(settings, "data_dir", str(data))
    monkeypatch.setattr(settings, "local_mount_points", str(local))
    monkeypatch.setattr(local_paths, "_MOUNT_TABLE", str(table))
    return local


@pytest.mark.unit
@pytest.mark.parametrize(
    "path", ["srv/borg-ui/data", "srv/borg-ui/data/ssh_keys", "srv/borg-ui", "srv", ""]
)
def test_operators_cannot_take_the_data_directory_through_the_other_path(
    second_mount, path
):
    target = str(second_mount / path).rstrip("/")
    assert not is_operator_source_allowed(target)
    assert not is_operator_metadata_path_allowed(target)
    assert not is_restore_destination_allowed(target, restore_layout="contents_only")


@pytest.mark.unit
def test_restoring_to_the_original_location_cannot_land_in_it(second_mount):
    assert not is_restore_destination_allowed(
        str(second_mount), paths=["srv/borg-ui/data/.secret_key"]
    )
    assert is_restore_destination_allowed(
        str(second_mount), paths=["home/user/notes.txt"]
    )


@pytest.mark.unit
def test_the_rest_of_the_mount_stays_usable(second_mount):
    target = str(second_mount / "home/user")
    assert is_operator_source_allowed(target)
    assert is_operator_metadata_path_allowed(target)
    assert is_restore_destination_allowed(target, restore_layout="contents_only")
    assert is_operator_source_allowed(str(second_mount / "srv/borg-ui/database"))


@pytest.mark.unit
def test_without_a_mount_table_the_path_check_still_holds(tmp_path, monkeypatch):
    data = tmp_path / "data"
    local = tmp_path / "local"
    data.mkdir()
    (local / "home").mkdir(parents=True)
    monkeypatch.setattr(settings, "data_dir", str(data))
    monkeypatch.setattr(settings, "local_mount_points", f"{local},{tmp_path}")
    monkeypatch.setattr(local_paths, "_MOUNT_TABLE", str(tmp_path / "missing"))
    assert not is_operator_source_allowed(str(data))
    assert not is_operator_source_allowed(str(tmp_path))
    assert is_operator_source_allowed(str(local / "home"))


@pytest.mark.unit
def test_administrators_restore_as_before(second_mount):
    """They are not confined to the mount points, and a restore over a whole
    host mount must keep working; the directory's own path stays refused."""
    for target in (second_mount, second_mount / "srv/borg-ui/data"):
        assert is_restore_destination_allowed(
            str(target), restore_layout="contents_only", confine_to_mounts=False
        )
    assert not is_restore_destination_allowed(
        settings.data_dir, restore_layout="contents_only", confine_to_mounts=False
    )


@pytest.mark.unit
@pytest.mark.parametrize("structured", [False, True])
def test_a_plan_refuses_it_from_an_operator_and_takes_it_from_an_admin(
    test_client,
    test_db,
    operator_user,
    operator_headers,
    admin_headers,
    second_mount,
    structured,
):
    from tests.unit.test_operator_path_confinement import (
        _create_repo,
        grant_operator,
        plan_payload,
    )

    repo = _create_repo(test_db, "Own repository", "/inert/repository")
    grant_operator(test_db, operator_user, repo)
    payload = plan_payload(
        repo.id, second_mount / "srv/borg-ui/data", structured=structured
    )

    refused = test_client.post(
        "/api/backup-plans/", json=payload, headers=operator_headers
    )
    assert refused.status_code == 403, refused.text
    assert (
        refused.json()["detail"]["key"] == "backend.errors.filesystem.permissionDenied"
    )

    accepted = test_client.post(
        "/api/backup-plans/", json=payload, headers=admin_headers
    )
    assert accepted.status_code == 201, accepted.text


# From a running container (Docker 28, named volume at /data, the host's root
# bound at /local): the host mounts its Docker directory separately, and the
# recursive bind shows the container's own volume mount once more.
RECORDED = """\
257 177 0:71 / / rw,relatime master:60 - overlay overlay rw,lowerdir=/l
266 257 254:1 /docker/volumes/borg_data/_data /data rw,relatime master:1 - ext4 /dev/vda1 rw,discard
267 257 0:26 / /local ro,relatime - overlay overlay rw,lowerdir=/,upperdir=/run/rootfs.upper
299 298 254:1 / /local/var/lib ro,relatime - ext4 /dev/vda1 rw,discard
300 299 254:1 /docker /local/var/lib/docker ro,relatime master:1 - ext4 /dev/vda1 rw,discard
313 305 254:1 /docker/volumes/borg_data/_data /local/var/lib/docker/rootfs/overlayfs/db30/data ro,relatime master:1 - ext4 /dev/vda1 rw,discard
330 257 254:1 /docker/containers/db30/hostname /etc/hostname rw,relatime - ext4 /dev/vda1 rw,discard
"""


@pytest.mark.unit
def test_a_recorded_mount_table():
    assert other_paths_to("/data", RECORDED) == [
        "/local/var/lib/docker/volumes/borg_data/_data",
        "/local/var/lib/docker/rootfs/overlayfs/db30/data",
    ]
    assert other_paths_to("/app", RECORDED) == []


@pytest.mark.unit
def test_a_volume_mounted_inside_the_data_directory_counts_too():
    """The database on a volume of its own below a bind-mounted /data."""
    mounts = (
        "40 30 8:1 /home/dev/borg-ui/.local-data /data rw - ext4 /dev/sda1 rw\n"
        "41 40 8:1 /var/lib/docker/volumes/db/_data /data/db rw - ext4 /dev/sda1 rw\n"
        "42 30 8:1 / /local rw - ext4 /dev/sda1 rw\n"
    )
    assert other_paths_to("/data", mounts) == [
        "/local/home/dev/borg-ui/.local-data",
        "/local/var/lib/docker/volumes/db/_data",
    ]


@pytest.mark.unit
def test_a_part_of_the_data_directory_mounted_on_its_own_counts_too():
    mounts = (
        "40 30 8:17 /srv/borg/data /data rw - ext4 /dev/sdb1 rw\n"
        "41 30 8:17 /srv/borg/data/ssh_keys /local/keys rw - ext4 /dev/sdb1 rw\n"
        "42 30 8:17 /srv/borg/database /local/db rw - ext4 /dev/sdb1 rw\n"
    )
    assert other_paths_to("/data", mounts) == ["/local/keys"]


@pytest.mark.unit
def test_those_paths_are_refused_for_operators(tmp_path, monkeypatch):
    data = tmp_path / "data"
    local = tmp_path / "local"
    for folder in (data / "db", local / "keys", local / "volumes/db", local / "home"):
        folder.mkdir(parents=True)
    table = tmp_path / "mountinfo"
    table.write_text(
        f"40 30 8:17 /srv/borg/data {data} rw - ext4 /dev/sdb1 rw\n"
        f"41 40 8:1 /volumes/db {data}/db rw - ext4 /dev/sda1 rw\n"
        f"42 30 8:17 /srv/borg/data/ssh_keys {local}/keys rw - ext4 /dev/sdb1 rw\n"
        f"43 30 8:1 / {local} rw - ext4 /dev/sda1 rw\n"
    )
    monkeypatch.setattr(settings, "data_dir", str(data))
    monkeypatch.setattr(settings, "local_mount_points", str(local))
    monkeypatch.setattr(local_paths, "_MOUNT_TABLE", str(table))
    for target in (local / "keys", local / "volumes/db", local / "volumes", local):
        assert not is_operator_source_allowed(str(target))
        assert not is_restore_destination_allowed(
            str(target), restore_layout="contents_only"
        )
    assert is_operator_source_allowed(str(local / "home"))


@pytest.mark.unit
def test_two_exports_of_one_share_are_not_each_other():
    """Same device, both mounted from their own "/": told apart by source."""
    mounts = (
        "40 30 0:52 / /data rw - nfs4 nas:/volume1/borg-ui rw\n"
        "41 30 0:52 / /local rw - nfs4 nas:/volume1/media rw\n"
    )
    assert other_paths_to("/data", mounts) == []


@pytest.mark.unit
def test_inside_the_reserved_directories(second_mount):
    from app.utils.local_paths import is_inside_reserved_dir

    assert is_inside_reserved_dir(settings.data_dir)
    assert is_inside_reserved_dir(str(second_mount / "srv/borg-ui/data"))
    assert is_inside_reserved_dir(str(second_mount / "srv/borg-ui/data/.secret_key"))
    assert not is_inside_reserved_dir(str(second_mount / "srv/borg-ui"))
    assert not is_inside_reserved_dir(str(second_mount))
    assert not is_inside_reserved_dir(str(second_mount / "home/user"))


@pytest.mark.unit
def test_borg_file_options_cannot_name_a_file_in_it(second_mount):
    from app.utils.borg_flags import parse_borg_flags

    inside = second_mount / "srv/borg-ui/data/.secret_key"
    with pytest.raises(ValueError):
        parse_borg_flags(f"--patterns-from={inside}", "create")
    elsewhere = second_mount / "home/user/patterns.lst"
    assert parse_borg_flags(f"--patterns-from={elsewhere}", "create")


@pytest.mark.unit
def test_operators_cannot_browse_or_create_folders_in_it(
    test_client, operator_user, operator_headers, admin_headers, second_mount
):
    inside = str(second_mount / "srv/borg-ui/data")

    def browse(path, headers):
        return test_client.get(
            "/api/filesystem/browse", params={"path": path}, headers=headers
        )

    assert browse(inside, operator_headers).status_code == 403
    assert browse(inside, admin_headers).status_code == 200
    assert browse(str(second_mount / "home"), operator_headers).status_code == 200
    assert (
        browse(str(second_mount / "srv/borg-ui"), operator_headers).status_code == 200
    )

    created = test_client.post(
        "/api/filesystem/create-folder",
        json={"path": inside, "folder_name": "planted"},
        headers=operator_headers,
    )
    assert created.status_code == 403, created.text
    assert not (second_mount / "srv/borg-ui/data/planted").exists()
