"""Status, nudge and re-point for the "This machine" dashboard card (phase 2)."""

import json
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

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
    ScheduledJob,
    ScheduledJobRepository,
    SystemSettings,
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


def _link(test_db, plan, repo, order, enabled=True):
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id,
            repository_id=repo.id,
            execution_order=order,
            enabled=enabled,
        )
    )
    test_db.commit()


def _rebuilt(test_db, plan, tmp_path):
    """#1764: the system repository was deleted and rebuilt by hand, next to
    a remote copy, a watched repository and a folder that is no repository."""
    rebuilt_path = tmp_path / "this-machine"
    rebuilt_path.mkdir()
    (rebuilt_path / "config").write_text("[repository]\n")
    rebuilt = Repository(
        name="This machine by hand",
        path=str(rebuilt_path),
        repository_type="local",
        total_size_bytes=3_000_000,
        last_backup=NOW - timedelta(minutes=10),
    )
    remote = Repository(name="NAS", path="/srv/borg", repository_type="ssh")
    watched_path = tmp_path / "watched"
    watched_path.mkdir()
    (watched_path / "config").write_text("[repository]\n")
    watched = Repository(
        name="Watched", path=str(watched_path), repository_type="local", mode="observe"
    )
    empty = Repository(
        name="Empty folder", path=str(tmp_path / "empty"), repository_type="local"
    )
    test_db.add_all([rebuilt, remote, watched, empty])
    test_db.commit()
    for order, repo in enumerate((remote, rebuilt, watched, empty), start=1):
        _link(test_db, plan, repo, order)
    return rebuilt


@pytest.mark.unit
def test_deleted_system_repository_offers_the_plans_local_ones(test_db, host, tmp_path):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)
    _run(test_db, plan, "completed")

    status = tms.build_status(test_db, now=NOW)
    # No more "Protected" next to "never" and "0 B": the card says what is
    # missing and offers the repositories that can take its place.
    assert status["repository_id"] is None
    assert status["state"] == "warning"
    assert status["adoptable_repositories"] == [
        {"id": rebuilt.id, "name": rebuilt.name, "path": rebuilt.path}
    ]


@pytest.mark.unit
@pytest.mark.parametrize("run_status", ["failed", "partial"])
def test_deleted_system_repository_does_not_hide_a_failed_run(
    test_db, host, tmp_path, run_status
):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)
    _run(test_db, plan, run_status, "boom")

    status = tms.build_status(test_db, now=NOW)
    assert status["state"] == "failed"
    # The card still offers the repositories that can take its place.
    assert [r["id"] for r in status["adoptable_repositories"]] == [rebuilt.id]


@pytest.mark.unit
def test_no_choice_offered_while_the_system_repository_exists(test_db, host):
    _system(test_db, host)
    assert tms.build_status(test_db, now=NOW)["adoptable_repositories"] == []


@pytest.mark.unit
async def test_adopt_makes_the_rebuilt_repository_this_machines_own(
    test_db, host, admin_user, tmp_path
):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)
    # A cloud mirror leaves it a repository on this machine, and a paused
    # restore check is turned back on.
    remote = RcloneRemote(name="cloud", provider="s3")
    test_db.add(remote)
    test_db.commit()
    test_db.add(
        RepositoryStorage(
            repository_id=rebuilt.id, backend="rclone", rclone_remote_id=remote.id
        )
    )
    rebuilt.restore_check_cron_expression = "0 3 * * 0"
    rebuilt.restore_check_schedule_enabled = False
    test_db.commit()
    _run(test_db, plan, "completed")
    test_db.expire_all()
    choices = tms.build_status(test_db, now=NOW)["adoptable_repositories"]
    assert [choice["id"] for choice in choices] == [rebuilt.id]

    result = await tms.adopt_repository(test_db, admin_user, rebuilt.id)
    # Choosing it again only finishes what a failed first try left undone.
    assert await tms.adopt_repository(test_db, admin_user, rebuilt.id) == result

    assert result == {"plan_id": plan.id, "repository_id": rebuilt.id}
    test_db.expire_all()
    assert tm.system_repository(test_db).id == rebuilt.id
    adopted = test_db.get(Repository, rebuilt.id)
    assert adopted.restore_check_cron_expression == "0 3 * * 0"
    assert adopted.restore_check_schedule_enabled is True
    plan = test_db.get(BackupPlan, plan.id)
    assert rebuilt.path in json.loads(plan.exclude_patterns)
    status = tms.build_status(test_db, now=NOW)
    assert status["repository_id"] == rebuilt.id
    assert status["state"] == "protected"
    assert status["last_snapshot_at"] == NOW - timedelta(minutes=10)
    assert status["space_used_bytes"] == 3_000_000
    assert status["adoptable_repositories"] == []


