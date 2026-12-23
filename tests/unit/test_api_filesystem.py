"""
Unit tests for filesystem API endpoints and helpers.
"""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.api import filesystem
from app.database.models import SSHConnection, SSHKey
from tests.utils.ssh import ssh_key


@pytest.fixture(autouse=True)
def _tmp_path_is_a_mount_point(monkeypatch, tmp_path):
    # Local browsing is confined to the configured mount points.
    monkeypatch.setattr(filesystem.settings, "local_mount_points", str(tmp_path))


def _encrypt_private_key(secret_key: str, private_key: str) -> str:
    key = base64.urlsafe_b64encode(secret_key.encode()[:32])
    return Fernet(key).encrypt(private_key.encode()).decode()


def _create_ssh_key_record(test_db, secret_key: str) -> SSHKey:
    ssh_key = SSHKey(
        name="ssh-key",
        public_key="ssh-rsa AAA",
        private_key=_encrypt_private_key(secret_key, "PRIVATE KEY"),
    )
    test_db.add(ssh_key)
    test_db.commit()
    test_db.refresh(ssh_key)
    return ssh_key


def _create_ssh_connection_record(
    test_db,
    ssh_key: SSHKey,
    *,
    host: str = "example.com",
    username: str = "borg",
    port: int = 22,
    default_path: str = "/",
) -> SSHConnection:
    connection = SSHConnection(
        ssh_key_id=ssh_key.id,
        host=host,
        username=username,
        port=port,
        default_path=default_path,
    )
    test_db.add(connection)
    test_db.commit()
    test_db.refresh(connection)
    return connection


