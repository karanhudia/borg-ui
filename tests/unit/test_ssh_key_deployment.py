"""
Unit tests for SSH key deployment functionality
"""

import os

import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from app.api.ssh_keys import (
    _is_windows_ssh_banner,
    _ssh_server_banner,
    _windows_install_key_command,
    deploy_ssh_key_with_copy_id,
    test_ssh_key_connection as run_ssh_key_connection_test,
)
from app.database.models import SSHKey
from cryptography.fernet import Fernet
import base64


@pytest.fixture(autouse=True)
def _posix_ssh_server():
    """Report a Linux OpenSSH banner so no test opens a real socket."""
    with patch(
        "app.api.ssh_keys._ssh_server_banner",
        AsyncMock(return_value="SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13"),
    ):
        yield


def _fake_key():
    from app.core.security import encrypt_secret

    key = MagicMock(spec=SSHKey)
    key.id = 1
    key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"
    key.private_key = encrypt_secret(
        "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
    )
    return key


@pytest.mark.unit
class TestWindowsKeyDeployment:
    """Windows OpenSSH has no POSIX shell, and admins read a different file."""

    @pytest.mark.asyncio
    async def test_windows_host_installs_key_with_powershell(self):
        captured = []

        async def fake_exec(*cmd, **kwargs):
            captured.append(cmd)
            proc = AsyncMock()
            proc.communicate = AsyncMock(return_value=(b"", b""))
            proc.returncode = 0
            return proc

        with (
            patch(
                "app.api.ssh_keys._ssh_server_banner",
                AsyncMock(return_value="SSH-2.0-OpenSSH_for_Windows_9.5"),
            ),
            patch(
                "app.api.ssh_keys.asyncio.create_subprocess_exec",
                side_effect=fake_exec,
            ),
        ):
            result = await deploy_ssh_key_with_copy_id(
                _fake_key(), "host.lan", "Micro", "pw", 22, use_sftp_mode=True
            )

        assert result["success"] is True
        assert len(captured) == 1
        cmd = captured[0]
        assert "ssh-copy-id" not in cmd
        assert cmd[:3] == ("sshpass", "-e", "ssh")
        assert "Micro@host.lan" in cmd
        assert "powershell" in cmd
        script = base64.b64decode(cmd[-1]).decode("utf-16-le")
        key_b64 = base64.b64encode(
            b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"
        ).decode()
        assert key_b64 in script
        assert "administrators_authorized_keys" in script
        assert "S-1-5-32-544" in script

    @pytest.mark.asyncio
    async def test_windows_failure_reports_stderr(self):
        async def fake_exec(*cmd, **kwargs):
            proc = AsyncMock()
            proc.communicate = AsyncMock(return_value=(b"", b"Permission denied"))
            proc.returncode = 255
            return proc

        with (
            patch(
                "app.api.ssh_keys._ssh_server_banner",
                AsyncMock(return_value="SSH-2.0-OpenSSH_for_Windows_9.5"),
            ),
            patch(
                "app.api.ssh_keys.asyncio.create_subprocess_exec",
                side_effect=fake_exec,
            ),
        ):
            result = await deploy_ssh_key_with_copy_id(
                _fake_key(), "host.lan", "Micro", "bad", 22
            )

        assert result["success"] is False
        assert "incorrect password" in result["error"]


