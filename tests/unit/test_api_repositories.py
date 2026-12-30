"""
Comprehensive unit tests for repositories API endpoints

These tests focus on:
- Authentication and authorization
- CRUD operations (database only)
- Input validation
- Error handling

Integration tests (test_api_repositories_integration.py) handle:
- Real borg repository operations
- Repository initialization
- Stats and info retrieval
- Import existing repositories
"""

import asyncio
import pytest
import json
import os
from pathlib import Path
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from structlog.testing import capture_logs
from app.api.borg_binaries import CURRENT_VERSIONS
from app.core.agent_auth import AGENT_AUTH_HEADER
from app.core.security import get_password_hash
from app.services.operations.maintenance_start import active_maintenance_operation
from app.database.models import (
    AgentJob,
    AgentJobLog,
    AgentMachine,
    Operation,
    LicensingState,
    Repository,
    RepositoryStorage,
    ScheduledJob,
    SSHConnection,
    SystemSettings,
)
from app.api.repositories import _build_repository_path_from_connection
from app.utils.borg_env import REQUEST_LOCK_WAIT
from app.services.operations.job_facade import resolve_maintenance_job
from tests.utils.agent_jobs import agent_maintenance_job
from tests.utils.operations import seed_job_operation
from tests.utils.ssh import ssh_connection


def _enable_borg_v2(test_db):
    settings_row = test_db.query(SystemSettings).first()
    if settings_row is None:
        settings_row = SystemSettings()
        test_db.add(settings_row)

    _set_plan(test_db, "pro")


def _set_operation_timeouts(test_db, *, info_timeout, list_timeout):
    """Configure distinct info/list timeouts so a test can prove each endpoint
    reads its own configuration key (not the other one)."""
    settings_row = test_db.query(SystemSettings).first()
    if settings_row is None:
        settings_row = SystemSettings()
        test_db.add(settings_row)
    settings_row.info_timeout = info_timeout
    settings_row.list_timeout = list_timeout
    test_db.commit()


def _set_plan(test_db, plan: str) -> None:
    state = test_db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="test-instance-v2-repository-api")
        test_db.add(state)

    state.plan = plan
    state.status = "active"
    state.is_trial = False
    test_db.commit()


@pytest.fixture(autouse=True)
def _enable_paid_repository_features(test_db):
    _set_plan(test_db, "pro")


def _base_repository_payload(**overrides):
    payload = {
        "name": "Test Repo",
        "path": "/tmp/test-repo",
        "encryption": "none",
        "compression": "lz4",
        "repository_type": "local",
    }
    payload.update(overrides)
    return payload


def _create_borg_like_repository_dir(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "config").write_text("[repository]\nversion = 1\n")
    (path / "data").mkdir()


def _create_borg2_like_repository_dir(path: Path) -> None:
    config_path = path / "config"
    config_path.mkdir(parents=True)
    (config_path / "version").write_text("3\n")
    (config_path / "id").write_text("repository-id\n")
    (config_path / "readme").write_text("Borg repository\n")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("ssh_path_prefix", "raw_path", "expected_path"),
    [
        ("/.", "/xxx/yyy", "ssh://backup@rsync.example.com:22/./xxx/yyy"),
        ("/./xxx", "/xxx/yyy", "ssh://backup@rsync.example.com:22/./xxx/yyy"),
    ],
)
def test_build_repository_path_from_connection_preserves_borg_slashdot_prefix(
    test_db, ssh_path_prefix, raw_path, expected_path
):
    connection = SSHConnection(
        host="rsync.example.com",
        username="backup",
        port=22,
        ssh_path_prefix=ssh_path_prefix,
    )
    test_db.add(connection)
    test_db.commit()
    test_db.refresh(connection)

    assert (
        _build_repository_path_from_connection(raw_path, connection.id, test_db)
        == expected_path
    )


def _agent_machine_with_capabilities(*capabilities: str) -> AgentMachine:
    return AgentMachine(
        name="Agent",
        agent_id="agt_repo_ops",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=list(capabilities),
        # the server's own Borg versions: a Borg 2 job needs at least its Borg 2
        borg_versions=[
            {"major": int(major), "version": version}
            for major, version in sorted(CURRENT_VERSIONS.items())
        ],
    )


