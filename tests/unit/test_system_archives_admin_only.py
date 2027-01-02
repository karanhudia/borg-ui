"""Archives that carry Borg UI's own database and secret key are for admins."""

from datetime import datetime
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.core.security import (
    repository_holds_app_state,
    require_archive_contents_access,
)
from app.database.models import (
    BackupPlan,
    BackupPlanRepository,
    BackupPlanRun,
    Repository,
)
from tests.unit.test_api_v2_archives import _enable_borg_v2
from tests.unit.test_this_machine_status import (  # noqa: F401
    _delete_system_repository,
    _rebuilt,
    _repoint,
    _system,
    host,
)

ADMIN_ONLY = "backend.errors.thisMachine.archivesAdminOnly"


def _repo(db, name, path, system_role=None, borg_version=1):
    repo = Repository(
        name=name,
        path=path,
        encryption="repokey-blake2",
        system_role=system_role,
        borg_version=borg_version,
    )
    db.add(repo)
    db.commit()
    db.refresh(repo)
    return repo


def _system_plan(db):
    plan = BackupPlan(
        name="This machine",
        system_role="this_machine",
        source_type="local",
        source_directories="[]",
        created_at=datetime.utcnow(),
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def _link(db, plan, repo, enabled=True):
    db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id,
            repository_id=repo.id,
            enabled=enabled,
            execution_order=1,
            created_at=datetime.utcnow(),
        )
    )
    db.commit()


@pytest.fixture
def reader(test_db, test_user):
    """A non-admin with the default grant: operator on every repository."""
    test_user.role = "operator"
    test_user.all_repositories_role = "operator"
    test_db.commit()
    return test_user


@pytest.fixture
def system_repo(test_db):
    return _repo(
        test_db, "This machine (local)", "/backups/this-machine", "this_machine"
    )


@pytest.mark.unit
def test_which_repositories_hold_app_state(test_db):
    system = _repo(test_db, "system", "/b/system", "this_machine")
    extra = _repo(test_db, "extra", "/b/extra")
    off = _repo(test_db, "off", "/b/off")
    earlier = _repo(test_db, "earlier", "/b/earlier")
    plain = _repo(test_db, "plain", "/b/plain")
    plan = _system_plan(test_db)
    _link(test_db, plan, extra)
    _link(test_db, plan, off, enabled=False)
    # No longer linked, but the system plan wrote to it once.
    earlier.holds_app_state = True
    test_db.commit()

    assert repository_holds_app_state(test_db, system)
    assert repository_holds_app_state(test_db, extra)
    assert repository_holds_app_state(test_db, off)
    assert repository_holds_app_state(test_db, earlier)
    assert not repository_holds_app_state(test_db, plain)
    assert plain.holds_app_state is False


@pytest.mark.unit
def test_a_system_run_marks_its_repositories_for_good(test_db):
    """Neither deleting the plan nor losing the run history opens them."""
    from app.services.backup_plan_execution_service import BackupPlanExecutionService

    extra = _repo(test_db, "extra", "/b/extra")
    plan = _system_plan(test_db)
    _link(test_db, plan, extra)
    run = BackupPlanRun(
        backup_plan_id=plan.id,
        trigger="schedule",
        status="pending",
        created_at=datetime.utcnow(),
    )
    test_db.add(run)
    test_db.commit()

    BackupPlanExecutionService()._prepare_run(run.id)
    test_db.refresh(extra)
    assert extra.holds_app_state is True

    test_db.delete(run)
    test_db.delete(plan)
    test_db.commit()
    test_db.refresh(extra)
    assert test_db.query(BackupPlanRepository).count() == 0
    assert repository_holds_app_state(test_db, extra)