@pytest.mark.unit
async def test_adopt_refuses_what_cannot_be_this_machines_own(
    test_db, host, admin_user, tmp_path
):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)
    other_path = tmp_path / "other"
    other_path.mkdir()
    (other_path / "config").write_text("[repository]\n")
    unlinked = Repository(name="Other", path=str(other_path), repository_type="local")
    test_db.add(unlinked)
    test_db.commit()
    by_name = {r.name: r for r in test_db.query(Repository).all()}
    for name in ("NAS", "Watched", "Empty folder", "Other"):
        with pytest.raises(HTTPException) as refused:
            await tms.adopt_repository(test_db, admin_user, by_name[name].id)
        assert refused.value.status_code == 422, name
    assert tm.system_repository(test_db) is None

    # Once one is This machine's own, there is nothing left to replace.
    second_path = tmp_path / "second"
    second_path.mkdir()
    (second_path / "config").write_text("[repository]\n")
    second = Repository(
        name="Second disk", path=str(second_path), repository_type="local"
    )
    test_db.add(second)
    test_db.commit()
    _link(test_db, plan, second, 9)
    await tms.adopt_repository(test_db, admin_user, rebuilt.id)
    with pytest.raises(HTTPException) as taken:
        await tms.adopt_repository(test_db, admin_user, second.id)
    assert taken.value.status_code == 409


@pytest.mark.unit
async def test_adopt_leaves_out_a_user_named_repository_in_the_data_volume(
    test_db, host, admin_user, tmp_path, monkeypatch
):
    """The host path of the data volume is unknown, so a repository there is
    excluded by folder name. `photos` would take every photos folder of the
    host out of the backup; setup's own names are safe."""
    data = tmp_path / "data"
    monkeypatch.setattr(tm.settings, "data_dir", str(data))
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    repos = {}
    not_setups = ("photos", "this-machine-1", "this-machine-02", "this-machine-101")
    setups = ("this-machine", "this-machine-2", "this-machine-100")
    for order, name in enumerate((*not_setups, *setups), 1):
        (data / name).mkdir(parents=True)
        (data / name / "config").write_text("[repository]\n")
        repos[name] = Repository(
            name=name, path=str(data / name), repository_type="local"
        )
        test_db.add(repos[name])
        test_db.commit()
        _link(test_db, plan, repos[name], order)

    choices = tms.build_status(test_db, now=NOW)["adoptable_repositories"]
    assert [choice["name"] for choice in choices] == list(setups)
    with pytest.raises(HTTPException) as refused:
        await tms.adopt_repository(test_db, admin_user, repos["photos"].id)
    assert refused.value.status_code == 422
    test_db.expire_all()
    plan = test_db.get(BackupPlan, plan.id)
    assert "**/photos" not in json.loads(plan.exclude_patterns)


@pytest.mark.unit
def test_an_unreadable_repository_is_not_offered(test_db, host, tmp_path, monkeypatch):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)
    locked = Repository(
        name="Locked", path=str(tmp_path / "locked"), repository_type="local"
    )
    test_db.add(locked)
    test_db.commit()
    _link(test_db, plan, locked, 9)
    real_exists = Path.exists

    def exists(path, **kwargs):
        if path == tmp_path / "locked" / "config":
            raise PermissionError(13, "Permission denied")
        return real_exists(path, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)
    choices = tms.build_status(test_db, now=NOW)["adoptable_repositories"]
    assert [choice["id"] for choice in choices] == [rebuilt.id]


