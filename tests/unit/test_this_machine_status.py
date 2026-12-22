"""Status, nudge and re-point for the "This machine" dashboard card (phase 2)."""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.database.models import (
    Archive,
    BackupPlan,
    BackupPlanRepository,
    BackupPlanRun,
    BackupPlanRunRepository,
    Operation,
    RcloneRemote,
    Repository,
    RepositoryStorage,
    SystemSettings,
    UserRepositoryPermission,
)
from app.services import this_machine as tm
from app.services import this_machine_status as tms
from app.services.self_backup import WARNING_PREFIX

NOW = datetime(2026, 11, 28, 12, 0)


def _host(tmp_path: Path) -> Path:
    host = tmp_path / "local"
    for root in ("etc", "home", "var/backups/borg-ui"):
        (host / root).mkdir(parents=True, exist_ok=True)
    (host / "etc/os-release").write_text("ID=debian\n")
    (host / "var/backups/borg-ui/config").write_text("[repository]\n")
    return host


def _system(test_db, host: Path) -> tuple[BackupPlan, Repository]:
    repo = Repository(
        name=tm.REPOSITORY_NAME,
        path=str(host / "var/backups/borg-ui"),
        encryption="repokey-blake2",
        repository_type="local",
        mode="full",
        system_role=tm.THIS_MACHINE_ROLE,
        total_size_bytes=4_200_000_000,
        last_backup=NOW - timedelta(minutes=20),
    )
    plan = BackupPlan(
        name=tm.PLAN_NAME,
        system_role=tm.THIS_MACHINE_ROLE,
        source_directories=json.dumps([str(host / "etc"), str(host / "home")]),
        exclude_patterns=json.dumps([]),
        next_run=NOW + timedelta(minutes=40),
    )
    test_db.add_all([repo, plan])
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=repo.id, execution_order=1
        )
    )
    test_db.commit()
    return plan, repo


def _run(test_db, plan, status, error=None, log=None, repo=None):
    run = BackupPlanRun(
        backup_plan_id=plan.id,
        trigger="schedule",
        status=status,
        error_message=error,
        started_at=NOW - timedelta(minutes=30),
        completed_at=None if status == "running" else NOW - timedelta(minutes=20),
    )
    test_db.add(run)
    test_db.commit()
    if log is not None:
        op = Operation(
            repository_id=repo.id,
            kind="backup",
            category="backup",
            status="completed_with_warnings",
            run_id="r-1",
            log_file_path=str(log),
        )
        test_db.add(op)
        test_db.commit()
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=repo.id,
                backup_operation_id=op.id,
                status="completed_with_warnings",
            )
        )
        test_db.commit()
    return run


@pytest.fixture
def host(tmp_path, monkeypatch):
    host = _host(tmp_path)
    monkeypatch.setattr(tm, "_host_root", lambda: host)
    monkeypatch.setattr(tm, "has_read_all", lambda _root: True)
    return host


@pytest.mark.unit
def test_not_set_up(test_db, host):
    status = tms.build_status(test_db, now=NOW)
    assert status["configured"] is False
    assert status["state"] == "not_set_up"
    assert status["timeline"] == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "run_status, error, expected",
    [
        ("running", None, "running"),
        ("failed", "boom", "failed"),
        ("partial", "one failed", "failed"),
        ("completed_with_warnings", "w", "warning"),
        ("completed", None, "protected"),
    ],
)
def test_state_follows_the_last_run(test_db, host, run_status, error, expected):
    plan, _ = _system(test_db, host)
    _run(test_db, plan, run_status, error)
    assert tms.build_status(test_db, now=NOW)["state"] == expected


@pytest.mark.unit
def test_missing_read_all_is_a_warning(test_db, host, monkeypatch):
    plan, _ = _system(test_db, host)
    _run(test_db, plan, "completed")
    monkeypatch.setattr(tm, "has_read_all", lambda _root: False)
    status = tms.build_status(test_db, now=NOW)
    assert status["state"] == "warning"
    assert status["read_all_access"] is False


@pytest.mark.unit
def test_skipped_runs_do_not_hide_the_last_real_run(test_db, host):
    plan, _ = _system(test_db, host)
    _run(test_db, plan, "failed", "boom")
    _run(test_db, plan, "skipped")
    assert tms.build_status(test_db, now=NOW)["state"] == "failed"


