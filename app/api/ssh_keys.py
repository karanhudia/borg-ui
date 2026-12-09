from fastapi import APIRouter, Depends, HTTPException, Body
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Optional, Dict, Any
from datetime import datetime
import contextlib
import math
import structlog
import os
import subprocess
import sys
import asyncio
from pathlib import Path
import tempfile
import time

from app.database.database import get_db
from app.database.models import (
    User,
    BackupPlan,
    SSHKey,
    SSHConnection,
    Repository,
    RepositoryStorage,
    OperationBackupDetails,
    OperationRestoreDetails,
    ScheduledJob,
)
from app.core.authorization import authorize_request
from app.services.storage_usage import format_bytes
from app.core.security import get_current_user, encrypt_secret, decrypt_secret
from app.config import settings
from app.utils.ssh_host_keys import (
    HOST_KEY_STATUS_UNKNOWN,
    HostKeyScanError,
    describe_host_key_status,
    forget_known_hosts_file,
    host_key_ssh_opts,
    key_fingerprint,
    pin_host_key,
    scan_host_key_async,
    sort_host_key_lines,
)
from app.utils.datetime_utils import serialize_datetime
from app.utils.ssh_host_validation import (
    normalize_ssh_host,
    normalize_ssh_username,
    ssh_destination,
)
from app.utils.ssh_utils import ssh_key_auth_args, write_ssh_key_to_tempfile
import base64
import hashlib

# Located relative to this package rather than a fixed /app/... path so the
# deploy step also works when the app is installed somewhere else (LXC).
DEPLOY_SSH_KEY_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "deploy_ssh_key.py"
)

logger = structlog.get_logger()
router = APIRouter(tags=["ssh-keys"], dependencies=[Depends(authorize_request)])
SSH_DIAGNOSTICS_DEFAULT_TIMEOUT_SECONDS = 5.0
SSH_DIAGNOSTICS_DEFAULT_TARGET_TIMEOUT_SECONDS = 3.0
SSH_DIAGNOSTICS_DEFAULT_SPEED_PROBE_BYTES = 262_144
SSH_DIAGNOSTICS_BLOCK_SIZE_BYTES = 65_536


# Helper functions
SSH_DNS_RESOLUTION_ERROR_MARKERS = (
    "could not resolve hostname",
    "name or service not known",
    "nodename nor servname provided",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "name does not resolve",
    "non-recoverable failure in name resolution",
    "getaddrinfo",
)


def _is_ssh_dns_resolution_error(error_msg: str) -> bool:
    normalized_error = error_msg.lower()
    return any(
        marker in normalized_error for marker in SSH_DNS_RESOLUTION_ERROR_MARKERS
    )


async def _run_df_command(
    connection: SSHConnection, temp_key_file: str, check_path: str, use_locale: bool
) -> Optional[Dict[str, Any]]:
    """
    Run df command and parse output.
    Returns parsed storage info or None if command fails or output can't be parsed.
    """
    df_command = f"LC_ALL=C df -k {check_path}" if use_locale else f"df -k {check_path}"

    df_cmd = [
        "ssh",
        *ssh_key_auth_args(temp_key_file),
        *host_key_ssh_opts(connection),
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=10",
        "-p",
        str(connection.port),
        "--",
        ssh_destination(connection.username, connection.host),
        df_command,
    ]

    # Closed stdin: a forced `borg serve` key would otherwise hold this open.
    process = await asyncio.create_subprocess_exec(
        *df_cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)

    if process.returncode != 0:
        return None

    output = stdout.decode().strip()
    if not output:
        return None

    # Parse df output - skip header line (works for any language)
    # Format: Filesystem 1K-blocks Used Available Use% Mounted
    # German: Dateisystem 1K-Blöcke Benutzt Verfügbar Verw% Eingehängt
    lines = output.split("\n")
    data_line = None

    for line in lines:
        if not line.strip():
            continue
        # Header line typically has non-numeric second column
        parts = line.split()
        if len(parts) >= 5:
            # Try to parse second column as number - if it works, this is a data line
            try:
                int(parts[1])
                data_line = line
                break
            except ValueError:
                # This is likely a header line, skip it
                continue

    if not data_line:
        return None

    parts = data_line.split()
    if len(parts) >= 5:
        try:
            total_kb = int(parts[1])
            used_kb = int(parts[2])
            available_kb = int(parts[3])
            percent_str = parts[4].rstrip("%")

            return {
                "total": total_kb * 1024,  # Convert to bytes
                "used": used_kb * 1024,
                "available": available_kb * 1024,
                "percent_used": float(percent_str),
                "filesystem": parts[0],
                "mount_point": parts[5] if len(parts) > 5 else check_path,
            }
        except (ValueError, IndexError):
            return None

    return None


async def collect_storage_info(
    connection: SSHConnection, ssh_key: SSHKey
) -> Optional[Dict[str, Any]]:
    """
    Collect storage information for an SSH connection using df command.
    Returns dict with storage info or None if collection fails.

    Tries with LC_ALL=C first for consistent English output, then falls back
    to plain df for restricted shells (like Hetzner Storage Box) that don't
    support environment variable assignment.
    """
    try:
        # Decrypt private key
        private_key = decrypt_secret(ssh_key.private_key)

        if not private_key.endswith("\n"):
            private_key += "\n"

        # Create temporary key file
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write(private_key)
            temp_key_file = f.name

        os.chmod(temp_key_file, 0o600)

        try:
            check_path = connection.default_path or "/"

            # Try with LC_ALL=C first (ensures English output on normal systems)
            result = await _run_df_command(
                connection, temp_key_file, check_path, use_locale=True
            )

            if result:
                return result

            # Fallback: try without locale prefix (for restricted shells like Hetzner)
            # The parser handles non-English output by detecting numeric columns
            result = await _run_df_command(
                connection, temp_key_file, check_path, use_locale=False
            )

            if result:
                return result

            logger.warning(
                "Failed to get remote disk usage", connection_id=connection.id
            )
            return None

        finally:
            # Clean up temporary key file
            if os.path.exists(temp_key_file):
                try:
                    os.unlink(temp_key_file)
                except:
                    pass

    except asyncio.TimeoutError:
        logger.warning("Timeout getting remote disk usage", connection_id=connection.id)
        return None
    except Exception as e:
        logger.error(
            "Failed to collect storage info", connection_id=connection.id, error=str(e)
        )
        return None


# Pydantic models
from pydantic import BaseModel, Field, field_validator


class SSHKeyCreate(BaseModel):
    name: str
    description: Optional[str] = None
    key_type: str = "rsa"  # rsa, ed25519, ecdsa
    # Derived from private_key with ssh-keygen when omitted.
    public_key: Optional[str] = None
    private_key: str


class SSHKeyUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None


class SSHKeyGenerate(BaseModel):
    name: str
    key_type: str = "rsa"
    description: Optional[str] = None
    # False adds an extra key that connections can pick; it is never written to ~/.ssh
    system_key: bool = True


class SSHQuickSetup(BaseModel):
    name: str
    key_type: str = "rsa"
    description: Optional[str] = None
    comment: Optional[str] = None
    host: Optional[str] = None
    username: Optional[str] = None
    port: int = 22
    password: Optional[str] = None
    skip_deployment: bool = False
    use_sftp_mode: bool = Field(
        default=True,
        description="Use SFTP mode for ssh-copy-id (required by Hetzner, disable for Synology/older systems)",
    )

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return normalize_ssh_host(value)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return normalize_ssh_username(value)


class SSHConnectionCreate(BaseModel):
    host: str
    username: str
    port: int = 22
    password: str
    default_path: Optional[str] = None  # Default starting path for SSH browsing
    ssh_path_prefix: Optional[str] = Field(
        default=None,
        description="Path prefix for SSH commands (e.g., /volume1 for Synology). SFTP uses path as-is, SSH prepends this prefix.",
    )
    mount_point: Optional[str] = None  # Logical mount point (e.g., /hetzner)
    use_sftp_mode: bool = Field(
        default=True,
        description="Use SFTP mode for ssh-copy-id (required by Hetzner, disable for Synology/older systems)",
    )

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        return normalize_ssh_host(value)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return normalize_ssh_username(value)


class SSHConnectionTest(BaseModel):
    host: str
    username: str
    port: int = 22

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        return normalize_ssh_host(value)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return normalize_ssh_username(value)


class SSHConnectionUpdate(BaseModel):
    ssh_key_id: Optional[int] = None
    host: Optional[str] = None
    username: Optional[str] = None
    port: Optional[int] = None
    default_path: Optional[str] = None  # Default starting path for SSH browsing
    ssh_path_prefix: Optional[str] = None  # Path prefix for SSH commands
    mount_point: Optional[str] = None  # Logical mount point
    use_sftp_mode: Optional[bool] = None
    use_sudo: Optional[bool] = None

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return normalize_ssh_host(value)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return normalize_ssh_username(value)


class SSHDiagnosticTarget(BaseModel):
    host: str
    port: int = Field(ge=1, le=65535)
    timeout_seconds: float = Field(
        default=SSH_DIAGNOSTICS_DEFAULT_TARGET_TIMEOUT_SECONDS, ge=0.5, le=15.0
    )

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        return normalize_ssh_host(value)


class SSHConnectionDiagnosticsRequest(BaseModel):
    target: Optional[SSHDiagnosticTarget] = None
    timeout_seconds: float = Field(
        default=SSH_DIAGNOSTICS_DEFAULT_TIMEOUT_SECONDS, ge=1.0, le=30.0
    )
    speed_probe_bytes: int = Field(
        default=SSH_DIAGNOSTICS_DEFAULT_SPEED_PROBE_BYTES,
        ge=SSH_DIAGNOSTICS_BLOCK_SIZE_BYTES,
        le=5 * 1024 * 1024,
    )