@pytest.mark.unit
class TestSftpBrowseFailures:
    @pytest.mark.parametrize(
        ("returncode", "stderr", "expected_status", "expected_key"),
        [
            (
                1,
                'remote readdir("/nextcloud/data"): Permission denied',
                403,
                "backend.errors.filesystem.permissionDenied",
            ),
            (
                0,
                'remote readdir("/nextcloud/data"): permission denied',
                403,
                "backend.errors.filesystem.permissionDenied",
            ),
            (1, "Connection closed by remote host", 500, None),
            # A path that is not there is not a server fault
            # (dashboard 898438a9773f9982).
            (1, "stat remote: No such file or directory", 404, None),
            # The same words about something other than the path stay a 500.
            (1, "Connection reset: No such file or directory", 500, None),
            # A refused login is user-correctable (422), never a 403 role refusal.
            (255, "backup@example.com: Permission denied (publickey).", 422, None),
            (
                255,
                "Permission denied (publickey,password,keyboard-interactive).",
                422,
                None,
            ),
            (
                1,
                "Couldn't canonicalize: Permission denied",
                403,
                "backend.errors.filesystem.permissionDenied",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_browse_classifies_sftp_failures_and_removes_temporary_key(
        self, test_db, monkeypatch, returncode, stderr, expected_status, expected_key
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(filesystem.settings, "secret_key", secret_key)
        key = _create_ssh_key_record(test_db, secret_key)
        key_paths = []

        def sftp_result(key_path, host, username, port, commands):
            assert Path(key_path).exists()
            key_paths.append(key_path)
            return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

        monkeypatch.setattr(filesystem, "_run_sftp_batch", sftp_result)
        with pytest.raises(filesystem.HTTPException) as exc:
            await filesystem.browse_ssh_filesystem(
                "/nextcloud/data", key.id, "example.com", "backup", 22, test_db
            )

        assert exc.value.status_code == expected_status
        if expected_key:
            assert exc.value.detail == {
                "key": expected_key,
                "params": {"path": "/nextcloud/data"},
            }
        else:
            assert stderr in exc.value.detail
        assert key_paths
        assert all(not Path(path).exists() for path in key_paths)


@pytest.mark.unit
class TestFilesystemBrowseLocal:
    def test_browse_local_filesystem_detects_borg_repo_and_mounts(
        self,
        test_client: TestClient,
        admin_headers,
        monkeypatch,
        tmp_path,
    ):
        root = tmp_path / "browse-root"
        root.mkdir()

        local_mount = root / "mount-point"
        local_mount.mkdir()
        (local_mount / "config").write_text("[repository]\n")
        (local_mount / "data").mkdir()

        plain_dir = root / "plain-dir"
        plain_dir.mkdir()
        (root / "note.txt").write_text("hello")

        monkeypatch.setattr(
            filesystem.settings.__class__,
            "get_local_mount_points",
            lambda self: [str(local_mount)],
        )

        response = test_client.get(
            "/api/filesystem/browse",
            params={"path": str(root), "connection_type": "local"},
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["current_path"] == str(root)
        assert data["is_inside_local_mount"] is False

        # Admins are not confined to the mount points, so root lists everything.
        items = data["items"]
        assert [item["name"] for item in items][:2] == ["mount-point", "plain-dir"]
        mount_item = next(item for item in items if item["name"] == "mount-point")
        assert mount_item["is_local_mount"] is True
        assert mount_item["is_borg_repo"] is True

    def test_browse_local_filesystem_rejects_missing_path(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
    ):
        response = test_client.get(
            "/api/filesystem/browse",
            params={"path": str(tmp_path / "missing"), "connection_type": "local"},
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert (
            response.json()["detail"]["key"] == "backend.errors.filesystem.pathNotFound"
        )

    def test_browse_local_filesystem_rejects_non_directory(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
    ):
        file_path = tmp_path / "not-a-dir.txt"
        file_path.write_text("content")

        response = test_client.get(
            "/api/filesystem/browse",
            params={"path": str(file_path), "connection_type": "local"},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.pathNotDirectory"
        )

    def test_browse_filesystem_rejects_invalid_connection_type(
        self,
        test_client: TestClient,
        admin_headers,
    ):
        response = test_client.get(
            "/api/filesystem/browse",
            params={"path": "/tmp", "connection_type": "bogus"},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.invalidConnectionType"
        )

    @pytest.mark.asyncio
    async def test_browse_local_filesystem_permission_denied_raises_403(self, tmp_path):
        with patch.object(filesystem.os, "listdir", side_effect=PermissionError):
            with pytest.raises(filesystem.HTTPException) as exc:
                await filesystem.browse_local_filesystem(str(tmp_path))

        assert exc.value.status_code == 403
        assert exc.value.detail["key"] == "backend.errors.filesystem.permissionDenied"

    def test_a_root_mount_point_covers_the_path_being_browsed(
        self,
        test_client: TestClient,
        admin_headers,
        monkeypatch,
        tmp_path,
    ):
        # A native install mounts "/" (#1694); "/" + "/" is not a prefix of
        # anything, so a naive check called every path outside the mount.
        monkeypatch.setattr(
            filesystem.settings.__class__,
            "get_local_mount_points",
            lambda self: ["/"],
        )

        response = test_client.get(
            "/api/filesystem/browse",
            params={"path": str(tmp_path), "connection_type": "local"},
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert response.json()["is_inside_local_mount"] is True


@pytest.mark.unit
class TestFilesystemBrowseSSH:
    def test_browse_filesystem_ssh_uses_saved_default_path(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        key = ssh_key(test_db)
        ssh_connection = SSHConnection(
            ssh_key_id=key.id,
            host="example.com",
            username="borg",
            port=22,
            default_path="/srv/backups",
        )
        test_db.add(ssh_connection)
        test_db.commit()

        with patch.object(
            filesystem,
            "browse_ssh_filesystem",
            new=AsyncMock(
                return_value=filesystem.BrowseResponse(
                    current_path="/srv/backups",
                    items=[],
                    parent_path="/srv",
                    is_inside_local_mount=False,
                )
            ),
        ) as mock_browse:
            response = test_client.get(
                "/api/filesystem/browse",
                params={
                    "path": "/",
                    "connection_type": "ssh",
                    "ssh_key_id": key.id,
                    "host": "example.com",
                    "username": "borg",
                    "port": 22,
                },
                headers=admin_headers,
            )

        assert response.status_code == 200
        mock_browse.assert_awaited_once()
        assert mock_browse.await_args.args[0] == "/srv/backups"

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_parses_listing_and_borg_repo(
        self,
        test_db,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )
        monkeypatch.setattr(
            filesystem.settings.__class__, "get_local_mount_points", lambda self: []
        )

        ssh_key = SSHKey(
            name="ssh-key",
            public_key="ssh-rsa AAA",
            private_key=_encrypt_private_key(secret_key, "PRIVATE KEY"),
        )
        test_db.add(ssh_key)
        test_db.commit()
        test_db.refresh(ssh_key)

        def run_side_effect(cmd, *args, **kwargs):
            if cmd[0] == "sftp":
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "total 8\n"
                        "drwxr-xr-x 2 user group 4096 Nov 26 10:30 archives\n"
                        "-rw-r--r-- 1 user group 12 Nov 26 10:31 notes.txt\n"
                    ),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="config\ndata\n", stderr="")

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", lambda *args, **kwargs: True
        )

        response = await filesystem.browse_ssh_filesystem(
            path="/remote",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            db=test_db,
        )

        assert response.current_path == "/remote"
        assert response.parent_path == "/"
        assert response.is_inside_local_mount is False
        assert [item.name for item in response.items] == ["archives", "notes.txt"]
        assert response.items[0].is_directory is True
        assert response.items[0].is_borg_repo is True
        assert response.items[1].is_directory is False

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_lists_sftp_root_without_cd(
        self,
        test_db,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )
        monkeypatch.setattr(
            filesystem.settings.__class__, "get_local_mount_points", lambda self: []
        )
        ssh_key = _create_ssh_key_record(test_db, secret_key)

        batch_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            if cmd[0] == "sftp":
                batch_path = Path(cmd[cmd.index("-b") + 1])
                batch_commands.append(batch_path.read_text())
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "drwxr-xr-x    ? user user 5 Aug 17 2023 .\n"
                        "dr-x--x--x    ? root root 11 Feb 24 08:23 ..\n"
                        "drwxr-xr-x    ? user user 3 Aug 17 2023 backups\n"
                    ),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        repo_checks = []

        def fake_is_borg_repository_ssh(host, username, key_file, remote_path, port):
            repo_checks.append(remote_path)
            return False

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", fake_is_borg_repository_ssh
        )

        response = await filesystem.browse_ssh_filesystem(
            path="/",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            db=test_db,
        )

        assert batch_commands[0] == "pwd\nls -la\n"
        assert [item.name for item in response.items] == ["backups"]
        assert response.items[0].path == "/backups"
        assert repo_checks == ["backups"]

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_labels_sftp_root_with_login_directory(
        self,
        test_db,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )
        monkeypatch.setattr(
            filesystem.settings.__class__, "get_local_mount_points", lambda self: []
        )
        ssh_key = _create_ssh_key_record(test_db, secret_key)

        def run_side_effect(cmd, *args, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "sftp> pwd\n"
                    "Remote working directory: /home/alex\n"
                    "sftp> ls -la\n"
                    "drwxr-xr-x    3 alex alex 4096 Aug 17 2023 borg-backups\n"
                ),
                stderr="",
            )

        repo_checks = []

        def fake_is_borg_repository_ssh(host, username, key_file, remote_path, port):
            repo_checks.append(remote_path)
            return False

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", fake_is_borg_repository_ssh
        )

        response = await filesystem.browse_ssh_filesystem(
            path="/",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="alex",
            port=22,
            db=test_db,
        )

        assert response.current_path == "/home/alex"
        assert response.parent_path == "/home"
        assert [item.path for item in response.items] == ["/home/alex/borg-backups"]
        # Borg checks still run relative to the login directory, as before.
        assert repo_checks == ["borg-backups"]

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_retries_non_root_sftp_path_relative_to_login_dir(
        self,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )
        monkeypatch.setattr(
            filesystem.settings.__class__, "get_local_mount_points", lambda self: []
        )
        ssh_key = SSHKey(
            id=42,
            name="ssh-key",
            public_key="ssh-rsa AAA",
            private_key=_encrypt_private_key(secret_key, "PRIVATE KEY"),
        )

        class QueryStub:
            def filter(self, *args, **kwargs):
                return self

            def first(self):
                return ssh_key

        class SessionStub:
            def query(self, *args, **kwargs):
                return QueryStub()

        batch_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            if cmd[0] == "sftp":
                batch_path = Path(cmd[cmd.index("-b") + 1])
                commands = batch_path.read_text()
                batch_commands.append(commands)

                if commands == 'cd "/backups"\nls -la\n':
                    return SimpleNamespace(
                        returncode=0,
                        stdout='sftp> cd "/backups"\nsftp> ls -la\n',
                        stderr='remote readdir("/backups"): No such file or directory\n',
                    )

                if commands == 'cd "backups"\nls -la\n':
                    return SimpleNamespace(
                        returncode=0,
                        stdout=("drwxr-xr-x    ? user user 3 Aug 17 2023 repo\n"),
                        stderr="",
                    )

                raise AssertionError(f"unexpected SFTP batch commands: {commands!r}")

            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", lambda *args, **kwargs: False
        )

        response = await filesystem.browse_ssh_filesystem(
            path="/backups",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            db=SessionStub(),
        )

        assert batch_commands == [
            'cd "/backups"\nls -la\n',
            'cd "backups"\nls -la\n',
        ]
        assert [item.name for item in response.items] == ["repo"]
        assert response.items[0].path == "/backups/repo"

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_uses_relative_retry_path_for_repo_detection(
        self,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )
        monkeypatch.setattr(
            filesystem.settings.__class__, "get_local_mount_points", lambda self: []
        )
        ssh_key = SSHKey(
            id=42,
            name="ssh-key",
            public_key="ssh-rsa AAA",
            private_key=_encrypt_private_key(secret_key, "PRIVATE KEY"),
        )

        class QueryStub:
            def filter(self, *args, **kwargs):
                return self

            def first(self):
                return ssh_key

        class SessionStub:
            def query(self, *args, **kwargs):
                return QueryStub()

        def run_side_effect(cmd, *args, **kwargs):
            if cmd[0] == "sftp":
                batch_path = Path(cmd[cmd.index("-b") + 1])
                commands = batch_path.read_text()

                if commands == 'cd "/backups"\nls -la\n':
                    return SimpleNamespace(
                        returncode=0,
                        stdout='sftp> cd "/backups"\nsftp> ls -la\n',
                        stderr='remote readdir("/backups"): No such file or directory\n',
                    )

                if commands == 'cd "backups"\nls -la\n':
                    return SimpleNamespace(
                        returncode=0,
                        stdout=("drwxr-xr-x    ? user user 3 Aug 17 2023 repo\n"),
                        stderr="",
                    )

                raise AssertionError(f"unexpected SFTP batch commands: {commands!r}")

            return SimpleNamespace(returncode=0, stdout="", stderr="")

        repo_checks = []

        def fake_is_borg_repository_ssh(host, username, key_file, remote_path, port):
            repo_checks.append(remote_path)
            return True

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", fake_is_borg_repository_ssh
        )

        response = await filesystem.browse_ssh_filesystem(
            path="/backups",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            db=SessionStub(),
        )

        assert response.items[0].path == "/backups/repo"
        assert response.items[0].is_borg_repo is True
        assert repo_checks == ["backups/repo"]

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_retries_nested_sftp_path_relative_to_login_dir(
        self,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )
        monkeypatch.setattr(
            filesystem.settings.__class__, "get_local_mount_points", lambda self: []
        )
        ssh_key = SSHKey(
            id=42,
            name="ssh-key",
            public_key="ssh-rsa AAA",
            private_key=_encrypt_private_key(secret_key, "PRIVATE KEY"),
        )

        class QueryStub:
            def filter(self, *args, **kwargs):
                return self

            def first(self):
                return ssh_key

        class SessionStub:
            def query(self, *args, **kwargs):
                return QueryStub()

        batch_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            if cmd[0] == "sftp":
                batch_path = Path(cmd[cmd.index("-b") + 1])
                commands = batch_path.read_text()
                batch_commands.append(commands)

                if commands == 'cd "/backups/repo"\nls -la\n':
                    return SimpleNamespace(
                        returncode=0,
                        stdout='sftp> cd "/backups/repo"\nsftp> ls -la\n',
                        stderr='remote readdir("/backups/repo"): No such file or directory\n',
                    )

                if commands == 'cd "backups/repo"\nls -la\n':
                    return SimpleNamespace(
                        returncode=0,
                        stdout=("drwxr-xr-x    ? user user 3 Aug 17 2023 snapshots\n"),
                        stderr="",
                    )

                raise AssertionError(f"unexpected SFTP batch commands: {commands!r}")

            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", lambda *args, **kwargs: False
        )

        response = await filesystem.browse_ssh_filesystem(
            path="/backups/repo",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            db=SessionStub(),
        )

        assert batch_commands == [
            'cd "/backups/repo"\nls -la\n',
            'cd "backups/repo"\nls -la\n',
        ]
        assert [item.name for item in response.items] == ["snapshots"]
        assert response.items[0].path == "/backups/repo/snapshots"

    @pytest.mark.asyncio
    async def test_browse_ssh_filesystem_missing_key_returns_404(self, test_db):
        with pytest.raises(filesystem.HTTPException) as exc:
            await filesystem.browse_ssh_filesystem(
                path="/remote",
                ssh_key_id=9999,
                host="example.com",
                username="borg",
                port=22,
                db=test_db,
            )

        assert exc.value.status_code == 404
        assert exc.value.detail["key"] == "backend.errors.ssh.sshKeyNotFound"

    def test_browse_filesystem_missing_ssh_params_returns_400(
        self,
        test_client: TestClient,
        admin_headers,
    ):
        response = test_client.get(
            "/api/filesystem/browse",
            params={"path": "/remote", "connection_type": "ssh"},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.sshParamsRequired"
        )