@pytest.mark.unit
class TestRepositoriesListAndGet:
    """Test repository listing and retrieval"""

    def test_list_repositories_empty(self, test_client: TestClient, admin_headers):
        """Test listing repositories when none exist"""
        response = test_client.get("/api/repositories/", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert "repositories" in data or isinstance(data, list)

    def test_list_repositories_with_data(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test listing repositories with data"""
        # Create a repository in the test database
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()

        response = test_client.get("/api/repositories/", headers=admin_headers)

        assert response.status_code == 200
        # Response format might be {"success": true, "repositories": [...]} or just [...]
        data = response.json()
        if isinstance(data, dict):
            assert "repositories" in data
            repos = data["repositories"]
        else:
            repos = data

        assert len(repos) >= 1

    def test_list_repositories_success(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test listing repositories returns 200 and correct structure"""
        # Create test repositories
        repo1 = Repository(
            name="Repo 1", path="/repo1", encryption="none", repository_type="local"
        )
        repo2 = Repository(
            name="Repo 2", path="/repo2", encryption="repokey", repository_type="ssh"
        )
        test_db.add_all([repo1, repo2])
        test_db.commit()

        response = test_client.get("/api/repositories/", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert "repositories" in data
        assert len(data["repositories"]) >= 2

    def test_list_repositories_includes_inline_script_parameters(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Repo With Params",
            path="/repo-with-params",
            encryption="none",
            repository_type="local",
            pre_backup_script_parameters={"TARGET_DIR": "/srv/data"},
            post_backup_script_parameters={"STATUS_FILE": "/tmp/status"},
        )
        test_db.add(repo)
        test_db.commit()

        response = test_client.get("/api/repositories/", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        repos = data["repositories"] if isinstance(data, dict) else data
        matching = next(item for item in repos if item["path"] == "/repo-with-params")
        assert matching["pre_backup_script_parameters"] == {"TARGET_DIR": "/srv/data"}
        assert matching["post_backup_script_parameters"] == {
            "STATUS_FILE": "/tmp/status"
        }

    def test_list_repositories_includes_ssh_connection_id(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # The plan wizard matches this against each source's connection to
        # preview the route; without it every SSH repository looked
        # connectionless and remote-direct was never previewed.
        connection = SSHConnection(host="repo-host", username="user", port=22)
        test_db.add(connection)
        test_db.commit()
        test_db.add_all(
            [
                Repository(
                    name="On SSH",
                    path="ssh://user@repo-host:22/srv/repo",
                    encryption="none",
                    repository_type="ssh",
                    connection_id=connection.id,
                ),
                Repository(
                    name="Local",
                    path="/repo-local-conn",
                    encryption="none",
                    repository_type="local",
                ),
            ]
        )
        test_db.commit()

        response = test_client.get("/api/repositories/", headers=admin_headers)

        assert response.status_code == 200
        by_name = {repo["name"]: repo for repo in response.json()["repositories"]}
        assert by_name["On SSH"]["connection_id"] == connection.id
        assert by_name["Local"]["connection_id"] is None

    def test_list_repositories_includes_schedule_summary(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Repo With Schedule",
            path="/repo-scheduled",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        schedule = ScheduledJob(
            name="Daily Backup",
            cron_expression="0 2 * * *",
            repository_id=repo.id,
            enabled=True,
            next_run=datetime(2099, 4, 14, 2, 0, 0),
        )
        test_db.add(schedule)
        test_db.commit()

        response = test_client.get("/api/repositories/", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        repo_data = next(r for r in data["repositories"] if r["id"] == repo.id)
        assert repo_data["has_schedule"] is True
        assert repo_data["schedule_enabled"] is True
        assert repo_data["schedule_name"] == "Daily Backup"
        assert repo_data["next_run"] is not None

    def test_list_repositories_unauthorized(self, test_client: TestClient):
        """Test listing repositories without authentication"""
        response = test_client.get("/api/repositories/")

        assert response.status_code == 401

    def test_list_repositories_no_auth(self, test_client: TestClient):
        """Test listing repositories without authentication returns 403"""
        response = test_client.get("/api/repositories/")

        assert response.status_code == 401

    def test_list_repositories_pagination(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test listing repositories with pagination"""
        # Create multiple repositories
        for i in range(5):
            repo = Repository(
                name=f"Pagination Repo {i}",
                path=f"/tmp/page-repo-{i}",
                encryption="none",
                compression="lz4",
                repository_type="local",
            )
            test_db.add(repo)
        test_db.commit()

        response = test_client.get(
            "/api/repositories/",
            params={"limit": 2, "offset": 0},
            headers=admin_headers,
        )

        assert response.status_code == 200

    def test_search_repositories_by_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test searching repositories by name"""
        repo = Repository(
            name="Searchable Repository",
            path="/tmp/search-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()

        response = test_client.get(
            "/api/repositories/", params={"search": "Searchable"}, headers=admin_headers
        )

        assert response.status_code == 200

    def test_get_repository_by_id(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting a specific repository"""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}", headers=admin_headers
        )

        assert response.status_code == 200

    # NOTE: Repository retrieval with stats is tested in integration tests
    # (test_api_repositories_integration.py) with real borg repositories

    def test_get_nonexistent_repository(self, test_client: TestClient, admin_headers):
        """Test getting a repository that doesn't exist"""
        response = test_client.get("/api/repositories/99999", headers=admin_headers)

        assert response.status_code == 404

    def test_get_repository_not_found(self, test_client: TestClient, admin_headers):
        """Test getting non-existent repository returns 404"""
        response = test_client.get("/api/repositories/99999", headers=admin_headers)

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"] == "backend.errors.repo.repositoryNotFound"
        )

    def test_get_repository_by_id_negative_id(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting repository with negative ID"""
        response = test_client.get("/api/repositories/-1", headers=admin_headers)

        assert response.status_code == 404

    def test_get_repository_details(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting repository details"""
        repo = Repository(
            name="Detail Test Repo",
            path="/tmp/detail-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            source_directories=json.dumps(["/home/user"]),
            exclude_patterns=json.dumps(["*.tmp"]),
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}", headers=admin_headers
        )

        assert response.status_code == 200
        data = response.json()
        repository = data.get("repository", data)
        assert repository["name"] == "Detail Test Repo"


@pytest.mark.unit
class TestRepositoriesCreate:
    """Test repository creation"""

    def test_create_local_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test creating local repository"""
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Local Backup Repo",
                    "path": "/tmp/local-repo",
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                    "source_directories": ["/tmp/source"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 200

    @pytest.mark.parametrize(
        ("directory_exists", "directory_writable", "parent_writable", "denied"),
        [
            (True, True, False, None),
            (True, False, True, "directory"),
            (False, False, False, "parent"),
            (False, False, True, None),
        ],
        ids=[
            "prepared-directory",
            "prepared-directory-unwritable",
            "missing-directory-denied",
            "missing-directory-allowed",
        ],
    )
    def test_create_host_repository_parent_permissions(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        monkeypatch,
        directory_exists,
        directory_writable,
        parent_writable,
        denied,
    ):
        repo_path = "/local/var/backups/borg-ui"
        parent_dir = "/local/var/backups"
        writable = {repo_path: directory_writable, parent_dir: parent_writable}
        real_isdir, real_access, real_makedirs = os.path.isdir, os.access, os.makedirs
        monkeypatch.setattr(
            os.path,
            "isdir",
            lambda path: directory_exists if path == repo_path else real_isdir(path),
        )
        monkeypatch.setattr(
            os,
            "access",
            lambda path, mode: writable.get(path, real_access(path, mode)),
        )
        monkeypatch.setattr(
            os,
            "makedirs",
            lambda path, **kwargs: (
                None if path == parent_dir else real_makedirs(path, **kwargs)
            ),
        )
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json=_base_repository_payload(path=repo_path),
                headers=admin_headers,
            )

        repository = test_db.query(Repository).filter_by(path=repo_path).one_or_none()
        if denied is None:
            assert response.status_code == 200, response.json()
            assert repository is not None
        else:
            assert response.status_code == 400, response.json()
            assert repository is None
            key, path = {
                "directory": ("directoryNotWritable", repo_path),
                "parent": ("parentDirectoryNotWritable", parent_dir),
            }[denied]
            assert response.json()["detail"] == {
                "key": f"backend.errors.repo.{key}",
                "params": {"path": path},
            }

    @pytest.mark.parametrize(
        ("existing_mode", "expected_status"),
        [("none", 400), ("repokey", 200)],
        ids=["mode-mismatch-rejected", "mode-match-accepted"],
    )
    def test_create_over_existing_repository_checks_encryption_mode(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        tmp_path,
        existing_mode,
        expected_status,
    ):
        repo_path = str(tmp_path / "existing")
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True, "already_existed": True}),
            ),
            patch(
                "app.api.repositories.verify_existing_repository",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "info": {"encryption": {"mode": existing_mode}},
                    }
                ),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json=_base_repository_payload(
                    path=repo_path, encryption="repokey", passphrase="secret"
                ),
                headers=admin_headers,
            )

        assert response.status_code == expected_status, response.json()
        repository = test_db.query(Repository).filter_by(path=repo_path).one_or_none()
        if expected_status == 200:
            assert repository is not None
        else:
            assert repository is None
            assert response.json()["detail"] == {
                "key": "backend.errors.repo.existingEncryptionMismatch",
                "params": {
                    "path": repo_path,
                    "existing": "none",
                    "requested": "repokey",
                },
            }

    def test_create_local_repository_persists_upload_ratelimit_default(
        self, test_client: TestClient, admin_headers, test_db
    ):
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Limited Upload Repo",
                    "path": "/tmp/upload-limit-repo",
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                    "upload_ratelimit_kib": 1536,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = test_db.query(Repository).filter_by(name="Limited Upload Repo").one()
        assert repo.upload_ratelimit_kib == 1536

        list_response = test_client.get("/api/repositories/", headers=admin_headers)
        data = list_response.json()
        created = next(item for item in data["repositories"] if item["id"] == repo.id)
        assert created["upload_ratelimit_kib"] == 1536

    def test_create_repository_rejects_non_positive_upload_ratelimit(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.post(
            "/api/repositories/",
            json={
                "name": "Invalid Upload Repo",
                "path": "/tmp/invalid-upload-limit-repo",
                "encryption": "none",
                "compression": "lz4",
                "repository_type": "local",
                "upload_ratelimit_kib": 0,
            },
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"] == {
            "key": "backend.errors.repo.invalidUploadLimit"
        }

    def test_create_repository_rejects_multiline_passphrase(
        self, test_client: TestClient, admin_headers
    ):
        """The remote path shlex-quotes the passphrase into a shell command and
        redacts echoed output line-by-line; a passphrase spanning lines would
        come back as fragments the masking pattern cannot match."""
        response = test_client.post(
            "/api/repositories/",
            json={
                "name": "Multiline Passphrase Repo",
                "path": "/tmp/multiline-pass-repo",
                "encryption": "repokey",
                "compression": "lz4",
                "repository_type": "local",
                "passphrase": "first line\nsecond line",
            },
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert "line breaks" in response.text

    def test_import_repository_rejects_multiline_passphrase(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.post(
            "/api/repositories/import",
            json={
                "name": "Multiline Passphrase Import",
                "path": "/tmp/multiline-pass-import",
                "encryption": "repokey",
                "passphrase": "first line\nsecond line",
            },
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert "line breaks" in response.text

    def test_create_ssh_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test creating SSH repository"""
        connection = SSHConnection(host="server", username="user", port=22)
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Remote SSH Repo",
                    "path": "/path/to/repo",
                    "encryption": "repokey",
                    "passphrase": "test-passphrase",
                    "compression": "zstd",
                    "connection_id": connection.id,
                    "source_directories": ["/tmp/source"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = test_db.query(Repository).filter_by(name="Remote SSH Repo").one()
        assert repo.connection_id == connection.id
        assert repo.repository_type == "ssh"

    def test_import_ssh_repository_stores_the_ssh_type(
        self, test_client: TestClient, admin_headers, test_db
    ):
        connection = SSHConnection(host="server", username="user", port=22)
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

        with (
            patch(
                "app.api.repositories.verify_existing_repository",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "info": {"encryption": {"mode": "none"}},
                    }
                ),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/import",
                json={
                    "name": "Imported SSH Repo",
                    "path": "/path/to/repo",
                    "connection_id": connection.id,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = test_db.query(Repository).filter_by(name="Imported SSH Repo").one()
        assert repo.connection_id == connection.id
        assert repo.repository_type == "ssh"

    def test_create_repository_init_failure_includes_borg_error(
        self, test_client: TestClient, admin_headers, tmp_path
    ):
        """Test initialization failures expose the underlying Borg error."""
        with patch(
            "app.api.repositories.initialize_borg_repository",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "return_code": 127,
                    "stdout": "",
                    "stderr": "remote: borg: command not found",
                }
            ),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Init Failure Repo",
                    "path": str(tmp_path / "repo"),
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                },
                headers=admin_headers,
            )

        # no Borg on the SSH host is the user's to fix
        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.failedToInitializeRepository"
        )
        assert response.json()["detail"]["params"]["error"] == (
            "remote: borg: command not found"
        )

    def test_create_agent_repository_queues_init_and_waits_before_success(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        agent = AgentMachine(
            name="Laptop",
            agent_id="agt_laptop",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        dispatch_init = AsyncMock(return_value=True)
        wait_for_init = AsyncMock(return_value={"status": "completed"})

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as initialize,
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                wait_for_init,
            ),
            patch(
                "app.api.repositories.dispatch_agent_job_best_effort",
                dispatch_init,
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Repo",
                    "path": "/agent/repo",
                    "encryption": "none",
                    "compression": "lz4",
                    "borg_version": 1,
                    "source_directories": ["/home/user/docs"],
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                    "upload_ratelimit_kib": 1024,
                },
                headers=admin_headers,
            )

        wait_for_init.assert_awaited_once()
        assert response.status_code == 200
        assert response.json()["repository"]["upload_ratelimit_kib"] == 1024
        initialize.assert_not_awaited()
        agent_job = test_db.query(AgentJob).one()
        assert agent_job.job_type == "repository"
        assert agent_job.payload["job_kind"] == "repository.init"
        assert agent_job.payload["repository"]["path"] == "/agent/repo"
        assert agent_job.payload["operation"]["encryption"] == "none"
        repo = test_db.query(Repository).filter_by(name="Agent Repo").first()
        dispatch_init.assert_awaited_once_with(
            test_db, agent_job, repository_id=repo.id
        )
        wait_for_init.assert_awaited_once_with(
            test_db, agent_job.id, timeout_seconds=300
        )
        assert repo.execution_target == "agent"
        assert repo.executor_type == "agent"
        assert repo.agent_machine_id == agent.id
        assert repo.path == "/agent/repo"

    def test_create_borg2_agent_repository_rejects_agent_without_borg2(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Borg1 Only",
            agent_id="agt_borg1_only",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
            borg_versions=[{"major": 1, "version": "1.2.4", "path": "/usr/bin/borg"}],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"status": "completed"}),
            ),
            patch(
                "app.api.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(return_value=True),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Borg2 Repo",
                    "path": "/agent/borg2-repo",
                    "encryption": "repokey-aes-ocb",
                    "passphrase": "hunter2",
                    "compression": "lz4",
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                    "borg_version": 2,
                },
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.agentBorg2Unavailable"
        )
        assert test_db.query(AgentJob).count() == 0
        assert (
            test_db.query(Repository).filter_by(name="Agent Borg2 Repo").first() is None
        )

    def test_create_borg2_agent_repository_rejects_outdated_borg2(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Old Borg2",
            agent_id="agt_old_borg2",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
            borg_versions=[
                {"major": 2, "version": "2.0.0b24", "path": "/usr/local/bin/borg2"}
            ],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"status": "completed"}),
            ),
            patch(
                "app.api.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(return_value=True),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Borg2 Repo",
                    "path": "/agent/borg2-repo",
                    "encryption": "repokey-aes-ocb",
                    "passphrase": "hunter2",
                    "compression": "lz4",
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                    "borg_version": 2,
                },
                headers=admin_headers,
            )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail["key"] == "backend.errors.repo.agentBorg2TooOld"
        # the minimum is the server's own Borg 2 (#1306), not a constant
        assert detail["params"]["version"] == "2.0.0b24"
        assert detail["params"]["minimum"] == CURRENT_VERSIONS["2"]
        assert detail["params"]["flags"] == (
            "--reinstall --borg-version 2 --borg-source server"
        )
        assert test_db.query(AgentJob).count() == 0

    def test_create_borg2_agent_repository_allows_agent_reporting_borg2(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Borg2 Capable",
            agent_id="agt_borg2_capable",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
            borg_versions=[
                {"major": 1, "version": "1.4.5", "path": "/usr/local/bin/borg"},
                {
                    "major": 2,
                    "version": CURRENT_VERSIONS["2"],
                    "path": "/usr/local/bin/borg2",
                },
            ],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"status": "completed"}),
            ),
            patch(
                "app.api.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(return_value=True),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Borg2 Repo",
                    "path": "/agent/borg2-repo",
                    "encryption": "repokey-aes-ocb",
                    "passphrase": "hunter2",
                    "compression": "lz4",
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                    "borg_version": 2,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        agent_job = test_db.query(AgentJob).one()
        assert agent_job.payload["repository"]["borg_version"] == 2
        assert agent_job.payload["operation"]["encryption"] == "repokey-aes-ocb"

    def test_create_agent_repository_init_failure_deletes_record(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Laptop",
            agent_id="agt_laptop_init_failure",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        wait_for_init = AsyncMock(
            side_effect=HTTPException(
                status_code=502,
                detail={
                    "key": "backend.errors.agents.repositoryOperationFailed",
                    "message": "agent init failed",
                },
            )
        )

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as initialize,
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                wait_for_init,
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Init Failure Repo",
                    "path": "/agent/fails-init",
                    "encryption": "none",
                    "compression": "lz4",
                    "source_directories": ["/home/user/docs"],
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                },
                headers=admin_headers,
            )

        assert response.status_code == 502
        initialize.assert_not_awaited()
        assert (
            test_db.query(Repository).filter_by(name="Agent Init Failure Repo").first()
            is None
        )
        agent_job = test_db.query(AgentJob).one()
        assert agent_job.job_type == "repository"
        assert agent_job.payload["job_kind"] == "repository.init"
        assert agent_job.payload["repository"]["path"] == "/agent/fails-init"
        assert agent_job.payload["operation"]["encryption"] == "none"

    def test_create_agent_repository_unexpected_init_failure_deletes_record(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Laptop",
            agent_id="agt_laptop_init_crash",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as initialize,
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(side_effect=RuntimeError("agent init crashed")),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Init Crash Repo",
                    "path": "/agent/init-crash",
                    "encryption": "none",
                    "compression": "lz4",
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                },
                headers=admin_headers,
            )

        assert response.status_code == 500
        initialize.assert_not_awaited()
        assert (
            test_db.query(Repository).filter_by(name="Agent Init Crash Repo").first()
            is None
        )
        agent_job = test_db.query(AgentJob).one()
        assert agent_job.payload["job_kind"] == "repository.init"

    def test_create_agent_repository_without_source_paths(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Laptop",
            agent_id="agt_laptop_no_sources",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as initialize,
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"status": "completed"}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Repo Without Sources",
                    "path": "/agent/repo-no-sources",
                    "encryption": "none",
                    "compression": "lz4",
                    "execution_target": "agent",
                    "agent_machine_id": agent.id,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        initialize.assert_not_awaited()
        repo = (
            test_db.query(Repository).filter_by(name="Agent Repo Without Sources").one()
        )
        assert repo.execution_target == "agent"
        assert repo.executor_type == "agent"
        assert repo.agent_machine_id == agent.id
        assert repo.source_directories is None
        assert repo.source_locations is None
        assert repo.source_ssh_connection_id is None

    def test_create_agent_repository_rejects_ssh_target_axis(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Pi Agent",
            agent_id="agt_pi",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        connection = SSHConnection(host="pi.local", username="borg", port=22)
        test_db.add_all([agent, connection])
        test_db.commit()
        test_db.refresh(agent)
        test_db.refresh(connection)

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as initialize,
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Pi Agent SSH Repo",
                    "path": "/backups/pi",
                    "encryption": "none",
                    "compression": "lz4",
                    "source_directories": ["/home/pi"],
                    "executor_type": "agent",
                    "execution_target": "local",
                    "agent_machine_id": agent.id,
                    "connection_id": connection.id,
                },
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.agentRepositorySshUnsupported"
        )
        initialize.assert_not_awaited()
        assert (
            test_db.query(Repository).filter_by(name="Pi Agent SSH Repo").first()
            is None
        )

    def test_create_agent_repository_without_source_paths_remains_supported(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Path Owner",
            agent_id="agt_path_owner",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as initialize,
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"status": "completed"}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent Empty Source Repo",
                    "path": "/backups/agent-empty",
                    "encryption": "none",
                    "compression": "lz4",
                    "executor_type": "agent",
                    "agent_machine_id": agent.id,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        initialize.assert_not_awaited()
        repo = test_db.query(Repository).filter_by(name="Agent Empty Source Repo").one()
        assert repo.executor_type == "agent"
        assert repo.execution_target == "agent"
        assert repo.connection_id is None
        assert repo.repository_type == "local"

    def test_create_agent_repository_accepts_ssh_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Agent repos may target ssh:// with an explicit ``execution_target=ssh``;
        the agent uses its own SSH credentials, so the server accepts it."""
        agent = AgentMachine(
            name="SSH Owner",
            agent_id="agt_ssh_owner",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"status": "completed"}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Agent SSH Repo",
                    "path": "ssh://u123456@u123456.your-storagebox.de:23/./repo",
                    "encryption": "none",
                    "compression": "lz4",
                    "source_directories": ["/data"],
                    "executor_type": "agent",
                    "execution_target": "ssh",
                    "agent_machine_id": agent.id,
                    "borg_version": 1,
                    "remote_path": "borg-1.4",
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = test_db.query(Repository).filter_by(name="Agent SSH Repo").one()
        assert repo.executor_type == "agent"
        assert repo.execution_target == "agent"
        assert repo.path == "ssh://u123456@u123456.your-storagebox.de:23/./repo"
        assert repo.borg_version == 1
        assert repo.remote_path == "borg-1.4"
        assert repo.connection_id is None

    def test_update_agent_repository_rejects_ssh_target(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Update Agent",
            agent_id="agt_update",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        connection = SSHConnection(host="update.local", username="borg", port=22)
        repo = Repository(
            name="Update Agent Repo",
            path="/agent/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, connection, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)
        test_db.refresh(connection)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"connection_id": connection.id},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.agentRepositorySshUnsupported"
        )
        test_db.refresh(repo)
        assert repo.connection_id is None
        assert repo.repository_type == "local"

    def test_agent_repository_check_route_enqueues_instead_of_queueing_the_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Phase 5: the check route no longer has an agent branch. It enqueues
        an operation, and `BorgRouter.check` inside the executor is what
        queues the agent job when the runner starts the work."""
        agent = _agent_machine_with_capabilities("repository.check")
        repo = Repository(
            name="Agent check Repo",
            path="/agent/check/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.services.operations.executors.maintenance.BorgRouter"
        ) as router:
            router.return_value.check = AsyncMock()
            response = test_client.post(
                f"/api/repositories/{repo.id}/check",
                json={"max_duration": 600},
                headers=admin_headers,
            )

        assert response.status_code == 200
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.kind == "check"
        assert op.repository_id == repo.id
        assert op.params["max_duration"] == 600

    def test_agent_repository_prune_route_enqueues_instead_of_queueing_the_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Phase 5: the prune route no longer has an agent branch. It enqueues
        an operation, and `BorgRouter.prune` inside the executor is what
        queues the agent job when the runner starts the work."""
        agent = _agent_machine_with_capabilities("repository.prune")
        repo = Repository(
            name="Agent prune Repo",
            path="/agent/prune/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.services.operations.executors.maintenance.BorgRouter"
        ) as router:
            router.return_value.prune = AsyncMock()
            response = test_client.post(
                f"/api/repositories/{repo.id}/prune",
                json={"keep_daily": 7, "dry_run": False},
                headers=admin_headers,
            )

        assert response.status_code == 200
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.kind == "prune"
        assert op.repository_id == repo.id
        assert op.params["keep_daily"] == 7

    def test_agent_repository_compact_route_enqueues_instead_of_queueing_the_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Phase 5: the compact route no longer has an agent branch. It
        enqueues an operation, and `BorgRouter.compact` inside the executor is
        what queues the agent job when the runner starts the work."""
        agent = _agent_machine_with_capabilities("repository.compact")
        repo = Repository(
            name="Agent compact Repo",
            path="/agent/compact/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.services.operations.executors.maintenance.BorgRouter"
        ) as router:
            router.return_value.compact = AsyncMock()
            response = test_client.post(
                f"/api/repositories/{repo.id}/compact",
                headers=admin_headers,
            )

        assert response.status_code == 200
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.kind == "compact"
        assert op.repository_id == repo.id

    def test_agent_repository_info_queues_agent_job_and_returns_existing_shape(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = _agent_machine_with_capabilities("repository.info")
        repo = Repository(
            name="Agent Info Repo",
            path="/agent/info/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)
        _set_operation_timeouts(test_db, info_timeout=615, list_timeout=627)

        with (
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(
                    return_value={
                        "data": {
                            "repository": {"id": "abc"},
                            "cache": {},
                            "encryption": {"mode": "none"},
                            "archives": [
                                {"name": "archive-1", "stats": {"nfiles": 3}},
                            ],
                        }
                    }
                ),
            ) as wait_for_agent,
            patch(
                "app.api.repositories._run_repository_command",
                new=AsyncMock(return_value=(0, b"{}", b"")),
            ) as run_local,
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200
        info = response.json()["info"]
        assert info["repository"] == {"id": "abc"}
        # The dialog needs the archive list (esp. the Borg 2 stats view); Borg 2
        # `info --json` already carries it with per-archive stats.
        assert info["archives"] == [{"name": "archive-1", "stats": {"nfiles": 3}}]
        agent_job = test_db.query(AgentJob).one()
        assert agent_job.payload["job_kind"] == "repository.info"
        wait_for_agent.assert_awaited_once_with(
            test_db, agent_job.id, timeout_seconds=615
        )
        run_local.assert_not_called()

    def test_agent_repository_info_normalizes_borg2_encryption(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The route the info dialog actually calls for an agent repository.

        BorgApiClient sends every agent repo to the v1 path regardless of Borg
        major (`v = execution_target === 'agent' ? '' : ...`), so a fix that only
        landed on /api/v2/repositories left the dialog showing "N/A". The
        encryption block is verbatim from `borg2 info --json` on 2.0.0b25.
        """
        agent = _agent_machine_with_capabilities("repository.info")
        repo = Repository(
            name="Agent Borg2 Repo",
            path="/agent/borg2/repo",
            encryption="repokey-aes-ocb",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
            borg_version=2,
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(
                    return_value={
                        "data": {
                            "repository": {"id": "abc"},
                            "cache": {},
                            "encryption": {
                                "encryption": "aes256-ocb",
                                "id_hash": "sha256",
                            },
                            "archives": [],
                        }
                    }
                ),
            ),
            patch(
                "app.api.repositories._run_repository_command",
                new=AsyncMock(return_value=(0, b"{}", b"")),
            ),
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json()["info"]["encryption"] == {
            "encryption": "aes256-ocb",
            "id_hash": "sha256",
            "mode": "aes256-ocb",
        }

    def test_agent_repository_info_syncs_archive_stats_to_the_row(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The live case: stats refresh wrote 1, a backup finished, the info
        click showed 2 in the dialog while the card kept rendering the stale
        stored count. The info route now writes the list it fetched back."""
        agent = _agent_machine_with_capabilities("repository.info")
        repo = Repository(
            name="Agent Sync Repo",
            path="/agent/sync/repo",
            encryption="repokey-aes-ocb",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
            borg_version=2,
            archive_count=1,
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch(
                "app.api.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(
                    return_value={
                        "data": {
                            "repository": {"id": "abc"},
                            "cache": {},
                            "encryption": {
                                "encryption": "aes256-ocb",
                                "id_hash": "sha256",
                            },
                            "archives": [
                                {
                                    "name": "k8s-borg",
                                    "start": "2026-08-19T20:03:15.388152+02:00",
                                },
                                {
                                    "name": "k8s-borg",
                                    "start": "2026-08-19T21:03:18.624537+02:00",
                                },
                            ],
                        }
                    }
                ),
            ),
            patch(
                "app.api.repositories._run_repository_command",
                new=AsyncMock(return_value=(0, b"{}", b"")),
            ),
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.archive_count == 2
        assert repo.last_backup == datetime(2026, 8, 19, 19, 3, 18, 624537)

    @pytest.mark.parametrize(
        "refused_job, raise_busy, expect_raise, expect_result",
        [
            # the list is refused with nothing in hand: raised for the runner
            # to defer, swallowed for a route ("not refreshed")
            ("repository.list_archives", True, True, None),
            ("repository.list_archives", False, False, False),
            # a later job is refused with the listing in hand: never raised,
            # since a deferral would repeat the listing; it only costs what
            # the refused job would have added
            ("repository.rinfo", True, False, True),
            ("repository.rinfo", False, False, True),
            ("repository.storage_usage", True, False, True),
            ("repository.storage_usage", False, False, True),
            ("repository.disk_usage", True, False, True),
            ("repository.disk_usage", False, False, True),
        ],
    )
    async def test_agent_stats_refresh_and_the_admission_refusal(
        self, test_db, refused_job, raise_busy, expect_raise, expect_result
    ):
        from fastapi import HTTPException

        from app.api.repositories import _update_agent_repository_stats

        capabilities = ["repository.list_archives", "repository.rinfo"]
        if refused_job in ("repository.storage_usage", "repository.disk_usage"):
            capabilities.append(refused_job)
        agent = _agent_machine_with_capabilities(*capabilities)
        repo = Repository(
            name="Busy Agent Repo",
            path="/agent/busy/repo",
            encryption="repokey-blake2",
            executor_type="agent",
            execution_target="agent",
            repository_type="local",
            archive_count=5,
            total_size="9.0 GB",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        refusal = HTTPException(
            status_code=409,
            detail={"key": "backend.errors.jobs.repositoryOperationActive"},
        )

        def queue(db, r, **kw):
            if kw["job_kind"] == refused_job:
                raise refusal
            return SimpleNamespace(id=1)

        listing = json.dumps([{"name": "a1", "time": "2026-09-01T01:00:00"}])
        rinfo = json.dumps({"encryption": {"mode": "repokey-blake2"}})

        async def wait(db, job_id, **kw):
            # the list answers first, then repo-info; a size probe that still
            # runs afterwards gets the repo-info text, which is not a du line
            wait.calls += 1
            return {"return_code": 0, "stdout": listing if wait.calls == 1 else rinfo}

        wait.calls = 0
        with (
            patch(
                "app.services.repository_executor.queue_agent_repository_operation_job",
                side_effect=queue,
            ),
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.services.repository_executor.wait_for_agent_repository_operation_job",
                new=wait,
            ),
        ):
            if expect_raise:
                with pytest.raises(HTTPException) as raised:
                    await _update_agent_repository_stats(
                        repo, test_db, raise_busy=raise_busy
                    )
                assert raised.value is refusal
            else:
                result = await _update_agent_repository_stats(
                    repo, test_db, raise_busy=raise_busy
                )
                assert bool(result) is expect_result

        test_db.refresh(repo)
        # a refused list writes nothing; after it the listing is written and
        # the size left alone
        expected_count = 5 if refused_job == "repository.list_archives" else 1
        assert (repo.archive_count, repo.total_size) == (expected_count, "9.0 GB")

    @pytest.mark.parametrize(
        "timed_out_job, claimed, raise_busy",
        [
            ("repository.list_archives", False, False),
            ("repository.list_archives", False, True),
            ("repository.list_archives", True, False),
            ("repository.rinfo", False, False),
            ("repository.rinfo", True, True),
            ("repository.storage_usage", False, False),
            ("repository.disk_usage", False, False),
        ],
    )
    async def test_agent_stats_refresh_abandons_a_job_it_stopped_waiting_for(
        self, test_db, timed_out_job, claimed, raise_busy
    ):
        """A queued job the server no longer waits for would be refused as a
        duplicate by every later refresh, and the reaper never reaps a
        queued job; the refresh cancels it on its way out. A job the agent
        already runs is left to it: its result warms the next attempt. Real
        jobs through the real queue, so admission sees what it would see in
        production. A timeout is not the admission's refusal, so `raise_busy`
        changes nothing here."""
        from fastapi import HTTPException

        from app.api.repositories import _update_agent_repository_stats
        from app.database.models import AgentJob
        from app.services.job_admission import (
            ensure_repository_admission,
            operation_for_agent_job_kind,
        )

        capabilities = ["repository.list_archives", "repository.rinfo"]
        if timed_out_job in ("repository.storage_usage", "repository.disk_usage"):
            capabilities.append(timed_out_job)
        agent = _agent_machine_with_capabilities(*capabilities)
        repo = Repository(
            name="Slow Agent Repo",
            path="/agent/slow/repo",
            encryption="repokey-blake2",
            executor_type="agent",
            execution_target="agent",
            repository_type="local",
            archive_count=5,
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()

        async def wait(db, job_id, **kw):
            job = db.get(AgentJob, job_id)
            if job.payload["job_kind"] == timed_out_job:
                if claimed:
                    # the agent picked it up just before the server gave up
                    job.status = "claimed"
                    db.commit()
                raise HTTPException(status_code=504, detail="timed out")
            job.status = "completed"
            db.commit()
            if job.payload["job_kind"] == "repository.list_archives":
                return {"return_code": 0, "stdout": "[]"}
            return {"return_code": 0, "stdout": json.dumps({"encryption": {}})}

        with (
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_cancel_if_connected",
                new=AsyncMock(return_value=True),
            ) as cancel,
            patch(
                "app.services.repository_executor.wait_for_agent_repository_operation_job",
                new=wait,
            ),
        ):
            ok = await _update_agent_repository_stats(
                repo, test_db, raise_busy=raise_busy
            )

        # the list timing out ends the refresh; a later job timing out only
        # costs what it would have added
        assert bool(ok) is (timed_out_job != "repository.list_archives")
        assert cancel.await_count == 0
        if claimed:
            # the agent is running it: left alone, the reaper's if the agent
            # is gone
            live = test_db.query(AgentJob).filter(AgentJob.status == "claimed").one()
            assert live.payload["job_kind"] == timed_out_job
        else:
            abandoned = (
                test_db.query(AgentJob).filter(AgentJob.status == "canceled").one()
            )
            assert abandoned.payload["job_kind"] == timed_out_job
            # nothing of this refresh blocks the next one
            for kind in capabilities:
                ensure_repository_admission(
                    test_db, repo, operation_for_agent_job_kind(kind)
                )

    async def test_agent_stats_refresh_raises_the_refusal_the_real_admission_makes(
        self, test_db
    ):
        """No hand-built 409: a list job of an earlier refresh is still queued,
        so the real admission refuses this refresh's list as its duplicate,
        and that refusal is what the runner gets to defer on."""
        from fastapi import HTTPException

        from app.api.repositories import _update_agent_repository_stats
        from app.services.operations.runner import repository_busy
        from app.services.repository_executor import (
            queue_agent_repository_operation_job,
        )

        agent = _agent_machine_with_capabilities(
            "repository.list_archives", "repository.rinfo"
        )
        repo = Repository(
            name="Contended Agent Repo",
            path="/agent/contended/repo",
            encryption="repokey-blake2",
            executor_type="agent",
            execution_target="agent",
            repository_type="local",
            archive_count=5,
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        earlier = queue_agent_repository_operation_job(
            test_db, repo, job_kind="repository.list_archives"
        )
        assert earlier.status == "queued"

        with (
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.services.repository_executor.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"return_code": 0, "stdout": "[]"}),
            ),
        ):
            with pytest.raises(HTTPException) as raised:
                await _update_agent_repository_stats(repo, test_db, raise_busy=True)
            assert repository_busy(raised.value)
            assert raised.value.detail["params"]["active_job_id"] == earlier.id
            assert not await _update_agent_repository_stats(repo, test_db)

        test_db.refresh(repo)
        assert repo.archive_count == 5

    async def test_agent_stats_refresh_keeps_count_when_list_job_fails(self, test_db):
        # A completed list job can still carry a non-zero borg exit with no
        # stdout (-> []). That must not wipe the stored archive_count to 0.
        from app.api.repositories import _update_agent_repository_stats

        agent = _agent_machine_with_capabilities(
            "repository.list_archives", "repository.rinfo"
        )
        repo = Repository(
            name="Agent Stats Repo",
            path="/agent/stats/repo",
            encryption="repokey-blake2",
            executor_type="agent",
            execution_target="agent",
            repository_type="local",
            archive_count=5,
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        # _update_agent_repository_stats imports these at function scope from the
        # service modules, so patch them at the source (not on app.api.repositories).
        rinfo_stdout = json.dumps({"encryption": {"mode": "repokey-blake2"}})
        with (
            patch(
                "app.services.repository_executor.queue_agent_repository_operation_job",
                side_effect=lambda db, r, **kw: SimpleNamespace(id=1),
            ),
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.services.repository_executor.wait_for_agent_repository_operation_job",
                new=AsyncMock(
                    side_effect=[
                        {"return_code": 4},  # list failed -> [] , must be ignored
                        {"return_code": 0, "stdout": rinfo_stdout},  # rinfo ok
                    ]
                ),
            ),
        ):
            ok = await _update_agent_repository_stats(repo, test_db)

        assert bool(ok) is True
        test_db.refresh(repo)
        assert repo.archive_count == 5  # preserved, not overwritten with 0

    @pytest.mark.asyncio
    async def test_agent_stats_refresh_interprets_archive_times_in_agent_zone(
        self, test_db
    ):
        # Borg reports archive times in the agent's local wall clock; the
        # refresh must convert them with the agent's reported zone instead of
        # assuming UTC (which pushed last_backup into the future).
        from app.api.repositories import _update_agent_repository_stats

        agent = _agent_machine_with_capabilities(
            "repository.list_archives", "repository.rinfo"
        )
        agent.timezone = "Europe/Berlin"
        repo = Repository(
            name="Agent Zone Repo",
            path="/agent/zone/repo",
            encryption="repokey-blake2",
            executor_type="agent",
            execution_target="agent",
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)

        list_stdout = json.dumps(
            {"archives": [{"name": "a1", "time": "2026-09-02T12:45:14"}]}
        )
        rinfo_stdout = json.dumps({"encryption": {"mode": "repokey-blake2"}})
        with (
            patch(
                "app.services.repository_executor.queue_agent_repository_operation_job",
                side_effect=lambda db, r, **kw: SimpleNamespace(id=1),
            ),
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.services.repository_executor.wait_for_agent_repository_operation_job",
                new=AsyncMock(
                    side_effect=[
                        {"return_code": 0, "stdout": list_stdout},
                        {"return_code": 0, "stdout": rinfo_stdout},
                    ]
                ),
            ),
        ):
            ok = await _update_agent_repository_stats(repo, test_db)

        assert bool(ok) is True
        test_db.refresh(repo)
        # 12:45 CEST (UTC+2 on this date) stored as naive UTC.
        assert repo.last_backup == datetime(2026, 9, 2, 10, 45, 14)

    def test_agent_repository_list_archives_queues_agent_job(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = _agent_machine_with_capabilities("repository.list_archives")
        repo = Repository(
            name="Agent Archives Repo",
            path="/agent/archives/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        test_db.commit()
        test_db.refresh(repo)
        _set_operation_timeouts(test_db, info_timeout=615, list_timeout=627)

        with patch(
            "app.api.repositories.wait_for_agent_repository_operation_job",
            new=AsyncMock(return_value={"data": {"archives": [{"name": "archive-1"}]}}),
        ) as wait_for_agent:
            response = test_client.get(
                f"/api/repositories/{repo.id}/archives/live", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json()["archives"][0]["name"] == "archive-1"
        agent_job = test_db.query(AgentJob).one()
        assert agent_job.payload["job_kind"] == "repository.list_archives"
        wait_for_agent.assert_awaited_once_with(
            test_db, agent_job.id, timeout_seconds=627
        )

    def test_agent_job_completion_updates_repository_maintenance_job(
        self, test_client: TestClient, admin_headers, test_db
    ):
        raw_token = "borgui_agent_secret"
        agent = AgentMachine(
            name="Agent Complete",
            agent_id="agt_complete",
            token_hash=get_password_hash(raw_token),
            token_prefix=raw_token[:20],
            status="online",
            capabilities=["repository.check"],
        )
        repo = Repository(
            name="Agent Complete Repo",
            path="/agent/complete/repo",
            encryption="none",
            compression="lz4",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=1,
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        repo.agent_machine_id = agent.id
        check_job = seed_job_operation(
            test_db, "check", repository_id=repo.id, repository_path=repo.path
        )
        test_db.commit()
        test_db.refresh(check_job)
        agent_job = agent_maintenance_job(
            test_db, agent, "check", check_job.id, repository=repo
        )
        test_db.refresh(agent_job)

        response = test_client.post(
            f"/api/agents/jobs/{agent_job.id}/complete",
            json={"result": {"return_code": 0}},
            headers={AGENT_AUTH_HEADER: f"Bearer {raw_token}"},
        )

        assert response.status_code == 200
        test_db.refresh(check_job)
        test_db.refresh(repo)
        assert check_job.status == "completed"
        assert resolve_maintenance_job(test_db, check_job.id, "check").progress == 100
        assert repo.last_check is not None

    def test_create_repository_missing_name(
        self, test_client: TestClient, admin_headers
    ):
        """Test creating repository without name"""
        response = test_client.post(
            "/api/repositories/",
            json={"path": "/tmp/test-repo", "encryption": "none", "compression": "lz4"},
            headers=admin_headers,
        )

        assert response.status_code == 422  # Validation error

    def test_create_repository_missing_path(
        self, test_client: TestClient, admin_headers
    ):
        """Test creating repository without path"""
        response = test_client.post(
            "/api/repositories/",
            json={"name": "No Path Repo", "encryption": "none", "compression": "lz4"},
            headers=admin_headers,
        )

        assert response.status_code == 422

    def test_create_repository_invalid_encryption(
        self, test_client: TestClient, admin_headers
    ):
        """Test creating repository with invalid encryption type"""
        response = test_client.post(
            "/api/repositories/",
            json={
                "name": "Invalid Encryption",
                "path": "/tmp/test-repo",
                "encryption": "invalid-encryption-type",
                "compression": "lz4",
                "repository_type": "local",
            },
            headers=admin_headers,
        )

        assert response.status_code == 400

    def test_create_repository_with_source_directories(
        self, test_client: TestClient, admin_headers
    ):
        """Test creating repository with source directories"""
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Multi Source Repo",
                    "path": "/tmp/multi-source",
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                    "source_directories": ["/home/user/docs", "/home/user/photos"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 200

    def test_create_repository_with_multiple_source_locations(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Repositories can persist source groups from multiple machines."""
        source_a = SSHConnection(host="server-a.example", username="backup-a", port=22)
        source_b = SSHConnection(
            host="server-b.example", username="backup-b", port=2222
        )
        test_db.add_all([source_a, source_b])
        test_db.commit()
        test_db.refresh(source_a)
        test_db.refresh(source_b)
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_a.id,
                "agent_machine_id": None,
                "paths": ["/home/app/data"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_b.id,
                "agent_machine_id": None,
                "paths": ["/var/lib/service"],
            },
        ]

        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Grouped Source Repo",
                    "path": "/tmp/grouped-source",
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                    "source_directories": [
                        "/srv/app",
                        "/home/app/data",
                        "/var/lib/service",
                    ],
                    "source_locations": source_locations,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Grouped Source Repo")
            .one()
        )
        assert json.loads(repo.source_directories) == [
            "/srv/app",
            "/home/app/data",
            "/var/lib/service",
        ]
        assert repo.source_ssh_connection_id is None
        assert json.loads(repo.source_locations) == source_locations

    def test_create_repository_with_exclude_patterns(
        self, test_client: TestClient, admin_headers
    ):
        """Test creating repository with exclude patterns"""
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Exclude Patterns Repo",
                    "path": "/tmp/exclude-repo",
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                    "exclude_patterns": ["*.tmp", "*.cache", "node_modules/"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 200

    def test_create_repository_without_source_fields_stays_storage_only(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test basic repository creation does not persist legacy backup source fields"""
        with (
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Storage Only Repo",
                    "path": "/tmp/storage-only-repo",
                    "encryption": "none",
                    "compression": "lz4",
                    "repository_type": "local",
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Storage Only Repo")
            .one()
        )
        assert repo.source_directories is None
        assert repo.exclude_patterns is None
        assert repo.source_ssh_connection_id is None

    def test_create_repository_validation_error(
        self, test_client: TestClient, admin_headers
    ):
        """Test repository creation with missing required fields returns 422"""
        response = test_client.post(
            "/api/repositories/",
            json={"name": "Incomplete Repo"},  # Missing path, encryption, etc.
            headers=admin_headers,
        )

        assert response.status_code == 422  # Validation error

    def test_create_repository_no_auth(self, test_client: TestClient):
        """Test creating repository without authentication returns 403"""
        response = test_client.post(
            "/api/repositories/",
            json={"name": "Test", "path": "/test", "encryption": "none"},
        )

        assert response.status_code == 401

    def test_create_repository_delegates_borg2_payloads_to_v2_api(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        with patch(
            "app.api.v2.repositories._rcreate",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "already_existed": False,
                    "stdout": "",
                    "stderr": "",
                }
            ),
        ):
            response = test_client.post(
                "/api/repositories/",
                json={
                    "name": "Delegated Borg2 Repo",
                    "path": "/tmp/delegated-borg2-repo",
                    "borg_version": 2,
                    "encryption": "repokey-aes-ocb",
                    "compression": "lz4",
                    "source_directories": ["/data/source"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Delegated Borg2 Repo")
            .first()
        )
        assert repo is not None
        assert repo.borg_version == 2
        assert repo.encryption == "repokey-aes-ocb"

    def test_legacy_prune_route_dispatches_v2_repo_via_router(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = Repository(
            **_base_repository_payload(name="Legacy Prune V2", borg_version=2)
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.api.repositories.BorgRouter.prune", new_callable=AsyncMock
        ) as mock_prune:
            response = test_client.post(
                f"/api/repositories/{repo.id}/prune",
                json={"keep_daily": 7, "keep_within": "1d", "dry_run": True},
                headers=admin_headers,
            )

        assert response.status_code == 200
        mock_prune.assert_awaited_once()
        args = mock_prune.await_args.args
        kwargs = mock_prune.await_args.kwargs
        routed_keep_within = kwargs.get("keep_within")
        if routed_keep_within is None and len(args) >= 9:
            routed_keep_within = args[8]
        assert routed_keep_within == "1d"

    def test_prune_dry_run_closes_its_operation_when_the_router_raises(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The dry-run preview runs inline on an operation created `running`.
        A router error must close that row, or it blocks the repository via
        admission control until the next restart."""
        repo = Repository(**_base_repository_payload(name="Dry Run Prune"))
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.api.repositories.BorgRouter.prune",
            new=AsyncMock(side_effect=RuntimeError("agent prune failed: refused")),
        ):
            response = test_client.post(
                f"/api/repositories/{repo.id}/prune",
                json={"keep_daily": 7, "dry_run": True},
                headers=admin_headers,
            )

        assert response.status_code == 500
        test_db.expire_all()
        prune = test_db.query(Operation).filter(Operation.kind == "prune").one()
        assert prune.status == "failed"
        assert prune.error_message == "agent prune failed: refused"
        assert prune.completed_at is not None

    def test_prune_dry_run_on_an_agent_repository_records_the_refusal(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """End to end through the router: admission refuses the agent job,
        the router fails the operation with the cause, and the route's own
        handler leaves that verdict alone."""
        from fastapi import HTTPException

        repo = Repository(
            **_base_repository_payload(name="Dry Run Agent Prune"),
            executor_type="agent",
            execution_target="agent",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        refused = HTTPException(
            status_code=409,
            detail={
                "key": "backend.errors.jobs.repositoryOperationActive",
                "params": {"active_operation": "list_archives"},
            },
        )

        with patch(
            "app.services.repository_executor.queue_agent_repository_operation_job",
            side_effect=refused,
        ):
            response = test_client.post(
                f"/api/repositories/{repo.id}/prune",
                json={"keep_daily": 7, "dry_run": True},
                headers=admin_headers,
            )

        assert response.status_code == 500
        test_db.expire_all()
        prune = test_db.query(Operation).filter(Operation.kind == "prune").one()
        assert prune.status == "failed"
        assert prune.error_message == (
            "agent job could not be queued: list_archives is active on the repository"
        )
        assert active_maintenance_operation(test_db, repo.id, "prune") is None

    def test_legacy_prune_route_rejects_non_string_keep_within(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(**_base_repository_payload(name="Invalid Keep Within"))
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/prune",
            json={"keep_within": ["1d"], "dry_run": True},
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.invalidPruneKeepWithin"
        )

    def test_create_repository_duplicate_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test creating repository with duplicate path"""
        # Create first repository
        repo = Repository(
            name="Existing",
            path="/duplicate/path",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()

        # Try to create second repository with same path
        response = test_client.post(
            "/api/repositories/",
            json={
                "name": "Duplicate",
                "path": "/duplicate/path",
                "encryption": "none",
                "repository_type": "local",
                "source_directories": ["/tmp/source"],
            },
            headers=admin_headers,
        )

        assert response.status_code == 400


@pytest.mark.unit
class TestRepositoriesUpdate:
    """Test repository update operations"""

    def test_update_repository_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test updating repository name"""
        repo = Repository(
            name="Old Name",
            path="/tmp/update-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"name": "New Name"},
            headers=admin_headers,
        )

        assert response.status_code == 200

    def test_update_repository_allows_local_storage_noop_on_community_plan(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = Repository(
            name="Community Local Repo",
            path="/tmp/community-local-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "exclude_patterns": ["*.tmp"],
                "storage_backend": "local",
            },
            headers=admin_headers,
        )

        assert response.status_code == 200, response.json()
        test_db.refresh(repo)
        assert repo.exclude_patterns == '["*.tmp"]'
        assert (
            test_db.query(RepositoryStorage)
            .filter(RepositoryStorage.repository_id == repo.id)
            .first()
            is None
        )

    def test_update_repository_requires_rclone_feature_to_enable_cloud_mirror(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = Repository(
            name="Community Mirror Repo",
            path="/tmp/community-mirror-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "storage_backend": "local",
                "cloud_mirror_enabled": True,
            },
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"] == {
            "key": "backend.errors.plan.featureNotAvailable",
            "feature": "rclone",
            "required": "pro",
            "current": "community",
        }

    def test_update_repository_compression(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test updating repository compression"""
        repo = Repository(
            name="Compression Test",
            path="/tmp/compression-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"compression": "zstd"},
            headers=admin_headers,
        )

        assert response.status_code == 200

    def _encrypted_repository(self, test_db, **overrides) -> Repository:
        values = {
            "name": "Passphrase Repo",
            "path": "/tmp/passphrase-repo",
            "encryption": "repokey",
            "compression": "lz4",
            "repository_type": "local",
            "passphrase": "old-passphrase",
        }
        values.update(overrides)
        repo = Repository(**values)
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        return repo

    def _stored_passphrase(self, test_db, repo: Repository) -> str:
        test_db.expire_all()
        return (
            test_db.query(Repository).filter(Repository.id == repo.id).one().passphrase
        )

    def test_update_repository_stores_new_passphrase(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A passphrase sent on update is verified, then stored encrypted."""
        repo = self._encrypted_repository(test_db)
        runs = []

        async def run(repository, db, cmd, timeout, **kwargs):
            runs.append((cmd, kwargs["passphrase"]))
            return 0, b"{}", b""

        serialized = []

        async def serialize(repo_id, operation, **kwargs):
            serialized.append((repo_id, kwargs))
            return await operation()

        with (
            patch("app.api.repositories._run_repository_command", new=run),
            patch(
                "app.api.repositories.run_serialized_repository_command",
                new=serialize,
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
            capture_logs() as logs,
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"passphrase": "new-passphrase"},
                headers=admin_headers,
            )

        assert response.status_code == 200
        # queued behind the other metadata commands of this repository
        assert serialized == [(repo.id, {})]
        assert "new-passphrase" not in response.text
        assert "new-passphrase" not in repr(logs)
        assert "Repository passphrase updated" in [log["event"] for log in logs]
        assert runs == [
            (["borg", "info", "--json", "/tmp/passphrase-repo"], "new-passphrase")
        ]
        assert self._stored_passphrase(test_db, repo) == "new-passphrase"
        raw = test_db.execute(
            text("SELECT passphrase FROM repositories WHERE id = :id"),
            {"id": repo.id},
        ).scalar_one()
        assert raw != "new-passphrase"

    @pytest.mark.parametrize(
        ("borg_version", "expected_cmd"),
        [
            # Borg 1 takes the remote Borg command on the command line
            (
                1,
                [
                    "borg",
                    "--lock-wait",
                    REQUEST_LOCK_WAIT,
                    "info",
                    "--json",
                    "/tmp/passphrase-repo",
                    "--remote-path",
                    "/opt/borg",
                ],
            ),
            # Borg 2 reads it from BORG_REMOTE_PATH only; it has no
            # --remote-path, which would fail the check
            (2, ["borg2", "-r", "/tmp/passphrase-repo", "info", "--json"]),
        ],
    )
    def test_update_repository_verifies_passphrase_with_the_options_of_its_borg(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        borg_version,
        expected_cmd,
    ):
        _enable_borg_v2(test_db)
        repo = self._encrypted_repository(
            test_db,
            borg_version=borg_version,
            remote_path="/opt/borg",
            encryption="repokey-aes-ocb" if borg_version == 2 else "repokey",
        )
        process = SimpleNamespace(
            communicate=AsyncMock(return_value=(b"{}", b"")), returncode=0
        )

        async def serialize(repo_id, operation, **kwargs):
            return await operation()

        # Stopped at the process, so the command runs in the environment the
        # route prepares for it
        with (
            patch(
                "app.api.repositories.SessionLocal",
                new=sessionmaker(bind=test_db.get_bind()),
            ),
            patch(
                "app.api.repositories.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=process),
            ) as spawn,
            patch(
                "app.api.repositories.run_serialized_repository_command",
                new=serialize,
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"passphrase": "new-passphrase"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        assert spawn.call_count == 1
        assert list(spawn.call_args.args) == expected_cmd
        env = spawn.call_args.kwargs["env"]
        assert env["BORG_REMOTE_PATH"] == "/opt/borg"
        assert env["BORG_PASSPHRASE"] == "new-passphrase"

    @pytest.mark.parametrize(
        "payload",
        [
            {"name": "Renamed"},
            {"passphrase": None},
            {"passphrase": ""},
            {"passphrase": "   "},
            {"passphrase": "old-passphrase"},
        ],
    )
    def test_update_repository_keeps_passphrase_when_blank_or_unchanged(
        self, test_client: TestClient, admin_headers, test_db, payload
    ):
        """The edit form submits a blank passphrase unless one was typed."""
        repo = self._encrypted_repository(test_db)
        run = AsyncMock(return_value=(0, b"{}", b""))

        with (
            patch("app.api.repositories._run_repository_command", new=run),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json=payload,
                headers=admin_headers,
            )

        assert response.status_code == 200
        run.assert_not_awaited()
        assert self._stored_passphrase(test_db, repo) == "old-passphrase"

    @pytest.mark.parametrize(
        "stderr,key",
        [
            (
                b"passphrase supplied in BORG_PASSPHRASE is incorrect.",
                "backend.errors.repo.encryptedPassphraseIncorrect",
            ),
            (
                b"Connection closed by remote host",
                "backend.errors.repo.failedToVerifyRepository",
            ),
            (b"", "backend.errors.repo.failedToVerifyRepository"),
        ],
    )
    def test_update_repository_refuses_passphrase_that_does_not_verify(
        self, test_client: TestClient, admin_headers, test_db, stderr, key
    ):
        """Nothing of the update is stored when the repository does not open."""
        repo = self._encrypted_repository(test_db)

        with (
            patch(
                "app.api.repositories._run_repository_command",
                new=AsyncMock(return_value=(2, b"", stderr)),
            ),
            capture_logs() as logs,
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"passphrase": "wrong-passphrase", "compression": "zstd"},
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert response.json()["detail"]["key"] == key
        if key == "backend.errors.repo.failedToVerifyRepository":
            assert response.json()["detail"]["params"]["error"] == (
                stderr.decode() or "Borg command exited with status 2"
            )
        assert "wrong-passphrase" not in response.text
        assert "wrong-passphrase" not in repr(logs)
        assert self._stored_passphrase(test_db, repo) == "old-passphrase"
        test_db.refresh(repo)
        assert repo.compression == "lz4"

    @pytest.mark.parametrize(
        "failure", [asyncio.TimeoutError(), RuntimeError("borg not found")]
    )
    def test_update_repository_refuses_passphrase_when_verification_cannot_run(
        self, test_client: TestClient, admin_headers, test_db, failure
    ):
        repo = self._encrypted_repository(test_db)

        with patch(
            "app.api.repositories._run_repository_command",
            new=AsyncMock(side_effect=failure),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"passphrase": "new-passphrase"},
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.failedToVerifyRepository"
        )
        assert self._stored_passphrase(test_db, repo) == "old-passphrase"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "passphrase,expected",
        [(None, "old-passphrase"), ("new-passphrase", "new-passphrase")],
    )
    async def test_repository_command_runs_with_the_passphrase_given(
        self, test_db, passphrase, expected
    ):
        from app.api.repositories import _run_repository_command

        repo = self._encrypted_repository(test_db)
        process = SimpleNamespace(
            communicate=AsyncMock(return_value=(b"{}", b"")), returncode=0
        )

        with patch(
            "app.api.repositories.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ) as spawn:
            await _run_repository_command(
                repo, test_db, ["borg", "info", repo.path], 5, passphrase=passphrase
            )

        assert spawn.call_args.kwargs["env"]["BORG_PASSPHRASE"] == expected
        assert repo.passphrase == "old-passphrase"

    def test_update_repository_refused_passphrase_stores_nothing(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Preparing the command can commit its session (a host key pinned
        on first use); nothing of the refused update may be part of that."""
        repo = self._encrypted_repository(test_db)
        command_sessions = sessionmaker(bind=test_db.get_bind())
        seen = []

        async def run(repository, db, cmd, timeout, **kwargs):
            seen.append(
                (db is not test_db, repository.passphrase, kwargs["passphrase"])
            )
            db.commit()
            return 2, b"", b"passphrase supplied in BORG_PASSPHRASE is incorrect."

        with (
            patch("app.api.repositories.SessionLocal", new=command_sessions),
            patch("app.api.repositories._run_repository_command", new=run),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={
                    "passphrase": "wrong-passphrase",
                    "remote_path": "/no/such/borg",
                    "compression": "zstd",
                },
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert seen == [(True, "old-passphrase", "wrong-passphrase")]
        assert self._stored_passphrase(test_db, repo) == "old-passphrase"
        test_db.refresh(repo)
        assert repo.remote_path is None
        assert repo.compression == "lz4"

    def test_update_repository_verifies_before_its_first_write(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Moving a repository back to the server rewrites its archives. The
        wait for Borg comes first, or it would hold the write lock of the
        database against every other writer."""
        from app.database.models import Archive

        repo = self._encrypted_repository(
            test_db,
            path="/repos/moved-back-passphrase",
            executor_type="agent",
            execution_target="agent",
        )
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id="id-moved-back",
                name="moved-back",
                series="nas",
                start=datetime(2026, 9, 1, 2),
                history_state="skipped",
            )
        )
        test_db.commit()
        command_sessions = sessionmaker(bind=test_db.get_bind())

        async def run(repository, db, cmd, timeout, **kwargs):
            # another writer, like a host key pinned on first use
            db.add(SSHConnection(host="writer.local", username="borg", port=22))
            db.commit()
            return 0, b"{}", b""

        from app.services.operations.executors import load_default_executors

        load_default_executors()
        with (
            patch("app.api.repositories.SessionLocal", new=command_sessions),
            patch("app.api.repositories._run_repository_command", new=run),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "server", "passphrase": "new-passphrase"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        assert self._stored_passphrase(test_db, repo) == "new-passphrase"
        archive = test_db.query(Archive).filter_by(repository_id=repo.id).one()
        assert archive.history_state == "pending"

    def test_update_direct_rclone_repository_refuses_wrong_passphrase(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The feature check of this repository type commits the session; a
        refused passphrase must not have been part of that commit."""
        repo = self._encrypted_repository(
            test_db,
            path="rclone:prod-s3:borg-ui/direct",
            encryption="repokey-aes-ocb",
            repository_type="rclone",
            execution_target="local",
            executor_type="server",
            borg_version=2,
            bypass_lock=True,
        )
        runs = []

        async def run(repository, db, cmd, timeout, **kwargs):
            runs.append(cmd)
            return 2, b"", b"passphrase supplied in BORG_PASSPHRASE is incorrect."

        with patch("app.api.repositories._run_repository_command", new=run):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"passphrase": "wrong-passphrase"},
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.encryptedPassphraseIncorrect"
        )
        # Borg 2 has no --bypass-lock
        assert len(runs) == 1
        assert "--bypass-lock" not in runs[0]
        assert self._stored_passphrase(test_db, repo) == "old-passphrase"

    def test_update_repository_verifies_with_the_settings_of_the_same_request(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = self._encrypted_repository(test_db)
        runs = []

        async def run(repository, db, cmd, timeout, **kwargs):
            runs.append(cmd)
            return 0, b"{}", b""

        with (
            patch("app.api.repositories._run_repository_command", new=run),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={
                    "passphrase": "new-passphrase",
                    "remote_path": "/usr/local/bin/borg",
                    "bypass_lock": True,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert runs == [
            [
                "borg",
                "info",
                "--json",
                "/tmp/passphrase-repo",
                "--remote-path",
                "/usr/local/bin/borg",
                "--bypass-lock",
            ]
        ]

    def test_update_repository_rejects_multiline_passphrase(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = self._encrypted_repository(test_db)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"passphrase": "first line\nsecond line"},
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert self._stored_passphrase(test_db, repo) == "old-passphrase"

    def test_update_agent_repository_stores_passphrase_unverified(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The agent runs Borg, so the server takes the value as given."""
        agent = AgentMachine(
            name="Passphrase Agent",
            agent_id="agt_passphrase",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="offline",
        )
        test_db.add(agent)
        test_db.commit()
        repo = self._encrypted_repository(
            test_db,
            path="/agent/passphrase-repo",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )
        run = AsyncMock(return_value=(2, b"", b"unused"))

        with (
            patch("app.api.repositories._run_repository_command", new=run),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"passphrase": "new-passphrase"},
                headers=admin_headers,
            )

        assert response.status_code == 200
        run.assert_not_awaited()
        assert self._stored_passphrase(test_db, repo) == "new-passphrase"

    def test_update_repository_path_change_opens_with_new_passphrase(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A changed path is opened once, with the passphrase of the same
        request, so a repository is not initialized over a stale one."""
        repo = self._encrypted_repository(test_db)
        verified_with = []

        async def verify(router, **kwargs):
            verified_with.append((router.repo.path, router.repo.passphrase))
            return {"success": True}

        initialize = AsyncMock(return_value={"success": True})
        run = AsyncMock(return_value=(0, b"{}", b""))
        with (
            patch("app.api.repositories.BorgRouter.verify_repository", new=verify),
            patch(
                "app.api.repositories.BorgRouter.initialize_repository",
                new=initialize,
            ),
            patch("app.api.repositories._run_repository_command", new=run),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={
                    "path": "/tmp/passphrase-repo-moved",
                    "passphrase": "new-passphrase",
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert verified_with == [("/tmp/passphrase-repo-moved", "new-passphrase")]
        initialize.assert_not_awaited()
        run.assert_not_awaited()
        assert self._stored_passphrase(test_db, repo) == "new-passphrase"

    def test_update_repository_upload_ratelimit_default(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Upload Limit Update",
            path="/tmp/upload-limit-update-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"upload_ratelimit_kib": 2048},
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.upload_ratelimit_kib == 2048

        detail_response = test_client.get(
            f"/api/repositories/{repo.id}", headers=admin_headers
        )
        assert detail_response.status_code == 200
        data = detail_response.json()
        repository = data.get("repository", data)
        assert repository["upload_ratelimit_kib"] == 2048

    def test_update_repository_rejects_non_positive_upload_ratelimit(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Invalid Upload Limit Update",
            path="/tmp/invalid-upload-limit-update-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"upload_ratelimit_kib": 0},
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"] == {
            "key": "backend.errors.repo.invalidUploadLimit"
        }

    def test_update_nonexistent_repository(
        self, test_client: TestClient, admin_headers
    ):
        """Test updating non-existent repository"""
        response = test_client.put(
            "/api/repositories/99999",
            json={"name": "Updated Name"},
            headers=admin_headers,
        )

        assert response.status_code == 404

    def test_update_repository_not_found(self, test_client: TestClient, admin_headers):
        """Test updating non-existent repository returns 404 or 403"""
        response = test_client.put(
            "/api/repositories/99999", json={"name": "Updated"}, headers=admin_headers
        )

        assert response.status_code == 404

    def test_update_repository_empty_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test updating repository with empty name"""
        repo = Repository(
            name="Original",
            path="/test/repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"name": ""},  # Empty name
            headers=admin_headers,
        )

        assert response.status_code == 200

    def test_moving_a_repository_back_to_the_server_reopens_its_history(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """An agent's archives carry `skipped` (no history run reaches them);
        once the server executes the repository the history stage exists
        again, so they go back to `pending` for the next index run, a
        `failed` one the listing had not marked yet with them."""
        from app.database.models import Archive

        repo = Repository(
            name="Moved Back",
            path="/repos/moved-back",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        for i, state in enumerate(("skipped", "failed", "indexed")):
            test_db.add(
                Archive(
                    repository_id=repo.id,
                    borg_id=f"id-{i}",
                    name=f"a{i}",
                    series="nas",
                    start=datetime(2026, 9, 1 + i, 2),
                    history_state=state,
                    history_attempts=3,
                )
            )
        test_db.commit()

        from app.services.operations.executors import load_default_executors

        load_default_executors()  # the queued run needs registered kinds
        with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "server"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        test_db.expire_all()
        rows = test_db.query(Archive).filter_by(repository_id=repo.id).all()
        assert sorted(a.history_state for a in rows) == [
            "indexed",
            "pending",
            "pending",
        ]
        assert all(
            a.history_attempts == 0 for a in rows if a.history_state == "pending"
        )

    def test_moving_back_to_the_server_queues_the_history_despite_a_running_listing(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The agent's listing may still be in flight when the repository
        moves back, and its chain has no history stage: the reopened
        archives would wait for the hourly reconcile. The run is queued
        anyway (the runner serialises it on the repository)."""
        from app.database.models import Archive, Operation

        repo = Repository(
            name="Moved Back Busy",
            path="/repos/moved-back-busy",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id="id-busy",
                name="busy",
                series="nas",
                start=datetime(2026, 9, 1, 2),
                history_state="skipped",
            )
        )
        listing = Operation(
            repository_id=repo.id,
            kind="archive_sync",
            category="index",
            status="running",
            trigger="followup",
            run_id="run-busy",
        )
        test_db.add(listing)
        test_db.commit()
        listing_id = listing.id

        from app.services.operations.executors import load_default_executors

        load_default_executors()
        with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "server"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        test_db.expire_all()
        run = (
            test_db.query(Operation)
            .filter(
                Operation.repository_id == repo.id, Operation.trigger == "reconcile"
            )
            .order_by(Operation.id)
            .all()
        )
        assert run, "a reconcile run was queued despite the listing"
        # its own chain, not one hung behind the listing
        assert run[0].depends_on_id is None
        assert listing_id not in [op.depends_on_id for op in run]
        assert "history_index" in [op.kind for op in run]

    def test_moving_back_to_the_server_reopens_but_does_not_index_a_narrower_mode(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A mode without the history stage keeps the reopened archives
        `pending`, the state every archive of such a repository has, and
        queues no run for them: a later return to `full` catches up."""
        from app.database.models import Archive, Operation

        repo = Repository(
            name="Moved Back Archives",
            path="/repos/moved-back-archives",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
            index_mode="archives",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id="id-narrow",
                name="narrow",
                series="nas",
                start=datetime(2026, 9, 1, 2),
                history_state="skipped",
                history_attempts=3,
            )
        )
        test_db.commit()

        from app.services.operations.executors import load_default_executors

        load_default_executors()
        with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "server"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        test_db.expire_all()
        archive = test_db.query(Archive).filter_by(repository_id=repo.id).one()
        assert archive.history_state == "pending"
        assert archive.history_attempts == 0
        assert (
            test_db.query(Operation).filter(Operation.repository_id == repo.id).count()
            == 0
        )

    def test_moving_back_to_the_server_with_a_mode_change_queues_one_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """An update that both returns the repository to the server and
        sets its mode to `full` has one catch-up run, not one per reason."""
        from app.database.models import Archive, Operation

        repo = Repository(
            name="Moved Back Full",
            path="/repos/moved-back-full",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
            index_mode="archives",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id="id-full",
                name="full",
                series="nas",
                start=datetime(2026, 9, 1, 2),
                history_state="skipped",
            )
        )
        test_db.commit()

        from app.services.operations.executors import load_default_executors

        load_default_executors()
        with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "server", "index_mode": "full"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        test_db.expire_all()
        listings = (
            test_db.query(Operation)
            .filter(
                Operation.repository_id == repo.id, Operation.kind == "archive_sync"
            )
            .all()
        )
        assert len(listings) == 1
        kinds = {
            op.kind
            for op in test_db.query(Operation).filter(
                Operation.repository_id == repo.id
            )
        }
        assert "history_index" in kinds
        archive = test_db.query(Archive).filter_by(repository_id=repo.id).one()
        assert archive.history_state == "pending"

    def test_moving_back_to_the_server_keeps_the_reopen_when_the_queueing_fails(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The reopen is stored with the executor change; the index run is
        a convenience the hourly reconcile makes up for."""
        from app.database.models import Archive

        repo = Repository(
            name="Moved Back Unqueued",
            path="/repos/moved-back-unqueued",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id="id-unqueued",
                name="unqueued",
                series="nas",
                start=datetime(2026, 9, 1, 2),
                history_state="skipped",
            )
        )
        test_db.commit()

        with (
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
            patch(
                "app.api.repositories.enqueue_reconcile_run",
                side_effect=RuntimeError("queue closed"),
            ),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "server"},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        test_db.expire_all()
        archive = test_db.query(Archive).filter_by(repository_id=repo.id).one()
        assert archive.history_state == "pending"
        test_db.refresh(repo)
        assert repo.executor_type == "server"

    def test_moving_a_repository_to_an_agent_leaves_its_archive_states_alone(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The other direction changes nothing on the rows: an index built on
        the server stays (the Changes tab still serves it), and `pending`
        archives are marked `skipped` by the next listing, not here."""
        from app.database.models import Archive

        agent = AgentMachine(
            name="Taker",
            agent_id="agt_taker",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
            capabilities=["repository.init"],
        )
        repo = Repository(
            name="Moved Out",
            path="/repos/moved-out",
            encryption="none",
            repository_type="local",
        )
        test_db.add_all([agent, repo])
        test_db.commit()
        test_db.refresh(repo)
        for i, state in enumerate(("indexed", "pending")):
            test_db.add(
                Archive(
                    repository_id=repo.id,
                    borg_id=f"id-{i}",
                    name=f"a{i}",
                    series="nas",
                    start=datetime(2026, 9, 1 + i, 2),
                    history_state=state,
                )
            )
        test_db.commit()

        with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"executor_type": "agent", "agent_machine_id": agent.id},
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        test_db.expire_all()
        assert test_db.get(Repository, repo.id).executor_type == "agent"
        states = sorted(
            a.history_state
            for a in test_db.query(Archive).filter_by(repository_id=repo.id)
        )
        assert states == ["indexed", "pending"]

    def test_update_repository_clear_source_connection_id(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test clearing source_connection_id when switching from remote to local source"""
        # Create repository with a remote source
        connection = ssh_connection(test_db)
        repo = Repository(
            name="Remote Source Repo",
            path="/tmp/remote-source-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            source_ssh_connection_id=connection.id,  # Initially has remote source
            source_directories=json.dumps(["/remote/data"]),
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        # Verify initial state
        assert repo.source_ssh_connection_id == connection.id

        # Update to clear source_connection_id (switch to local source)
        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "source_connection_id": None,  # Explicitly clear it
                "source_directories": ["/local/data"],
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.source_ssh_connection_id is None
        assert json.loads(repo.source_directories) == ["/local/data"]

    def test_update_repository_empty_source_lists_clear_legacy_source_settings(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test empty source and exclude lists remove legacy source settings"""
        connection = ssh_connection(test_db)
        repo = Repository(
            name="Legacy Source Repo",
            path="/tmp/legacy-source-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            source_ssh_connection_id=connection.id,
            source_directories=json.dumps(["/remote/data"]),
            exclude_patterns=json.dumps(["*.tmp"]),
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "source_connection_id": None,
                "source_directories": [],
                "exclude_patterns": [],
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.source_ssh_connection_id is None
        assert repo.source_directories is None
        assert repo.exclude_patterns is None

    def test_update_repository_empty_source_locations_preserves_legacy_remaining_sources(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A stale empty source_locations field must not clear non-empty source_directories."""
        repo = Repository(
            name="Source Removal Repo",
            path="/tmp/source-removal-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            source_directories=json.dumps(["/srv/old", "/srv/keep"]),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "local",
                        "source_ssh_connection_id": None,
                        "agent_machine_id": None,
                        "paths": ["/srv/old", "/srv/keep"],
                    }
                ]
            ),
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "source_directories": ["/srv/keep"],
                "source_locations": [],
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert json.loads(repo.source_directories) == ["/srv/keep"]
        assert json.loads(repo.source_locations) == [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/keep"],
            }
        ]

    def test_update_repository_empty_source_locations_and_directories_clear_connection(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Empty source fields clear stale remote source connection metadata."""
        connection = ssh_connection(test_db)
        repo = Repository(
            name="Remote Source Clear Repo",
            path="/tmp/remote-source-clear-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            source_ssh_connection_id=connection.id,
            source_directories=json.dumps(["/remote/old"]),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "remote",
                        "source_ssh_connection_id": connection.id,
                        "agent_machine_id": None,
                        "paths": ["/remote/old"],
                    }
                ]
            ),
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "source_directories": [],
                "source_locations": [],
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.source_directories is None
        assert repo.source_locations is None
        assert repo.source_ssh_connection_id is None

    def test_update_repository_type_local_to_ssh(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test updating repository type from local to SSH"""
        # Create local repository
        repo = Repository(
            name="Local Repo",
            path="/tmp/local-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        # Verify initial state
        assert repo.repository_type == "local"
        assert repo.host is None
        assert repo.username is None

        ssh_conn = SSHConnection(
            host="backup.example.com", username="backupuser", port=22
        )
        test_db.add(ssh_conn)
        test_db.commit()
        test_db.refresh(ssh_conn)

        with (
            patch(
                "app.api.repositories.BorgRouter.verify_repository",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "error": "Repository does not exist.",
                    }
                ),
            ),
            patch(
                "app.api.repositories.BorgRouter.initialize_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"connection_id": ssh_conn.id, "path": "/home/borg-backup"},
                headers=admin_headers,
            )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.repository_type == "ssh"
        assert repo.connection_id == ssh_conn.id
        assert repo.path == "ssh://backupuser@backup.example.com:22/home/borg-backup"

    def test_update_repository_type_ssh_to_local(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        connection = SSHConnection(host="server", username="user", port=22)
        test_db.add(connection)
        test_db.commit()
        repo = Repository(
            name="SSH Repo",
            path="ssh://user@server:22/srv/repo",
            encryption="none",
            compression="lz4",
            connection_id=connection.id,
            repository_type="ssh",
        )
        test_db.add(repo)
        test_db.commit()

        with (
            patch(
                "app.api.repositories.BorgRouter.verify_repository",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"connection_id": None, "path": str(tmp_path / "repo")},
                headers=admin_headers,
            )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.connection_id is None
        assert repo.repository_type == "local"

    def test_update_ssh_repository_path_reconstruction(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test that updating an SSH repository path properly reconstructs the SSH URL"""
        from app.database.models import SSHConnection, SSHKey

        # Create SSH key
        ssh_key = SSHKey(
            name="Test Key",
            private_key="encrypted_key_data",
            public_key="ssh-rsa AAAA...",
        )
        test_db.add(ssh_key)
        test_db.commit()

        # Create SSH connection
        ssh_conn = SSHConnection(
            host="host.local", username="user", port=22, ssh_key_id=ssh_key.id
        )
        test_db.add(ssh_conn)
        test_db.commit()

        # Create SSH repository with connection_id
        repo = Repository(
            name="SSH Repo",
            path="ssh://user@host.local:22/home/borg-backup",
            encryption="none",
            compression="lz4",
            connection_id=ssh_conn.id,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        # Verify initial state
        assert repo.path == "ssh://user@host.local:22/home/borg-backup"

        # Update with plain path (like wizard sends) - path should be reconstructed
        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={
                "path": "/home/borg-backup",  # Plain path without SSH URL
                "source_directories": ["/data", "/config"],  # Adding source dirs
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.path == "ssh://user@host.local:22/home/borg-backup"
        assert json.loads(repo.source_directories) == ["/data", "/config"]

    def test_update_repository_path_change_initializes_new_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test that changing repository path to a non-existent location initializes a new borg repository"""
        import tempfile
        import shutil

        # Create a temporary directory for the test repositories
        temp_dir = tempfile.mkdtemp()

        try:
            # Create initial repository
            initial_path = f"{temp_dir}/initial-repo"
            os.makedirs(initial_path, exist_ok=True)

            # Create a minimal borg repository structure at initial path
            os.makedirs(f"{initial_path}/data", exist_ok=True)
            with open(f"{initial_path}/config", "w") as f:
                f.write("[repository]\nversion = 1\n")

            repo = Repository(
                name="Path Change Repo",
                path=initial_path,
                encryption="none",
                compression="lz4",
                repository_type="local",
            )
            test_db.add(repo)
            test_db.commit()
            test_db.refresh(repo)

            # Verify initial state
            assert repo.path == initial_path

            # Update to a NEW path that doesn't exist yet
            new_path = f"{temp_dir}/new-repo"
            with (
                patch(
                    "app.api.repositories.BorgRouter.verify_repository",
                    new=AsyncMock(
                        return_value={
                            "success": False,
                            "error": "Repository does not exist.",
                        }
                    ),
                ),
                patch(
                    "app.api.repositories.BorgRouter.initialize_repository",
                    new=AsyncMock(return_value={"success": True}),
                ),
                patch("app.api.repositories.mqtt_service.sync_state_with_db"),
            ):
                response = test_client.put(
                    f"/api/repositories/{repo.id}",
                    json={"path": new_path},
                    headers=admin_headers,
                )

            assert response.status_code == 200
            test_db.refresh(repo)
            assert repo.path == new_path
        finally:
            # Clean up temp directory
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_update_repository_path_to_existing_repo_does_not_reinit(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test that changing path to an existing borg repository doesn't reinitialize it"""
        import tempfile
        import shutil

        temp_dir = tempfile.mkdtemp()

        try:
            # Create two borg repositories
            initial_path = f"{temp_dir}/initial-repo"
            existing_repo_path = f"{temp_dir}/existing-repo"

            for path in [initial_path, existing_repo_path]:
                os.makedirs(path, exist_ok=True)
                os.makedirs(f"{path}/data", exist_ok=True)
                with open(f"{path}/config", "w") as f:
                    f.write("[repository]\nversion = 1\n")

            repo = Repository(
                name="Relocate Repo",
                path=initial_path,
                encryption="none",
                compression="lz4",
                repository_type="local",
            )
            test_db.add(repo)
            test_db.commit()
            test_db.refresh(repo)

            # Update to point to the existing borg repository
            with (
                patch(
                    "app.api.repositories.BorgRouter.verify_repository",
                    new=AsyncMock(return_value={"success": True}),
                ),
                patch("app.api.repositories.mqtt_service.sync_state_with_db"),
            ):
                response = test_client.put(
                    f"/api/repositories/{repo.id}",
                    json={"path": existing_repo_path},
                    headers=admin_headers,
                )

            assert response.status_code == 200
            test_db.refresh(repo)
            assert repo.path == existing_repo_path
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_update_repository_path_strips_whitespace(
        self, test_client: TestClient, admin_headers, test_db
    ):
        import tempfile
        import shutil

        temp_dir = tempfile.mkdtemp()

        try:
            initial_path = f"{temp_dir}/initial-repo"
            existing_repo_path = f"{temp_dir}/existing-repo"

            for path in [initial_path, existing_repo_path]:
                os.makedirs(path, exist_ok=True)
                os.makedirs(f"{path}/data", exist_ok=True)
                with open(f"{path}/config", "w") as f:
                    f.write("[repository]\nversion = 1\n")

            repo = Repository(
                name="Whitespace Repo",
                path=initial_path,
                encryption="none",
                compression="lz4",
                repository_type="local",
            )
            test_db.add(repo)
            test_db.commit()
            test_db.refresh(repo)

            with (
                patch(
                    "app.api.repositories.BorgRouter.verify_repository",
                    new=AsyncMock(return_value={"success": True}),
                ),
                patch("app.api.repositories.mqtt_service.sync_state_with_db"),
            ):
                response = test_client.put(
                    f"/api/repositories/{repo.id}",
                    json={"path": f"  {existing_repo_path}  "},
                    headers=admin_headers,
                )

            assert response.status_code == 200
            test_db.refresh(repo)
            assert repo.path == existing_repo_path
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_update_v2_repository_path_uses_borg2_reinit(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="V2 Path Change Repo",
            path="/tmp/v2-initial",
            encryption="repokey-aes-ocb",
            compression="lz4",
            repository_type="local",
            borg_version=2,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch(
                "app.api.repositories.BorgRouter.verify_repository",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "stderr": "Repository does not exist.",
                    }
                ),
            ) as mock_verify,
            patch(
                "app.api.repositories.BorgRouter.initialize_repository",
                new=AsyncMock(return_value={"success": True, "stderr": ""}),
            ) as mock_init,
            patch(
                "app.api.repositories.initialize_borg_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as mock_v1_init,
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"path": "/tmp/v2-new-path"},
                headers=admin_headers,
            )

        assert response.status_code == 200
        mock_verify.assert_awaited_once()
        mock_init.assert_awaited_once()
        mock_v1_init.assert_not_awaited()

    @pytest.mark.parametrize(
        "verify_result,status_code,key",
        [
            (
                {
                    "success": False,
                    "error": "passphrase supplied in BORG_PASSPHRASE is incorrect.",
                },
                400,
                "backend.errors.repo.encryptedPassphraseIncorrect",
            ),
            (
                {"success": False, "error": "Failed to create/acquire the lock"},
                400,
                "backend.errors.repo.failedToVerifyRepository",
            ),
        ],
    )
    def test_update_repository_path_change_does_not_init_over_unverified_repo(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        verify_result,
        status_code,
        key,
    ):
        repo = Repository(
            name="Unverified Path Repo",
            path="/tmp/unverified-initial",
            encryption="repokey",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch(
                "app.api.repositories.BorgRouter.verify_repository",
                new=AsyncMock(return_value=verify_result),
            ),
            patch(
                "app.api.repositories.BorgRouter.initialize_repository",
                new=AsyncMock(return_value={"success": True}),
            ) as mock_init,
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"path": "/tmp/unverified-new"},
                headers=admin_headers,
            )

        assert response.status_code == status_code
        assert response.json()["detail"]["key"] == key
        mock_init.assert_not_awaited()
        test_db.refresh(repo)
        assert repo.path == "/tmp/unverified-initial"

    def test_update_repository_path_change_inits_once_when_init_fails(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Init Once Repo",
            path="/tmp/init-once-initial",
            encryption="repokey",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch(
                "app.api.repositories.BorgRouter.verify_repository",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "error": "Repository /tmp/init-once-new does not exist.",
                    }
                ),
            ),
            patch(
                "app.api.repositories.BorgRouter.initialize_repository",
                new=AsyncMock(return_value={"success": False, "error": "disk full"}),
            ) as mock_init,
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"path": "/tmp/init-once-new"},
                headers=admin_headers,
            )

        assert response.status_code == 500
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.failedToInitializeRepository"
        )
        mock_init.assert_awaited_once()
        test_db.refresh(repo)
        assert repo.path == "/tmp/init-once-initial"

    def test_update_repository_path_onto_an_existing_repository_is_a_conflict(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # The check found no repository but init did (dashboard
        # 2bf3c31b30712233): the user picks another path, not a server fault.
        repo = Repository(
            name="Exists Repo",
            path="/tmp/exists-initial",
            encryption="repokey",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch(
                "app.api.repositories.BorgRouter.verify_repository",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "error": "Repository /tmp/exists-new does not exist.",
                    }
                ),
            ),
            patch(
                "app.api.repositories.BorgRouter.initialize_repository",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "return_code": 2,
                        "error": "A repository already exists at /tmp/exists-new.",
                    }
                ),
            ),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"path": "/tmp/exists-new"},
                headers=admin_headers,
            )

        assert response.status_code == 409
        assert "already exists" in response.json()["detail"]["params"]["error"]
        test_db.refresh(repo)
        assert repo.path == "/tmp/exists-initial"

    @pytest.mark.parametrize(
        "payload",
        [{"encryption": "none"}, {"borg_version": 2}, {"no_such_field": 1}],
    )
    def test_update_repository_refuses_keys_it_does_not_apply(
        self, test_client: TestClient, admin_headers, test_db, payload
    ):
        repo = Repository(
            name="Strict Keys Repo",
            path="/tmp/strict-keys",
            encryption="repokey",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"name": "Strict Keys Renamed", **payload},
            headers=admin_headers,
        )

        assert response.status_code == 422
        test_db.refresh(repo)
        assert repo.name == "Strict Keys Repo"

    def test_update_repository_refused_by_plan_keeps_old_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = Repository(
            name="Plan Refused Repo",
            path="/tmp/plan-refused",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"name": "Plan Refused Renamed", "rclone_remote_id": 1},
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.plan.featureNotAvailable"
        )
        test_db.refresh(repo)
        assert repo.name == "Plan Refused Repo"

    def test_download_keyfile_uses_router_export_for_borg2_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="V2 Keyfile Repo",
            path="/tmp/v2-keyfile",
            encryption="keyfile-aes-ocb",
            compression="lz4",
            repository_type="local",
            borg_version=2,
            has_keyfile=True,
            passphrase="secret",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        async def fake_export_keyfile(output_path):
            with open(output_path, "wb") as handle:
                handle.write(b"KEYDATA")
            return {"success": True}

        with patch(
            "app.api.repositories.BorgRouter.export_keyfile",
            new=AsyncMock(side_effect=fake_export_keyfile),
        ) as mock_export:
            response = test_client.get(
                f"/api/repositories/{repo.id}/keyfile", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.content == b"KEYDATA"
        mock_export.assert_awaited_once()

    @pytest.mark.parametrize(
        ("borg_version", "encryption", "offers_download"),
        [
            (2, "keyfile-aes-ocb", True),
            (2, "keyfile-chacha20-poly1305", True),
            (2, "repokey-aes-ocb", False),
            (2, "authenticated", False),
            (1, "keyfile", False),
        ],
    )
    def test_existing_server_repository_without_has_keyfile_by_encryption_mode(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        borg_version,
        encryption,
        offers_download,
    ):
        """A Borg 2 keyfile repository the server created before its create
        route set `has_keyfile` still has it false; its encryption mode says
        the key is a keyfile, so the listing and the keyfile route offer it.
        Repokey and authenticated modes, and Borg 1 rows, stay as they are."""
        repo = Repository(
            name="Existing Server Repo",
            path="/tmp/existing-server-repo",
            encryption=encryption,
            compression="lz4",
            repository_type="local",
            borg_version=borg_version,
            has_keyfile=False,
            passphrase="secret",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        listing = test_client.get("/api/repositories/", headers=admin_headers)
        assert listing.status_code == 200
        (listed,) = [r for r in listing.json()["repositories"] if r["id"] == repo.id]
        assert listed["has_keyfile"] is offers_download

        async def fake_export_keyfile(output_path):
            with open(output_path, "wb") as handle:
                handle.write(b"KEYDATA")
            return {"success": True}

        with patch(
            "app.api.repositories.BorgRouter.export_keyfile",
            new=AsyncMock(side_effect=fake_export_keyfile),
        ) as mock_export:
            response = test_client.get(
                f"/api/repositories/{repo.id}/keyfile", headers=admin_headers
            )

        if offers_download:
            assert response.status_code == 200
            assert response.content == b"KEYDATA"
            mock_export.assert_awaited_once()
        else:
            assert response.status_code == 404
            assert (
                response.json()["detail"]["key"]
                == "backend.errors.repo.repoHasNoKeyfile"
            )
            mock_export.assert_not_awaited()

    @staticmethod
    def _agent_path_repo(test_db, *, borg_version=2, executor_type="agent"):
        agent = _agent_machine_with_capabilities("repository.info", "repository.init")
        test_db.add(agent)
        test_db.commit()
        repo = Repository(
            name="Agent Path Repo",
            path="/agent/old",
            encryption="repokey-aes-ocb" if borg_version == 2 else "repokey",
            compression="lz4",
            repository_type="local",
            executor_type=executor_type,
            execution_target="agent" if executor_type == "agent" else "local",
            agent_machine_id=agent.id if executor_type == "agent" else None,
            borg_version=borg_version,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        return agent, repo

    @staticmethod
    def _agent_path_change(test_client, admin_headers, repo, payload, *, agent_says):
        """PUT `payload` with the repository's agent connected; `agent_says`
        maps a job kind to None (the job succeeds) or borg's reason for
        failing it. Returns the response and the job kinds run, in order."""
        from app.services.agent_connection_manager import agent_connection_manager

        kinds = []

        async def _wait(db, agent_job_id, **kwargs):
            job = db.get(AgentJob, agent_job_id)
            kinds.append(job.payload["job_kind"])
            reason = agent_says[job.payload["job_kind"]]
            # the agent's report ends the job, as admission sees it
            job.status = "completed" if reason is None else "failed"
            db.commit()
            if reason is not None:
                raise HTTPException(
                    status_code=502,
                    detail={
                        "key": "backend.errors.agents.repositoryOperationFailedWithReason",
                        "params": {"reason": reason},
                    },
                )
            return {"return_code": 0}

        server_verify = AsyncMock()
        server_init = AsyncMock()
        with (
            patch.object(agent_connection_manager, "is_connected", return_value=True),
            patch(
                "app.services.agent_job_dispatcher.dispatch_agent_job_best_effort",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.repository_executor.wait_for_agent_repository_operation_job",
                new=_wait,
            ),
            patch(
                "app.services.v2.repository_service.repository_v2_service.verify_repository",
                new=server_verify,
            ),
            patch(
                "app.services.v2.repository_service.repository_v2_service.initialize_repository",
                new=server_init,
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}", json=payload, headers=admin_headers
            )
        server_verify.assert_not_awaited()
        server_init.assert_not_awaited()
        return response, kinds

    @pytest.mark.parametrize("borg_version", [1, 2])
    def test_agent_repository_path_change_runs_no_borg_on_the_server(
        self, test_client: TestClient, admin_headers, test_db, borg_version
    ):
        """#1361: a new path of an agent repository is the agent's location;
        the server neither opens nor creates a repository there. An agent
        without a session cannot be asked, so the path is taken as given."""
        _agent, repo = self._agent_path_repo(test_db, borg_version=borg_version)

        server_verify = AsyncMock(
            return_value={"success": False, "error": "Repository does not exist."}
        )
        server_init = AsyncMock(return_value={"success": True})
        service = (
            "app.services.v2.repository_service.repository_v2_service"
            if borg_version == 2
            else "app.services.repository_service.repository_service"
        )
        with (
            patch(f"{service}.verify_repository", new=server_verify),
            patch(f"{service}.initialize_repository", new=server_init),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"path": "/agent/new"},
                headers=admin_headers,
            )

        server_verify.assert_not_awaited()
        server_init.assert_not_awaited()
        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.path == "/agent/new"
        assert test_db.query(AgentJob).count() == 0

    def test_agent_repository_path_cannot_be_emptied(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _agent, repo = self._agent_path_repo(test_db)

        with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={"path": "  "},
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert response.json()["detail"]["key"] == "backend.errors.repo.pathRequired"
        test_db.refresh(repo)
        assert repo.path == "/agent/old"

    def test_agent_repository_new_path_is_checked_on_the_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _agent, repo = self._agent_path_repo(test_db)

        response, kinds = self._agent_path_change(
            test_client,
            admin_headers,
            repo,
            {"path": "/agent/new"},
            agent_says={"repository.info": None},
        )

        assert response.status_code == 200
        assert kinds == ["repository.info"]
        job = test_db.query(AgentJob).one()
        assert job.payload["repository"]["path"] == "/agent/new"
        test_db.refresh(repo)
        assert repo.path == "/agent/new"

    def test_agent_repository_new_empty_path_is_initialized_on_the_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _agent, repo = self._agent_path_repo(test_db)

        response, kinds = self._agent_path_change(
            test_client,
            admin_headers,
            repo,
            {"path": "/agent/new"},
            agent_says={
                "repository.info": "Repository /agent/new does not exist.",
                "repository.init": None,
            },
        )

        assert response.status_code == 200
        assert kinds == ["repository.info", "repository.init"]
        init_job = test_db.query(AgentJob).order_by(AgentJob.id.desc()).first()
        assert init_job.payload["repository"]["path"] == "/agent/new"
        assert init_job.payload["operation"] == {"encryption": "repokey-aes-ocb"}
        test_db.refresh(repo)
        assert repo.path == "/agent/new"

    @pytest.mark.parametrize(
        "job_type, job_kind",
        [("repository", "repository.rinfo"), ("backup", None)],
        ids=["stats-refresh", "backup"],
    )
    def test_agent_repository_new_path_is_not_held_up_by_work_on_the_repository(
        self, test_client: TestClient, admin_headers, test_db, job_type, job_kind
    ):
        """The new location is not the one the active work holds: the check
        and the init there are not refused for it."""
        agent, repo = self._agent_path_repo(test_db)
        payload = {"repository": {"id": repo.id, "path": repo.path}}
        if job_kind:
            payload["job_kind"] = job_kind
        test_db.add(
            AgentJob(
                agent_machine_id=agent.id,
                job_type=job_type,
                status="running",
                payload=payload,
            )
        )
        test_db.commit()

        response, kinds = self._agent_path_change(
            test_client,
            admin_headers,
            repo,
            {"path": "/agent/new"},
            agent_says={
                "repository.info": "Repository /agent/new does not exist.",
                "repository.init": None,
            },
        )

        assert response.status_code == 200
        assert kinds == ["repository.info", "repository.init"]
        test_db.refresh(repo)
        assert repo.path == "/agent/new"

    @pytest.mark.parametrize(
        "reason, key",
        [
            (
                "Failed to create/acquire the lock /agent/new/lock (timeout).",
                "backend.errors.repo.failedToVerifyRepository",
            ),
            (
                "passphrase supplied in BORG_PASSPHRASE is incorrect.",
                "backend.errors.repo.encryptedPassphraseIncorrect",
            ),
        ],
    )
    def test_agent_repository_new_path_refused_by_the_agent_is_not_stored(
        self, test_client: TestClient, admin_headers, test_db, reason, key
    ):
        """The agent jobs are queued through a session of their own: the
        update they check is not stored with them."""
        _agent, repo = self._agent_path_repo(test_db)

        response, kinds = self._agent_path_change(
            test_client,
            admin_headers,
            repo,
            {"path": "/agent/new", "name": "Renamed Agent Repo"},
            agent_says={"repository.info": reason},
        )

        assert response.status_code == 400
        assert response.json()["detail"]["key"] == key
        assert kinds == ["repository.info"]
        test_db.expire_all()
        stored = test_db.get(Repository, repo.id)
        assert stored.path == "/agent/old"
        assert stored.name == "Agent Path Repo"

    def test_path_change_with_a_switch_to_an_agent_is_checked_on_that_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The executor the update gives the repository decides where its
        new path is opened, though it is stored only after the check."""
        agent, repo = self._agent_path_repo(test_db, executor_type="server")

        response, kinds = self._agent_path_change(
            test_client,
            admin_headers,
            repo,
            {
                "path": "/agent/new",
                "executor_type": "agent",
                "execution_target": "agent",
                "agent_machine_id": agent.id,
            },
            agent_says={"repository.info": None},
        )

        assert response.status_code == 200
        assert kinds == ["repository.info"]
        job = test_db.query(AgentJob).one()
        assert job.agent_machine_id == agent.id
        test_db.refresh(repo)
        assert repo.executor_type == "agent"
        assert repo.path == "/agent/new"

    def test_path_change_with_a_switch_to_the_server_is_checked_on_the_server(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _agent, repo = self._agent_path_repo(test_db)

        server_verify = AsyncMock(return_value={"success": True})
        with (
            patch(
                "app.services.v2.repository_service.repository_v2_service.verify_repository",
                new=server_verify,
            ),
            patch("app.api.repositories.mqtt_service.sync_state_with_db"),
        ):
            response = test_client.put(
                f"/api/repositories/{repo.id}",
                json={
                    "path": "/server/new",
                    "executor_type": "server",
                    "execution_target": "local",
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        server_verify.assert_awaited_once()
        assert server_verify.await_args.kwargs["path"] == "/server/new"
        assert test_db.query(AgentJob).count() == 0


@pytest.mark.unit
class TestRepositoriesDelete:
    """Test repository deletion"""

    def test_delete_repository(self, test_client: TestClient, admin_headers, test_db):
        """Test deleting repository"""
        repo = Repository(
            name="Delete Me",
            path="/tmp/delete-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.delete(
            f"/api/repositories/{repo.id}", headers=admin_headers
        )

        assert response.status_code == 200

    def test_permanent_delete_repository_removes_local_files_and_record(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        """Permanent deletion removes the local repository directory and DB record."""
        repo_path = tmp_path / "delete-repo-files"
        _create_borg_like_repository_dir(repo_path)
        repo = Repository(
            name="Delete Files",
            path=str(repo_path),
            encryption="none",
            compression="lz4",
            repository_type="local",
            execution_target="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        response = test_client.post(
            f"/api/repositories/{repo_id}/permanent-delete",
            json={"confirmation_phrase": "Delete Files", "understood": True},
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert not repo_path.exists()
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first() is None
        )

    def test_permanent_delete_repository_removes_borg2_layout_and_record(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        """Permanent deletion recognizes Borg 2's directory-based config layout."""
        repo_path = tmp_path / "delete-borg2-repo-files"
        _create_borg2_like_repository_dir(repo_path)
        repo = Repository(
            name="Delete Borg 2 Files",
            path=str(repo_path),
            encryption="none",
            compression="lz4",
            repository_type="local",
            execution_target="local",
            borg_version=2,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        response = test_client.post(
            f"/api/repositories/{repo_id}/permanent-delete",
            json={"confirmation_phrase": "Delete Borg 2 Files", "understood": True},
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert not repo_path.exists()
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first() is None
        )

    @pytest.mark.parametrize("mount_location", ["root", "nested", "unavailable"])
    def test_permanent_delete_refuses_mounts_before_removing_any_files(
        self, test_client: TestClient, admin_headers, test_db, tmp_path, mount_location
    ):
        repo_path = tmp_path / "mounted-repository"
        _create_borg_like_repository_dir(repo_path)
        sentinel = repo_path / "data" / "keep"
        sentinel.write_text("repository data")
        repo = Repository(
            name="Mounted Repository",
            path=str(repo_path),
            encryption="none",
            repository_type="local",
            execution_target="local",
        )
        test_db.add(repo)
        test_db.commit()
        repo_id = repo.id
        mount_points = {
            "root": {str(repo_path)},
            "nested": {str(repo_path / "data")},
            "unavailable": None,
        }[mount_location]

        with patch("app.utils.fs.active_mount_points", return_value=mount_points):
            response = test_client.post(
                f"/api/repositories/{repo_id}/permanent-delete",
                json={"confirmation_phrase": repo.name, "understood": True},
                headers=admin_headers,
            )

        assert response.status_code == 409
        assert response.json()["detail"]["key"] == (
            "backend.errors.repo.permanentDeleteUnsafePath"
        )
        assert sentinel.read_text() == "repository data"
        assert (repo_path / "config").is_file()
        assert test_db.get(Repository, repo_id) is not None

    def test_permanent_delete_keeps_record_when_filesystem_removal_fails(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        """Filesystem delete failures leave the repository visible in Borg UI."""
        repo_path = tmp_path / "delete-failure-repo"
        _create_borg_like_repository_dir(repo_path)
        repo = Repository(
            name="Keep On Failure",
            path=str(repo_path),
            encryption="none",
            compression="lz4",
            repository_type="local",
            execution_target="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        with patch(
            "app.utils.fs.os.scandir",
            side_effect=OSError("permission denied"),
        ):
            response = test_client.post(
                f"/api/repositories/{repo_id}/permanent-delete",
                json={"confirmation_phrase": "Keep On Failure", "understood": True},
                headers=admin_headers,
            )

        assert response.status_code == 500
        assert repo_path.exists()
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first()
            is not None
        )

    def test_permanent_delete_rejects_confirmation_mismatch_and_keeps_data(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        """Typed confirmation must match before permanent deletion can run."""
        repo_path = tmp_path / "delete-confirmation-mismatch"
        _create_borg_like_repository_dir(repo_path)
        repo = Repository(
            name="Confirm Me",
            path=str(repo_path),
            encryption="none",
            compression="lz4",
            repository_type="local",
            execution_target="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        response = test_client.post(
            f"/api/repositories/{repo_id}/permanent-delete",
            json={"confirmation_phrase": "Wrong Name", "understood": True},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert repo_path.exists()
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first()
            is not None
        )

        response = test_client.post(
            f"/api/repositories/{repo_id}/permanent-delete",
            json={"confirmation_phrase": "Confirm Me", "understood": False},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert repo_path.exists()
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first()
            is not None
        )

    def test_permanent_delete_rejects_symlinked_parent_paths(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        """Permanent deletion rejects paths redirected through symlinked parents."""
        real_parent = tmp_path / "real-parent"
        repo_path = real_parent / "repo"
        _create_borg_like_repository_dir(repo_path)
        symlink_parent = tmp_path / "linked-parent"
        try:
            symlink_parent.symlink_to(real_parent, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks are unavailable: {exc}")

        repo = Repository(
            name="Linked Parent",
            path=str(symlink_parent / "repo"),
            encryption="none",
            compression="lz4",
            repository_type="local",
            execution_target="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        response = test_client.post(
            f"/api/repositories/{repo_id}/permanent-delete",
            json={"confirmation_phrase": "Linked Parent", "understood": True},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert repo_path.exists()
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first()
            is not None
        )

    def test_permanent_delete_rejects_non_local_repositories(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Permanent filesystem deletion is only available for local repositories."""
        repo = Repository(
            name="Remote Repo",
            path="ssh://borg@example.com:22/backups/repo",
            encryption="none",
            compression="lz4",
            repository_type="ssh",
            execution_target="ssh",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        response = test_client.post(
            f"/api/repositories/{repo_id}/permanent-delete",
            json={"confirmation_phrase": "Remote Repo", "understood": True},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            test_db.query(Repository).filter(Repository.id == repo_id).first()
            is not None
        )

    def test_delete_observe_repository_with_restore_check_jobs(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Deleting observe-only repositories should clean up restore-check jobs."""
        repo = Repository(
            name="Delete Observe Repo",
            path="/tmp/delete-observe-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            mode="observe",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        restore_check_job = seed_job_operation(
            test_db,
            "restore_check",
            repository_id=repo.id,
            repository_path=repo.path,
            archive_name="archive-2026-05-31",
            status="completed",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
        )
        test_db.commit()
        repo_id = repo.id
        operation_id = restore_check_job.id

        response = test_client.delete(
            f"/api/repositories/{repo_id}", headers=admin_headers
        )

        assert response.status_code == 200
        assert test_db.get(Repository, repo_id) is None
        # `operations.repository_id` is ON DELETE CASCADE: the route leaves
        # the job rows to the cascade instead of deleting them by hand.
        test_db.expunge_all()
        assert test_db.get(Operation, operation_id) is None

    def test_delete_nonexistent_repository(
        self, test_client: TestClient, admin_headers
    ):
        """Test deleting non-existent repository"""
        response = test_client.delete("/api/repositories/99999", headers=admin_headers)

        assert response.status_code == 404

    def test_delete_repository_not_found(self, test_client: TestClient, admin_headers):
        """Test deleting non-existent repository returns 404 or 403"""
        response = test_client.delete("/api/repositories/99999", headers=admin_headers)

        assert response.status_code == 404

    def test_delete_repository_no_auth(self, test_client: TestClient):
        """Test deleting repository without authentication returns 403"""
        response = test_client.delete("/api/repositories/1")

        assert response.status_code == 401

    def test_delete_repository_twice(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test deleting repository twice returns 404 on second attempt"""
        repo = Repository(
            name="To Delete",
            path="/delete/repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        repo_id = repo.id

        # First delete - may succeed or be forbidden
        first_response = test_client.delete(
            f"/api/repositories/{repo_id}", headers=admin_headers
        )

        # If first delete succeeded, second should return 404
        if first_response.status_code == 200:
            second_response = test_client.delete(
                f"/api/repositories/{repo_id}", headers=admin_headers
            )
            assert second_response.status_code == 404


@pytest.mark.unit
class TestRepositoriesStatistics:
    """Test repository statistics and info"""

    def test_get_repository_stats(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting repository statistics"""
        repo = Repository(
            name="Stats Repo",
            path="/tmp/stats-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.api.repositories.get_repository_stats",
            new=AsyncMock(return_value={"total_size": "1.00 GB"}),
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/stats", headers=admin_headers
            )

        assert response.status_code == 200

    def test_get_repository_info(self, test_client: TestClient, admin_headers, test_db):
        """Test getting repository info"""
        repo = Repository(
            name="Info Repo",
            path="/tmp/info-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with patch(
            "app.api.repositories._run_repository_command",
            new=AsyncMock(return_value=(0, b'{"repository":{"id":"abc"}}', b"")),
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200

    def test_get_repository_info_uses_v2_command_shape_for_borg2_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="V2 Info Repo",
            path="/tmp/v2-info-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            borg_version=2,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        with (
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
            patch(
                "app.api.repositories._run_repository_command",
                new=AsyncMock(return_value=(0, b'{"repository":{"id":"abc"}}', b"")),
            ) as mock_run,
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/info",
                headers=admin_headers,
            )

        assert response.status_code == 200
        cmd = mock_run.await_args.args[2]
        assert cmd[0] == "borg2"
        assert "-r" in cmd
        assert "info" in cmd

    def test_get_repository_info_syncs_archive_stats_on_server_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The server-managed branch must sync the stored columns exactly like
        the agent branch above it."""
        repo = Repository(
            name="V2 Server Sync Repo",
            path="/tmp/v2-server-sync-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            borg_version=2,
            archive_count=1,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        info_json = json.dumps(
            {
                "repository": {"id": "abc"},
                "archives": [
                    {"name": "s", "start": "2026-08-19T20:03:15+02:00"},
                    {"name": "s", "start": "2026-08-19T21:03:18+02:00"},
                ],
            }
        ).encode()

        with (
            patch("app.core.borg2.borg2.borg_cmd", "borg2"),
            patch(
                "app.api.repositories._run_repository_command",
                new=AsyncMock(return_value=(0, info_json, b"")),
            ),
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/info",
                headers=admin_headers,
            )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.archive_count == 2
        assert repo.last_backup == datetime(2026, 8, 19, 19, 3, 18)

    def test_get_repository_stats_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting stats for non-existent repository returns 404"""
        response = test_client.get(
            "/api/repositories/99999/stats", headers=admin_headers
        )

        assert response.status_code == 404

    def test_get_repository_info_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting info for non-existent repository returns 404"""
        response = test_client.get(
            "/api/repositories/99999/info", headers=admin_headers
        )

        assert response.status_code == 404

    def test_get_stats_no_auth(self, test_client: TestClient):
        """Test getting repository stats without authentication returns 403"""
        response = test_client.get("/api/repositories/1/stats")

        assert response.status_code == 401

    def test_get_info_no_auth(self, test_client: TestClient):
        """Test getting repository info without authentication returns 403"""
        response = test_client.get("/api/repositories/1/info")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_get_repository_stats_forwards_passphrase_for_encrypted_local_repo(
        self, test_db
    ):
        repo = Repository(
            name="Encrypted Stats Repo",
            path="/tmp/encrypted-stats-repo",
            encryption="repokey",
            passphrase="secret-passphrase",
            compression="lz4",
            repository_type="local",
        )

        with (
            patch("app.api.repositories.resolve_repo_ssh_key_file", return_value=None),
            patch(
                "app.api.repositories.borg._execute_command",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": "ok",
                        "stderr": "",
                        "return_code": 0,
                    }
                ),
            ) as mock_exec,
            patch(
                "app.api.repositories.BorgRouter.list_archives",
                new=AsyncMock(return_value=[]),
            ) as mock_list,
        ):
            from app.api.repositories import get_repository_stats

            stats = await get_repository_stats(repo, test_db)

        assert "error" not in stats
        _, kwargs = mock_exec.call_args
        assert kwargs["env"]["BORG_PASSPHRASE"] == "secret-passphrase"
        mock_list.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_repository_stats_reports_last_modified_from_the_info_call(
        self, test_db
    ):
        """The endpoint runs `info` anyway; Borg's own last_modified from
        that payload wins over the stored column, which serves as the
        fallback for a payload without one."""
        from datetime import datetime

        from app.api.repositories import get_repository_stats

        repo = Repository(
            name="Stats Repo",
            path="/tmp/stats-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
            borg_last_modified=datetime(2026, 9, 1, 6, 0),
        )
        test_db.add(repo)
        test_db.commit()

        async def stats_for(stdout):
            with (
                patch(
                    "app.api.repositories.resolve_repo_ssh_key_file", return_value=None
                ),
                patch(
                    "app.api.repositories.borg._execute_command",
                    new=AsyncMock(
                        return_value={
                            "success": True,
                            "stdout": stdout,
                            "stderr": "",
                            "return_code": 0,
                        }
                    ),
                ) as mock_exec,
                patch(
                    "app.api.repositories.BorgRouter.list_archives",
                    new=AsyncMock(return_value=[]),
                ),
            ):
                stats = await get_repository_stats(repo, test_db)
            assert mock_exec.call_args.kwargs["env"]["TZ"] == "UTC"
            return stats

        live = await stats_for(
            '{"repository": {"last_modified": "2026-09-07T08:00:00.000000"}}'
        )
        assert live["last_modified"] == "2026-09-07T08:00:00+00:00"
        stored = await stats_for('{"repository": {}}')
        assert stored["last_modified"] == "2026-09-01T06:00:00+00:00"
        unparsable = await stats_for("ok")
        assert unparsable["last_modified"] == "2026-09-01T06:00:00+00:00"

    @pytest.mark.asyncio
    async def test_get_repository_stats_derives_the_borg2_last_write(self, test_db):
        """Borg 2 reports no last_modified (#1262): server and agent
        repositories report the newest archive write, as the detail does."""
        from datetime import datetime

        from app.api.repositories import get_repository_stats
        from app.database.models import Archive

        seen = datetime(2026, 9, 2)
        repo = Repository(
            name="B25 Stats Repo",
            path="/tmp/b25-stats-repo",
            encryption="repokey-aes-ocb",
            compression="lz4",
            repository_type="local",
            borg_version=2,
            archive_count=1,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.add(
            Archive(
                repository_id=repo.id,
                borg_id="id-a1",
                name="a1",
                series="a1",
                start=datetime(2026, 9, 1, 12, 0),
                end=datetime(2026, 9, 1, 12, 5),
                first_seen_at=seen,
                last_seen_at=seen,
            )
        )
        test_db.commit()

        async def server_stats(stdout):
            with (
                patch(
                    "app.api.repositories.resolve_repo_ssh_key_file", return_value=None
                ),
                patch(
                    "app.api.repositories.borg._execute_command",
                    new=AsyncMock(
                        return_value={
                            "success": True,
                            "stdout": stdout,
                            "stderr": "",
                            "return_code": 0,
                        }
                    ),
                ),
                patch(
                    "app.api.repositories.BorgRouter.list_archives",
                    new=AsyncMock(return_value=[]),
                ),
            ):
                return await get_repository_stats(repo, test_db)

        server = await server_stats('{"repository": {"id": "x"}}')
        assert server["last_modified"] == "2026-09-01T12:05:00+00:00"

        with patch("app.api.repositories.is_agent_executor", return_value=True):
            agent = await get_repository_stats(repo, test_db)
        assert agent["last_modified"] == "2026-09-01T12:05:00+00:00"

    @pytest.mark.asyncio
    async def test_get_repository_stats_omits_passphrase_for_unencrypted_local_repo(
        self, test_db
    ):
        repo = Repository(
            name="Unencrypted Stats Repo",
            path="/tmp/unencrypted-stats-repo",
            encryption="none",
            passphrase=None,
            compression="lz4",
            repository_type="local",
        )

        with (
            patch("app.api.repositories.resolve_repo_ssh_key_file", return_value=None),
            patch(
                "app.api.repositories.borg._execute_command",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": "ok",
                        "stderr": "",
                        "return_code": 0,
                    }
                ),
            ) as mock_exec,
            patch(
                "app.api.repositories.BorgRouter.list_archives",
                new=AsyncMock(return_value=[]),
            ),
        ):
            from app.api.repositories import get_repository_stats

            await get_repository_stats(repo, test_db)

        _, kwargs = mock_exec.call_args
        assert "BORG_PASSPHRASE" not in kwargs["env"]

    @pytest.mark.asyncio
    async def test_get_repository_stats_includes_remote_path_and_ssh_key_for_remote_repo(
        self, test_db
    ):
        repo = Repository(
            name="Remote Stats Repo",
            path="ssh://backup@example.com:22/backups/repo",
            encryption="repokey",
            passphrase="remote-passphrase",
            compression="lz4",
            repository_type="ssh",
            remote_path="/usr/local/bin/borg1",
            connection_id=7,
        )

        with (
            patch(
                "app.api.repositories.resolve_repo_ssh_key_file",
                return_value="/tmp/test.key",
            ),
            patch(
                "app.api.repositories.borg._execute_command",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": "ok",
                        "stderr": "",
                        "return_code": 0,
                    }
                ),
            ) as mock_exec,
            patch(
                "app.api.repositories.BorgRouter.list_archives",
                new=AsyncMock(return_value=[]),
            ) as mock_list,
            patch("app.api.repositories.os.path.exists", return_value=False),
        ):
            from app.api.repositories import get_repository_stats

            await get_repository_stats(repo, test_db)

        (cmd,) = mock_exec.call_args[0]
        assert "--remote-path" in cmd
        assert "/usr/local/bin/borg1" in cmd
        _, kwargs = mock_exec.call_args
        assert "BORG_RSH" in kwargs["env"]
        mock_list.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_repository_stats_supports_bypass_lock_and_borg_info_failure(
        self, test_db
    ):
        repo = Repository(
            name="Locked Stats Repo",
            path="/tmp/locked-stats-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )

        with (
            patch("app.api.repositories.resolve_repo_ssh_key_file", return_value=None),
            patch(
                "app.api.repositories.borg._execute_command",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "stdout": "",
                        "stderr": "stats failed",
                        "return_code": 2,
                    }
                ),
            ) as mock_exec,
        ):
            from app.api.repositories import get_repository_stats

            stats = await get_repository_stats(repo, test_db, bypass_lock=True)

        (cmd,) = mock_exec.call_args[0]
        assert "--bypass-lock" in cmd
        assert stats == {
            "error": "Failed to get repository info",
            "details": "stats failed",
        }

    @pytest.mark.asyncio
    async def test_get_repository_stats_tolerates_archive_list_failure(self, test_db):
        repo = Repository(
            name="Archive List Failure Repo",
            path="/tmp/archive-list-failure-repo",
            encryption="none",
            compression="lz4",
            repository_type="local",
        )

        with (
            patch("app.api.repositories.resolve_repo_ssh_key_file", return_value=None),
            patch(
                "app.api.repositories.borg._execute_command",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": "ok",
                        "stderr": "",
                        "return_code": 0,
                    }
                ),
            ),
            patch(
                "app.api.repositories.BorgRouter.list_archives",
                new=AsyncMock(return_value=[]),
            ),
        ):
            from app.api.repositories import get_repository_stats

            stats = await get_repository_stats(repo, test_db)

        assert stats["archive_count"] == 0


@pytest.mark.unit
class TestRepositoriesImport:
    """Test repository import functionality"""

    def test_import_repository_validation_error(
        self, test_client: TestClient, admin_headers
    ):
        """Test importing repository with missing fields returns 422"""
        response = test_client.post(
            "/api/repositories/import",
            json={"name": "Incomplete"},
            headers=admin_headers,
        )

        assert response.status_code == 422

    def test_import_repository_no_auth(self, test_client: TestClient):
        """Test importing repository without authentication returns 403"""
        response = test_client.post(
            "/api/repositories/import",
            json={"name": "Test", "path": "/test", "encryption": "none"},
        )

        assert response.status_code == 401

    def test_import_repository_allows_unencrypted_repo_without_passphrase(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        """Test importing an unencrypted repository does not require a passphrase."""
        repo_path = tmp_path / "unencrypted-import"
        repo_path.mkdir()
        (repo_path / "config").write_text("[repository]\n", encoding="utf-8")

        verify_result = {
            "success": True,
            "info": {"encryption": {"mode": "none"}},
        }

        with (
            patch(
                "app.api.repositories.verify_existing_repository",
                new=AsyncMock(return_value=verify_result),
            ) as mock_verify,
            patch(
                "app.api.repositories.mqtt_service.sync_state_with_db",
                return_value=None,
            ),
        ):
            response = test_client.post(
                "/api/repositories/import",
                json={
                    "name": "Imported Unencrypted Repo",
                    "path": str(repo_path),
                    "compression": "lz4",
                    "mode": "observe",
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["repository"]["encryption"] == "none"
        assert mock_verify.await_args.args[1] is None

    def test_import_repository_rejects_directory_named_config(
        self, test_client: TestClient, admin_headers, tmp_path
    ):
        repo_path = tmp_path / "invalid-import"
        repo_path.mkdir()
        (repo_path / "config").mkdir()

        response = test_client.post(
            "/api/repositories/import",
            json={
                "name": "Invalid Imported Repo",
                "path": str(repo_path),
                "compression": "lz4",
                "mode": "observe",
            },
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.notValidBorgRepository"
        )

    def test_import_repository_delegates_borg2_payloads_to_v2_api(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        with patch(
            "app.api.v2.repositories._rinfo",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps({"repository": {"id": 1}}),
                    "stderr": "",
                }
            ),
        ):
            response = test_client.post(
                "/api/repositories/import",
                json={
                    "name": "Delegated Borg2 Import",
                    "path": "/tmp/delegated-borg2-import",
                    "borg_version": 2,
                    "encryption": "none",
                    "source_directories": ["/data/source"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Delegated Borg2 Import")
            .first()
        )
        assert repo is not None
        assert repo.borg_version == 2


@pytest.mark.unit
class TestRepositoriesArchives:
    """Test repository archives listing"""

    def test_list_repository_archives_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test listing archives for non-existent repository returns 404"""
        response = test_client.get(
            "/api/repositories/99999/archives", headers=admin_headers
        )

        assert response.status_code == 404


@pytest.mark.unit
class TestRepositoriesJobStatus:
    """Test repository job status endpoints"""

    def test_get_repository_check_jobs(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting repository check jobs returns 200"""
        repo = Repository(
            name="Job Repo",
            path="/job/repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/check-jobs", headers=admin_headers
        )

        assert response.status_code == 200

    def test_get_repository_check_jobs_scheduled_only(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Scheduled Check Repo",
            path="/job/scheduled-check-repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        test_db.add_all(
            [
                seed_job_operation(
                    test_db,
                    "check",
                    repository_id=repo.id,
                    status="completed",
                    scheduled_check=True,
                ),
                seed_job_operation(
                    test_db,
                    "check",
                    repository_id=repo.id,
                    status="completed",
                    scheduled_check=False,
                ),
            ]
        )
        test_db.commit()

        response = test_client.get(
            f"/api/repositories/{repo.id}/check-jobs?scheduled_only=true",
            headers=admin_headers,
        )

        assert response.status_code == 200
        jobs = response.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["scheduled_check"] is True

    def test_get_repository_compact_jobs(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting repository compact jobs returns 200"""
        repo = Repository(
            name="Job Repo",
            path="/job/repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/compact-jobs", headers=admin_headers
        )

        assert response.status_code == 200

    def test_get_repository_prune_jobs(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting repository prune jobs returns 200"""
        repo = Repository(
            name="Job Repo",
            path="/job/repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/prune-jobs", headers=admin_headers
        )

        assert response.status_code == 200

    def test_get_repository_running_jobs(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting repository running jobs returns 200"""
        repo = Repository(
            name="Job Repo",
            path="/job/repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/running-jobs", headers=admin_headers
        )

        assert response.status_code == 200

    @pytest.mark.parametrize(
        "kind,response_key",
        [
            ("check", "check_job"),
            ("compact", "compact_job"),
            ("prune", "prune_job"),
            ("restore_check", "restore_check_job"),
        ],
    )
    def test_get_repository_running_jobs_includes_a_queued_operation(
        self, test_client: TestClient, admin_headers, test_db, kind, response_key
    ):
        """Phase 5 moved check, compact, prune, and restore check to
        `operations`; this endpoint must still see them as running work,
        since nothing writes new rows to their legacy tables any more."""
        from app.database.models import Operation
        from app.services.operations.vocab import category_for

        repo = Repository(
            name=f"Queued {response_key} Repo",
            path=f"/job/queued-{response_key}-repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        # A raw insert, not `enqueue()`: `enqueue()` wakes the real
        # background runner, which would then actually dispatch this row
        # against a repository with no real Borg data behind it.
        op = Operation(
            repository_id=repo.id,
            kind=kind,
            category=category_for(kind),
            status="queued",
            trigger="manual",
            priority=0,
            run_id="test-run",
        )
        test_db.add(op)
        test_db.commit()

        response = test_client.get(
            f"/api/repositories/{repo.id}/running-jobs", headers=admin_headers
        )

        assert response.status_code == 200
        data = response.json()
        assert data["has_running_jobs"] is True
        assert data[response_key]["id"] == op.id
        assert data[response_key]["status"] == "pending"

    def test_get_check_jobs_repository_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting check jobs for non-existent repository returns 200 with empty list"""
        response = test_client.get(
            "/api/repositories/99999/check-jobs", headers=admin_headers
        )

        # Returns 200 with empty list, not 404
        assert response.status_code == 200
        data = response.json()
        assert "jobs" in data or isinstance(data, list)

    def test_get_compact_jobs_repository_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting compact jobs for non-existent repository returns 200 with empty list"""
        response = test_client.get(
            "/api/repositories/99999/compact-jobs", headers=admin_headers
        )

        # Returns 200 with empty list, not 404
        assert response.status_code == 200
        data = response.json()
        assert "jobs" in data or isinstance(data, list)

    def test_get_prune_jobs_repository_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting prune jobs for non-existent repository returns 200 with empty list"""
        response = test_client.get(
            "/api/repositories/99999/prune-jobs", headers=admin_headers
        )

        # Returns 200 with empty list, not 404
        assert response.status_code == 200
        data = response.json()
        assert "jobs" in data or isinstance(data, list)

    def test_get_running_jobs_repository_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting running jobs for non-existent repository returns 200 with status"""
        response = test_client.get(
            "/api/repositories/99999/running-jobs", headers=admin_headers
        )

        # Returns 200 with status structure, not 404
        assert response.status_code == 200
        data = response.json()
        assert "has_running_jobs" in data or "jobs" in data or isinstance(data, list)


@pytest.mark.unit
class TestRepositoryCheck:
    """Test repository check endpoints"""

    def test_start_check_stores_extra_flags(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Manual repository checks should store advanced check flags on the job."""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/check",
            headers=admin_headers,
            json={
                "max_duration": 0,
                "check_extra_flags": "  --repair --archives-only  ",
            },
        )

        assert response.status_code == 200
        # Phase 5: the flags live in `operations.params` (spec 6.2), trimmed.
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.kind == "check"
        assert op.params["max_duration"] == 0
        assert op.params["extra_flags"] == "--repair --archives-only"

    def test_start_check_rejects_full_check_flags_with_partial_duration(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Full-check flags should require unlimited/manual full check duration."""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/check",
            headers=admin_headers,
            json={
                "max_duration": 600,
                "check_extra_flags": " --verify-data ",
            },
        )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == (
            "backend.errors.repo.checkFlagsRequireUnlimitedDuration"
        )
        assert response.json()["detail"]["params"]["flags"] == "--verify-data"


@pytest.mark.unit
class TestRepositoryCheckSchedule:
    """Test repository check schedule endpoints"""

    def test_get_check_schedule(self, test_client: TestClient, admin_headers, test_db):
        """Test getting check schedule for a repository"""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
            check_cron_expression="0 2 * * 0",  # Weekly on Sunday at 2 AM
            check_max_duration=3600,
            check_extra_flags="--verify-data",
            notify_on_check_success=False,
            notify_on_check_failure=True,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/check-schedule", headers=admin_headers
        )

        assert response.status_code == 200
        data = response.json()
        assert data["repository_id"] == repo.id
        assert data["check_cron_expression"] == "0 2 * * 0"
        assert data["check_max_duration"] == 3600
        assert data["check_extra_flags"] == "--verify-data"
        assert data["notify_on_check_success"] == False
        assert data["notify_on_check_failure"] == True
        assert data["enabled"] == True

    def test_get_check_schedule_disabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test getting check schedule for repository with no schedule"""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
            check_cron_expression=None,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/check-schedule", headers=admin_headers
        )

        assert response.status_code == 200
        data = response.json()
        assert data["repository_id"] == repo.id
        assert data["check_cron_expression"] is None
        assert data["enabled"] == False

    def test_update_check_schedule(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test updating check schedule for a repository"""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        # Update check schedule
        payload = {
            "cron_expression": "0 3 * * *",  # Daily at 3 AM
            "max_duration": 0,
            "check_extra_flags": "  --repair --save-space  ",
            "notify_on_success": True,
            "notify_on_failure": False,
        }
        response = test_client.put(
            f"/api/repositories/{repo.id}/check-schedule",
            headers=admin_headers,
            json=payload,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] == True
        assert data["repository"]["check_cron_expression"] == "0 3 * * *"
        assert data["repository"]["check_max_duration"] == 0
        assert data["repository"]["check_extra_flags"] == "--repair --save-space"
        assert data["repository"]["notify_on_check_success"] == True
        assert data["repository"]["notify_on_check_failure"] == False
        assert data["repository"]["next_scheduled_check"] is not None

    def test_update_check_schedule_rejects_full_check_flags_with_partial_duration(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Scheduled full-check flags must be paired with max_duration 0."""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}/check-schedule",
            headers=admin_headers,
            json={
                "cron_expression": "0 3 * * *",
                "max_duration": 3600,
                "check_extra_flags": " --verify-data ",
            },
        )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == (
            "backend.errors.repo.checkFlagsRequireUnlimitedDuration"
        )
        assert response.json()["detail"]["params"]["flags"] == "--verify-data"

    @pytest.mark.parametrize(
        "flags", ["--verify-data --rsh='sh -c id'", "--verify-data; id", "id"]
    )
    def test_update_check_schedule_rejects_disallowed_flags(
        self, test_client: TestClient, admin_headers, test_db, flags
    ):
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}/check-schedule",
            headers=admin_headers,
            json={
                "cron_expression": "0 3 * * *",
                "max_duration": 0,
                "check_extra_flags": flags,
            },
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"] == "backend.errors.repo.invalidBorgFlags"
        )
        test_db.refresh(repo)
        assert repo.check_extra_flags is None

    @pytest.mark.parametrize("flags", ["--rsh='sh -c id'", "--verify-data && id"])
    def test_manual_check_rejects_disallowed_flags(
        self, test_client: TestClient, admin_headers, test_db, flags
    ):
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/check",
            headers=admin_headers,
            json={"max_duration": 0, "check_extra_flags": flags},
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"] == "backend.errors.repo.invalidBorgFlags"
        )

    def test_update_check_schedule_allows_verify_data_with_unlimited_duration(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """`--verify-data` is valid when scheduled checks run without a max duration."""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}/check-schedule",
            headers=admin_headers,
            json={
                "cron_expression": "0 3 * * *",
                "max_duration": 0,
                "check_extra_flags": " --verify-data ",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["repository"]["check_max_duration"] == 0
        assert data["repository"]["check_extra_flags"] == "--verify-data"

    def test_update_check_schedule_disable(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Test disabling check schedule for a repository"""
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
            check_cron_expression="0 2 * * 0",  # Weekly on Sunday at 2 AM
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        # Disable check schedule
        payload = {"cron_expression": ""}
        response = test_client.put(
            f"/api/repositories/{repo.id}/check-schedule",
            headers=admin_headers,
            json=payload,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] == True
        assert data["repository"]["check_cron_expression"] is None
        assert data["repository"]["next_scheduled_check"] is None

    def test_get_check_schedule_not_found(self, test_client: TestClient, admin_headers):
        """Test getting check schedule for non-existent repository"""
        response = test_client.get(
            "/api/repositories/99999/check-schedule", headers=admin_headers
        )

        assert response.status_code == 404

    def test_update_check_schedule_not_found(
        self, test_client: TestClient, admin_headers
    ):
        """Test updating check schedule for non-existent repository"""
        payload = {"cron_expression": "0 2 * * 0"}
        response = test_client.put(
            "/api/repositories/99999/check-schedule",
            headers=admin_headers,
            json=payload,
        )

        assert response.status_code == 404


@pytest.mark.unit
class TestRepositoryRestoreCheckSchedule:
    def test_get_restore_check_schedule(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
            restore_check_cron_expression="0 5 * * 1",
            restore_check_timezone="Europe/Berlin",
            restore_check_paths='["etc/hostname"]',
            notify_on_restore_check_success=False,
            notify_on_restore_check_failure=True,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.get(
            f"/api/repositories/{repo.id}/restore-check-schedule", headers=admin_headers
        )

        assert response.status_code == 200
        data = response.json()
        assert data["repository_id"] == repo.id
        assert data["restore_check_cron_expression"] == "0 5 * * 1"
        assert data["restore_check_timezone"] == "Europe/Berlin"
        assert data["timezone"] == "Europe/Berlin"
        assert data["restore_check_paths"] == ["etc/hostname"]
        assert data["notify_on_restore_check_failure"] == True
        assert data["restore_check_mode"] == "probe_paths"
        assert data["restore_check_canary_enabled"] == False
        assert data["enabled"] == True

    def test_update_restore_check_schedule(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        payload = {
            "cron_expression": "0 6 * * *",
            "timezone": "Asia/Kolkata",
            "paths": ["etc/hostname", "var/log"],
            "notify_on_success": True,
            "notify_on_failure": False,
        }
        response = test_client.put(
            f"/api/repositories/{repo.id}/restore-check-schedule",
            headers=admin_headers,
            json=payload,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] == True
        assert data["repository"]["restore_check_cron_expression"] == "0 6 * * *"
        assert data["repository"]["restore_check_timezone"] == "Asia/Kolkata"
        assert data["repository"]["timezone"] == "Asia/Kolkata"
        assert data["repository"]["restore_check_paths"] == [
            "etc/hostname",
            "var/log",
        ]
        assert data["repository"]["restore_check_mode"] == "probe_paths"
        assert data["repository"]["restore_check_canary_enabled"] == False
        assert data["repository"]["notify_on_restore_check_success"] == True
        assert data["repository"]["notify_on_restore_check_failure"] == False
        assert data["repository"]["next_scheduled_restore_check"] is not None

    def test_update_restore_check_schedule_defaults_to_canary_mode(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Canary Repo",
            path="/tmp/canary",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}/restore-check-schedule",
            headers=admin_headers,
            json={"cron_expression": "0 7 * * *", "paths": [], "full_archive": False},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["repository"]["restore_check_mode"] == "canary"
        assert data["repository"]["restore_check_canary_enabled"] == True

        test_db.refresh(repo)
        assert repo.restore_check_canary_enabled is True

        disable_response = test_client.put(
            f"/api/repositories/{repo.id}/restore-check-schedule",
            headers=admin_headers,
            json={"cron_expression": ""},
        )

        assert disable_response.status_code == 200
        assert (
            disable_response.json()["repository"]["restore_check_canary_enabled"]
            == False
        )
        test_db.refresh(repo)
        assert repo.restore_check_canary_enabled is False

    def test_update_restore_check_schedule_rejects_canary_for_observe_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Observe Repo",
            path="/tmp/observe",
            encryption="none",
            repository_type="local",
            mode="observe",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}/restore-check-schedule",
            headers=admin_headers,
            json={"cron_expression": "0 7 * * *", "paths": [], "full_archive": False},
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.restoreCheckCanaryUnsupportedObserve"
        )

    def test_update_restore_check_schedule_allows_probe_paths_for_observe_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Observe Repo",
            path="/tmp/observe",
            encryption="none",
            repository_type="local",
            mode="observe",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.put(
            f"/api/repositories/{repo.id}/restore-check-schedule",
            headers=admin_headers,
            json={
                "cron_expression": "0 7 * * *",
                "paths": ["etc/hostname"],
                "full_archive": False,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["repository"]["restore_check_mode"] == "probe_paths"
        assert data["repository"]["restore_check_canary_enabled"] == False

    def test_start_restore_check_job(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Test Repo",
            path="/tmp/test",
            encryption="none",
            repository_type="local",
            restore_check_paths='["etc/hostname"]',
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/restore-check",
            headers=admin_headers,
            json={},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "backend.success.repo.restoreCheckJobStarted"
        op = test_db.get(Operation, data["job_id"])
        assert op.kind == "restore_check"
        assert op.category == "restore"

    def test_manual_canary_restore_check_marks_canary_for_future_backups(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Canary Repo",
            path="/tmp/canary",
            encryption="none",
            repository_type="local",
            restore_check_canary_enabled=False,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/restore-check",
            headers=admin_headers,
            json={"paths": [], "full_archive": False},
        )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.restore_check_canary_enabled is True
        assert repo.restore_check_paths == "[]"
        assert repo.restore_check_full_archive is False

    def test_manual_canary_restore_check_rejects_observe_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Observe Repo",
            path="/tmp/observe",
            encryption="none",
            repository_type="local",
            mode="observe",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/restore-check",
            headers=admin_headers,
            json={"paths": [], "full_archive": False},
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.restoreCheckCanaryUnsupportedObserve"
        )

    def test_manual_probe_restore_check_allows_observe_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Observe Repo",
            path="/tmp/observe",
            encryption="none",
            repository_type="local",
            mode="observe",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.post(
            f"/api/repositories/{repo.id}/restore-check",
            headers=admin_headers,
            json={"paths": ["etc/hostname"], "full_archive": False},
        )

        assert response.status_code == 200


@pytest.mark.unit
class TestBorgEnvironmentSetup:
    """Test borg environment setup functions"""

    def test_setup_borg_env_sets_relocated_repo_access(self):
        """Test that setup_borg_env sets BORG_RELOCATED_REPO_ACCESS_IS_OK"""
        from app.api.repositories import setup_borg_env

        env = setup_borg_env()

        assert "BORG_RELOCATED_REPO_ACCESS_IS_OK" in env
        assert env["BORG_RELOCATED_REPO_ACCESS_IS_OK"] == "yes"

    def test_setup_borg_env_sets_managed_rclone_config(self):
        """Direct Borg 2 rclone commands must use Borg UI's managed config."""
        from app.api.repositories import setup_borg_env
        from app.config import settings

        env = setup_borg_env()

        assert env["RCLONE_CONFIG"] == f"{settings.rclone_config_root}/rclone.conf"

    def test_setup_borg_env_sets_unencrypted_repo_access(self):
        """Test that setup_borg_env sets BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK"""
        from app.api.repositories import setup_borg_env

        env = setup_borg_env()

        assert "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK" in env
        assert env["BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK"] == "yes"

    def test_setup_borg_env_sets_passphrase(self):
        """Test that setup_borg_env sets passphrase when provided"""
        from app.api.repositories import setup_borg_env

        env = setup_borg_env(passphrase="test-passphrase")

        assert "BORG_PASSPHRASE" in env
        assert env["BORG_PASSPHRASE"] == "test-passphrase"

    def test_setup_borg_env_no_passphrase_when_not_provided(self):
        """Test that setup_borg_env doesn't set passphrase when not provided"""
        from app.api.repositories import setup_borg_env

        env = setup_borg_env()

        assert "BORG_PASSPHRASE" not in env

    def test_setup_borg_env_sets_lock_wait(self):
        """Test that setup_borg_env sets BORG_LOCK_WAIT"""
        from app.api.repositories import setup_borg_env

        env = setup_borg_env()

        assert "BORG_LOCK_WAIT" in env
        assert env["BORG_LOCK_WAIT"] == "180"

    def test_setup_borg_env_sets_hostname_unique(self):
        """Test that setup_borg_env sets BORG_HOSTNAME_IS_UNIQUE"""
        from app.api.repositories import setup_borg_env

        env = setup_borg_env()

        assert "BORG_HOSTNAME_IS_UNIQUE" in env
        assert env["BORG_HOSTNAME_IS_UNIQUE"] == "yes"

    def test_setup_borg_env_sets_ssh_opts(self):
        """Test that setup_borg_env sets BORG_RSH when ssh_opts provided"""
        from app.api.repositories import setup_borg_env

        ssh_opts = ["-o", "StrictHostKeyChecking=no"]
        env = setup_borg_env(ssh_opts=ssh_opts)

        assert "BORG_RSH" in env
        assert "StrictHostKeyChecking=no" in env["BORG_RSH"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "deletion_marker",
    [
        pytest.param({"status": "deleted"}, id="status-deleted"),
        pytest.param({"deleted_at": datetime.utcnow()}, id="deleted_at-set"),
    ],
)
@pytest.mark.parametrize("validator", ["backup", "repository_operation", "script"])
def test_agent_validators_reject_deleted_agent(test_db, deletion_marker, validator):
    # Each marker alone must be enough: a row can carry either one depending
    # on which code path deleted the agent.
    from app.services.repository_executor import (
        validate_agent_backup_repository,
        validate_agent_repository_operation,
        validate_agent_script,
    )

    agent = AgentMachine(
        name="Gone Agent",
        agent_id="agt_gone",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        capabilities=["repository.info", "script.run"],
        **{"status": "online", **deletion_marker},
    )
    test_db.add(agent)
    test_db.commit()
    repo = Repository(
        name="Orphaned Agent Repo",
        path="/agent/repo",
        encryption="none",
        compression="lz4",
        executor_type="agent",
        execution_target="agent",
        agent_machine_id=agent.id,
        repository_type="local",
        source_directories=json.dumps(["/data"]),
    )
    test_db.add(repo)
    test_db.commit()

    with pytest.raises(HTTPException) as exc_info:
        if validator == "backup":
            validate_agent_backup_repository(test_db, repo)
        elif validator == "repository_operation":
            validate_agent_repository_operation(
                test_db, repo, job_kind="repository.info"
            )
        else:
            validate_agent_script(agent)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["key"] == "backend.errors.agents.agentNotQueueable"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wait_for_agent_job_failure_surfaces_borg_stderr(test_db):
    from datetime import timezone

    from app.services.repository_executor import (
        wait_for_agent_repository_operation_job,
    )

    agent = AgentMachine(
        name="Pi",
        agent_id="agt_pi_stderr",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
    )
    test_db.add(agent)
    test_db.commit()
    now = datetime.now(timezone.utc)
    job = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status="failed",
        payload={"schema_version": 1, "job_kind": "repository.info"},
        error_message="repository.info exited with code 2",
        created_at=now,
        updated_at=now,
    )
    test_db.add(job)
    test_db.commit()
    test_db.add(
        AgentJobLog(
            agent_job_id=job.id,
            sequence=2,
            stream="stderr",
            message=(
                "Failed to create/acquire the lock /repo/lock.exclusive "
                "(Permission denied).\nTraceback (most recent call last):\n  ..."
            ),
            created_at=now,
            received_at=now,
        )
    )
    test_db.commit()

    with pytest.raises(HTTPException) as exc_info:
        await wait_for_agent_repository_operation_job(
            test_db, job.id, timeout_seconds=1
        )

    # a permission refusal on the agent host is the user's to fix
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["key"] == (
        "backend.errors.agents.repositoryOperationFailedWithReason"
    )
    assert exc_info.value.detail["params"]["reason"] == (
        "repository.info exited with code 2: "
        "Failed to create/acquire the lock /repo/lock.exclusive (Permission denied)."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("permanent", [False, True])
async def test_authorization_delete_handler_requires_admin(
    test_db, operator_user, tmp_path, permanent
):
    from app.api.repositories import (
        delete_repository,
        permanently_delete_repository,
        RepositoryPermanentDeleteRequest,
    )

    operator_user.all_repositories_role = "operator"
    root = tmp_path / "private-repository"
    root.mkdir()
    repo = Repository(
        name="private-repository", path=str(root), repository_type="local"
    )
    test_db.add(repo)
    test_db.commit()
    with pytest.raises(HTTPException) as exc:
        if permanent:
            await permanently_delete_repository(
                repo.id,
                RepositoryPermanentDeleteRequest(
                    understood=True, confirmation_phrase=repo.name
                ),
                operator_user,
                test_db,
            )
        else:
            await delete_repository(repo.id, operator_user, test_db)
    assert exc.value.status_code == 403
    assert root.is_dir()
    assert test_db.get(Repository, repo.id) is not None


@pytest.mark.parametrize("permanent", [False, True])
def test_authorization_delete_http_requires_admin(
    test_client, test_db, operator_user, operator_headers, tmp_path, permanent
):
    operator_user.all_repositories_role = "operator"
    root = tmp_path / "http-private-repository"
    root.mkdir()
    repo = Repository(
        name="http-private-repository", path=str(root), repository_type="local"
    )
    test_db.add(repo)
    test_db.commit()
    if permanent:
        response = test_client.post(
            f"/api/repositories/{repo.id}/permanent-delete",
            headers=operator_headers,
            json={"understood": True, "confirmation_phrase": repo.name},
        )
    else:
        response = test_client.delete(
            f"/api/repositories/{repo.id}", headers=operator_headers
        )
    assert response.status_code == 403
    assert root.is_dir()
    assert test_db.get(Repository, repo.id) is not None