@router.get("/system-key")
def get_system_key(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get the system SSH key (there can be only one)"""
    try:
        system_key = db.query(SSHKey).filter(SSHKey.is_system_key == True).first()

        if not system_key:
            return {"success": True, "exists": False, "ssh_key": None}

        return {
            "success": True,
            "exists": True,
            "ssh_key": {
                "id": system_key.id,
                "name": system_key.name,
                "description": system_key.description,
                "key_type": system_key.key_type,
                "public_key": system_key.public_key,
                "fingerprint": system_key.fingerprint,
                "is_active": system_key.is_active,
                "created_at": serialize_datetime(system_key.created_at),
                "updated_at": serialize_datetime(system_key.updated_at),
                "connection_count": len(system_key.connections),
                "active_connections": len(
                    [c for c in system_key.connections if c.status == "connected"]
                ),
            },
        }
    except Exception as e:
        logger.error("Failed to get system SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRetrieveSystemSshKey",
                "params": {"error": str(e)},
            },
        )


def _derive_public_key(private_key: str) -> str:
    """Public half of a pasted private key; rejects anything ssh-keygen
    cannot read, including passphrase-protected keys."""
    with tempfile.TemporaryDirectory() as tmp:
        key_path = os.path.join(tmp, "key")
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(private_key.strip() + "\n")
        result = subprocess.run(
            ["ssh-keygen", "-y", "-P", "", "-f", key_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
    if result.returncode != 0 or not result.stdout.strip():
        if "passphrase" in result.stderr:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.ssh.privateKeyPassphraseNotSupported"},
            )
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.ssh.invalidPrivateKeyFormat"},
        )
    return result.stdout.strip()


def _key_type_from_public_key(public_key: str) -> str:
    prefix = public_key.split(" ", 1)[0]
    if prefix == "ssh-ed25519":
        return "ed25519"
    if prefix.startswith("ecdsa-"):
        return "ecdsa"
    return "rsa"


@router.get("")
@router.get("/")
def get_ssh_keys(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get all SSH keys with connection status (deprecated - use /system-key)"""
    try:
        ssh_keys = db.query(SSHKey).all()
        sftp_counts = dict(
            db.query(RepositoryStorage.sftp_ssh_key_id, func.count())
            .filter(RepositoryStorage.sftp_ssh_key_id.isnot(None))
            .group_by(RepositoryStorage.sftp_ssh_key_id)
            .all()
        )
        return {
            "success": True,
            "ssh_keys": [
                {
                    "id": key.id,
                    "name": key.name,
                    "description": key.description,
                    "key_type": key.key_type,
                    "public_key": key.public_key,
                    "fingerprint": key.fingerprint,
                    "is_system_key": key.is_system_key,
                    "is_active": key.is_active,
                    "created_at": serialize_datetime(key.created_at),
                    "updated_at": serialize_datetime(key.updated_at),
                    "connection_count": len(key.connections),
                    "active_connections": len(
                        [c for c in key.connections if c.status == "connected"]
                    ),
                    "sftp_repository_count": sftp_counts.get(key.id, 0),
                }
                for key in ssh_keys
            ],
        }
    except Exception as e:
        logger.error("Failed to get SSH keys", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRetrieveSshKeys",
                "params": {"error": str(e)},
            },
        )


@router.post("")
@router.post("/")
async def create_ssh_key(
    key_data: SSHKeyCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new SSH key"""
    try:
        # Check if SSH key name already exists
        existing_key = db.query(SSHKey).filter(SSHKey.name == key_data.name).first()
        if existing_key:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.ssh.keyNameAlreadyExists"},
            )

        if not key_data.public_key:
            key_data.public_key = await asyncio.to_thread(
                _derive_public_key, key_data.private_key
            )
            key_data.key_type = _key_type_from_public_key(key_data.public_key)

        # Validate SSH key format
        if not key_data.public_key.startswith(("ssh-rsa", "ssh-ed25519", "ecdsa-sha2")):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.ssh.invalidPublicKeyFormat"},
            )

        # Encrypt private key
        encrypted_private_key = encrypt_secret(key_data.private_key)

        # Create SSH key record
        ssh_key = SSHKey(
            name=key_data.name,
            description=key_data.description,
            key_type=key_data.key_type,
            public_key=key_data.public_key,
            private_key=encrypted_private_key,
            is_active=True,
        )

        db.add(ssh_key)
        db.commit()
        db.refresh(ssh_key)

        logger.info("SSH key created", name=key_data.name, user=current_user.username)

        return {
            "success": True,
            "message": "backend.success.ssh.sshKeyCreated",
            "ssh_key": {
                "id": ssh_key.id,
                "name": ssh_key.name,
                "description": ssh_key.description,
                "key_type": ssh_key.key_type,
                "public_key": ssh_key.public_key,
                "is_active": ssh_key.is_active,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to create SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedCreateSshKey",
                "params": {"error": str(e)},
            },
        )


class SSHKeyImport(BaseModel):
    name: str
    private_key_path: str
    public_key_path: Optional[str] = (
        None  # If not provided, will try {private_key_path}.pub
    )
    description: Optional[str] = None
    system_key: bool = True


def _ensure_key_name_free(db: Session, name: str) -> None:
    if db.query(SSHKey).filter(SSHKey.name == name).first():
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.ssh.keyNameAlreadyExists"},
        )


def _deploy_system_key_to_filesystem() -> None:
    """Write the system key to settings.ssh_home_dir. Extra keys never go there."""
    try:
        deploy_result = subprocess.run(
            [sys.executable, str(DEPLOY_SSH_KEY_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if deploy_result.returncode == 0:
            logger.info(
                "System SSH key deployed to filesystem",
                ssh_home_dir=settings.ssh_home_dir,
                stdout=deploy_result.stdout,
            )
        else:
            logger.warning(
                "SSH key deployment had warnings",
                stderr=deploy_result.stderr,
                stdout=deploy_result.stdout,
            )
    except Exception as e:
        logger.warning("Failed to deploy SSH key to filesystem", error=str(e))


@router.post("/generate")
async def generate_ssh_key(
    key_data: SSHKeyGenerate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate the system SSH key (one-time only), or an extra key with system_key=false"""
    try:
        if key_data.system_key:
            existing_system_key = (
                db.query(SSHKey).filter(SSHKey.is_system_key == True).first()
            )
            if existing_system_key:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.ssh.systemKeyAlreadyExists"},
                )

        _ensure_key_name_free(db, key_data.name)

        # Validate key type
        valid_types = ["rsa", "ed25519", "ecdsa"]
        if key_data.key_type not in valid_types:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.ssh.invalidKeyType",
                    "params": {"types": ", ".join(valid_types)},
                },
            )

        # Generate SSH key pair
        key_result = await generate_ssh_key_pair(key_data.key_type)

        if not key_result["success"]:
            raise HTTPException(
                status_code=500,
                detail={
                    "key": "backend.errors.ssh.failedGenerateKey",
                    "params": {"error": key_result["error"]},
                },
            )

        # Generate fingerprint
        fingerprint = await generate_ssh_key_fingerprint(key_result["public_key"])

        # Encrypt private key
        encrypted_private_key = encrypt_secret(key_result["private_key"])

        # Create system SSH key record
        ssh_key = SSHKey(
            name=key_data.name or "System SSH Key",
            description=key_data.description
            or (
                "System SSH key for all remote connections"
                if key_data.system_key
                else None
            ),
            key_type=key_data.key_type,
            public_key=key_result["public_key"],
            private_key=encrypted_private_key,
            fingerprint=fingerprint,
            is_system_key=key_data.system_key,
            is_active=True,
        )

        db.add(ssh_key)
        db.commit()
        db.refresh(ssh_key)

        logger.info(
            "System SSH key generated",
            name=ssh_key.name,
            key_type=key_data.key_type,
            fingerprint=fingerprint,
            user=current_user.username,
        )

        if key_data.system_key:
            _deploy_system_key_to_filesystem()

        return {
            "success": True,
            "message": "backend.success.ssh.systemKeyGenerated"
            if key_data.system_key
            else "backend.success.ssh.sshKeyCreated",
            "ssh_key": {
                "id": ssh_key.id,
                "name": ssh_key.name,
                "description": ssh_key.description,
                "key_type": ssh_key.key_type,
                "public_key": ssh_key.public_key,
                "fingerprint": ssh_key.fingerprint,
                "is_system_key": ssh_key.is_system_key,
                "is_active": ssh_key.is_active,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to generate system SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedGenerateSystemSshKey",
                "params": {"error": str(e)},
            },
        )


@router.post("/import")
async def import_ssh_key(
    key_data: SSHKeyImport,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Import an existing SSH key from filesystem (e.g., mounted volume)"""
    try:
        if key_data.system_key:
            existing_system_key = (
                db.query(SSHKey).filter(SSHKey.is_system_key == True).first()
            )
            if existing_system_key:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.ssh.systemKeyAlreadyExists"},
                )

        _ensure_key_name_free(db, key_data.name)

        # Read private key from filesystem
        private_key_path = os.path.expanduser(key_data.private_key_path)
        if not os.path.exists(private_key_path):
            raise HTTPException(
                status_code=404,
                detail={
                    "key": "backend.errors.ssh.privateKeyFileNotFound",
                    "params": {"path": private_key_path},
                },
            )

        try:
            with open(private_key_path, "r") as f:
                private_key = f.read()
        except Exception as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "key": "backend.errors.ssh.failedReadPrivateKey",
                    "params": {"error": str(e)},
                },
            )

        # Validate private key format
        if not private_key.strip().startswith("-----BEGIN"):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.ssh.invalidPrivateKeyFormat"},
            )

        # Determine public key path
        if key_data.public_key_path:
            public_key_path = os.path.expanduser(key_data.public_key_path)
        else:
            public_key_path = f"{private_key_path}.pub"

        # Read public key from filesystem
        if not os.path.exists(public_key_path):
            raise HTTPException(
                status_code=404,
                detail={
                    "key": "backend.errors.ssh.publicKeyFileNotFound",
                    "params": {"path": public_key_path},
                },
            )

        try:
            with open(public_key_path, "r") as f:
                public_key = f.read().strip()
        except Exception as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "key": "backend.errors.ssh.failedReadPublicKey",
                    "params": {"error": str(e)},
                },
            )

        # Validate public key format and detect key type
        key_type = None
        if public_key.startswith("ssh-rsa"):
            key_type = "rsa"
        elif public_key.startswith("ssh-ed25519"):
            key_type = "ed25519"
        elif public_key.startswith("ecdsa-sha2"):
            key_type = "ecdsa"
        else:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.ssh.invalidPublicKeyFormat"},
            )

        # Generate fingerprint
        fingerprint = await generate_ssh_key_fingerprint(public_key)

        # Encrypt private key
        encrypted_private_key = encrypt_secret(private_key)

        # Create system SSH key record
        ssh_key = SSHKey(
            name=key_data.name,
            description=key_data.description
            or f"Imported SSH key from {private_key_path}",
            key_type=key_type,
            public_key=public_key,
            private_key=encrypted_private_key,
            fingerprint=fingerprint,
            is_system_key=key_data.system_key,
            is_active=True,
        )

        db.add(ssh_key)
        db.commit()
        db.refresh(ssh_key)

        logger.info(
            "System SSH key imported" if key_data.system_key else "SSH key imported",
            name=ssh_key.name,
            key_type=key_type,
            fingerprint=fingerprint,
            private_key_path=private_key_path,
            user=current_user.username,
        )

        if key_data.system_key:
            _deploy_system_key_to_filesystem()

        return {
            "success": True,
            "message": "backend.success.ssh.systemKeyImported"
            if key_data.system_key
            else "backend.success.ssh.sshKeyCreated",
            "ssh_key": {
                "id": ssh_key.id,
                "name": ssh_key.name,
                "description": ssh_key.description,
                "key_type": ssh_key.key_type,
                "public_key": ssh_key.public_key,
                "fingerprint": ssh_key.fingerprint,
                "is_system_key": ssh_key.is_system_key,
                "is_active": ssh_key.is_active,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to import system SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedImportSystemSshKey",
                "params": {"error": str(e)},
            },
        )


@router.post("/quick-setup")
async def quick_ssh_setup(
    setup_data: SSHQuickSetup,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Quick setup: Generate SSH key and optionally deploy to remote server"""
    try:
        if db.query(SSHKey).filter(SSHKey.name == setup_data.name).first():
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.ssh.keyNameAlreadyExists"},
            )

        # Step 1: Generate SSH key
        key_result = await generate_ssh_key_pair(setup_data.key_type)
        if not key_result["success"]:
            raise HTTPException(
                status_code=500,
                detail={
                    "key": "backend.errors.ssh.failedGenerateKey",
                    "params": {"error": key_result["error"]},
                },
            )

        # Encrypt private key
        encrypted_private_key = encrypt_secret(key_result["private_key"])

        # Create SSH key record
        ssh_key = SSHKey(
            name=setup_data.name,
            description=setup_data.description,
            key_type=setup_data.key_type,
            public_key=key_result["public_key"],
            private_key=encrypted_private_key,
            is_active=True,
        )

        db.add(ssh_key)
        try:
            db.commit()
        except IntegrityError:
            # Another request took the name while this key was generated.
            db.rollback()
            if db.query(SSHKey).filter(SSHKey.name == setup_data.name).first():
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.ssh.keyNameAlreadyExists"},
                )
            raise
        db.refresh(ssh_key)

        # Step 2: Deploy to remote server (if not skipped)
        if (
            not setup_data.skip_deployment
            and setup_data.host
            and setup_data.username
            and setup_data.password
        ):
            deploy_result = await deploy_ssh_key_with_copy_id(
                ssh_key,
                setup_data.host,
                setup_data.username,
                setup_data.password,
                setup_data.port,
                setup_data.use_sftp_mode,
            )

            if deploy_result["success"]:
                # Create connection record
                connection = SSHConnection(
                    ssh_key_id=ssh_key.id,
                    host=setup_data.host,
                    username=setup_data.username,
                    port=setup_data.port,
                    use_sftp_mode=setup_data.use_sftp_mode,
                    status="connected",
                    last_success=datetime.utcnow(),
                    last_test=datetime.utcnow(),
                )
                db.add(connection)
                db.commit()

                logger.info(
                    "Quick SSH setup completed with deployment",
                    name=setup_data.name,
                    host=setup_data.host,
                    user=current_user.username,
                )

                return {
                    "success": True,
                    "message": "backend.success.ssh.sshKeyGeneratedAndDeployed",
                    "ssh_key": {
                        "id": ssh_key.id,
                        "name": ssh_key.name,
                        "key_type": ssh_key.key_type,
                        "public_key": ssh_key.public_key,
                    },
                    "connection": {
                        "host": setup_data.host,
                        "username": setup_data.username,
                        "port": setup_data.port,
                        "status": "connected",
                    },
                }
            else:
                # Key was created but deployment failed
                connection = SSHConnection(
                    ssh_key_id=ssh_key.id,
                    host=setup_data.host,
                    username=setup_data.username,
                    port=setup_data.port,
                    status="failed",
                    error_message=deploy_result.get("error", "Deployment failed"),
                    last_test=datetime.utcnow(),
                )
                db.add(connection)
                db.commit()

                raise HTTPException(
                    status_code=500,
                    detail={
                        "key": "backend.errors.ssh.keyGeneratedButDeployFailed",
                        "params": {
                            "error": deploy_result.get("error", "Unknown error")
                        },
                    },
                )
        else:
            # Deployment skipped
            logger.info(
                "Quick SSH setup completed without deployment",
                name=setup_data.name,
                user=current_user.username,
            )

            return {
                "success": True,
                "message": "backend.success.ssh.sshKeyGeneratedDeploymentSkipped",
                "ssh_key": {
                    "id": ssh_key.id,
                    "name": ssh_key.name,
                    "key_type": ssh_key.key_type,
                    "public_key": ssh_key.public_key,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Quick SSH setup failed", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.quickSshSetupFailed",
                "params": {"error": str(e)},
            },
        )


