import asyncio
import base64
import json
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api.v2 import repositories as repositories_v2_api
from app.core.borg2 import BORG2_ENCRYPTION_MODES
from app.config import settings
from app.database.models import (
    BackupPlan,
    BackupPlanRun,
    LicensingState,
    Repository,
    SystemSettings,
    User,
)
from app.database.models import SSHConnection, SSHKey
from tests.utils.operations import seed_job_operation
from tests.utils.ssh import ssh_connection


def _enable_borg_v2(test_db, **settings):
    system_settings = test_db.query(SystemSettings).first()
    if system_settings is None:
        system_settings = SystemSettings(**settings)
        test_db.add(system_settings)
    else:
        for key, value in settings.items():
            setattr(system_settings, key, value)

    state = test_db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="test-instance-v2-repositories")
        test_db.add(state)
    state.plan = "pro"
    state.status = "active"
    state.is_trial = False
    test_db.commit()


def _create_v2_repo(
    test_db,
    *,
    name="V2 Repo",
    path="/tmp/v2-repo",
    repository_type="local",
    source_directories=None,
    bypass_lock=False,
):
    repo = Repository(
        name=name,
        path=path,
        encryption="repokey-aes-ocb",
        compression="lz4",
        repository_type=repository_type,
        borg_version=2,
        source_directories=json.dumps(source_directories)
        if source_directories is not None
        else None,
        bypass_lock=bypass_lock,
    )
    test_db.add(repo)
    test_db.commit()
    test_db.refresh(repo)
    return repo