@pytest.mark.unit
def test_a_symlink_loop_does_not_break_the_status(test_db, host, tmp_path):
    """Before Python 3.13 resolving one raises RuntimeError, not OSError."""
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    broken = Repository(name="Loop", path=str(loop), repository_type="local")
    test_db.add(broken)
    test_db.commit()
    _link(test_db, plan, broken, 9)

    choices = tms.build_status(test_db, now=NOW)["adoptable_repositories"]
    assert [choice["id"] for choice in choices] == [rebuilt.id]


@pytest.mark.unit
async def test_a_failed_host_move_keeps_the_surviving_repository_excluded(
    test_db, host, admin_user, tmp_path, monkeypatch
):
    """The folders are of another host, the repository in the data volume is
    still there. It stays the plan's repository, so it must never be backed up,
    even if a later step fails."""
    data = tmp_path / "data"
    monkeypatch.setattr(tm.settings, "data_dir", str(data))
    plan, repository = _system(test_db, host)
    survivor = data / "this-machine-3"
    survivor.mkdir(parents=True)
    (survivor / "config").write_text("[repository]\n")
    repository.path = str(survivor)
    plan.source_directories = json.dumps(["/old-host/data"])
    plan.exclude_patterns = json.dumps([str(survivor), "**/this-machine-3"])
    test_db.commit()

    with (
        patch.object(tm, "_ensure_restore_check", new=AsyncMock(side_effect=OSError)),
        pytest.raises(OSError),
    ):
        await tms.repoint(test_db, admin_user)

    test_db.expire_all()
    plan = test_db.get(BackupPlan, plan.id)
    assert str(host / "etc") in json.loads(plan.source_directories)
    excludes = json.loads(plan.exclude_patterns)
    assert str(survivor) in excludes
    assert "**/this-machine-3" in excludes
    assert len(excludes) == len(set(excludes))


@pytest.mark.unit
async def test_an_interrupted_host_move_is_finished_by_a_retry(
    test_db, host, admin_user
):
    """The old repository is gone but one old folder exists here too. The
    folders are worked out for this host even if the create fails first."""
    plan, _ = _system(test_db, host)
    plan.source_directories = json.dumps([str(host / "etc"), "/old-host/data"])
    test_db.commit()
    (host / "var/backups/borg-ui/config").unlink()

    with (
        patch.object(tm, "_create_repository", new=AsyncMock(side_effect=RuntimeError)),
        pytest.raises(RuntimeError),
    ):
        await tms.repoint(test_db, admin_user)
    assert tm.system_repository(test_db) is None
    with (
        patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch("app.api.repositories.mqtt_service.sync_state_with_db"),
    ):
        await tms.repoint(test_db, admin_user)

    test_db.expire_all()
    plan = test_db.get(BackupPlan, plan.id)
    expected = [str(host / "etc"), str(host / "home")]
    assert json.loads(plan.source_directories) == expected
    assert [loc["paths"] for loc in json.loads(plan.source_locations)] == [expected]
    excludes = json.loads(plan.exclude_patterns)
    assert tm.system_repository(test_db).path in excludes
    assert "**/.cache" in excludes


@pytest.mark.unit
def test_only_admins_see_and_choose_a_replacement(
    test_client, admin_headers, auth_headers, test_db, host, tmp_path
):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    rebuilt = _rebuilt(test_db, plan, tmp_path)

    other = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert other["adoptable_repositories"] == []
    body = {"repository_id": rebuilt.id}
    refused = test_client.post(
        "/api/this-machine/repository", json=body, headers=auth_headers
    )
    assert refused.status_code == 403

    admin = test_client.get("/api/this-machine", headers=admin_headers).json()
    assert [r["id"] for r in admin["adoptable_repositories"]] == [rebuilt.id]
    adopted = test_client.post(
        "/api/this-machine/repository", json=body, headers=admin_headers
    )
    assert adopted.status_code == 200
    assert adopted.json()["repository_id"] == rebuilt.id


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

    # Skipped folders come from every destination of the run, so access to
    # this repository alone does not show them.
    with patch("app.api.this_machine._can_view", return_value=True):
        viewer = test_client.get("/api/this-machine", headers=auth_headers).json()
    assert len(viewer["timeline"]) == 1 and viewer["skipped_paths"] == []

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


