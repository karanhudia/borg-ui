"""A repository location must not reach Borg when its SSH user or host could
be read as an ssh option.

Borg puts ``user@host`` on the ssh command line without a ``--`` before it, so
``ssh://-oProxyCommand=...@host/repo`` runs a command on the machine that runs
Borg. Borg also expands ``{now:...}`` placeholders before it reads the URL,
which can put the hyphen there after a plain text check. Rows stored before
the check existed are refused when they are used.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.borg_ui_agent.backup import BackupCreatePayload
from agent.borg_ui_agent.repository_ops import RepositoryOperationPayload
from app.core.borg_router import BorgRouter
from app.core.security import create_access_token
from app.database.models import (
    Repository,
    SSHConnection,
    User,
    UserRepositoryPermission,
)
from app.services.borgmatic_service import BorgmaticImportService
from app.services.remote_backup_service import RemoteBackupService
from app.services.repository_executor import (
    build_agent_backup_payload,
    build_agent_repository_operation_payload,
)
from app.services.repository_service import RepositoryService
from app.utils import process_utils
from app.utils.borg_arguments import validate_repository_location
from app.utils.borg_env import build_ssh_key_borg_env, with_lock_wait
from tests.unit.test_api_repositories_store_url_borg1 import (
    _enable_paid_features,
    _executor_fields,
    _post,
)

BAD_USER = "-oProxyCommand=touch marker;#"
BAD_URL = f"ssh://{BAD_USER}@127.0.0.1:22/repo"
UNSAFE = [
    BAD_URL,
    f" {BAD_URL}",
    "ssh://-oProxyCommand=touch marker;#/repo",
    "ssh://borg@-oProxyCommand=touch marker/repo",
    f"{BAD_USER}@127.0.0.1:repo",
    "--rsh=touch marker",
    # Borg expands these before it reads the location.
    "ssh://{now:-oProxyCommand=touch marker;#}@127.0.0.1/repo",
    "ssh://borg@{hostname}/repo",
    "{now:ssh}://-oProxyCommand=touch marker;#@127.0.0.1/repo",
    "{now:-oProxyCommand=touch marker;#}@127.0.0.1:repo",
    "ssh:{now://}-oProxyCommand=touch marker;#@127.0.0.1/repo",
    "ssh:/{now:/}-oProxyCommand=touch marker;#@127.0.0.1/repo",
]
SAFE = [
    "/srv/backups/repo",
    "/srv/backups/{hostname}",
    "/srv/-odd/repo",
    "relative/dir",
    "file:///srv/backups/repo",
    "ssh://borg@backup.example.com:22/./repo",
    "ssh://u123456-sub1@u123456.your-storagebox.de:23/./{hostname}",
    "ssh://backup-host/repo",
    "ssh://borg@[2001:db8::1]:22/-repo",
    "ssh://borg@backup.example.com//srv/repo",
    "borg@backup.example.com:repo",
    "ssh:repo/{hostname}",
    "sftp://borg@backup.example.com/srv/repo",
    "s3:profile@/bucket/repo",
    "rclone:remote:repo",
]


@pytest.mark.unit
@pytest.mark.parametrize("location", UNSAFE)
def test_unsafe_location_is_refused(location):
    with pytest.raises(ValueError):
        validate_repository_location(location)


@pytest.mark.unit
@pytest.mark.parametrize("location", SAFE)
def test_ordinary_location_is_unchanged(location):
    assert validate_repository_location(location) == location


@pytest.mark.unit
def test_server_and_agent_share_the_same_rules():
    root = Path(__file__).resolve().parents[2]
    assert (root / "app/utils/borg_arguments.py").read_text() == (
        root / "agent/borg_ui_agent/borg_arguments.py"
    ).read_text()


@pytest.fixture
def spawned(monkeypatch):
    """Record every process start instead of running it."""
    calls = []
    process = MagicMock(returncode=0, pid=1)
    process.communicate = AsyncMock(return_value=(b"{}", b""))
    process.wait = AsyncMock(return_value=0)

    async def spawn(*cmd, **_kwargs):
        calls.append(cmd)
        return process

    def run(cmd, **_kwargs):
        calls.append(tuple(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(process_utils.subprocess, "run", run)
    return calls


def _reached_borg(calls) -> list:
    return [cmd for cmd in calls if any("marker" in str(arg) for arg in cmd)]


def _assert_refused(response) -> None:
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["key"] == "backend.errors.repo.verificationFailed"
    assert detail["params"]["error"].startswith("The repository location must not")


def _encryption(route: str) -> dict:
    if "/v2/" in route:
        return {"encryption": "repokey-aes-ocb", "passphrase": "test-only"}
    return {"encryption": "none"}


def _stored(test_db, path=BAD_URL, major=1, **fields) -> Repository:
    repo = Repository(
        name="legacy", path=path, encryption="none", borg_version=major, **fields
    )
    test_db.add(repo)
    test_db.commit()
    test_db.refresh(repo)
    return repo


@pytest.mark.unit
@pytest.mark.parametrize("major", [1, 2])
@pytest.mark.parametrize("location", [BAD_URL, f"{BAD_USER}@127.0.0.1:repo"])
@pytest.mark.parametrize("route", ["info", "stats"])
def test_viewer_cannot_run_a_stored_unsafe_location(
    test_client, test_db, spawned, major, location, route
):
    _enable_paid_features(test_db)
    viewer = User(
        username="viewer", password_hash="unused", is_active=True, role="viewer"
    )
    repo = _stored(test_db, location, major)
    test_db.add(viewer)
    test_db.flush()
    test_db.add(
        UserRepositoryPermission(
            user_id=viewer.id, repository_id=repo.id, role="viewer"
        )
    )
    test_db.commit()
    token = create_access_token(data={"sub": viewer.username})

    response = test_client.get(
        f"/api/repositories/{repo.id}/{route}",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code != 403
    assert _reached_borg(spawned) == []


@pytest.mark.unit
@pytest.mark.parametrize("major", [1, 2])
@pytest.mark.parametrize("location", [u for u in UNSAFE if u != "--rsh=touch marker"])
def test_update_refuses_an_unsafe_path(
    test_client, admin_headers, test_db, spawned, major, location
):
    _enable_paid_features(test_db)
    repo = _stored(test_db, "/srv/backups/repo", major)

    response = test_client.put(
        f"/api/repositories/{repo.id}", json={"path": location}, headers=admin_headers
    )

    _assert_refused(response)
    test_db.refresh(repo)
    assert repo.path == "/srv/backups/repo"
    assert _reached_borg(spawned) == []


@pytest.mark.unit
def test_stored_unsafe_repository_can_be_repaired_and_removed(
    test_client, admin_headers, test_db, spawned
):
    repo = _stored(test_db)
    renamed = test_client.put(
        f"/api/repositories/{repo.id}",
        json={"name": "renamed", "path": BAD_URL},
        headers=admin_headers,
    )
    assert renamed.status_code == 200, renamed.text
    deleted = test_client.delete(f"/api/repositories/{repo.id}", headers=admin_headers)
    assert deleted.status_code == 200, deleted.text
    assert _reached_borg(spawned) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "route", ["/api/repositories/", "/api/repositories/import", "/api/v2/repositories/"]
)
def test_unsafe_stored_connection_builds_no_repository(
    test_client, admin_headers, test_db, route
):
    _enable_paid_features(test_db)
    connection = SSHConnection(host="127.0.0.1", username=BAD_USER, port=22)
    test_db.add(connection)
    test_db.commit()

    response, _initialize, _verify = _post(
        test_client,
        admin_headers,
        route,
        {
            "name": "new",
            "path": "/repo",
            **_encryption(route),
            "connection_id": connection.id,
        },
    )

    _assert_refused(response)
    assert test_db.query(Repository).count() == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("route", "executor"),
    [
        ("/api/repositories/", "agent"),
        ("/api/repositories/import", "agent"),
        ("/api/v2/repositories/", "server"),
        ("/api/v2/repositories/import", "server"),
    ],
)
def test_create_and_import_refuse_an_unsafe_url(
    test_client, admin_headers, test_db, route, executor
):
    _enable_paid_features(test_db)
    response, _initialize, _verify = _post(
        test_client,
        admin_headers,
        route,
        {
            "name": "new",
            "path": BAD_URL,
            **_encryption(route),
            **_executor_fields(executor, test_db),
        },
    )
    _assert_refused(response)
    assert test_db.query(Repository).count() == 0


@pytest.mark.unit
def test_borgmatic_import_refuses_an_unsafe_url(test_db):
    with pytest.raises(ValueError):
        BorgmaticImportService(test_db)._repository_borg_version(BAD_URL, {}, None)


@pytest.mark.unit
@pytest.mark.parametrize("major", [1, 2])
def test_unsafe_location_is_refused_where_borg_is_prepared(test_db, major):
    repo = _stored(test_db, major=major)
    with pytest.raises(ValueError):
        BorgRouter(repo).prepare_env({})
    with pytest.raises(ValueError):
        build_ssh_key_borg_env(path=BAD_URL)
    with pytest.raises(ValueError):
        with_lock_wait(["borg", "info", BAD_URL], {})
    with pytest.raises(ValueError):
        with_lock_wait(["borg", "info", "ssh:{now://}-oX=y@host/repo"], {})
    with pytest.raises(ValueError):
        build_agent_backup_payload(repo, "daily", source_directories=["/srv"])
    with pytest.raises(ValueError):
        build_agent_repository_operation_payload(repo, "repository.info")


@pytest.mark.unit
async def test_keyfile_export_and_break_lock_refuse_it(test_db, spawned):
    repo = _stored(test_db, f"{BAD_USER}@127.0.0.1:repo")
    with pytest.raises(ValueError):
        await RepositoryService().export_keyfile(repo, "/unused")
    process_utils.break_repository_lock(repo)
    assert _reached_borg(spawned) == []


@pytest.mark.unit
def test_remote_backup_does_not_hand_it_to_the_source_host(test_db):
    connection = SSHConnection(host="127.0.0.1", username="borg", port=22)
    repo = SimpleNamespace(path=BAD_URL)
    with (
        patch(
            "app.services.remote_backup_service.resolve_repository_ssh_connection",
            return_value=connection,
        ),
        pytest.raises(ValueError),
    ):
        RemoteBackupService()._get_repository_url(repo, test_db)


@pytest.mark.unit
@pytest.mark.parametrize("major", [1, 2])
def test_agent_refuses_a_job_with_an_unsafe_location(major):
    repository = {"path": BAD_URL, "borg_version": major}
    with pytest.raises(ValueError):
        RepositoryOperationPayload.from_job_payload(
            {"job_kind": "repository.info", "repository": repository}
        )
    with pytest.raises(ValueError):
        BackupCreatePayload.from_job_payload(
            {
                "repository": repository,
                "backup": {"archive_name": "daily", "source_paths": ["/srv"]},
            }
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    "location", ["borg@backup.example.com:repo@-daily", "borg@host:{hostname}/repo"]
)
def test_the_path_after_the_host_is_not_judged_as_an_address(location):
    from agent.borg_ui_agent import borg_arguments as agent_arguments
    from app.utils import borg_arguments

    for module in (borg_arguments, agent_arguments):
        assert module.validate_repository_location(location) == location
        for refused in ("borg@-oX=y:repo", "{now:ssh:}//-oX=y/repo"):
            with pytest.raises(ValueError):
                module.validate_repository_location(refused)


@pytest.mark.unit
def test_an_archived_path_is_not_judged_as_a_location():
    member = "ssh:{hostname}.txt"
    for command in (
        ["borg", "extract", "--", "/repo::archive", member],
        ["borg2", "-r", "/repo", "extract", "--", "archive", member],
    ):
        assert with_lock_wait(command, {}) == command
    bad = "ssh:{now://}-oX=y@host/repo"
    for command in (
        ["borg", "extract", "--", f"{bad}::archive", member],
        ["borg", "create", "--comment", "--", "--stats", f"{bad}::archive"],
        ["borg2", "-r", bad, "extract", "--", "archive", member],
    ):
        with pytest.raises(ValueError):
            with_lock_wait(command, {})