@router.post("/{key_id}/deploy")
async def deploy_ssh_key(
    key_id: int, connection_data: SSHConnectionCreate, db: Session = Depends(get_db)
):
    """Deploy SSH key to remote server"""
    try:
        # Get SSH key
        ssh_key = db.query(SSHKey).filter(SSHKey.id == key_id).first()
        if not ssh_key:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.ssh.sshKeyNotFound"}
            )

        # Check if connection already exists
        existing_connection = (
            db.query(SSHConnection)
            .filter(
                SSHConnection.ssh_key_id == key_id,
                SSHConnection.host == connection_data.host,
                SSHConnection.username == connection_data.username,
                SSHConnection.port == connection_data.port,
            )
            .first()
        )

        if existing_connection:
            # Update existing connection
            existing_connection.status = "testing"
            existing_connection.last_test = datetime.utcnow()
            existing_connection.use_sftp_mode = connection_data.use_sftp_mode
            if connection_data.default_path is not None:
                existing_connection.default_path = connection_data.default_path
            if connection_data.ssh_path_prefix is not None:
                existing_connection.ssh_path_prefix = connection_data.ssh_path_prefix
            if connection_data.mount_point is not None:
                existing_connection.mount_point = connection_data.mount_point
            db.commit()
        else:
            # Create new connection record
            existing_connection = SSHConnection(
                ssh_key_id=key_id,
                host=connection_data.host,
                username=connection_data.username,
                port=connection_data.port,
                use_sftp_mode=connection_data.use_sftp_mode,
                default_path=connection_data.default_path,
                ssh_path_prefix=connection_data.ssh_path_prefix,
                mount_point=connection_data.mount_point,
                status="testing",
                last_test=datetime.utcnow(),
            )
            db.add(existing_connection)
            db.commit()

        # Deploy the key
        deploy_result = await deploy_ssh_key_with_copy_id(
            ssh_key,
            connection_data.host,
            connection_data.username,
            connection_data.password,
            connection_data.port,
            connection_data.use_sftp_mode,
        )

        # Update connection status
        if deploy_result["success"]:
            existing_connection.status = "connected"
            existing_connection.last_success = datetime.utcnow()
            existing_connection.error_message = None
        else:
            existing_connection.status = "failed"
            existing_connection.error_message = deploy_result.get(
                "error", "Deployment failed"
            )

        existing_connection.last_test = datetime.utcnow()
        db.commit()

        return {
            "success": deploy_result["success"],
            "message": "backend.success.ssh.sshKeyDeployed"
            if deploy_result["success"]
            else "backend.success.ssh.sshKeyDeployFailed",
            "connection": {
                "id": existing_connection.id,
                "host": existing_connection.host,
                "username": existing_connection.username,
                "port": existing_connection.port,
                "status": existing_connection.status,
                "error_message": existing_connection.error_message,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to deploy SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedDeploySshKey",
                "params": {"error": str(e)},
            },
        )


