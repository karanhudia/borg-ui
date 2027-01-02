"""Borg 2 repository endpoints — mounted at /api/v2/repositories/

Handles create (rcreate), import, info, and delete for Borg 2 repositories.
The borg2 core wrapper is the ONLY borg binary interaction here — never borg.py.
"""

import json
import os
import re

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Any, Optional
import structlog

from app.api.repositories import _reject_unsafe_repository_location
from app.core.security import require_role_dependency
from app.database.database import (
    end_read_keeping_loaded,
    end_read_loaded,
    get_db,
    run_off_loop,
    run_transaction_off_loop,
)
from app.database.models import User, Repository, SSHConnection, SystemSettings
from app.core.security import check_repo_access, get_current_user
from app.core.features import require_feature
from app.core.borg2 import (
    borg2,
    BORG2_ENCRYPTION_MODES,
    borg1_ssh_address_host,
    borg2_ssh_repository_url,
    borg2_unreadable_repository_detail,
    normalize_repo_info_encryption,
)
from app.core.borg_errors import (
    is_repository_exists_failure,
    repository_failure_status,
)
from app.services.repository_info_sync import sync_archive_stats_from_info
from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
from app.services.repository_command_lock import run_serialized_repository_command
from app.services.repository_executor import (
    is_agent_executor,
    queue_agent_repository_operation_job,
    wait_for_agent_repository_operation_job,
)
from app.services.v2.repository_service import repository_v2_service
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
)
from app.utils.archive_job_metadata import enrich_archives_with_backup_metadata
from app.utils.borg_flags import borg_flags_validator
from app.utils.source_locations import legacy_source_fields, normalize_source_locations

logger = structlog.get_logger()
router = APIRouter(tags=["Repositories v2"], dependencies=[require_feature("borg_v2")])


# ── Pydantic schemas ───────────────────────────────────────────────────────────


class RepositoryV2Create(BaseModel):
    name: str
    path: str
    encryption: str = "repokey-aes-ocb"
    compression: str = "lz4"
    passphrase: Optional[str] = None
    connection_id: Optional[int] = None
    remote_path: Optional[str] = None
    source_directories: Optional[list[str]] = None
    source_locations: Optional[list[dict[str, Any]]] = None
    exclude_patterns: Optional[list[str]] = None
    mode: str = "full"
    bypass_lock: bool = False
    custom_flags: Optional[str] = None
    _validate_custom_flags = borg_flags_validator("custom_flags", "create", 2)
    upload_ratelimit_kib: Optional[int] = None
    pre_backup_script: Optional[str] = None
    post_backup_script: Optional[str] = None
    pre_hook_timeout: int = 300
    post_hook_timeout: int = 300
    continue_on_hook_failure: bool = False
    skip_on_hook_failure: bool = False
    pre_restore_script: Optional[str] = None
    post_restore_script: Optional[str] = None
    pre_restore_hook_timeout: int = 300
    post_restore_hook_timeout: int = 300
    continue_on_restore_hook_failure: bool = False
    source_connection_id: Optional[int] = None


class RepositoryV2Import(BaseModel):
    name: str
    path: str
    encryption: str = "repokey-aes-ocb"
    passphrase: Optional[str] = None
    compression: str = "lz4"
    connection_id: Optional[int] = None
    remote_path: Optional[str] = None
    source_directories: Optional[list[str]] = None
    source_locations: Optional[list[dict[str, Any]]] = None
    exclude_patterns: Optional[list[str]] = None
    mode: str = "full"
    bypass_lock: bool = False
    custom_flags: Optional[str] = None
    _validate_custom_flags = borg_flags_validator("custom_flags", "create", 2)
    upload_ratelimit_kib: Optional[int] = None
    pre_backup_script: Optional[str] = None
    post_backup_script: Optional[str] = None
    pre_hook_timeout: int = 300
    post_hook_timeout: int = 300
    continue_on_hook_failure: bool = False
    skip_on_hook_failure: bool = False
    pre_restore_script: Optional[str] = None
    post_restore_script: Optional[str] = None
    pre_restore_hook_timeout: int = 300
    post_restore_hook_timeout: int = 300
    continue_on_restore_hook_failure: bool = False
    source_connection_id: Optional[int] = None
    keyfile_content: Optional[str] = None


