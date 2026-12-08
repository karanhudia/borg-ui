"""
Unit tests for archives API endpoints

These tests focus on:
- Authentication and authorization
- Input validation
- Error handling
- Resource existence validation

Integration tests (test_api_archives_integration.py) handle:
- Real borg operations
- Archive listing, info, contents
- File downloads
- Encryption
"""

import asyncio
import base64
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.core.security import get_password_hash
from app.services.operations.job_facade import resolve_maintenance_job
from tests.utils.downloads import (
    BEFORE_THE_FIRST_BYTES,
    WAYS_TO_LEAVE,
    AbandonedTarDownload,
)
from tests.utils.operations import seed_job_operation
from tests.utils.ssh import ssh_connection
from app.database.models import (
    AgentMachine,
    Repository,
    SystemSettings,
)


def _create_agent(test_db, *capabilities: str) -> AgentMachine:
    agent = AgentMachine(
        name="Archive Download Agent",
        agent_id="agt_archive_download",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=list(capabilities),
    )
    test_db.add(agent)
    test_db.commit()
    test_db.refresh(agent)
    return agent


@pytest.mark.unit
class TestArchivesAuthentication:
    """Test authentication and authorization for archives endpoints"""

    def test_list_archives_no_auth_returns_403(self, test_client: TestClient):
        """
        Verify unauthenticated requests are rejected.
        NOTE: FastAPI's HTTPBearer returns 403 for missing credentials.
        """
        response = test_client.get("/api/archives/list?repository=/tmp/repo")
        assert response.status_code == 401

    def test_get_archive_info_no_auth_returns_403(self, test_client: TestClient):
        """Verify unauthenticated archive info requests are rejected"""
        response = test_client.get("/api/archives/myarchive/info?repository=/tmp/repo")
        assert response.status_code == 401

    def test_get_archive_contents_no_auth_returns_403(self, test_client: TestClient):
        """Verify unauthenticated archive contents requests are rejected"""
        response = test_client.get(
            "/api/archives/myarchive/contents?repository=/tmp/repo"
        )
        assert response.status_code == 401

    def test_delete_archive_no_auth_returns_403(self, test_client: TestClient):
        """Verify unauthenticated archive deletion is rejected"""
        response = test_client.delete("/api/archives/myarchive?repository=/tmp/repo")
        assert response.status_code == 401