@router.get("/connections")
def get_ssh_connections(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get all SSH connections with storage information"""
    try:
        connections = db.query(SSHConnection).all()

        result_connections = []
        for conn in connections:
            # Format storage info if available
            storage = None
            if conn.storage_total is not None:
                storage = {
                    "total": conn.storage_total,
                    "total_formatted": format_bytes(conn.storage_total),
                    "used": conn.storage_used,
                    "used_formatted": format_bytes(conn.storage_used),
                    "available": conn.storage_available,
                    "available_formatted": format_bytes(conn.storage_available),
                    "percent_used": conn.storage_percent_used,
                    "last_check": serialize_datetime(conn.last_storage_check),
                }

            result_connections.append(
                {
                    "id": conn.id,
                    "ssh_key_id": conn.ssh_key_id,
                    "ssh_key_name": conn.ssh_key.name if conn.ssh_key else None,
                    "host": conn.host,
                    "username": conn.username,
                    "port": conn.port,
                    "use_sftp_mode": conn.use_sftp_mode,
                    "use_sudo": conn.use_sudo,
                    "default_path": conn.default_path,
                    "ssh_path_prefix": conn.ssh_path_prefix,
                    "mount_point": conn.mount_point,
                    "status": conn.status,
                    "shell_restricted": bool(conn.shell_restricted),
                    "last_test": serialize_datetime(conn.last_test),
                    "last_success": serialize_datetime(conn.last_success),
                    "error_message": conn.error_message,
                    "storage": storage,
                    "host_key_verified": bool(conn.known_host_key),
                    "host_key_fingerprint": key_fingerprint(conn.known_host_key),
                    "created_at": serialize_datetime(conn.created_at),
                }
            )

        return {"success": True, "connections": result_connections}
    except Exception as e:
        logger.error("Failed to get SSH connections", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRetrieveSshConnections",
                "params": {"error": str(e)},
            },
        )


def _monotonic() -> float:
    return time.monotonic()


def _elapsed_ms_between(started_at: float, ended_at: float) -> int:
    return int(round(max(ended_at - started_at, 0.0) * 1000))


def _elapsed_ms(started_at: float) -> int:
    return _elapsed_ms_between(started_at, _monotonic())


def _remaining_timeout(deadline: float) -> tuple[float, float]:
    now = _monotonic()
    return max(deadline - now, 0.0), now


def _ssh_connect_timeout(timeout_seconds: float) -> str:
    return str(max(1, math.ceil(timeout_seconds)))


# ssh(1) exits 255 for its own errors; otherwise it returns the remote
# command's exit status, which means the key authenticated.
SSH_CLIENT_FAILURE_EXIT_CODE = 255


def _ssh_command_base(
    connection: SSHConnection, key_file_path: str, timeout_seconds: float
) -> list[str]:
    return [
        "ssh",
        "-i",
        key_file_path,
        *host_key_ssh_opts(connection),
        "-o",
        "LogLevel=ERROR",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "PreferredAuthentications=publickey",
        "-o",
        "PasswordAuthentication=no",
        "-o",
        "NumberOfPasswordPrompts=0",
        "-o",
        f"ConnectTimeout={_ssh_connect_timeout(timeout_seconds)}",
        "-p",
        str(connection.port),
    ]


def _ssh_destination(connection: SSHConnection) -> str:
    return ssh_destination(connection.username, connection.host)


def _diagnostic_connection_metadata(connection: SSHConnection) -> dict[str, Any]:
    return {
        "id": connection.id,
        "host": connection.host,
        "username": connection.username,
        "port": connection.port,
        "status": connection.status,
        "last_test": serialize_datetime(connection.last_test),
        "last_success": serialize_datetime(connection.last_success),
        "error_message": connection.error_message,
    }


def _normalize_ssh_error(error_msg: str) -> tuple[str, str]:
    stripped = error_msg.strip() or "SSH diagnostic command failed"
    lower = stripped.lower()
    if "connection refused" in lower or "connect failed" in lower:
        return "connection_refused", stripped
    if _is_ssh_dns_resolution_error(stripped):
        return "dns_resolution_failed", stripped
    if "permission denied" in lower or "authentication" in lower:
        return "authentication_failed", stripped
    if "timed out" in lower or "timeout" in lower:
        return "timeout", stripped
    if "no route to host" in lower or "network is unreachable" in lower:
        return "network_unreachable", stripped
    return "ssh_command_failed", stripped


async def _run_ssh_process(
    cmd: list[str],
    timeout_seconds: float,
) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout_seconds
        )
    except asyncio.TimeoutError:
        process.kill()
        with contextlib.suppress(Exception):
            await process.wait()
        raise
    return process.returncode, stdout, stderr


def _failed_probe_result(
    *,
    status: str,
    elapsed_ms: int,
    error: str,
    message: str,
) -> dict[str, Any]:
    return {
        "status": status,
        "elapsed_ms": elapsed_ms,
        "error": error,
        "message": message,
    }


def _tcp_probe_base_result(target: SSHDiagnosticTarget) -> dict[str, Any]:
    return {
        "target": {
            "host": target.host,
            "port": target.port,
            "timeout_seconds": float(target.timeout_seconds),
        }
    }


def _throughput_probe_base_result(probe_size_bytes: int) -> dict[str, Any]:
    return {
        "direction": "download",
        "probe_size_bytes": probe_size_bytes,
    }


async def _run_ssh_latency_probe(
    connection: SSHConnection,
    key_file_path: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    cmd = _ssh_command_base(connection, key_file_path, timeout_seconds) + [
        "--",
        _ssh_destination(connection),
        "pwd",
    ]
    started_at = _monotonic()
    try:
        return_code, stdout, stderr = await _run_ssh_process(cmd, timeout_seconds)
    except asyncio.TimeoutError:
        return _failed_probe_result(
            status="timeout",
            elapsed_ms=_elapsed_ms(started_at),
            error="timeout",
            message="SSH diagnostic command timed out",
        )

    elapsed = _elapsed_ms(started_at)
    if return_code != SSH_CLIENT_FAILURE_EXIT_CODE:
        # The session was established; a refused `pwd` (restricted shell or
        # forced-command key) still measures the round trip.
        result: dict[str, Any] = {"status": "success", "elapsed_ms": elapsed}
        if return_code != 0:
            result["restricted"] = True
        output = stdout.decode(errors="replace").strip()
        if output:
            result["output"] = output
        return result

    stdout_str = stdout.decode(errors="replace") if stdout else ""
    stderr_str = stderr.decode(errors="replace") if stderr else ""
    error_code, message = _normalize_ssh_error(stderr_str or stdout_str)
    return _failed_probe_result(
        status="failed",
        elapsed_ms=elapsed,
        error=error_code,
        message=message,
    )


async def _run_ssh_tcp_probe(
    connection: SSHConnection,
    key_file_path: str,
    target: SSHDiagnosticTarget,
    timeout_seconds: float,
) -> dict[str, Any]:
    effective_timeout = min(float(target.timeout_seconds), timeout_seconds)
    cmd = _ssh_command_base(connection, key_file_path, effective_timeout) + [
        "-W",
        f"{target.host}:{target.port}",
        "--",
        _ssh_destination(connection),
    ]
    started_at = _monotonic()
    target_result = _tcp_probe_base_result(target)
    try:
        return_code, stdout, stderr = await _run_ssh_process(cmd, effective_timeout)
    except asyncio.TimeoutError:
        target_result.update(
            _failed_probe_result(
                status="timeout",
                elapsed_ms=_elapsed_ms(started_at),
                error="timeout",
                message="Remote TCP diagnostic timed out",
            )
        )
        return target_result

    elapsed = _elapsed_ms(started_at)
    if return_code == 0:
        target_result.update({"status": "success", "elapsed_ms": elapsed})
        return target_result

    stdout_str = stdout.decode(errors="replace") if stdout else ""
    stderr_str = stderr.decode(errors="replace") if stderr else ""
    error_code, message = _normalize_ssh_error(stderr_str or stdout_str)
    target_result.update(
        _failed_probe_result(
            status="failed",
            elapsed_ms=elapsed,
            error=error_code,
            message=message,
        )
    )
    return target_result


async def _run_ssh_throughput_probe(
    connection: SSHConnection,
    key_file_path: str,
    *,
    timeout_seconds: float,
    probe_size_bytes: int,
) -> dict[str, Any]:
    block_count = math.ceil(probe_size_bytes / SSH_DIAGNOSTICS_BLOCK_SIZE_BYTES)
    cmd = _ssh_command_base(connection, key_file_path, timeout_seconds) + [
        "--",
        _ssh_destination(connection),
        f"dd if=/dev/zero bs={SSH_DIAGNOSTICS_BLOCK_SIZE_BYTES} count={block_count}",
    ]
    started_at = _monotonic()
    base_result = _throughput_probe_base_result(probe_size_bytes)
    try:
        return_code, stdout, stderr = await _run_ssh_process(cmd, timeout_seconds)
    except asyncio.TimeoutError:
        base_result.update(
            _failed_probe_result(
                status="timeout",
                elapsed_ms=_elapsed_ms(started_at),
                error="timeout",
                message="SSH speed probe timed out",
            )
        )
        return base_result

    elapsed = _elapsed_ms(started_at)
    if return_code == 0 and stdout:
        bytes_transferred = len(stdout)
        elapsed_seconds = max(elapsed / 1000, 0.001)
        mbps = round((bytes_transferred / 1024 / 1024) / elapsed_seconds, 2)
        base_result.update(
            {
                "status": "success",
                "bytes_transferred": bytes_transferred,
                "elapsed_ms": elapsed,
                "mbps": mbps,
            }
        )
        return base_result

    stdout_str = stdout.decode(errors="replace") if stdout else ""
    stderr_str = stderr.decode(errors="replace") if stderr else ""
    error_code, message = _normalize_ssh_error(stderr_str or stdout_str)
    base_result.update(
        _failed_probe_result(
            status="failed",
            elapsed_ms=elapsed,
            error=error_code,
            message=message,
        )
    )
    return base_result


def _diagnostics_result(
    connection: SSHConnection, session_result: dict[str, Any]
) -> dict[str, Any]:
    latency_result = {
        key: value
        for key, value in session_result.items()
        if key in {"status", "elapsed_ms", "error", "message"}
    }
    return {
        "connection": _diagnostic_connection_metadata(connection),
        "session": session_result,
        "latency": latency_result,
        "tcp": None,
        "throughput": None,
    }


def _diagnostics_timeout_result(elapsed_ms: int, message: str) -> dict[str, Any]:
    return _failed_probe_result(
        status="timeout",
        elapsed_ms=elapsed_ms,
        error="timeout",
        message=message,
    )


async def run_ssh_connection_diagnostics(
    connection: SSHConnection,
    ssh_key: SSHKey,
    payload: SSHConnectionDiagnosticsRequest,
) -> dict[str, Any]:
    started_at = _monotonic()
    deadline = started_at + float(payload.timeout_seconds)
    key_file_path = write_ssh_key_to_tempfile(ssh_key)
    try:
        remaining, now = _remaining_timeout(deadline)
        if remaining <= 0:
            session_result = _diagnostics_timeout_result(
                _elapsed_ms_between(started_at, now),
                "SSH diagnostics timeout budget exhausted before session probe started",
            )
            return _diagnostics_result(connection, session_result)

        session_result = await _run_ssh_latency_probe(
            connection, key_file_path, remaining
        )
        result = _diagnostics_result(connection, session_result)

        if session_result["status"] != "success":
            return result

        if payload.target is not None:
            remaining, now = _remaining_timeout(deadline)
            if remaining <= 0:
                result["tcp"] = _tcp_probe_base_result(payload.target)
                result["tcp"].update(
                    _diagnostics_timeout_result(
                        _elapsed_ms_between(started_at, now),
                        "SSH diagnostics timeout budget exhausted before TCP probe started",
                    )
                )
                return result

            result["tcp"] = await _run_ssh_tcp_probe(
                connection, key_file_path, payload.target, remaining
            )

        remaining, now = _remaining_timeout(deadline)
        if remaining <= 0:
            result["throughput"] = _throughput_probe_base_result(
                payload.speed_probe_bytes
            )
            result["throughput"].update(
                _diagnostics_timeout_result(
                    _elapsed_ms_between(started_at, now),
                    "SSH diagnostics timeout budget exhausted before speed probe started",
                )
            )
            return result

        result["throughput"] = await _run_ssh_throughput_probe(
            connection,
            key_file_path,
            timeout_seconds=remaining,
            probe_size_bytes=payload.speed_probe_bytes,
        )
        return result
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(key_file_path)


def _resolve_connection_ssh_key(connection: SSHConnection, db: Session) -> SSHKey:
    ssh_key = connection.ssh_key
    if ssh_key:
        return ssh_key

    system_key = db.query(SSHKey).filter(SSHKey.is_system_key == True).first()
    if not system_key:
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.ssh.noSystemKeyFound"}
        )

    connection.ssh_key_id = system_key.id
    db.commit()
    db.refresh(connection)
    return system_key


def _audit_connection_host(connection: SSHConnection) -> Dict[str, Any]:
    host = connection.host or ""
    try:
        normalized_host = normalize_ssh_host(host)
    except ValueError as exc:
        return {
            "id": connection.id,
            "host": host,
            "username": connection.username,
            "port": connection.port,
            "status": "suspicious",
            "reason": str(exc),
        }

    if normalized_host != host:
        return {
            "id": connection.id,
            "host": host,
            "normalized_host": normalized_host,
            "username": connection.username,
            "port": connection.port,
            "status": "normalizable",
            "reason": "Host can be safely normalized.",
        }

    return {
        "id": connection.id,
        "host": host,
        "normalized_host": normalized_host,
        "username": connection.username,
        "port": connection.port,
        "status": "valid",
    }


def _host_audit_response(entries: list[Dict[str, Any]]) -> Dict[str, Any]:
    normalizable = [entry for entry in entries if entry["status"] == "normalizable"]
    suspicious = [entry for entry in entries if entry["status"] == "suspicious"]
    valid = [entry for entry in entries if entry["status"] == "valid"]

    return {
        "summary": {
            "total": len(entries),
            "valid": len(valid),
            "normalizable": len(normalizable),
            "suspicious": len(suspicious),
        },
        "normalizable": normalizable,
        "suspicious": suspicious,
    }


@router.get("/connections/host-audit")
def audit_ssh_connection_hosts(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Audit saved SSH connection hosts for safe normalization or manual cleanup."""
    try:
        connections = db.query(SSHConnection).all()
        return _host_audit_response(
            [_audit_connection_host(connection) for connection in connections]
        )
    except Exception as e:
        logger.error("Failed to audit SSH connection hosts", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedAuditSshConnectionHosts",
                "params": {"error": str(e)},
            },
        )