# ── Helpers ────────────────────────────────────────────────────────────────────


def _get_init_timeout(db: Session) -> int:
    sys_settings = db.query(SystemSettings).first()
    if sys_settings and sys_settings.init_timeout:
        return sys_settings.init_timeout
    return 300


def _get_info_timeout(db: Session) -> int:
    sys_settings = db.query(SystemSettings).first()
    if sys_settings and sys_settings.info_timeout:
        return sys_settings.info_timeout
    return 600


def _get_accessible_borg2_repository(
    db: Session, current_user: User, repo_id: int
) -> Repository:
    repo = (
        db.query(Repository)
        .filter(Repository.id == repo_id, Repository.borg_version == 2)
        .first()
    )
    if not repo:
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.repo.notFound"}
        )
    check_repo_access(db, current_user, repo, "viewer")
    return repo


async def _refuse_before_turn(db: Session, current_user: User, repo_id: int) -> None:
    """Raise the 404/403 before the request waits for the repository's turn.

    The read runs in a thread and is ended again, so the wait holds no
    connection."""
    end_read_keeping_loaded(db, current_user)
    try:
        await run_off_loop(_get_accessible_borg2_repository, db, current_user, repo_id)
    finally:
        end_read_keeping_loaded(db, current_user)


def _validate_upload_ratelimit_kib(value: Optional[int]) -> None:
    if value is not None and value <= 0:
        raise HTTPException(
            status_code=422,
            detail={"key": "backend.errors.repo.invalidUploadLimit"},
        )


def _resolve_bypass_lock(repo: Repository, db: Session, setting_name: str) -> bool:
    system_settings = db.query(SystemSettings).first()
    return bool(
        repo.bypass_lock
        or (system_settings and getattr(system_settings, setting_name, False))
    )


def _is_borg2_remote_protocol_mismatch(result: dict) -> bool:
    stderr = result.get("stderr", "") or ""
    return "InvalidRPCMethod" in stderr or bool(
        re.search(r"RPC method .+ is not valid", stderr)
    )


def _borg2_failure_detail(result: dict, fallback_key: str) -> dict[str, Any]:
    if _is_borg2_remote_protocol_mismatch(result):
        return {"key": "backend.errors.repo.remoteBorg2Incompatible"}

    error = result.get("stderr") or result.get("error") or result.get("stdout") or ""
    unreadable = borg2_unreadable_repository_detail(error)
    if unreadable:
        return unreadable
    return {
        "key": fallback_key,
        "params": {"error": error},
    }


def _normalize_source_payload(
    *,
    source_locations: Optional[list[dict[str, Any]]],
    source_connection_id: Optional[int],
    source_directories: Optional[list[str]],
) -> tuple[list[dict[str, Any]], Optional[int], list[str]]:
    try:
        normalized = normalize_source_locations(
            source_locations,
            source_type="remote" if source_connection_id else "local",
            source_ssh_connection_id=source_connection_id,
            source_directories=source_directories,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"key": "backend.errors.repo.sourceConnectionRequired"},
        ) from exc

    if not normalized:
        return [], source_connection_id, source_directories or []

    _source_type, legacy_connection_id, flattened_paths = legacy_source_fields(
        normalized
    )
    return normalized, legacy_connection_id, flattened_paths


def _resolve_repository_target(
    path: str, connection_id: Optional[int], db: Session
) -> tuple[str, Optional[int]]:
    repo_path = path.strip()
    if not connection_id:
        _reject_unsafe_repository_location(repo_path)
        # Borg 2 reads Borg 1's `[user@]host:path` as a local directory.
        host = borg1_ssh_address_host(repo_path)
        if host is not None:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.repo.borg1OnlySshAddress",
                    "params": {"host": host},
                },
            )
        return repo_path, None

    conn = db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
    if not conn:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.repo.sshConnectionNotFound"},
        )
    # A row from before the user and host were checked on input.
    _reject_unsafe_repository_location(f"ssh://{conn.username}@{conn.host}")

    return (
        borg2_ssh_repository_url(
            repo_path,
            {
                "host": conn.host,
                "username": conn.username,
                "port": conn.port,
                "ssh_path_prefix": conn.ssh_path_prefix,
            },
        ),
        conn.ssh_key_id,
    )