@pytest.mark.unit
class TestFilesystemValidationAndCreateFolder:
    def test_validate_path_local_detects_borg_repo(
        self,
        test_client: TestClient,
        admin_headers,
        monkeypatch,
        tmp_path,
    ):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        (repo_path / "config").write_text("[repository]\n")
        (repo_path / "data").mkdir()

        monkeypatch.setattr(
            filesystem.settings.__class__,
            "get_local_mount_points",
            lambda self: [str(tmp_path)],
        )

        response = test_client.post(
            "/api/filesystem/validate-path",
            params={"path": str(repo_path), "connection_type": "local"},
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data == {
            "exists": True,
            "is_directory": True,
            "is_borg_repo": True,
            "path": str(repo_path),
        }

    def test_validate_path_ssh_missing_params_returns_400(
        self,
        test_client: TestClient,
        admin_headers,
    ):
        response = test_client.post(
            "/api/filesystem/validate-path",
            params={"path": "/remote", "connection_type": "ssh"},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.sshParamsRequired"
        )

    def test_validate_path_rejects_invalid_connection_type(
        self,
        test_client: TestClient,
        admin_headers,
    ):
        response = test_client.post(
            "/api/filesystem/validate-path",
            params={"path": "/tmp", "connection_type": "bogus"},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.invalidConnectionType"
        )

    @pytest.mark.asyncio
    async def test_validate_path_ssh_success(
        self,
        test_db,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )

        ssh_key = SSHKey(
            name="validate-ssh",
            public_key="ssh-rsa AAA",
            private_key=_encrypt_private_key(secret_key, "PRIVATE KEY"),
        )
        test_db.add(ssh_key)
        test_db.commit()
        test_db.refresh(ssh_key)

        monkeypatch.setattr(
            filesystem.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(
                returncode=0, stdout="File: /remote\nType: directory\n", stderr=""
            ),
        )
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", lambda *args, **kwargs: True
        )

        payload = filesystem.validate_path(
            path="/remote",
            connection_type="ssh",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            current_user=SimpleNamespace(username="admin", is_admin=True),
            db=test_db,
        )

        assert payload == {
            "exists": True,
            "is_directory": True,
            "is_borg_repo": True,
            "path": "/remote",
        }

    @pytest.mark.asyncio
    async def test_validate_path_ssh_retries_login_relative_path(
        self,
        test_db,
        monkeypatch,
    ):
        secret_key = "a" * 32
        monkeypatch.setattr(
            filesystem.settings, "secret_key", secret_key, raising=False
        )

        ssh_key = _create_ssh_key_record(test_db, secret_key)
        _create_ssh_connection_record(test_db, ssh_key, default_path="/")

        stat_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            stat_commands.append(cmd[-1])
            if cmd[-1] == "stat /backups":
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr='stat: cannot stat "/backups": No such file or directory',
                )
            if cmd[-1] == "stat backups":
                return SimpleNamespace(
                    returncode=0,
                    stdout="File: backups\nType: directory\n",
                    stderr="",
                )
            raise AssertionError(f"unexpected SSH command: {cmd[-1]!r}")

        repo_checks = []

        def fake_is_borg_repository_ssh(host, username, key_file, remote_path, port):
            repo_checks.append(remote_path)
            return True

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        monkeypatch.setattr(
            filesystem, "is_borg_repository_ssh", fake_is_borg_repository_ssh
        )

        payload = filesystem.validate_path(
            path="/backups",
            connection_type="ssh",
            ssh_key_id=ssh_key.id,
            host="example.com",
            username="borg",
            port=22,
            current_user=SimpleNamespace(username="admin", is_admin=True),
            db=test_db,
        )

        assert stat_commands == ["stat /backups", "stat backups"]
        assert repo_checks == ["backups"]
        assert payload == {
            "exists": True,
            "is_directory": True,
            "is_borg_repo": True,
            "path": "/backups",
        }

    def test_create_folder_local_success(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
    ):
        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": str(tmp_path),
                "folder_name": "new-folder",
                "connection_type": "local",
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert Path(data["path"]).exists()

    def test_create_folder_rejects_invalid_folder_name(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
    ):
        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": str(tmp_path),
                "folder_name": "../",
                "connection_type": "local",
            },
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.invalidFolderName"
        )

    def test_create_folder_local_existing_directory_returns_400(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
    ):
        existing = tmp_path / "existing-folder"
        existing.mkdir()

        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": str(tmp_path),
                "folder_name": "existing-folder",
                "connection_type": "local",
            },
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.folderAlreadyExists"
        )

    def test_create_folder_local_permission_error_returns_403(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setattr(
            filesystem.os,
            "makedirs",
            lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError()),
        )

        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": str(tmp_path),
                "folder_name": "new-folder",
                "connection_type": "local",
            },
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.permissionDeniedCreateFolder"
        )

    def test_create_folder_ssh_missing_connection_details_returns_400(
        self,
        test_client: TestClient,
        admin_headers,
        tmp_path,
    ):
        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": str(tmp_path),
                "folder_name": "remote-folder",
                "connection_type": "ssh",
            },
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.sshConnectionDetailsRequired"
        )

    def test_validate_path_ssh_missing_key_returns_404(
        self,
        test_client: TestClient,
        admin_headers,
    ):
        response = test_client.post(
            "/api/filesystem/validate-path",
            params={
                "path": "/remote",
                "connection_type": "ssh",
                "ssh_key_id": 9999,
                "host": "example.com",
                "username": "borg",
                "port": 22,
            },
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert response.json()["detail"]["key"] == "backend.errors.ssh.sshKeyNotFound"

    def test_create_folder_ssh_success(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        monkeypatch,
    ):
        secret_key = filesystem.settings.secret_key
        ssh_key = _create_ssh_key_record(test_db, secret_key)

        monkeypatch.setattr(
            filesystem.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )

        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": "/remote",
                "folder_name": "new-folder",
                "connection_type": "ssh",
                "ssh_key_id": ssh_key.id,
                "host": "example.com",
                "username": "borg",
                "port": 22,
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert response.json()["path"] == "/remote/new-folder"

    @pytest.mark.parametrize(
        "missing_error",
        [
            "Couldn't create directory: No such file or directory\n",
            'remote mkdir "/backups/new-folder": No such file or directory\n',
        ],
    )
    def test_create_folder_ssh_retries_login_relative_path(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        monkeypatch,
        missing_error,
    ):
        secret_key = filesystem.settings.secret_key
        ssh_key = _create_ssh_key_record(test_db, secret_key)
        _create_ssh_connection_record(test_db, ssh_key, default_path="/")

        batch_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            batch_path = Path(cmd[cmd.index("-b") + 1])
            commands = batch_path.read_text()
            batch_commands.append(commands)

            if commands == 'mkdir "/backups/new-folder"\n':
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr=missing_error,
                )
            if commands == 'mkdir "backups/new-folder"\n':
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected SFTP batch commands: {commands!r}")

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)

        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": "/backups",
                "folder_name": "new-folder",
                "connection_type": "ssh",
                "ssh_key_id": ssh_key.id,
                "host": "example.com",
                "username": "borg",
                "port": 22,
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert response.json()["path"] == "/backups/new-folder"
        assert batch_commands == [
            'mkdir "/backups/new-folder"\n',
            'mkdir "backups/new-folder"\n',
        ]

    def test_create_folder_ssh_returns_error_when_sftp_fails(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        monkeypatch,
    ):
        secret_key = filesystem.settings.secret_key
        ssh_key = _create_ssh_key_record(test_db, secret_key)
        _create_ssh_connection_record(test_db, ssh_key, default_path="/home/borg")

        monkeypatch.setattr(
            filesystem.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(
                returncode=1, stdout="", stderr="Permission denied"
            ),
        )

        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": "/backups",
                "folder_name": "new-folder",
                "connection_type": "ssh",
                "ssh_key_id": ssh_key.id,
                "host": "example.com",
                "username": "borg",
                "port": 22,
            },
            headers=admin_headers,
        )

        assert response.status_code == 500
        assert "Permission denied" in response.json()["detail"]

    def test_create_folder_ssh_existing_directory_returns_400(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
        monkeypatch,
    ):
        secret_key = filesystem.settings.secret_key
        ssh_key = _create_ssh_key_record(test_db, secret_key)

        monkeypatch.setattr(
            filesystem.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(
                returncode=1, stdout="", stderr="File exists"
            ),
        )

        response = test_client.post(
            "/api/filesystem/create-folder",
            json={
                "path": "/remote",
                "folder_name": "existing-folder",
                "connection_type": "ssh",
                "ssh_key_id": ssh_key.id,
                "host": "example.com",
                "username": "borg",
                "port": 22,
            },
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.filesystem.folderAlreadyExists"
        )