@router.post("/connections/host-cleanup")
async def cleanup_ssh_connection_hosts(
    dry_run: bool = True,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Safely normalize saved SSH hosts; suspicious hosts are reported only."""
    try:
        connections = db.query(SSHConnection).all()
        entries = [_audit_connection_host(connection) for connection in connections]
        normalizable = [entry for entry in entries if entry["status"] == "normalizable"]

        cleaned = 0
        if not dry_run:
            normalizable_by_id = {entry["id"]: entry for entry in normalizable}
            for connection in connections:
                entry = normalizable_by_id.get(connection.id)
                if entry:
                    connection.host = entry["normalized_host"]
                    connection.updated_at = datetime.utcnow()
                    cleaned += 1
            db.commit()

        response = _host_audit_response(entries)
        response["dry_run"] = dry_run
        response["summary"]["cleaned"] = cleaned
        return response
    except Exception as e:
        db.rollback()
        logger.error("Failed to clean up SSH connection hosts", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedCleanupSshConnectionHosts",
                "params": {"error": str(e)},
            },
        )


@router.post("/{key_id}/test-connection")
async def test_ssh_connection(
    key_id: int,
    connection_data: SSHConnectionTest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Test SSH connection using the specified key"""
    try:
        # Get SSH key
        ssh_key = db.query(SSHKey).filter(SSHKey.id == key_id).first()
        if not ssh_key:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.ssh.sshKeyNotFound"}
            )

        # Get or create connection record
        connection = (
            db.query(SSHConnection)
            .filter(
                SSHConnection.ssh_key_id == key_id,
                SSHConnection.host == connection_data.host,
                SSHConnection.username == connection_data.username,
                SSHConnection.port == connection_data.port,
            )
            .first()
        )

        if not connection:
            connection = SSHConnection(
                ssh_key_id=key_id,
                host=connection_data.host,
                username=connection_data.username,
                port=connection_data.port,
            )
            db.add(connection)

        # Update status to testing
        connection.status = "testing"
        connection.last_test = datetime.utcnow()
        db.commit()

        # Test connection
        test_result = await test_ssh_key_connection(
            ssh_key,
            connection_data.host,
            connection_data.username,
            connection_data.port,
        )

        # Update connection status
        if test_result["success"]:
            connection.status = "connected"
            connection.last_success = datetime.utcnow()
            connection.error_message = None
            connection.shell_restricted = bool(test_result.get("restricted"))
            if connection.shell_restricted:
                # df cannot run here any more; drop numbers we can no longer refresh.
                connection.storage_total = None
                connection.storage_used = None
                connection.storage_available = None
                connection.storage_percent_used = None
                connection.last_storage_check = None
        else:
            connection.status = "failed"
            connection.error_message = test_result.get(
                "error", "Connection test failed"
            )

        connection.last_test = datetime.utcnow()
        db.commit()

        return {
            "success": test_result["success"],
            "message": test_result["message"]
            if test_result["success"]
            else "backend.success.ssh.connectionTestFailed",
            "connection": {
                "id": connection.id,
                "host": connection.host,
                "username": connection.username,
                "port": connection.port,
                "status": connection.status,
                "shell_restricted": bool(connection.shell_restricted),
                "error_message": connection.error_message,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to test SSH connection", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedTestSshConnection",
                "params": {"error": str(e)},
            },
        )


@router.put("/connections/{connection_id}")
def update_ssh_connection(
    connection_id: int,
    connection_data: SSHConnectionUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update an existing SSH connection"""
    try:
        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        if (
            connection_data.ssh_key_id is not None
            and connection_data.ssh_key_id != connection.ssh_key_id
        ):
            if (
                not db.query(SSHKey)
                .filter(SSHKey.id == connection_data.ssh_key_id)
                .first()
            ):
                raise HTTPException(
                    status_code=404,
                    detail={"key": "backend.errors.ssh.sshKeyNotFound"},
                )
            connection.ssh_key_id = connection_data.ssh_key_id
            # The new key may not be authorised on the server yet
            connection.status = "unknown"
            connection.error_message = None

        # Update connection details
        if connection_data.host is not None:
            connection.host = connection_data.host
        if connection_data.username is not None:
            connection.username = connection_data.username
        if connection_data.port is not None:
            connection.port = connection_data.port
        if connection_data.default_path is not None:
            connection.default_path = connection_data.default_path
        if connection_data.ssh_path_prefix is not None:
            connection.ssh_path_prefix = connection_data.ssh_path_prefix
        if connection_data.mount_point is not None:
            connection.mount_point = connection_data.mount_point
        if connection_data.use_sftp_mode is not None:
            connection.use_sftp_mode = connection_data.use_sftp_mode
        if connection_data.use_sudo is not None:
            connection.use_sudo = connection_data.use_sudo
        connection.updated_at = datetime.utcnow()

        db.commit()
        db.refresh(connection)

        logger.info(
            "SSH connection updated",
            connection_id=connection_id,
            user=current_user.username,
        )

        return {
            "success": True,
            "message": "backend.success.ssh.connectionUpdated",
            "connection": {
                "id": connection.id,
                "host": connection.host,
                "username": connection.username,
                "port": connection.port,
                "status": connection.status,
                "last_test": serialize_datetime(connection.last_test),
                "last_success": serialize_datetime(connection.last_success),
                "error_message": connection.error_message,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update SSH connection", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedUpdateSshConnection",
                "params": {"error": str(e)},
            },
        )


@router.post("/connections/{connection_id}/refresh-storage")
async def refresh_connection_storage(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Refresh storage information for an SSH connection"""
    try:
        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        # If connection has no SSH key, link it to the system key
        ssh_key = connection.ssh_key
        if not ssh_key:
            # Get system SSH key
            system_key = db.query(SSHKey).filter(SSHKey.is_system_key == True).first()
            if not system_key:
                raise HTTPException(
                    status_code=404,
                    detail={"key": "backend.errors.ssh.noSystemKeyFound"},
                )

            # Link connection to system key
            connection.ssh_key_id = system_key.id
            db.commit()
            ssh_key = system_key

            logger.info(
                "Linked connection to system key",
                connection_id=connection_id,
                ssh_key_id=system_key.id,
            )

        logger.info(
            "Refreshing storage for SSH connection",
            connection_id=connection_id,
            host=connection.host,
        )

        # Collect storage information
        storage_info = await collect_storage_info(connection, ssh_key)

        if storage_info:
            # Update connection with storage info
            connection.storage_total = storage_info["total"]
            connection.storage_used = storage_info["used"]
            connection.storage_available = storage_info["available"]
            connection.storage_percent_used = storage_info["percent_used"]
            connection.last_storage_check = datetime.utcnow()

            db.commit()
            db.refresh(connection)

            logger.info(
                "Storage refreshed successfully",
                connection_id=connection_id,
                storage_collected=True,
            )

            # Return formatted storage info
            storage = {
                "total": connection.storage_total,
                "total_formatted": format_bytes(connection.storage_total),
                "used": connection.storage_used,
                "used_formatted": format_bytes(connection.storage_used),
                "available": connection.storage_available,
                "available_formatted": format_bytes(connection.storage_available),
                "percent_used": connection.storage_percent_used,
                "last_check": serialize_datetime(connection.last_storage_check),
            }

            return {
                "success": True,
                "message": "backend.success.ssh.storageRefreshed",
                "storage": storage,
            }
        else:
            logger.warning(
                "Failed to collect storage information", connection_id=connection_id
            )
            return {
                "success": False,
                "message": "backend.errors.ssh.failedCollectStorage",
                "storage": None,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to refresh storage", error=str(e), connection_id=connection_id
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRefreshStorage",
                "params": {"error": str(e)},
            },
        )


@router.post("/connections/{connection_id}/test")
async def test_existing_connection(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Test an existing SSH connection"""
    try:
        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        # If connection has no SSH key, link it to the system key
        ssh_key = connection.ssh_key
        if not ssh_key:
            # Get system SSH key
            system_key = db.query(SSHKey).filter(SSHKey.is_system_key == True).first()
            if not system_key:
                raise HTTPException(
                    status_code=404,
                    detail={"key": "backend.errors.ssh.noSystemKeyFound"},
                )

            # Link connection to system key
            connection.ssh_key_id = system_key.id
            db.commit()
            ssh_key = system_key

            logger.info(
                "Linked connection to system key",
                connection_id=connection_id,
                ssh_key_id=system_key.id,
            )

        logger.info(
            "Testing SSH connection",
            connection_id=connection_id,
            host=connection.host,
            username=connection.username,
            port=connection.port,
        )

        # Update connection status to "testing"
        connection.status = "testing"
        connection.last_test = datetime.utcnow()
        db.commit()

        # Test the connection using existing test function
        test_result = await test_ssh_key_connection(
            ssh_key=ssh_key,
            host=connection.host,
            username=connection.username,
            port=connection.port,
        )

        # Update connection with test results
        if test_result["success"]:
            connection.status = "connected"
            connection.last_success = datetime.utcnow()
            connection.error_message = None
            connection.shell_restricted = bool(test_result.get("restricted"))
            if connection.shell_restricted:
                # df cannot run here any more; drop numbers we can no longer refresh.
                connection.storage_total = None
                connection.storage_used = None
                connection.storage_available = None
                connection.storage_percent_used = None
                connection.last_storage_check = None
            logger.info(
                "SSH connection test successful",
                connection_id=connection_id,
                host=connection.host,
            )
        else:
            connection.status = "failed"
            connection.error_message = test_result.get(
                "error", "Connection test failed"
            )
            logger.warning(
                "SSH connection test failed",
                connection_id=connection_id,
                host=connection.host,
                error=connection.error_message,
            )

        db.commit()
        db.refresh(connection)

        return {
            "success": test_result["success"],
            "message": test_result["message"]
            if test_result["success"]
            else "backend.success.ssh.connectionTestFailed",
            "status": connection.status,
            "error": connection.error_message,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to test connection", error=str(e), connection_id=connection_id
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedTestConnection",
                "params": {"error": str(e)},
            },
        )


def _host_key_response(connection, observed: str | None) -> Dict[str, Any]:
    """Shape one connection's host-key state for the UI."""
    return {
        "connection_id": connection.id,
        "host": connection.host,
        "port": connection.port,
        "status": describe_host_key_status(connection, observed),
        "trusted_fingerprint": key_fingerprint(connection.known_host_key),
        "observed_fingerprint": key_fingerprint(observed),
        "observed_key": observed,
    }


@router.get("/connections/{connection_id}/host-key")
async def get_connection_host_key(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Report what host key a connection trusts and what the host offers now."""
    connection = (
        db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
    )
    if not connection:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
        )

    try:
        observed = await scan_host_key_async(connection.host, connection.port or 22)
    except HostKeyScanError as exc:
        logger.warning(
            "Could not read the host key of an SSH connection",
            connection_id=connection_id,
            host=connection.host,
            error=str(exc),
        )
        observed = None

    return _host_key_response(connection, observed)


class HostKeyTrustRequest(BaseModel):
    """The key the user confirmed in the dialog.

    Required: without it there is nothing to compare a fresh scan against, and
    "trust whatever answers right now" is the behaviour this feature exists to
    remove.
    """

    key: str = Field(min_length=1)


@router.post("/connections/{connection_id}/host-key/trust")
async def trust_connection_host_key(
    connection_id: int,
    payload: HostKeyTrustRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Trust the host key the user just confirmed.

    The key is always re-read from the host and the confirmed key must still
    match, so one that changed between showing the dialog and pressing the
    button is refused rather than pinned.
    """
    connection = (
        db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
    )
    if not connection:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
        )

    try:
        observed = await scan_host_key_async(connection.host, connection.port or 22)
    except HostKeyScanError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "key": "backend.errors.ssh.failedReadHostKey",
                "params": {"error": str(exc)},
            },
        )

    # Compare the keys as a set, not as text. A host offering several key
    # types is the normal case, and the confirmed blob and the fresh scan only
    # have to describe the same keys, not the same string.
    if set(sort_host_key_lines(payload.key.splitlines())) != set(
        sort_host_key_lines(observed.splitlines())
    ):
        raise HTTPException(
            status_code=409,
            detail={"key": "backend.errors.ssh.hostKeyChangedWhileConfirming"},
        )

    try:
        pin_host_key(connection, db, observed)
    except Exception as exc:
        logger.error(
            "Failed to store a trusted host key",
            connection_id=connection_id,
            error=str(exc),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedStoreHostKey",
                "params": {"error": str(exc)},
            },
        )
    db.refresh(connection)

    logger.info(
        "Trusted the host key of an SSH connection",
        connection_id=connection_id,
        host=connection.host,
        fingerprint=key_fingerprint(observed),
    )

    return {
        "success": True,
        "message": "backend.success.ssh.hostKeyTrusted",
        **_host_key_response(connection, observed),
    }