@pytest.mark.unit
class TestArchivesResourceValidation:
    """Test resource existence validation"""

    def test_list_archives_nonexistent_repository_returns_404(
        self, test_client: TestClient, admin_headers
    ):
        """Should return 404 when repository doesn't exist in database"""
        response = test_client.get(
            "/api/archives/list?repository=/nonexistent/path", headers=admin_headers
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.restore.repositoryNotFound"
        )

    def test_delete_archive_enqueues_and_the_executor_dispatches_through_borg_router(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        """Phase 5: the delete route no longer dispatches directly. It
        enqueues an operation, and `BorgRouter.delete_archive` inside the
        executor is what routes to Borg 1, Borg 2, or an agent."""
        from app.database.models import Operation
        from app.services.operations.executors import maintenance

        repo = Repository(
            name="V2 Repo",
            path="/tmp/v2-repo",
            encryption="none",
            repository_type="local",
            borg_version=2,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        response = test_client.delete(
            "/api/archives/archive-1",
            params={"repository": repo.path},
            headers=admin_headers,
        )

        assert response.status_code == 200
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.kind == "delete_archive"
        assert op.params["archive_name"] == "archive-1"

        ctx = SimpleNamespace(
            db=test_db,
            operation=op,
            operation_id=op.id,
            repository_id=repo.id,
            kind="delete_archive",
            params=dict(op.params or {}),
            cancelled=lambda: False,
            cancel_decided=lambda: False,
            resumed=False,
            log=lambda line: None,
        )
        fake_router = Mock(delete_archive=AsyncMock())
        with patch(
            "app.services.operations.executors.maintenance.BorgRouter",
            return_value=fake_router,
        ) as mock_router:
            await_result = asyncio.run(maintenance.run_delete_archive(ctx))

        mock_router.assert_called_once()
        routed_repo = mock_router.call_args.args[0]
        assert routed_repo.id == repo.id
        assert routed_repo.borg_version == repo.borg_version
        fake_router.delete_archive.assert_awaited_once_with(
            op.id, "archive-1", raise_busy=True
        )
        assert await_result is not None

    def test_delete_archive_borg2_addresses_series_by_aid_selector(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        # A Borg 2 series name is ambiguous, so the frontend sends the archive
        # id; the endpoint must wrap it as aid:<hex> before deleting, otherwise
        # borg matches N archives in the series.
        from app.database.models import Operation
        from app.services.operations.executors import maintenance

        repo = Repository(
            name="V2 Repo",
            path="/tmp/v2-aid-repo",
            encryption="none",
            repository_type="local",
            borg_version=2,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        hex_id = "a1b2c3d4e5f60718"
        response = test_client.delete(
            f"/api/archives/{hex_id}",
            params={"repository": repo.path},
            headers=admin_headers,
        )

        assert response.status_code == 200
        job_id = response.json()["job_id"]
        op = test_db.get(Operation, job_id)
        assert op.params["archive_name"] == f"aid:{hex_id}"

        ctx = SimpleNamespace(
            db=test_db,
            operation=op,
            operation_id=op.id,
            repository_id=repo.id,
            kind="delete_archive",
            params=dict(op.params or {}),
            cancelled=lambda: False,
            cancel_decided=lambda: False,
            resumed=False,
            log=lambda line: None,
        )
        fake_router = Mock(delete_archive=AsyncMock())
        with patch(
            "app.services.operations.executors.maintenance.BorgRouter",
            return_value=fake_router,
        ):
            asyncio.run(maintenance.run_delete_archive(ctx))

        fake_router.delete_archive.assert_awaited_once_with(
            job_id, f"aid:{hex_id}", raise_busy=True
        )

    def test_delete_job_status_applies_log_save_policy(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        settings = test_db.query(SystemSettings).first()
        if settings is None:
            settings = SystemSettings()
            test_db.add(settings)
        settings.log_save_policy = "failed_only"
        repo = Repository(
            name="Archive Repo",
            path="/tmp/archive-repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.flush()
        log_file = tmp_path / "delete.log"
        log_file.write_text("archive deleted", encoding="utf-8")
        job = seed_job_operation(
            test_db,
            "delete_archive",
            repository_id=repo.id,
            repository_path=repo.path,
            archive_name="archive-1",
            status="completed",
            started_at=datetime(2026, 4, 27, 3, 0, 6),
            completed_at=datetime(2026, 4, 27, 3, 5, 6),
            log_file_path=str(log_file),
            has_logs=True,
        )
        test_db.commit()

        response = test_client.get(
            f"/api/archives/delete-jobs/{job.id}",
            headers=admin_headers,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["logs"] is None
        assert body["has_logs"] is False


@pytest.mark.unit
class TestArchivesSshEnvironment:
    def test_list_archives_uses_repo_ssh_environment(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        repo = Repository(
            name="SSH Repo",
            path="ssh://borgsmoke@127.0.0.1:2222/home/borgsmoke/remote-repo",
            repository_type="ssh",
            connection_id=ssh_connection(test_db).id,
            passphrase=None,
        )
        test_db.add(repo)
        test_db.commit()

        fake_key_path = "/tmp/test-ssh.key"
        with (
            patch(
                "app.api.archives.resolve_repo_ssh_key_file", return_value=fake_key_path
            ),
            patch(
                "app.api.archives.os.path.exists",
                side_effect=lambda path: path == fake_key_path,
            ),
            patch("app.api.archives.os.unlink") as mock_unlink,
            patch(
                "app.api.archives.borg.list_archives",
                new=AsyncMock(
                    return_value={"success": True, "stdout": {"archives": []}}
                ),
            ) as mock_list_archives,
        ):
            response = test_client.get(
                f"/api/archives/list?repository={repo.path}",
                headers=admin_headers,
            )

        assert response.status_code == 200
        _, kwargs = mock_list_archives.await_args
        assert kwargs["env"]["BORG_RSH"].startswith("ssh -i /tmp/test-ssh.key")
        mock_unlink.assert_called_once_with(fake_key_path)

    def test_archive_info_uses_repo_ssh_environment_for_contents(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        repo = Repository(
            name="SSH Repo",
            path="ssh://borgsmoke@127.0.0.1:2222/home/borgsmoke/remote-repo",
            repository_type="ssh",
            connection_id=ssh_connection(test_db).id,
            passphrase=None,
        )
        test_db.add(repo)
        test_db.commit()

        with (
            patch("app.api.archives.resolve_repo_ssh_key_file", return_value=None),
            patch(
                "app.api.archives.borg.info_archive",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": '{"archives":[{"name":"arch1"}]}',
                    }
                ),
            ) as mock_info_archive,
            patch(
                "app.api.archives.borg.list_archive_contents",
                new=AsyncMock(return_value={"success": True, "stdout": ""}),
            ) as mock_list_contents,
        ):
            response = test_client.get(
                f"/api/archives/arch1/info?repository={repo.path}&include_files=true",
                headers=admin_headers,
            )

        assert response.status_code == 200
        _, info_kwargs = mock_info_archive.await_args
        _, contents_kwargs = mock_list_contents.await_args
        assert "BORG_RSH" in info_kwargs["env"]
        assert "BORG_RSH" in contents_kwargs["env"]

    @pytest.mark.parametrize(
        "stderr,expected",
        [
            # Pruned while the page was open (dashboard 5cb5aa55c3749b6b).
            ("Archive 29435c4a does not exist\n", 404),
            ("unexplained failure", 500),
        ],
    )
    def test_archive_info_failure_is_classified(
        self, test_client: TestClient, admin_headers, test_db, stderr, expected
    ):
        repo = Repository(name="Local", path="/tmp/info-repo", repository_type="local")
        test_db.add(repo)
        test_db.commit()

        with patch(
            "app.api.archives.borg.info_archive",
            new=AsyncMock(
                return_value={"success": False, "return_code": 2, "stderr": stderr}
            ),
        ):
            response = test_client.get(
                f"/api/archives/a1/info?repository={repo.path}",
                headers=admin_headers,
            )

        assert response.status_code == expected

    def test_get_archive_info_nonexistent_repository_returns_404(
        self, test_client: TestClient, admin_headers
    ):
        """Should return 404 when repository doesn't exist in database"""
        response = test_client.get(
            "/api/archives/myarchive/info?repository=/nonexistent/path",
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.restore.repositoryNotFound"
        )

    @pytest.mark.parametrize(
        "result,expected",
        [
            # Another process holds the lock (dashboard 2024cc496c8bcb8f).
            (
                {
                    "success": False,
                    "return_code": 2,
                    "stderr": "Failed to create/acquire the lock "
                    "/home/borg/lock.exclusive (timeout).",
                },
                423,
            ),
            ({"success": False, "return_code": 73, "stderr": "lock timeout"}, 423),
            # Our own lock was killed: a failed run, not a held repository.
            (
                {
                    "success": False,
                    "return_code": 73,
                    "stderr": "Our lock was killed by another borg process",
                },
                500,
            ),
            # The lock file cannot be created at all: a permission refusal.
            (
                {
                    "success": False,
                    "return_code": 72,
                    "stderr": "Failed to create/acquire the lock /r/lock.exclusive "
                    "([Errno 13] Permission denied: '/r/lock.exclusive')",
                },
                422,
            ),
            ({"success": False, "return_code": 2, "stderr": "unexplained"}, 500),
        ],
    )
    def test_get_archive_contents_failure_status(
        self, test_client: TestClient, admin_headers, test_db, result, expected
    ):
        repo = Repository(name="Contents Repo", path="/tmp/contents-repo")
        test_db.add(repo)
        test_db.commit()

        with patch(
            "app.api.archives.borg.list_archive_contents",
            new=AsyncMock(return_value=result),
        ):
            response = test_client.get(
                f"/api/archives/arch1/contents?repository={repo.path}",
                headers=admin_headers,
            )

        assert response.status_code == expected

    @pytest.mark.parametrize("contention,expected", [(True, 423), (False, 502)])
    def test_get_archive_contents_agent_lock_contention_is_423(
        self, test_client: TestClient, admin_headers, test_db, contention, expected
    ):
        from app.services.repository_executor import agent_operation_failed_detail

        repo = Repository(name="Agent Contents", path="/tmp/agent-contents")
        test_db.add(repo)
        test_db.commit()
        failure = HTTPException(
            status_code=502,
            detail=agent_operation_failed_detail("locked", lock_contention=contention),
        )

        with (
            patch("app.api.archives.is_agent_executor", return_value=True),
            patch(
                "app.api.archives._agent_read_result",
                new=AsyncMock(side_effect=failure),
            ),
        ):
            response = test_client.get(
                f"/api/archives/arch1/contents?repository={repo.path}",
                headers=admin_headers,
            )

        assert response.status_code == expected

    def test_get_archive_contents_nonexistent_repository_returns_404(
        self, test_client: TestClient, admin_headers
    ):
        """Should return 404 when repository doesn't exist in database"""
        response = test_client.get(
            "/api/archives/myarchive/contents?repository=/nonexistent/path",
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.restore.repositoryNotFound"
        )

    def test_delete_archive_nonexistent_repository_returns_404(
        self, test_client: TestClient, admin_headers
    ):
        """Should return 404 when repository doesn't exist in database"""
        response = test_client.delete(
            "/api/archives/myarchive?repository=/nonexistent/path",
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.restore.repositoryNotFound"
        )


@pytest.mark.unit
class TestDownloadFileEndpoint:
    """Test GET /archives/download endpoint validation"""

    def test_download_file_missing_token(self, test_client: TestClient):
        """Test download without authentication token"""
        response = test_client.get(
            "/api/archives/download?repository=/test/repo&archive=test-archive&file_path=/test.txt"
        )

        assert response.status_code == 401

    def test_download_file_invalid_token(self, test_client: TestClient):
        """Test download with invalid/expired token"""
        response = test_client.get(
            "/api/archives/download?repository=/test/repo&archive=test-archive&file_path=/test.txt&token=invalid-token"
        )

        # Should fail with invalid token
        assert response.status_code == 401

    def test_download_file_authorized_with_bearer_header(
        self, test_client: TestClient, admin_headers
    ):
        """Download endpoint should accept standard bearer auth without query token."""
        response = test_client.get(
            "/api/archives/download?repository=/nonexistent&archive=test-archive&file_path=/test.txt",
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.repositoryNotFound"
        )

    def test_download_file_proxy_auth_without_token(
        self, test_client: TestClient, monkeypatch
    ):
        """Proxy-auth mode should not require a JWT query token for downloads."""
        from app import config

        monkeypatch.setattr(config.settings, "disable_authentication", True)

        response = test_client.get(
            "/api/archives/download?repository=/nonexistent&archive=test-archive&file_path=/test.txt",
            headers={"X-Forwarded-User": "proxyuser"},
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.repositoryNotFound"
        )

    def test_download_file_repository_not_found(
        self, test_client: TestClient, test_db, admin_headers
    ):
        """Test download from non-existent repository"""
        response = test_client.get(
            "/api/archives/download?repository=/nonexistent&archive=test-archive&file_path=/test.txt",
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.repositoryNotFound"
        )

    def test_download_file_uses_repo_ssh_environment(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        repo = Repository(
            name="SSH Repo",
            path="ssh://borgsmoke@127.0.0.1:2222/home/borgsmoke/remote-repo",
            repository_type="ssh",
            connection_id=ssh_connection(test_db).id,
            passphrase=None,
        )
        test_db.add(repo)
        test_db.commit()

        fake_key_path = "/tmp/test-ssh.key"
        temp_dir = "/tmp/archive-download"
        extracted_path = os.path.realpath(os.path.join(temp_dir, "extracted.txt"))
        with (
            patch(
                "app.api.archives.resolve_repo_ssh_key_file", return_value=fake_key_path
            ),
            patch(
                "app.api.archives.os.path.exists",
                side_effect=lambda path: path in {fake_key_path, extracted_path},
            ),
            patch("app.api.archives.os.unlink") as mock_unlink,
            patch(
                "app.api.archives.tempfile.mkdtemp",
                return_value=temp_dir,
            ),
            patch(
                "app.api.archives.FileResponse",
                side_effect=lambda **kwargs: {"path": kwargs["path"]},
            ) as mock_file_response,
            patch(
                "app.api.archives.borg.extract_archive",
                new=AsyncMock(return_value={"success": True, "stdout": ""}),
            ) as mock_extract,
        ):
            response = test_client.get(
                f"/api/archives/download?repository={repo.path}&archive=test-archive&file_path=/extracted.txt",
                headers=admin_headers,
            )

        assert response.status_code == 200
        _, kwargs = mock_extract.await_args
        assert kwargs["env"]["BORG_RSH"].startswith("ssh -i /tmp/test-ssh.key")
        mock_file_response.assert_called_once()
        mock_unlink.assert_called_once_with(fake_key_path)

    def test_download_file_accepts_repository_id(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        repo = Repository(
            name="Local Repo",
            path="/tmp/local-repo",
            repository_type="local",
            passphrase=None,
        )
        test_db.add(repo)
        test_db.commit()

        temp_dir = "/tmp/archive-download"
        extracted_path = os.path.realpath(os.path.join(temp_dir, "extracted.txt"))
        with (
            patch("app.api.archives.resolve_repo_ssh_key_file", return_value=None),
            patch(
                "app.api.archives.os.path.exists",
                side_effect=lambda path: path == extracted_path,
            ),
            patch(
                "app.api.archives.tempfile.mkdtemp",
                return_value=temp_dir,
            ),
            patch(
                "app.api.archives.FileResponse",
                side_effect=lambda **kwargs: {"path": kwargs["path"]},
            ) as mock_file_response,
            patch(
                "app.api.archives.borg.extract_archive",
                new=AsyncMock(return_value={"success": True, "stdout": ""}),
            ) as mock_extract,
        ):
            response = test_client.get(
                f"/api/archives/download?repository={repo.id}&archive=test-archive&file_path=/extracted.txt",
                headers=admin_headers,
            )

        assert response.status_code == 200
        args, kwargs = mock_extract.await_args
        assert args == (
            repo.path,
            "test-archive",
            ["/extracted.txt"],
            "/tmp/archive-download",
        )
        assert kwargs["dry_run"] is False
        assert kwargs["remote_path"] == repo.remote_path
        assert kwargs["passphrase"] == repo.passphrase
        assert kwargs["bypass_lock"] == repo.bypass_lock
        mock_file_response.assert_called_once()

    def test_download_file_for_agent_repository_queues_extract_job(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        tmp_path,
    ):
        agent = _create_agent(test_db, "repository.extract_archive_file")
        repo = Repository(
            name="Agent Download Repo",
            path="/agent/repositories/app",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        archive_path = tmp_path / "extract"
        content = b"hello from the managed agent\n"
        queued_jobs = []

        def fake_queue(db, repository, *, job_kind, operation=None, **_kwargs):
            queued_jobs.append(
                {
                    "repository": repository,
                    "job_kind": job_kind,
                    "operation": operation,
                }
            )
            return Mock(id=42)

        with (
            patch(
                "app.api.archives.tempfile.mkdtemp",
                return_value=str(archive_path),
            ),
            patch(
                "app.api.archives.queue_agent_repository_operation_job",
                side_effect=fake_queue,
                create=True,
            ),
            patch(
                "app.api.archives.dispatch_agent_job_best_effort",
                new=AsyncMock(return_value=True),
                create=True,
            ) as dispatch_agent,
            patch(
                "app.api.archives.wait_for_agent_repository_operation_job",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "content_base64": base64.b64encode(content).decode("ascii"),
                        "stderr": "",
                    }
                ),
                create=True,
            ) as wait_for_agent,
            patch(
                "app.api.archives.borg.extract_archive",
                new=AsyncMock(return_value={"success": True, "stderr": ""}),
            ) as local_extract,
        ):
            response = test_client.get(
                f"/api/archives/download?repository={repo.id}&archive=test-archive&file_path=/extracted.txt",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.content == content
        assert queued_jobs == [
            {
                "repository": repo,
                "job_kind": "repository.extract_archive_file",
                "operation": {
                    "archive": "test-archive",
                    "file_path": "/extracted.txt",
                },
            }
        ]
        dispatch_agent.assert_awaited_once()
        wait_for_agent.assert_awaited_once_with(test_db, 42)
        local_extract.assert_not_awaited()

    def test_download_file_for_agent_repository_preserves_extract_failure(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        tmp_path,
    ):
        agent = _create_agent(test_db, "repository.extract_archive_file")
        repo = Repository(
            name="Agent Missing Repo",
            path="/agent/repositories/missing",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        stderr = "Repository /agent/repositories/missing does not exist.\n"
        with (
            patch(
                "app.api.archives.tempfile.mkdtemp",
                return_value=str(tmp_path / "extract"),
            ),
            patch(
                "app.api.archives.queue_agent_repository_operation_job",
                return_value=Mock(id=43),
            ),
            patch(
                "app.api.archives.dispatch_agent_job_best_effort",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.api.archives.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": False, "stderr": stderr}),
            ),
            patch(
                "app.api.archives.borg.extract_archive",
                new=AsyncMock(return_value={"success": True, "stderr": ""}),
            ) as local_extract,
        ):
            response = test_client.get(
                f"/api/archives/download?repository={repo.id}&archive=test-archive&file_path=/extracted.txt",
                headers=admin_headers,
            )

        # A missing repository is the user's state, not a server fault.
        assert response.status_code == 404
        assert response.json()["detail"] == {
            "key": "backend.errors.archives.failedExtractFile",
            "params": {"error": stderr},
        }
        local_extract.assert_not_awaited()


@pytest.mark.unit
class TestDownloadFolderEndpoint:
    def test_download_folder_streams_a_tar_from_borg(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = Repository(
            name="Local Repo", path="/tmp/local-repo", repository_type="local"
        )
        test_db.add(repo)
        test_db.commit()

        class TarStream:
            return_code = 0
            stderr = ""

            def __aiter__(self):
                async def chunks():
                    yield b"tar-bytes"

                return chunks()

            async def close(self):
                return None

        with patch(
            "app.api.archives.borg.export_archive_tar", return_value=TarStream()
        ) as export:
            response = test_client.get(
                f"/api/archives/download-folder?repository={repo.id}&archive=archive-1&directory_path=/documents/Projects",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.content == b"tar-bytes"
        assert response.headers["content-type"].startswith("application/x-tar")
        assert 'filename="Projects.tar"' in response.headers["content-disposition"]
        export.assert_called_once_with(
            repo.path,
            "archive-1",
            "/documents/Projects",
            remote_path=repo.remote_path,
            passphrase=repo.passphrase,
            bypass_lock=repo.bypass_lock,
            env=export.call_args.kwargs["env"],
            strip_components=1,
        )

    @pytest.mark.asyncio
    async def test_agent_tar_timeout_abandons_the_queued_job(self):
        from app.api.archives import _stream_agent_archive_tar

        class TimeoutStream:
            async def __anext__(self):
                raise TimeoutError

        agent_job = SimpleNamespace(id=17)
        relay = Mock()
        relay.stream.return_value = TimeoutStream()
        with (
            patch(
                "app.api.archives.queue_agent_repository_operation_job",
                return_value=agent_job,
            ),
            patch("app.api.archives.agent_artifact_relay", relay),
            patch("app.api.archives.dispatch_agent_job_best_effort", new=AsyncMock()),
            patch("app.api.archives.abandon_agent_repository_operation_job") as abandon,
        ):
            with pytest.raises(HTTPException) as exc_info:
                await _stream_agent_archive_tar(
                    Mock(), SimpleNamespace(id=3), "archive-1", "/Documents"
                )

        assert exc_info.value.status_code == 504
        abandon.assert_called_once()
        relay.unregister.assert_called_once_with(17)

    @pytest.mark.parametrize("leaves", WAYS_TO_LEAVE)
    async def test_a_client_that_goes_away_ends_the_server_tar_export(
        self, tmp_path, leaves
    ):
        """Borg is stopped and the key file removed when the download ends
        early, however the server learns that its client is gone."""
        from app.api import archives

        key_file = tmp_path / "ssh-key"
        key_file.write_text("key")
        download = AbandonedTarDownload(leaves)
        repo = SimpleNamespace(path="/tmp/repo", passphrase=None, bypass_lock=False)
        with (
            patch("app.api.archives._build_repo_env", return_value=({}, str(key_file))),
            patch("app.api.archives._remote_path_ending_read", return_value=None),
            patch("app.api.archives.borg.export_archive_tar", return_value=download),
        ):
            response = await archives._stream_server_archive_tar(
                repo, "archive-1", "/documents/Projects", Mock()
            )
            await download.serve(response)

        assert download.killed
        assert not key_file.exists()

    async def test_a_cancelled_wait_for_the_first_bytes_ends_the_server_tar_export(
        self, tmp_path
    ):
        """Borg is stopped and the key file removed when the request is
        cancelled before Borg has sent anything."""
        from app.api import archives

        key_file = tmp_path / "ssh-key"
        key_file.write_text("key")
        download = AbandonedTarDownload(BEFORE_THE_FIRST_BYTES)
        repo = SimpleNamespace(path="/tmp/repo", passphrase=None, bypass_lock=False)
        with (
            patch("app.api.archives._build_repo_env", return_value=({}, str(key_file))),
            patch("app.api.archives._remote_path_ending_read", return_value=None),
            patch("app.api.archives.borg.export_archive_tar", return_value=download),
        ):
            await download.cancel(
                lambda: archives._stream_server_archive_tar(
                    repo, "archive-1", "/documents/Projects", Mock()
                )
            )

        assert download.killed
        assert not key_file.exists()


@pytest.mark.unit
def test_archive_extract_selector_addresses_borg2_id_via_aid():
    from types import SimpleNamespace
    from app.api.archives import _archive_extract_selector

    borg2 = SimpleNamespace(borg_version=2)
    borg1 = SimpleNamespace(borg_version=1)
    hex_id = "deadbeefdeadbeef"

    # Borg 2 hex id -> aid: selector
    assert _archive_extract_selector(hex_id, borg2) == f"aid:{hex_id}"
    # already-prefixed selector is left alone
    assert _archive_extract_selector(f"aid:{hex_id}", borg2) == f"aid:{hex_id}"
    # a non-hex name (not an id) is passed through even for Borg 2
    assert _archive_extract_selector("m3s01", borg2) == "m3s01"
    # Borg 1 never uses aid: (unique names)
    assert _archive_extract_selector(hex_id, borg1) == hex_id


@pytest.mark.unit
def test_archives_list_route_sends_deprecation_headers(
    test_client, test_db, admin_headers, monkeypatch
):
    """Spec 9.2: /archives/list stays one release and is marked deprecated."""
    repo = Repository(
        name="dep-repo", path="/tmp/dep-repo", encryption="none", compression="lz4"
    )
    test_db.add(repo)
    test_db.commit()

    with patch(
        "app.api.archives.borg.list_archives",
        new=AsyncMock(return_value={"success": True, "stdout": "{}"}),
    ):
        r = test_client.get(
            f"/api/archives/list?repository={repo.path}", headers=admin_headers
        )

    assert r.status_code == 200
    assert r.headers["deprecation"] == "true"
    assert "/archives" in r.headers["link"]


@pytest.mark.unit
class TestDeleteJobCancel:
    @staticmethod
    def _create_delete_job(test_db, status: str):
        repo = Repository(
            name="Cancel Repo",
            path="/tmp/cancel-repo",
            encryption="none",
            repository_type="local",
        )
        test_db.add(repo)
        test_db.flush()
        job = seed_job_operation(
            test_db,
            "delete_archive",
            repository_id=repo.id,
            repository_path=repo.path,
            archive_name="archive-1",
            status=status,
            started_at=datetime(2026, 4, 27, 3, 0, 6),
        )
        test_db.commit()
        return job

    def test_cancel_running_delete_job_asks_the_runner_to_cancel(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The runner owns the kill and writes the terminal status, so the
        route raises its flag rather than stamping `cancelled` itself."""
        job = self._create_delete_job(test_db, "running")

        with patch(
            "app.services.operations.runner.operation_runner.request_cancel",
            new_callable=AsyncMock,
        ) as request_cancel:
            response = test_client.post(
                f"/api/archives/delete-jobs/{job.id}/cancel", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json() == {
            "message": "backend.success.archives.deletionCancelled"
        }
        request_cancel.assert_awaited_once_with(job.id)

    def test_cancel_refused_for_a_running_delete_job_is_a_conflict(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The deletion is finishing: the runner refuses the cancel and the
        caller is not told the job was cancelled."""
        job = self._create_delete_job(test_db, "running")

        with patch(
            "app.services.operations.runner.operation_runner.request_cancel",
            new=AsyncMock(return_value=False),
        ):
            response = test_client.post(
                f"/api/archives/delete-jobs/{job.id}/cancel", headers=admin_headers
            )

        assert response.status_code == 409
        assert response.json()["detail"] == {
            "key": "backend.errors.operations.alreadyFinished"
        }

    def test_cancel_finished_delete_job_leaves_it_alone(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A finished operation has nothing to cancel: the runner refuses the
        flag and the row keeps its outcome."""
        job = self._create_delete_job(test_db, "completed")

        response = test_client.post(
            f"/api/archives/delete-jobs/{job.id}/cancel", headers=admin_headers
        )

        assert response.status_code == 200
        test_db.expire_all()
        assert (
            resolve_maintenance_job(test_db, job.id, "delete_archive").status
            == "completed"
        )

    def test_cancel_unknown_delete_job_returns_404(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.post(
            "/api/archives/delete-jobs/999999/cancel", headers=admin_headers
        )

        assert response.status_code == 404
        assert response.json()["detail"] == {
            "key": "backend.errors.archives.deleteJobNotFound"
        }