@pytest.mark.unit
class TestSshHomeDirectory:
    def _call(self, test_client, admin_headers, test_db, monkeypatch, sftp_result):
        # The app's own key: replacing it would also invalidate admin_headers.
        ssh_key = _create_ssh_key_record(test_db, filesystem.settings.secret_key)
        _create_ssh_connection_record(test_db, ssh_key, default_path="")
        batches = []

        def run_side_effect(cmd, *args, **kwargs):
            batches.append(Path(cmd[cmd.index("-b") + 1]).read_text())
            return sftp_result

        monkeypatch.setattr(filesystem.subprocess, "run", run_side_effect)
        response = test_client.get(
            "/api/filesystem/ssh-home",
            params={
                "ssh_key_id": ssh_key.id,
                "host": "example.com",
                "username": "borg",
            },
            headers=admin_headers,
        )
        return response, batches

    def test_returns_the_login_directory(
        self, test_client, admin_headers, test_db, monkeypatch
    ):
        response, batches = self._call(
            test_client,
            admin_headers,
            test_db,
            monkeypatch,
            SimpleNamespace(
                returncode=0,
                stdout="sftp> pwd\nRemote working directory: /home/borg\n",
                stderr="",
            ),
        )

        assert response.status_code == 200
        assert response.json() == {"path": "/home/borg"}
        # pwd only: no listing, so no per-folder repository checks.
        assert batches == ["pwd\n"]

    def test_returns_null_when_the_machine_does_not_answer(
        self, test_client, admin_headers, test_db, monkeypatch
    ):
        response, _ = self._call(
            test_client,
            admin_headers,
            test_db,
            monkeypatch,
            SimpleNamespace(returncode=255, stdout="", stderr="Connection refused"),
        )

        assert response.status_code == 200
        assert response.json() == {"path": None}

    def test_returns_null_when_the_lookup_raises(
        self, test_client, admin_headers, test_db, monkeypatch
    ):
        def fail(*args, **kwargs):
            raise RuntimeError("host key lookup failed")

        monkeypatch.setattr(filesystem, "host_key_ssh_opts_for_host", fail)
        response, _ = self._call(
            test_client,
            admin_headers,
            test_db,
            monkeypatch,
            SimpleNamespace(returncode=0, stdout="", stderr=""),
        )

        assert response.status_code == 200
        assert response.json() == {"path": None}