@pytest.mark.unit
def test_status_fields(test_db, host):
    plan, repo = _system(test_db, host)
    _run(test_db, plan, "completed")
    for i in range(50):
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id=f"{i:064d}",
                name=f"this-machine-{i}",
                series="this-machine",
                start=NOW - timedelta(hours=50 - i),
                deduplicated_size=i * 1000,
            )
        )
    test_db.add(
        Operation(
            repository_id=repo.id,
            kind="restore_check",
            category="maintenance",
            status="completed",
            run_id="rc",
            completed_at=NOW - timedelta(days=2),
        )
    )
    test_db.commit()
    status = tms.build_status(test_db, now=NOW)
    assert status["configured"] is True
    assert status["plan_id"] == plan.id and status["repository_id"] == repo.id
    assert status["last_snapshot_at"] == repo.last_backup
    assert status["next_snapshot_at"] == plan.next_run
    assert status["space_used_bytes"] == 4_200_000_000
    assert status["last_restore_check"] == {
        "status": "completed",
        "finished_at": NOW - timedelta(days=2),
    }
    assert len(status["timeline"]) == 48
    assert status["timeline"][-1]["name"] == "this-machine-49"
    assert status["timeline"][-1]["changed_bytes"] == 49000
    assert status["timeline"][0]["created_at"] < status["timeline"][-1]["created_at"]
    assert status["self_backup_included_last_run"] is True
    assert status["kit_current"] is False
    assert status["new_databases"] == []
    assert status["sources_missing"] is False


def _delete_system_repository(test_db, system):
    test_db.query(BackupPlanRepository).filter_by(repository_id=system.id).delete()
    test_db.delete(system)
    test_db.commit()


def _stand_in_setup(test_db, plan, tmp_path):
    """#1764: the plan backs up to repositories made by hand. The first
    enabled one, the external disk, stands in; it also holds another plan's
    archive and an older backup time of its own."""
    disabled = Repository(
        name="Old disk",
        path=str(tmp_path / "old"),
        repository_type="local",
        total_size_bytes=1,
        last_backup=NOW - timedelta(days=90),
    )
    external = Repository(
        name="External HD",
        path="/srv/borg",
        repository_type="ssh",
        total_size_bytes=7_000_000,
        last_backup=NOW - timedelta(minutes=1),
    )
    local = Repository(
        name="This machine by hand",
        path=str(tmp_path / "this-machine"),
        repository_type="local",
        total_size_bytes=3_000_000,
        last_backup=NOW - timedelta(minutes=10),
    )
    test_db.add_all([disabled, external, local])
    test_db.commit()
    links = ((1, disabled, False), (2, external, True), (3, local, True))
    for order, repo, enabled in links:
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id,
                repository_id=repo.id,
                execution_order=order,
                enabled=enabled,
            )
        )
    test_db.commit()
    return external


def _plan_backup(test_db, plan, repo, archive_name):
    run = _run(test_db, plan, "completed")
    op = Operation(
        repository_id=repo.id,
        kind="backup",
        category="backup",
        status="completed",
        run_id=f"r-{archive_name}",
    )
    test_db.add(op)
    test_db.commit()
    test_db.add(
        BackupPlanRunRepository(
            backup_plan_run_id=run.id,
            repository_id=repo.id,
            backup_operation_id=op.id,
            status="completed",
            completed_at=NOW - timedelta(minutes=20),
        )
    )
    test_db.add(
        Archive(
            repository_id=repo.id,
            borg_id=archive_name.ljust(64, "0"),
            name=archive_name,
            series="this-machine",
            start=NOW - timedelta(minutes=25),
            backup_operation_id=op.id,
        )
    )
    test_db.commit()


def _other_plans_archive(test_db, repo):
    test_db.add(
        Archive(
            repository_id=repo.id,
            borg_id="2" * 64,
            name="photos-1",
            series="photos",
            start=NOW - timedelta(minutes=1),
        )
    )
    test_db.commit()


@pytest.mark.unit
def test_recreated_repository_stands_in_for_a_deleted_one(test_db, host, tmp_path):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    external = _stand_in_setup(test_db, plan, tmp_path)
    _other_plans_archive(test_db, external)
    _plan_backup(test_db, plan, external, "this-machine-1")

    status = tms.build_status(test_db, now=NOW)
    assert status["state"] == "protected"
    assert status["repository_id"] == external.id
    assert status["space_used_bytes"] == 7_000_000
    # Only this plan's backups count, not the repository's newest archive.
    assert status["last_snapshot_at"] == NOW - timedelta(minutes=20)
    assert [entry["name"] for entry in status["timeline"]] == ["this-machine-1"]
    assert status["last_restore_check"] is None
    # A remote path is never in the data volume, and only a missing system
    # repository asks for a re-point.
    assert status["in_data_volume"] is False
    assert status["sources_missing"] is False
    assert test_db.get(Repository, external.id).system_role is None