@pytest.mark.unit
class TestV2RepositoryRoutes:
    def test_encryption_modes_are_feature_gated(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.get(
            "/api/v2/repositories/encryption-modes", headers=admin_headers
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.plan.featureNotAvailable"
        )

    def test_encryption_modes_success(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.get(
            "/api/v2/repositories/encryption-modes", headers=admin_headers
        )

        assert response.status_code == 200
        assert response.json()["encryption_modes"] == BORG2_ENCRYPTION_MODES

    def test_create_repository_success(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        source_a = SSHConnection(
            host="server-a.example", username="backup-a", port=22, status="connected"
        )
        source_b = SSHConnection(
            host="server-b.example",
            username="backup-b",
            port=2222,
            status="connected",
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
                "paths": ["/data/source-a"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_a.id,
                "agent_machine_id": None,
                "paths": ["/remote/source-b"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_b.id,
                "agent_machine_id": None,
                "paths": ["/remote/source-c"],
            },
        ]
        payload = {
            "name": "Borg 2 Repo",
            "path": "/tmp/v2-create-repo",
            "encryption": "repokey-aes-ocb",
            "compression": "lz4",
            "source_directories": [
                "/data/source-a",
                "/remote/source-b",
                "/remote/source-c",
            ],
            "source_connection_id": None,
            "source_locations": source_locations,
        }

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
        ) as mock_rcreate:
            response = test_client.post(
                "/api/v2/repositories/", json=payload, headers=admin_headers
            )

        assert response.status_code == 201
        body = response.json()
        assert body["name"] == payload["name"]
        assert body["path"] == payload["path"]
        assert body["borg_version"] == 2
        assert body["already_existed"] is False
        assert body["message"] == "backend.success.repo.created"

        repo = (
            test_db.query(Repository).filter(Repository.name == payload["name"]).first()
        )
        assert repo is not None
        assert repo.borg_version == 2
        assert json.loads(repo.source_directories) == payload["source_directories"]
        assert repo.source_ssh_connection_id is None
        assert json.loads(repo.source_locations) == source_locations
        mock_rcreate.assert_awaited_once()

    @pytest.mark.parametrize(
        ("route", "created_status"),
        [("/api/v2/repositories/", 201), ("/api/repositories/", 200)],
    )
    @pytest.mark.parametrize("encryption", BORG2_ENCRYPTION_MODES)
    def test_created_repository_offers_the_keyfile_download_for_keyfile_modes(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        route,
        created_status,
        encryption,
    ):
        """A keyfile repository the server creates keeps its key on the
        server, so the keyfile route exports it; a repokey or authenticated
        one has no keyfile to download. `/api/repositories/` with
        `borg_version: 2` delegates to the Borg 2 create."""
        _enable_borg_v2(test_db)
        payload = {
            "name": f"Borg 2 {encryption}",
            "path": f"/tmp/v2-create-{encryption}",
            "encryption": encryption,
            "passphrase": "secret",
            "compression": "lz4",
            "borg_version": 2,
        }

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
            response = test_client.post(route, json=payload, headers=admin_headers)
        assert response.status_code == created_status

        repo = test_db.query(Repository).filter_by(name=payload["name"]).one()
        is_keyfile = encryption.startswith("keyfile-")
        assert repo.has_keyfile is is_keyfile

        async def fake_run(cmd, *args, **kwargs):
            # `borg2 -r <repo> key export <output>`
            assert cmd[1:5] == ["-r", repo.path, "key", "export"]
            with open(cmd[5], "wb") as handle:
                handle.write(b"BORG_KEY exported")
            return {"success": True, "return_code": 0, "stdout": "", "stderr": ""}

        with patch(
            "app.services.v2.repository_service.borg2._run",
            new=AsyncMock(side_effect=fake_run),
        ) as mock_run:
            download = test_client.get(
                f"/api/repositories/{repo.id}/keyfile", headers=admin_headers
            )

        if is_keyfile:
            assert download.status_code == 200
            assert download.content == b"BORG_KEY exported"
            mock_run.assert_awaited_once()
        else:
            assert download.status_code == 404
            assert (
                download.json()["detail"]["key"]
                == "backend.errors.repo.repoHasNoKeyfile"
            )
            mock_run.assert_not_awaited()

    def test_keyfile_download_of_an_ssh_repository_uses_its_connection_key(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """`borg2 key export` opens the repository, so on an ssh:// repository
        it runs with the SSH key of the repository's connection; the default
        key of the server's user may not be authorised there."""
        _enable_borg_v2(test_db)
        cipher = Fernet(base64.urlsafe_b64encode(settings.secret_key.encode()[:32]))
        ssh_key = SSHKey(
            name="repo-key",
            public_key="ssh-ed25519 AAAA",
            private_key=cipher.encrypt(b"connection-private-key").decode(),
            key_type="ed25519",
        )
        test_db.add(ssh_key)
        test_db.commit()
        connection = SSHConnection(
            ssh_key_id=ssh_key.id, host="example.com", username="borg", port=2222
        )
        test_db.add(connection)
        test_db.commit()
        repo = Repository(
            name="SSH Keyfile Repo",
            path="ssh://borg@example.com:2222/backups/repo",
            encryption="keyfile-aes-ocb",
            compression="lz4",
            repository_type="ssh",
            connection_id=connection.id,
            borg_version=2,
            has_keyfile=True,
            passphrase="secret",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)

        seen = {}

        async def fake_run(cmd, *args, env=None, **kwargs):
            rsh = env["BORG_RSH"].split()
            key_file = rsh[rsh.index("-i") + 1]
            with open(key_file, "rb") as handle:
                seen["key"] = handle.read()
            seen["key_file"] = key_file
            seen["passphrase"] = env.get("BORG_PASSPHRASE")
            with open(cmd[5], "wb") as handle:
                handle.write(b"BORG_KEY exported")
            return {"success": True, "return_code": 0, "stdout": "", "stderr": ""}

        with patch(
            "app.services.v2.repository_service.borg2._run",
            new=AsyncMock(side_effect=fake_run),
        ):
            response = test_client.get(
                f"/api/repositories/{repo.id}/keyfile", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.content == b"BORG_KEY exported"
        assert seen["key"].strip() == b"connection-private-key"
        assert seen["passphrase"] == "secret"
        assert not os.path.exists(seen["key_file"])

    def test_create_repository_rejects_invalid_encryption(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.post(
            "/api/v2/repositories/",
            json={
                "name": "Bad Repo",
                "path": "/tmp/v2-bad-repo",
                "encryption": "totally-invalid",
            },
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"] == "backend.errors.repo.invalidEncryption"
        )

    def test_create_repository_rejects_the_removed_unencrypted_mode(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Borg 2.0.0b25 has no unencrypted mode; the request is refused
        before any repo-create runs."""
        _enable_borg_v2(test_db)

        with patch(
            "app.services.v2.repository_service.borg2._run", new=AsyncMock()
        ) as mock_run:
            response = test_client.post(
                "/api/v2/repositories/",
                json={
                    "name": "Unencrypted Borg 2 Repo",
                    "path": "/tmp/v2-none-repo",
                    "encryption": "none",
                },
                headers=admin_headers,
            )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail["key"] == "backend.errors.repo.invalidEncryption"
        assert "none" not in detail["params"]["valid"]
        mock_run.assert_not_awaited()

    def test_create_repository_requires_admin(
        self, test_client: TestClient, auth_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.post(
            "/api/v2/repositories/",
            json={
                "name": "Viewer Repo",
                "path": "/tmp/v2-viewer-repo",
                "encryption": "authenticated",
            },
            headers=auth_headers,
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.adminAccessRequired"
        )

    def test_create_repository_rejects_missing_ssh_connection(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.post(
            "/api/v2/repositories/",
            json={
                "name": "SSH Repo",
                "path": "ssh://example.com/backups/repo",
                "connection_id": 999,
            },
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.repo.sshConnectionNotFound"
        )

    def test_create_repository_with_ssh_connection_uses_ssh_key_rsh(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        cipher = Fernet(base64.urlsafe_b64encode(settings.secret_key.encode()[:32]))
        ssh_key = SSHKey(
            name="repo-key",
            public_key="ssh-rsa AAAA",
            private_key=cipher.encrypt(b"private-key").decode(),
            key_type="rsa",
        )
        test_db.add(ssh_key)
        test_db.commit()
        test_db.refresh(ssh_key)

        connection = SSHConnection(
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

        process = AsyncMock()
        process.returncode = 0
        process.communicate.return_value = (b"", b"")

        session_factory = sessionmaker(
            bind=test_db.get_bind(), autocommit=False, autoflush=False
        )
        with patch("app.services.v2.repository_service.SessionLocal", session_factory):
            with patch(
                "app.services.v2.repository_service.borg2._run",
                return_value={"success": True, "stdout": "", "stderr": ""},
            ) as mock_run:
                response = test_client.post(
                    "/api/v2/repositories/",
                    json={
                        "name": "SSH Borg 2 Repo",
                        "path": "ssh://example.com/backups/repo",
                        "encryption": "authenticated",
                        "connection_id": connection.id,
                    },
                    headers=admin_headers,
                )

        assert response.status_code == 201
        env = mock_run.call_args.kwargs["env"]
        assert env["BORG_RSH"].startswith("ssh ")
        assert "-i" in env["BORG_RSH"]

    def test_create_repository_with_ssh_connection_reconstructs_storage_box_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        connection = SSHConnection(
            host="u123456.your-storagebox.de",
            username="u123456",
            port=23,
            status="connected",
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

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
        ) as mock_rcreate:
            response = test_client.post(
                "/api/v2/repositories/",
                json={
                    "name": "Storage Box Borg 2 Repo",
                    "path": "/./borg-repository",
                    "encryption": "authenticated",
                    "connection_id": connection.id,
                },
                headers=admin_headers,
            )

        expected_path = "ssh://u123456@u123456.your-storagebox.de:23/./borg-repository"
        assert response.status_code == 201
        assert response.json()["path"] == expected_path
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Storage Box Borg 2 Repo")
            .first()
        )
        assert repo is not None
        assert repo.path == expected_path
        assert repo.repository_type == "ssh"
        mock_rcreate.assert_awaited_once()
        assert mock_rcreate.await_args.kwargs["path"] == expected_path

    def test_create_repository_reports_init_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        with patch(
            "app.api.v2.repositories._rcreate",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "already_existed": False,
                    "stdout": "",
                    "stderr": "boom",
                }
            ),
        ):
            response = test_client.post(
                "/api/v2/repositories/",
                json={
                    "name": "Init Fail Repo",
                    "path": "/tmp/v2-init-fail",
                    "encryption": "authenticated",
                },
                headers=admin_headers,
            )

        assert response.status_code == 500
        assert response.json()["detail"]["key"] == "backend.errors.repo.initFailed"

    def test_create_repository_unwritable_parent_is_422(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # The host's permissions, not a Borg UI fault (dashboard 0470d9c20a8eb136).
        _enable_borg_v2(test_db)

        with patch(
            "app.api.v2.repositories._rcreate",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "already_existed": False,
                    "stdout": "",
                    "stderr": "Local Exception\n\nPermissionError: [Errno 13] "
                    "Permission denied: '/local/borg-backups'",
                }
            ),
        ):
            response = test_client.post(
                "/api/v2/repositories/",
                json={
                    "name": "Unwritable Repo",
                    "path": "/tmp/v2-init-denied",
                    "encryption": "authenticated",
                },
                headers=admin_headers,
            )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == "backend.errors.repo.initFailed"

    def test_create_repository_reports_friendly_borg2_remote_protocol_mismatch(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        with patch(
            "app.api.v2.repositories._rcreate",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "already_existed": False,
                    "stdout": "",
                    "stderr": (
                        "borg.remote.InvalidRPCMethod: RPC method close is not valid\n"
                        "RPC method close is not valid\n"
                    ),
                }
            ),
        ):
            response = test_client.post(
                "/api/v2/repositories/",
                json={
                    "name": "Protocol Mismatch Repo",
                    "path": "/tmp/v2-protocol-mismatch",
                    "encryption": "authenticated",
                },
                headers=admin_headers,
            )

        assert response.status_code == 500
        detail = response.json()["detail"]
        assert detail["key"] == "backend.errors.repo.remoteBorg2Incompatible"
        assert "params" not in detail

    def test_create_repository_rejects_duplicate_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        _create_v2_repo(test_db, name="Existing Repo", path="/tmp/existing-repo")

        response = test_client.post(
            "/api/v2/repositories/",
            json={
                "name": "Existing Repo",
                "path": "/tmp/new-repo",
                "encryption": "authenticated",
            },
            headers=admin_headers,
        )

        assert response.status_code == 409
        assert response.json()["detail"]["key"] == "backend.errors.repo.nameExists"

    def test_import_repository_rejects_verification_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        with patch(
            "app.api.v2.repositories._rinfo",
            new=AsyncMock(return_value={"success": False, "stderr": "repo missing"}),
        ):
            response = test_client.post(
                "/api/v2/repositories/import",
                json={
                    "name": "Import Repo",
                    "path": "/tmp/v2-import-repo",
                    "encryption": "authenticated",
                },
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"] == "backend.errors.repo.verificationFailed"
        )

    def test_import_repository_success(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        connection = ssh_connection(test_db)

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
                "/api/v2/repositories/import",
                json={
                    "name": "Imported Repo",
                    "path": "/tmp/v2-import-success",
                    "encryption": "authenticated",
                    "source_directories": ["/data/source"],
                    "source_connection_id": connection.id,
                    "custom_flags": "--stats",
                    "pre_backup_script": "echo pre",
                    "post_backup_script": "echo post",
                },
                headers=admin_headers,
            )

        assert response.status_code == 201
        body = response.json()
        assert body["name"] == "Imported Repo"
        assert body["borg_version"] == 2
        repo = (
            test_db.query(Repository).filter(Repository.name == "Imported Repo").first()
        )
        assert repo is not None
        assert repo.source_ssh_connection_id == connection.id
        assert repo.custom_flags == "--stats"
        assert repo.pre_backup_script == "echo pre"
        assert repo.post_backup_script == "echo post"

    def test_import_repository_with_ssh_connection_reconstructs_storage_box_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        connection = SSHConnection(
            host="u123456.your-storagebox.de",
            username="u123456",
            port=23,
            status="connected",
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

        with patch(
            "app.api.v2.repositories._rinfo",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps({"repository": {"id": 1}}),
                    "stderr": "",
                }
            ),
        ) as mock_rinfo:
            response = test_client.post(
                "/api/v2/repositories/import",
                json={
                    "name": "Imported Storage Box Borg 2 Repo",
                    "path": "/./borg-repository",
                    "encryption": "authenticated",
                    "connection_id": connection.id,
                },
                headers=admin_headers,
            )

        expected_path = "ssh://u123456@u123456.your-storagebox.de:23/./borg-repository"
        assert response.status_code == 201
        assert response.json()["path"] == expected_path
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Imported Storage Box Borg 2 Repo")
            .first()
        )
        assert repo is not None
        assert repo.path == expected_path
        assert repo.repository_type == "ssh"
        mock_rinfo.assert_awaited_once()
        assert mock_rinfo.await_args.kwargs["path"] == expected_path

    def test_import_repository_writes_keyfile_content_for_verification(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        _enable_borg_v2(test_db)

        fake_home = tmp_path / "home"
        fake_home.mkdir()

        with (
            patch(
                "app.api.v2.repositories.os.path.expanduser",
                return_value=str(fake_home),
            ),
            patch(
                "app.api.v2.repositories._rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps({"repository": {"id": 1}}),
                        "stderr": "",
                    }
                ),
            ),
        ):
            response = test_client.post(
                "/api/v2/repositories/import",
                json={
                    "name": "Imported Keyfile Repo",
                    "path": "/tmp/v2-import-keyfile",
                    "encryption": "keyfile-aes-ocb",
                    "keyfile_content": "BORG_KEY sample-key",
                    "source_directories": ["/data/source"],
                },
                headers=admin_headers,
            )

        assert response.status_code == 201
        repo = (
            test_db.query(Repository)
            .filter(Repository.name == "Imported Keyfile Repo")
            .first()
        )
        assert repo is not None
        assert repo.has_keyfile is True
        keyfile_name = "tmp_v2_import_keyfile"
        assert (fake_home / ".config" / "borg" / "keys" / keyfile_name).exists()

    def test_import_repository_rejects_duplicate_path(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        _create_v2_repo(test_db, name="Existing Import", path="/tmp/existing-import")

        response = test_client.post(
            "/api/v2/repositories/import",
            json={
                "name": "Another Import",
                "path": "/tmp/existing-import",
                "encryption": "authenticated",
            },
            headers=admin_headers,
        )

        assert response.status_code == 409
        assert response.json()["detail"]["key"] == "backend.errors.repo.pathExists"

    @pytest.mark.asyncio
    async def test_v2_metadata_routes_serialize_borg_commands_per_repository(
        self, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(
            test_db, name="Serialized Repo", path="/tmp/v2-serialized"
        )
        state = {"active": 0, "max_active": 0}

        async def fake_info_repo(*args, **kwargs):
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await asyncio.sleep(0.05)
            state["active"] -= 1
            return {
                "success": True,
                "stdout": json.dumps({"repository": {}, "encryption": {}}),
                "stderr": "",
                "return_code": 0,
            }

        async def fake_list_archives(*args, **kwargs):
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await asyncio.sleep(0.05)
            state["active"] -= 1
            return {
                "success": True,
                "stdout": json.dumps({"archives": []}),
                "stderr": "",
                "return_code": 0,
            }

        with (
            patch.object(
                repositories_v2_api.borg2,
                "info_repo",
                side_effect=fake_info_repo,
            ),
            patch.object(
                repositories_v2_api.borg2,
                "rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps({"repository": {}, "encryption": {}}),
                        "stderr": "",
                        "return_code": 0,
                    }
                ),
            ),
            patch.object(
                repositories_v2_api.borg2,
                "list_archives",
                side_effect=fake_list_archives,
            ),
        ):
            # A session each, as two requests have: the handlers read in
            # threads.
            sessions = sessionmaker(bind=test_db.get_bind())
            with sessions() as first, sessions() as second:
                archives_result, info_result = await asyncio.gather(
                    repositories_v2_api.list_archives(
                        repo.id, current_user=User(role="admin"), db=first
                    ),
                    repositories_v2_api.get_repository_info(
                        repo.id, current_user=User(role="admin"), db=second
                    ),
                )

        assert state["max_active"] == 1
        assert archives_result["archives"] == []
        assert info_result["borg_version"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "handler",
        [
            repositories_v2_api.get_repository_info,
            repositories_v2_api.list_archives,
            repositories_v2_api.get_repository_stats,
        ],
    )
    async def test_v2_metadata_route_reports_deletion_before_its_turn(
        self, test_db, handler
    ):
        repo = _create_v2_repo(test_db)
        repo_id = repo.id
        sessions = sessionmaker(bind=test_db.get_bind())

        async def delete_before_operation(_repo_id, operation):
            with sessions() as other:
                other.delete(other.get(Repository, repo_id))
                other.commit()
            return await operation()

        with (
            sessions() as request_db,
            patch.object(
                repositories_v2_api,
                "run_serialized_repository_command",
                side_effect=delete_before_operation,
            ),
        ):
            with pytest.raises(HTTPException) as exc:
                await handler(repo_id, current_user=User(role="admin"), db=request_db)

        assert exc.value.status_code == 404
        assert exc.value.detail == {"key": "backend.errors.repo.notFound"}

    @pytest.mark.asyncio
    async def test_list_archives_delegates_to_agent(self, test_db):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, name="Agent Repo", path="/tmp/v2-agent-repo")
        agent_stdout = json.dumps({"archives": [{"name": "m3s02", "id": "deadbeef"}]})

        with (
            patch("app.api.v2.repositories.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.repositories.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ) as mock_queue,
            patch(
                "app.api.v2.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ) as mock_dispatch,
            patch(
                "app.api.v2.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": True, "stdout": agent_stdout}),
            ) as mock_wait,
            patch.object(
                repositories_v2_api.borg2, "list_archives", new=AsyncMock()
            ) as mock_borg2,
        ):
            result = await repositories_v2_api.list_archives(
                repo.id, current_user=User(role="admin"), db=test_db
            )

        assert result["borg_version"] == 2
        assert len(result["archives"]) == 1
        # The node's archive payload is preserved (enrichment may add fields).
        assert result["archives"][0]["name"] == "m3s02"
        assert result["archives"][0]["id"] == "deadbeef"
        mock_borg2.assert_not_awaited()
        assert mock_queue.call_args.kwargs["job_kind"] == "repository.list_archives"
        # The queued job is dispatched to the node (scoped to this repo) and
        # awaited with the configured list timeout (default 600s).
        mock_dispatch.assert_awaited_once()
        assert mock_dispatch.await_args.args[1].id == 99
        assert mock_dispatch.await_args.kwargs["repository_id"] == repo.id
        mock_wait.assert_awaited_once()
        assert mock_wait.await_args.args[1] == 99
        assert mock_wait.await_args.kwargs["timeout_seconds"] == 600

    @pytest.mark.asyncio
    async def test_get_repository_stats_delegates_to_agent(self, test_db):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, name="Agent Stats", path="/tmp/v2-agent-stats")
        stats_stdout = json.dumps({"repository": {"id": "r1"}, "cache": {}})

        with (
            patch("app.api.v2.repositories.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.repositories.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ) as mock_queue,
            patch(
                "app.api.v2.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ) as mock_dispatch,
            patch(
                "app.api.v2.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": True, "stdout": stats_stdout}),
            ) as mock_wait,
            patch.object(
                repositories_v2_api.borg2, "rinfo", new=AsyncMock()
            ) as mock_borg2,
        ):
            result = await repositories_v2_api.get_repository_stats(
                repo.id, current_user=User(role="admin"), db=test_db
            )

        assert result["borg_version"] == 2
        assert result["stats"] == {"repository": {"id": "r1"}, "cache": {}}
        mock_borg2.assert_not_awaited()
        assert mock_queue.call_args.kwargs["job_kind"] == "repository.rinfo"
        mock_dispatch.assert_awaited_once()
        assert mock_dispatch.await_args.args[1].id == 99
        assert mock_dispatch.await_args.kwargs["repository_id"] == repo.id
        mock_wait.assert_awaited_once()
        assert mock_wait.await_args.args[1] == 99
        assert mock_wait.await_args.kwargs["timeout_seconds"] == 600

    @pytest.mark.asyncio
    async def test_get_repository_info_delegates_info_and_rinfo_to_agent(self, test_db):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, name="Agent Info", path="/tmp/v2-agent-info")
        info_stdout = json.dumps({"archives": []})
        rinfo_stdout = json.dumps(
            {"repository": {"id": "r1"}, "encryption": {"mode": "repokey-aes-ocb"}}
        )

        async def fake_wait(db, agent_job_id, **kwargs):
            # first call = repository.info, second = repository.rinfo
            fake_wait.timeouts.append(kwargs.get("timeout_seconds"))
            return {"success": True, "stdout": fake_wait.responses.pop(0)}

        fake_wait.responses = [info_stdout, rinfo_stdout]
        fake_wait.timeouts = []

        with (
            patch("app.api.v2.repositories.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.repositories.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ) as mock_queue,
            patch(
                "app.api.v2.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ) as mock_dispatch,
            patch(
                "app.api.v2.repositories.wait_for_agent_repository_operation_job",
                new=fake_wait,
            ),
            patch.object(
                repositories_v2_api.borg2, "info_repo", new=AsyncMock()
            ) as mock_info_repo,
            patch.object(
                repositories_v2_api.borg2, "rinfo", new=AsyncMock()
            ) as mock_rinfo,
        ):
            result = await repositories_v2_api.get_repository_info(
                repo.id, current_user=User(role="admin"), db=test_db
            )

        assert result["borg_version"] == 2
        assert result["info"]["repository"] == {"id": "r1"}
        assert result["info"]["encryption"] == {"mode": "repokey-aes-ocb"}
        # info's own payload (archives) is preserved alongside the merged rinfo fields.
        assert result["info"]["archives"] == []
        mock_info_repo.assert_not_awaited()
        mock_rinfo.assert_not_awaited()
        job_kinds = [c.kwargs["job_kind"] for c in mock_queue.call_args_list]
        assert job_kinds == ["repository.info", "repository.rinfo"]
        # Both jobs are dispatched to the node (scoped to this repo) and awaited
        # with the configured info timeout (fake_wait consumed both).
        assert mock_dispatch.await_count == 2
        assert all(
            c.kwargs["repository_id"] == repo.id for c in mock_dispatch.await_args_list
        )
        assert fake_wait.responses == []
        assert fake_wait.timeouts == [600, 600]

    def test_get_repository_info_returns_500_on_agent_info_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # Mirror the server-side failure contract for the agent path: a failed
        # repository.info job must surface as HTTP 500, not a 200 with an empty
        # info payload (which would mask a real error from the UI).
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(
            test_db, name="Agent Info Fail", path="/tmp/v2-agent-info-fail"
        )

        async def fake_wait(db, agent_job_id, **kwargs):
            return {"success": False, "stdout": "", "stderr": "boom"}

        with (
            patch("app.api.v2.repositories.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.repositories.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=99),
            ),
            patch(
                "app.api.v2.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v2.repositories.wait_for_agent_repository_operation_job",
                new=fake_wait,
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 500
        assert response.json()["detail"]["key"] == "backend.errors.repo.infoFailed"

    def test_get_repository_info_merges_rinfo_and_measures_nothing(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The route merges repository and encryption metadata from rinfo and
        runs no disk measurement of its own: the size is the stored one on
        the repository response (#981), so the live info carries no
        `rinfo_stats`."""
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-info-repo")

        with patch(
            "app.api.v2.repositories.borg2.info_repo",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps({"archives": [{"name": "archive-1"}]}),
                    "stderr": "",
                }
            ),
        ) as mock_info:
            with patch(
                "app.api.v2.repositories.borg2.rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps(
                            {
                                "repository": {"id": 9},
                                "encryption": {"mode": "repokey-aes-ocb"},
                            }
                        ),
                        "stderr": "",
                    }
                ),
            ) as mock_rinfo:
                with patch(
                    "app.utils.fs.calculate_path_size_bytes",
                    new=AsyncMock(return_value=12345),
                ) as mock_size:
                    response = test_client.get(
                        f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
                    )

        assert response.status_code == 200
        info = response.json()["info"]
        assert info["repository"] == {"id": 9}
        assert info["encryption"] == {"mode": "repokey-aes-ocb"}
        assert "rinfo_stats" not in info
        mock_info.assert_awaited_once()
        mock_rinfo.assert_awaited_once()
        mock_size.assert_not_awaited()

    def test_get_repository_info_syncs_archive_stats_to_the_row(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The dialog's list must reach the stored columns the card renders."""
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-sync-repo")
        repo.archive_count = 1
        test_db.commit()

        with (
            patch(
                "app.api.v2.repositories.borg2.info_repo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps(
                            {
                                "archives": [
                                    {
                                        "name": "s",
                                        "start": "2026-08-19T20:03:15+02:00",
                                    },
                                    {
                                        "name": "s",
                                        "start": "2026-08-19T21:03:18+02:00",
                                    },
                                ]
                            }
                        ),
                        "stderr": "",
                    }
                ),
            ),
            patch(
                "app.api.v2.repositories.borg2.rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps({}),
                        "stderr": "",
                    }
                ),
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200
        test_db.refresh(repo)
        assert repo.archive_count == 2
        assert repo.last_backup == datetime(2026, 8, 19, 19, 3, 18)

    def test_get_repository_info_normalizes_borg2_encryption(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Borg 2 reports the cipher and the id hash instead of a single
        `mode`, and `info --json` carries the block too — so the rinfo merge
        below never fires and the dialog showed "N/A" for an encrypted
        repository. Both encryption blocks are verbatim from 2.0.0b25.
        """
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-borg2-repo")
        borg2_encryption = {"encryption": "aes256-ocb", "id_hash": "sha256"}

        with patch(
            "app.api.v2.repositories.borg2.info_repo",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps(
                        {"archives": [], "encryption": dict(borg2_encryption)}
                    ),
                    "stderr": "",
                }
            ),
        ):
            with patch(
                "app.api.v2.repositories.borg2.rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps(
                            {
                                "repository": {"id": 9},
                                "encryption": dict(borg2_encryption),
                            }
                        ),
                        "stderr": "",
                    }
                ),
            ):
                response = test_client.get(
                    f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
                )

        assert response.status_code == 200
        assert response.json()["info"]["encryption"] == {
            "encryption": "aes256-ocb",
            "id_hash": "sha256",
            "mode": "aes256-ocb",
        }

    def test_get_repository_info_returns_500_on_info_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-info-fail")

        with patch(
            "app.api.v2.repositories.borg2.info_repo",
            new=AsyncMock(
                return_value={"success": False, "stdout": "", "stderr": "info failed"}
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 500
        assert response.json()["detail"]["key"] == "backend.errors.repo.infoFailed"

    def test_get_repository_info_reports_friendly_borg2_remote_protocol_mismatch(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-info-protocol-mismatch")

        with patch(
            "app.api.v2.repositories.borg2.info_repo",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "stdout": "",
                    "stderr": "RPC method close is not valid",
                }
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 500
        detail = response.json()["detail"]
        assert detail["key"] == "backend.errors.repo.remoteBorg2Incompatible"
        assert "params" not in detail

    def test_get_repository_info_reports_a_lock_error_without_retrying(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The retry used to re-run the command with bypass_lock=True, which only
        ever meant --bypass-lock — a flag Borg 2 does not have. Repeating the
        identical command would just double the wait on every lock error."""
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-lock-retry")

        with (
            patch(
                "app.api.v2.repositories.borg2.info_repo",
                new=AsyncMock(
                    return_value={
                        "success": False,
                        "stdout": "",
                        "stderr": "ObjectNotFound: locks/ddba06e6e875813a",
                        "return_code": 2,
                    }
                ),
            ) as mock_info,
            patch(
                "app.api.v2.repositories.borg2.rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps({}),
                        "stderr": "",
                    }
                ),
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 500
        assert mock_info.await_count == 1

    def test_get_repository_info_returns_404_for_missing_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)

        response = test_client.get(
            "/api/v2/repositories/999/info", headers=admin_headers
        )

        assert response.status_code == 404
        assert response.json()["detail"]["key"] == "backend.errors.repo.notFound"

    def test_list_archives_respects_system_bypass_lock(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db, bypass_lock_on_list=True)
        repo = _create_v2_repo(test_db, path="/tmp/v2-list-repo")

        with patch(
            "app.api.v2.repositories.borg2.list_archives",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps({"archives": [{"name": "one"}]}),
                    "stderr": "",
                }
            ),
        ) as mock_list:
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/archives", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json() == {"archives": [{"name": "one"}], "borg_version": 2}
        mock_list.assert_awaited_once()
        assert mock_list.call_args.kwargs["bypass_lock"] is True

    def test_list_archives_marks_manual_backup_plan_archive(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-plan-repo")
        plan = BackupPlan(
            name="Monthly Plan",
            enabled=True,
            source_type="local",
            source_directories='["/srv/project"]',
            exclude_patterns="[]",
            archive_name_template="{plan_name}-{repo_name}-{now}",
            compression="lz4",
            repository_run_mode="series",
            max_parallel_repositories=1,
            failure_behavior="continue",
            schedule_enabled=False,
            timezone="UTC",
        )
        test_db.add(plan)
        test_db.flush()
        run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="manual",
            status="completed",
        )
        test_db.add(run)
        test_db.flush()
        test_db.add(
            seed_job_operation(
                test_db,
                "backup",
                repository=repo.path,
                repository_id=repo.id,
                backup_plan_id=plan.id,
                backup_plan_run_id=run.id,
                archive_name="Monthly-Plan-V2-Repo",
                status="completed",
            )
        )
        test_db.commit()

        with patch(
            "app.api.v2.repositories.borg2.list_archives",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps(
                        {"archives": [{"name": "Monthly-Plan-V2-Repo"}]}
                    ),
                    "stderr": "",
                }
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/archives", headers=admin_headers
            )

        assert response.status_code == 200
        archive = response.json()["archives"][0]
        assert archive["triggered_by"] == "manual"
        assert archive["backup_plan_id"] == plan.id
        assert archive["backup_plan_run_id"] == run.id

    def test_get_repository_info_respects_system_bypass_lock(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db, bypass_lock_on_info=True)
        repo = _create_v2_repo(test_db, path="/tmp/v2-info-bypass")

        with (
            patch(
                "app.api.v2.repositories.borg2.info_repo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps({}),
                        "stderr": "",
                    }
                ),
            ) as mock_info,
            patch(
                "app.api.v2.repositories.borg2.rinfo",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "stdout": json.dumps({}),
                        "stderr": "",
                    }
                ),
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200
        assert mock_info.await_args.kwargs["bypass_lock"] is True

    def test_list_archives_returns_500_on_borg_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.repositories.borg2.list_archives",
            new=AsyncMock(
                return_value={"success": False, "stdout": "", "stderr": "list failed"}
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/archives", headers=admin_headers
            )

        assert response.status_code == 500
        assert response.json()["detail"]["key"] == "backend.errors.repo.listFailed"

    def test_get_repository_stats_success(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.repositories.borg2.rinfo",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps(
                        {"repository": {"id": 7}, "encryption": {"mode": "none"}}
                    ),
                    "stderr": "",
                }
            ),
        ) as mock_rinfo:
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/stats", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json()["stats"] == {
            "repository": {"id": 7},
            "encryption": {"mode": "none"},
        }
        assert response.json()["borg_version"] == 2
        mock_rinfo.assert_awaited_once()

    def test_get_repository_stats_normalizes_borg2_encryption(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """/stats returns the same rinfo payload as /info, so Borg 2's
        mode-less encryption block needs the same normalization — a client
        reading `stats.encryption.mode` would otherwise get nothing while
        /info has it. The encryption block is verbatim from 2.0.0b25.
        """
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, path="/tmp/v2-borg2-stats-repo")

        with patch(
            "app.api.v2.repositories.borg2.rinfo",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "stdout": json.dumps(
                        {
                            "repository": {"id": 9},
                            "encryption": {
                                "encryption": "aes256-ocb",
                                "id_hash": "sha256",
                            },
                        }
                    ),
                    "stderr": "",
                }
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/stats", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json()["stats"]["encryption"] == {
            "encryption": "aes256-ocb",
            "id_hash": "sha256",
            "mode": "aes256-ocb",
        }

    def test_get_repository_stats_returns_500_on_borg_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.repositories.borg2.rinfo",
            new=AsyncMock(
                return_value={"success": False, "stdout": "", "stderr": "stats failed"}
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/stats", headers=admin_headers
            )

        assert response.status_code == 500
        assert response.json()["detail"]["key"] == "backend.errors.repo.infoFailed"

    def test_get_repository_stats_respects_system_bypass_lock(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _enable_borg_v2(test_db, bypass_lock_on_info=True)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.repositories.borg2.rinfo",
            new=AsyncMock(
                return_value={"success": True, "stdout": json.dumps({}), "stderr": ""}
            ),
        ) as mock_rinfo:
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/stats", headers=admin_headers
            )

        assert response.status_code == 200
        assert mock_rinfo.await_args.kwargs["bypass_lock"] is True

    def test_get_repository_stats_runs_repo_info_with_the_info_timeout(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The route goes through the real `borg2.rinfo`, so a keyword the
        method does not take fails here instead of behind a mock."""
        _enable_borg_v2(test_db, info_timeout=123)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.repositories.borg2._run",
            new=AsyncMock(
                return_value={
                    "return_code": 0,
                    "success": True,
                    "stdout": json.dumps({"repository": {"id": 7}}),
                    "stderr": "",
                }
            ),
        ) as mock_run:
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/stats", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json()["stats"] == {"repository": {"id": 7}}
        mock_run.assert_awaited_once()
        assert "repo-info" in mock_run.await_args.args[0]
        assert mock_run.await_args.kwargs["timeout"] == 123

    def test_get_repository_info_runs_repo_info_with_the_info_timeout(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The repo-info call that follows `info` gets the configured timeout
        too, not a fixed one."""
        _enable_borg_v2(test_db, info_timeout=123)
        repo = _create_v2_repo(test_db)

        with patch(
            "app.api.v2.repositories.borg2._run",
            new=AsyncMock(
                return_value={
                    "return_code": 0,
                    "success": True,
                    "stdout": json.dumps({"archives": []}),
                    "stderr": "",
                }
            ),
        ) as mock_run:
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/info", headers=admin_headers
            )

        assert response.status_code == 200
        commands = [call.args[0] for call in mock_run.await_args_list]
        assert [("repo-info" in cmd) for cmd in commands] == [False, True]
        assert [call.kwargs["timeout"] for call in mock_run.await_args_list] == [
            123,
            123,
        ]