@pytest.mark.unit
@pytest.mark.parametrize("remote_linked", [False, True])
async def test_a_new_repository_keeps_the_plans_folders_and_excludes(
    test_db, host, admin_user, remote_linked
):
    """ "Create a new one" on the card (#1764): only This machine's repository
    is missing, so what the user chose to back up stays."""
    plan, system = _system(test_db, host)
    old_path = system.path
    plan.source_directories = json.dumps([str(host / "etc")])
    plan.exclude_patterns = json.dumps(["*/my-own-exclude"])
    _delete_system_repository(test_db, system)
    if remote_linked:
        remote = Repository(
            name="Server",
            path="ssh://backup@server.example/./repo",
            encryption="none",
            repository_type="ssh",
            mode="full",
        )
        test_db.add(remote)
        test_db.commit()
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id, repository_id=remote.id, execution_order=1
            )
        )
    # The default folder belongs to a repository outside the plan.
    test_db.add(
        Repository(
            name=tm.REPOSITORY_NAME,
            path=old_path,
            encryption="none",
            repository_type="local",
            mode="full",
        )
    )
    test_db.commit()

    with (
        patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch("app.api.repositories.mqtt_service.sync_state_with_db"),
    ):
        # A first try that stops after the create is finished by a second.
        with (
            patch.object(
                tm, "_ensure_restore_check", new=AsyncMock(side_effect=RuntimeError)
            ),
            pytest.raises(RuntimeError),
        ):
            await tms.repoint(test_db, admin_user)
        created = tm.system_repository(test_db)
        Path(created.path).mkdir(parents=True, exist_ok=True)
        (Path(created.path) / "config").write_text("[repository]\n")  # init's
        await tms.repoint(test_db, admin_user)

    test_db.expire_all()
    assert tm.system_repository(test_db).id == created.id
    assert created is not None and created.path != old_path
    plan = test_db.get(BackupPlan, plan.id)
    assert json.loads(plan.source_directories) == [str(host / "etc")]
    excludes = json.loads(plan.exclude_patterns)
    assert "*/my-own-exclude" in excludes and created.path in excludes


async def _repoint(test_db, admin_user):
    with (
        patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch("app.api.repositories.mqtt_service.sync_state_with_db"),
    ):
        await tms.repoint(test_db, admin_user)
    test_db.expire_all()


@pytest.mark.unit
async def test_repoint_leaves_an_unplugged_disk_as_it_is(
    test_db, host, admin_user, tmp_path
):
    """An adopted repository on a USB disk another plan also uses: unplugging
    it and re-pointing must not break that plan."""
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    disk = _rebuilt(test_db, plan, tmp_path)
    other = BackupPlan(name="Photos", source_directories=json.dumps(["/photos"]))
    test_db.add(other)
    test_db.commit()
    _link(test_db, other, disk, 1)
    await tms.adopt_repository(test_db, admin_user, disk.id)
    disk_id, name, path = disk.id, disk.name, disk.path

    (Path(path) / "config").unlink()
    status = tms.build_status(test_db, now=NOW)
    assert status["repository_missing"] is True

    await _repoint(test_db, admin_user)
    kept = test_db.get(Repository, disk_id)
    assert (kept.name, kept.path, kept.system_role) == (name, path, None)
    assert kept.restore_check_schedule_enabled is True
    links = test_db.query(BackupPlanRepository).filter_by(repository_id=disk_id)
    assert [link.backup_plan_id for link in links] == [other.id]
    current = tm.system_repository(test_db)
    # The deleted repository's files are still in the default folder (#1717).
    assert current.id != disk_id and current.path == f"{host}/var/backups/borg-ui-2"
    # The disk may come back under one of the plan's folders.
    assert path in json.loads(test_db.get(BackupPlan, plan.id).exclude_patterns)