def _borg_keyfile_name(repo_path: str) -> str:
    """Derive a stable keyfile filename from the repository path."""
    path = (
        repo_path[len("ssh://") :]
        if repo_path.startswith("ssh://")
        else repo_path.lstrip("/")
    )
    return re.sub(r"[^a-zA-Z0-9]", "_", path)


async def _rcreate(
    path: str,
    encryption: str,
    passphrase: Optional[str],
    ssh_key_id: Optional[int],
    remote_path: Optional[str],
    init_timeout: int,
) -> dict:
    """Run borg2 rcreate with proper SSH env if needed."""
    result = await repository_v2_service.initialize_repository(
        path=path,
        encryption=encryption,
        passphrase=passphrase,
        ssh_key_id=ssh_key_id,
        remote_path=remote_path,
        init_timeout=init_timeout,
    )
    result["already_existed"] = is_repository_exists_failure(result)
    return result


async def _rinfo(
    path: str,
    passphrase: Optional[str],
    ssh_key_id: Optional[int],
    remote_path: Optional[str],
    timeout: int,
) -> dict:
    """Run borg2 repo-info with proper SSH env if needed."""
    return await repository_v2_service.verify_repository(
        path=path,
        passphrase=passphrase,
        ssh_key_id=ssh_key_id,
        remote_path=remote_path,
        timeout=timeout,
    )


# ── Routes ─────────────────────────────────────────────────────────────────────


@router.get("/encryption-modes")
def list_encryption_modes(current_user: User = Depends(get_current_user)):
    """Return supported encryption modes for Borg 2 repositories."""
    return {"encryption_modes": BORG2_ENCRYPTION_MODES}


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_repository(
    data: RepositoryV2Create,
    current_user: User = Depends(
        require_role_dependency(
            "admin", detail_key="backend.errors.repo.adminAccessRequired"
        )
    ),
    db: Session = Depends(get_db),
):
    """Create and initialise a new Borg 2 repository (borg2 rcreate)."""
    _validate_upload_ratelimit_kib(data.upload_ratelimit_kib)
    if not current_user.is_admin:
        raise HTTPException(
            status_code=403, detail={"key": "backend.errors.repo.adminAccessRequired"}
        )

    if data.encryption not in BORG2_ENCRYPTION_MODES:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.invalidEncryption",
                "params": {"mode": data.encryption, "valid": BORG2_ENCRYPTION_MODES},
            },
        )

    repo_path, ssh_key_id = _resolve_repository_target(
        data.path, data.connection_id, db
    )

    # Check for duplicate name/path
    if db.query(Repository).filter(Repository.name == data.name).first():
        raise HTTPException(
            status_code=409, detail={"key": "backend.errors.repo.nameExists"}
        )
    if db.query(Repository).filter(Repository.path == repo_path).first():
        raise HTTPException(
            status_code=409, detail={"key": "backend.errors.repo.pathExists"}
        )

    init_timeout = _get_init_timeout(db)

    logger.info(
        "Initialising borg2 repository", path=repo_path, encryption=data.encryption
    )
    result = await _rcreate(
        path=repo_path,
        encryption=data.encryption,
        passphrase=data.passphrase,
        ssh_key_id=ssh_key_id,
        remote_path=data.remote_path,
        init_timeout=init_timeout,
    )

    if not result["success"] and not result.get("already_existed"):
        logger.error("borg2 rcreate failed", stderr=result["stderr"])
        raise HTTPException(
            status_code=repository_failure_status(result),
            detail=_borg2_failure_detail(result, "backend.errors.repo.initFailed"),
        )

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_source_payload(
        source_locations=data.source_locations,
        source_connection_id=data.source_connection_id,
        source_directories=data.source_directories,
    )
    source_dirs_json = json.dumps(source_directories) if source_directories else None
    source_locations_json = json.dumps(source_locations) if source_locations else None
    exclude_patterns_json = (
        json.dumps(data.exclude_patterns) if data.exclude_patterns else None
    )

    repo = Repository(
        name=data.name,
        path=repo_path,
        encryption=data.encryption,
        compression=data.compression,
        passphrase=data.passphrase,
        source_directories=source_dirs_json,
        exclude_patterns=exclude_patterns_json,
        connection_id=data.connection_id,
        remote_path=data.remote_path,
        mode=data.mode,
        bypass_lock=data.bypass_lock,
        custom_flags=data.custom_flags,
        upload_ratelimit_kib=data.upload_ratelimit_kib,
        pre_backup_script=data.pre_backup_script,
        post_backup_script=data.post_backup_script,
        pre_hook_timeout=data.pre_hook_timeout,
        post_hook_timeout=data.post_hook_timeout,
        continue_on_hook_failure=data.continue_on_hook_failure,
        pre_restore_script=data.pre_restore_script,
        post_restore_script=data.post_restore_script,
        pre_restore_hook_timeout=data.pre_restore_hook_timeout,
        post_restore_hook_timeout=data.post_restore_hook_timeout,
        continue_on_restore_hook_failure=data.continue_on_restore_hook_failure,
        skip_on_hook_failure=data.skip_on_hook_failure,
        source_ssh_connection_id=source_connection_id,
        source_locations=source_locations_json,
        has_keyfile=data.encryption.startswith("keyfile-"),
        borg_version=2,
        repository_type="ssh" if data.connection_id else "local",
    )
    db.add(repo)
    db.commit()
    db.refresh(repo)

    logger.info(
        "Borg2 repository created",
        repo_id=repo.id,
        path=repo.path,
        already_existed=result.get("already_existed"),
    )
    return {
        "id": repo.id,
        "name": repo.name,
        "path": repo.path,
        "borg_version": 2,
        "upload_ratelimit_kib": repo.upload_ratelimit_kib,
        "already_existed": result.get("already_existed", False),
        "message": "backend.success.repo.created",
    }