@router.delete("/connections/{connection_id}/host-key")
async def forget_connection_host_key(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Forget a pinned host key so the next connection has to verify again."""
    connection = (
        db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
    )
    if not connection:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
        )

    connection.known_host_key = None
    # Forgetting means the user wants to verify again, so a connection old
    # enough to pin silently must not do that on its next use either.
    connection.host_key_trust_on_first_use = False
    connection.updated_at = datetime.utcnow()
    db.commit()
    forget_known_hosts_file(connection)

    logger.info(
        "Forgot the pinned host key of an SSH connection",
        connection_id=connection_id,
        host=connection.host,
    )

    return {
        "success": True,
        "message": "backend.success.ssh.hostKeyForgotten",
        "connection_id": connection_id,
        "status": HOST_KEY_STATUS_UNKNOWN,
    }


@router.post("/connections/{connection_id}/diagnostics")
async def run_connection_diagnostics(
    connection_id: int,
    payload: SSHConnectionDiagnosticsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Run ephemeral SSH diagnostics for an existing Remote Machine."""
    try:
        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        ssh_key = _resolve_connection_ssh_key(connection, db)

        logger.info(
            "Running SSH connection diagnostics",
            connection_id=connection_id,
            host=connection.host,
            username=connection.username,
            user=current_user.username,
        )

        return await run_ssh_connection_diagnostics(connection, ssh_key, payload)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to run SSH connection diagnostics",
            error=str(e),
            connection_id=connection_id,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRunConnectionDiagnostics",
                "params": {"error": str(e)},
            },
        )


@router.post("/connections/{connection_id}/redeploy")
async def redeploy_key_to_connection(
    connection_id: int,
    password: str = Body(..., embed=True),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Redeploy the connection's SSH key (the system key if it has none) to it"""
    try:
        # Get the connection
        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        ssh_key = _resolve_connection_ssh_key(connection, db)

        logger.info(
            "Redeploying SSH key to existing connection",
            connection_id=connection_id,
            host=connection.host,
            username=connection.username,
        )

        # Deploy key using existing function
        deploy_result = await deploy_ssh_key_with_copy_id(
            ssh_key=ssh_key,
            host=connection.host,
            username=connection.username,
            password=password,
            port=connection.port,
            use_sftp_mode=connection.use_sftp_mode,
        )

        if deploy_result["success"]:
            connection.status = "connected"
            connection.last_success = datetime.utcnow()
            connection.error_message = None
            db.commit()

            logger.info(
                "SSH key redeployed successfully",
                connection_id=connection_id,
                host=connection.host,
            )

            return {"success": True, "message": "backend.success.ssh.sshKeyDeployed"}
        else:
            # Update connection with error
            connection.status = "failed"
            connection.error_message = deploy_result.get(
                "error", "Failed to deploy SSH key"
            )
            db.commit()

            logger.warning(
                "SSH key redeployment failed",
                connection_id=connection_id,
                host=connection.host,
                error=connection.error_message,
            )

            return {
                "success": False,
                "message": "backend.success.ssh.sshKeyDeployFailed",
                "error": connection.error_message,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to redeploy SSH key", error=str(e), connection_id=connection_id
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRedeploySshKey",
                "params": {"error": str(e)},
            },
        )


@router.delete("/connections/{connection_id}")
def delete_ssh_connection(
    connection_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete an SSH connection"""
    try:
        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        host = connection.host

        # A plan can't lose its source host silently; make the user repoint it first
        plan_names = [
            name
            for (name,) in db.query(BackupPlan.name)
            .filter(BackupPlan.source_ssh_connection_id == connection_id)
            .order_by(BackupPlan.name)
        ]
        if plan_names:
            raise HTTPException(
                status_code=409,
                detail={
                    "key": "backend.errors.ssh.sshConnectionUsedByBackupPlans",
                    "params": {"plans": ", ".join(plan_names)},
                },
            )

        # Null out FK references so child records are preserved after deletion
        db.query(Repository).filter(Repository.connection_id == connection_id).update(
            {"connection_id": None}, synchronize_session=False
        )
        db.query(Repository).filter(
            Repository.source_ssh_connection_id == connection_id
        ).update({"source_ssh_connection_id": None}, synchronize_session=False)
        db.query(OperationBackupDetails).filter(
            OperationBackupDetails.source_ssh_connection_id == connection_id
        ).update({"source_ssh_connection_id": None}, synchronize_session=False)
        db.query(OperationRestoreDetails).filter(
            OperationRestoreDetails.destination_connection_id == connection_id
        ).update({"destination_connection_id": None}, synchronize_session=False)
        db.query(ScheduledJob).filter(
            ScheduledJob.source_ssh_connection_id == connection_id
        ).update({"source_ssh_connection_id": None}, synchronize_session=False)

        db.delete(connection)
        db.commit()

        logger.info(
            "SSH connection deleted",
            connection_id=connection_id,
            host=host,
            user=current_user.username,
        )

        return {"success": True, "message": "backend.success.ssh.connectionDeleted"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to delete SSH connection", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedDeleteSshConnection",
                "params": {"error": str(e)},
            },
        )


@router.get("/{key_id}")
def get_ssh_key(
    key_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get SSH key details with connections"""
    try:
        ssh_key = db.query(SSHKey).filter(SSHKey.id == key_id).first()
        if not ssh_key:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.ssh.sshKeyNotFound"}
            )

        return {
            "success": True,
            "ssh_key": {
                "id": ssh_key.id,
                "name": ssh_key.name,
                "description": ssh_key.description,
                "key_type": ssh_key.key_type,
                "public_key": ssh_key.public_key,
                "is_active": ssh_key.is_active,
                "created_at": serialize_datetime(ssh_key.created_at),
                "updated_at": serialize_datetime(ssh_key.updated_at),
                "connections": [
                    {
                        "id": conn.id,
                        "host": conn.host,
                        "username": conn.username,
                        "port": conn.port,
                        "status": conn.status,
                        "last_test": serialize_datetime(conn.last_test),
                        "last_success": serialize_datetime(conn.last_success),
                        "error_message": conn.error_message,
                    }
                    for conn in ssh_key.connections
                ],
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedRetrieveSshKey",
                "params": {"error": str(e)},
            },
        )


@router.put("/{key_id}")
def update_ssh_key(
    key_id: int,
    key_data: SSHKeyUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update SSH key"""
    try:
        ssh_key = db.query(SSHKey).filter(SSHKey.id == key_id).first()
        if not ssh_key:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.ssh.sshKeyNotFound"}
            )

        # Update fields
        if key_data.name is not None:
            # Check if name already exists
            existing_key = (
                db.query(SSHKey)
                .filter(SSHKey.name == key_data.name, SSHKey.id != key_id)
                .first()
            )
            if existing_key:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.ssh.keyNameAlreadyExists"},
                )
            ssh_key.name = key_data.name

        if key_data.description is not None:
            ssh_key.description = key_data.description

        if key_data.is_active is not None:
            ssh_key.is_active = key_data.is_active

        ssh_key.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(ssh_key)

        logger.info("SSH key updated", name=ssh_key.name, user=current_user.username)

        return {
            "success": True,
            "message": "backend.success.ssh.sshKeyUpdated",
            "ssh_key": {
                "id": ssh_key.id,
                "name": ssh_key.name,
                "description": ssh_key.description,
                "key_type": ssh_key.key_type,
                "public_key": ssh_key.public_key,
                "is_active": ssh_key.is_active,
                "created_at": serialize_datetime(ssh_key.created_at),
                "updated_at": serialize_datetime(ssh_key.updated_at),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedUpdateSshKey",
                "params": {"error": str(e)},
            },
        )


@router.delete("/{key_id}")
async def delete_ssh_key(
    key_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete SSH key. Connections will be preserved but marked as failed."""
    try:
        ssh_key = db.query(SSHKey).filter(SSHKey.id == key_id).first()
        if not ssh_key:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.ssh.sshKeyNotFound"}
            )

        if ssh_key.connections and not ssh_key.is_system_key:
            raise HTTPException(
                status_code=409,
                detail={
                    "key": "backend.errors.ssh.keyInUse",
                    "params": {
                        "connections": [
                            f"{c.username}@{c.host}:{c.port}"
                            for c in ssh_key.connections
                        ]
                    },
                },
            )

        key_name = ssh_key.name
        key_type = ssh_key.key_type
        connection_count = len(ssh_key.connections)
        repository_count = len(ssh_key.repositories)

        # Clear SSH key from repositories using it
        if ssh_key.repositories:
            for repo in ssh_key.repositories:
                repo.ssh_key_id = None
                repo.updated_at = datetime.utcnow()

            logger.info(
                "Cleared SSH key from repositories",
                key_name=key_name,
                repository_count=repository_count,
            )

        # Preserve connections but mark them as failed
        if ssh_key.connections:
            for connection in ssh_key.connections:
                connection.ssh_key_id = None
                connection.status = "failed"
                connection.error_message = f"SSH key '{key_name}' was deleted. Deploy a new key to restore access."
                connection.updated_at = datetime.utcnow()

            logger.info(
                "SSH connections preserved",
                key_name=key_name,
                connection_count=connection_count,
            )

        db.query(RepositoryStorage).filter(
            RepositoryStorage.sftp_ssh_key_id == key_id
        ).update({"sftp_ssh_key_id": None}, synchronize_session=False)

        # Delete the SSH key from database
        is_system_key = ssh_key.is_system_key
        db.delete(ssh_key)
        db.commit()

        # Deploy and test leave a decrypted copy per host and username.
        for deployed in Path(settings.ssh_keys_dir).glob(f"key_{key_id}_*"):
            with contextlib.suppress(OSError):
                deployed.unlink()

        # Remove key files from filesystem. Only the system key is written
        # there; an extra key sharing its type must not delete those files.
        if is_system_key:
            try:
                ssh_dir = settings.ssh_home_dir
                private_key_path = os.path.join(ssh_dir, f"id_{key_type}")
                public_key_path = os.path.join(ssh_dir, f"id_{key_type}.pub")

                if os.path.exists(private_key_path):
                    os.remove(private_key_path)
                    logger.info("Removed private key file", path=private_key_path)

                if os.path.exists(public_key_path):
                    os.remove(public_key_path)
                    logger.info("Removed public key file", path=public_key_path)
            except Exception as e:
                logger.warning(
                    "Failed to remove SSH key files from filesystem", error=str(e)
                )

        logger.info(
            "SSH key deleted",
            name=key_name,
            connection_count=connection_count,
            repository_count=repository_count,
            user=current_user.username,
        )

        return {"success": True, "message": "backend.success.ssh.sshKeyDeleted"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to delete SSH key", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedDeleteSshKey",
                "params": {"error": str(e)},
            },
        )