@pytest.mark.unit
@pytest.mark.parametrize("used_by", ["plan", "schedule", "schedule_link", "path"])
async def test_repoint_keeps_the_default_folder_of_a_shared_repository(
    test_db, host, admin_user, used_by
):
    plan, shared = _system(test_db, host)
    shared_id, path = shared.id, shared.path
    if used_by == "plan":
        other = BackupPlan(name="Photos", source_directories=json.dumps(["/photos"]))
        test_db.add(other)
        test_db.commit()
        _link(test_db, other, shared, 1)
    else:
        job = ScheduledJob(
            name="Nightly",
            cron_expression="0 2 * * *",
            repository_id=shared_id if used_by == "schedule" else None,
            repository=path if used_by == "path" else None,
        )
        test_db.add(job)
        test_db.commit()
        if used_by == "schedule_link":
            test_db.add(
                ScheduledJobRepository(
                    scheduled_job_id=job.id, repository_id=shared_id, execution_order=1
                )
            )
            test_db.commit()
    (Path(path) / "config").unlink()

    await _repoint(test_db, admin_user)
    kept = test_db.get(Repository, shared_id)
    assert (kept.path, kept.system_role) == (path, None)
    assert tm.system_repository(test_db).path == f"{path}-2"


@pytest.mark.unit
async def test_repoint_stops_the_checks_of_a_renamed_repository(
    test_db, host, admin_user
):
    _, old = _system(test_db, host)
    old_id = old.id
    old.check_cron_expression = "0 3 * * 0"
    old.next_scheduled_check = NOW
    old.restore_check_cron_expression = "0 4 * * 0"
    old.next_scheduled_restore_check = NOW
    test_db.commit()
    (Path(old.path) / "config").unlink()

    await _repoint(test_db, admin_user)
    kept = test_db.get(Repository, old_id)
    assert kept.check_schedule_enabled is False
    assert kept.next_scheduled_check is None
    assert kept.restore_check_schedule_enabled is False
    assert kept.next_scheduled_restore_check is None
    # The times stay, so both checks can be switched on again.
    assert kept.check_cron_expression == "0 3 * * 0"
    assert kept.restore_check_cron_expression == "0 4 * * 0"
    assert tm.system_repository(test_db).restore_check_schedule_enabled is True


def _nas_only(test_db, host):
    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    nas = Repository(
        name="NAS",
        path="/srv/borg",
        repository_type="ssh",
        mode="full",
        # Another plan's backup must not count for this one.
        last_backup=NOW,
    )
    test_db.add(nas)
    test_db.commit()
    _link(test_db, plan, nas, 1)
    return plan, nas


@pytest.mark.unit
@pytest.mark.parametrize(
    "run_status, copy_status, expected, has_snapshot",
    [
        ("completed", "completed", "protected", True),
        ("completed_with_warnings", "completed_with_warnings", "warning", True),
        ("failed", "failed", "failed", False),
        # A run from before the NAS joined says nothing about the NAS.
        ("completed", None, "warning", False),
    ],
)
def test_a_plan_that_only_backs_up_to_a_nas_follows_its_runs(
    test_db, host, run_status, copy_status, expected, has_snapshot
):
    plan, nas = _nas_only(test_db, host)
    run = _run(test_db, plan, run_status)
    if copy_status:
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=nas.id,
                status=copy_status,
                completed_at=run.completed_at,
            )
        )
        test_db.commit()
    status = tms.build_status(test_db, now=NOW)
    assert status["remote_only"] is True and status["repository_id"] is None
    assert status["state"] == expected
    assert status["last_snapshot_at"] == (run.completed_at if has_snapshot else None)


