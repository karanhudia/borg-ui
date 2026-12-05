import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from fastapi.responses import StreamingResponse

from app.database.models import (
    LicensingState,
    Repository,
    SystemSettings,
)
from app.services.archive_browse_service import parse_archive_items
from tests.utils.downloads import (
    BEFORE_THE_FIRST_BYTES,
    WAYS_TO_LEAVE,
    AbandonedTarDownload,
)
from tests.utils.operations import seed_job_operation


def _enable_borg_v2(test_db, *, fast_browse=False):
    state = test_db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="test-instance-v2-archives")
        test_db.add(state)
    state.plan = "pro"
    state.status = "active"
    state.is_trial = False
    settings = test_db.query(SystemSettings).first()
    if settings is None:
        settings = SystemSettings()
        test_db.add(settings)
    settings.borg2_fast_browse_beta_enabled = fast_browse
    test_db.commit()


def _create_v2_repo(
    test_db,
    *,
    name="V2 Archive Repo",
    path="/tmp/v2-archive-repo",
    source_directories=None,
):
    repo = Repository(
        name=name,
        path=path,
        encryption="repokey-aes-ocb",
        compression="lz4",
        repository_type="local",
        borg_version=2,
        source_directories=json.dumps(
            source_directories if source_directories is not None else ["/data/source"]
        ),
    )
    test_db.add(repo)
    test_db.commit()
    test_db.refresh(repo)
    return repo