@pytest.mark.unit
class TestSSHKeyDeployment:
    """Test SSH key deployment with ssh-copy-id"""

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_includes_sftp_flag_when_enabled(self):
        """Test that ssh-copy-id command includes -s flag when use_sftp_mode=True (Hetzner Storage Box)"""
        # Create a mock SSH key
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        # Encrypt a fake private key
        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        # Mock the subprocess to capture the command
        captured_cmd = []

        async def mock_subprocess(*cmd, **kwargs):
            # Store the command list
            captured_cmd.clear()
            captured_cmd.extend(cmd)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"Success", b""))
            mock_process.returncode = 0
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            with patch("app.api.ssh_keys.asyncio.wait_for") as mock_wait:
                mock_wait.return_value = (b"Success", b"")

                result = await deploy_ssh_key_with_copy_id(
                    mock_key,
                    "u331525-sub1.your-storagebox.de",
                    "u331525-sub1",
                    "test_password",
                    23,
                    use_sftp_mode=True,
                )

        # Verify the command includes the -s flag
        assert "-s" in captured_cmd, (
            "ssh-copy-id command should include -s flag when use_sftp_mode=True"
        )
        assert "ssh-copy-id" in captured_cmd, "Should use ssh-copy-id command"
        assert "-p" in captured_cmd, "Should include port flag"
        assert "23" in captured_cmd, "Should use port 23"

        # Verify success
        assert result["success"] == True, "Deployment should succeed"

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_command_structure_with_sftp_mode(self):
        """Test that the full ssh-copy-id command is structured correctly with SFTP mode enabled"""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        captured_cmd = []

        async def mock_subprocess(*cmd, **kwargs):
            # Store the command list
            captured_cmd.clear()
            captured_cmd.extend(cmd)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", b""))
            mock_process.returncode = 0
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            with patch("app.api.ssh_keys.asyncio.wait_for") as mock_wait:
                mock_wait.return_value = (b"", b"")

                result = await deploy_ssh_key_with_copy_id(
                    mock_key,
                    "test.example.com",
                    "testuser",
                    "testpass",
                    22,
                    use_sftp_mode=True,
                )

        # Verify command structure
        assert captured_cmd[0] == "sshpass", "Should start with sshpass"
        assert captured_cmd[1] == "-e", "Should read the password from SSHPASS"
        assert captured_cmd[2] == "ssh-copy-id", "Should call ssh-copy-id"
        assert captured_cmd[3] == "-s", "Should include -s flag when use_sftp_mode=True"
        assert "-i" in captured_cmd, "Should include identity file flag"
        assert "-o" in captured_cmd, "Should include SSH options"
        assert "StrictHostKeyChecking=no" not in captured_cmd, (
            "Should never disable strict host key checking"
        )
        assert "StrictHostKeyChecking=accept-new" in captured_cmd, (
            "Should record the host key on first use"
        )
        assert "testuser@test.example.com" in captured_cmd, "Should include user@host"

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_excludes_sftp_flag_when_disabled(self):
        """Test that ssh-copy-id command does NOT include -s flag when use_sftp_mode=False (Synology NAS)"""
        # Create a mock SSH key
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        # Encrypt a fake private key
        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        # Mock the subprocess to capture the command
        captured_cmd = []

        async def mock_subprocess(*cmd, **kwargs):
            # Store the command list
            captured_cmd.clear()
            captured_cmd.extend(cmd)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"Success", b""))
            mock_process.returncode = 0
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            with patch("app.api.ssh_keys.asyncio.wait_for") as mock_wait:
                mock_wait.return_value = (b"Success", b"")

                result = await deploy_ssh_key_with_copy_id(
                    mock_key,
                    "synology.local",
                    "admin",
                    "test_password",
                    604,
                    use_sftp_mode=False,
                )

        # Verify the command does NOT include the -s flag
        assert "-s" not in captured_cmd, (
            "ssh-copy-id command should NOT include -s flag when use_sftp_mode=False"
        )
        assert "ssh-copy-id" in captured_cmd, "Should use ssh-copy-id command"
        assert "-p" in captured_cmd, "Should include port flag"
        assert "604" in captured_cmd, "Should use port 604"
        assert "-i" in captured_cmd, "Should include identity file flag"

        # Verify success
        assert result["success"] == True, "Deployment should succeed"

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_command_structure_without_sftp_mode(self):
        """Test that the command structure is correct when SFTP mode is disabled"""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        captured_cmd = []

        async def mock_subprocess(*cmd, **kwargs):
            # Store the command list
            captured_cmd.clear()
            captured_cmd.extend(cmd)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", b""))
            mock_process.returncode = 0
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            with patch("app.api.ssh_keys.asyncio.wait_for") as mock_wait:
                mock_wait.return_value = (b"", b"")

                result = await deploy_ssh_key_with_copy_id(
                    mock_key,
                    "synology.local",
                    "admin",
                    "testpass",
                    604,
                    use_sftp_mode=False,
                )

        # Verify command structure without -s flag
        assert captured_cmd[0] == "sshpass", "Should start with sshpass"
        assert captured_cmd[1] == "-e", "Should read the password from SSHPASS"
        assert captured_cmd[2] == "ssh-copy-id", "Should call ssh-copy-id"
        # The 4th element should be -i, not -s
        assert captured_cmd[3] == "-i", (
            "Should have identity flag at position 3 (no -s flag)"
        )
        assert "-s" not in captured_cmd, (
            "Should NOT include -s flag when use_sftp_mode=False"
        )
        assert "-o" in captured_cmd, "Should include SSH options"
        assert "StrictHostKeyChecking=no" not in captured_cmd, (
            "Should never disable strict host key checking"
        )
        assert "StrictHostKeyChecking=accept-new" in captured_cmd, (
            "Should record the host key on first use"
        )
        assert "admin@synology.local" in captured_cmd, "Should include user@host"

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_defaults_to_sftp_mode_enabled(self):
        """Test that SFTP mode defaults to True when not specified (backward compatibility)"""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        captured_cmd = []

        async def mock_subprocess(*cmd, **kwargs):
            # Store the command list
            captured_cmd.clear()
            captured_cmd.extend(cmd)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", b""))
            mock_process.returncode = 0
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            with patch("app.api.ssh_keys.asyncio.wait_for") as mock_wait:
                mock_wait.return_value = (b"", b"")

                # Call without use_sftp_mode parameter to test default
                result = await deploy_ssh_key_with_copy_id(
                    mock_key,
                    "test.example.com",
                    "testuser",
                    "testpass",
                    22,
                    # No use_sftp_mode parameter - should default to True
                )

        # Verify the command includes -s flag by default
        assert "-s" in captured_cmd, (
            "Should include -s flag by default for backward compatibility"
        )
        assert captured_cmd[3] == "-s", (
            "Position 3 should be -s flag when defaulting to True"
        )

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_passes_password_via_env_not_argv(self):
        """The password must never be in argv, where ps and /proc expose it."""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        password = "s3cret-Pa55"
        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(return_value=(b"", b""))
        mock_process.returncode = 0

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_process),
        ) as mock_exec:
            result = await deploy_ssh_key_with_copy_id(
                mock_key, "test.example.com", "testuser", password, 22
            )

        assert result["success"] is True
        argv = mock_exec.call_args.args
        assert argv[:3] == ("sshpass", "-e", "ssh-copy-id")
        assert not any(password in arg for arg in argv)
        env = mock_exec.call_args.kwargs["env"]
        assert env["SSHPASS"] == password
        assert env["PATH"] == os.environ["PATH"]

    @pytest.mark.asyncio
    async def test_deploy_ssh_key_classifies_dns_resolution_failures(self):
        """Deployment DNS failures should direct users to host/DNS/runtime checks."""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        dns_failure = (
            b"ssh: Could not resolve hostname u331525-sub1.your-storagebox.de: "
            b"Name or service not known\n"
        )

        async def mock_subprocess(*cmd, **kwargs):
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", dns_failure))
            mock_process.returncode = 255
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            result = await deploy_ssh_key_with_copy_id(
                mock_key,
                "u331525-sub1.your-storagebox.de",
                "u331525-sub1",
                "test_password",
                23,
            )

        assert result["success"] is False
        assert (
            "Host did not resolve: u331525-sub1.your-storagebox.de" in result["error"]
        )
        assert "saved host value" in result["error"]
        assert "DNS" in result["error"]
        assert "provider sub-account" in result["error"]
        assert "container/runtime DNS" in result["error"]
        assert dns_failure.decode().strip() in result["error"]
        assert "Check SSH server logs" not in result["error"]