@router.post("/import", status_code=status.HTTP_201_CREATED)
async def import_repository(
    data: RepositoryV2Import,
    current_user: User = Depends(
        require_role_dependency(
            "admin", detail_key="backend.errors.repo.adminAccessRequired"
        )
    ),
    db: Session = Depends(get_db),
):
    """Import an existing Borg 2 repository (no rcreate — repo already exists)."""
    _validate_upload_ratelimit_kib(data.upload_ratelimit_kib)
    if not current_user.is_admin:
        raise HTTPException(
            status_code=403, detail={"key": "backend.errors.repo.adminAccessRequired"}
        )

    # Check for duplicate name/path
    if db.query(Repository).filter(Repository.name == data.name).first():
        raise HTTPException(
            status_code=409, detail={"key": "backend.errors.repo.nameExists"}
        )

    repo_path, ssh_key_id = _resolve_repository_target(
        data.path, data.connection_id, db
    )

    if db.query(Repository).filter(Repository.path == repo_path).first():
        raise HTTPException(
            status_code=409, detail={"key": "backend.errors.repo.pathExists"}
        )

    keyfile_path = None
    if data.keyfile_content:
        keyfile_dir = os.path.join(os.path.expanduser("~"), ".config", "borg", "keys")
        os.makedirs(keyfile_dir, exist_ok=True)
        keyfile_path = os.path.join(keyfile_dir, _borg_keyfile_name(repo_path))
        with open(keyfile_path, "w", encoding="utf-8") as f:
            f.write(data.keyfile_content)
        os.chmod(keyfile_path, 0o600)

    # Verify the repo is accessible with borg2 rinfo
    logger.info("Verifying borg2 repository exists", path=repo_path)
    result = await _rinfo(
        path=repo_path,
        passphrase=data.passphrase,
        ssh_key_id=ssh_key_id,
        remote_path=data.remote_path,
        timeout=_get_info_timeout(db),
    )
    if not result["success"]:
        if keyfile_path and os.path.exists(keyfile_path):
            os.unlink(keyfile_path)
        logger.error("borg2 rinfo verification failed", stderr=result["stderr"])
        raise HTTPException(
            status_code=400,
            detail=_borg2_failure_detail(
                result, "backend.errors.repo.verificationFailed"
            ),
        )

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_source_payload(
        source_locations=data.source_locations,
        source_connection_id=data.source_connection_id,
        source_directories=data.source_directories,
    )
    source_dirs_json = json.dumps(source_directories) if source_directories else None
    source_locations_json = json.dumps(source_locations) if source_locations else None
    exclude_patterns_json = (
        json.dumps(data.exclude_patterns) if data.exclude_patterns else None
    )

    repo = Repository(
        name=data.name,
        path=repo_path,
        encryption=data.encryption,
        compression=data.compression,
        passphrase=data.passphrase,
        source_directories=source_dirs_json,
        exclude_patterns=exclude_patterns_json,
        connection_id=data.connection_id,
        remote_path=data.remote_path,
        mode=data.mode,
        bypass_lock=data.bypass_lock,
        custom_flags=data.custom_flags,
        upload_ratelimit_kib=data.upload_ratelimit_kib,
        pre_backup_script=data.pre_backup_script,
        post_backup_script=data.post_backup_script,
        pre_hook_timeout=data.pre_hook_timeout,
        post_hook_timeout=data.post_hook_timeout,
        continue_on_hook_failure=data.continue_on_hook_failure,
        pre_restore_script=data.pre_restore_script,
        post_restore_script=data.post_restore_script,
        pre_restore_hook_timeout=data.pre_restore_hook_timeout,
        post_restore_hook_timeout=data.post_restore_hook_timeout,
        continue_on_restore_hook_failure=data.continue_on_restore_hook_failure,
        skip_on_hook_failure=data.skip_on_hook_failure,
        source_ssh_connection_id=source_connection_id,
        source_locations=source_locations_json,
        has_keyfile=bool(keyfile_path),
        borg_version=2,
        repository_type="ssh" if data.connection_id else "local",
    )
    db.add(repo)
    db.commit()
    db.refresh(repo)

    logger.info("Borg2 repository imported", repo_id=repo.id, path=repo.path)
    return {
        "id": repo.id,
        "name": repo.name,
        "path": repo.path,
        "borg_version": 2,
        "upload_ratelimit_kib": repo.upload_ratelimit_kib,
        "message": "backend.success.repo.imported",
    }