@pytest.mark.unit
def test_stand_in_history_alone_is_not_protection(test_db, host, tmp_path):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    external = _stand_in_setup(test_db, plan, tmp_path)
    _other_plans_archive(test_db, external)
    status = tms.build_status(test_db, now=NOW)
    assert status["repository_id"] == external.id
    assert status["last_snapshot_at"] is None
    assert status["timeline"] == []
    assert status["state"] == "warning"


@pytest.mark.unit
def test_stand_in_history_outlives_job_cleanup(test_db, host, tmp_path):
    """Cleanup deletes old run rows; the plan's archive series remains."""
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    external = _stand_in_setup(test_db, plan, tmp_path)
    _other_plans_archive(test_db, external)
    series = tms._series_of(plan, external)
    test_db.add(
        Archive(
            repository_id=external.id,
            borg_id="3" * 64,
            name=f"{series}-2026-08-01T02:00:00",
            series=series,
            start=NOW - timedelta(days=120),
        )
    )
    test_db.commit()
    status = tms.build_status(test_db, now=NOW)
    assert status["last_snapshot_at"] == NOW - timedelta(days=120)
    assert [entry["series"] for entry in _timeline_rows(test_db, status)] == [series]

    # Another plan naming its archives the same way makes the series
    # ambiguous, so it no longer counts.
    twin = BackupPlan(
        name="Twin",
        source_directories=json.dumps([]),
        archive_name_template=series,
    )
    test_db.add(twin)
    test_db.commit()
    assert tms._series_of(twin, external) == series
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=twin.id, repository_id=external.id, execution_order=1
        )
    )
    test_db.commit()
    status = tms.build_status(test_db, now=NOW)
    assert status["last_snapshot_at"] is None
    assert status["timeline"] == []


def _timeline_rows(test_db, status):
    return [test_db.get(Archive, entry["archive_id"]) for entry in status["timeline"]]


@pytest.mark.unit
def test_no_stand_in_without_an_enabled_repository(test_db, host):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    status = tms.build_status(test_db, now=NOW)
    assert status["repository_id"] is None
    assert status["last_snapshot_at"] is None
    assert status["space_used_bytes"] is None


@pytest.mark.unit
def test_stand_in_details_follow_its_access_and_host_paths_stay_admin_only(
    test_client,
    admin_headers,
    auth_headers,
    test_db,
    test_user,
    host,
    tmp_path,
    monkeypatch,
):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    external = _stand_in_setup(test_db, plan, tmp_path)
    _plan_backup(test_db, plan, external, "this-machine-1")
    monkeypatch.setattr(tms, "_skipped_paths", lambda *a: ["/etc/secret"])

    admin = test_client.get("/api/this-machine", headers=admin_headers).json()
    other = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert admin["repository_id"] == external.id
    assert admin["skipped_paths"] == ["/etc/secret"]
    assert other["repository_id"] is None and other["space_used_bytes"] is None
    assert other["in_data_volume"] == tm.plan_sources()[3]
    assert other["timeline"] == [] and other["skipped_paths"] == []
    assert other["state"] == admin["state"]

    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=external.id, role="viewer"
        )
    )
    test_db.commit()
    viewer = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert viewer["repository_id"] == external.id
    assert viewer["space_used_bytes"] == 7_000_000
    assert [entry["name"] for entry in viewer["timeline"]] == ["this-machine-1"]
    # The paths come from every repository of the run, not just this one.
    assert viewer["skipped_paths"] == []


@pytest.mark.unit
def test_self_backup_missing_from_last_run(test_db, host):
    plan, _ = _system(test_db, host)
    _run(test_db, plan, "completed_with_warnings", f"{WARNING_PREFIX}: disk full")
    assert tms.build_status(test_db, now=NOW)["self_backup_included_last_run"] is False


@pytest.mark.unit
def test_skipped_paths_from_the_last_run_log(test_db, host, tmp_path):
    plan, repo = _system(test_db, host)
    log = tmp_path / "backup.log"
    log.write_text(
        "Creating archive\n"
        f"{host}/root: dir_open: [Errno 13] Permission denied: 'root'\n"
        f"{host}/etc/shadow: open: [Errno 13] Permission denied: 'shadow'\n"
        "terminating with warning status, rc 1\n"
    )
    _run(test_db, plan, "completed_with_warnings", "w", log=log, repo=repo)
    status = tms.build_status(test_db, now=NOW)
    assert status["skipped_paths"] == ["/root", "/etc/shadow"]