@pytest.mark.unit
class TestSshLoginRelativeRetryBoundaries:
    @pytest.mark.parametrize("operation", ["browse", "validate", "create-folder"])
    @pytest.mark.parametrize(
        "original_error",
        [
            'remote readdir("/backups"): Permission denied',
            'remote mkdir "/backups/new": Permission denied',
            "backup@example.com: Permission denied (publickey).",
            "Host key verification failed.",
            "Connection closed by remote host",
            "Connection timed out",
            "Unknown storage failure",
            "bash: /usr/lib/sftp-server: No such file or directory",
            "bash: stat: command not found",
            "Connection reset: No such file or directory",
            'remote readdir("/No such file or directory"): Permission denied',
            "stat: /backups: No such file or directory\nConnection closed by remote host",
        ],
    )
    def test_nonmissing_failures_never_try_login_relative_path(
        self,
        test_client,
        admin_headers,
        test_db,
        monkeypatch,
        operation,
        original_error,
    ):
        # A successful relative path must never hide a denied or broken connection.
        key = _create_ssh_key_record(test_db, filesystem.settings.secret_key)
        _create_ssh_connection_record(test_db, key)
        commands = []
        key_paths = []

        def run(cmd, *args, **kwargs):
            commands.append(
                cmd[-1]
                if cmd[0] == "ssh"
                else Path(cmd[cmd.index("-b") + 1]).read_text()
            )
            key_paths.append(cmd[cmd.index("-i") + 1])
            if len(commands) == 1:
                return SimpleNamespace(returncode=1, stdout="", stderr=original_error)
            return SimpleNamespace(returncode=0, stdout="directory", stderr="")

        monkeypatch.setattr(filesystem.subprocess, "run", run)
        monkeypatch.setattr(filesystem, "is_borg_repository_ssh", lambda *args: False)
        params = dict(
            path="/backups",
            connection_type="ssh",
            ssh_key_id=key.id,
            host="example.com",
            username="borg",
            port=22,
        )
        if operation == "create-folder":
            response = test_client.post(
                "/api/filesystem/create-folder",
                json={**params, "folder_name": "new"},
                headers=admin_headers,
            )
        elif operation == "validate":
            response = test_client.post(
                "/api/filesystem/validate-path", params=params, headers=admin_headers
            )
        else:
            response = test_client.get(
                "/api/filesystem/browse", params=params, headers=admin_headers
            )
        if operation == "validate":
            assert response.status_code == 200
            assert response.json()["exists"] is False
        else:
            assert response.status_code >= 400
        assert len(commands) == 1
        assert all(not Path(path).exists() for path in key_paths)

    @pytest.mark.parametrize("operation", ["browse", "validate", "create-folder"])
    @pytest.mark.parametrize("retry_failure", ["result", "timeout", "oserror"])
    def test_failed_relative_retry_preserves_absolute_failure(
        self, test_client, admin_headers, test_db, monkeypatch, operation, retry_failure
    ):
        key = _create_ssh_key_record(test_db, filesystem.settings.secret_key)
        _create_ssh_connection_record(test_db, key)
        commands = []
        key_paths = []
        absolute_path = "/backups/new" if operation == "create-folder" else "/backups"
        original_error = (
            f'Couldn\'t stat remote file "{absolute_path}": No such file or directory'
        )

        def run(cmd, *args, **kwargs):
            commands.append(
                cmd[-1]
                if cmd[0] == "ssh"
                else Path(cmd[cmd.index("-b") + 1]).read_text()
            )
            key_paths.append(cmd[cmd.index("-i") + 1])
            if len(commands) == 1:
                return SimpleNamespace(returncode=1, stdout="", stderr=original_error)
            if retry_failure == "timeout":
                raise filesystem.subprocess.TimeoutExpired(cmd, 10)
            if retry_failure == "oserror":
                raise OSError("relative retry connection broke")
            return SimpleNamespace(
                returncode=1, stdout="", stderr="relative retry permission denied"
            )

        monkeypatch.setattr(filesystem.subprocess, "run", run)
        params = dict(
            path="/backups",
            connection_type="ssh",
            ssh_key_id=key.id,
            host="example.com",
            username="borg",
            port=22,
        )
        if operation == "create-folder":
            response = test_client.post(
                "/api/filesystem/create-folder",
                json={**params, "folder_name": "new"},
                headers=admin_headers,
            )
        elif operation == "validate":
            response = test_client.post(
                "/api/filesystem/validate-path", params=params, headers=admin_headers
            )
        else:
            response = test_client.get(
                "/api/filesystem/browse", params=params, headers=admin_headers
            )
        if operation == "validate":
            assert response.status_code == 200
            assert response.json()["exists"] is False
            assert response.json()["path"] == "/backups"
        else:
            assert response.status_code == 404  # the path is not there
            assert original_error in response.json()["detail"]
            assert "relative retry" not in response.json()["detail"]
        assert len(commands) == 2
        assert all(not Path(path).exists() for path in key_paths)


