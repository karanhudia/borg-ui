"""
Unit tests for SSH keys API endpoints
"""

from datetime import datetime
import pytest
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio
import subprocess

from pydantic import ValidationError

from app.core.security import encrypt_secret
from app.api import ssh_keys as ssh_keys_api
from app.api.ssh_keys import (
    SSHConnectionCreate,
    SSHConnectionTest,
    SSHConnectionUpdate,
    SSHQuickSetup,
)
from app.database.models import SSHConnection, SSHKey


@pytest.mark.unit
class TestSSHKeysEndpoints:
    """Test SSH keys API endpoints"""

    def test_list_ssh_keys_empty(self, test_client: TestClient, admin_headers):
        """Test listing SSH keys when none exist"""
        response = test_client.get("/api/ssh-keys/", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert data == {"success": True, "ssh_keys": []}

    def test_list_ssh_keys_unauthorized(self, test_client: TestClient):
        """Test listing SSH keys without authentication"""
        response = test_client.get("/api/ssh-keys/")

        assert response.status_code == 401

    def test_generate_ssh_key_missing_fields(
        self, test_client: TestClient, admin_headers
    ):
        """Test generating SSH key with missing fields"""
        response = test_client.post(
            "/api/ssh-keys/generate", json={}, headers=admin_headers
        )

        assert response.status_code == 422  # Validation error

    def test_generate_ssh_key_invalid_type(
        self, test_client: TestClient, admin_headers
    ):
        """Test generating SSH key with invalid key type"""
        response = test_client.post(
            "/api/ssh-keys/generate",
            json={"name": "test-key", "key_type": "invalid-type"},
            headers=admin_headers,
        )

        assert response.status_code == 400

    def test_upload_ssh_key_missing_fields(
        self, test_client: TestClient, admin_headers
    ):
        """Test uploading SSH key with missing fields"""
        response = test_client.post(
            "/api/ssh-keys/upload", json={}, headers=admin_headers
        )

        assert response.status_code == 405

    def test_get_ssh_key_nonexistent(self, test_client: TestClient, admin_headers):
        """Test getting non-existent SSH key"""
        response = test_client.get(
            "/api/ssh-keys/nonexistent-key", headers=admin_headers
        )

        assert response.status_code == 422

    def test_delete_ssh_key_nonexistent(self, test_client: TestClient, admin_headers):
        """Test deleting non-existent SSH key"""
        response = test_client.delete(
            "/api/ssh-keys/nonexistent-key", headers=admin_headers
        )

        assert response.status_code == 422

    def test_get_ssh_public_key_nonexistent(
        self, test_client: TestClient, admin_headers
    ):
        """Test getting public key for non-existent SSH key"""
        response = test_client.get(
            "/api/ssh-keys/nonexistent-key/public", headers=admin_headers
        )

        assert response.status_code == 404

    def test_test_ssh_connection_invalid(self, test_client: TestClient, admin_headers):
        """Test SSH connection with invalid parameters"""
        response = test_client.post(
            "/api/ssh-keys/test-connection",
            json={"host": "invalid-host", "key_name": "nonexistent-key"},
            headers=admin_headers,
        )

        assert response.status_code == 405

    def test_import_ssh_key_missing_path(self, test_client: TestClient, admin_headers):
        """Test importing SSH key without providing private key path"""
        response = test_client.post(
            "/api/ssh-keys/import", json={"name": "imported-key"}, headers=admin_headers
        )

        assert response.status_code == 422  # Validation error

    def test_import_ssh_key_nonexistent_file(
        self, test_client: TestClient, admin_headers
    ):
        """Test importing SSH key with non-existent file path"""
        response = test_client.post(
            "/api/ssh-keys/import",
            json={
                "name": "imported-key",
                "private_key_path": "/nonexistent/path/id_rsa",
            },
            headers=admin_headers,
        )

        assert response.status_code == 404

    def test_import_ssh_key_unreadable_file_is_not_a_server_fault(
        self, test_client: TestClient, admin_headers, tmp_path
    ):
        # A key file the server cannot read (wrong owner, a directory, not
        # text) is for the user to fix (dashboard 4be72cd8f7afd98a). A
        # directory stands in: it fails the same way for every user, root too.
        response = test_client.post(
            "/api/ssh-keys/import",
            json={"name": "imported-key", "private_key_path": str(tmp_path)},
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.ssh.failedReadPrivateKey"
        )

    def test_test_existing_connection_nonexistent(
        self, test_client: TestClient, admin_headers
    ):
        """Test testing non-existent connection"""
        response = test_client.post(
            "/api/ssh-keys/connections/999999/test", headers=admin_headers
        )

        assert response.status_code == 404

    def test_quick_setup_with_a_taken_name_is_refused_before_generating(
        self, test_client: TestClient, admin_headers, test_db
    ):
        test_db.add(
            SSHKey(
                name="taken",
                public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test",
                private_key=encrypt_secret("key"),
                is_active=True,
            )
        )
        test_db.commit()

        with patch(
            "app.api.ssh_keys.generate_ssh_key_pair", new_callable=AsyncMock
        ) as generate:
            response = test_client.post(
                "/api/ssh-keys/quick-setup",
                json={"name": "taken", "skip_deployment": True},
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.ssh.keyNameAlreadyExists"
        )
        generate.assert_not_called()

    def test_quick_setup_losing_a_name_race_is_refused(
        self, test_client: TestClient, admin_headers, test_db
    ):
        async def generate_while_another_request_takes_the_name(key_type):
            test_db.add(
                SSHKey(
                    name="raced",
                    public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest a@b",
                    private_key=encrypt_secret("key"),
                    is_active=True,
                )
            )
            test_db.commit()
            return {
                "success": True,
                "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIother c@d",
                "private_key": "private",
            }

        with patch(
            "app.api.ssh_keys.generate_ssh_key_pair",
            side_effect=generate_while_another_request_takes_the_name,
        ):
            response = test_client.post(
                "/api/ssh-keys/quick-setup",
                json={"name": "raced", "skip_deployment": True},
                headers=admin_headers,
            )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.ssh.keyNameAlreadyExists"
        )

    def test_test_existing_connection_unauthorized(self, test_client: TestClient):
        """Test testing connection without authentication"""
        response = test_client.post("/api/ssh-keys/connections/1/test")

        assert response.status_code == 401

    def test_connection_test_dns_failure_stores_diagnostic_details(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """DNS failures should be returned and stored with the original stderr details."""
        from app.core.security import encrypt_secret

        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        ssh_key = SSHKey(
            name="DNS failure key",
            public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test",
            private_key=encrypt_secret(fake_private_key),
            is_active=True,
        )
        test_db.add(ssh_key)
        test_db.commit()
        test_db.refresh(ssh_key)

        dns_stderr = (
            b"ssh: Could not resolve hostname missing.example: "
            b"Name or service not known\r\n"
        )

        async def mock_subprocess(*cmd, **kwargs):
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", dns_stderr))
            mock_process.returncode = 255
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            response = test_client.post(
                f"/api/ssh-keys/{ssh_key.id}/test-connection",
                json={"host": "missing.example", "username": "backup", "port": 22},
                headers=admin_headers,
            )

        assert response.status_code == 200
        data = response.json()
        error_message = data["connection"]["error_message"]

        assert data["success"] is False
        assert data["connection"]["status"] == "failed"
        assert "Host did not resolve: missing.example" in error_message
        assert "saved host value" in error_message
        assert dns_stderr.decode().strip() in error_message

        stored_connection = (
            test_db.query(SSHConnection)
            .filter(
                SSHConnection.ssh_key_id == ssh_key.id,
                SSHConnection.host == "missing.example",
                SSHConnection.username == "backup",
                SSHConnection.port == 22,
            )
            .one()
        )
        assert stored_connection.error_message == error_message

        list_response = test_client.get(
            "/api/ssh-keys/connections", headers=admin_headers
        )
        assert list_response.status_code == 200
        listed_connection = next(
            connection
            for connection in list_response.json()["connections"]
            if connection["id"] == stored_connection.id
        )
        assert listed_connection["error_message"] == error_message

    def test_connection_test_restricted_shell_counts_as_connected(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A forced-command key refuses `pwd` but authenticated: that is connected."""
        from app.core.security import encrypt_secret

        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        ssh_key = SSHKey(
            name="Restricted key",
            public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test",
            private_key=encrypt_secret(fake_private_key),
            is_active=True,
        )
        test_db.add(ssh_key)
        test_db.commit()
        test_db.refresh(ssh_key)

        seen_kwargs: dict = {}

        async def mock_subprocess(*cmd, **kwargs):
            seen_kwargs.update(kwargs)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(
                return_value=(b"", b"Only borg serve is permitted\n")
            )
            mock_process.returncode = 64
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            response = test_client.post(
                f"/api/ssh-keys/{ssh_key.id}/test-connection",
                json={"host": "repo.example", "username": "borg", "port": 22},
                headers=admin_headers,
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["message"] == "backend.success.ssh.connectionTestSuccessRestricted"
        assert data["connection"]["status"] == "connected"
        assert data["connection"]["error_message"] is None
        assert data["connection"]["shell_restricted"] is True
        # borg serve would block on an open stdin
        assert seen_kwargs["stdin"] == asyncio.subprocess.DEVNULL

        stored = (
            test_db.query(SSHConnection)
            .filter(SSHConnection.id == data["connection"]["id"])
            .one()
        )
        assert stored.shell_restricted is True

        listed = test_client.get("/api/ssh-keys/connections", headers=admin_headers)
        assert listed.status_code == 200
        assert (
            next(c for c in listed.json()["connections"] if c["id"] == stored.id)[
                "shell_restricted"
            ]
            is True
        )

    def test_connection_diagnostics_latency_marks_restricted_shell(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        _, connection = self._create_diagnostics_connection(test_db)

        async def fake_run_ssh_process(cmd, timeout_seconds):
            if "-W" in cmd:
                return 0, b"", b""
            if cmd[-1].startswith("dd if=/dev/zero"):
                return 0, b"x" * 131072, b""
            return 1, b"", b"Only borg serve is permitted\n"

        monkeypatch.setattr(
            ssh_keys_api, "_run_ssh_process", fake_run_ssh_process, raising=False
        )
        self._patch_monotonic(monkeypatch, [10.0, 10.0, 10.0, 10.025])

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/diagnostics",
            json={"timeout_seconds": 4},
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["session"]["status"] == "success"
        assert data["session"]["restricted"] is True

    def test_restricted_result_clears_cached_storage(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Storage numbers collected before the key was locked down cannot be
        refreshed any more, so a restricted result drops them."""
        _, connection = self._create_diagnostics_connection(test_db)
        connection.storage_total = 1000
        connection.storage_used = 400
        connection.storage_available = 600
        connection.storage_percent_used = 40.0
        connection.last_storage_check = datetime.utcnow()
        test_db.commit()

        async def mock_subprocess(*cmd, **kwargs):
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", b"denied\n"))
            mock_process.returncode = 1
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            response = test_client.post(
                f"/api/ssh-keys/connections/{connection.id}/test",
                headers=admin_headers,
            )

        assert response.status_code == 200
        assert response.json()["success"] is True
        test_db.refresh(connection)
        assert connection.shell_restricted is True
        assert connection.storage_total is None
        assert connection.storage_used is None
        assert connection.storage_available is None
        assert connection.storage_percent_used is None
        assert connection.last_storage_check is None

    def _create_diagnostics_connection(self, test_db):
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        ssh_key = SSHKey(
            name="System SSH Key",
            public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test",
            private_key=encrypt_secret(fake_private_key),
            is_system_key=True,
            is_active=True,
        )
        test_db.add(ssh_key)
        test_db.commit()
        test_db.refresh(ssh_key)

        connection = SSHConnection(
            ssh_key_id=ssh_key.id,
            host="backup.example.com",
            username="borg",
            port=2222,
            status="connected",
            default_path="/srv",
            mount_point="backup-box",
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)
        return ssh_key, connection

    def _patch_monotonic(self, monkeypatch, values: list[float]):
        sequence = iter(values)
        last_value = 0.0

        def fake_monotonic():
            nonlocal last_value
            try:
                last_value = next(sequence)
            except StopIteration:
                last_value += 0.001
            return last_value

        monkeypatch.setattr(ssh_keys_api, "_monotonic", fake_monotonic, raising=False)

    def test_connection_diagnostics_returns_latency_tcp_and_throughput(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        _, connection = self._create_diagnostics_connection(test_db)
        commands: list[list[str]] = []

        async def fake_run_ssh_process(cmd, timeout_seconds):
            commands.append(cmd)
            if "-W" in cmd:
                return 0, b"", b""
            if cmd[-1].startswith("dd if=/dev/zero"):
                return 0, b"x" * 131072, b""
            return 0, b"/srv\n", b""

        monkeypatch.setattr(
            ssh_keys_api, "_run_ssh_process", fake_run_ssh_process, raising=False
        )
        self._patch_monotonic(
            monkeypatch,
            [10.0, 10.0, 10.0, 10.025, 10.026, 10.026, 10.03, 10.031, 10.031, 10.281],
        )

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/diagnostics",
            json={
                "target": {
                    "host": "postgres.internal",
                    "port": 5432,
                    "timeout_seconds": 3,
                },
                "timeout_seconds": 4,
                "speed_probe_bytes": 131072,
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["connection"]["host"] == "backup.example.com"
        assert data["session"] == {
            "status": "success",
            "elapsed_ms": 25,
            "output": "/srv",
        }
        assert data["latency"] == {"status": "success", "elapsed_ms": 25}
        assert data["tcp"] == {
            "target": {
                "host": "postgres.internal",
                "port": 5432,
                "timeout_seconds": 3.0,
            },
            "status": "success",
            "elapsed_ms": 4,
        }
        assert data["throughput"] == {
            "status": "success",
            "direction": "download",
            "probe_size_bytes": 131072,
            "bytes_transferred": 131072,
            "elapsed_ms": 250,
            "mbps": 0.5,
        }
        assert any("-W" in cmd for cmd in commands)
        assert any(cmd[-1].startswith("dd if=/dev/zero") for cmd in commands)

    def test_connection_diagnostics_keeps_failed_tcp_as_partial_result(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        _, connection = self._create_diagnostics_connection(test_db)

        async def fake_run_ssh_process(cmd, timeout_seconds):
            if "-W" in cmd:
                return (
                    255,
                    b"",
                    b"channel 0: open failed: connect failed: Connection refused",
                )
            if cmd[-1].startswith("dd if=/dev/zero"):
                return 0, b"x" * 65536, b""
            return 0, b"/srv\n", b""

        monkeypatch.setattr(
            ssh_keys_api, "_run_ssh_process", fake_run_ssh_process, raising=False
        )
        self._patch_monotonic(
            monkeypatch,
            [10.0, 10.0, 10.0, 10.01, 10.011, 10.011, 10.017, 10.018, 10.018, 10.118],
        )

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/diagnostics",
            json={
                "target": {
                    "host": "postgres.internal",
                    "port": 5432,
                    "timeout_seconds": 3,
                }
            },
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["session"]["status"] == "success"
        assert data["tcp"]["status"] == "failed"
        assert data["tcp"]["elapsed_ms"] == 6
        assert data["tcp"]["error"] == "connection_refused"
        assert "Connection refused" in data["tcp"]["message"]
        assert data["throughput"]["status"] == "success"

    def test_connection_diagnostics_reports_session_timeout(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        _, connection = self._create_diagnostics_connection(test_db)

        async def fake_run_ssh_process(cmd, timeout_seconds):
            raise asyncio.TimeoutError

        monkeypatch.setattr(
            ssh_keys_api, "_run_ssh_process", fake_run_ssh_process, raising=False
        )
        self._patch_monotonic(monkeypatch, [10.0, 10.0, 10.0, 15.0])

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/diagnostics",
            json={},
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["session"] == {
            "status": "timeout",
            "elapsed_ms": 5000,
            "error": "timeout",
            "message": "SSH diagnostic command timed out",
        }
        assert data["latency"]["status"] == "timeout"
        assert data["tcp"] is None
        assert data["throughput"] is None

    def test_connection_diagnostics_stops_when_timeout_budget_is_exhausted(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        _, connection = self._create_diagnostics_connection(test_db)
        commands: list[list[str]] = []

        async def fake_run_ssh_process(cmd, timeout_seconds):
            commands.append(cmd)
            return 0, b"/srv\n", b""

        monkeypatch.setattr(
            ssh_keys_api, "_run_ssh_process", fake_run_ssh_process, raising=False
        )
        self._patch_monotonic(monkeypatch, [10.0, 10.0, 10.0, 14.0, 14.0])

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/diagnostics",
            json={"timeout_seconds": 4, "speed_probe_bytes": 131072},
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["session"]["status"] == "success"
        assert data["session"]["elapsed_ms"] == 4000
        assert data["throughput"] == {
            "status": "timeout",
            "direction": "download",
            "probe_size_bytes": 131072,
            "elapsed_ms": 4000,
            "error": "timeout",
            "message": "SSH diagnostics timeout budget exhausted before speed probe started",
        }
        assert len(commands) == 1
        assert not any(cmd[-1].startswith("dd if=/dev/zero") for cmd in commands)

    @pytest.mark.parametrize(
        "payload",
        [
            {"target": {"host": "", "port": 5432, "timeout_seconds": 3}},
            {"target": {"host": "bad host", "port": 5432, "timeout_seconds": 3}},
            {"target": {"host": "postgres.internal", "port": 0, "timeout_seconds": 3}},
            {
                "target": {
                    "host": "postgres.internal",
                    "port": 5432,
                    "timeout_seconds": 0,
                }
            },
            {"timeout_seconds": 0},
            {"speed_probe_bytes": 1024},
            {"speed_probe_bytes": 10485760},
        ],
    )
    def test_connection_diagnostics_rejects_invalid_inputs(
        self, test_client: TestClient, admin_headers, test_db, payload
    ):
        _, connection = self._create_diagnostics_connection(test_db)

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/diagnostics",
            json=payload,
            headers=admin_headers,
        )

        assert response.status_code == 422

    def test_connection_diagnostics_missing_connection(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.post(
            "/api/ssh-keys/connections/999999/diagnostics",
            json={},
            headers=admin_headers,
        )

        assert response.status_code == 404


@pytest.mark.unit
class TestExtraSSHKeys:
    def test_create_ssh_key_derives_public_key_from_private_key(
        self, test_client: TestClient, admin_headers, test_db, tmp_path
    ):
        key_path = tmp_path / "key"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(key_path)],
            check=True,
        )

        response = test_client.post(
            "/api/ssh-keys",
            json={"name": "borgbase-sftp", "private_key": key_path.read_text()},
            headers=admin_headers,
        )

        assert response.status_code == 200, response.json()
        created = response.json()["ssh_key"]
        assert created["key_type"] == "ed25519"
        assert (
            created["public_key"].split()[:2]
            == (tmp_path / "key.pub").read_text().split()[:2]
        )

    def test_create_ssh_key_rejects_unreadable_private_key(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.post(
            "/api/ssh-keys",
            json={"name": "broken", "private_key": "not a key"},
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.ssh.invalidPrivateKeyFormat"
        )

    def test_delete_extra_key_keeps_system_key_files(
        self, test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(ssh_keys_api.settings, "ssh_home_dir", str(tmp_path))
        system_file = tmp_path / "id_ed25519"
        system_file.write_text("system key")
        extra = SSHKey(
            name="extra",
            key_type="ed25519",
            public_key="ssh-ed25519 AAAA",
            private_key="x",
        )
        test_db.add(extra)
        test_db.commit()

        response = test_client.delete(
            f"/api/ssh-keys/{extra.id}", headers=admin_headers
        )

        assert response.status_code == 200, response.json()
        assert system_file.exists()

    def test_delete_key_removes_its_deployed_key_files(
        self, test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
    ):
        keys_dir = tmp_path / "ssh_keys"
        keys_dir.mkdir()
        monkeypatch.setattr(ssh_keys_api.settings, "ssh_keys_dir", str(keys_dir))
        monkeypatch.setattr(ssh_keys_api.settings, "ssh_home_dir", str(tmp_path))
        extra = SSHKey(
            name="extra",
            key_type="ed25519",
            public_key="ssh-ed25519 AAAA",
            private_key="x",
        )
        test_db.add(extra)
        test_db.commit()
        # Deploy writes one private and .pub pair per host and username.
        deployed = [
            keys_dir / f"key_{extra.id}_aaaa1111",
            keys_dir / f"key_{extra.id}_bbbb2222",
        ]
        for path in deployed:
            path.write_text("private")
            path.with_name(path.name + ".pub").write_text("public")
        other = keys_dir / f"key_{extra.id}0_cccc3333"
        other.write_text("another key")

        response = test_client.delete(
            f"/api/ssh-keys/{extra.id}", headers=admin_headers
        )

        assert response.status_code == 200, response.json()
        assert sorted(p.name for p in keys_dir.iterdir()) == [other.name]


class TestRunDfCommand:
    """Test _run_df_command helper function"""

    @pytest.fixture
    def mock_connection(self):
        """Create a mock SSH connection"""
        conn = MagicMock()
        conn.id = 1
        conn.host = "test-server.com"
        conn.username = "testuser"
        conn.port = 22
        conn.default_path = "/home"
        return conn

    @pytest.mark.asyncio
    async def test_english_df_output(self, mock_connection):
        """Test parsing standard English df output"""
        from app.api.ssh_keys import _run_df_command

        english_output = """Filesystem     1K-blocks      Used Available Use% Mounted on
/dev/sda1      102400000  51200000  51200000  50% /home"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(
            return_value=(english_output.encode(), b"")
        )

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(english_output.encode(), b"")):
                mock_process.communicate = AsyncMock(
                    return_value=(english_output.encode(), b"")
                )
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        assert result is not None
        assert result["total"] == 102400000 * 1024
        assert result["used"] == 51200000 * 1024
        assert result["available"] == 51200000 * 1024
        assert result["percent_used"] == 50.0
        assert result["filesystem"] == "/dev/sda1"
        assert result["mount_point"] == "/home"

    @pytest.mark.asyncio
    async def test_german_df_output(self, mock_connection):
        """Test parsing German df output (Dateisystem instead of Filesystem)"""
        from app.api.ssh_keys import _run_df_command

        german_output = """Dateisystem    1K-Blöcke   Benutzt Verfügbar Verw% Eingehängt auf
/dev/sda1      102400000  81920000  20480000  80% /home"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(german_output.encode(), b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(german_output.encode(), b"")):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=False
                )

        assert result is not None
        assert result["total"] == 102400000 * 1024
        assert result["used"] == 81920000 * 1024
        assert result["available"] == 20480000 * 1024
        assert result["percent_used"] == 80.0

    @pytest.mark.asyncio
    async def test_hetzner_storage_box_output(self, mock_connection):
        """Test parsing Hetzner Storage Box df output"""
        from app.api.ssh_keys import _run_df_command

        # Hetzner Storage Box typically shows large numbers for TB storage
        hetzner_output = """Filesystem           1K-blocks       Used  Available Use% Mounted on
u331525-sub1        10485760000 8665169920 1820590080  83% /home"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(
            return_value=(hetzner_output.encode(), b"")
        )

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(hetzner_output.encode(), b"")):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=False
                )

        assert result is not None
        assert result["percent_used"] == 83.0
        # ~10TB total
        assert result["total"] == 10485760000 * 1024

    @pytest.mark.asyncio
    async def test_command_failure_returns_none(self, mock_connection):
        """Test that command failure returns None"""
        from app.api.ssh_keys import _run_df_command

        mock_process = AsyncMock()
        mock_process.returncode = 1  # Command failed
        mock_process.communicate = AsyncMock(return_value=(b"", b"Command not found"))

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(b"", b"Command not found")):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        assert result is None

    @pytest.mark.asyncio
    async def test_empty_output_returns_none(self, mock_connection):
        """Test that empty output returns None"""
        from app.api.ssh_keys import _run_df_command

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(b"", b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(b"", b"")):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        assert result is None

    @pytest.mark.asyncio
    async def test_header_only_output_returns_none(self, mock_connection):
        """Test that output with only header returns None"""
        from app.api.ssh_keys import _run_df_command

        header_only = """Filesystem     1K-blocks      Used Available Use% Mounted on"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(header_only.encode(), b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(header_only.encode(), b"")):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        assert result is None

    @pytest.mark.asyncio
    async def test_malformed_data_line_returns_none(self, mock_connection):
        """Test that malformed data line returns None"""
        from app.api.ssh_keys import _run_df_command

        malformed_output = """Filesystem     1K-blocks      Used Available Use% Mounted on
/dev/sda1      not_a_number  51200000  51200000  50% /home"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(
            return_value=(malformed_output.encode(), b"")
        )

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch(
                "asyncio.wait_for", return_value=(malformed_output.encode(), b"")
            ):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        # Should skip the malformed line (second column isn't numeric)
        assert result is None

    @pytest.mark.asyncio
    async def test_insufficient_columns_returns_none(self, mock_connection):
        """Test that output with insufficient columns returns None"""
        from app.api.ssh_keys import _run_df_command

        short_output = """Filesystem     1K-blocks
/dev/sda1      102400000"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(short_output.encode(), b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch("asyncio.wait_for", return_value=(short_output.encode(), b"")):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        assert result is None

    @pytest.mark.asyncio
    async def test_multiline_with_multiple_filesystems(self, mock_connection):
        """Test parsing when multiple filesystems are shown - should use first data line"""
        from app.api.ssh_keys import _run_df_command

        multi_fs_output = """Filesystem     1K-blocks      Used Available Use% Mounted on
/dev/sda1      102400000  51200000  51200000  50% /
/dev/sda2      204800000  102400000 102400000  50% /home"""

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(
            return_value=(multi_fs_output.encode(), b"")
        )

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch(
                "asyncio.wait_for", return_value=(multi_fs_output.encode(), b"")
            ):
                result = await _run_df_command(
                    mock_connection, "/tmp/key", "/", use_locale=True
                )

        assert result is not None
        # Should pick the first data line
        assert result["total"] == 102400000 * 1024
        assert result["mount_point"] == "/"

    @pytest.mark.asyncio
    async def test_uses_locale_prefix_when_specified(self, mock_connection):
        """Test that LC_ALL=C is added when use_locale=True"""
        from app.api.ssh_keys import _run_df_command

        captured_cmd = None

        async def capture_subprocess(*args, **kwargs):
            nonlocal captured_cmd
            captured_cmd = args
            mock_proc = AsyncMock()
            mock_proc.returncode = 1
            mock_proc.communicate = AsyncMock(return_value=(b"", b""))
            return mock_proc

        with patch("asyncio.create_subprocess_exec", side_effect=capture_subprocess):
            with patch("asyncio.wait_for", return_value=(b"", b"")):
                await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=True
                )

        assert captured_cmd is not None
        # The last argument should contain LC_ALL=C
        assert "LC_ALL=C" in captured_cmd[-1]

    @pytest.mark.asyncio
    async def test_no_locale_prefix_when_not_specified(self, mock_connection):
        """Test that LC_ALL=C is NOT added when use_locale=False"""
        from app.api.ssh_keys import _run_df_command

        captured_cmd = None

        async def capture_subprocess(*args, **kwargs):
            nonlocal captured_cmd
            captured_cmd = args
            mock_proc = AsyncMock()
            mock_proc.returncode = 1
            mock_proc.communicate = AsyncMock(return_value=(b"", b""))
            return mock_proc

        with patch("asyncio.create_subprocess_exec", side_effect=capture_subprocess):
            with patch("asyncio.wait_for", return_value=(b"", b"")):
                await _run_df_command(
                    mock_connection, "/tmp/key", "/home", use_locale=False
                )

        assert captured_cmd is not None
        # The last argument should NOT contain LC_ALL=C
        assert "LC_ALL=C" not in captured_cmd[-1]
        assert "df -k" in captured_cmd[-1]


@pytest.mark.unit
class TestSSHKeyHelpers:
    def test_format_bytes_formats_units(self):
        assert ssh_keys_api.format_bytes(999) == "999.00 B"
        assert ssh_keys_api.format_bytes(1024) == "1.00 KB"
        assert ssh_keys_api.format_bytes(1024 * 1024) == "1.00 MB"
        assert ssh_keys_api.format_bytes(5 * 1024 * 1024 * 1024) == "5.00 GB"


@pytest.mark.unit
class TestSSHConnectionHostValidation:
    @pytest.mark.parametrize(
        ("raw_host", "expected_host"),
        [
            ("  u123456.your-storagebox.de  ", "u123456.your-storagebox.de"),
            ("\tbackup.example.com\n", "backup.example.com"),
            ("192.0.2.10", "192.0.2.10"),
            ("2001:db8::1", "2001:db8::1"),
        ],
    )
    def test_connection_host_models_normalize_safe_hosts(self, raw_host, expected_host):
        assert (
            SSHConnectionCreate(host=raw_host, username="borg", password="secret").host
            == expected_host
        )
        assert SSHConnectionUpdate(host=raw_host).host == expected_host
        assert SSHConnectionTest(host=raw_host, username="borg").host == expected_host
        assert (
            SSHQuickSetup(
                name="key",
                host=raw_host,
                username="borg",
                password="secret",
            ).host
            == expected_host
        )

    @pytest.mark.parametrize(
        "raw_host",
        [
            "http://host",
            "ssh://user@host",
            "host:23",
            "example.com/path",
            "user@example.com",
            "[example.com]",
            "[2001:db8::1]",
            "[host](https://host)",
            "host name",
            "host\u200bname",
            "",
            "   ",
        ],
    )
    def test_connection_host_models_reject_malformed_hosts(self, raw_host):
        with pytest.raises(ValidationError):
            SSHConnectionCreate(host=raw_host, username="borg", password="secret")
        with pytest.raises(ValidationError):
            SSHConnectionTest(host=raw_host, username="borg")
        with pytest.raises(ValidationError):
            SSHConnectionUpdate(host=raw_host)
        with pytest.raises(ValidationError):
            SSHQuickSetup(
                name="key",
                host=raw_host,
                username="borg",
                password="secret",
            )

    def test_audit_ssh_connection_hosts_reports_suspicious_saved_hosts(
        self, test_client: TestClient, admin_headers, test_db
    ):
        test_db.add_all(
            [
                SSHConnection(
                    host="valid.example.com",
                    username="borg",
                    port=22,
                    status="connected",
                ),
                SSHConnection(
                    host=" u123456.your-storagebox.de ",
                    username="borg",
                    port=22,
                    status="failed",
                ),
                SSHConnection(
                    host="http://bad.example.com",
                    username="borg",
                    port=22,
                    status="failed",
                ),
            ]
        )
        test_db.commit()

        response = test_client.get(
            "/api/ssh-keys/connections/host-audit",
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["summary"] == {
            "total": 3,
            "valid": 1,
            "normalizable": 1,
            "suspicious": 1,
        }
        assert data["normalizable"][0]["host"] == " u123456.your-storagebox.de "
        assert (
            data["normalizable"][0]["normalized_host"] == "u123456.your-storagebox.de"
        )
        assert data["suspicious"][0]["host"] == "http://bad.example.com"

    def test_cleanup_ssh_connection_hosts_dry_run_does_not_modify_saved_hosts(
        self, test_client: TestClient, admin_headers, test_db
    ):
        connection = SSHConnection(
            host=" u123456.your-storagebox.de ",
            username="borg",
            port=22,
            status="failed",
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

        response = test_client.post(
            "/api/ssh-keys/connections/host-cleanup",
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["dry_run"] is True
        assert data["summary"]["cleaned"] == 0
        assert data["summary"]["normalizable"] == 1
        test_db.refresh(connection)
        assert connection.host == " u123456.your-storagebox.de "

    def test_cleanup_ssh_connection_hosts_applies_only_safe_normalizations(
        self, test_client: TestClient, admin_headers, test_db
    ):
        normalizable = SSHConnection(
            host=" u123456.your-storagebox.de ",
            username="borg",
            port=22,
            status="failed",
        )
        suspicious = SSHConnection(
            host="host:23",
            username="borg",
            port=22,
            status="failed",
        )
        test_db.add_all([normalizable, suspicious])
        test_db.commit()
        test_db.refresh(normalizable)
        test_db.refresh(suspicious)

        response = test_client.post(
            "/api/ssh-keys/connections/host-cleanup?dry_run=false",
            headers=admin_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["dry_run"] is False
        assert data["summary"]["cleaned"] == 1
        assert data["summary"]["suspicious"] == 1
        test_db.refresh(normalizable)
        test_db.refresh(suspicious)
        assert normalizable.host == "u123456.your-storagebox.de"
        assert suspicious.host == "host:23"


@pytest.mark.unit
class TestCollectStorageInfo:
    """Test collect_storage_info function with fallback logic"""

    @pytest.fixture
    def mock_connection(self):
        """Create a mock SSH connection"""
        conn = MagicMock()
        conn.id = 1
        conn.host = "test-server.com"
        conn.username = "testuser"
        conn.port = 22
        conn.default_path = "/home"
        return conn

    @pytest.fixture
    def mock_ssh_key(self):
        """Create a mock SSH key with encrypted private key"""
        from cryptography.fernet import Fernet
        import base64
        from app.config import settings

        key = MagicMock()
        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        key.private_key = cipher.encrypt(b"fake-private-key\n").decode()
        return key

    @pytest.mark.asyncio
    async def test_success_on_first_attempt_with_locale(
        self, mock_connection, mock_ssh_key
    ):
        """Test successful storage collection on first attempt (with LC_ALL=C)"""
        from app.api.ssh_keys import collect_storage_info

        english_output = """Filesystem     1K-blocks      Used Available Use% Mounted on
/dev/sda1      102400000  51200000  51200000  50% /home"""

        call_count = 0

        async def mock_run_df(conn, key_file, path, use_locale):
            nonlocal call_count
            call_count += 1
            if use_locale:  # First call with LC_ALL=C
                return {
                    "total": 102400000 * 1024,
                    "used": 51200000 * 1024,
                    "available": 51200000 * 1024,
                    "percent_used": 50.0,
                    "filesystem": "/dev/sda1",
                    "mount_point": "/home",
                }
            return None

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            result = await collect_storage_info(
                                mock_connection, mock_ssh_key
                            )

        assert result is not None
        assert result["percent_used"] == 50.0
        assert call_count == 1  # Should succeed on first attempt

    @pytest.mark.asyncio
    async def test_fallback_to_plain_df_for_restricted_shell(
        self, mock_connection, mock_ssh_key
    ):
        """Test fallback to plain df when LC_ALL=C fails (restricted shell like Hetzner)"""
        from app.api.ssh_keys import collect_storage_info

        call_count = 0

        async def mock_run_df(conn, key_file, path, use_locale):
            nonlocal call_count
            call_count += 1
            if use_locale:  # First call with LC_ALL=C fails
                return None
            else:  # Second call without locale succeeds
                return {
                    "total": 10485760000 * 1024,
                    "used": 8665169920 * 1024,
                    "available": 1820590080 * 1024,
                    "percent_used": 83.0,
                    "filesystem": "u331525-sub1",
                    "mount_point": "/home",
                }

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            result = await collect_storage_info(
                                mock_connection, mock_ssh_key
                            )

        assert result is not None
        assert result["percent_used"] == 83.0
        assert call_count == 2  # Should have tried twice

    @pytest.mark.asyncio
    async def test_both_attempts_fail_returns_none(self, mock_connection, mock_ssh_key):
        """Test that None is returned when both attempts fail"""
        from app.api.ssh_keys import collect_storage_info

        call_count = 0

        async def mock_run_df(conn, key_file, path, use_locale):
            nonlocal call_count
            call_count += 1
            return None  # Both attempts fail

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            result = await collect_storage_info(
                                mock_connection, mock_ssh_key
                            )

        assert result is None
        assert call_count == 2  # Should have tried both

    @pytest.mark.asyncio
    async def test_timeout_returns_none(self, mock_connection, mock_ssh_key):
        """Test that timeout returns None gracefully"""
        from app.api.ssh_keys import collect_storage_info

        async def mock_run_df(conn, key_file, path, use_locale):
            raise asyncio.TimeoutError()

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            result = await collect_storage_info(
                                mock_connection, mock_ssh_key
                            )

        assert result is None

    @pytest.mark.asyncio
    async def test_uses_default_path_from_connection(
        self, mock_connection, mock_ssh_key
    ):
        """Test that default_path from connection is used"""
        from app.api.ssh_keys import collect_storage_info

        captured_path = None

        async def mock_run_df(conn, key_file, path, use_locale):
            nonlocal captured_path
            captured_path = path
            return {
                "total": 1024,
                "used": 512,
                "available": 512,
                "percent_used": 50.0,
                "filesystem": "test",
                "mount_point": path,
            }

        mock_connection.default_path = "/custom/path"

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            await collect_storage_info(mock_connection, mock_ssh_key)

        assert captured_path == "/custom/path"

    @pytest.mark.asyncio
    async def test_uses_root_when_no_default_path(self, mock_connection, mock_ssh_key):
        """Test that / is used when no default_path is set"""
        from app.api.ssh_keys import collect_storage_info

        captured_path = None

        async def mock_run_df(conn, key_file, path, use_locale):
            nonlocal captured_path
            captured_path = path
            return {
                "total": 1024,
                "used": 512,
                "available": 512,
                "percent_used": 50.0,
                "filesystem": "test",
                "mount_point": path,
            }

        mock_connection.default_path = None

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            await collect_storage_info(mock_connection, mock_ssh_key)

        assert captured_path == "/"

    @pytest.mark.asyncio
    async def test_cleans_up_temp_key_file(self, mock_connection, mock_ssh_key):
        """Test that temporary key file is cleaned up even on failure"""
        from app.api.ssh_keys import collect_storage_info

        unlink_called = False

        def mock_unlink(path):
            nonlocal unlink_called
            unlink_called = True

        async def mock_run_df(conn, key_file, path, use_locale):
            raise Exception("Simulated error")

        with patch("app.api.ssh_keys._run_df_command", side_effect=mock_run_df):
            with patch("tempfile.NamedTemporaryFile"):
                with patch("os.chmod"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink", side_effect=mock_unlink):
                            result = await collect_storage_info(
                                mock_connection, mock_ssh_key
                            )

        assert unlink_called

    @pytest.mark.asyncio
    async def test_invalid_encrypted_private_key_returns_none(self, mock_connection):
        from app.api.ssh_keys import collect_storage_info

        bad_key = MagicMock()
        bad_key.private_key = "not-a-valid-token"

        result = await collect_storage_info(mock_connection, bad_key)
        assert result is None


@pytest.mark.unit
class TestSSHConnectionDelete:
    """Tests for SSH connection deletion and FK cleanup (issue #305)"""

    def test_delete_connection_nullifies_fk_references(
        self, test_client: TestClient, test_db, admin_headers
    ):
        """Deleting an SSH connection must succeed even when backup_jobs,
        operation details rows, repositories, and scheduled_jobs still
        reference it.
        All FK columns must be NULLed before the DELETE so no constraint fires.
        """
        from app.database.models import (
            SSHConnection,
            Repository,
            ScheduledJob,
        )

        conn = SSHConnection(host="test-host.example.com", username="testuser", port=22)
        test_db.add(conn)
        test_db.commit()
        test_db.refresh(conn)
        conn_id = conn.id

        repo = Repository(
            name="ssh-repo",
            path="/tmp/ssh-repo",
            encryption="none",
            connection_id=conn_id,
            source_ssh_connection_id=conn_id,
        )
        test_db.add(repo)

        scheduled_job = ScheduledJob(
            name="test-schedule",
            cron_expression="0 2 * * *",
            source_ssh_connection_id=conn_id,
        )
        test_db.add(scheduled_job)
        test_db.commit()

        from app.database.models import (
            Operation,
            OperationBackupDetails,
            OperationRestoreDetails,
        )
        from app.services.operations.details import backup_details, restore_details

        backup_op = Operation(
            repository_id=repo.id,
            kind="backup",
            category="backup",
            status="completed",
            trigger="manual",
            priority=0,
            run_id="run-ssh-delete-backup",
        )
        test_db.add(backup_op)
        test_db.flush()
        backup_details(test_db, backup_op).source_ssh_connection_id = conn_id
        restore_op = Operation(
            repository_id=repo.id,
            kind="restore",
            category="restore",
            status="completed",
            trigger="manual",
            priority=0,
            run_id="run-ssh-delete",
        )
        test_db.add(restore_op)
        test_db.flush()
        restore_details(test_db, restore_op).destination_connection_id = conn_id
        test_db.commit()

        repo_id = repo.id
        backup_op_id = backup_op.id
        restore_op_id = restore_op.id
        scheduled_job_id = scheduled_job.id

        response = test_client.delete(
            f"/api/ssh-keys/connections/{conn_id}",
            headers=admin_headers,
        )
        assert response.status_code == 200
        assert response.json().get("success") is True

        test_db.expire_all()

        assert (
            test_db.query(SSHConnection).filter(SSHConnection.id == conn_id).first()
            is None
        )

        repo_after = test_db.query(Repository).filter(Repository.id == repo_id).first()
        assert repo_after is not None
        assert repo_after.connection_id is None
        assert repo_after.source_ssh_connection_id is None

        backup_after = test_db.get(OperationBackupDetails, backup_op_id)
        assert backup_after is not None
        assert backup_after.source_ssh_connection_id is None

        details_after = test_db.get(OperationRestoreDetails, restore_op_id)
        assert details_after is not None
        assert details_after.destination_connection_id is None

        scheduled_after = (
            test_db.query(ScheduledJob)
            .filter(ScheduledJob.id == scheduled_job_id)
            .first()
        )
        assert scheduled_after is not None
        assert scheduled_after.source_ssh_connection_id is None

    def test_delete_connection_used_by_backup_plan_is_refused(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A plan's source connection can't be nulled out; refuse and name the plan"""
        from app.database.models import BackupPlan

        conn = SSHConnection(host="plan-src.example", username="root", port=22)
        test_db.add(conn)
        test_db.flush()
        test_db.add(
            BackupPlan(
                name="nightly-nas",
                source_type="remote",
                source_ssh_connection_id=conn.id,
                source_directories='["/srv"]',
            )
        )
        test_db.commit()

        response = test_client.delete(
            f"/api/ssh-keys/connections/{conn.id}", headers=admin_headers
        )

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["key"] == "backend.errors.ssh.sshConnectionUsedByBackupPlans"
        assert detail["params"]["plans"] == "nightly-nas"
        test_db.expire_all()
        assert test_db.get(SSHConnection, conn.id) is not None

    def test_delete_connection_not_found(self, test_client: TestClient, admin_headers):
        """Deleting a non-existent connection returns 404"""
        response = test_client.delete(
            "/api/ssh-keys/connections/999999",
            headers=admin_headers,
        )
        assert response.status_code == 404

    def test_delete_connection_unauthorized(self, test_client: TestClient):
        """Deleting a connection without authentication is rejected"""
        response = test_client.delete("/api/ssh-keys/connections/1")
        assert response.status_code == 401


@pytest.mark.unit
class TestSSHKeyStorageAndHelpers:
    def test_get_system_key_empty_returns_exists_false(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.get("/api/ssh-keys/system-key", headers=admin_headers)

        assert response.status_code == 200
        assert response.json() == {"success": True, "exists": False, "ssh_key": None}

    def test_get_connections_formats_storage_information(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        key = SSHKey(
            name="system-key",
            public_key="ssh-rsa AAA",
            private_key="encrypted",
            key_type="rsa",
            is_system_key=True,
            is_active=True,
        )
        connection = SSHConnection(
            ssh_key=key,
            host="storage.example.com",
            username="borg",
            port=22,
            status="connected",
            storage_total=1536,
            storage_used=1024,
            storage_available=512,
            storage_percent_used=66.7,
            last_storage_check=datetime(2024, 1, 2, 3, 4, 5),
            last_test=datetime(2024, 1, 2, 4, 5, 6),
            last_success=datetime(2024, 1, 2, 4, 6, 7),
        )
        test_db.add_all([key, connection])
        test_db.commit()

        response = test_client.get("/api/ssh-keys/connections", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert len(data["connections"]) == 1
        storage = data["connections"][0]["storage"]
        assert storage["total"] == 1536
        assert storage["total_formatted"] == "1.50 KB"
        assert storage["used_formatted"] == "1.00 KB"
        assert storage["available_formatted"] == "512.00 B"
        assert storage["last_check"].startswith("2024-01-02")

    def test_refresh_storage_links_system_key_and_updates_connection(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        system_key = SSHKey(
            name="system-key",
            public_key="ssh-rsa AAA",
            private_key="encrypted",
            key_type="rsa",
            is_system_key=True,
            is_active=True,
        )
        connection = SSHConnection(
            host="storage.example.com",
            username="borg",
            port=22,
            status="connected",
        )
        test_db.add_all([system_key, connection])
        test_db.commit()
        test_db.refresh(system_key)
        test_db.refresh(connection)

        storage_info = {
            "total": 1536,
            "used": 1024,
            "available": 512,
            "percent_used": 66.7,
        }

        with patch.object(
            ssh_keys_api,
            "collect_storage_info",
            new=AsyncMock(return_value=storage_info),
        ) as mock_collect:
            response = test_client.post(
                f"/api/ssh-keys/connections/{connection.id}/refresh-storage",
                headers=admin_headers,
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["storage"]["total_formatted"] == "1.50 KB"
        assert data["storage"]["used_formatted"] == "1.00 KB"
        assert data["storage"]["available_formatted"] == "512.00 B"
        mock_collect.assert_awaited_once()

        test_db.expire_all()
        refreshed = (
            test_db.query(SSHConnection)
            .filter(SSHConnection.id == connection.id)
            .first()
        )
        assert refreshed.ssh_key_id == system_key.id
        assert refreshed.storage_total == 1536
        assert refreshed.storage_used == 1024
        assert refreshed.storage_available == 512
        assert refreshed.storage_percent_used == 66.7
        assert refreshed.last_storage_check is not None

    def test_refresh_storage_without_system_key_returns_404(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        connection = SSHConnection(
            host="storage.example.com",
            username="borg",
            port=22,
            status="connected",
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/refresh-storage",
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert response.json()["detail"]["key"] == "backend.errors.ssh.noSystemKeyFound"


@pytest.mark.unit
class TestSSHConnectionHostKeyEndpoints:
    """Host-key trust flow: inspect, confirm, forget."""

    ED25519 = (
        "keys.example.com ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIBERERERERERERERERERERERERERERERERERERERERER"
    )
    ROTATED = (
        "keys.example.com ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIBEREREREREREREREREREREREREREREREREREREREREQ"
    )

    def _connection(self, test_db, **overrides):
        connection = SSHConnection(
            host="keys.example.com",
            username="borg",
            port=2222,
            status="connected",
            **overrides,
        )
        test_db.add(connection)
        test_db.commit()
        test_db.refresh(connection)
        return connection

    def test_reports_an_unpinned_connection_as_unknown(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        connection = self._connection(test_db)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(return_value=self.ED25519),
        )

        response = test_client.get(
            f"/api/ssh-keys/connections/{connection.id}/host-key",
            headers=admin_headers,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "unknown"
        assert body["trusted_fingerprint"] is None
        assert body["observed_fingerprint"].startswith("SHA256:")

    def test_reports_a_changed_key(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        connection = self._connection(test_db, known_host_key=self.ED25519)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(return_value=self.ROTATED),
        )

        response = test_client.get(
            f"/api/ssh-keys/connections/{connection.id}/host-key",
            headers=admin_headers,
        )

        assert response.json()["status"] == "changed"

    def test_reports_an_unreachable_host(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        connection = self._connection(test_db, known_host_key=self.ED25519)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(side_effect=ssh_keys_api.HostKeyScanError("timed out")),
        )

        response = test_client.get(
            f"/api/ssh-keys/connections/{connection.id}/host-key",
            headers=admin_headers,
        )

        assert response.json()["status"] == "unreachable"

    def test_trusting_pins_the_confirmed_key(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        connection = self._connection(test_db)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(return_value=self.ED25519),
        )

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/host-key/trust",
            headers=admin_headers,
            json={"key": self.ED25519},
        )

        assert response.status_code == 200
        assert response.json()["status"] == "trusted"
        test_db.refresh(connection)
        assert connection.known_host_key == self.ED25519

    def test_trusting_survives_a_rescan_in_a_different_order(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        """A host offering several key types is the normal case.

        ssh-keyscan prints them in whatever order they answer, so the confirmed
        blob and the fresh scan describe the same keys in a different order.
        Refusing that made trusting impossible against every real multi-key
        host, which is nearly all of them.
        """
        connection = self._connection(test_db)
        rsa = "keys.example.com ssh-rsa AAAAB3NzaC1yc2EiIiIiIiIiIiIiIiIiIiIi"
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(return_value=f"{rsa}\n{self.ED25519}"),
        )

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/host-key/trust",
            headers=admin_headers,
            json={"key": f"{self.ED25519}\n{rsa}"},
        )

        assert response.status_code == 200
        assert response.json()["status"] == "trusted"
        test_db.refresh(connection)
        assert self.ED25519 in connection.known_host_key
        assert rsa in connection.known_host_key

    def test_refuses_to_pin_a_key_that_changed_while_confirming(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        connection = self._connection(test_db)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(return_value=self.ROTATED),
        )

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/host-key/trust",
            headers=admin_headers,
            json={"key": self.ED25519},
        )

        assert response.status_code == 409
        test_db.refresh(connection)
        assert connection.known_host_key is None

    def test_reports_a_host_that_cannot_be_read_when_trusting(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        connection = self._connection(test_db)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(side_effect=ssh_keys_api.HostKeyScanError("refused")),
        )

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/host-key/trust",
            headers=admin_headers,
            json={"key": self.ED25519},
        )

        assert response.status_code == 502
        assert response.json()["detail"]["key"] == (
            "backend.errors.ssh.failedReadHostKey"
        )

    def test_refuses_to_trust_without_a_confirmed_key(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        """An empty body must not mean "pin whatever answers right now"."""
        connection = self._connection(test_db)
        scan = AsyncMock(return_value=self.ED25519)
        monkeypatch.setattr(ssh_keys_api, "scan_host_key_async", scan)

        for body in ({}, {"key": ""}, {"key": None}):
            response = test_client.post(
                f"/api/ssh-keys/connections/{connection.id}/host-key/trust",
                headers=admin_headers,
                json=body,
            )
            assert response.status_code == 422

        scan.assert_not_awaited()
        test_db.refresh(connection)
        assert connection.known_host_key is None

    def test_reports_a_key_that_could_not_be_stored(
        self, test_client: TestClient, admin_headers, test_db, monkeypatch
    ):
        """A failed write must not be reported to the user as verified."""
        connection = self._connection(test_db)
        monkeypatch.setattr(
            ssh_keys_api,
            "scan_host_key_async",
            AsyncMock(return_value=self.ED25519),
        )

        def fail(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(ssh_keys_api, "pin_host_key", fail)

        response = test_client.post(
            f"/api/ssh-keys/connections/{connection.id}/host-key/trust",
            headers=admin_headers,
            json={"key": self.ED25519},
        )

        assert response.status_code == 500
        assert response.json()["detail"]["key"] == (
            "backend.errors.ssh.failedStoreHostKey"
        )

    def test_forgetting_also_stops_silent_pinning(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A connection old enough to pin silently must stop doing so."""
        connection = self._connection(
            test_db,
            known_host_key=self.ED25519,
            host_key_trust_on_first_use=True,
        )

        test_client.delete(
            f"/api/ssh-keys/connections/{connection.id}/host-key",
            headers=admin_headers,
        )

        test_db.refresh(connection)
        assert connection.known_host_key is None
        assert connection.host_key_trust_on_first_use is False

    def test_forgetting_clears_the_pin(
        self, test_client: TestClient, admin_headers, test_db
    ):
        connection = self._connection(test_db, known_host_key=self.ED25519)

        response = test_client.delete(
            f"/api/ssh-keys/connections/{connection.id}/host-key",
            headers=admin_headers,
        )

        assert response.status_code == 200
        assert response.json()["status"] == "unknown"
        test_db.refresh(connection)
        assert connection.known_host_key is None

    def test_the_connection_list_reports_host_key_state(
        self, test_client: TestClient, admin_headers, test_db
    ):
        self._connection(test_db, known_host_key=self.ED25519)

        response = test_client.get("/api/ssh-keys/connections", headers=admin_headers)

        connection = response.json()["connections"][0]
        assert connection["host_key_verified"] is True
        assert connection["host_key_fingerprint"].startswith("SHA256:")

    def test_missing_connection_returns_404(
        self, test_client: TestClient, admin_headers
    ):
        response = test_client.get(
            "/api/ssh-keys/connections/424242/host-key", headers=admin_headers
        )

        assert response.status_code == 404