@pytest.mark.unit
async def test_an_adopted_repository_stays_with_admins(
    test_db,
    host,  # noqa: F811
    admin_user,
    tmp_path,
):
    """Its archives may come from before the adoption, with no run on record.
    Re-point takes the role and the link away when its disk is unplugged."""
    from app.services import this_machine_status as tms

    plan, system = _system(test_db, host)
    _delete_system_repository(test_db, system)
    disk = _rebuilt(test_db, plan, tmp_path)
    disk_id = disk.id
    # Every destination of the plan, the offered and the remote one included.
    for link in test_db.query(BackupPlanRepository).filter_by(backup_plan_id=plan.id):
        assert repository_holds_app_state(test_db, link.repository)
    await tms.adopt_repository(test_db, admin_user, disk_id)
    assert repository_holds_app_state(test_db, test_db.get(Repository, disk_id))

    (Path(disk.path) / "config").unlink()
    await _repoint(test_db, admin_user)
    kept = test_db.get(Repository, disk_id)
    assert kept.system_role is None
    assert (
        test_db.query(BackupPlanRepository).filter_by(repository_id=disk_id).count()
        == 0
    )
    assert repository_holds_app_state(test_db, kept)


@pytest.mark.unit
def test_an_ordinary_run_marks_nothing(test_db):
    from app.services.backup_plan_execution_service import BackupPlanExecutionService

    repo = _repo(test_db, "plain", "/b/plain")
    plan = BackupPlan(
        name="Docs",
        source_type="local",
        source_directories='["/srv/docs"]',
        created_at=datetime.utcnow(),
    )
    test_db.add(plan)
    test_db.commit()
    _link(test_db, plan, repo)
    run = BackupPlanRun(
        backup_plan_id=plan.id,
        trigger="schedule",
        status="pending",
        created_at=datetime.utcnow(),
    )
    test_db.add(run)
    test_db.commit()

    BackupPlanExecutionService()._prepare_run(run.id)
    test_db.refresh(repo)
    assert repo.holds_app_state is False


@pytest.mark.unit
def test_only_admins_read_such_archives(test_db, reader, admin_user, system_repo):
    plain = _repo(test_db, "plain", "/b/plain")
    require_archive_contents_access(test_db, admin_user, system_repo)
    require_archive_contents_access(test_db, reader, plain)
    with pytest.raises(HTTPException) as refused:
        require_archive_contents_access(test_db, reader, system_repo)
    assert refused.value.status_code == 403
    assert refused.value.detail == {"key": ADMIN_ONLY}


def _refused(response) -> bool:
    return response.status_code == 403 and response.json()["detail"] == {
        "key": ADMIN_ONLY
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "method,url,body",
    [
        ("get", "/api/archives/a1/contents?repository={path}", None),
        ("get", "/api/archives/a1/info?repository={path}&include_files=true", None),
        (
            "get",
            "/api/archives/download?repository={path}&archive=a1&file_path=x",
            None,
        ),
        (
            "get",
            "/api/archives/download-folder?repository={path}&archive=a1"
            "&directory_path=data",
            None,
        ),
        ("get", "/api/browse/{id}/a1", None),
        (
            "post",
            "/api/restore/preview",
            {
                "repository": "{path}",
                "archive": "a1",
                "paths": ["data"],
                "destination": "/local/out",
                "repository_id": "{id}",
            },
        ),
        (
            "post",
            "/api/restore/start",
            {
                "repository": "{path}",
                "archive": "a1",
                "paths": ["data"],
                "destination": "/local/out",
                "repository_id": "{id}",
            },
        ),
        ("post", "/api/mounts/borg", {"repository_id": "{id}", "archive_name": "a1"}),
    ],
)
def test_borg1_routes_refuse_non_admins(
    test_client, auth_headers, reader, system_repo, method, url, body
):
    def fill(value):
        if value == "{id}":
            return system_repo.id
        if isinstance(value, str):
            return value.format(path=system_repo.path, id=system_repo.id)
        return value

    kwargs = {"headers": auth_headers}
    if body is not None:
        kwargs["json"] = {key: fill(value) for key, value in body.items()}
    response = getattr(test_client, method)(fill(url), **kwargs)
    assert _refused(response), (response.status_code, response.text)


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "/api/v2/archives/{aid}/contents?repository={id}",
        "/api/v2/archives/{aid}/info?repository={id}&include_files=true",
        "/api/v2/archives/download?repository={id}&archive={aid}&file_path=x",
        "/api/v2/archives/download-folder?repository={id}&archive={aid}"
        "&directory_path=data",
    ],
)
def test_borg2_routes_refuse_non_admins(
    test_client, auth_headers, reader, test_db, url
):
    _enable_borg_v2(test_db)
    repo = _repo(test_db, "This machine (v2)", "/b/v2", "this_machine", borg_version=2)
    response = test_client.get(
        url.format(id=repo.id, aid="0123456789abcdef"), headers=auth_headers
    )
    assert _refused(response), (response.status_code, response.text)