@pytest.mark.unit
class TestSSHKeyConnectionTest:
    """Test SSH key-based connection checks."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stderr",
        [
            b"ssh: Could not resolve hostname missing.example: Name or service not known\r\n",
            b"ssh: Could not resolve hostname missing.example: nodename nor servname provided, or not known\r\n",
            b"ssh: Could not resolve hostname missing.example: Temporary failure in name resolution\r\n",
            b"ssh: Could not resolve hostname missing.example: No address associated with hostname\r\n",
            b"ssh: Could not resolve hostname missing.example: getaddrinfo: Name does not resolve\r\n",
        ],
    )
    async def test_connection_test_classifies_dns_resolution_failures(self, stderr):
        """DNS failures should direct users to host/DNS/runtime checks, not SSH server logs."""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        async def mock_subprocess(*cmd, **kwargs):
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", stderr))
            mock_process.returncode = 255
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            result = await run_ssh_key_connection_test(
                mock_key,
                "missing.example",
                "backup",
                22,
            )

        assert result["success"] is False
        assert "Host did not resolve" in result["error"]
        assert "saved host value" in result["error"]
        assert "DNS" in result["error"]
        assert "provider sub-account" in result["error"]
        assert "container/runtime DNS" in result["error"]
        assert stderr.decode().strip() in result["error"]
        assert "Check SSH server configuration and logs" not in result["error"]

    @pytest.mark.asyncio
    async def test_connection_test_forces_single_noninteractive_public_key(self):
        """Connection tests should not fall back to other identities or password prompts."""
        mock_key = MagicMock(spec=SSHKey)
        mock_key.id = 1
        mock_key.public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@test"

        from app.config import settings

        encryption_key = settings.secret_key.encode()[:32]
        cipher = Fernet(base64.urlsafe_b64encode(encryption_key))
        fake_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n"
        mock_key.private_key = cipher.encrypt(fake_private_key.encode()).decode()

        captured_cmd = []
        permission_denied = b"Permission denied (publickey,password).\n"

        async def mock_subprocess(*cmd, **kwargs):
            captured_cmd.clear()
            captured_cmd.extend(cmd)
            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", permission_denied))
            mock_process.returncode = 255
            return mock_process

        with patch(
            "app.api.ssh_keys.asyncio.create_subprocess_exec",
            side_effect=mock_subprocess,
        ):
            result = await run_ssh_key_connection_test(
                mock_key,
                "synology.local",
                "backup",
                22,
            )

        assert result["success"] is False
        assert "SSH key not authorized" in result["error"]
        assert "Host did not resolve" not in result["error"]
        assert "BatchMode=yes" in captured_cmd
        assert "IdentitiesOnly=yes" in captured_cmd
        assert "PreferredAuthentications=publickey" in captured_cmd
        assert "PasswordAuthentication=no" in captured_cmd
        assert "NumberOfPasswordPrompts=0" in captured_cmd


@pytest.mark.unit
class TestSSHServerBanner:
    """Uses the real function: the module import above predates the patch."""

    @pytest.mark.asyncio
    async def test_reads_identification_line(self):
        import asyncio

        async def handle(reader, writer):
            writer.write(b"SSH-2.0-OpenSSH_for_Windows_9.5\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            assert (
                await _ssh_server_banner("127.0.0.1", port)
                == "SSH-2.0-OpenSSH_for_Windows_9.5"
            )

    @pytest.mark.asyncio
    async def test_unreachable_host_returns_empty(self):
        import socket

        # Bind then close to get a port with nothing listening.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        assert await _ssh_server_banner("127.0.0.1", port) == ""

    @pytest.mark.asyncio
    async def test_skips_text_before_identification_line(self):
        import asyncio

        async def handle(reader, writer):
            writer.write(
                b"Welcome\r\nAuthorized use only\r\nSSH-2.0-OpenSSH_for_Windows_9.5\r\n"
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            assert (
                await _ssh_server_banner("127.0.0.1", port)
                == "SSH-2.0-OpenSSH_for_Windows_9.5"
            )


@pytest.mark.unit
@pytest.mark.parametrize(
    "banner, expected",
    [
        ("SSH-2.0-OpenSSH_for_Windows_9.5", True),
        ("SSH-2.0-OpenSSH_for_Windows_8.1 comment", True),
        ("SSH-2.0-OpenSSH_9.6 windows-backup", False),
        ("SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13", False),
        ("", False),
    ],
)
def test_windows_detection_uses_software_identifier(banner, expected):
    assert _is_windows_ssh_banner(banner) is expected


@pytest.mark.unit
def test_windows_script_removes_other_acl_entries():
    script = base64.b64decode(
        _windows_install_key_command("ssh-ed25519 AAAA k")
    ).decode("utf-16-le")
    assert "/remove" in script


@pytest.mark.unit
def test_windows_script_carries_key_as_base64():
    key = "ssh-ed25519 AAAA O\u2019Neil's key"
    script = base64.b64decode(_windows_install_key_command(key)).decode("utf-16-le")
    assert "Neil" not in script
    assert base64.b64encode(key.encode()).decode() in script


@pytest.mark.unit
@pytest.mark.asyncio
async def test_banner_after_twenty_preamble_lines():
    import asyncio

    async def handle(reader, writer):
        writer.write(b"motd\r\n" * 20 + b"SSH-2.0-OpenSSH_for_Windows_9.5\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        assert (
            await _ssh_server_banner("127.0.0.1", port)
            == "SSH-2.0-OpenSSH_for_Windows_9.5"
        )