@pytest.mark.unit
def test_skipped_paths_are_capped():
    text = "\n".join(
        f"/local/p{i}: open: [Errno 13] Permission denied: 'p{i}'" for i in range(30)
    )
    paths = tms.skipped_paths_from_log(text, Path("/local"))
    assert len(paths) == 20 and paths[0] == "/p0"


def _repo(**kw):
    base = dict(
        repository_type="local",
        connection_id=None,
        executor_type="server",
        storage=None,
        path="/nowhere",
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.unit
def test_is_off_machine(tmp_path):
    here = os.stat(tmp_path).st_dev
    assert tms.is_off_machine(_repo(path=str(tmp_path / "repo")), here) is False
    assert tms.is_off_machine(_repo(path=str(tmp_path)), here + 1) is True
    assert tms.is_off_machine(_repo(repository_type="ssh"), here) is True
    assert tms.is_off_machine(_repo(connection_id=3), here) is True
    assert tms.is_off_machine(_repo(executor_type="agent"), here) is True
    rclone = SimpleNamespace(backend="rclone", rclone_remote_id=1)
    assert tms.is_off_machine(_repo(path=str(tmp_path), storage=rclone), here) is True


@pytest.mark.unit
def test_off_machine_when_any_plan_repository_is(test_db, host):
    plan, repo = _system(test_db, host)
    assert tms.build_status(test_db, now=NOW)["off_machine"] is False
    remote = RcloneRemote(name="cloud", provider="s3")
    test_db.add(remote)
    test_db.commit()
    test_db.add(
        RepositoryStorage(
            repository_id=repo.id, backend="rclone", rclone_remote_id=remote.id
        )
    )
    test_db.commit()
    test_db.expire_all()
    assert tms.build_status(test_db, now=NOW)["off_machine"] is True


@pytest.mark.unit
def test_dismiss_nudge_for_30_days(test_db, host):
    until = tms.dismiss_nudge(test_db, now=NOW)
    assert until == NOW + timedelta(days=30)
    assert (
        test_db.query(SystemSettings).one().this_machine_nudge_dismissed_until == until
    )
    assert tms.build_status(test_db, now=NOW)["nudge_dismissed_until"] == until


@pytest.mark.unit
@pytest.mark.asyncio
async def test_repoint_after_moving_hosts(test_db, host, admin_user, tmp_path):
    plan, old = _system(test_db, host)
    old_path = old.path
    # Restored onto a machine whose host has none of the old folders.
    for root in ("etc", "home"):
        os.rename(host / root, tmp_path / f"gone-{root}")
    (host / "var/backups/borg-ui/config").unlink()
    assert tms.build_status(test_db, now=NOW)["sources_missing"] is True

    (host / "etc").mkdir()
    (host / "etc/os-release").write_text("ID=debian\n")
    with (
        patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch("app.api.repositories.mqtt_service.sync_state_with_db"),
    ):
        await tms.repoint(test_db, admin_user)

    test_db.expire_all()
    previous = test_db.get(Repository, old.id)
    assert previous.name == tms.PREVIOUS_HOST_REPOSITORY_NAME
    assert previous.system_role is None
    current = tm.system_repository(test_db)
    assert current.id != old.id and current.name == tm.REPOSITORY_NAME
    links = {
        link.repository_id
        for link in test_db.query(BackupPlanRepository).filter_by(
            backup_plan_id=plan.id
        )
    }
    assert links == {current.id}
    plan = test_db.get(BackupPlan, plan.id)
    assert json.loads(plan.source_directories) == [str(host / "etc")]
    assert [loc["paths"] for loc in json.loads(plan.source_locations)] == [
        [str(host / "etc")]
    ]
    # The default folder is the same on every host, so the new repository
    # takes it and the kept record moves aside.
    assert current.path == old_path and previous.path != old_path
    assert current.path in json.loads(plan.exclude_patterns)
    (host / "var/backups/borg-ui/config").write_text("[repository]\n")  # init's
    assert tms.build_status(test_db, now=NOW)["sources_missing"] is False

    # A second move keeps both earlier records.
    (host / "var/backups/borg-ui/config").unlink()
    with (
        patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch("app.api.repositories.mqtt_service.sync_state_with_db"),
    ):
        await tms.repoint(test_db, admin_user)
    test_db.expire_all()
    kept = test_db.query(Repository).filter(Repository.system_role.is_(None)).all()
    assert len({r.name for r in kept}) == len({r.path for r in kept}) == 2
    assert tm.system_repository(test_db).path == old_path


@pytest.mark.unit
def test_status_endpoint(test_client, admin_headers, test_db, host):
    _system(test_db, host)
    response = test_client.get("/api/this-machine", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is True and body["state"] == "protected"
    response = test_client.post(
        "/api/this-machine/nudge/dismiss", headers=admin_headers
    )
    assert response.status_code == 200
    assert response.json()["nudge_dismissed_until"]


@pytest.mark.unit
@pytest.mark.parametrize("enabled", [True, False])
def test_status_reports_whether_the_feature_is_enabled(
    test_client, admin_headers, test_db, host, monkeypatch, enabled
):
    monkeypatch.setattr(tms.settings, "this_machine_enabled", enabled)
    _system(test_db, host)
    response = test_client.get("/api/this-machine", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is enabled
    # An existing plan is still reported: it stays an ordinary plan.
    assert body["configured"] is True


@pytest.mark.unit
@pytest.mark.parametrize(
    "url, supported",
    [
        ("sqlite:////data/borg.db", True),
        ("postgresql+psycopg://u:p@h/db", True),
        ("postgresql://u:p@h/db", True),
        ("mysql://u:p@h/db", False),
    ],
)
def test_self_backup_is_supported_on_sqlite_and_postgresql(
    test_db, host, monkeypatch, url, supported
):
    monkeypatch.setattr(tms.settings, "database_url", url)
    assert tms.build_status(test_db, now=NOW)["self_backup_supported"] is supported


@pytest.mark.unit
def test_status_hides_archives_from_users_without_access(
    test_client, admin_headers, auth_headers, test_db, host, monkeypatch
):
    _, repo = _system(test_db, host)
    test_db.add(
        Archive(
            repository_id=repo.id,
            borg_id="0" * 64,
            name="this-machine-1",
            series="this-machine",
            start=NOW,
        )
    )
    test_db.commit()
    monkeypatch.setattr(tms, "_skipped_paths", lambda *a: ["/etc/secret"])
    admin = test_client.get("/api/this-machine", headers=admin_headers).json()
    other = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert len(admin["timeline"]) == 1 and admin["skipped_paths"] == ["/etc/secret"]
    assert other["timeline"] == [] and other["skipped_paths"] == []
    assert other["state"] == admin["state"]

    # With the system repository gone, only admins see host paths.
    repo.system_role = None
    test_db.commit()
    admin = test_client.get("/api/this-machine", headers=admin_headers).json()
    other = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert admin["skipped_paths"] == ["/etc/secret"]
    assert other["skipped_paths"] == []


@pytest.mark.unit
def test_attach_adds_a_repository_to_the_plan(
    test_client, admin_headers, test_db, host, tmp_path
):
    plan, _ = _system(test_db, host)
    extra = Repository(name="NAS", path=str(tmp_path / "nas"), repository_type="local")
    test_db.add(extra)
    test_db.commit()
    url = f"/api/this-machine/repositories/{extra.id}"
    assert test_client.post(url, headers=admin_headers).status_code == 200
    assert test_client.post(url, headers=admin_headers).status_code == 200
    links = test_db.query(BackupPlanRepository).filter_by(backup_plan_id=plan.id)
    assert sorted(link.repository_id for link in links).count(extra.id) == 1
    missing = test_client.post(
        "/api/this-machine/repositories/9999", headers=admin_headers
    )
    assert missing.status_code == 404

    watched = Repository(
        name="Watched",
        path=str(tmp_path / "w"),
        repository_type="local",
        mode="observe",
    )
    test_db.add(watched)
    test_db.commit()
    refused = test_client.post(
        f"/api/this-machine/repositories/{watched.id}", headers=admin_headers
    )
    assert refused.status_code == 422
    assert (
        not test_db.query(BackupPlanRepository)
        .filter_by(repository_id=watched.id)
        .count()
    )


@pytest.mark.unit
def test_system_plan_with_a_second_disk_stays_free(test_db, host, tmp_path):
    """The nudge adds repositories to This machine; that must not turn host
    protection into a Pro plan that Community cannot run."""
    from app.database.models import LicensingState
    from app.services.backup_plan_policy import evaluate_backup_plan_access

    test_db.add(
        LicensingState(
            instance_id="test-this-machine", plan="community", status="active"
        )
    )
    plan, _ = _system(test_db, host)
    extra = Repository(name="USB", path=str(tmp_path / "usb"), repository_type="local")
    test_db.add(extra)
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=extra.id, execution_order=2
        )
    )
    test_db.commit()
    test_db.refresh(plan)
    assert evaluate_backup_plan_access(test_db, plan).allowed is True

    plan.system_role = None
    test_db.commit()
    assert evaluate_backup_plan_access(test_db, plan).allowed is False