async def _agent_repo_read(
    db: Session,
    repo: Repository,
    *,
    job_kind: str,
    operation: Optional[dict] = None,
    timeout_seconds: Optional[int] = None,
) -> dict:
    """Run a repository read op (info/rinfo) on the managed agent, return result."""
    agent_job = queue_agent_repository_operation_job(
        db, repo, job_kind=job_kind, operation=operation
    )
    await dispatch_agent_job_best_effort(db, agent_job, repository_id=repo.id)
    wait_kwargs = {}
    if timeout_seconds is not None:
        wait_kwargs["timeout_seconds"] = timeout_seconds
    return await wait_for_agent_repository_operation_job(
        db, agent_job.id, **wait_kwargs
    )


def _parse_agent_json(result: dict) -> dict:
    try:
        return json.loads(result.get("stdout", "{}") or "{}")
    except json.JSONDecodeError:
        return {}


@router.get("/{repo_id}/info")
async def get_repository_info(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get Borg 2 repository-level information via borg2 rinfo.

    For a server repository it comes from Borg: access is checked before
    waiting for the repository's turn. The request holds no pooled connection
    while it waits for the turn or for Borg, and reads in threads meanwhile."""
    temp_key_file = None

    def prepare():
        nonlocal temp_key_file
        repo = _get_accessible_borg2_repository(db, current_user, repo_id)

        info_timeout = _get_info_timeout(db)
        if is_agent_executor(repo):
            # As before: its jobs are queued and awaited through the session.
            return repo, info_timeout, None
        bypass_lock = _resolve_bypass_lock(repo, db, "bypass_lock_on_info")
        remote_path = effective_repository_remote_path(repo)
        env, temp_key_file = build_repository_borg_env(repo, db)
        end_read_loaded(db, repo)
        return repo, info_timeout, (bypass_lock, remote_path, env)

    async def _operation():
        repo, info_timeout, command = await run_off_loop(prepare)

        if command is None:
            # Managed agent: run info + repo-info on the node and merge, mirroring
            # the server-side path below. Disk usage (du) is server/local-only and
            # unavailable for a remote agent repo, so it is omitted.
            info_result = await _agent_repo_read(
                db, repo, job_kind="repository.info", timeout_seconds=info_timeout
            )
            if not info_result.get("success", bool(info_result.get("stdout"))):
                raise HTTPException(
                    status_code=500,
                    detail=_borg2_failure_detail(
                        info_result, "backend.errors.repo.infoFailed"
                    ),
                )
            info_data = _parse_agent_json(info_result)
            rinfo_result = await _agent_repo_read(
                db, repo, job_kind="repository.rinfo", timeout_seconds=info_timeout
            )
            rinfo_data = _parse_agent_json(rinfo_result)
            if rinfo_data.get("repository") and not info_data.get("repository"):
                info_data["repository"] = rinfo_data["repository"]
            if rinfo_data.get("encryption") and not info_data.get("encryption"):
                info_data["encryption"] = rinfo_data["encryption"]
            sync_archive_stats_from_info(repo, info_data, db)
            return {
                "info": normalize_repo_info_encryption(info_data),
                "borg_version": 2,
            }

        bypass_lock, remote_path, env = command
        result = await borg2.info_repo(
            repository=repo.path,
            passphrase=repo.passphrase,
            remote_path=remote_path,
            bypass_lock=bypass_lock,
            timeout=info_timeout,
            env=env,
        )
        # No lock-error retry here. It used to re-run the command with
        # bypass_lock=True, which only ever meant "--bypass-lock" — a flag Borg 2
        # does not have. With that gone the retry would issue the identical
        # command and double the wait on every lock error, so the lock error is
        # reported as one.
        if not result["success"]:
            raise HTTPException(
                status_code=500,
                detail=_borg2_failure_detail(result, "backend.errors.repo.infoFailed"),
            )

        try:
            info_data = json.loads(result["stdout"])
        except json.JSONDecodeError:
            info_data = {"raw": result["stdout"]}

        # borg2 info --json has per-archive original_size but no repo-level disk
        # usage, and repo-info --json has cache.path only, no cache.stats like
        # borg1. Pull repository/encryption metadata from rinfo; the size is the
        # stored one (`storage` on the repository response), not a live du.
        rinfo_result = await borg2.rinfo(
            repository=repo.path,
            passphrase=repo.passphrase,
            remote_path=remote_path,
            timeout=info_timeout,
            env=env,
        )
        if rinfo_result["success"]:
            try:
                rinfo_data = json.loads(rinfo_result["stdout"])
                if rinfo_data.get("repository") and not info_data.get("repository"):
                    info_data["repository"] = rinfo_data["repository"]
                if rinfo_data.get("encryption") and not info_data.get("encryption"):
                    info_data["encryption"] = rinfo_data["encryption"]
            except json.JSONDecodeError:
                pass

        # The card renders the stored columns; sync them from the list just
        # fetched, or the dialog shows a count the card contradicts.
        await run_transaction_off_loop(
            db, sync_archive_stats_from_info, repo, info_data, db
        )

        # Normalised on the way out, not at either parse site: both `info --json`
        # and `repo-info --json` carry the block, and the merge above only fires
        # when info_data has none of its own — so normalising a source would miss
        # the case where borg2 info already supplied one.
        return {"info": normalize_repo_info_encryption(info_data), "borg_version": 2}

    try:
        await _refuse_before_turn(db, current_user, repo_id)
        return await run_serialized_repository_command(repo_id, _operation)
    finally:
        # Here, not in the thread that wrote it: a caller cancelled while that
        # thread ran never got the path.
        cleanup_temp_key_file(temp_key_file)


@router.get("/{repo_id}/archives")
@router.get("/{repo_id}/archives/live")
async def list_archives(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all archives in a Borg 2 repository, straight from borg.

    Served at `/archives/live` as well, so one client method reaches the
    live listing on both borg versions: on the v1 router that path is what
    the persisted archive index left free (see `app/api/archive_index.py`).

    As with repository info, access is checked before the turn, and no pooled
    connection is held while waiting for the turn or for Borg.
    """
    temp_key_file = None

    def prepare():
        nonlocal temp_key_file
        repo = _get_accessible_borg2_repository(db, current_user, repo_id)

        from app.database.models import SystemSettings

        system_settings = db.query(SystemSettings).first()
        bypass_lock = repo.bypass_lock or (
            system_settings and system_settings.bypass_lock_on_list
        )

        if is_agent_executor(repo):
            # As before: its job is queued and awaited through the session.
            list_timeout = (
                system_settings.list_timeout
                if system_settings and system_settings.list_timeout
                else 600
            )
            return repo, list_timeout, None
        remote_path = effective_repository_remote_path(repo)
        env, temp_key_file = build_repository_borg_env(repo, db)
        end_read_loaded(db, repo)
        return repo, None, (bypass_lock, remote_path, env)

    async def _operation():
        repo, list_timeout, command = await run_off_loop(prepare)

        if command is None:
            # Managed agent: list on the node (holds the credentials/backend);
            # the returned stdout is the same borg2 repo-list --json output.
            agent_job = queue_agent_repository_operation_job(
                db, repo, job_kind="repository.list_archives"
            )
            await dispatch_agent_job_best_effort(db, agent_job, repository_id=repo.id)
            result = await wait_for_agent_repository_operation_job(
                db, agent_job.id, timeout_seconds=list_timeout
            )
        else:
            bypass_lock, remote_path, env = command
            result = await borg2.list_archives(
                repo.path,
                passphrase=repo.passphrase,
                remote_path=remote_path,
                bypass_lock=bypass_lock,
                env=env,
            )
        if not result.get("success", bool(result.get("stdout"))):
            raise HTTPException(
                status_code=500,
                detail=_borg2_failure_detail(result, "backend.errors.repo.listFailed"),
            )

        try:
            data = json.loads(result.get("stdout", "{}"))
        except json.JSONDecodeError:
            data = {}

        # Read in a thread, which the request waits for holding no connection.
        end_read_keeping_loaded(db, repo)
        archives = await run_transaction_off_loop(
            db, enrich_archives_with_backup_metadata, data.get("archives", []), repo, db
        )
        return {"archives": archives, "borg_version": 2}

    try:
        await _refuse_before_turn(db, current_user, repo_id)
        return await run_serialized_repository_command(repo_id, _operation)
    finally:
        # Here, not in the thread that wrote it: a caller cancelled while that
        # thread ran never got the path.
        cleanup_temp_key_file(temp_key_file)


@router.get("/{repo_id}/stats")
async def get_repository_stats(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get storage statistics for a Borg 2 repository via borg2 rinfo.

    As with repository info, access is checked before the turn, and no pooled
    connection is held while waiting for the turn or for Borg.
    """
    temp_key_file = None

    def prepare():
        nonlocal temp_key_file
        repo = _get_accessible_borg2_repository(db, current_user, repo_id)

        info_timeout = _get_info_timeout(db)
        if is_agent_executor(repo):
            # As before: its job is queued and awaited through the session.
            return repo, info_timeout, None
        bypass_lock = _resolve_bypass_lock(repo, db, "bypass_lock_on_info")
        remote_path = effective_repository_remote_path(repo)
        env, temp_key_file = build_repository_borg_env(repo, db)
        end_read_loaded(db, repo)
        return repo, info_timeout, (bypass_lock, remote_path, env)

    async def _operation():
        repo, info_timeout, command = await run_off_loop(prepare)

        if command is None:
            result = await _agent_repo_read(
                db, repo, job_kind="repository.rinfo", timeout_seconds=info_timeout
            )
        else:
            bypass_lock, remote_path, env = command
            result = await borg2.rinfo(
                repository=repo.path,
                passphrase=repo.passphrase,
                remote_path=remote_path,
                bypass_lock=bypass_lock,
                timeout=info_timeout,
                env=env,
            )
        if not result.get("success", bool(result.get("stdout"))):
            raise HTTPException(
                status_code=500,
                detail=_borg2_failure_detail(result, "backend.errors.repo.infoFailed"),
            )

        try:
            stats_data = json.loads(result.get("stdout", "{}"))
        except json.JSONDecodeError:
            stats_data = {}

        return {"stats": normalize_repo_info_encryption(stats_data), "borg_version": 2}

    try:
        await _refuse_before_turn(db, current_user, repo_id)
        return await run_serialized_repository_command(repo_id, _operation)
    finally:
        # Here, not in the thread that wrote it: a caller cancelled while that
        # thread ran never got the path.
        cleanup_temp_key_file(temp_key_file)