class TestV2LiveArchiveRoute:
    """The persisted archive index owns `/repositories/{id}/archives` on the v1
    router, so the live borg listing is reached at `/archives/live` there. The
    v2 router keeps its own live listing and must answer the same path, so one
    client method serves both borg versions."""

    def test_live_alias_shares_the_list_archives_endpoint(self):
        paths = {
            route.path: route.endpoint
            for route in repositories_v2_api.router.routes
            if getattr(route, "path", None)
        }

        assert "/{repo_id}/archives/live" in paths
        assert paths["/{repo_id}/archives/live"] is paths["/{repo_id}/archives"]

    def test_both_live_paths_are_served_by_the_app(self):
        from app.main import app

        paths = app.openapi()["paths"]
        for path in (
            "/api/repositories/{repo_id}/archives/live",
            "/api/v2/repositories/{repo_id}/archives/live",
        ):
            assert path in paths
            # The client issues a GET; a path present under some other method
            # would not serve it. This is a declaration check only: the schema
            # is generated per route and cannot see shadowing, so the real
            # guard is the request-level test below (and, for v1,
            # test_api_repositories.py's agent listing test).
            assert "get" in paths[path]

    @pytest.mark.parametrize("suffix", ["archives", "archives/live"])
    def test_v2_live_listing_is_reachable_through_routing(
        self, test_client, admin_headers, test_db, suffix
    ):
        """A request, not a schema lookup. The v2 alias is what BorgApiClient
        issues for a Borg 2 repository, and nothing else in the suite exercises
        it, so an auth, dependency, or routing regression on it would ship
        unnoticed. Both paths must reach the same handler.

        The archive-index router that could shadow `live` is mounted only under
        `/api/repositories`, so the v2 prefix carries no shadowing risk; the v1
        side of that is covered by the agent listing test in
        test_api_repositories.py, which fails with a 422 if the include order
        in main.py is reversed.
        """
        _enable_borg_v2(test_db)
        repo = _create_v2_repo(test_db, name="Live Repo", path="/tmp/v2-live-repo")
        agent_stdout = json.dumps({"archives": [{"name": "m3s02", "id": "deadbeef"}]})

        with (
            patch("app.api.v2.repositories.is_agent_executor", return_value=True),
            patch(
                "app.api.v2.repositories.queue_agent_repository_operation_job",
                return_value=SimpleNamespace(id=101),
            ),
            patch(
                "app.api.v2.repositories.dispatch_agent_job_best_effort",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v2.repositories.wait_for_agent_repository_operation_job",
                new=AsyncMock(return_value={"success": True, "stdout": agent_stdout}),
            ),
        ):
            response = test_client.get(
                f"/api/v2/repositories/{repo.id}/{suffix}", headers=admin_headers
            )

        assert response.status_code == 200
        assert response.json()["archives"][0]["name"] == "m3s02"