@pytest.mark.parametrize(
    "stderr,status",
    [
        # Dashboard f6bd6dce24cfc3f4 / 18cfd693a86f95c0: login refused.
        (
            "trade@10.0.0.211: Permission denied (publickey,password,keyboard-interactive).\nConnection closed",
            422,
        ),
        (
            "No ED25519 host key is known for [box]:23 and you have requested strict checking.\nHost key verification failed.",
            422,
        ),
        ("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@", 422),
        ("user@host: Permission denied (password).", 422),
        # The login shell prints output, which breaks the SFTP protocol
        # (dashboard 231181a75000f29f).
        (
            "Received message too long 1970495847\n"
            "Ensure the remote shell produces no output for non-interactive sessions.",
            422,
        ),
        # Wrong host or port: nothing listens there, or it is not SSH
        # (dashboard 06c87184963eec1e, 0950052be6b5027e).
        (
            "ssh: connect to host 10.0.0.87 port 3000: Connection refused\n"
            "Connection closed",
            422,
        ),
        ("Connection closed by 10.0.0.87 port 3000\nConnection closed", 422),
        # The host cannot be reached or named (dashboard 7a5765b1868588e1).
        (
            "ssh: connect to host grid port 22: No route to host\nConnection closed",
            422,
        ),
        ("ssh: connect to host h port 22: Connection timed out", 422),
        ("ssh: connect to host h port 22: Network is unreachable", 422),
        (
            "Connection timed out during banner exchange\n"
            "Connection to 192.0.2.1 port 8022 timed out",
            422,
        ),
        ("ssh: Could not resolve hostname grid: Name or service not known", 422),
        # The same words in a missing remote path are not a transport failure.
        (
            'remote readdir("/backups/connection timed out"): No such file or directory',
            404,
        ),
        ('remote readdir("/no route to host"): Failure', 500),
        ('remote readdir("/x"): Permission denied', 500),
        ('remote readdir("/x"): Failure', 500),
        # A remote path that is not there, in sftp's own words, is a 404 ...
        ("stat remote: No such file or directory", 404),
        ('Couldn\'t stat remote file "/backups/new": No such file or directory', 404),
        ('remote mkdir "/a/b": No such file or directory', 404),
        ('remote readdir("/x"): No such file or directory', 404),
        ("stat: cannot statx '/x': No such file or directory", 404),
        ("mkdir: cannot create directory '/a/b': No such file or directory", 404),
        ("realpath /backups/TrueNas: No such file", 404),
        # ... the same words about anything else are not, and a refusal wins.
        ("bash: /usr/lib/sftp-server: No such file or directory", 500),
        ("Connection reset: No such file or directory", 500),
        (
            "user@host: Permission denied (publickey).\n"
            "stat remote: No such file or directory",
            422,
        ),
        (None, 500),
    ],
)
def test_ssh_refusals_are_user_correctable_not_server_errors(stderr, status):
    from app.api.filesystem import _ssh_failure_status

    assert _ssh_failure_status(stderr) == status