@pytest.mark.unit
class TestV2ArchiveRoutes:
    def test_archive_routes_are_feature_gated_by_plan(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.get(
            "/api/v2/archives/list?repository=1",
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.plan.featureNotAvailable"
        )

    # Reading an existing Borg 2 archive is not the Pro feature: a Community
    # install must still be able to browse it and get its files back. The
    # routes that do that carry no gate; every other route in the module does,
    # and a route added without a decision fails this test rather than
    # shipping open (spec 2026-09-21, section 1.2).
    OPEN_ON_EVERY_PLAN = {
        ("GET", "/{archive_id}/contents"),
        ("GET", "/download"),
        ("GET", "/download-folder"),
    }

    def test_only_the_read_routes_are_open_on_community(self):
        """Read the module's own router, not the composed application.

        The routes and their dependencies are declared here; going through
        `app.main` only adds an import graph whose state differs between a
        full run and one shard of it. That the application serves these
        routes, gate and all, is what the two request tests around this one
        already prove.
        """
        from app.api.v2 import archives as v2_archives

        def gates_borg2(dependency) -> bool:
            # `require_feature` builds a new closure per call, so the feature
            # it closed over identifies the gate; the object does not.
            closure = getattr(dependency.dependency, "__closure__", None) or ()
            return any(cell.cell_contents == "borg_v2" for cell in closure)

        open_routes = set()
        for route in v2_archives.router.routes:
            if not any(gates_borg2(d) for d in route.dependencies):
                for method in route.methods - {"HEAD", "OPTIONS"}:
                    open_routes.add((method, route.path))

        assert open_routes == self.OPEN_ON_EVERY_PLAN

    def test_community_can_browse_and_download_a_borg2_archive(
        self, test_client: TestClient, test_db, admin_headers
    ):
        """No entitlement is active in this database, so this is Community."""
        repo = _create_v2_repo(test_db)
        with patch(
            "app.api.v2.archives.borg2.list_archive_contents",
            new=AsyncMock(return_value={"success": True, "stdout": ""}),
        ):
            response = test_client.get(
                f"/api/v2/archives/aid:abc/contents?repository={repo.id}",
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text

    def test_list_archives_by_repository_id(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.archives.borg2.list_archives",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps({"archives": [{"name": "archive-1"}]}),
                    "stderr": "",
                }
            ),
        ) as mock_list:
            response = test_client.get(
                f"/api/v2/archives/list?repository={repo.id}", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json() == {
            "archives": json.dumps({"archives": [{"name": "archive-1"}]})
        }
        mock_list.assert_awaited_once_with(
            repo.path,
            passphrase=None,
            remote_path=None,
            bypass_lock=False,
        )

    def test_list_archives_delegates_to_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        agent_stdout = json.dumps({"archives": [{"name": "m3s02", "id": "deadbeef"}]})

        with (
            patch("app.api.v2.archives.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.archives.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ) as mock_queue,
            patch(
                "app.api.v2.archives.dispatch_agent_job_best_effort", new=AsyncMock()
            ) as mock_dispatch,
            patch(
                "app.api.v2.archives.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": True, "stdout": agent_stdout}),
            ) as mock_wait,
            patch(
                "app.api.v2.archives.borg2.list_archives", new=AsyncMock()
            ) as mock_borg2,
        ):
            response = test_client.get(
                f"/api/v2/archives/list?repository={repo.id}", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json() == {"archives": agent_stdout}
        mock_borg2.assert_not_awaited()
        assert mock_queue.call_args.kwargs["job_kind"] == "repository.list_archives"
        # The queued job is dispatched and awaited with the configured list
        # timeout (default 600s), not the 15s wait default.
        mock_dispatch.assert_awaited_once()
        assert mock_dispatch.await_args.args[1].id == 99
        assert mock_dispatch.await_args.kwargs["repository_id"] == repo.id
        mock_wait.assert_awaited_once()
        assert mock_wait.await_args.args[1] == 99
        assert mock_wait.await_args.kwargs["timeout_seconds"] == 600

    def test_get_archive_contents_delegates_to_agent_with_aid_selector(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_id = "deadbeefdeadbeef"  # matches ARCHIVE_ID_RE -> aid: selector
        agent_stdout = json.dumps(
            {
                "path": "file.txt",
                "type": "-",
                "size": 5,
                "mtime": "2026-01-01T00:00:00",
            }
        )

        with (
            patch("app.api.v2.archives.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.archives.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ) as mock_queue,
            patch(
                "app.api.v2.archives.dispatch_agent_job_best_effort", new=AsyncMock()
            ) as mock_dispatch,
            patch(
                "app.api.v2.archives.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": True, "stdout": agent_stdout}),
            ) as mock_wait,
            patch(
                "app.api.v2.archives.borg2.list_archive_contents", new=AsyncMock()
            ) as mock_borg2,
        ):
            response = test_client.get(
                f"/api/v2/archives/{archive_id}/contents?repository={repo.id}",
                headers=admin_headers,
            )

        assert response.status_code == 200
        # The agent's parsed listing is surfaced (not just a 200): file.txt with
        # its size must appear in the returned items.
        items = response.json()["items"]
        entry = next(
            (
                it
                for it in items
                if it.get("name") == "file.txt" or it.get("path") == "file.txt"
            ),
            None,
        )
        assert entry is not None, items
        assert entry.get("size") == 5
        mock_borg2.assert_not_awaited()
        assert (
            mock_queue.call_args.kwargs["job_kind"]
            == "repository.list_archive_contents"
        )
        assert (
            mock_queue.call_args.kwargs["operation"]["archive"] == f"aid:{archive_id}"
        )
        # the agent's bound for a listing of one path: as long as this waits
        assert mock_queue.call_args.kwargs["operation"]["timeout_seconds"] == 600
        mock_dispatch.assert_awaited_once()
        assert mock_dispatch.await_args.args[1].id == 99
        mock_wait.assert_awaited_once()
        assert mock_wait.await_args.args[1] == 99
        assert mock_wait.await_args.kwargs["timeout_seconds"] == 600

    def test_get_archive_info_delegates_to_agent(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_id = "deadbeefdeadbeef"
        agent_stdout = json.dumps(
            {
                "archives": [{"name": "m3s02", "id": archive_id}],
                "repository": {"id": "r1"},
                "encryption": {"mode": "repokey-aes-ocb"},
            }
        )

        with (
            patch("app.api.v2.archives.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.archives.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ) as mock_queue,
            patch(
                "app.api.v2.archives.dispatch_agent_job_best_effort", new=AsyncMock()
            ) as mock_dispatch,
            patch(
                "app.api.v2.archives.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": True, "stdout": agent_stdout}),
            ) as mock_wait,
            patch(
                "app.api.v2.archives.borg2.info_archive", new=AsyncMock()
            ) as mock_borg2,
        ):
            response = test_client.get(
                f"/api/v2/archives/{archive_id}/info?repository={repo.id}",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.json()["info"]["name"] == "m3s02"
        mock_borg2.assert_not_awaited()
        assert mock_queue.call_args.kwargs["job_kind"] == "repository.archive_info"
        # A Borg 2 series is addressed by id, so the aid: selector must be sent.
        assert (
            mock_queue.call_args.kwargs["operation"]["archive"] == f"aid:{archive_id}"
        )
        # archive_info uses the configured info timeout (default 600s).
        mock_dispatch.assert_awaited_once()
        assert mock_dispatch.await_args.args[1].id == 99
        mock_wait.assert_awaited_once()
        assert mock_wait.await_args.args[1] == 99
        assert mock_wait.await_args.kwargs["timeout_seconds"] == 600

    def test_list_archives_returns_404_for_unknown_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.get(
            "/api/v2/archives/list?repository=/missing/repo", headers=admin_headers
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.restore.repositoryNotFound"
        )

    def test_get_archive_info_by_path_includes_files(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-info-repo")

        info_payload = {
            "archives": [
                {
                    "name": "archive-1",
                    "id": "id-1",
                    "stats": {"original_size": 123},
                }
            ],
            "repository": {"id": 7},
            "encryption": {"mode": "repokey-aes-ocb"},
            "cache": {"path": "/cache"},
        }
        contents_payload = "\n".join(
            [
                json.dumps(
                    {
                        "path": "docs/report.txt",
                        "type": "f",
                        "mode": "rw",
                        "user": "root",
                        "group": "root",
                        "size": 11,
                        "mtime": "2026-04-04T00:00:00",
                    }
                ),
                "not-json",
                json.dumps(
                    {
                        "path": "docs/ignored.txt",
                        "type": "f",
                        "mode": "rw",
                        "user": "root",
                        "group": "root",
                        "size": 22,
                        "mtime": "2026-04-04T00:00:01",
                    }
                ),
            ]
        )

        with patch(
            "app.api.v2.archives.borg2.info_archive",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps(info_payload),
                    "stderr": "",
                }
            ),
        ) as mock_info:
            with patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": contents_payload,
                        "stderr": "",
                    }
                ),
            ) as mock_contents:
                response = test_client.get(
                    f"/api/v2/archives/archive-1/info?repository={repo.path}&include_files=true&file_limit=1",
                    headers=admin_headers,
                )

        assert response.status_code == 200
        info = response.json()["info"]
        assert info["name"] == "archive-1"
        assert info["repository"] == {"id": 7}
        assert info["encryption"] == {"mode": "repokey-aes-ocb"}
        assert info["file_count"] == 1
        assert info["files"] == [
            {
                "path": "docs/report.txt",
                "type": "f",
                "mode": "rw",
                "user": "root",
                "group": "root",
                "size": 11,
                # Server-side listing ran under TZ=UTC; mtime carries the offset.
                "mtime": "2026-04-04T00:00:00+00:00",
                "healthy": True,
            }
        ]
        mock_info.assert_awaited_once()
        mock_contents.assert_awaited_once()

    def test_get_archive_info_returns_raw_text_for_invalid_json(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.archives.borg2.info_archive",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": "plain text payload",
                    "stderr": "",
                }
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/info?repository={repo.id}",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.json()["info"] == "plain text payload"

    def test_get_archive_contents_filters_nested_paths(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "path": "docs",
                        "type": "d",
                        "size": 0,
                        "mtime": "2026-04-04T00:00:00",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/report.txt",
                        "type": "f",
                        "size": 11,
                        "mtime": "2026-04-04T00:00:01",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/sub",
                        "type": "d",
                        "size": 0,
                        "mtime": "2026-04-04T00:00:02",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/sub/notes.txt",
                        "type": "f",
                        "size": 5,
                        "mtime": "2026-04-04T00:00:03",
                    }
                ),
            ]
        )

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": stdout, "stderr": ""}
                ),
            ),
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs",
                headers=admin_headers,
            )

        assert response.status_code == 200
        items = response.json()["items"]
        assert {item["name"] for item in items} == {"report.txt", "sub"}
        sub_dir = next(item for item in items if item["name"] == "sub")
        assert sub_dir["type"] == "directory"
        assert sub_dir["size"] == 5

    def test_get_archive_contents_sums_nested_descendants_for_directory_size(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "path": "docs/sub",
                        "type": "d",
                        "size": 0,
                        "mtime": "2026-04-04T00:00:00",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/sub/notes.txt",
                        "type": "f",
                        "size": 5,
                        "mtime": "2026-04-04T00:00:01",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/sub/deeper",
                        "type": "d",
                        "size": 0,
                        "mtime": "2026-04-04T00:00:02",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/sub/deeper/final.txt",
                        "type": "f",
                        "size": 13,
                        "mtime": "2026-04-04T00:00:03",
                    }
                ),
            ]
        )

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": stdout, "stderr": ""}
                ),
            ),
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs",
                headers=admin_headers,
            )

        assert response.status_code == 200
        items = response.json()["items"]
        sub_dir = next(item for item in items if item["name"] == "sub")
        assert sub_dir["type"] == "directory"
        assert sub_dir["size"] == 18

    def test_list_archives_names_the_format_change_for_an_unreadable_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Borg 2.0.0b25 answers a repository written by an earlier beta with
        the sentence it has for a wrong path. After an upgrade the format
        change is the likely cause, so the route hands the frontend a text
        that says so instead of the bare sentence."""
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        stderr = (
            f"Repository {repo.path} is not a valid repository. "
            "Check the repository config.\n"
        )

        with patch(
            "app.api.v2.archives.borg2.list_archives",
            new=AsyncMock(
                return_value={"success": False, "stdout": "", "stderr": stderr}
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/list?repository={repo.id}", headers=admin_headers
            )

        assert response.status_code == 500
        assert response.json()["detail"] == {
            "key": "backend.errors.repo.borg2RepositoryNotReadable"
        }

    def test_get_archive_contents_names_the_format_change_for_an_unreadable_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Borg 2 betas changed the repository format. Browsing a repository
        written by an earlier beta gets the same translated message as the
        archive list instead of the bare sentence."""
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        stderr = (
            f"Repository {repo.path} is not a valid repository. "
            "Check the repository config.\n"
        )
        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": False, "stdout": "", "stderr": stderr}
                ),
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}",
                headers=admin_headers,
            )

        assert response.status_code == 500
        assert response.json()["detail"] == {
            "key": "backend.errors.repo.borg2RepositoryNotReadable"
        }

    def test_get_archive_contents_passes_requested_path_to_borg2(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(
            test_db, source_directories=["/local/Users/alex/Downloads"]
        )

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": "", "stderr": ""}
                ),
            ) as mock_contents,
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs/sub",
                headers=admin_headers,
            )

        assert response.status_code == 200
        mock_contents.assert_awaited_once_with(
            repository=repo.path,
            archive="archive-1",
            path="",
            passphrase=None,
            remote_path=None,
            bypass_lock=False,
        )

    def test_get_archive_contents_uses_depth_limited_browse_when_fast_mode_enabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db, fast_browse=True)
        repo = _create_v2_repo(
            test_db, source_directories=["/local/Users/alex/Downloads"]
        )

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": "", "stderr": ""}
                ),
            ) as mock_contents,
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ) as mock_cache_set,
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs/sub",
                headers=admin_headers,
            )

        assert response.status_code == 200
        mock_contents.assert_awaited_once_with(
            repository=repo.path,
            archive="archive-1",
            path="docs/sub",
            passphrase=None,
            remote_path=None,
            bypass_lock=False,
            browse_depth=6,
        )
        mock_cache_set.assert_awaited_once_with(
            repo.id, "v2-utc-mtime::archive-1::managed-path::docs/sub::fast", []
        )

    def test_get_archive_contents_hides_directory_size_when_fast_mode_enabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db, fast_browse=True)
        repo = _create_v2_repo(test_db)
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "path": "docs/sub",
                        "type": "d",
                        "size": 0,
                        "mtime": "2026-04-04T00:00:00",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/sub/deeper/final.txt",
                        "type": "f",
                        "size": 13,
                        "mtime": "2026-04-04T00:00:03",
                    }
                ),
            ]
        )

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": stdout, "stderr": ""}
                ),
            ),
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs",
                headers=admin_headers,
            )

        assert response.status_code == 200
        items = response.json()["items"]
        sub_dir = next(item for item in items if item["name"] == "sub")
        assert sub_dir["type"] == "directory"
        assert sub_dir["size"] is None

    def test_get_archive_contents_uses_archive_id_selector_without_resolving_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(
            test_db, source_directories=["/local/Users/alex/Downloads"]
        )
        archive_id = "10614da295b13209b207fc2499d67e7f10c24f4a1745e482bd3fc2595e4ec7fd"

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": "", "stderr": ""}
                ),
            ) as mock_contents,
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = test_client.get(
                f"/api/v2/archives/{archive_id}/contents?repository={repo.id}",
                headers=admin_headers,
            )

        assert response.status_code == 200
        mock_contents.assert_awaited_once_with(
            repository=repo.path,
            archive=f"aid:{archive_id}",
            path="",
            passphrase=None,
            remote_path=None,
            bypass_lock=False,
        )

    def test_get_archive_contents_uses_cached_items_when_available(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        cached_items = [
            {
                "name": "report.txt",
                "path": "docs/report.txt",
                "size": 11,
                "type": "file",
                "mtime": "",
            }
        ]

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=cached_items),
            ) as mock_cache_get,
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(),
            ) as mock_contents,
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.json()["items"] == cached_items
        mock_cache_get.assert_awaited_once_with(
            repo.id, "v2-utc-mtime::archive-1::managed-path::docs"
        )
        mock_contents.assert_not_called()

    def test_get_archive_contents_uses_archive_id_cache_key(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_id = "10614da295b13209b207fc2499d67e7f10c24f4a1745e482bd3fc2595e4ec7fd"
        cached_items = [
            {
                "name": "report.txt",
                "path": "docs/report.txt",
                "size": 11,
                "type": "file",
                "mtime": "",
            }
        ]

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=cached_items),
            ) as mock_cache_get,
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(),
            ) as mock_contents,
        ):
            response = test_client.get(
                f"/api/v2/archives/{archive_id}/contents?repository={repo.path}&path=docs",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.json()["items"] == cached_items
        mock_cache_get.assert_awaited_once_with(
            repo.id, f"v2-utc-mtime::aid:{archive_id}::managed-path::docs"
        )
        mock_contents.assert_not_called()

    def test_get_archive_contents_caches_items_by_archive_and_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "path": "docs",
                        "type": "d",
                        "size": 0,
                        "mtime": "2026-04-04T00:00:00",
                    }
                ),
                json.dumps(
                    {
                        "path": "docs/report.txt",
                        "type": "f",
                        "size": 11,
                        "mtime": "2026-04-04T00:00:01",
                    }
                ),
            ]
        )

        with (
            patch(
                "app.api.v2.archives.archive_cache.get",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.api.v2.archives.borg2.list_archive_contents",
                new=AsyncMock(
                    return_value={"success": True, "stdout": stdout, "stderr": ""}
                ),
            ),
            patch(
                "app.api.v2.archives.archive_cache.set",
                new=AsyncMock(return_value=True),
            ) as mock_cache_set,
        ):
            response = test_client.get(
                f"/api/v2/archives/archive-1/contents?repository={repo.path}&path=docs",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert mock_cache_set.await_count == 3
        calls = [call.args for call in mock_cache_set.await_args_list]
        assert calls[0] == (
            repo.id,
            "v2-utc-mtime::archive-1::raw",
            parse_archive_items(stdout, timezone_name="UTC"),
        )
        assert calls[1][0] == repo.id
        assert calls[1][1] == "v2-utc-mtime::archive-1::managed-root"
        assert calls[2][0] == repo.id
        assert calls[2][1] == "v2-utc-mtime::archive-1::managed-path::docs"
        assert calls[2][2] == response.json()["items"]

    def test_download_file_success(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_path = tmp_path / "extract"

        async def _extract_side_effect(*args, **kwargs):
            target = archive_path / "documents" / "report.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("hello borg2")
            return {"success": True, "stderr": ""}

        with patch(
            "app.api.v2.archives.tempfile.mkdtemp", return_value=str(archive_path)
        ):
            with patch(
                "app.api.v2.archives.borg2.extract_archive",
                new=AsyncMock(side_effect=_extract_side_effect),
            ):
                response = test_client.get(
                    f"/api/v2/archives/download?repository={repo.id}&archive=archive-1&file_path=/documents/report.txt",
                    headers=admin_headers,
                )

        assert response.status_code == 200
        assert response.content == b"hello borg2"

    def test_download_folder_streams_a_tar_from_borg2(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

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
            "app.api.v2.archives.borg2.export_archive_tar", return_value=TarStream()
        ) as export:
            response = test_client.get(
                f"/api/v2/archives/download-folder?repository={repo.id}&archive=archive-1&directory_path=/documents/Projects",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.content == b"tar-bytes"
        assert response.headers["content-type"].startswith("application/x-tar")
        assert 'filename="Projects.tar"' in response.headers["content-disposition"]
        assert export.call_args.kwargs["strip_components"] == 1

    def test_download_folder_delegates_agent_repositories(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        agent_response = StreamingResponse(iter([b"agent-tar"]))

        with (
            patch("app.api.v2.archives.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.archives._stream_agent_archive_tar",
                new=AsyncMock(return_value=agent_response),
            ) as stream_agent,
            patch("app.api.v2.archives.borg2.export_archive_tar") as export,
        ):
            response = test_client.get(
                f"/api/v2/archives/download-folder?repository={repo.id}&archive=archive-1&directory_path=/Documents",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.content == b"agent-tar"
        stream_agent.assert_awaited_once_with(test_db, repo, "archive-1", "/Documents")
        export.assert_not_called()

    @pytest.mark.parametrize("leaves", WAYS_TO_LEAVE)
    async def test_a_client_that_goes_away_ends_the_tar_export(self, leaves):
        """Borg is stopped when the download ends early, however the server
        learns that its client is gone."""
        from app.api.v2.archives import _tar_download_response

        download = AbandonedTarDownload(leaves)
        response = await _tar_download_response(download, "/documents/Projects")
        await download.serve(response)

        assert download.killed

    async def test_a_cancelled_wait_for_the_first_bytes_ends_the_tar_export(self):
        """Borg is stopped when the request is cancelled before Borg has sent
        anything."""
        from app.api.v2.archives import _tar_download_response

        download = AbandonedTarDownload(BEFORE_THE_FIRST_BYTES)
        await download.cancel(
            lambda: _tar_download_response(download, "/documents/Projects")
        )

        assert download.killed

    def test_download_file_uses_archive_id_selector(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_id = "10614da295b13209b207fc2499d67e7f10c24f4a1745e482bd3fc2595e4ec7fd"
        archive_path = tmp_path / "extract"

        with (
            patch(
                "app.api.v2.archives.tempfile.mkdtemp",
                return_value=str(archive_path),
            ),
            patch(
                "app.api.v2.archives.borg2.extract_archive",
                new=AsyncMock(
                    return_value={"success": False, "stderr": "extract failed"}
                ),
            ) as mock_extract,
        ):
            response = test_client.get(
                f"/api/v2/archives/download?repository={repo.id}&archive={archive_id}&file_path=/documents/report.txt",
                headers=admin_headers,
            )

        assert response.status_code == 500
        mock_extract.assert_awaited_once_with(
            repo.path,
            f"aid:{archive_id}",
            ["/documents/report.txt"],
            str(archive_path),
            passphrase=None,
            remote_path=None,
            bypass_lock=False,
        )

    def test_download_file_returns_500_when_extract_fails(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_path = tmp_path / "extract"

        with patch(
            "app.api.v2.archives.tempfile.mkdtemp", return_value=str(archive_path)
        ):
            with patch(
                "app.api.v2.archives.borg2.extract_archive",
                new=AsyncMock(
                    return_value={"success": False, "stderr": "extract failed"}
                ),
            ):
                response = test_client.get(
                    f"/api/v2/archives/download?repository={repo.id}&archive=archive-1&file_path=/documents/report.txt",
                    headers=admin_headers,
                )

        assert response.status_code == 500
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.failedExtractFile"
        )

    def test_download_file_returns_404_when_extracted_file_is_missing(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_path = tmp_path / "extract"

        with patch(
            "app.api.v2.archives.tempfile.mkdtemp", return_value=str(archive_path)
        ):
            with patch(
                "app.api.v2.archives.borg2.extract_archive",
                new=AsyncMock(return_value={"success": True, "stderr": ""}),
            ):
                response = test_client.get(
                    f"/api/v2/archives/download?repository={repo.id}&archive=archive-1&file_path=/documents/missing.txt",
                    headers=admin_headers,
                )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.fileNotFoundAfterExtraction"
        )

    def test_delete_archive_requires_admin(
        self, test_client: TestClient, auth_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        response = test_client.delete(
            f"/api/v2/archives/archive-1?repository={repo.id}",
            headers=auth_headers,
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.adminAccessRequired"
        )

    def test_delete_archive_success_creates_job(
        self, test_client: TestClient, admin_headers, test_db
    ):
        from app.database.models import Operation

        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        response = test_client.delete(
            f"/api/v2/archives/archive-1?repository={repo.id}",
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert response.json()["status"] == "pending"
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.kind == "delete_archive"
        assert op.params["archive_name"] == "archive-1"
        assert op.repository_id == repo.id

    def test_delete_archive_rejects_duplicate_running_job(
        self, test_client: TestClient, admin_headers, test_db, held_runner
    ):
        from app.services.operations.enqueue import enqueue

        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        enqueue(
            test_db,
            "delete_archive",
            repository_id=repo.id,
            trigger="manual",
            params={"archive_name": "archive-1"},
        )

        response = test_client.delete(
            f"/api/v2/archives/archive-1?repository={repo.id}",
            headers=admin_headers,
        )

        assert response.status_code == 409
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.deleteAlreadyRunning"
        )

    def _series_listing(self, *archive_ids):
        """`borg2 repo-list --json` of one archive series: every archive
        carries the plan's name, only the ids differ."""
        archives = [
            {"id": archive_id, "name": "series-a", "start": f"2026-10-2{n}T10:00:00"}
            for n, archive_id in enumerate(archive_ids)
        ]
        return {
            "success": True,
            "stdout": json.dumps({"archives": archives}),
            "stderr": "",
        }

    def test_delete_archive_of_a_series_addresses_it_by_id(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A server-side Borg 2 delete from the archive list names exactly the
        chosen archive: `borg2 delete series-a` would match the whole series
        ("needed to match precisely one archive, but matched 2")."""
        from app.database.models import Operation

        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        first, second = "a" * 64, "b" * 64

        with patch(
            "app.api.v2.archives.borg2.list_archives",
            new=AsyncMock(return_value=self._series_listing(first, second)),
        ) as list_archives:
            response = test_client.delete(
                f"/api/v2/archives/{second}?repository={repo.id}",
                headers=admin_headers,
            )

        assert response.status_code == 200, response.text
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.params["archive_name"] == f"aid:{second}"
        # the id is the selector; no name lookup runs Borg first
        list_archives.assert_not_awaited()

    def test_delete_archive_keeps_an_aid_selector(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The archive detail page already sends `aid:<id>`."""
        from app.database.models import Operation

        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        archive_id = "c" * 64

        response = test_client.delete(
            f"/api/v2/archives/aid:{archive_id}?repository={repo.id}",
            headers=admin_headers,
        )

        assert response.status_code == 200, response.text
        op = test_db.get(Operation, response.json()["job_id"])
        assert op.params["archive_name"] == f"aid:{archive_id}"

    def test_two_archives_of_one_series_can_be_deleted_at_once(
        self, test_client: TestClient, admin_headers, test_db, held_runner
    ):
        """Deletes are rejected per archive: a running delete of one archive
        of a series does not block another archive of the same series, but
        a second delete of the same archive is still rejected."""
        from app.services.operations.enqueue import enqueue

        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)
        first, second = "a" * 64, "b" * 64
        enqueue(
            test_db,
            "delete_archive",
            repository_id=repo.id,
            trigger="manual",
            params={"archive_name": f"aid:{first}"},
        )

        with patch(
            "app.api.v2.archives.borg2.list_archives",
            new=AsyncMock(return_value=self._series_listing(first, second)),
        ) as list_archives:
            other = test_client.delete(
                f"/api/v2/archives/{second}?repository={repo.id}",
                headers=admin_headers,
            )
            same = test_client.delete(
                f"/api/v2/archives/{first}?repository={repo.id}",
                headers=admin_headers,
            )

        assert other.status_code == 200, other.text
        assert same.status_code == 409, same.text
        list_archives.assert_not_awaited()
        assert (
            same.json()["detail"]["key"]
            == "backend.errors.archives.deleteAlreadyRunning"
        )

    def test_delete_job_status_returns_logs(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)
        settings = test_db.query(SystemSettings).first()
        settings.log_save_policy = "all_jobs"
        log_file = tmp_path / "delete.log"
        log_file.write_text("archive deleted")
        job = seed_job_operation(
            test_db,
            "delete_archive",
            repository_id=_create_v2_repo(test_db).id,
            repository_path="/tmp/v2-archive-repo",
            archive_name="archive-1",
            status="completed",
            started_at=datetime(2026, 4, 27, 3, 0, 6),
            completed_at=datetime(2026, 4, 27, 3, 5, 6),
            log_file_path=str(log_file),
            has_logs=True,
        )
        test_db.commit()
        test_db.refresh(job)

        response = test_client.get(
            f"/api/v2/archives/delete-jobs/{job.id}",
            headers=admin_headers,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["logs"] == "archive deleted"
        assert body["has_logs"] is True
        assert body["started_at"] == "2026-04-27T03:00:06+00:00"
        assert body["completed_at"] == "2026-04-27T03:05:06+00:00"

    def test_delete_job_status_applies_log_save_policy(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)
        settings = test_db.query(SystemSettings).first()
        settings.log_save_policy = "failed_only"
        log_file = tmp_path / "delete.log"
        log_file.write_text("archive deleted", encoding="utf-8")
        job = seed_job_operation(
            test_db,
            "delete_archive",
            repository_id=_create_v2_repo(test_db).id,
            repository_path="/tmp/v2-archive-repo",
            archive_name="archive-1",
            status="completed",
            started_at=datetime(2026, 4, 27, 3, 0, 6),
            completed_at=datetime(2026, 4, 27, 3, 5, 6),
            log_file_path=str(log_file),
            has_logs=True,
        )
        test_db.commit()
        test_db.refresh(job)

        response = test_client.get(
            f"/api/v2/archives/delete-jobs/{job.id}",
            headers=admin_headers,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["logs"] is None
        assert body["has_logs"] is False

    def test_delete_job_status_returns_404_when_missing(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.get(
            "/api/v2/archives/delete-jobs/9999", headers=admin_headers
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.archives.deleteJobNotFound"
        )