@pytest.mark.unit
@pytest.mark.parametrize("how", ["linked", "written"])
def test_repositories_the_system_plan_used_refuse_too(
    test_client, auth_headers, reader, test_db, how
):
    repo = _repo(test_db, "offsite", "/b/offsite")
    if how == "linked":
        _link(test_db, _system_plan(test_db), repo)
    else:
        repo.holds_app_state = True
        test_db.commit()
    response = test_client.get(
        f"/api/archives/download?repository={repo.path}&archive=this-machine-1"
        "&file_path=data/self-backup/staging/secret-key",
        headers=auth_headers,
    )
    assert _refused(response), (response.status_code, response.text)


REACHED_BORG = 418


@pytest.fixture
def listing(monkeypatch):
    """Stands in for Borg: a request that gets past every check ends here."""
    from app.api import browse

    async def reached(*args, **kwargs):
        raise HTTPException(status_code=REACHED_BORG, detail="reached borg")

    monkeypatch.setattr(browse, "_list_archive_contents_local", reached)


@pytest.mark.unit
def test_admins_still_browse_it(test_client, admin_headers, system_repo, listing):
    response = test_client.get(
        f"/api/browse/{system_repo.id}/not-cached-1", headers=admin_headers
    )
    assert response.status_code == REACHED_BORG, response.text


@pytest.mark.unit
def test_other_repositories_stay_readable(
    test_client, auth_headers, reader, test_db, listing
):
    plain = _repo(test_db, "plain", "/b/plain")
    response = test_client.get(
        f"/api/browse/{plain.id}/not-cached-1", headers=auth_headers
    )
    assert response.status_code == REACHED_BORG, response.text


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "/api/repositories/{id}/archives/1/changes",
        "/api/repositories/{id}/history?path=/etc/hosts",
        "/api/repositories/{id}/search?q=secret",
        "/api/repositories/{id}/prune/comparison/daily/preview",
    ],
)
def test_index_file_listings_refuse_non_admins(
    test_client, auth_headers, reader, system_repo, url
):
    response = test_client.get(url.format(id=system_repo.id), headers=auth_headers)
    assert _refused(response), (response.status_code, response.text)


@pytest.mark.unit
def test_universal_search_leaves_such_repositories_out_for_non_admins(
    test_client, auth_headers, admin_headers, reader, test_db
):
    from tests.unit import test_api_search as search

    plain = _repo(test_db, "plain", "/b/plain")
    held = _repo(test_db, "held", "/b/held")
    held.holds_app_state = True
    test_db.commit()
    for repo in (plain, held):
        archive = search._archive(test_db, repo, "a1", 1)
        search._change(test_db, archive, "/srv/secret-key")

    def found(headers):
        body = search._search(test_client, headers, "secret-key")
        return set(search._names(body))

    assert found(auth_headers) == {"plain"}
    assert found(admin_headers) == {"plain", "held"}


@pytest.mark.unit
def test_prune_preview_refuses_non_admins(
    test_client, auth_headers, reader, system_repo
):
    response = test_client.post(
        f"/api/repositories/{system_repo.id}/prune/preview",
        json={"keep_daily": 7},
        headers=auth_headers,
    )
    assert _refused(response), (response.status_code, response.text)


@pytest.mark.unit
def test_ordinary_plans_leave_out_the_rollback_payload():
    """Against the folder a restore really leaves behind."""
    import fnmatch

    from app.services.self_restore_swap import PAYLOAD, ROLLBACK
    from app.services.this_machine import APP_STATE_EXCLUDES

    assert "**/restore-rollback/*/payload" in APP_STATE_EXCLUDES
    kept = Path("/local/vol/_data") / ROLLBACK / "20261210T101500Z" / PAYLOAD
    assert any(fnmatch.fnmatch(str(kept), p) for p in APP_STATE_EXCLUDES)
    assert not any(
        fnmatch.fnmatch("/local/vol/_data/borg_keys", p) for p in APP_STATE_EXCLUDES
    )