@pytest.mark.unit
def test_a_watched_remote_repository_is_no_backup(test_db, host):
    _, nas = _nas_only(test_db, host)
    nas.mode = "observe"
    test_db.commit()
    status = tms.build_status(test_db, now=NOW)
    assert status["remote_only"] is False and status["state"] == "warning"


@pytest.mark.unit
def test_the_repository_is_excluded_literally_and_where_it_really_is(
    test_db, host, tmp_path
):
    real = tmp_path / "backup[1]"
    real.mkdir()
    link = tmp_path / "usb"
    link.symlink_to(real)
    # `[1]` in a bare exclude is a glob: it would drop `backup1` instead.
    # The glob of the same path, stored before, goes.
    assert tm.with_repository_excluded(
        ["*/mine", str(real)], Repository(path=str(link))
    ) == ["*/mine", str(link), f"pp:{real}"]
    # Setup, with and without the host's folders, says it the same way.
    planned = tm.exclude_patterns(host, real, tmp_path)
    assert f"pp:{real}" in planned and str(real) not in planned
    repository = Repository(path=str(real))
    assert tm._excludes_for(None, repository, [str(link)], link) == [f"pp:{real}"]


@pytest.mark.unit
def test_a_link_to_a_user_named_folder_in_the_data_volume_is_not_excludable(
    test_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(tm.settings, "data_dir", str(tmp_path))
    (tmp_path / "photos").mkdir()
    (tmp_path / "this-machine").symlink_to(tmp_path / "photos")
    (tmp_path / "this-machine-2").mkdir()
    for name, expected in (("this-machine", False), ("this-machine-2", True)):
        repository = Repository(path=str(tmp_path / name))
        assert tm.excludable_by_name(repository) is expected


@pytest.mark.unit
def test_a_local_copy_that_cannot_be_adopted_is_still_a_local_copy(
    test_db, host, tmp_path, monkeypatch
):
    monkeypatch.setattr(tm.settings, "data_dir", str(tmp_path))
    plan, _ = _nas_only(test_db, host)
    photos = tmp_path / "photos"
    photos.mkdir()
    (photos / "config").write_text("[repository]\n")
    local = Repository(
        name="Photos", path=str(photos), repository_type="local", mode="full"
    )
    test_db.add(local)
    test_db.commit()
    _link(test_db, plan, local, 2)
    status = tms.build_status(test_db, now=NOW)
    assert status["adoptable_repositories"] == []
    assert status["remote_only"] is False


@pytest.mark.unit
def test_numbered_folders_beside_a_linked_repository_stay_excluded(
    test_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(tm.settings, "data_dir", str(tmp_path))
    for name in (
        "this-machine",
        "this-machine-2",
        "this-machine-100",
        "this-machine-1",
        "this-machine-02",
        "this-machine-101",
    ):
        (tmp_path / "disk" / name).mkdir(parents=True)
    link = tmp_path / "this-machine"
    link.symlink_to(tmp_path / "disk" / "this-machine")
    patterns = tm.with_repository_excluded([], Repository(path=str(link)))
    assert set(patterns) == {
        str(link),
        str(link.resolve()),
        "**/this-machine",
        "**/this-machine-2",
        "**/this-machine-100",
    }
    assert len(patterns) == 5


@pytest.mark.unit
async def test_repoint_detaches_the_cloud_copy_of_the_old_repository(
    test_db, host, admin_user
):
    """The new repository takes the default folder: a mirror still reading it
    would replace the old cloud copy, maybe the last one."""
    _, system = _system(test_db, host)
    folder = tm.plan_sources()[2]
    system.path = str(folder)
    shutil.rmtree(folder)
    remote = RcloneRemote(name="cloud", provider="s3")
    test_db.add(remote)
    test_db.flush()
    test_db.add(
        RepositoryStorage(
            repository_id=system.id,
            backend="rclone",
            rclone_remote_id=remote.id,
            rclone_remote_path="backups/pc",
            cache_path=system.path,
            sync_policy="scheduled",
            sync_cron_expression="0 3 * * *",
            next_scheduled_sync_at=NOW,
        )
    )
    test_db.commit()
    system_id = system.id
    await _repoint(test_db, admin_user)

    assert tm.system_repository(test_db).path == str(folder)
    old = test_db.get(Repository, system_id)
    assert old.path != str(folder)
    assert old.storage.cache_path == old.path
    assert old.storage.rclone_remote_path == "backups/pc"
    assert old.storage.sync_policy == "manual"
    assert old.storage.next_scheduled_sync_at is None


@pytest.mark.unit
async def test_repoint_replaces_a_repository_whose_links_loop(
    test_db, host, admin_user, tmp_path, monkeypatch
):
    plan, system = _system(test_db, host)
    plan_id = plan.id
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    system.path = str(loop)
    test_db.commit()
    system_id = system.id
    resolve = Path.resolve

    def resolve_as_python_312(self, strict=False):
        # 3.13 returns the path instead.
        if self == loop:
            raise RuntimeError("Symlink loop")
        return resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_as_python_312)
    monkeypatch.setattr(tms, "_sources_missing", lambda *_: True)
    await _repoint(test_db, admin_user)

    current = tm.system_repository(test_db)
    assert current is not None and current.id != system_id
    excludes = json.loads(test_db.get(BackupPlan, plan_id).exclude_patterns)
    assert str(loop) in excludes and current.path in excludes


@pytest.mark.unit
@pytest.mark.parametrize("guided", ["false", "true"])
@pytest.mark.parametrize("new_is_repository", [True, False])
def test_a_path_edit_is_refused_when_adoption_overtakes_it(
    test_client, test_db, admin_headers, tmp_path, guided, new_is_repository
):
    """The plan excludes the location the repository had when it was adopted,
    so an edit still waiting for Borg must not move it afterwards."""
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    repo = Repository(name="Disk", path=old, repository_type="local", mode="full")
    test_db.add(repo)
    test_db.commit()
    repo_id = repo.id

    async def adopted_meanwhile(*_args, **_kwargs):
        with Session(test_db.get_bind()) as other:
            other.get(Repository, repo_id).system_role = tm.THIS_MACHINE_ROLE
            other.commit()
        if new_is_repository:
            return {"success": True}
        return {"success": False, "error": "Repository does not exist"}

    with (
        patch(
            "app.api.repositories.BorgRouter.verify_repository", new=adopted_meanwhile
        ),
        patch(
            "app.api.repositories.BorgRouter.initialize_repository",
            new=AsyncMock(return_value={"success": True}),
        ) as initialize,
    ):
        response = test_client.put(
            f"/api/repositories/{repo_id}?guided={guided}",
            json={"path": new},
            headers=admin_headers,
        )
    assert response.status_code == 409
    assert response.json()["detail"]["key"] == (
        "backend.errors.thisMachine.useGuidedChange"
    )
    test_db.expire_all()
    stored = test_db.get(Repository, repo_id)
    assert (stored.path, stored.system_role) == (old, tm.THIS_MACHINE_ROLE)
    # Refused before a repository is created at the new path.
    initialize.assert_not_awaited()


@pytest.mark.unit
def test_adoption_waits_while_a_path_edit_creates_its_repository(
    test_client, test_db, admin_headers, tmp_path
):
    repo = Repository(
        name="Disk", path=str(tmp_path / "old"), repository_type="local", mode="full"
    )
    test_db.add(repo)
    test_db.commit()
    locked = []

    async def initialize(*_args, **_kwargs):
        locked.append(tm._setup_lock.locked())
        return {"success": True}

    with (
        patch(
            "app.api.repositories.BorgRouter.verify_repository",
            new=AsyncMock(
                return_value={"success": False, "error": "Repository does not exist"}
            ),
        ),
        patch("app.api.repositories.BorgRouter.initialize_repository", new=initialize),
    ):
        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"path": str(tmp_path / "new")},
            headers=admin_headers,
        )
    assert response.status_code == 200
    assert locked == [True] and not tm._setup_lock.locked()