async def generate_ssh_key_fingerprint(public_key: str) -> str:
    """Generate SSH key fingerprint (SHA256)"""
    try:
        # Write public key to temporary file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pub", delete=False) as f:
            f.write(public_key)
            temp_pub_file = f.name

        try:
            # Use ssh-keygen to generate fingerprint
            cmd = ["ssh-keygen", "-lf", temp_pub_file, "-E", "sha256"]
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )

            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)

            if process.returncode == 0:
                # Parse fingerprint from output: "2048 SHA256:xxxxx user@host (RSA)"
                output = stdout.decode().strip()
                parts = output.split()
                if len(parts) >= 2:
                    # Return just the hash part (SHA256:xxxxx)
                    return parts[1]
                return output
            else:
                logger.error("Failed to generate fingerprint", error=stderr.decode())
                return "Unknown"
        finally:
            # Clean up temp file
            if os.path.exists(temp_pub_file):
                os.unlink(temp_pub_file)

    except Exception as e:
        logger.error("Failed to generate SSH key fingerprint", error=str(e))
        return "Unknown"


async def generate_ssh_key_pair(key_type: str) -> Dict[str, Any]:
    """Generate SSH key pair using ssh-keygen"""
    try:
        # Create temporary directory for key generation
        with tempfile.TemporaryDirectory() as temp_dir:
            key_file = os.path.join(temp_dir, f"id_{key_type}")

            # Build ssh-keygen command
            cmd = ["ssh-keygen", "-t", key_type, "-f", key_file, "-N", ""]

            cmd_str = " ".join(cmd)
            logger.info(
                "ssh_key_generation_started", key_type=key_type, command=cmd_str
            )

            # Execute command
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )

            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)

            if process.returncode != 0:
                error_msg = stderr.decode() if stderr else "Unknown error"
                logger.error(
                    "ssh_key_generation_failed",
                    key_type=key_type,
                    command=cmd_str,
                    return_code=process.returncode,
                    error=error_msg,
                )
                return {
                    "success": False,
                    "error": f"Failed to generate {key_type} SSH key pair: {error_msg}",
                }

            # Read generated keys
            with open(f"{key_file}.pub", "r") as f:
                public_key = f.read().strip()

            with open(key_file, "r") as f:
                # Don't strip private key - preserve exact format including trailing newline
                private_key = f.read()

            return {
                "success": True,
                "public_key": public_key,
                "private_key": private_key,
            }
    except Exception as e:
        logger.error("Failed to generate SSH key pair", error=str(e))
        return {"success": False, "error": str(e)}


async def _ssh_server_banner(host: str, port: int) -> str:
    """Return the server's ``SSH-`` identification line, or "".

    RFC 4253 lets a server send other lines first, so skip up to 20 of them.
    readline() is capped by the stream's 64 KiB limit; wait_for bounds time.
    """

    async def read_identification(reader: asyncio.StreamReader) -> bytes:
        for _ in range(21):  # 20 skipped lines, then the identification line
            line = await reader.readline()
            if not line or line.startswith(b"SSH-"):
                return line
        return b""

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=5
        )
        try:
            line = await asyncio.wait_for(read_identification(reader), timeout=5)
        finally:
            writer.close()
        return line.decode(errors="replace").strip()
    except (OSError, ValueError, asyncio.TimeoutError):
        return ""


def _is_windows_ssh_banner(banner: str) -> bool:
    """True for Win32-OpenSSH. Only the software id counts, not the comment."""
    software = banner.split(" ", 1)[0]
    return "OpenSSH_for_Windows" in software


# Appends the key to the user's authorized_keys and, for members of the local
# Administrators group (S-1-5-32-544), to administrators_authorized_keys too:
# the stock sshd_config reads only that file for admins, and only while it is
# restricted to Administrators and SYSTEM. SIDs keep this locale independent.
_WINDOWS_INSTALL_KEY_PS = r"""
$ErrorActionPreference = 'Stop'
$key = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd().Trim()))
$files = @("$env:USERPROFILE\.ssh\authorized_keys")
$admin = [bool](whoami /groups | Select-String 'S-1-5-32-544')
$adminFile = "$env:ProgramData\ssh\administrators_authorized_keys"
if ($admin) { $files += $adminFile }
foreach ($f in $files) {
  New-Item -ItemType Directory -Force -Path (Split-Path $f) | Out-Null
  $lines = @()
  if (Test-Path -LiteralPath $f -PathType Leaf) { $lines = @(Get-Content -LiteralPath $f) }
  if ($lines -notcontains $key) { [IO.File]::AppendAllText($f, "`n$key`n") }
}
if ($admin) {
  $allowed = 'S-1-5-32-544', 'S-1-5-18'
  icacls.exe $adminFile /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "icacls failed on $adminFile" }
  # /grant leaves other principals' explicit entries; sshd refuses the file then.
  $others = (Get-Acl -LiteralPath $adminFile).Access |
    ForEach-Object { $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } |
    Where-Object { $allowed -notcontains $_ } | Sort-Object -Unique
  foreach ($sid in $others) {
    icacls.exe $adminFile /remove "*$sid" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls could not remove $sid from $adminFile" }
  }
}
"""


# Base64 UTF-16LE for ``powershell -EncodedCommand``, so it survives either
# default shell (cmd or PowerShell) untouched. The key is not in it: it goes
# over stdin as base64, which keeps the command a fixed size under cmd.exe's
# 8191-character limit (an RSA-8192 key would push it past) and keeps every
# character of the key comment out of PowerShell source.
_WINDOWS_INSTALL_KEY_COMMAND = base64.b64encode(
    _WINDOWS_INSTALL_KEY_PS.encode("utf-16-le")
).decode()


async def deploy_ssh_key_with_copy_id(
    ssh_key: SSHKey,
    host: str,
    username: str,
    password: str,
    port: int = 22,
    use_sftp_mode: bool = True,
) -> Dict[str, Any]:
    """Deploy SSH key using ssh-copy-id"""
    try:
        destination = ssh_destination(username, host)

        # Decrypt private key
        private_key = decrypt_secret(ssh_key.private_key)

        # Ensure private key ends with newline (required by SSH)
        if not private_key.endswith("\n"):
            private_key += "\n"

        # Ensure SSH keys directory exists
        os.makedirs(settings.ssh_keys_dir, mode=0o700, exist_ok=True)

        # Generate unique filename based on key ID and hash
        key_hash = hashlib.md5(f"{ssh_key.id}_{host}_{username}".encode()).hexdigest()[
            :8
        ]
        key_filename = f"key_{ssh_key.id}_{key_hash}"
        key_file_path = os.path.join(settings.ssh_keys_dir, key_filename)

        # Write private key to persistent directory
        with open(key_file_path, "w") as f:
            f.write(private_key)
        os.chmod(key_file_path, 0o600)

        # Write public key (ssh-copy-id needs both)
        pub_file_path = f"{key_file_path}.pub"
        with open(pub_file_path, "w") as f:
            f.write(ssh_key.public_key)
        os.chmod(pub_file_path, 0o644)

        logger.info(
            "ssh_key_files_created",
            key_id=ssh_key.id,
            key_file=key_file_path,
            pub_file=pub_file_path,
        )

        # sshpass -e reads the password from SSHPASS in this subprocess's env,
        # keeping it out of argv (visible to anyone via ps or /proc/<pid>/cmdline)
        stdin_data = None
        if _is_windows_ssh_banner(await _ssh_server_banner(host, port)):
            stdin_data = base64.b64encode(ssh_key.public_key.strip().encode()) + b"\n"
            # ssh-copy-id needs a POSIX shell (or SFTP chmod) and writes
            # ~/.ssh/authorized_keys, which Windows sshd ignores for admins.
            cmd = [
                "sshpass",
                "-e",
                "ssh",
                *host_key_ssh_opts(None),
                "-o",
                "ConnectTimeout=10",
                "-p",
                str(port),
                destination,
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                _WINDOWS_INSTALL_KEY_COMMAND,
            ]
        else:
            cmd = ["sshpass", "-e", "ssh-copy-id"]

            # SFTP mode is required by some servers (Hetzner Storage Box) but
            # breaks others (Synology NAS)
            if use_sftp_mode:
                cmd.append("-s")

            cmd.extend(
                [
                    "-i",
                    key_file_path,
                    *host_key_ssh_opts(None),
                    "-o",
                    "ConnectTimeout=10",
                    "-p",
                    str(port),
                    destination,
                ]
            )

        command_line = " ".join(cmd)
        logger.info(
            "ssh_key_deployment_started",
            host=host,
            username=username,
            port=port,
            command=command_line,
        )

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_data else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "SSHPASS": password},
        )

        stdout, stderr = await asyncio.wait_for(
            process.communicate(stdin_data), timeout=30
        )

        if process.returncode == 0:
            logger.info(
                "ssh_key_deployed",
                host=host,
                username=username,
                port=port,
                key_file=key_file_path,
            )
            return {
                "success": True,
                "output": stdout.decode(),
                "error": None,
                "key_file": key_file_path,
            }
        else:
            stdout_str = stdout.decode() if stdout else ""
            stderr_str = stderr.decode() if stderr else ""
            error_msg = stderr_str or "Deployment failed"

            # Parse common SSH errors for better user feedback
            if "Connection refused" in error_msg:
                error_summary = (
                    f"Cannot connect to {host}:{port} - SSH service may not be running"
                )
                helpful_hint = (
                    "Check if SSH server is running and firewall allows connections"
                )
            elif _is_ssh_dns_resolution_error(error_msg):
                error_summary = f"Host did not resolve: {host}"
                helpful_hint = "Check the saved host value, DNS records/resolvers, provider sub-account existence, and container/runtime DNS."
            elif "Permission denied" in error_msg:
                error_summary = (
                    f"Authentication failed for {username}@{host} - incorrect password"
                )
                helpful_hint = (
                    "Verify the password is correct and user exists on remote system"
                )
            elif "Host key verification failed" in error_msg:
                error_summary = f"Host key verification failed for {host}"
                helpful_hint = "Remove old host key or disable StrictHostKeyChecking"
            elif "timeout" in error_msg.lower() or "timed out" in error_msg.lower():
                error_summary = f"Connection timeout to {host}:{port}"
                helpful_hint = "Check network connectivity and firewall rules"
            elif "No route to host" in error_msg:
                error_summary = f"Network unreachable - cannot route to {host}"
                helpful_hint = "Verify the host IP address and network configuration"
            else:
                error_summary = "SSH key deployment failed"
                helpful_hint = "Check SSH server logs for more details"

            logger.error(
                "ssh_key_deployment_failed",
                host=host,
                username=username,
                port=port,
                command=command_line,
                key_file=key_file_path,
                return_code=process.returncode,
                error_summary=error_summary,
                helpful_hint=helpful_hint,
                stdout=stdout_str[:500] if stdout_str else None,
                stderr=stderr_str[:500] if stderr_str else None,
                full_error=error_msg,
            )
            return {
                "success": False,
                "output": stdout_str,
                "error": f"{error_summary}. {helpful_hint}\n\nDetails: {error_msg}",
                "key_file": key_file_path,
            }
    except asyncio.TimeoutError:
        logger.error(
            "ssh_key_deployment_timeout",
            host=host,
            username=username,
            port=port,
            timeout=30,
        )
        return {
            "success": False,
            "error": f"SSH key deployment timed out after 30 seconds. Server may be slow or unresponsive.",
        }
    except Exception as e:
        logger.error(
            "ssh_key_deployment_exception",
            host=host,
            username=username,
            port=port,
            error_type=type(e).__name__,
            error_message=str(e),
            error_details=repr(e),
        )
        return {
            "success": False,
            "error": f"Unexpected error during SSH key deployment: {str(e)}",
        }