@pytest.mark.unit
@pytest.mark.parametrize(
    "return_code, stderr, already_existed",
    [
        (10, "", True),
        (2, "A repository already exists at /repo.", True),
        # borg prints other diagnostics around the line
        (2, "Using a pure-python msgpack\nA repository already exists at /r.\n", True),
        # the phrase inside an unrelated failure is not the diagnostic
        (2, "Error: the repository already exists check could not run", False),
        (2, "Permission denied: /repo", False),
        (2, "", False),
        (0, "", False),
        (13, "", False),
        (1, "", False),
    ],
)
def test_rcreate_reads_repository_exists_from_the_modern_exit_code(
    return_code, stderr, already_existed
):
    """`repo-create` on an existing repository answers 10 under the modern
    exit codes Borg 2 uses, so the old `== 2` check never matched a real
    already-exists. 2 is borg's *generic error*, and `already_existed` is
    what stops a failed repo-create from raising, so matching it alone would
    record a repository that was never created. An operator can still pin the
    legacy codes, where every error is 2, so borg's own wording decides there,
    the way the Borg 1 path already does it."""
    with patch.object(
        repositories_v2_api.repository_v2_service,
        "initialize_repository",
        new=AsyncMock(
            return_value={
                "success": False,
                "return_code": return_code,
                "stderr": stderr,
            }
        ),
    ):
        result = asyncio.run(
            repositories_v2_api._rcreate(
                path="/repo",
                encryption="none",
                passphrase=None,
                ssh_key_id=None,
                remote_path=None,
                init_timeout=30,
            )
        )

    assert result["already_existed"] is already_existed
