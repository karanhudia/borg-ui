from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.database.models import BackupPlan, Repository
from app.services import this_machine as tm


def _host(tmp_path: Path, *roots: str) -> Path:
    host = tmp_path / "local"
    (host / "etc").mkdir(parents=True)
    (host / "etc" / "os-release").write_text("ID=debian\n")
    for root in roots:
        (host / root).mkdir(parents=True, exist_ok=True)
    return host


@pytest.mark.unit
def test_find_host_root_needs_os_release(tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    assert (
        tm.find_host_root([str(bare)], container_root=tmp_path, in_docker=True) is None
    )


@pytest.mark.unit
def test_find_host_root_finds_mounted_host(tmp_path):
    host = _host(tmp_path)
    container = tmp_path / "container"
    container.mkdir()
    assert (
        tm.find_host_root([str(host)], container_root=container, in_docker=True) == host
    )


@pytest.mark.unit
def test_find_host_root_skips_container_root(tmp_path):
    host = _host(tmp_path)
    assert tm.find_host_root([str(host)], container_root=host, in_docker=True) is None


@pytest.mark.unit
def test_find_host_root_native_is_slash():
    assert tm.find_host_root([], in_docker=False) == Path("/")


@pytest.mark.unit
def test_in_container_sees_kubernetes_pod(monkeypatch, tmp_path):
    """Kubernetes runtimes create no /.dockerenv; the pod's environment tells."""
    monkeypatch.setattr(tm.settings, "running_in_container", None)
    monkeypatch.setattr(tm, "DOCKERENV", tmp_path / "missing")
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    assert tm.in_container() is False
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    assert tm.in_container() is True


@pytest.mark.unit
@pytest.mark.parametrize("dockerenv", [True, False])
def test_in_container_setting_overrides_detection(monkeypatch, tmp_path, dockerenv):
    marker = tmp_path / "dockerenv"
    if dockerenv:
        marker.touch()
    monkeypatch.setattr(tm, "DOCKERENV", marker)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(tm.settings, "running_in_container", None)
    assert tm.in_container() is dockerenv
    monkeypatch.setattr(tm.settings, "running_in_container", not dockerenv)
    assert tm.in_container() is (not dockerenv)


@pytest.mark.unit
def test_plan_sources_in_pod_without_host_never_takes_the_pod_for_the_host(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(tm.settings, "running_in_container", None)
    monkeypatch.setattr(tm, "DOCKERENV", tmp_path / "missing")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr(tm.settings, "local_mount_points", str(tmp_path / "local"))
    monkeypatch.setattr(tm.settings, "data_dir", str(tmp_path / "data"))
    sources, _, _, in_data_volume = tm.plan_sources()
    assert sources == [str(tmp_path / "data" / "self-backup")]
    assert in_data_volume is True


@pytest.mark.unit
def test_snapshot_location_host_and_fallback(tmp_path):
    host = _host(tmp_path)
    data = tmp_path / "data"
    assert tm.snapshot_location(host, data) == (host / "var/backups/borg-ui", False)
    assert tm.snapshot_location(None, data) == (data / "this-machine", True)


@pytest.mark.unit
def test_source_directories_only_existing_roots(tmp_path):
    host = _host(tmp_path, "home", "var/lib/docker/volumes")
    assert tm.source_directories(host) == [
        str(host / "etc"),
        str(host / "home"),
        str(host / "var/lib/docker/volumes"),
    ]


@pytest.mark.unit
def test_excludes_cover_live_database_and_repo(tmp_path):
    host = _host(tmp_path)
    repo = host / "var/backups/borg-ui"
    excludes = tm.exclude_patterns(host, repo, tmp_path / "data")
    for pattern in ("**/borg.db", "**/borg.db-wal", "**/borg.db-shm", "**/.cache"):
        assert pattern in excludes
    assert str(repo) in excludes
    assert str(host / "var/lib/docker/overlay2") in excludes


@pytest.mark.unit
def test_compact_due():
    now = datetime(2026, 11, 20, 12, 0)
    assert tm.compact_due(None, now - timedelta(hours=1), now) is True
    assert tm.compact_due(tm.THIS_MACHINE_ROLE, None, now) is True
    assert tm.compact_due(tm.THIS_MACHINE_ROLE, now - timedelta(hours=2), now) is False
    assert tm.compact_due(tm.THIS_MACHINE_ROLE, now - timedelta(hours=25), now) is True


@pytest.mark.unit
def test_estimate_size_counts_and_excludes(tmp_path):
    root = tmp_path / "src"
    (root / "keep").mkdir(parents=True)
    (root / "keep" / "a").write_bytes(b"x" * 100)
    (root / ".cache").mkdir()
    (root / ".cache" / "b").write_bytes(b"x" * 1000)
    estimate = tm.estimate_size([str(root)], ["**/.cache"])
    assert estimate.bytes == 100 and estimate.complete is True


def _patches():
    return (
        patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch("app.api.repositories.mqtt_service.sync_state_with_db"),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_creates_flagged_plan_and_repo(test_db, admin_user, tmp_path):
    host = _host(tmp_path, "home")
    init, mqtt = _patches()
    with init, mqtt, patch.object(tm, "_host_root", return_value=host):
        result = await tm.setup_this_machine(test_db, admin_user)

    plan = test_db.get(BackupPlan, result.plan_id)
    assert plan.name == "This machine" and plan.system_role == "this_machine"
    assert plan.cron_expression == "0 * * * *" and plan.schedule_enabled
    assert (
        plan.prune_keep_hourly,
        plan.prune_keep_daily,
        plan.prune_keep_weekly,
        plan.prune_keep_monthly,
        plan.prune_keep_yearly,
    ) == (24, 7, 4, 6, 0)
    assert plan.run_prune_after and plan.run_compact_after
    repo = test_db.get(Repository, result.repository_id)
    assert repo.name == "This machine (local)" and repo.system_role == "this_machine"
    assert repo.path == str(host / "var/backups/borg-ui")
    assert repo.encryption == "repokey-blake2"
    assert repo.restore_check_cron_expression == "0 4 * * 0"
    assert result.in_data_volume is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_is_idempotent(test_db, admin_user, tmp_path):
    host = _host(tmp_path)
    init, mqtt = _patches()
    with init, mqtt, patch.object(tm, "_host_root", return_value=host):
        first = await tm.setup_this_machine(test_db, admin_user)
        second = await tm.setup_this_machine(test_db, admin_user)
    assert (first.plan_id, first.repository_id) == (
        second.plan_id,
        second.repository_id,
    )
    assert (first.created_plan, first.created_repository) == (True, True)
    assert (second.created_plan, second.created_repository) == (False, False)
    assert test_db.query(BackupPlan).count() == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_reports_only_what_it_made(test_db, admin_user, tmp_path):
    host = _host(tmp_path)
    init, mqtt = _patches()
    with init, mqtt, patch.object(tm, "_host_root", return_value=host):
        first = await tm.setup_this_machine(test_db, admin_user)
        test_db.delete(test_db.get(BackupPlan, first.plan_id))
        test_db.commit()
        again = await tm.setup_this_machine(test_db, admin_user)
    assert again.repository_id == first.repository_id
    assert (again.created_plan, again.created_repository) == (True, False)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_without_host_root_uses_data_volume(
    test_db, admin_user, tmp_path, monkeypatch
):
    monkeypatch.setattr(tm.settings, "data_dir", str(tmp_path / "data"))
    init, mqtt = _patches()
    with init, mqtt, patch.object(tm, "_host_root", return_value=None):
        result = await tm.setup_this_machine(test_db, admin_user)
    assert result.in_data_volume is True
    repo = test_db.get(Repository, result.repository_id)
    assert repo.path == str(tmp_path / "data" / "this-machine")


@pytest.mark.unit
def test_setup_route_requires_admin(test_client, operator_headers):
    assert (
        test_client.post(
            "/api/this-machine/setup", headers=operator_headers
        ).status_code
        == 403
    )
    assert (
        test_client.get(
            "/api/this-machine/estimate", headers=operator_headers
        ).status_code
        == 403
    )


@pytest.mark.unit
def test_status_route_reports_not_configured(test_client, admin_headers):
    body = test_client.get("/api/this-machine", headers=admin_headers).json()
    assert body["configured"] is False and body["plan_id"] is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_refuses_existing_repo_the_new_passphrase_cannot_open(
    test_db, admin_user, tmp_path
):
    """A retry after a half-finished setup finds the repository already on
    disk. The fresh passphrase cannot open it, so no row may store it."""
    host = _host(tmp_path)
    init = patch(
        "app.api.repositories.initialize_borg_repository",
        new=AsyncMock(return_value={"success": True, "already_existed": True}),
    )
    verify = patch(
        "app.api.repositories.verify_existing_repository",
        new=AsyncMock(
            return_value={
                "success": False,
                "stderr": "passphrase supplied is incorrect",
            }
        ),
    )
    with init, verify, patch.object(tm, "_host_root", return_value=host):
        with pytest.raises(Exception):
            await tm.setup_this_machine(test_db, admin_user)
    assert test_db.query(Repository).count() == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_keeps_existing_repo_the_passphrase_opens(
    test_db, admin_user, tmp_path
):
    host = _host(tmp_path)
    init = patch(
        "app.api.repositories.initialize_borg_repository",
        new=AsyncMock(return_value={"success": True, "already_existed": True}),
    )
    verify = patch(
        "app.api.repositories.verify_existing_repository",
        new=AsyncMock(return_value={"success": True, "info": {}}),
    )
    mqtt = patch("app.api.repositories.mqtt_service.sync_state_with_db")
    with init, verify, mqtt, patch.object(tm, "_host_root", return_value=host):
        result = await tm.setup_this_machine(test_db, admin_user)
    assert test_db.get(Repository, result.repository_id) is not None


def _left_behind(path: Path) -> None:
    """What removing a repository from Borg UI leaves on disk."""
    (path / "data").mkdir(parents=True)
    (path / "config").write_text("[repository]\n")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_again_after_removing_plan_and_repository(
    test_db, admin_user, tmp_path
):
    """#1717: the removed repository's folder stays and its passphrase is
    gone, so setting up again must not try to open it."""
    host = _host(tmp_path)
    default = host / "var/backups/borg-ui"
    init, mqtt = _patches()
    with init as init_mock, mqtt, patch.object(tm, "_host_root", return_value=host):
        first = await tm.setup_this_machine(test_db, admin_user)
        _left_behind(default)
        test_db.delete(test_db.get(BackupPlan, first.plan_id))
        test_db.delete(test_db.get(Repository, first.repository_id))
        test_db.commit()
        again = await tm.setup_this_machine(test_db, admin_user)

    assert (again.created_plan, again.created_repository) == (True, True)
    repo = test_db.get(Repository, again.repository_id)
    assert repo.path == str(host / "var/backups/borg-ui-2")
    assert init_mock.await_args.args[0] == repo.path
    assert (default / "config").read_text() == "[repository]\n"


@pytest.mark.unit
def test_free_snapshot_location_reuses_an_empty_default_folder(test_db, tmp_path):
    host = _host(tmp_path, "var/backups/borg-ui")
    assert tm.free_snapshot_location(test_db, host, tmp_path / "data") == (
        host / "var/backups/borg-ui",
        False,
    )


@pytest.mark.unit
def test_free_snapshot_location_skips_folders_borg_ui_records(test_db, tmp_path):
    host = _host(tmp_path)
    _left_behind(host / "var/backups/borg-ui")
    test_db.add(
        Repository(
            name="Someone's repository",
            path=str(host / "var/backups/borg-ui-2"),
            encryption="none",
            repository_type="local",
            mode="full",
        )
    )
    test_db.commit()
    assert tm.free_snapshot_location(test_db, host, tmp_path / "data") == (
        host / "var/backups/borg-ui-3",
        False,
    )


@pytest.mark.unit
def test_free_snapshot_location_falls_back_to_the_data_volume(
    test_db, tmp_path, monkeypatch
):
    """An existing default folder can be writable under a parent that is not
    (prepared at start-up under root-owned /var/backups)."""
    host = _host(tmp_path)
    default = host / "var/backups/borg-ui"
    _left_behind(default)
    monkeypatch.setattr(tm, "_writable", lambda path: path == default)
    data = tmp_path / "data"
    assert tm.free_snapshot_location(test_db, host, data) == (
        data / "this-machine",
        True,
    )
    # A taken folder is never handed back, there either.
    _left_behind(data / "this-machine")
    assert tm.free_snapshot_location(test_db, host, data) == (
        data / "this-machine-2",
        True,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_in_data_volume_excludes_the_old_and_new_folders(
    test_db, admin_user, tmp_path, monkeypatch
):
    import json

    from tests.unit.test_this_machine_review_fixes import _borg_fm_excluded

    data = tmp_path / "data"
    monkeypatch.setattr(tm.settings, "data_dir", str(data))
    _left_behind(data / "this-machine")
    _left_behind(data / "this-machine-2")
    host = _host(tmp_path)
    monkeypatch.setattr(
        tm, "snapshot_location", lambda *_: (data / "this-machine", True)
    )
    init, mqtt = _patches()
    with init, mqtt, patch.object(tm, "_host_root", return_value=host):
        result = await tm.setup_this_machine(test_db, admin_user)

    repo = test_db.get(Repository, result.repository_id)
    assert repo.path == str(data / "this-machine-3")
    assert result.in_data_volume is True
    excludes = json.loads(test_db.get(BackupPlan, result.plan_id).exclude_patterns)
    assert repo.path in excludes
    # The host sees the data volume under docker/volumes at a path we cannot
    # predict: every folder setup made there, old or new, stays out.
    volume = host / "var/lib/docker/volumes/borg_data/_data"
    for name in ("this-machine", "this-machine-2", "this-machine-3"):
        assert _borg_fm_excluded(str(volume / name / "data"), excludes)
    for name in ("this-machine-notes", "this-machine-7"):
        assert not _borg_fm_excluded(str(host / "home/alex" / name), excludes)


@pytest.mark.unit
def test_data_volume_excludes_cover_numbered_folders_of_any_length(tmp_path):
    data = tmp_path / "data"
    for name in ("this-machine", "this-machine-2", "this-machine-100", "other"):
        (data / name).mkdir(parents=True)
    assert tm.data_volume_excludes(data / "this-machine-101") == [
        "**/this-machine",
        "**/this-machine-100",
        "**/this-machine-2",
        "**/this-machine-101",
    ]


@pytest.mark.unit
def test_free_snapshot_location_stops_when_no_folder_can_be_used(
    test_db, tmp_path, monkeypatch
):
    """Folders that cannot be read count as taken; the search ends with an
    error instead of running on."""
    monkeypatch.setattr(tm, "_folder_taken", lambda *_: True)
    with pytest.raises(tm.HTTPException) as raised:
        tm.free_snapshot_location(test_db, _host(tmp_path), tmp_path / "data")
    assert raised.value.status_code == 409


@pytest.mark.unit
def test_data_volume_excludes_when_the_folder_cannot_be_listed(tmp_path, monkeypatch):
    """A data folder that can be entered but not listed still has its old
    numbered folders excluded."""
    data = tmp_path / "data"
    for name in ("this-machine", "this-machine-2", "this-machine-100"):
        (data / name).mkdir(parents=True)

    real_scandir = tm.os.scandir

    def unlistable(path):
        if Path(path) == data:
            raise PermissionError("cannot list")
        return real_scandir(path)

    monkeypatch.setattr(tm.os, "scandir", unlistable)
    assert tm.data_volume_excludes(data / "this-machine-3") == [
        "**/this-machine",
        "**/this-machine-2",
        "**/this-machine-100",
        "**/this-machine-3",
    ]


@pytest.mark.unit
def test_free_snapshot_location_passes_over_an_unwritable_numbered_folder(
    test_db, tmp_path, monkeypatch
):
    """An empty borg-ui-2 that cannot be written does not push setup into the
    data volume while borg-ui-3 can be made."""
    host = _host(tmp_path)
    default = host / "var/backups/borg-ui"
    _left_behind(default)
    blocked = default.with_name("borg-ui-2")
    blocked.mkdir()
    monkeypatch.setattr(tm, "_writable", lambda path: path != blocked)
    assert tm.free_snapshot_location(test_db, host, tmp_path / "data") == (
        default.with_name("borg-ui-3"),
        False,
    )