async def test_ssh_key_connection(
    ssh_key: SSHKey, host: str, username: str, port: int
) -> Dict[str, Any]:
    """Test SSH connection using the specified key"""
    try:
        destination = ssh_destination(username, host)

        # Decrypt private key
        private_key = decrypt_secret(ssh_key.private_key)

        # Ensure private key ends with newline (required by SSH)
        if not private_key.endswith("\n"):
            private_key += "\n"

        # Ensure SSH keys directory exists
        os.makedirs(settings.ssh_keys_dir, mode=0o700, exist_ok=True)

        # Generate unique filename based on key ID and hash
        key_hash = hashlib.md5(f"{ssh_key.id}_{host}_{username}".encode()).hexdigest()[
            :8
        ]
        key_filename = f"key_{ssh_key.id}_{key_hash}"
        key_file_path = os.path.join(settings.ssh_keys_dir, key_filename)

        # Write private key to persistent directory
        with open(key_file_path, "w") as f:
            f.write(private_key)

        # Set correct permissions for SSH private key
        os.chmod(key_file_path, 0o600)

        # Write public key (required for SSH to validate key pair)
        pub_file_path = f"{key_file_path}.pub"
        with open(pub_file_path, "w") as f:
            f.write(ssh_key.public_key)
        os.chmod(pub_file_path, 0o644)

        logger.info(
            "ssh_key_file_created_for_test",
            key_id=ssh_key.id,
            key_file=key_file_path,
            pub_file=pub_file_path,
        )

        # Test SSH connection using 'pwd' command (more compatible with restricted shells like Hetzner Storage Box)
        cmd = [
            "ssh",
            "-i",
            key_file_path,
            *host_key_ssh_opts(None),
            "-o",
            "LogLevel=ERROR",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "NumberOfPasswordPrompts=0",
            "-o",
            "ConnectTimeout=10",
            "-p",
            str(port),
            "--",
            destination,
            "pwd",
        ]

        cmd_str = " ".join(cmd)
        logger.info(
            "ssh_connection_test_started",
            host=host,
            username=username,
            port=port,
            command=cmd_str,
        )

        try:
            # stdin must be closed: a key forced to `command="borg serve ..."`
            # runs borg serve for this probe too, and borg serve waits on
            # stdin until EOF.
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)

            if process.returncode == 0:
                logger.info(
                    "ssh_connection_test_successful",
                    host=host,
                    username=username,
                    port=port,
                    key_file=key_file_path,
                )
                return {
                    "success": True,
                    "message": "backend.success.ssh.connectionTestSuccess",
                    "output": stdout.decode().strip(),
                    "key_file": key_file_path,
                }
            elif process.returncode != SSH_CLIENT_FAILURE_EXIT_CODE:
                # ssh itself failed (auth, DNS, refused, host key) only on 255.
                # Any other status is the remote side refusing `pwd`: a
                # restricted shell (Hetzner, rsync.net) or a forced-command key
                # that only allows `borg serve`. The key authenticated, so the
                # connection is fine for Borg; browsing and storage info are not.
                logger.info(
                    "ssh_connection_test_successful_restricted",
                    host=host,
                    username=username,
                    port=port,
                    return_code=process.returncode,
                    stderr=stderr.decode(errors="replace")[:500] if stderr else None,
                )
                return {
                    "success": True,
                    "restricted": True,
                    "message": "backend.success.ssh.connectionTestSuccessRestricted",
                    "output": stdout.decode(errors="replace").strip(),
                    "key_file": key_file_path,
                }
            else:
                stdout_str = stdout.decode() if stdout else ""
                stderr_str = stderr.decode() if stderr else ""
                error_msg = stderr_str or stdout_str or "SSH connection failed"

                # Parse common errors with helpful hints
                if _is_ssh_dns_resolution_error(error_msg):
                    error_summary = f"Host did not resolve: {host}"
                    helpful_hint = "Check the saved host value, DNS records/resolvers, provider sub-account existence, and container/runtime DNS."
                elif "Connection refused" in error_msg:
                    error_summary = (
                        f"Cannot connect to {host}:{port} - SSH service not accessible"
                    )
                    helpful_hint = "Verify SSH server is running and port is correct"
                elif "Permission denied" in error_msg:
                    if "publickey" in error_msg:
                        error_summary = f"SSH key not authorized on {host}"
                        helpful_hint = "The public key is not in ~/.ssh/authorized_keys on the remote server"
                    else:
                        error_summary = f"Authentication failed on {host}"
                        helpful_hint = "Key-based authentication rejected by server"
                elif "Host key verification failed" in error_msg:
                    error_summary = f"Host key verification failed for {host}"
                    helpful_hint = "Host key has changed - remove from known_hosts or disable verification"
                elif "timeout" in error_msg.lower() or "timed out" in error_msg.lower():
                    error_summary = f"Connection timeout to {host}:{port}"
                    helpful_hint = "Check network connectivity, firewall rules, and host is reachable"
                elif "No route to host" in error_msg:
                    error_summary = f"Cannot route to {host}"
                    helpful_hint = "Host is unreachable - check IP address and routing"
                elif "Load key" in error_msg and "error in libcrypto" in error_msg:
                    error_summary = "Invalid SSH key format or permissions"
                    helpful_hint = (
                        "Key file may be corrupted or have incorrect permissions"
                    )
                else:
                    error_summary = "SSH connection test failed"
                    helpful_hint = "Check SSH server configuration and logs"

                logger.error(
                    "ssh_connection_test_failed",
                    host=host,
                    username=username,
                    port=port,
                    command=cmd_str,
                    key_file=key_file_path,
                    return_code=process.returncode,
                    error_summary=error_summary,
                    helpful_hint=helpful_hint,
                    stdout=stdout_str[:500] if stdout_str else None,
                    stderr=stderr_str[:500] if stderr_str else None,
                    full_error=error_msg,
                )
                return {
                    "success": False,
                    "error": f"{error_summary}. {helpful_hint}\n\nDetails: {error_msg}",
                    "return_code": process.returncode,
                    "key_file": key_file_path,
                }
        except Exception as inner_error:
            logger.error(
                "ssh_connection_test_inner_exception",
                error_type=type(inner_error).__name__,
                error=str(inner_error),
                key_file=key_file_path,
            )
            raise
    except asyncio.TimeoutError:
        logger.error(
            "ssh_connection_test_timeout",
            host=host,
            username=username,
            port=port,
            timeout=15,
        )
        return {
            "success": False,
            "error": f"SSH connection test timed out after 15 seconds. Host may be unreachable or very slow.",
        }
    except Exception as e:
        logger.error(
            "ssh_connection_test_exception",
            host=host,
            username=username,
            port=port,
            error_type=type(e).__name__,
            error_message=str(e),
            error_details=repr(e),
        )
        return {
            "success": False,
            "error": f"Unexpected error during SSH connection test: {str(e)}",
        }


# Remote Backup Source Management


@router.patch("/connections/{connection_id}/backup-source")
async def toggle_backup_source(
    connection_id: int, enable: bool, db: Session = Depends(get_db)
):
    """Enable/disable SSH connection as backup source and verify Borg installation"""
    try:
        from app.services.remote_backup_service import remote_backup_service

        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        # If enabling, verify borg is installed on remote host
        if enable:
            logger.info("Verifying Borg on remote host", connection_id=connection_id)
            result = await remote_backup_service.verify_remote_borg(connection_id)

            if not result["installed"]:
                error_msg = result.get("error", "Borg is not installed on remote host")
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.ssh.cannotEnableAsBackupSource",
                        "params": {"error": error_msg},
                    },
                )

            # Update connection with borg info
            connection.is_backup_source = True
            connection.borg_version = result["version"]
            connection.borg_binary_path = result["path"]
            connection.last_borg_check = datetime.utcnow()

            logger.info(
                "Enabled SSH connection as backup source",
                connection_id=connection_id,
                borg_version=result["version"],
            )
        else:
            # Disable backup source
            connection.is_backup_source = False
            logger.info(
                "Disabled SSH connection as backup source", connection_id=connection_id
            )

        db.commit()

        return {
            "success": True,
            "is_backup_source": connection.is_backup_source,
            "borg_version": connection.borg_version,
            "borg_binary_path": connection.borg_binary_path,
            "last_borg_check": serialize_datetime(connection.last_borg_check)
            if connection.last_borg_check
            else None,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to toggle backup source", connection_id=connection_id, error=str(e)
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedToggleBackupSource",
                "params": {"error": str(e)},
            },
        )


@router.get("/connections/backup-sources")
def list_backup_sources(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """List all SSH connections enabled as backup sources"""
    try:
        sources = (
            db.query(SSHConnection).filter(SSHConnection.is_backup_source == True).all()
        )

        return {
            "sources": [
                {
                    "id": s.id,
                    "name": f"{s.username}@{s.host}:{s.port}",
                    "host": s.host,
                    "username": s.username,
                    "port": s.port,
                    "borg_version": s.borg_version,
                    "borg_binary_path": s.borg_binary_path,
                    "last_borg_check": serialize_datetime(s.last_borg_check)
                    if s.last_borg_check
                    else None,
                    "status": s.status,
                }
                for s in sources
            ]
        }
    except Exception as e:
        logger.error("Failed to list backup sources", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedListBackupSources",
                "params": {"error": str(e)},
            },
        )


@router.post("/connections/{connection_id}/verify-borg")
async def verify_borg_installation(connection_id: int, db: Session = Depends(get_db)):
    """Verify Borg is installed on remote host"""
    try:
        from app.services.remote_backup_service import remote_backup_service

        connection = (
            db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
        )
        if not connection:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.ssh.sshConnectionNotFound"},
            )

        logger.info("Verifying Borg installation", connection_id=connection_id)
        result = await remote_backup_service.verify_remote_borg(connection_id)

        # Update connection with latest borg info if successful
        if result["installed"]:
            connection.borg_version = result["version"]
            connection.borg_binary_path = result["path"]
            connection.last_borg_check = datetime.utcnow()
            db.commit()

        return {
            "installed": result["installed"],
            "version": result.get("version"),
            "path": result.get("path"),
            "error": result.get("error"),
            "last_check": serialize_datetime(datetime.utcnow()),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to verify Borg installation",
            connection_id=connection_id,
            error=str(e),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.ssh.failedVerifyBorgInstallation",
                "params": {"error": str(e)},
            },
        )
