import secrets
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session
from dataclasses import dataclass, field
from typing import List, Literal, Optional, Dict, Any, Union
from datetime import datetime, timezone
from pathlib import Path as FilesystemPath
from types import SimpleNamespace
import structlog
import os
import asyncio
import json
import re
import shutil
import uuid

from app.core.borg_major import borg_major, is_borg2
from app.database.database import (
    SessionLocal,
    end_read_keeping_loaded,
    end_read_loaded,
    ends_read_on_return,
    get_db,
    run_off_loop,
    run_transaction_off_loop,
)
from app.database.models import (
    AgentMachine,
    Archive,
    DEFAULT_HISTORY_INDEX_EXCLUDES,
    Operation,
    OperationRcloneDetails,
    RcloneRemote,
    Repository,
    RepositoryScript,
    RepositoryStorage,
    ScheduledJob,
    ScheduledJobRepository,
    SSHKey,
    SystemSettings,
    User,
    UserRepositoryPermission,
)
from app.api.maintenance_jobs import (
    get_maintenance_job_with_repository,
    get_repository_maintenance_jobs,
    get_repository_with_access,
    serialize_job_status,
    serialize_job_summary,
)
from app.services.job_admission import lock_repository_scope
from app.services.operations.maintenance_start import (
    active_maintenance_operation,
    start_maintenance,
)
from app.services.operations.job_facade import MaintenanceJobFacade
from app.services.operations.enqueue import enqueue, wake_runner
from app.services.operations.rclone_facade import RcloneSyncFacade
from app.services.operations.index_mode import MODE_KINDS, indexes_history
from app.services.operations.index_mode import mode_of as index_mode_of
from app.services.operations.reconcile import enqueue_reconcile_run
from app.services.operations.archive_sync_health import archive_sync_warnings
from app.services.operations.runner import operation_runner
from app.services.operations.repository_status import (
    LastRuns,
    StorageSummary,
    last_runs,
    storage_summaries,
)
from app.core.authorization import authorize_request
from app.core.security import (
    check_repo_access,
    get_current_user,
    require_any_role,
    require_browser_session,
    verify_password,
)
from app.core.borg import BorgInterface
from app.core.borg_router import BorgRouter
from app.core.borg_errors import (
    bounded_operation_diagnostic,
    is_lock_error,
    is_repository_exists_failure,
    repository_failure_status,
)
from app.core.borg2 import (
    BORG2_ENCRYPTION_MODES,
    BORG2_ONLY_URL_PREFIXES,  # noqa: F401  (re-export)
    V2_ONLY_ENCRYPTION_MODES,
    borg1_ssh_address_host,
    borg2_only_url_prefix,
    borg2_repository_url_refusal,
    borg2_unreadable_repository_detail,
    normalize_repo_info_encryption,
)
from app.core.features import (
    FEATURES,
    get_current_plan,
    has_feature,
    require_feature_access,
)
from app.config import settings
from app.services.this_machine import (
    _setup_lock,
    creating_system_role,
    require_system_delete_confirmed,
)
from app.services.mqtt_service import mqtt_service
from app.services.process_cancel import communicate_or_kill
from app.services.operations.wipe_facade import (
    WipeJobFacade,
    active_wipe_operation,
)
from app.services.repository_wipe_service import (
    WipeArchiveSetChanged,
    WipeValidationError,
    repository_wipe_service,
)
from app.services.repository_executor import (
    AGENT_KEY_EXPORT_JOB_KIND,
    agent_supports_job,
    agent_timezone_for_repository,
    is_agent_executor,
    legacy_execution_target,
    normalize_executor_type,
    queue_agent_repository_operation_job,
    repository_executor_type,
    require_agent_borg2,
    wait_for_agent_repository_operation_job,
)
from app.services.check_flag_validation import (
    CheckFlagConflictError,
    validate_check_flags_for_max_duration,
)
from app.services.agent_job_dispatcher import (
    dispatch_agent_job_best_effort,
)
from app.services.agent_connection_manager import (
    agent_connection_manager,
    AgentConnectionUnavailable,
    AgentCommandTimeout,
    AgentCommandError,
)
from app.core.agent_constants import AGENT_FILESYSTEM_BROWSE_TIMEOUT_SECONDS
from app.services.log_policy import get_log_save_policy, job_has_logs_by_policy
from app.services.repository_info_sync import sync_archive_stats_from_info
from app.services.storage_usage import (
    SOURCE_BORG1_CACHE_STATS,
    SOURCE_STORAGE_USED,
    borg1_original_size,
    format_bytes,
    set_repository_size,
)
from app.services.repository_command_lock import run_serialized_repository_command
from app.services.rclone_repository_service import (
    SYNC_DIRECTION_AGENT_TO_REMOTE,
    SYNC_DIRECTION_PRIMARY_TO_REMOTE,
    SYNC_DIRECTION_SSHFS_TO_REMOTE,
    VALID_SYNC_POLICIES,
    normalize_extra_flags,
    normalize_rclone_relative_path,
    rclone_repository_service,
)
from app.utils.datetime_utils import (
    parse_borg_archive_time,
    serialize_borg_archive_time,
    serialize_datetime,
)
from app.utils.schedule_time import (
    DEFAULT_SCHEDULE_TIMEZONE,
    InvalidScheduleTimezone,
    calculate_next_cron_run,
    normalize_schedule_timezone,
)
from app.utils.archive_job_metadata import enrich_archives_with_backup_metadata
from app.utils import fs
from app.utils.ssh_paths import apply_ssh_command_prefix
from app.utils.repository_paths import build_ssh_repository_path
from app.utils.script_param_secrets import (
    inline_script_secret_names,
    mask_parameter_values,
    mask_source_location_parameters,
    script_secret_names_lookup,
    seal_parameter_values,
    seal_source_location_parameters,
)
from app.utils.source_locations import (
    decode_source_locations,
    legacy_source_fields,
    normalize_source_locations,
)
from app.utils.borg_flags import (
    borg_flags_major_validator,
    borg_flags_validator,
    parse_borg_flags,
)
from app.utils.borg_arguments import validate_repository_location
from app.utils.borg_env import (
    build_repository_borg_env,
    effective_repository_remote_path,
    get_standard_ssh_opts as shared_get_standard_ssh_opts,
    setup_borg_env as shared_setup_borg_env,
    cleanup_temp_key_file,
    REQUEST_LOCK_WAIT,
    with_lock_wait,
)
from app.utils.ssh_utils import (
    resolve_repo_ssh_key_file,  # noqa: F401
)  # Backward-compatible patch target for tests

logger = structlog.get_logger()
router = APIRouter(tags=["repositories"], dependencies=[Depends(authorize_request)])


AGENT_RCLONE_SYNC_CAPABILITY = "repository.rclone_sync"
AGENT_REPOSITORY_INIT_CAPABILITY = "repository.init"
DIRECT_RCLONE_STORAGE_BACKEND = "rclone_direct"
RCLONE_FEATURE = "rclone"
ACTIVE_MAINTENANCE_JOB_STATUSES = ("pending", "running")

# Initialize Borg interface
borg = BorgInterface()


class RepositoryWipePreviewRequest(BaseModel):
    run_compact: bool = True


class RepositoryWipeExecuteRequest(BaseModel):
    preview_id: int
    preview_fingerprint: str
    confirmation_phrase: str
    understood: bool
    run_compact: bool = True


class RepositoryPermanentDeleteRequest(BaseModel):
    confirmation_phrase: str
    understood: bool


def _normalize_restore_check_paths(paths: Any) -> list[str]:
    if not paths:
        return []
    if not isinstance(paths, list):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.invalidRestoreCheckPaths"},
        )

    normalized_paths: list[str] = []
    for path in paths:
        if not isinstance(path, str) or not path.strip():
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.invalidRestoreCheckPaths"},
            )
        normalized_paths.append(path.strip())
    return normalized_paths


def _validate_borg_flags(text: Optional[str], command: str, borg_version) -> None:
    """422 for flags the allowlist or the repository's Borg major refuses."""
    try:
        parse_borg_flags(text, command, borg_version, local_paths=False)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "key": "backend.errors.repo.invalidBorgFlags",
                "params": {"reason": str(exc)},
            },
        ) from exc


def _normalize_check_flags(value: Any, borg_version) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    _validate_borg_flags(text, "check", borg_version)
    return text or None


def _validate_upload_ratelimit_kib(value: Optional[int]) -> None:
    if value is not None and value <= 0:
        raise HTTPException(
            status_code=422,
            detail={"key": "backend.errors.repo.invalidUploadLimit"},
        )


def _raise_check_flag_conflict(exc: CheckFlagConflictError) -> None:
    raise HTTPException(
        status_code=422,
        detail={
            "key": "backend.errors.repo.checkFlagsRequireUnlimitedDuration",
            "params": {"flags": ", ".join(exc.conflicting_flags)},
        },
    ) from exc


def _resolve_restore_check_targets(
    *,
    request: Optional[dict],
    repository: Repository,
) -> tuple[list[str], bool]:
    request = request or {}
    if "paths" in request:
        probe_paths = _normalize_restore_check_paths(request.get("paths"))
    else:
        probe_paths = _normalize_restore_check_paths(
            json.loads(repository.restore_check_paths)
            if repository.restore_check_paths
            else []
        )

    full_archive = request.get("full_archive")
    if full_archive is None:
        full_archive = bool(repository.restore_check_full_archive)
    else:
        full_archive = bool(full_archive)

    return probe_paths, full_archive


def _get_restore_check_mode(*, probe_paths: list[str], full_archive: bool) -> str:
    if full_archive:
        return "full_archive"
    if probe_paths:
        return "probe_paths"
    return "canary"


def _is_restore_check_canary_mode(
    *, probe_paths: list[str], full_archive: bool
) -> bool:
    return (
        _get_restore_check_mode(probe_paths=probe_paths, full_archive=full_archive)
        == "canary"
    )


def _ensure_restore_check_mode_allowed(
    *, repository: Repository, probe_paths: list[str], full_archive: bool
) -> None:
    if repository.mode == "observe" and _is_restore_check_canary_mode(
        probe_paths=probe_paths, full_archive=full_archive
    ):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.restoreCheckCanaryUnsupportedObserve"},
        )


def get_connection_details(connection_id: int, db: Session) -> Dict[str, Any]:
    """
    Get SSH connection details from connection_id.
    Returns dict with host, username, port, ssh_key_id, ssh_path_prefix.
    Raises HTTPException if connection not found.
    """
    from app.database.models import SSHConnection

    connection = (
        db.query(SSHConnection).filter(SSHConnection.id == connection_id).first()
    )
    if not connection:
        raise HTTPException(
            status_code=404,
            detail={
                "key": "backend.errors.repo.sshConnectionNotFound",
                "params": {"id": connection_id},
            },
        )

    # A row from before the user and host were checked on input.
    _reject_unsafe_repository_location(f"ssh://{connection.username}@{connection.host}")

    return {
        "host": connection.host,
        "username": connection.username,
        "port": connection.port,
        "ssh_key_id": connection.ssh_key_id,
        "ssh_path_prefix": connection.ssh_path_prefix,
    }


def _require_repository_access(
    db: Session, user: User, repository: Repository, required_role: str
) -> None:
    check_repo_access(db, user, repository, required_role)


def _empty_running_jobs_response() -> Dict[str, Any]:
    return {
        "has_running_jobs": False,
        "check_job": None,
        "compact_job": None,
        "prune_job": None,
        "restore_check_job": None,
        "wipe_job": None,
    }


def _permanent_delete_target(repository: Repository) -> FilesystemPath:
    repository_type = (repository.repository_type or "local").strip().lower()
    execution_target = (repository.execution_target or "local").strip().lower()
    executor_type = (repository.executor_type or "server").strip().lower()

    if (
        repository_type != "local"
        or execution_target != "local"
        or executor_type == "agent"
        or repository.connection_id
        or repository.agent_machine_id
    ):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteLocalOnly"},
        )

    raw_path = (repository.path or "").strip()
    if not raw_path or "://" in raw_path:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteLocalOnly"},
        )

    target = FilesystemPath(os.path.expanduser(raw_path))
    if not target.is_absolute():
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteUnsafePath"},
        )

    if not target.exists():
        raise HTTPException(
            status_code=404,
            detail={
                "key": "backend.errors.repo.permanentDeletePathMissing",
                "params": {"path": raw_path},
            },
        )

    if target.is_symlink() or not target.is_dir():
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteUnsafePath"},
        )

    resolved_target = target.resolve()
    if resolved_target != target:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteUnsafePath"},
        )

    if resolved_target.parent == resolved_target or len(resolved_target.parts) <= 2:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteUnsafePath"},
        )

    borg1_layout = (resolved_target / "config").is_file() and (
        resolved_target / "data"
    ).is_dir()
    borg2_config = resolved_target / "config"
    borg2_layout = (
        borg2_config.is_dir()
        and (borg2_config / "version").is_file()
        and (borg2_config / "id").is_file()
        and (borg2_config / "readme").is_file()
    )
    if not (borg1_layout or borg2_layout):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.permanentDeleteNotBorgRepository"},
        )

    return resolved_target


# Helper function to get standard SSH options
def _borg_keyfile_name(repo_path: str) -> str:
    """Derive a keyfile filename from the repository path.

    Matches the convention used by existing keyfiles:
      /local/Users/foo/test-backups/my-repo  →  local_Users_foo_test_backups_my_repo
      ssh://user@host:22/backups/repo        →  user_host_22_backups_repo

    Rules: strip the ssh:// scheme or leading slash, then replace all
    non-alphanumeric characters with '_'. No prefix added, no file extension.
    """
    import re

    if repo_path.startswith("ssh://"):
        path = repo_path[len("ssh://") :]
    else:
        path = repo_path.lstrip("/")
    return re.sub(r"[^a-zA-Z0-9]", "_", path)


def _write_borg_keyfile(repo_path: str, keyfile_content: str) -> str:
    keyfile_dir = os.path.expanduser("~/.config/borg/keys")
    os.makedirs(keyfile_dir, exist_ok=True)
    keyfile_path = os.path.join(keyfile_dir, _borg_keyfile_name(repo_path))
    with open(keyfile_path, "w") as f:
        f.write(keyfile_content)
    os.chmod(keyfile_path, 0o600)
    return keyfile_path


def get_standard_ssh_opts(include_key_path=None):
    """Backwards-compatible wrapper for shared Borg SSH options."""
    return shared_get_standard_ssh_opts(include_key_path=include_key_path)


# Helper function to setup Borg environment with proper lock configuration
def setup_borg_env(base_env=None, passphrase=None, ssh_opts=None):
    """Backwards-compatible wrapper for shared Borg environment setup."""
    return shared_setup_borg_env(
        base_env=base_env, passphrase=passphrase, ssh_opts=ssh_opts
    )


def _prepare_repository_borg_env(
    repository: Repository, db: Session, *, lock_wait: str = "180"
):
    """Build Borg execution environment for a stored repository.

    Returns the environment plus any temporary SSH key file that must be
    cleaned up by the caller. Request handlers pass REQUEST_LOCK_WAIT.
    """
    return build_repository_borg_env(repository, db, lock_wait=lock_wait)


def _repository_stats_borg_env(env: Dict[str, str]) -> Dict[str, str]:
    """Return a Borg environment that renders archive timestamps in UTC.

    The machine-parsed wrapper invocations pin TZ=UTC themselves now, so this
    is redundant for them - kept because the operations runner (#888) builds
    explicit stats envs through it, and double-pinning is harmless.
    """
    stats_env = env.copy()
    stats_env["TZ"] = "UTC"
    return stats_env


def _normalize_archive_listing_times(
    archives: List[Any], *, timezone_name: Optional[str]
) -> List[Any]:
    """Re-render borg archive timestamps with an explicit UTC offset.

    Borg's own rendering may be naive, which the frontend's Date parsing
    reads as browser-local time. ``timezone_name`` names the zone borg
    rendered the listing in ("UTC" for TZ=UTC-forced server listings, the
    agent-reported zone for agent listings).
    """
    normalized = []
    for archive in archives:
        if not isinstance(archive, dict):
            normalized.append(archive)
            continue
        updated = dict(archive)
        for field in ("time", "start", "end"):
            value = updated.get(field)
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                continue
            serialized = serialize_borg_archive_time(value, timezone_name=timezone_name)
            # Unparseable values keep their raw form rather than dropping
            # to None - the response never loses information.
            if isinstance(serialized, str):
                updated[field] = serialized
        normalized.append(updated)
    return normalized


def _parse_borg_archive_time(
    value: Any, *, timezone_name: Optional[str] = None
) -> Optional[datetime]:
    """Parse a Borg archive timestamp as a naive UTC database value.

    Naive values are wall clock in the zone borg rendered the listing in -
    pass the agent's reported zone for agent listings and "UTC" for listings
    forced to TZ=UTC; the server's local zone is the fallback. Assuming UTC
    unconditionally shifted last_backup by the UTC offset on every non-UTC
    deployment.
    """
    return parse_borg_archive_time(value, timezone_name=timezone_name)


def _load_repository_with_access(
    repo_id: int,
    current_user: User,
    db: Session,
    required_role: str = "viewer",
) -> Repository:
    return get_repository_with_access(
        db, current_user, repo_id, required_role=required_role
    )


def _lock_source(repository_enabled: bool, system_enabled: bool) -> str:
    if repository_enabled:
        return "repo_setting"
    if system_enabled:
        return "system_setting"
    return "none"


def _resolve_bypass_lock(
    repository: Repository, db: Session, setting_name: str
) -> tuple[bool, str]:
    system_settings = db.query(SystemSettings).first()
    system_enabled = bool(
        system_settings and getattr(system_settings, setting_name, False)
    )
    use_bypass_lock = bool(repository.bypass_lock or system_enabled)
    return use_bypass_lock, _lock_source(repository.bypass_lock, system_enabled)


def _repository_schedule_summaries(
    db: Session, repository_ids
) -> Dict[int, Dict[str, Any]]:
    """One preferred schedule summary per repository, in three queries for
    the whole list rather than three per repository.

    Enabled schedules win over disabled ones, and among them the one whose
    next run comes first. We support both legacy single-repo schedules and
    multi-repo schedules through the junction table.
    """
    ids = list(repository_ids)
    if not ids:
        return {}
    matched: Dict[int, List[ScheduledJob]] = {repo_id: [] for repo_id in ids}
    for job in (
        db.query(ScheduledJob)
        .filter(ScheduledJob.repository_id.in_(ids))
        .order_by(ScheduledJob.id)
        .all()
    ):
        matched[job.repository_id].append(job)
    links = (
        db.query(
            ScheduledJobRepository.repository_id,
            ScheduledJobRepository.scheduled_job_id,
        )
        .filter(ScheduledJobRepository.repository_id.in_(ids))
        .all()
    )
    linked_jobs = (
        {
            job.id: job
            for job in db.query(ScheduledJob)
            .filter(ScheduledJob.id.in_(sorted({job_id for _, job_id in links})))
            .all()
        }
        if links
        else {}
    )
    for repo_id, job_id in sorted(links, key=lambda link: link[1]):
        if job_id in linked_jobs:
            matched[repo_id].append(linked_jobs[job_id])
    return {repo_id: _schedule_summary(jobs) for repo_id, jobs in matched.items()}


def _schedule_summary(matched: List[ScheduledJob]) -> Dict[str, Any]:
    if not matched:
        return {
            "has_schedule": False,
            "schedule_enabled": False,
            "schedule_name": None,
            "schedule_timezone": None,
            "next_run": None,
        }

    # The card shows `next_run` as the next backup: of the enabled
    # schedules, the one that runs soonest.
    enabled = [job for job in matched if job.enabled]
    timed = [job for job in enabled if job.next_run]
    preferred = (
        min(timed, key=lambda job: (job.next_run, job.id))
        if timed
        else next(iter(enabled), matched[0])
    )
    return {
        "has_schedule": True,
        "schedule_enabled": bool(preferred.enabled),
        "schedule_name": preferred.name,
        "schedule_timezone": preferred.timezone or DEFAULT_SCHEDULE_TIMEZONE,
        "next_run": format_datetime(preferred.next_run)
        if preferred.enabled and preferred.next_run
        else None,
    }


async def _repository_borg_env_ending_read(repository: Repository, db: Session):
    """The Borg environment of a request's command, read in a thread, with
    the session's read ended there. `repository` stays loaded."""
    temp_key_file = None

    def prepare():
        nonlocal temp_key_file
        try:
            env, temp_key_file = _prepare_repository_borg_env(
                repository, db, lock_wait=REQUEST_LOCK_WAIT
            )
            end_read_loaded(db, repository)
        except BaseException:
            # The caller may wait and try again: not with the connection of
            # a read that failed half way.
            db.rollback()
            raise
        return env

    try:
        return await run_off_loop(prepare), temp_key_file
    except BaseException:
        # A caller cancelled meanwhile never gets the key file to remove.
        cleanup_temp_key_file(temp_key_file)
        raise


async def _run_repository_command(
    repository: Repository,
    db: Session,
    cmd: List[str],
    timeout: int,
    *,
    log_message: Optional[str] = None,
    log_fields: Optional[Dict[str, Any]] = None,
    passphrase: Optional[str] = None,
    end_read: bool = False,
):
    """Execute a repository-scoped Borg command with common SSH/env handling.

    ``passphrase`` replaces the stored one for this command only.

    With ``end_read`` the environment is read in a thread and the session's
    read ends there: for a request that holds no pooled connection, and must
    neither wait for one on the event loop nor hold one while Borg runs.
    """
    if end_read:
        env, temp_key_file = await _repository_borg_env_ending_read(repository, db)
    else:
        env, temp_key_file = _prepare_repository_borg_env(
            repository, db, lock_wait=REQUEST_LOCK_WAIT
        )
    if passphrase is not None:
        env["BORG_PASSPHRASE"] = passphrase
    # Both callers machine-parse the JSON output; pin the render zone so borg1
    # timestamps come out UTC instead of server-local.
    env["TZ"] = "UTC"
    try:
        if temp_key_file and log_message:
            logger.info(log_message, **(log_fields or {}))

        process = await asyncio.create_subprocess_exec(
            *with_lock_wait(cmd, env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        stdout, stderr = await communicate_or_kill(process, timeout=timeout)
        return process.returncode, stdout, stderr
    finally:
        try:
            cleanup_temp_key_file(temp_key_file)
        except Exception:
            pass


async def _run_repository_command_with_retries(
    repository: Repository,
    db: Session,
    *,
    repo_id: int,
    cmd: List[str],
    timeout: int,
    bypass_lock: bool,
    source: str,
    command_label: str,
    ssh_log_message: str,
    failure_key: str,
):
    max_retries = 3
    retry_delay = 1

    for attempt in range(max_retries):
        try:
            logger.info(
                command_label,
                repo_id=repo_id,
                command=" ".join(cmd),
                bypass_lock=bypass_lock,
                source=source,
            )

            returncode, stdout, stderr = await _run_repository_command(
                repository,
                db,
                cmd,
                timeout,
                log_message=ssh_log_message,
                log_fields={"repo_id": repo_id},
                end_read=True,
            )

            if returncode != 0:
                error_msg = stderr.decode() if stderr else "Unknown error"
                if is_lock_error(exit_code=returncode):
                    logger.warning(
                        f"Lock error detected on attempt {attempt + 1}/{max_retries}",
                        repo_id=repo_id,
                        borg_exit_code=returncode,
                        error=error_msg,
                    )
                    raise HTTPException(
                        status_code=423,
                        detail={
                            "error": "repository_locked",
                            "message": "backend.errors.repo.repositoryLocked",
                            "suggestion": "If no backup is currently running, this is likely a stale lock. You can break the lock to continue.",
                            "repository_id": repo_id,
                            "can_break_lock": True,
                        },
                    )

                logger.error(failure_key, repo_id=repo_id, error=error_msg)
                reason = bounded_operation_diagnostic(error_msg)
                raise HTTPException(
                    status_code=repository_failure_status(
                        {"return_code": returncode, "stderr": error_msg}
                    ),
                    detail={
                        "key": failure_key,
                        "message": reason,
                        "params": {"error": reason},
                    },
                )

            return stdout
        except HTTPException:
            raise
        except asyncio.TimeoutError:
            error_msg = "Operation timed out after 200 seconds. This can happen with slow SSH connections or large repositories."
            if attempt < max_retries - 1:
                logger.warning(
                    f"Timeout on attempt {attempt + 1}/{max_retries}, retrying",
                    repo_id=repo_id,
                )
                await asyncio.sleep(retry_delay)
                retry_delay *= 2
                continue
            logger.error(
                "Repository command timed out after retries",
                repo_id=repo_id,
                failure_key=failure_key,
            )
            raise HTTPException(status_code=504, detail=error_msg)
        except Exception as exc:
            error_msg = str(exc) if str(exc) else f"Unknown error: {type(exc).__name__}"
            if attempt < max_retries - 1:
                logger.warning(
                    f"Error on attempt {attempt + 1}/{max_retries}, retrying",
                    repo_id=repo_id,
                    error=error_msg,
                )
                await asyncio.sleep(retry_delay)
                retry_delay *= 2
                continue
            logger.error(
                "Repository command failed after retries",
                repo_id=repo_id,
                error=error_msg,
                failure_key=failure_key,
            )
            reason = bounded_operation_diagnostic(error_msg)
            raise HTTPException(
                status_code=repository_failure_status({"error": error_msg}),
                detail={
                    "key": failure_key,
                    "message": reason,
                    "params": {"error": reason},
                },
            )


def _parse_agent_json_result(result: dict[str, Any]) -> dict[str, Any]:
    data = result.get("data")
    if isinstance(data, dict):
        return data
    stdout = result.get("stdout")
    if isinstance(stdout, str) and stdout.strip():
        try:
            parsed = json.loads(stdout)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _normalize_prune_keep_within(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(
            status_code=422,
            detail={"key": "backend.errors.repo.invalidPruneKeepWithin"},
        )
    value = value.strip()
    return value or None


# Helper function to get operation timeouts from DB settings (with fallback to config)
def get_operation_timeouts(db: Session = None) -> dict:
    """
    Get operation timeouts from database settings, with fallback to config values.
    UI settings take priority over environment variables.

    Returns:
        dict with keys: info_timeout, list_timeout, init_timeout, backup_timeout
    """
    timeouts = {
        "info_timeout": settings.borg_info_timeout,
        "list_timeout": settings.borg_list_timeout,
        "init_timeout": settings.borg_init_timeout,
        "backup_timeout": settings.backup_timeout,
    }

    try:
        # Use provided session or create one
        close_session = False
        if db is None:
            db = SessionLocal()
            close_session = True

        try:
            system_settings = db.query(SystemSettings).first()
            if system_settings:
                # Override with DB values if they exist
                if system_settings.info_timeout:
                    timeouts["info_timeout"] = system_settings.info_timeout
                if system_settings.list_timeout:
                    timeouts["list_timeout"] = system_settings.list_timeout
                if system_settings.init_timeout:
                    timeouts["init_timeout"] = system_settings.init_timeout
                if system_settings.backup_timeout:
                    timeouts["backup_timeout"] = system_settings.backup_timeout
        finally:
            if close_session:
                db.close()
    except Exception as e:
        logger.warning(
            "Failed to get timeouts from DB, using config defaults", error=str(e)
        )

    return timeouts


# Helper function to update repository archive count
def _agent_result_archives(result) -> list:
    """Parse the archives list out of an agent repo-list job result."""
    try:
        data = json.loads((result or {}).get("stdout") or "{}")
    except (json.JSONDecodeError, TypeError):
        return []
    archives = data.get("archives", []) if isinstance(data, dict) else data
    return archives if isinstance(archives, list) else []


def _agent_supports(db: Session, repository: Repository, capability: str) -> bool:
    if not repository.agent_machine_id:
        return False
    agent = (
        db.query(AgentMachine)
        .filter(AgentMachine.id == repository.agent_machine_id)
        .first()
    )
    return bool(agent and capability in (agent.capabilities or []))


def _agent_storage_usage_data(result: Optional[dict]) -> dict:
    """The JSON object a `repository.storage_usage` job prints."""
    meta = result or {}
    if meta.get("return_code", 0) != 0 or meta.get("success", True) is False:
        return {}
    data = meta.get("data")
    if isinstance(data, dict):
        return data
    try:
        parsed = json.loads(meta.get("stdout") or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass
class AgentStatsRefresh:
    """What a refresh produced: whether it ran, and the repository-level
    source data size Borg 1 reports in the same `repo-info` call (None for
    Borg 2, which reports it through compact instead). Truthiness is the
    success every caller read before."""

    ok: bool
    original_size: Optional[int] = None

    def __bool__(self) -> bool:
        return self.ok


async def _update_agent_repository_stats(
    repository: Repository, db: Session, *, raise_busy: bool = False
) -> AgentStatsRefresh:
    """Refresh stats for an agent repo by running list + repo-info on the node.

    Sets archive_count, last_backup and encryption from the live agent results.
    A remote Borg 2 repository has no client-computable on-disk size (borg2
    repo-info exposes no size, and du is server/local-only), so total_size is
    left unchanged rather than reset.

    With `raise_busy` the admission's refusal of the list job (another job
    holds the repository, nothing gathered yet) is raised instead of logged,
    so the operations runner can defer the `stats` operation and retry it
    later. Only the list, because a deferral repeats the whole refresh,
    listing included: raising for a later job would make every retry pay
    for the listing again and could fail an operation that used to complete
    with the listing. Those jobs keep the swallow and only cost what they
    would have added. A route caller keeps the swallow throughout and
    reports "not refreshed" for a refused list.
    """
    from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
    from app.services.operations.runner import repository_busy
    from app.services.repository_executor import (
        cancel_unclaimed_agent_repository_job,
        queue_agent_repository_operation_job,
        wait_for_agent_repository_operation_job,
    )

    def busy(exc: BaseException) -> bool:
        return raise_busy and repository_busy(exc)

    async def wait(job, timeout_seconds):
        # A job the server stops waiting for that no agent took (still
        # queued) is taken out of the admission's way, or every later refresh
        # would be refused as its duplicate with no bound: the reaper never
        # reaps a queued job. A job the agent claimed or runs stays: its
        # result warms the next attempt, and a dead agent's job is reaped.
        try:
            return await wait_for_agent_repository_operation_job(
                db, job.id, timeout_seconds=timeout_seconds
            )
        except HTTPException as exc:
            if exc.status_code == 504:
                cancel_unclaimed_agent_repository_job(db, job.id)
            raise

    try:
        timeouts = get_operation_timeouts(db)

        list_job = queue_agent_repository_operation_job(
            db, repository, job_kind="repository.list_archives"
        )
        await dispatch_agent_job_best_effort(db, list_job, repository_id=repository.id)
        list_result = await wait(list_job, timeouts["list_timeout"])
        archives = _agent_result_archives(list_result)
        # A completed job can still carry a non-zero borg exit with no stdout,
        # which parses to [] -- don't let that wipe the stored count to 0. Trust
        # the list (incl. a legitimately empty repo) unless it explicitly failed
        # (non-zero return_code or success=False); the result shape uses either.
        result_meta = list_result or {}
        list_ok = (
            result_meta.get("return_code", 0) == 0
            and result_meta.get("success", True) is not False
        )
        archive_count = len(archives)

        agent_zone = agent_timezone_for_repository(db, repository)
        archive_times = []
        for archive in archives:
            archive_time = archive.get("time")
            if archive_time is None:
                archive_time = archive.get("start")
            if archive_time is None:
                continue
            try:
                parsed_time = _parse_borg_archive_time(
                    archive_time, timezone_name=agent_zone
                )
            except ValueError:
                continue
            if parsed_time:
                archive_times.append(parsed_time)
        last_backup_time = max(archive_times) if archive_times else None

        encryption_mode = None
        total_size = None
        total_size_bytes = None
        total_size_source = None
        borg_last_modified = None
        original_size = None
        try:
            rinfo_job = queue_agent_repository_operation_job(
                db, repository, job_kind="repository.rinfo"
            )
            await dispatch_agent_job_best_effort(
                db, rinfo_job, repository_id=repository.id
            )
            rinfo_result = await wait(rinfo_job, timeouts["info_timeout"])
            rinfo = json.loads((rinfo_result or {}).get("stdout") or "{}")
            # Deliberately NOT normalize_repo_info_encryption() here. That fills
            # `mode` with the bare cipher for Borg 2, which is right for
            # display but wrong for this column: the stored value is the combined
            # name the repository was created with (repokey-aes-ocb), and Borg 2's
            # repo-info does not report the key location, so writing its cipher
            # back would drop that half for good. No mode, no write — the stored
            # name stands.
            encryption_mode = (rinfo.get("encryption") or {}).get("mode")
            # Borg 1 `info --json` exposes repo-level dedup size in cache.stats;
            # Borg 2 `repo-info --json` does not. For Borg 2 the size comes
            # from the agent instead, below.
            stats = (rinfo.get("cache") or {}).get("stats") or {}
            size_bytes = stats.get("unique_csize") or stats.get("unique_size")
            if isinstance(size_bytes, (int, float)) and size_bytes > 0:
                total_size = format_bytes(int(size_bytes))
                total_size_bytes = int(size_bytes)
                total_size_source = SOURCE_BORG1_CACHE_STATS
            # The same payload carries the repository's source data size,
            # which the caller files with the operation for the stats strip.
            original_size = borg1_original_size(rinfo)
            # Borg 1 reports the last manifest write (Borg 2 reports none; the
            # storage summary derives it); the agent renders it in its
            # reported zone (UTC since #889).
            borg_last_modified = _parse_borg_archive_time(
                (rinfo.get("repository") or {}).get("last_modified"),
                timezone_name=agent_zone,
            )
        except Exception as e:
            logger.warning(
                "agent repo-info for stats refresh failed",
                repository=repository.name,
                error=str(e),
            )

        # Borg 2 reports no size through repo-info. Agents from 0.1.4 measure
        # it read-only (chunk index, else a store tool) and say when they
        # cannot; older agents only know du, which fails on store URLs.
        # Guarded on total_size so Borg 1 keeps using cache.stats above.
        storage_usage_tried = False
        if total_size is None and _agent_supports(
            db, repository, "repository.storage_usage"
        ):
            storage_usage_tried = True
            try:
                usage_job = queue_agent_repository_operation_job(
                    db,
                    repository,
                    job_kind="repository.storage_usage",
                    operation={"timeout_seconds": timeouts["info_timeout"]},
                )
                await dispatch_agent_job_best_effort(
                    db, usage_job, repository_id=repository.id
                )
                usage_result = await wait(usage_job, timeouts["info_timeout"])
                usage = _agent_storage_usage_data(usage_result)
                size_bytes = usage.get("bytes")
                if (
                    isinstance(size_bytes, int)
                    and size_bytes > 0
                    and usage.get("source")
                ):
                    total_size = format_bytes(size_bytes)
                    total_size_bytes = size_bytes
                    total_size_source = str(usage["source"])
            except Exception as e:
                logger.warning(
                    "agent storage-usage for stats refresh failed",
                    repository=repository.name,
                    error=str(e),
                )
        # du is the older agents' only tool and the Borg 1 fallback when
        # rinfo carried no cache stats (storage_usage answers Borg 1 with
        # borg1_uses_rinfo). For Borg 2 it adds nothing: storage_usage runs
        # du itself for local paths and du fails on store URLs.
        if total_size is None and (not storage_usage_tried or not is_borg2(repository)):
            try:
                du_job = queue_agent_repository_operation_job(
                    db, repository, job_kind="repository.disk_usage"
                )
                await dispatch_agent_job_best_effort(
                    db, du_job, repository_id=repository.id
                )
                du_result = await wait(du_job, timeouts["info_timeout"])
                du_meta = du_result or {}
                if du_meta.get("return_code", 0) == 0:
                    # "<bytes>\t<path>": `du -sb`, or on macOS (agent 0.1.15)
                    # `du -A -sk` scaled to bytes by the agent.
                    stdout = (du_meta.get("stdout") or "").strip()
                    first = stdout.split("\n")[0] if stdout else ""
                    fields = first.split()
                    if fields and fields[0].isdigit() and int(fields[0]) > 0:
                        total_size = format_bytes(int(fields[0]))
                        total_size_bytes = int(fields[0])
                        total_size_source = SOURCE_STORAGE_USED
            except Exception as e:
                logger.warning(
                    "agent disk-usage for stats refresh failed",
                    repository=repository.name,
                    error=str(e),
                )

        if list_ok:
            repository.archive_count = archive_count
            if last_backup_time:
                repository.last_backup = last_backup_time
        if encryption_mode:
            repository.encryption = encryption_mode
        if total_size and total_size_bytes is not None:
            set_repository_size(repository, total_size_bytes, total_size_source)
        if borg_last_modified:
            repository.borg_last_modified = borg_last_modified
        db.commit()
        logger.info(
            "Updated agent repository stats",
            repository=repository.name,
            archive_count=archive_count,
            encryption=encryption_mode,
        )
        return AgentStatsRefresh(True, original_size=original_size)
    except Exception as e:
        if busy(e):
            raise
        logger.error(
            "Failed to update agent repository stats",
            repository=repository.name,
            error=str(e),
        )
        return AgentStatsRefresh(False)


def _decode_json_list_field(value):
    """Normalize repository JSON-list fields that may already be decoded."""
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return value
    return json.loads(value)


def _repository_source_locations(repository: Repository) -> list[Dict[str, Any]]:
    source_directories = _decode_json_list_field(repository.source_directories)
    return decode_source_locations(
        repository.source_locations,
        source_type="remote" if repository.source_ssh_connection_id else "local",
        source_ssh_connection_id=repository.source_ssh_connection_id,
        source_directories=source_directories,
    )


def _previous_source_locations(repository: Repository):
    """The stored sources, for keeping masked values; None when they no
    longer decode."""
    try:
        return _repository_source_locations(repository)
    except ValueError:
        return None


def _normalize_repository_source_payload(
    *,
    db: Session,
    source_locations: Optional[List[Dict[str, Any]]],
    source_connection_id: Optional[int],
    source_directories: Optional[List[str]],
    previous_source_locations: Optional[List[Dict[str, Any]]] = None,
) -> tuple[list[Dict[str, Any]], Optional[int], list[str]]:
    try:
        normalized = normalize_source_locations(
            source_locations,
            source_type="remote" if source_connection_id else "local",
            source_ssh_connection_id=source_connection_id,
            source_directories=source_directories,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"key": "backend.errors.repo.sourceConnectionRequired"},
        ) from exc

    if not normalized:
        return [], source_connection_id, source_directories or []

    # Per-source script password values are stored encrypted; `***` keeps
    # the stored value of the same hook.
    normalized = seal_source_location_parameters(
        normalized, script_secret_names_lookup(db), previous_source_locations
    )
    _source_type, legacy_connection_id, flattened_paths = legacy_source_fields(
        normalized
    )
    return normalized, legacy_connection_id, flattened_paths


# Helper function to format datetime with timezone
def format_datetime(dt):
    """Format datetime to ISO8601 with UTC timezone indicator"""
    return serialize_datetime(dt)


def _storage_summary_or_none(
    db: Session, repository: Repository
) -> Optional[StorageSummary]:
    """The repository's storage summary, or None when it cannot be computed:
    a decorative object must not take the repository detail down. The
    detail carries the archive sums and the compact statistics; the list,
    polled by every tab, carries the stored size columns only."""
    repository_id = repository.id  # before a rollback could expire the row
    try:
        return storage_summaries(db, [repository], archives=True).get(repository_id)
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Failed to compute storage summary",
            repository_id=repository_id,
            error=str(exc),
            exc_info=True,
        )
        return None


def index_pending_kinds(db: Session, repository_ids) -> dict[int, list[str]]:
    """The index kinds (`stats`, `archive_sync`, `history_index`) queued
    or running per repository (#1063), for the card to say "indexing"
    while a chain a user's action started (an import, a backup, a manual
    refresh) has not produced a count or a size yet, instead of showing 0 archives and no size as if the
    repository were empty. Every trigger counts, the periodic reconcile
    and a manual resync included: the reader replaces only a placeholder
    (a count of 0, no size, no last backup) with "indexing", so a settled
    repository keeps showing its figures while a routine listing waits.
    Sorted, so the payload is the same text for the same state."""
    ids = list(repository_ids)
    if not ids:
        return {}
    pending: dict[int, set[str]] = {}
    for repository_id, kind in (
        db.query(Operation.repository_id, Operation.kind)
        .filter(
            Operation.repository_id.in_(ids),
            Operation.category == "index",
            Operation.status.in_(("queued", "running")),
        )
        .distinct()
        .all()
    ):
        pending.setdefault(repository_id, set()).add(kind)
    return {repository_id: sorted(kinds) for repository_id, kinds in pending.items()}


def _index_pending_kinds_or_empty(db: Session, repository: Repository) -> list[str]:
    """The pending index kinds of one repository, or an empty list when the
    query fails: a decorative field must not take the detail or the
    storage route down, the same rule `_storage_summary_or_none` applies."""
    repository_id = repository.id  # before a rollback could expire the row
    try:
        return index_pending_kinds(db, [repository_id]).get(repository_id, [])
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Failed to compute pending index kinds",
            repository_id=repository_id,
            error=str(exc),
            exc_info=True,
        )
        return []


def storage_payload(summary: Optional[StorageSummary]) -> Optional[dict]:
    """The `storage` object of a repository response (#981): the stored
    size with its provenance and time, Borg's last manifest write, the
    archive sums and the newest compact statistics. A None field is "not
    measured yet" or "not reported by this Borg version"; a size of 0 is a
    measurement (an emptied repository), so the two are distinct states. A
    size with `measured_at` None comes from the formatted string (the
    upgrade's backfill, or a row it did not reach), so its time is unknown;
    `archives_consistent` False says the archive figures are withheld
    because the rows and the count disagree, or because no listing has run
    for the repository yet; `archives_listed` tells the two apart (a
    reader shows "pending" only for a repository a listing has reached)
    and is computed on every route, so the card can tell a settled, empty
    repository from one nothing has listed; `archives_consistent` None
    says the route did not compute the archive figures (the list; the
    detail and the storage route do). The source data size is never
    withheld: `original_size_source` says whether it is the sum over the
    archive rows (`archives`), which answers while every row carries its
    info, or the figure Borg reports for the whole repository
    (`borg1_cache_stats` from `info`, `compact_stats` from a compact),
    which answers while a row is still waiting for one. That figure
    carries `original_size_at`, the time of the run that reported it: it
    is not necessarily as new as `measured_at` beside it, and a reader
    that says how fresh the figures are must take it into account. `first_backup_at` and `last_backup_at`
    span the current archives. `latest_archive_files` is the newest
    archive's file count, not a sum. `compact` is the statistics of that
    run as `parse_compact_stats` read them, including its
    `size_precision`: `rounded` says its figures come from Borg's
    formatted output, so they can differ from `size_bytes` by the rounding
    of that text rather than by a change in the repository."""
    if summary is None:
        return None
    return {
        "size_bytes": summary.size_bytes,
        "size_source": summary.size_source,
        "measured_at": format_datetime(summary.measured_at),
        "last_modified": format_datetime(summary.last_modified),
        "archives_consistent": summary.archives_consistent,
        "archives_listed": summary.archives_listed,
        "original_size": summary.original_size,
        "original_size_source": summary.original_size_source,
        "original_size_at": format_datetime(summary.original_size_at),
        "compressed_size": summary.compressed_size,
        "deduplicated_size": summary.deduplicated_size,
        "latest_archive_files": summary.latest_archive_files,
        "first_backup_at": format_datetime(summary.first_backup_at),
        "last_backup_at": format_datetime(summary.last_backup_at),
        "compact": summary.compact,
        "compact_at": format_datetime(summary.compact_at),
    }


def _borg_result_error(
    result: Dict[str, Any], *, for_display: bool = True
) -> Optional[str]:
    """Keep raw reasons for classification; bound/redact only displayed text."""
    for key in ("error", "stderr", "stdout"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return bounded_operation_diagnostic(value) if for_display else value.strip()

    return_code = result.get("return_code")
    if return_code is not None:
        return f"Borg command exited with status {return_code}"

    return None


def _repository_init_failure_detail(result: Dict[str, Any]) -> Dict[str, Any]:
    detail: Dict[str, Any] = {"key": "backend.errors.repo.failedToInitializeRepository"}
    error = _borg_result_error(result)
    if error:
        detail["params"] = {"error": error}
    return detail


# Pydantic models
from pydantic import BaseModel, ConfigDict, field_validator


def _single_line_passphrase(value: Optional[str]) -> Optional[str]:
    """A passphrase must be a single line.

    The remote-backup path shlex-quotes it into a shell command, and every
    redaction of echoed output there works line-by-line — a value spanning
    lines would be read back as fragments that defeat the masking pattern.
    """
    if value and ("\n" in value or "\r" in value):
        raise ValueError("passphrase must not contain line breaks")
    return value


class RepositoryCreate(BaseModel):
    name: str
    borg_version: Optional[Literal[1, 2]] = 1
    path: str
    encryption: str = "repokey"  # repokey, keyfile, none
    compression: str = "lz4"  # lz4, zstd, zlib, none
    passphrase: Optional[str] = None
    source_directories: Optional[List[str]] = None  # List of directories to backup
    source_locations: Optional[List[Dict[str, Any]]] = None
    exclude_patterns: Optional[List[str]] = (
        None  # List of exclude patterns (e.g., ["*.log", "*.tmp"])
    )
    connection_id: Optional[int] = None  # SSH connection ID for repository location
    remote_path: Optional[str] = (
        None  # Path to borg on remote server (e.g., /usr/local/bin/borg)
    )
    pre_backup_script: Optional[str] = None  # Script to run before backup
    post_backup_script: Optional[str] = None  # Script to run after backup
    hook_timeout: Optional[int] = (
        300  # Hook timeout in seconds (legacy, use pre/post_hook_timeout)
    )
    pre_hook_timeout: Optional[int] = 300  # Pre-backup hook timeout in seconds
    post_hook_timeout: Optional[int] = 300  # Post-backup hook timeout in seconds
    continue_on_hook_failure: Optional[bool] = (
        False  # Continue backup if pre-hook fails
    )
    skip_on_hook_failure: Optional[bool] = (
        False  # Skip backup gracefully if pre-hook fails
    )
    pre_restore_script: Optional[str] = None  # Script to run before restore
    post_restore_script: Optional[str] = None  # Script to run after restore
    pre_restore_hook_timeout: Optional[int] = 300
    post_restore_hook_timeout: Optional[int] = 300
    continue_on_restore_hook_failure: Optional[bool] = False
    mode: str = "full"  # full: backups + observability, observe: observability-only
    bypass_lock: bool = (
        False  # Use --bypass-lock for read-only storage access (observe-only repos)
    )
    custom_flags: Optional[str] = (
        None  # Custom command-line flags for borg create (e.g., "--stats --list")
    )
    _validate_custom_flags = borg_flags_validator("custom_flags", "create")
    # Borg 2 by version or by a Borg-2-only encryption, as the route decides
    _validate_custom_flags_major = borg_flags_major_validator(
        "custom_flags", "create", lambda data: 2 if _uses_borg2_payload(data) else 1
    )
    upload_ratelimit_kib: Optional[int] = None
    source_connection_id: Optional[int] = (
        None  # SSH connection ID for remote data source (pull-based backups)
    )
    execution_target: str = "local"  # local, ssh, agent
    executor_type: Optional[str] = None  # server, agent
    agent_machine_id: Optional[int] = None  # Agent that executes backups
    storage_backend: str = "local"  # local, ssh, agent_local, rclone
    rclone_remote_id: Optional[int] = None
    rclone_remote_path: Optional[str] = None
    rclone_sftp_ssh_key_id: Optional[int] = None
    cloud_mirror_enabled: bool = False
    rclone_remote_path_verified: bool = False
    rclone_sync_policy: str = "after_success"
    rclone_sync_cron_expression: Optional[str] = None
    rclone_sync_timezone: Optional[str] = None
    rclone_extra_flags: Optional[List[str]] = None
    rclone_cache_path: Optional[str] = None

    @field_validator("passphrase")
    @classmethod
    def _passphrase_single_line(cls, value: Optional[str]) -> Optional[str]:
        return _single_line_passphrase(value)


class RepositoryImport(BaseModel):
    name: str
    borg_version: Optional[Literal[1, 2]] = 1
    path: str
    encryption: str = "none"
    passphrase: Optional[str] = None  # Required if repository is encrypted
    compression: str = "lz4"  # Default compression for future backups
    source_directories: Optional[List[str]] = None  # List of directories to backup
    source_locations: Optional[List[Dict[str, Any]]] = None
    exclude_patterns: Optional[List[str]] = None  # List of exclude patterns
    connection_id: Optional[int] = None  # SSH connection ID for repository location
    remote_path: Optional[str] = None  # Path to borg on remote server
    pre_backup_script: Optional[str] = None  # Script to run before backup
    post_backup_script: Optional[str] = None  # Script to run after backup
    hook_timeout: Optional[int] = (
        300  # Hook timeout in seconds (legacy, use pre/post_hook_timeout)
    )
    pre_hook_timeout: Optional[int] = 300  # Pre-backup hook timeout in seconds
    post_hook_timeout: Optional[int] = 300  # Post-backup hook timeout in seconds
    continue_on_hook_failure: Optional[bool] = (
        False  # Continue backup if pre-hook fails
    )
    skip_on_hook_failure: Optional[bool] = (
        False  # Skip backup gracefully if pre-hook fails
    )
    pre_restore_script: Optional[str] = None  # Script to run before restore
    post_restore_script: Optional[str] = None  # Script to run after restore
    pre_restore_hook_timeout: Optional[int] = 300
    post_restore_hook_timeout: Optional[int] = 300
    continue_on_restore_hook_failure: Optional[bool] = False
    mode: str = "full"  # full: backups + observability, observe: observability-only
    bypass_lock: bool = (
        False  # Use --bypass-lock for read-only storage access (observe-only repos)
    )
    custom_flags: Optional[str] = (
        None  # Custom command-line flags for borg create (e.g., "--stats --list")
    )
    _validate_custom_flags = borg_flags_validator("custom_flags", "create")
    # Borg 2 by version or by a Borg-2-only encryption, as the route decides
    _validate_custom_flags_major = borg_flags_major_validator(
        "custom_flags", "create", lambda data: 2 if _uses_borg2_payload(data) else 1
    )
    upload_ratelimit_kib: Optional[int] = None
    source_connection_id: Optional[int] = (
        None  # SSH connection ID for remote data source (pull-based backups)
    )
    keyfile_content: Optional[str] = (
        None  # Content of borg keyfile for keyfile/keyfile-blake2 encryption
    )
    execution_target: str = "local"  # local, ssh, agent
    executor_type: Optional[str] = None  # server, agent
    agent_machine_id: Optional[int] = None  # Agent that executes backups
    storage_backend: str = "local"  # local, ssh, agent_local, rclone
    rclone_remote_id: Optional[int] = None
    rclone_remote_path: Optional[str] = None
    rclone_sftp_ssh_key_id: Optional[int] = None
    cloud_mirror_enabled: bool = False
    rclone_remote_path_verified: bool = False
    rclone_sync_policy: str = "after_success"
    rclone_sync_cron_expression: Optional[str] = None
    rclone_sync_timezone: Optional[str] = None
    rclone_extra_flags: Optional[List[str]] = None
    rclone_cache_path: Optional[str] = None

    @field_validator("passphrase")
    @classmethod
    def _passphrase_single_line(cls, value: Optional[str]) -> Optional[str]:
        return _single_line_passphrase(value)


class RepositoryUpdate(BaseModel):
    # A key the route does not apply is refused, not dropped behind a 200.
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = None
    path: Optional[str] = None
    compression: Optional[str] = None
    source_directories: Optional[List[str]] = None
    source_locations: Optional[List[Dict[str, Any]]] = None
    exclude_patterns: Optional[List[str]] = None
    connection_id: Optional[int] = None  # SSH connection ID for repository location
    remote_path: Optional[str] = None
    pre_backup_script: Optional[str] = None
    post_backup_script: Optional[str] = None
    pre_backup_script_parameters: Optional[Dict[str, Any]] = None
    post_backup_script_parameters: Optional[Dict[str, Any]] = None
    hook_timeout: Optional[int] = None  # Legacy, use pre/post_hook_timeout
    pre_hook_timeout: Optional[int] = None
    post_hook_timeout: Optional[int] = None
    continue_on_hook_failure: Optional[bool] = None
    skip_on_hook_failure: Optional[bool] = (
        None  # Skip backup gracefully if pre-hook fails
    )
    pre_restore_script: Optional[str] = None
    post_restore_script: Optional[str] = None
    pre_restore_hook_timeout: Optional[int] = None
    post_restore_hook_timeout: Optional[int] = None
    continue_on_restore_hook_failure: Optional[bool] = None
    mode: Optional[str] = (
        None  # full: backups + observability, observe: observability-only
    )
    bypass_lock: Optional[bool] = None  # Use --bypass-lock for read-only storage access
    history_index_excludes: Optional[List[str]] = None
    index_mode: Optional[Literal["full", "archives", "off"]] = None
    custom_flags: Optional[str] = None  # Custom command-line flags for borg create
    _validate_custom_flags = borg_flags_validator("custom_flags", "create")
    upload_ratelimit_kib: Optional[int] = None
    source_connection_id: Optional[int] = (
        None  # SSH connection ID for remote data source
    )
    execution_target: Optional[str] = None  # local, ssh, agent
    executor_type: Optional[str] = None  # server, agent
    agent_machine_id: Optional[int] = None  # Agent that executes backups
    storage_backend: Optional[str] = None
    rclone_remote_id: Optional[int] = None
    rclone_remote_path: Optional[str] = None
    rclone_sftp_ssh_key_id: Optional[int] = None
    cloud_mirror_enabled: Optional[bool] = None
    rclone_remote_path_verified: Optional[bool] = None
    rclone_sync_policy: Optional[str] = None
    rclone_sync_cron_expression: Optional[str] = None
    rclone_sync_timezone: Optional[str] = None
    rclone_extra_flags: Optional[List[str]] = None
    rclone_cache_path: Optional[str] = None
    passphrase: Optional[str] = None  # Blank or absent keeps the stored one

    @field_validator("passphrase")
    @classmethod
    def _passphrase_single_line(cls, value: Optional[str]) -> Optional[str]:
        return _single_line_passphrase(value)


class RepositoryInfo(BaseModel):
    id: int
    name: str
    path: str
    encryption: str
    compression: str
    source_directories: Optional[List[str]]
    last_backup: Optional[str]
    total_size: Optional[str]
    archive_count: int
    is_active: bool
    created_at: str
    updated_at: Optional[str]


def _uses_borg2_payload(data: Union[RepositoryCreate, RepositoryImport]) -> bool:
    requested_version = borg_major(data)
    return requested_version == 2 or data.encryption in V2_ONLY_ENCRYPTION_MODES


def _reject_unsafe_repository_location(path: Optional[str]) -> None:
    """Refuse a location ssh could read as an option when Borg opens it."""
    try:
        validate_repository_location(path)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.verificationFailed",
                "params": {"error": str(exc)},
            },
        ) from exc


def _reject_borg2_only_url_for_borg1(
    path: Optional[str],
    *,
    borg2: bool,
    connection_id: Optional[int],
    agent: bool,
) -> None:
    """Refuse a repository URL only Borg 2 can open for a Borg 1 repository.

    Borg 1 refuses none of them: it reads the ``scheme://`` forms as a local
    directory and the ``name:`` forms as an ssh host of that name, so every job
    on such a repository fails with an error that names something else. With
    an SSH connection the path is a directory on that host and is left alone.
    An agent hands the path to Borg as it is, so only there can ``s3:path``
    have meant an ssh host; the answer for an agent says how to write one.
    """
    if borg2 or connection_id:
        return
    prefix = borg2_only_url_prefix(path)
    if prefix is None:
        return
    if prefix.endswith("//") or not agent:
        detail = {
            "key": "backend.errors.repo.borg2OnlyUrl",
            "params": {"scheme": prefix},
        }
    else:
        detail = {
            "key": "backend.errors.repo.borg2OnlyUrlOrSshHost",
            "params": {"scheme": prefix, "host": prefix[:-1]},
        }
    raise HTTPException(status_code=400, detail=detail)


def _reject_borg1_ssh_address_for_borg2(
    path: Optional[str],
    *,
    borg2: bool,
    connection_id: Optional[int],
) -> None:
    """Refuse Borg 1's short SSH form `[user@]host:path` for a Borg 2
    repository: Borg 2 reads it as a local directory and creates the
    repository on the machine that runs Borg instead of that host. With an SSH
    connection the path is a directory on that host and is left alone.
    """
    if not borg2 or connection_id:
        return
    host = borg1_ssh_address_host(path)
    if host is None:
        return
    raise HTTPException(
        status_code=400,
        detail={
            "key": "backend.errors.repo.borg1OnlySshAddress",
            "params": {"host": host},
        },
    )


def _is_rclone_payload(data: Union[RepositoryCreate, RepositoryImport]) -> bool:
    return (getattr(data, "storage_backend", "local") or "local") == "rclone"


def _payload_uses_rclone(data: Union[RepositoryCreate, RepositoryImport]) -> bool:
    return (
        _is_rclone_payload(data)
        or _is_direct_rclone_payload(data)
        or getattr(data, "cloud_mirror_enabled", False) is True
    )


def _require_rclone_feature(db: Session) -> None:
    require_feature_access(db, RCLONE_FEATURE)


def _is_direct_rclone_payload(
    data: Union[RepositoryCreate, RepositoryImport, RepositoryUpdate],
) -> bool:
    return (
        getattr(data, "storage_backend", "local") or "local"
    ).lower() == DIRECT_RCLONE_STORAGE_BACKEND


def _is_direct_rclone_url(path: Optional[str]) -> bool:
    return bool((path or "").strip().startswith("rclone:"))


def _normalize_direct_rclone_url(path: Optional[str]) -> str:
    repo_path = (path or "").strip()
    if not repo_path or not re.match(r"^rclone:[^:/]+:.+$", repo_path):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.directInvalidUrl"},
        )
    return repo_path


def _is_cloud_mirror_payload(
    data: Union[RepositoryCreate, RepositoryImport, RepositoryUpdate],
) -> bool:
    return bool(getattr(data, "cloud_mirror_enabled", False))


def _primary_storage_backend(repository: Repository) -> str:
    if repository.repository_type == "rclone":
        if is_borg2(repository) and _is_direct_rclone_url(repository.path):
            return DIRECT_RCLONE_STORAGE_BACKEND
        return "rclone"
    if repository_executor_type(repository) == "agent":
        return "agent_local"
    if repository.connection_id or repository.repository_type == "ssh":
        return "ssh"
    return "local"


def _mirror_source_backend_for_payload(
    data: Union[RepositoryCreate, RepositoryImport],
) -> str:
    if _normalize_repository_executor(data) == "agent":
        return "agent"
    storage_backend = (getattr(data, "storage_backend", "local") or "local").lower()
    if data.connection_id or storage_backend == "ssh":
        return "ssh"
    return "local"


def _mirror_source_backend_for_repository(repository: Repository) -> str:
    if repository_executor_type(repository) == "agent":
        return "agent"
    if (
        repository.connection_id
        or repository.repository_type == "ssh"
        or (repository.path or "").startswith("ssh://")
    ):
        return "ssh"
    return "local"


def _require_agent_capability(agent: AgentMachine, capability: str) -> None:
    capabilities = agent.capabilities or []
    if capability not in capabilities:
        raise HTTPException(
            status_code=409,
            detail={
                "key": "backend.errors.agents.capabilityMissing",
                "params": {"capability": capability},
            },
        )


def _require_agent_rclone_sync_capability(
    agent_machine_id: Optional[int], db: Session
) -> AgentMachine:
    agent = _require_queueable_agent(agent_machine_id, db)
    _require_agent_capability(agent, AGENT_RCLONE_SYNC_CAPABILITY)
    return agent


def _repository_has_cloud_mirror(
    repository: Repository, storage: RepositoryStorage | None
) -> bool:
    return bool(
        storage
        and storage.backend == "rclone"
        and repository.repository_type != "rclone"
    )


def _is_direct_rclone_repository(
    repository: Repository, storage: RepositoryStorage | None = None
) -> bool:
    return bool(
        repository.repository_type == "rclone"
        and is_borg2(repository)
        and _is_direct_rclone_url(repository.path)
        and storage is None
    )


def _apply_mirror_source_strategy(
    storage: RepositoryStorage, repository: Repository
) -> None:
    source_backend = _mirror_source_backend_for_repository(repository)
    if source_backend == "agent":
        storage.cache_path = None
        storage.sync_direction = SYNC_DIRECTION_AGENT_TO_REMOTE
    elif source_backend == "ssh":
        storage.cache_path = None
        storage.sync_direction = SYNC_DIRECTION_SSHFS_TO_REMOTE
    else:
        storage.cache_path = repository.path
        storage.sync_direction = SYNC_DIRECTION_PRIMARY_TO_REMOTE
    if source_backend != "ssh":
        storage.sftp_ssh_key_id = None


def _reject_unsupported_rclone_borg2(
    data: Union[RepositoryCreate, RepositoryImport],
) -> None:
    if _is_rclone_payload(data) and _uses_borg2_payload(data):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.borgV2Unsupported"},
        )


def _raise_direct_rclone_incompatible_payload() -> None:
    raise HTTPException(
        status_code=400,
        detail={"key": "backend.errors.rclone.directIncompatiblePayload"},
    )


def _validate_direct_rclone_payload(
    data: Union[RepositoryCreate, RepositoryImport],
    db: Session,
) -> str:
    if not is_borg2(data):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.directBorg2Required"},
        )

    if (
        getattr(data, "rclone_cache_path", None)
        or data.connection_id
        or _normalize_repository_executor(data) == "agent"
        or _normalize_execution_target(data.execution_target) != "local"
        or data.agent_machine_id is not None
        or data.cloud_mirror_enabled
        or data.rclone_remote_id is not None
        or bool((data.rclone_remote_path or "").strip())
        or data.rclone_sftp_ssh_key_id is not None
        or bool(data.rclone_extra_flags)
        or data.rclone_sync_policy != "after_success"
        or bool((data.rclone_sync_cron_expression or "").strip())
        or bool((data.rclone_sync_timezone or "").strip())
    ):
        _raise_direct_rclone_incompatible_payload()

    repo_path = _normalize_direct_rclone_url(data.path)
    _require_borg2_feature(db)
    return repo_path


def _validate_direct_rclone_update(
    repo_data: RepositoryUpdate,
    update_data: dict[str, Any],
) -> None:
    if (
        repo_data.cloud_mirror_enabled is True
        or repo_data.rclone_remote_path_verified is True
        or bool((repo_data.rclone_cache_path or "").strip())
        or repo_data.rclone_remote_id is not None
        or bool((repo_data.rclone_remote_path or "").strip())
        or repo_data.rclone_sftp_ssh_key_id is not None
        or bool(repo_data.rclone_extra_flags)
        or bool((repo_data.rclone_sync_cron_expression or "").strip())
        or bool((repo_data.rclone_sync_timezone or "").strip())
        or (
            "rclone_sync_policy" in update_data
            and repo_data.rclone_sync_policy != "after_success"
        )
        or repo_data.connection_id is not None
        or _normalize_repository_executor(repo_data) == "agent"
        or (
            repo_data.execution_target is not None
            and _normalize_execution_target(repo_data.execution_target) != "local"
        )
        or repo_data.agent_machine_id is not None
    ):
        _raise_direct_rclone_incompatible_payload()

    if (
        "storage_backend" in update_data
        and repo_data.storage_backend != DIRECT_RCLONE_STORAGE_BACKEND
    ):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.updateUnsupported"},
        )

    if repo_data.path is not None:
        _normalize_direct_rclone_url(repo_data.path)


def _strip_direct_rclone_noop_update_fields(update_data: dict[str, Any]) -> None:
    for key in (
        "storage_backend",
        "rclone_remote_id",
        "rclone_remote_path",
        "rclone_sftp_ssh_key_id",
        "rclone_sync_policy",
        "rclone_sync_cron_expression",
        "rclone_sync_timezone",
        "rclone_extra_flags",
        "rclone_cache_path",
        "cloud_mirror_enabled",
        "rclone_remote_path_verified",
        "connection_id",
        "agent_machine_id",
    ):
        update_data.pop(key, None)


def _strip_cached_rclone_noop_update_fields(
    repo_data: RepositoryUpdate, update_data: dict[str, Any]
) -> None:
    if "storage_backend" in update_data and repo_data.storage_backend != "rclone":
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.updateUnsupported"},
        )

    if "connection_id" in update_data:
        if repo_data.connection_id is not None:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.rclone.updateUnsupported"},
            )
        update_data.pop("connection_id", None)

    if "execution_target" in update_data:
        if _normalize_execution_target(repo_data.execution_target) != "local":
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.rclone.updateUnsupported"},
            )
        update_data.pop("execution_target", None)

    if "executor_type" in update_data:
        if _normalize_repository_executor(repo_data) != "server":
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.rclone.updateUnsupported"},
            )
        update_data.pop("executor_type", None)

    if "agent_machine_id" in update_data:
        if repo_data.agent_machine_id is not None:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.rclone.updateUnsupported"},
            )
        update_data.pop("agent_machine_id", None)


def _strip_disabled_rclone_noop_update_fields(update_data: dict[str, Any]) -> None:
    default_values = {
        "cloud_mirror_enabled": {None, False},
        "rclone_remote_id": {None},
        "rclone_remote_path": {None, ""},
        "rclone_sftp_ssh_key_id": {None},
        "rclone_remote_path_verified": {None, False},
        "rclone_sync_policy": {None, "after_success"},
        "rclone_sync_cron_expression": {None, ""},
        "rclone_sync_timezone": {None, ""},
    }
    for key, allowed_values in default_values.items():
        if key in update_data and update_data[key] in allowed_values:
            update_data.pop(key, None)
    if "rclone_extra_flags" in update_data and update_data["rclone_extra_flags"] in (
        None,
        [],
    ):
        update_data.pop("rclone_extra_flags", None)


def _rclone_feature_gate_updates(
    repo_data: RepositoryUpdate,
    update_data: dict[str, Any],
    requested_rclone_updates: set[str],
) -> set[str]:
    if repo_data.cloud_mirror_enabled is True:
        return requested_rclone_updates

    exempt_updates = {"cloud_mirror_enabled"}
    if update_data.get("storage_backend") in (None, "local", "ssh", "agent_local"):
        exempt_updates.add("storage_backend")

    default_values = {
        "rclone_remote_id": {None},
        "rclone_remote_path": {None, ""},
        "rclone_sftp_ssh_key_id": {None},
        "rclone_remote_path_verified": {None, False},
        "rclone_sync_policy": {None, "after_success"},
        "rclone_sync_cron_expression": {None, ""},
        "rclone_sync_timezone": {None, ""},
        "rclone_cache_path": {None, ""},
    }
    for key, allowed_values in default_values.items():
        if key in update_data and update_data[key] in allowed_values:
            exempt_updates.add(key)

    if update_data.get("rclone_extra_flags") in (None, []):
        exempt_updates.add("rclone_extra_flags")

    return requested_rclone_updates - exempt_updates


def _raise_rclone_schedule_error(exc: Exception) -> None:
    message = str(exc) or exc.__class__.__name__
    if isinstance(exc, InvalidScheduleTimezone):
        key = "backend.errors.rclone.invalidScheduleTimezone"
    elif "cron expression is required" in message:
        key = "backend.errors.rclone.scheduleCronRequired"
    elif "invalid rclone sync policy" in message:
        key = "backend.errors.rclone.invalidSyncPolicy"
    else:
        key = "backend.errors.rclone.invalidScheduleCron"
    raise HTTPException(
        status_code=400,
        detail={"key": key, "message": message},
    ) from exc


def _validate_rclone_schedule_payload(
    data: Union[RepositoryCreate, RepositoryImport, RepositoryUpdate],
    *,
    storage: RepositoryStorage | None = None,
) -> None:
    policy = (
        data.rclone_sync_policy
        if data.rclone_sync_policy is not None
        else (storage.sync_policy if storage else "after_success")
    )
    if policy not in VALID_SYNC_POLICIES:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.invalidSyncPolicy"},
        )
    if policy != "scheduled":
        timezone_value = data.rclone_sync_timezone
        if timezone_value is not None:
            try:
                normalize_schedule_timezone(timezone_value)
            except InvalidScheduleTimezone as exc:
                _raise_rclone_schedule_error(exc)
        return

    cron_expression = (
        data.rclone_sync_cron_expression
        if data.rclone_sync_cron_expression is not None
        else (storage.sync_cron_expression if storage else None)
    )
    cron_expression = (cron_expression or "").strip()
    if not cron_expression:
        _raise_rclone_schedule_error(
            ValueError("rclone schedule cron expression is required")
        )

    timezone_value = (
        data.rclone_sync_timezone
        if data.rclone_sync_timezone is not None
        else (storage.sync_timezone if storage else DEFAULT_SCHEDULE_TIMEZONE)
    )
    try:
        timezone_name = normalize_schedule_timezone(timezone_value)
        calculate_next_cron_run(
            cron_expression,
            datetime.now(timezone.utc),
            timezone_name,
        )
    except Exception as exc:
        _raise_rclone_schedule_error(exc)


def _validate_rclone_payload(
    data: Union[RepositoryCreate, RepositoryImport],
    db: Session,
) -> RcloneRemote:
    if getattr(data, "rclone_cache_path", None):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.cachePathServerOwned"},
        )
    if _normalize_repository_executor(data) == "agent":
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.agentUnsupported"},
        )
    if data.connection_id:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.sshConnectionUnsupported"},
        )
    if not data.rclone_remote_id:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.remoteRequired"},
        )
    if not data.rclone_remote_path:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.remotePathRequired"},
        )
    if data.rclone_sync_policy not in VALID_SYNC_POLICIES:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.invalidSyncPolicy"},
        )
    _validate_rclone_schedule_payload(data)
    remote = (
        db.query(RcloneRemote).filter(RcloneRemote.id == data.rclone_remote_id).first()
    )
    if not remote:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.rclone.remoteNotFound"},
        )
    try:
        normalize_extra_flags(data.rclone_extra_flags)
        rclone_repository_service.build_storage(
            repository_id=1,
            remote_id=remote.id,
            remote_path=data.rclone_remote_path,
            sync_policy=data.rclone_sync_policy,
            extra_flags=data.rclone_extra_flags,
            sync_cron_expression=data.rclone_sync_cron_expression,
            sync_timezone=data.rclone_sync_timezone,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.invalidPayload", "message": str(exc)},
        ) from exc
    return remote


def _require_sftp_ssh_key(ssh_key_id: int | None, db: Session) -> None:
    if ssh_key_id is None:
        return
    if not db.query(SSHKey.id).filter(SSHKey.id == ssh_key_id).first():
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.ssh.sshKeyNotFound"}
        )


def _validate_cloud_mirror_payload(
    data: Union[RepositoryCreate, RepositoryImport],
    db: Session,
) -> RcloneRemote | None:
    if getattr(data, "rclone_cache_path", None):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.cachePathServerOwned"},
        )
    if not _is_cloud_mirror_payload(data):
        return None
    source_backend = _mirror_source_backend_for_payload(data)
    if source_backend == "agent":
        _require_agent_rclone_sync_capability(data.agent_machine_id, db)
    if source_backend == "ssh" and not data.connection_id:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.mirrorUnsupportedPrimary"},
        )
    _require_sftp_ssh_key(data.rclone_sftp_ssh_key_id, db)
    if not data.rclone_remote_id:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.remoteRequired"},
        )
    if not data.rclone_remote_path:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.remotePathRequired"},
        )
    if data.rclone_sync_policy not in VALID_SYNC_POLICIES:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.invalidSyncPolicy"},
        )
    _validate_rclone_schedule_payload(data)
    remote = (
        db.query(RcloneRemote).filter(RcloneRemote.id == data.rclone_remote_id).first()
    )
    if not remote:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.rclone.remoteNotFound"},
        )
    try:
        normalize_extra_flags(data.rclone_extra_flags)
        normalize_rclone_relative_path(data.rclone_remote_path)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.invalidPayload", "message": str(exc)},
        ) from exc
    return remote


async def _preflight_cloud_mirror_path(
    data: Union[RepositoryCreate, RepositoryImport],
    remote: RcloneRemote | None,
) -> None:
    if not remote:
        return
    try:
        await rclone_repository_service.preflight_remote_path(
            remote,
            data.rclone_remote_path or "",
            verified_non_empty=bool(data.rclone_remote_path_verified),
        )
    except ValueError as exc:
        message = str(exc)
        key = (
            "backend.errors.rclone.remotePathNotVerified"
            if "not empty" in message
            else "backend.errors.rclone.remotePathPreflightFailed"
        )
        raise HTTPException(
            status_code=400,
            detail={"key": key, "message": message},
        ) from exc


def _discard_rclone_repository_record(
    db: Session,
    repository: Repository,
    storage: RepositoryStorage,
) -> None:
    repository_id = repository.id
    cache_path = storage.cache_path
    db.rollback()
    if repository_id is not None:
        db.query(RepositoryStorage).filter(
            RepositoryStorage.repository_id == repository_id
        ).delete(synchronize_session=False)
        db.query(Repository).filter(Repository.id == repository_id).delete(
            synchronize_session=False
        )
        db.commit()
    if cache_path:
        shutil.rmtree(cache_path, ignore_errors=True)


@dataclass
class _ListPageRows:
    """What the repository list reads per card, loaded once for the page
    (#1091): the storage rows by repository, the agent machines by id, the
    rclone remotes by id, and the newest rclone sync by repository. The
    rclone details rows are only held here, so the facade's `db.get` finds
    them in the identity map."""

    storages: Dict[int, RepositoryStorage]
    agents: Dict[int, AgentMachine]
    remotes: Dict[int, RcloneRemote] = field(default_factory=dict)
    latest_syncs: Dict[int, Operation] = field(default_factory=dict)
    rclone_details: List[OperationRcloneDetails] = field(default_factory=list)


def _load_list_page_rows(
    db: Session, repositories: List[Repository], repository_ids: List[int]
) -> _ListPageRows:
    agent_ids = {r.agent_machine_id for r in repositories if r.agent_machine_id}
    agents = (
        {
            agent.id: agent
            for agent in db.query(AgentMachine)
            .filter(AgentMachine.id.in_(sorted(agent_ids)))
            .all()
        }
        if agent_ids
        else {}
    )
    storages = {
        storage.repository_id: storage
        for storage in db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id.in_(repository_ids))
        .all()
    }
    page = _ListPageRows(storages=storages, agents=agents)
    rclone = [s for s in storages.values() if s.backend == "rclone"]
    if not rclone:
        return page
    remote_ids = sorted({s.rclone_remote_id for s in rclone if s.rclone_remote_id})
    if remote_ids:
        page.remotes = {
            remote.id: remote
            for remote in db.query(RcloneRemote)
            .filter(RcloneRemote.id.in_(remote_ids))
            .all()
        }
    ranked = (
        db.query(
            Operation.id.label("id"),
            func.row_number()
            .over(
                partition_by=Operation.repository_id,
                order_by=(Operation.created_at.desc(), Operation.id.desc()),
            )
            .label("rank"),
        )
        .filter(
            Operation.repository_id.in_(sorted(s.repository_id for s in rclone)),
            Operation.kind == "rclone_sync",
        )
        .subquery()
    )
    latest = (
        db.query(Operation)
        .join(ranked, ranked.c.id == Operation.id)
        .filter(ranked.c.rank == 1)
        .all()
    )
    page.latest_syncs = {op.repository_id: op for op in latest}
    if latest:
        page.rclone_details = (
            db.query(OperationRcloneDetails)
            .filter(OperationRcloneDetails.operation_id.in_([op.id for op in latest]))
            .all()
        )
    return page


def _serialize_rclone_storage(
    repository: Repository,
    db: Session,
    *,
    log_save_policy: str | None = None,
    page: Optional[_ListPageRows] = None,
) -> Optional[Dict[str, Any]]:
    """`page` is the list route's rows, loaded once for the page;
    single-repository callers leave it out and query."""
    if page is not None:
        storage = page.storages.get(repository.id)
    else:
        storage = (
            db.query(RepositoryStorage)
            .filter(RepositoryStorage.repository_id == repository.id)
            .first()
        )
    if not storage or storage.backend != "rclone":
        return None
    if page is not None:
        remote = page.remotes.get(storage.rclone_remote_id)
    else:
        remote = (
            db.query(RcloneRemote)
            .filter(RcloneRemote.id == storage.rclone_remote_id)
            .first()
        )
    status = rclone_repository_service.serialize_status(repository, storage, remote)
    status.update(
        _agent_machine_summary(
            repository, db, agents=page.agents if page is not None else None
        )
    )
    if page is not None:
        latest_operation = page.latest_syncs.get(repository.id)
    else:
        latest_operation = (
            db.query(Operation)
            .filter(
                Operation.repository_id == repository.id,
                Operation.kind == "rclone_sync",
            )
            .order_by(Operation.created_at.desc(), Operation.id.desc())
            .first()
        )
    latest_job = (
        RcloneSyncFacade(db, latest_operation) if latest_operation is not None else None
    )
    if log_save_policy is None:
        log_save_policy = get_log_save_policy(db)
    status["latest_sync_job"] = (
        {
            "id": latest_job.id,
            "triggered_by": latest_job.triggered_by,
            "status": latest_job.status,
            "scheduled_for": format_datetime(latest_job.scheduled_for),
            "started_at": format_datetime(latest_job.started_at),
            "completed_at": format_datetime(latest_job.completed_at),
            "error_text": latest_job.error_text,
            "operation": latest_job.operation,
            "has_log": job_has_logs_by_policy(
                latest_job,
                log_save_policy,
                output_text=[latest_job.log_text, latest_job.error_text],
                file_path=latest_job.log_path,
            ),
        }
        if latest_job
        else None
    )
    return status


def _queue_initial_cloud_mirror_sync(db: Session, repository: Repository) -> None:
    """Queue the first mirror sync for a newly created cloud repository. The
    runner dispatches it (spec 7.1); nothing is spawned here."""
    storage = (
        db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .first()
    )
    if not storage or storage.backend != "rclone":
        return
    operation = enqueue(
        db,
        "rclone_sync",
        repository_id=repository.id,
        trigger="import",
        commit=False,
    )
    job = RcloneSyncFacade(db, operation)
    job.direction = storage.sync_direction
    job.operation = "sync"
    storage.sync_status = "pending"
    storage.last_sync_error = None
    db.commit()
    wake_runner()


def resume_pending_initial_cloud_mirror_sync_operations() -> int:
    """Requeue an initial mirror sync a restart interrupted.

    Spec 7.6 would mark a `running` non-index operation failed, which is right
    for a Borg command holding a lock and wrong for a mirror sync: `rclone
    sync` is itself a reconciliation, so re-running it is safe and is what the
    pre-phase-6 code did. Runs before `OperationRunner.recover_on_startup`, so
    recovery sees a `queued` row and leaves it alone.
    """
    db = SessionLocal()
    try:
        operations = (
            db.query(Operation)
            .filter(
                Operation.kind == "rclone_sync",
                Operation.trigger == "import",
                Operation.status.in_(("queued", "running")),
            )
            .order_by(Operation.id.asc())
            .all()
        )
        resumed = 0
        for operation in operations:
            storage = (
                db.query(RepositoryStorage)
                .filter(RepositoryStorage.repository_id == operation.repository_id)
                .first()
            )
            if storage:
                storage.sync_status = "pending"
                storage.last_sync_error = None
            job = RcloneSyncFacade(db, operation)
            job.status = "pending"
            job.started_at = None
            job.completed_at = None
            job.error_text = None
            resumed += 1
        db.commit()
        if resumed:
            wake_runner()
        return resumed
    finally:
        db.close()


def _agent_machine_summary(
    repository: Repository,
    db: Session,
    *,
    agents: Optional[Dict[int, AgentMachine]] = None,
) -> Dict[str, Any]:
    """`agents` is the list route's machines by id, loaded once for the
    page; single-repository callers leave it out and query."""
    if not repository.agent_machine_id:
        return {
            "agent_machine_name": None,
            "agent_machine_status": None,
        }
    if agents is not None:
        agent = agents.get(repository.agent_machine_id)
    else:
        agent = (
            db.query(AgentMachine)
            .filter(AgentMachine.id == repository.agent_machine_id)
            .first()
        )
    return {
        "agent_machine_name": agent.name if agent else None,
        "agent_machine_status": agent.status if agent else None,
    }


def _require_borg2_feature(db: Session) -> None:
    current_plan = get_current_plan(db)
    required = FEATURES["borg_v2"]
    if not has_feature(db, "borg_v2"):
        raise HTTPException(
            status_code=403,
            detail={
                "key": "backend.errors.plan.featureNotAvailable",
                "feature": "borg_v2",
                "required": required.value,
                "current": current_plan.value,
            },
        )


def _normalize_execution_target(value: Optional[str]) -> str:
    execution_target = (value or "local").strip().lower()
    if execution_target not in {"local", "ssh", "agent"}:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.invalidExecutionTarget"},
        )
    return execution_target


def _normalize_repository_executor(
    repo_data: Union[RepositoryCreate, RepositoryImport, RepositoryUpdate],
) -> str:
    return normalize_executor_type(
        getattr(repo_data, "executor_type", None),
        execution_target=getattr(repo_data, "execution_target", None),
    )


def _build_repository_path_from_connection(
    raw_path: str, connection_id: int, db: Session
) -> str:
    connection_details = get_connection_details(connection_id, db)
    return build_ssh_repository_path(raw_path, connection_details)


def _require_queueable_agent(
    agent_machine_id: Optional[int], db: Session
) -> AgentMachine:
    if agent_machine_id is None:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.agents.agentRequired"},
        )

    agent = db.query(AgentMachine).filter(AgentMachine.id == agent_machine_id).first()
    if not agent:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.agents.agentNotFound"},
        )
    if agent.deleted_at is not None or agent.status in ("disabled", "revoked"):
        raise HTTPException(
            status_code=409,
            detail={"key": "backend.errors.agents.agentNotQueueable"},
        )
    return agent


def _reject_agent_repository_ssh_target(
    *,
    path: Optional[str],
    connection_id: Optional[int],
    execution_target: Optional[str],
) -> None:
    """Reject only a server-managed SSH connection for an agent repository.

    An agent reaches its repository over its OWN SSH setup (mounted key /
    known_hosts), so ``ssh://`` paths and ``execution_target="ssh"`` are fully
    supported: the agent backup/operation payload already carries the path +
    remote_path and the agent runs ``borg ... --remote-path`` itself. Only a
    server-managed ``connection_id`` (an ``ssh_connections`` row that only the
    Borg UI server can use, not the agent) stays unsupported.
    """
    if connection_id:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.agentRepositorySshUnsupported"},
        )


async def _validate_agent_repository_payload(
    repo_data: Union[RepositoryCreate, RepositoryImport], db: Session
) -> AgentMachine:
    _reject_agent_repository_ssh_target(
        path=repo_data.path,
        connection_id=repo_data.connection_id,
        execution_target=repo_data.execution_target,
    )
    agent = _require_queueable_agent(repo_data.agent_machine_id, db)

    if _uses_borg2_payload(repo_data):
        require_agent_borg2(agent)

    encrypted = repo_data.encryption in [
        "repokey",
        "keyfile",
        "repokey-blake2",
        "keyfile-blake2",
        "repokey-aes-ocb",
        "repokey-chacha20-poly1305",
        "keyfile-aes-ocb",
        "keyfile-chacha20-poly1305",
    ]
    if encrypted and not (repo_data.passphrase or "").strip():
        # Agent repos run every borg op on the agent, so the server never needs
        # the passphrase — but confirm the agent has one, or the repo would be
        # openable by neither. The agent returns a boolean, never the value.
        if not await _agent_has_passphrase(agent):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.repo.agentPassphraseUnavailable",
                    "params": {"mode": repo_data.encryption},
                },
            )

    return agent


async def _agent_has_passphrase(agent: AgentMachine) -> bool:
    """Ask the agent whether it has a ``$BORG_PASSPHRASE`` of its own — a
    boolean, never the passphrase value. False when the agent is offline or does
    not set one."""
    try:
        result = await agent_connection_manager.send_command(
            agent.id,
            command="agent.repository_defaults",
            payload={},
            timeout_seconds=AGENT_FILESYSTEM_BROWSE_TIMEOUT_SECONDS,
            wait_for_result=True,
        )
    except (AgentConnectionUnavailable, AgentCommandTimeout, AgentCommandError):
        return False
    except Exception:
        # Fail closed: any unexpected error reaching the agent (e.g. the websocket
        # layer re-raising a connection reset) must not surface as a 500 — treat it
        # as "passphrase not confirmed" so the caller asks for one instead.
        logger.warning(
            "Failed to confirm agent passphrase; treating as unavailable",
            agent_id=agent.id,
            exc_info=True,
        )
        return False
    return bool(isinstance(result, dict) and result.get("has_passphrase"))


def _reject_agent_borg2_payload(
    repo_data: Union[RepositoryCreate, RepositoryImport], *, imported: bool
) -> None:
    """Refuse what the Borg 2 routes refuse for a server repository: a mode
    repo-create does not know, and a URL Borg 2 reads as a local directory."""
    if not imported and repo_data.encryption not in BORG2_ENCRYPTION_MODES:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.invalidEncryption",
                "params": {
                    "mode": repo_data.encryption,
                    "valid": BORG2_ENCRYPTION_MODES,
                },
            },
        )
    refusal = borg2_repository_url_refusal(repo_data.path)
    if refusal:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.verificationFailed"
                if imported
                else "backend.errors.repo.initFailed",
                "params": {"error": refusal},
            },
        )


# The inline shell scripts an agent repository can never run.
INLINE_SCRIPT_FIELDS = (
    "pre_backup_script",
    "post_backup_script",
    "pre_restore_script",
    "post_restore_script",
)


def _agent_repository_scripts_refused() -> HTTPException:
    # The server cannot run a shell script for an agent repository: it would
    # act on the wrong machine. Its hooks are scripts its agent publishes.
    return HTTPException(
        status_code=400,
        detail={"key": "backend.errors.scripts.agentRepositoryRunsAgentScripts"},
    )


def _reject_scripts_the_executor_cannot_run(
    db: Session,
    repository: Repository,
    repo_data: RepositoryUpdate,
    target_executor_type: str,
) -> None:
    """Refuse an update that leaves a repository with hooks its executor
    cannot run: an inline shell script or a library script on an agent
    repository, an agent script on a server repository. A stored inline
    script sent back unchanged is not a new one."""
    was_agent = repository_executor_type(repository) == "agent"
    fields = INLINE_SCRIPT_FIELDS
    if target_executor_type == "agent":
        sent = {f: getattr(repo_data, f) for f in fields}
        if any(
            value is not None
            and value.strip()
            and value != (getattr(repository, f) or "")
            for f, value in sent.items()
        ):
            raise _agent_repository_scripts_refused()
        if not was_agent:
            kept_inline = any(
                (
                    sent[f] if sent[f] is not None else getattr(repository, f) or ""
                ).strip()
                for f in fields
            )
            library_hooks = (
                db.query(RepositoryScript.id)
                .filter(
                    RepositoryScript.repository_id == repository.id,
                    RepositoryScript.enabled == True,  # noqa: E712
                    RepositoryScript.script_id.isnot(None),
                )
                .first()
            )
            if kept_inline or library_hooks:
                raise _agent_repository_scripts_refused()
    elif was_agent and (
        db.query(RepositoryScript.id)
        .filter(
            RepositoryScript.repository_id == repository.id,
            RepositoryScript.agent_script_name.isnot(None),
        )
        .first()
    ):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.scripts.agentScriptNeedsAgentRepository"},
        )


async def _create_agent_repository_record(
    repo_data: Union[RepositoryCreate, RepositoryImport],
    current_user: User,
    db: Session,
    *,
    imported: bool,
):
    if any((getattr(repo_data, f) or "").strip() for f in INLINE_SCRIPT_FIELDS):
        raise _agent_repository_scripts_refused()
    # Borg 2 by version or by a Borg-2-only encryption, as the server path
    # decides; the row and the agent's jobs carry this major.
    borg_version = 2 if _uses_borg2_payload(repo_data) else 1
    _reject_unsafe_repository_location(repo_data.path)
    _reject_borg2_only_url_for_borg1(
        repo_data.path,
        borg2=borg_version == 2,
        connection_id=repo_data.connection_id,
        agent=True,
    )
    if borg_version == 2:
        _reject_agent_borg2_payload(repo_data, imported=imported)
    cloud_mirror_remote = _validate_cloud_mirror_payload(repo_data, db)
    await _preflight_cloud_mirror_path(repo_data, cloud_mirror_remote)
    agent = await _validate_agent_repository_payload(repo_data, db)
    if not imported:
        _require_agent_capability(agent, AGENT_REPOSITORY_INIT_CAPABILITY)
    if cloud_mirror_remote:
        _require_agent_capability(agent, AGENT_RCLONE_SYNC_CAPABILITY)
    repo_path = repo_data.path.strip()
    if not repo_path:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.pathRequired"},
        )

    if db.query(Repository).filter(Repository.name == repo_data.name).first():
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.repositoryNameExists"},
        )

    if db.query(Repository).filter(Repository.path == repo_path).first():
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.repositoryPathExists"},
        )

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_repository_source_payload(
        db=db,
        source_locations=repo_data.source_locations,
        source_connection_id=repo_data.source_connection_id,
        source_directories=repo_data.source_directories,
    )
    source_directories_json = (
        json.dumps(source_directories) if source_directories else None
    )
    source_locations_json = json.dumps(source_locations) if source_locations else None
    exclude_patterns_json = (
        json.dumps(repo_data.exclude_patterns) if repo_data.exclude_patterns else None
    )

    repository = Repository(
        name=repo_data.name,
        path=repo_path,
        encryption=repo_data.encryption,
        compression=repo_data.compression,
        passphrase=repo_data.passphrase,
        source_directories=source_directories_json,
        exclude_patterns=exclude_patterns_json,
        connection_id=None,
        remote_path=repo_data.remote_path,
        repository_type="local",
        execution_target="agent",
        executor_type="agent",
        agent_machine_id=agent.id,
        pre_backup_script=repo_data.pre_backup_script,
        post_backup_script=repo_data.post_backup_script,
        hook_timeout=repo_data.hook_timeout,
        pre_hook_timeout=repo_data.pre_hook_timeout,
        post_hook_timeout=repo_data.post_hook_timeout,
        continue_on_hook_failure=repo_data.continue_on_hook_failure,
        pre_restore_script=repo_data.pre_restore_script,
        post_restore_script=repo_data.post_restore_script,
        pre_restore_hook_timeout=repo_data.pre_restore_hook_timeout,
        post_restore_hook_timeout=repo_data.post_restore_hook_timeout,
        continue_on_restore_hook_failure=repo_data.continue_on_restore_hook_failure,
        skip_on_hook_failure=repo_data.skip_on_hook_failure,
        mode=repo_data.mode,
        bypass_lock=repo_data.bypass_lock,
        custom_flags=repo_data.custom_flags,
        upload_ratelimit_kib=repo_data.upload_ratelimit_kib,
        source_ssh_connection_id=source_connection_id,
        source_locations=source_locations_json,
        borg_version=borg_version,
    )
    db.add(repository)
    db.commit()
    db.refresh(repository)

    if not imported:
        repository_id = repository.id
        try:
            agent_job = queue_agent_repository_operation_job(
                db,
                repository,
                job_kind=AGENT_REPOSITORY_INIT_CAPABILITY,
                operation={"encryption": repository.encryption},
            )
            await dispatch_agent_job_best_effort(
                db,
                agent_job,
                repository_id=repository.id,
            )
            await wait_for_agent_repository_operation_job(
                db,
                agent_job.id,
                timeout_seconds=get_operation_timeouts(db)["init_timeout"],
            )
        except Exception:
            db.rollback()
            repository_to_delete = (
                db.query(Repository).filter(Repository.id == repository_id).first()
            )
            if repository_to_delete:
                db.delete(repository_to_delete)
                db.commit()
            raise

    if cloud_mirror_remote:
        storage = rclone_repository_service.build_mirror_storage(
            repository_id=repository.id,
            source_path=repository.path,
            source_backend="agent",
            remote_id=cloud_mirror_remote.id,
            remote_path=repo_data.rclone_remote_path or "",
            sync_policy=repo_data.rclone_sync_policy,
            extra_flags=repo_data.rclone_extra_flags,
            sync_cron_expression=repo_data.rclone_sync_cron_expression,
            sync_timezone=repo_data.rclone_sync_timezone,
        )
        db.add(storage)
        db.commit()
        if repo_data.rclone_sync_policy == "after_success":
            await rclone_repository_service.sync_repository(db, repository)

    logger.info(
        "Agent-managed repository recorded",
        name=repository.name,
        path=repository.path,
        agent_id=agent.agent_id,
        imported=imported,
        user=current_user.username,
    )

    if imported:
        # Record the verified connect step and hand stats and archive listing
        # to the operations runner (spec section 7.4), same as the
        # server-managed Borg 1 import path.
        try:
            from app.services.operations.enqueue import record_import_connect

            record_import_connect(db, repository, user_id=current_user.id)
        except Exception as e:
            # A failed flush/chain build leaves the session unusable and may
            # leave a half-flushed import_connect row that a later commit on
            # this same session would persist without its follow-ups. Roll the
            # session back before continuing best-effort.
            db.rollback()
            logger.warning(
                "Failed to enqueue post-import operations",
                repository=repository.name,
                error=str(e),
            )

    try:
        mqtt_service.sync_state_with_db(db, reason="agent repository creation")
    except Exception as e:
        logger.warning(
            "Failed to sync repositories with MQTT after agent repository creation",
            repo_id=repository.id,
            error=str(e),
        )

    repository_payload = {
        "id": repository.id,
        "name": repository.name,
        "path": repository.path,
        "encryption": repository.encryption,
        "compression": repository.compression,
        "execution_target": repository.execution_target,
        "executor_type": repository.executor_type,
        "agent_machine_id": repository.agent_machine_id,
        **_agent_machine_summary(repository, db),
        "upload_ratelimit_kib": repository.upload_ratelimit_kib,
    }
    rclone_storage = _serialize_rclone_storage(repository, db)
    if rclone_storage:
        repository_payload["storage_backend"] = _primary_storage_backend(repository)
        repository_payload["rclone_storage"] = rclone_storage

    return {
        "success": True,
        "message": "backend.success.repo.repositoryImported"
        if imported
        else "backend.success.repo.repositoryCreated",
        "repository": repository_payload,
    }


def _validate_repository_name_available(name: str, db: Session) -> None:
    existing_repo = db.query(Repository).filter(Repository.name == name).first()
    if existing_repo:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.repositoryNameExists"},
        )


def _repository_common_values(
    repo_data: Union[RepositoryCreate, RepositoryImport],
) -> dict[str, Any]:
    return {
        "name": repo_data.name,
        "encryption": repo_data.encryption,
        "compression": repo_data.compression,
        "passphrase": repo_data.passphrase,
        "connection_id": None,
        "remote_path": repo_data.remote_path,
        "pre_backup_script": repo_data.pre_backup_script,
        "post_backup_script": repo_data.post_backup_script,
        "hook_timeout": repo_data.hook_timeout,
        "pre_hook_timeout": repo_data.pre_hook_timeout,
        "post_hook_timeout": repo_data.post_hook_timeout,
        "continue_on_hook_failure": repo_data.continue_on_hook_failure,
        "pre_restore_script": repo_data.pre_restore_script,
        "post_restore_script": repo_data.post_restore_script,
        "pre_restore_hook_timeout": repo_data.pre_restore_hook_timeout,
        "post_restore_hook_timeout": repo_data.post_restore_hook_timeout,
        "continue_on_restore_hook_failure": repo_data.continue_on_restore_hook_failure,
        "skip_on_hook_failure": repo_data.skip_on_hook_failure,
        "mode": repo_data.mode,
        "bypass_lock": repo_data.bypass_lock,
        "custom_flags": repo_data.custom_flags,
        "upload_ratelimit_kib": repo_data.upload_ratelimit_kib,
        "execution_target": "local",
        "executor_type": "server",
        "agent_machine_id": None,
        "repository_type": "rclone",
        "borg_version": borg_major(repo_data),
    }


async def _create_rclone_repository_record(
    repo_data: RepositoryCreate,
    current_user: User,
    db: Session,
):
    _validate_rclone_payload(repo_data, db)
    _validate_repository_name_available(repo_data.name, db)

    valid_encryption_modes = {
        "repokey",
        "keyfile",
        "repokey-blake2",
        "keyfile-blake2",
        "none",
    }
    if repo_data.encryption not in valid_encryption_modes:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.invalidEncryptionMode",
                "params": {"mode": repo_data.encryption},
            },
        )
    if repo_data.encryption != "none" and not (repo_data.passphrase or "").strip():
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.encryptedPassphraseRequired",
                "params": {"mode": repo_data.encryption},
            },
        )

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_repository_source_payload(
        db=db,
        source_locations=repo_data.source_locations,
        source_connection_id=repo_data.source_connection_id,
        source_directories=repo_data.source_directories,
    )
    exclude_patterns_json = (
        json.dumps(repo_data.exclude_patterns) if repo_data.exclude_patterns else None
    )
    repository = Repository(
        path=f"__rclone_pending__/{uuid.uuid4()}",
        source_directories=json.dumps(source_directories)
        if source_directories
        else None,
        source_locations=json.dumps(source_locations) if source_locations else None,
        exclude_patterns=exclude_patterns_json,
        source_ssh_connection_id=source_connection_id,
        **_repository_common_values(repo_data),
    )
    db.add(repository)
    db.flush()
    storage = rclone_repository_service.build_storage(
        repository_id=repository.id,
        remote_id=repo_data.rclone_remote_id,
        remote_path=repo_data.rclone_remote_path,
        sync_policy=repo_data.rclone_sync_policy,
        extra_flags=repo_data.rclone_extra_flags,
        sync_cron_expression=repo_data.rclone_sync_cron_expression,
        sync_timezone=repo_data.rclone_sync_timezone,
    )
    repository.path = storage.cache_path
    db.add(storage)

    try:
        os.makedirs(storage.cache_path, exist_ok=True)
        init_result = await initialize_borg_repository(
            storage.cache_path,
            repo_data.encryption,
            repo_data.passphrase,
            None,
            None,
        )
        if not init_result["success"]:
            raise HTTPException(
                status_code=repository_failure_status(init_result),
                detail=_repository_init_failure_detail(init_result),
            )
        db.commit()
        db.refresh(repository)
        if repo_data.rclone_sync_policy == "after_success":
            await rclone_repository_service.sync_repository(db, repository)
    except HTTPException:
        _discard_rclone_repository_record(db, repository, storage)
        raise
    except Exception as exc:
        _discard_rclone_repository_record(db, repository, storage)
        logger.error(
            "Unexpected rclone repository create failure",
            name=repo_data.name,
            error=str(exc),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.repo.failedToCreateRepository",
                "message": str(exc) or exc.__class__.__name__,
            },
        ) from exc

    logger.info(
        "Rclone repository created",
        name=repository.name,
        path=repository.path,
        user=current_user.username,
    )
    return {
        "success": True,
        "message": "backend.success.repo.repositoryCreated",
        "repository": {
            "id": repository.id,
            "name": repository.name,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "storage_backend": "rclone",
            "rclone_storage": _serialize_rclone_storage(repository, db),
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
        },
    }


async def _create_direct_rclone_repository_record(
    repo_data: RepositoryCreate,
    current_user: User,
    db: Session,
):
    repo_path = _validate_direct_rclone_payload(repo_data, db)
    _validate_repository_name_available(repo_data.name, db)

    # Borg 2 only: the modes repo-create is built from (no `none` since
    # 2.0.0b25, and every mode has a key that wants a passphrase).
    if repo_data.encryption not in BORG2_ENCRYPTION_MODES:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.invalidEncryptionMode",
                "params": {"mode": repo_data.encryption},
            },
        )
    if not (repo_data.passphrase or "").strip():
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.repo.encryptedPassphraseRequired",
                "params": {"mode": repo_data.encryption},
            },
        )

    existing_path = db.query(Repository).filter(Repository.path == repo_path).first()
    if existing_path:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.repositoryPathExists"},
        )

    init_result = await initialize_borg_repository(
        repo_path,
        repo_data.encryption,
        repo_data.passphrase,
        None,
        None,
        borg_version=2,
    )
    if not init_result["success"]:
        raise HTTPException(
            status_code=repository_failure_status(init_result),
            detail=_repository_init_failure_detail(init_result),
        )

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_repository_source_payload(
        db=db,
        source_locations=repo_data.source_locations,
        source_connection_id=repo_data.source_connection_id,
        source_directories=repo_data.source_directories,
    )
    repository = Repository(
        path=repo_path,
        source_directories=json.dumps(source_directories)
        if source_directories
        else None,
        source_locations=json.dumps(source_locations) if source_locations else None,
        exclude_patterns=json.dumps(repo_data.exclude_patterns)
        if repo_data.exclude_patterns
        else None,
        source_ssh_connection_id=source_connection_id,
        **_repository_common_values(repo_data),
    )
    db.add(repository)
    db.commit()
    db.refresh(repository)

    try:
        mqtt_service.sync_state_with_db(db, reason="repository creation")
        logger.info(
            "Synced repositories with MQTT after direct rclone creation",
            repo_id=repository.id,
        )
    except Exception as e:
        logger.warning(
            "Failed to sync repositories with MQTT after direct rclone creation",
            repo_id=repository.id,
            error=str(e),
        )

    logger.info(
        "Direct Borg 2 rclone repository created",
        name=repository.name,
        path=repository.path,
        user=current_user.username,
    )
    return {
        "success": True,
        "message": "backend.success.repo.repositoryCreated",
        "repository": {
            "id": repository.id,
            "name": repository.name,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "execution_target": repository.execution_target,
            "executor_type": repository.executor_type,
            "agent_machine_id": repository.agent_machine_id,
            "repository_type": "rclone",
            "borg_version": 2,
            "storage_backend": DIRECT_RCLONE_STORAGE_BACKEND,
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
        },
    }


async def _import_rclone_repository_record(
    repo_data: RepositoryImport,
    current_user: User,
    db: Session,
):
    _validate_rclone_payload(repo_data, db)
    _validate_repository_name_available(repo_data.name, db)

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_repository_source_payload(
        db=db,
        source_locations=repo_data.source_locations,
        source_connection_id=repo_data.source_connection_id,
        source_directories=repo_data.source_directories,
    )
    repository = Repository(
        path=f"__rclone_pending__/{uuid.uuid4()}",
        source_directories=json.dumps(source_directories)
        if source_directories
        else None,
        source_locations=json.dumps(source_locations) if source_locations else None,
        exclude_patterns=json.dumps(repo_data.exclude_patterns)
        if repo_data.exclude_patterns
        else None,
        source_ssh_connection_id=source_connection_id,
        archive_count=0,
        **_repository_common_values(repo_data),
    )
    db.add(repository)
    db.flush()
    storage = rclone_repository_service.build_storage(
        repository_id=repository.id,
        remote_id=repo_data.rclone_remote_id,
        remote_path=repo_data.rclone_remote_path,
        sync_policy=repo_data.rclone_sync_policy,
        extra_flags=repo_data.rclone_extra_flags,
        sync_cron_expression=repo_data.rclone_sync_cron_expression,
        sync_timezone=repo_data.rclone_sync_timezone,
    )
    repository.path = storage.cache_path
    db.add(storage)
    db.flush()

    try:
        hydrate_status = await rclone_repository_service.hydrate_repository(
            db, repository
        )
        if hydrate_status.get("sync_status") != "current":
            storage.sync_status = "failed"
            storage.last_sync_error = (
                hydrate_status.get("last_sync_error") or "rclone hydrate failed"
            )
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.failedToImportRepository"},
            )

        verify_result = await verify_existing_repository(
            repository.path,
            repo_data.passphrase,
            None,
            None,
            repo_data.bypass_lock,
        )
        if not verify_result["success"]:
            storage.sync_status = "failed"
            storage.last_sync_error = (
                verify_result.get("error") or "Borg verification failed"
            )
            raw_error_msg = (
                _borg_result_error(verify_result, for_display=False) or "Unknown error"
            )
            error_msg = bounded_operation_diagnostic(raw_error_msg)
            # Mounted-cache rclone imports are Borg 1 only; invalid paths and
            # passphrase refusals stay user-correctable, like direct imports.
            user_refusal = any(
                marker in raw_error_msg.lower()
                for marker in ("passphrase", "encrypted", "not a valid repository")
            )
            raise HTTPException(
                status_code=400
                if user_refusal
                else repository_failure_status(verify_result),
                detail={
                    "key": "backend.errors.repo.failedToVerifyRepository",
                    "message": error_msg,
                    "params": {"error": error_msg},
                },
            )

        repo_info = verify_result.get("info", {})
        repository.encryption = repo_info.get("encryption", {}).get(
            "mode", repo_data.encryption
        )
        db.commit()
        db.refresh(repository)
    except HTTPException:
        _discard_rclone_repository_record(db, repository, storage)
        raise
    except Exception as exc:
        _discard_rclone_repository_record(db, repository, storage)
        logger.error(
            "Unexpected rclone repository import failure",
            name=repo_data.name,
            error=str(exc),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.repo.failedToImportRepository",
                "message": str(exc) or exc.__class__.__name__,
            },
        ) from exc

    logger.info(
        "Rclone repository imported",
        name=repository.name,
        path=repository.path,
        user=current_user.username,
    )
    return {
        "success": True,
        "message": "backend.success.repo.repositoryImported",
        "repository": {
            "id": repository.id,
            "name": repository.name,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "archive_count": repository.archive_count,
            "storage_backend": "rclone",
            "rclone_storage": _serialize_rclone_storage(repository, db),
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
        },
    }


async def _import_direct_rclone_repository_record(
    repo_data: RepositoryImport,
    current_user: User,
    db: Session,
):
    repo_path = _validate_direct_rclone_payload(repo_data, db)
    _validate_repository_name_available(repo_data.name, db)

    existing_path = db.query(Repository).filter(Repository.path == repo_path).first()
    if existing_path:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.repositoryPathExists"},
        )

    keyfile_path = None
    if repo_data.keyfile_content:
        keyfile_path = _write_borg_keyfile(repo_path, repo_data.keyfile_content)
        logger.info(
            "Wrote keyfile before direct rclone verification",
            keyfile_path=keyfile_path,
        )

    verify_result = await verify_existing_repository(
        path=repo_path,
        passphrase=repo_data.passphrase,
        ssh_key_id=None,
        remote_path=None,
        bypass_lock=repo_data.bypass_lock,
        borg_version=2,
    )
    if not verify_result["success"]:
        if keyfile_path and os.path.exists(keyfile_path):
            os.unlink(keyfile_path)
            logger.info(
                "Removed keyfile after failed direct rclone verification",
                keyfile_path=keyfile_path,
            )

        raw_error_msg = (
            _borg_result_error(verify_result, for_display=False) or "Unknown error"
        )
        error_msg = bounded_operation_diagnostic(raw_error_msg)
        if (
            "passphrase" in raw_error_msg.lower()
            or "encrypted" in raw_error_msg.lower()
        ):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.encryptedPassphraseIncorrect"},
            )
        # Borg 2 only: not a repository, or one another beta wrote
        if unreadable := borg2_unreadable_repository_detail(raw_error_msg):
            raise HTTPException(status_code=400, detail=unreadable)
        raise HTTPException(
            status_code=repository_failure_status(verify_result),
            detail={
                "key": "backend.errors.repo.failedToVerifyRepository",
                "message": error_msg,
                "params": {"error": error_msg},
            },
        )

    (
        source_locations,
        source_connection_id,
        source_directories,
    ) = _normalize_repository_source_payload(
        db=db,
        source_locations=repo_data.source_locations,
        source_connection_id=repo_data.source_connection_id,
        source_directories=repo_data.source_directories,
    )
    repo_info = verify_result.get("info", {})
    encryption_mode = repo_info.get("encryption", {}).get("mode", repo_data.encryption)
    repository = Repository(
        path=repo_path,
        source_directories=json.dumps(source_directories)
        if source_directories
        else None,
        source_locations=json.dumps(source_locations) if source_locations else None,
        exclude_patterns=json.dumps(repo_data.exclude_patterns)
        if repo_data.exclude_patterns
        else None,
        source_ssh_connection_id=source_connection_id,
        archive_count=0,
        **_repository_common_values(repo_data),
    )
    repository.encryption = encryption_mode
    db.add(repository)
    db.commit()
    db.refresh(repository)

    if keyfile_path:
        repository.has_keyfile = True
        db.commit()
        db.refresh(repository)

    try:
        mqtt_service.sync_state_with_db(db, reason="repository import")
        logger.info(
            "Synced repositories with MQTT after direct rclone import",
            repo_id=repository.id,
        )
    except Exception as e:
        logger.warning(
            "Failed to sync repositories with MQTT after direct rclone import",
            repo_id=repository.id,
            error=str(e),
        )

    logger.info(
        "Direct Borg 2 rclone repository imported",
        name=repository.name,
        path=repository.path,
        user=current_user.username,
    )
    return {
        "success": True,
        "message": "backend.success.repo.repositoryImported",
        "repository": {
            "id": repository.id,
            "name": repository.name,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "archive_count": repository.archive_count,
            "execution_target": repository.execution_target,
            "executor_type": repository.executor_type,
            "agent_machine_id": repository.agent_machine_id,
            "repository_type": "rclone",
            "borg_version": 2,
            "storage_backend": DIRECT_RCLONE_STORAGE_BACKEND,
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
        },
    }


@router.get("/restore-check-coverage")
def get_restore_check_coverage(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Restore-check coverage of every repository the user can view."""
    from app.api.operations import accessible_repository_ids
    from app.services.restore_check_coverage import restore_check_coverage

    accessible = accessible_repository_ids(db, current_user)
    query = db.query(Repository)
    if accessible is not None:
        query = query.filter(Repository.id.in_(accessible))
    return restore_check_coverage(db, query.all(), datetime.now(timezone.utc))


@router.get("/")
def get_repositories(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get all repositories"""
    try:
        # Admins and wildcard-assigned users see all repos.
        if current_user.role == "admin" or current_user.all_repositories_role:
            repositories = db.query(Repository).all()
        else:
            permitted_ids = {
                p.repository_id
                for p in db.query(UserRepositoryPermission)
                .filter_by(user_id=current_user.id)
                .all()
            }
            repositories = (
                db.query(Repository).filter(Repository.id.in_(permitted_ids)).all()
            )

        # Check for running maintenance jobs for each repository
        repo_list = []
        log_save_policy = get_log_save_policy(db)
        # Last prune and last index for the card's metadata row, computed
        # once for the whole page (spec 10.2) rather than polled per card.
        # Two decorative fields must not take the whole list down; when they
        # cannot be computed they are left out, and the card shows no
        # entry rather than "Never".
        runs: Optional[dict[int, LastRuns]]
        repository_ids = [repo.id for repo in repositories]
        try:
            runs = last_runs(db, repositories)
        except Exception as exc:
            logger.warning("Failed to compute last runs", error=str(exc), exc_info=True)
            # PostgreSQL aborts the transaction on a failed statement; the
            # rest of the list must still be able to query. The rollback
            # expires the loaded rows, so reload them in one query (by the
            # ids captured above, which touches no expired attribute).
            db.rollback()
            runs = None
            repositories = (
                db.query(Repository).filter(Repository.id.in_(repository_ids)).all()
            )

        # The stored size columns (plus whether a listing has run, one query
        # on the operations table) and the pending index kinds (another):
        # both decorative, each behind its own guard, so the second failing
        # leaves the sizes the first already read. A failure leaves the
        # cards without that field rather than taking the list down; the
        # rollback expires the loaded rows, so they are reloaded after every
        # rollback, not only the first.

        def reload_rows():
            nonlocal repositories
            db.rollback()
            repositories = (
                db.query(Repository).filter(Repository.id.in_(repository_ids)).all()
            )

        try:
            storage = storage_summaries(db, repositories, archives=False)
        except Exception as exc:
            logger.warning(
                "Failed to compute storage columns", error=str(exc), exc_info=True
            )
            storage = {}
            reload_rows()
        try:
            index_pending = index_pending_kinds(db, repository_ids)
        except Exception as exc:
            logger.warning(
                "Failed to compute pending index kinds", error=str(exc), exc_info=True
            )
            index_pending = {}
            reload_rows()

        try:
            sync_warnings = archive_sync_warnings(db, repositories)
        except Exception as exc:
            logger.warning("Failed to compute archive sync warnings", error=str(exc))
            sync_warnings = {}
            reload_rows()

        # What each card reads per repository, loaded once for the page:
        # a query per repository here made the list cost five statements
        # per repository on every poll (#1091).
        # Running check, compact, or prune.
        maintenance_running = {
            repository_id
            for (repository_id,) in db.query(Operation.repository_id)
            .filter(
                Operation.repository_id.in_(repository_ids),
                Operation.status == "running",
                Operation.kind.in_(("check", "compact", "prune")),
            )
            .distinct()
        }
        schedule_summaries = _repository_schedule_summaries(db, repository_ids)
        page = _load_list_page_rows(db, repositories, repository_ids)
        secret_names = script_secret_names_lookup(db)
        for repo in repositories:
            schedule_summary = schedule_summaries[repo.id]
            source_directories = _decode_json_list_field(repo.source_directories)

            repo_payload = {
                "id": repo.id,
                "name": repo.name,
                "system_role": repo.system_role,
                "path": repo.path,
                "encryption": repo.encryption,
                "compression": repo.compression,
                "source_directories": source_directories,
                "source_locations": mask_source_location_parameters(
                    decode_source_locations(
                        repo.source_locations,
                        source_type=(
                            "remote" if repo.source_ssh_connection_id else "local"
                        ),
                        source_ssh_connection_id=repo.source_ssh_connection_id,
                        source_directories=source_directories,
                    ),
                    secret_names,
                ),
                "exclude_patterns": _decode_json_list_field(repo.exclude_patterns),
                "repository_type": repo.repository_type,
                "connection_id": repo.connection_id,
                "execution_target": repo.execution_target or "local",
                "executor_type": repository_executor_type(repo),
                "agent_machine_id": repo.agent_machine_id,
                **_agent_machine_summary(repo, db, agents=page.agents),
                "host": repo.host,
                "port": repo.port,
                "username": repo.username,
                "ssh_key_id": repo.ssh_key_id,
                "remote_path": repo.remote_path,
                "last_backup": format_datetime(repo.last_backup),
                "last_check": format_datetime(repo.last_check),
                "last_compact": format_datetime(repo.last_compact),
                **(
                    {
                        "last_prune": format_datetime(runs[repo.id].last_prune),
                        "last_index": format_datetime(runs[repo.id].last_index),
                    }
                    if runs is not None
                    else {}
                ),
                "total_size": repo.total_size,
                "storage": storage_payload(storage.get(repo.id)),
                "index_pending_kinds": index_pending.get(repo.id, []),
                "archive_sync_warning": sync_warnings.get(repo.id),
                "archive_count": repo.archive_count,
                "created_at": format_datetime(repo.created_at),
                "updated_at": format_datetime(repo.updated_at),
                "pre_backup_script": repo.pre_backup_script,
                "post_backup_script": repo.post_backup_script,
                "pre_backup_script_parameters": mask_parameter_values(
                    repo.pre_backup_script_parameters,
                    inline_script_secret_names(repo.pre_backup_script),
                ),
                "post_backup_script_parameters": mask_parameter_values(
                    repo.post_backup_script_parameters,
                    inline_script_secret_names(repo.post_backup_script),
                ),
                "hook_timeout": repo.hook_timeout,
                "pre_hook_timeout": repo.pre_hook_timeout,
                "post_hook_timeout": repo.post_hook_timeout,
                "continue_on_hook_failure": repo.continue_on_hook_failure,
                "pre_restore_script": repo.pre_restore_script,
                "post_restore_script": repo.post_restore_script,
                "pre_restore_hook_timeout": repo.pre_restore_hook_timeout,
                "post_restore_hook_timeout": repo.post_restore_hook_timeout,
                "continue_on_restore_hook_failure": repo.continue_on_restore_hook_failure,
                "skip_on_hook_failure": repo.skip_on_hook_failure,
                "mode": repo.mode
                or "full",  # Default to "full" for backward compatibility
                "bypass_lock": repo.bypass_lock or False,
                # `is None` rather than falsy: an operator who cleared every
                # pattern stored [], and the defaults are only the fallback for
                # a row that predates the column.
                "history_index_excludes": (
                    list(DEFAULT_HISTORY_INDEX_EXCLUDES)
                    if repo.history_index_excludes is None
                    else repo.history_index_excludes
                ),
                "index_mode": index_mode_of(repo),
                "custom_flags": repo.custom_flags,
                "upload_ratelimit_kib": repo.upload_ratelimit_kib,
                "has_running_maintenance": repo.id in maintenance_running,
                "has_schedule": schedule_summary["has_schedule"],
                "schedule_enabled": schedule_summary["schedule_enabled"],
                "schedule_name": schedule_summary["schedule_name"],
                "schedule_timezone": schedule_summary["schedule_timezone"],
                "next_run": schedule_summary["next_run"],
                "has_keyfile": _offers_keyfile_download(db, repo, agents=page.agents),
                "passphrase_unsaved": bool(repo.passphrase_unsaved),
                "source_ssh_connection_id": repo.source_ssh_connection_id,
                "borg_version": borg_major(repo),
            }
            rclone_storage = _serialize_rclone_storage(
                repo,
                db,
                log_save_policy=log_save_policy,
                page=page,
            )
            if rclone_storage:
                repo_payload["storage_backend"] = _primary_storage_backend(repo)
                repo_payload["rclone_storage"] = rclone_storage
                if repo.repository_type == "rclone":
                    repo_payload["repository_type"] = "rclone"
            elif _is_direct_rclone_repository(repo):
                repo_payload["storage_backend"] = DIRECT_RCLONE_STORAGE_BACKEND
                repo_payload["repository_type"] = "rclone"
            repo_list.append(repo_payload)

        return {"success": True, "repositories": repo_list}
    except Exception as e:
        logger.error("Failed to get repositories", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToRetrieveRepositories"},
        )


@router.post("/")
async def create_repository(
    repo_data: RepositoryCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new repository"""
    try:
        executor_type = _normalize_repository_executor(repo_data)
        _validate_upload_ratelimit_kib(repo_data.upload_ratelimit_kib)
        if _payload_uses_rclone(repo_data):
            _require_rclone_feature(db)
        if _is_direct_rclone_payload(repo_data):
            return await _create_direct_rclone_repository_record(
                repo_data, current_user, db
            )
        _reject_unsupported_rclone_borg2(repo_data)
        if _is_rclone_payload(repo_data):
            return await _create_rclone_repository_record(repo_data, current_user, db)
        _reject_borg2_only_url_for_borg1(
            repo_data.path,
            borg2=_uses_borg2_payload(repo_data),
            connection_id=repo_data.connection_id,
            agent=executor_type == "agent",
        )
        _reject_borg1_ssh_address_for_borg2(
            repo_data.path,
            borg2=_uses_borg2_payload(repo_data),
            connection_id=repo_data.connection_id,
        )
        if _uses_borg2_payload(repo_data):
            _require_borg2_feature(db)
            if executor_type == "agent":
                return await _create_agent_repository_record(
                    repo_data, current_user, db, imported=False
                )
            from app.api.v2.repositories import (
                RepositoryV2Create,
                create_repository as create_repository_v2,
            )

            v2_payload = RepositoryV2Create(**repo_data.model_dump(exclude_none=True))
            return await create_repository_v2(v2_payload, current_user, db)

        if executor_type == "agent":
            return await _create_agent_repository_record(
                repo_data, current_user, db, imported=False
            )

        valid_encryption_modes = {
            "repokey",
            "keyfile",
            "repokey-blake2",
            "keyfile-blake2",
            "none",
        }
        if repo_data.encryption not in valid_encryption_modes:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.repo.invalidEncryptionMode",
                    "params": {"mode": repo_data.encryption},
                },
            )

        # Validate passphrase for encrypted repositories
        if repo_data.encryption in [
            "repokey",
            "keyfile",
            "repokey-blake2",
            "keyfile-blake2",
        ]:
            if not repo_data.passphrase or repo_data.passphrase.strip() == "":
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.repo.encryptedPassphraseRequired",
                        "params": {"mode": repo_data.encryption},
                    },
                )

        # Validate connection_id and path
        repo_path = repo_data.path.strip()

        # Initialize SSH connection details
        ssh_host = None
        ssh_username = None
        ssh_port = None
        ssh_key_id_for_init = None

        if not repo_data.connection_id:
            # Local repository
            # Ensure path is absolute
            # But first check if path looks like an SSH URL
            if repo_path.startswith("ssh://"):
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.repo.sshUrlWithoutConnectionId"},
                )

            if not os.path.isabs(repo_path):
                # If relative path, make it relative to data directory
                repo_path = os.path.join(settings.data_dir, repo_path)

            # Validate that the path is a valid absolute path
            repo_path = os.path.abspath(repo_path)
        else:
            # Remote repository - get connection details
            connection_details = get_connection_details(repo_data.connection_id, db)
            ssh_host = connection_details["host"]
            ssh_username = connection_details["username"]
            ssh_port = connection_details["port"]
            ssh_key_id_for_init = connection_details["ssh_key_id"]

            # Note: We don't check if borg is installed on the remote machine.
            # Some SSH hosts (like Hetzner Storagebox) use restricted shells that block
            # diagnostic commands like "which borg", but Borg commands still work.
            # If Borg is truly not installed, the borg init command will fail with a clear error.
            logger.info(
                "Skipping remote borg check for SSH repository",
                host=ssh_host,
                username=ssh_username,
            )

            # Build SSH repository path
            # If path already starts with ssh://, extract just the remote path
            if repo_path.startswith("ssh://"):
                # Parse the SSH URL to extract the path component
                import re

                match = re.match(r"ssh://[^/]+(/.*)", repo_path)
                if match:
                    repo_path = match.group(1)
                else:
                    # Fallback: strip ssh:// and extract path after host
                    repo_path = (
                        repo_path.split("/", 3)[-1] if "/" in repo_path else repo_path
                    )

            # Apply SSH path prefix if configured (e.g., /volume1 for Synology)
            # The prefix is prepended ONLY for SSH commands, not for SFTP browsing
            ssh_path_prefix = connection_details.get("ssh_path_prefix")
            if ssh_path_prefix:
                repo_path_for_ssh = apply_ssh_command_prefix(repo_path, ssh_path_prefix)
                logger.info(
                    "Applying SSH path prefix",
                    original_path=repo_path,
                    prefix=ssh_path_prefix,
                    final_path=repo_path_for_ssh,
                )
                repo_path = repo_path_for_ssh

            repo_path = (
                f"ssh://{ssh_username}@{ssh_host}:{ssh_port}/{repo_path.lstrip('/')}"
            )

        # Check if repository name already exists
        existing_repo = (
            db.query(Repository).filter(Repository.name == repo_data.name).first()
        )
        if existing_repo:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.repositoryNameExists"},
            )

        # Check if repository path already exists
        existing_path = (
            db.query(Repository).filter(Repository.path == repo_path).first()
        )
        if existing_path:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.repositoryPathExists"},
            )

        cloud_mirror_remote = _validate_cloud_mirror_payload(repo_data, db)
        await _preflight_cloud_mirror_path(repo_data, cloud_mirror_remote)

        # Create repository directory if local (but not if using /local mount)
        if not repo_data.connection_id:
            # Skip directory creation if path is within /local mount (host filesystem)
            # User must ensure parent directory exists with proper permissions
            if not repo_path.startswith("/local/"):
                # Paths without /local/ prefix are inside the container
                # Try to create the directory, but provide helpful error if permission denied
                try:
                    os.makedirs(repo_path, exist_ok=True)
                except PermissionError as e:
                    logger.error(
                        "Permission denied creating repository directory",
                        path=repo_path,
                        error=str(e),
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.repo.permissionDeniedCreateDirectory",
                            "params": {"path": repo_path},
                        },
                    )
                except OSError as e:
                    # Read-only filesystem, a file in the path, ...: the path is wrong
                    logger.error(
                        "Failed to create repository directory",
                        path=repo_path,
                        error=str(e),
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.repo.failedToCreateDirectory",
                            "params": {
                                "path": repo_path,
                                "reason": e.strerror or str(e),
                            },
                        },
                    )
            else:
                # For /local/ paths, we need to ensure the parent directory exists
                # Let's try to create the full path up to the repository directory
                parent_dir = os.path.dirname(repo_path)
                logger.info(
                    "Checking /local mount path",
                    repo_path=repo_path,
                    parent_dir=parent_dir,
                    parent_exists=os.path.exists(parent_dir),
                )

                # Try to create parent directories if they don't exist
                try:
                    os.makedirs(parent_dir, exist_ok=True)
                    logger.info("Created parent directories", parent_dir=parent_dir)
                except PermissionError as e:
                    logger.error(
                        "Permission denied creating parent directories",
                        parent_dir=parent_dir,
                        error=str(e),
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.repo.permissionDeniedCreateParentDirectory",
                            "params": {"path": parent_dir},
                        },
                    )
                except Exception as e:
                    logger.error(
                        "Failed to create parent directories",
                        parent_dir=parent_dir,
                        error=str(e),
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.repo.failedToCreateParentDirectory"
                        },
                    )

                # Only a new directory needs a writable parent. An existing one
                # (prepared at startup under root-owned /var/backups, say) must
                # be writable itself.
                if os.path.isdir(repo_path):
                    if not os.access(repo_path, os.W_OK):
                        logger.error(
                            "Repository directory is not writable",
                            repo_path=repo_path,
                        )
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "key": "backend.errors.repo.directoryNotWritable",
                                "params": {"path": repo_path},
                            },
                        )
                elif not os.access(parent_dir, os.W_OK):
                    logger.error(
                        "Parent directory is not writable", parent_dir=parent_dir
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.repo.parentDirectoryNotWritable",
                            "params": {"path": parent_dir},
                        },
                    )

        # Initialize Borg repository
        init_result = await initialize_borg_repository(
            repo_path,
            repo_data.encryption,
            repo_data.passphrase,
            ssh_key_id_for_init,
            repo_data.remote_path,
        )

        if not init_result["success"]:
            raise HTTPException(
                status_code=repository_failure_status(init_result),
                detail=_repository_init_failure_detail(init_result),
            )

        if init_result.get("already_existed"):
            # Init did not touch the existing repository, so nothing proves
            # this passphrase opens it. Check before the row stores it.
            verify_result = await verify_existing_repository(
                repo_path,
                repo_data.passphrase,
                ssh_key_id_for_init,
                repo_data.remote_path,
            )
            if not verify_result.get("success"):
                raw_error = _borg_result_error(verify_result, for_display=False) or ""
                error_msg = bounded_operation_diagnostic(raw_error or "Unknown error")
                raise HTTPException(
                    status_code=400,
                    detail=(
                        {"key": "backend.errors.repo.encryptedPassphraseIncorrect"}
                        if "passphrase" in raw_error.lower()
                        else {
                            "key": "backend.errors.repo.failedToVerifyRepository",
                            "message": error_msg,
                            "params": {"error": error_msg},
                        }
                    ),
                )
            # An unencrypted repository opens with any passphrase, so a
            # passing verify does not prove the requested mode.
            existing_mode = (
                (verify_result.get("info") or {}).get("encryption") or {}
            ).get("mode")
            if existing_mode and existing_mode != repo_data.encryption:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.repo.existingEncryptionMismatch",
                        "params": {
                            "path": repo_path,
                            "existing": existing_mode,
                            "requested": repo_data.encryption,
                        },
                    },
                )

        (
            source_locations,
            source_connection_id,
            source_directories,
        ) = _normalize_repository_source_payload(
            db=db,
            source_locations=repo_data.source_locations,
            source_connection_id=repo_data.source_connection_id,
            source_directories=repo_data.source_directories,
        )
        source_directories_json = (
            json.dumps(source_directories) if source_directories else None
        )
        source_locations_json = (
            json.dumps(source_locations) if source_locations else None
        )

        # Serialize exclude patterns as JSON
        exclude_patterns_json = None
        if repo_data.exclude_patterns:
            exclude_patterns_json = json.dumps(repo_data.exclude_patterns)

        # Create repository record
        repository = Repository(
            system_role=creating_system_role.get(),
            name=repo_data.name,
            path=repo_path,
            encryption=repo_data.encryption,
            compression=repo_data.compression,
            passphrase=repo_data.passphrase,  # Store passphrase for backups
            source_directories=source_directories_json,
            exclude_patterns=exclude_patterns_json,
            connection_id=repo_data.connection_id,
            repository_type="ssh" if repo_data.connection_id else "local",
            remote_path=repo_data.remote_path,
            pre_backup_script=repo_data.pre_backup_script,
            post_backup_script=repo_data.post_backup_script,
            hook_timeout=repo_data.hook_timeout,
            pre_hook_timeout=repo_data.pre_hook_timeout,
            post_hook_timeout=repo_data.post_hook_timeout,
            continue_on_hook_failure=repo_data.continue_on_hook_failure,
            pre_restore_script=repo_data.pre_restore_script,
            post_restore_script=repo_data.post_restore_script,
            pre_restore_hook_timeout=repo_data.pre_restore_hook_timeout,
            post_restore_hook_timeout=repo_data.post_restore_hook_timeout,
            continue_on_restore_hook_failure=repo_data.continue_on_restore_hook_failure,
            skip_on_hook_failure=repo_data.skip_on_hook_failure,
            mode=repo_data.mode,
            bypass_lock=repo_data.bypass_lock,
            custom_flags=repo_data.custom_flags,
            upload_ratelimit_kib=repo_data.upload_ratelimit_kib,
            source_ssh_connection_id=source_connection_id,
            source_locations=source_locations_json,
            execution_target=legacy_execution_target(
                executor_type="server",
                repository_location="ssh" if repo_data.connection_id else "local",
            ),
            executor_type="server",
            agent_machine_id=None,
        )

        db.add(repository)
        db.commit()
        db.refresh(repository)

        if repo_data.encryption in ["keyfile", "keyfile-blake2"]:
            repository.has_keyfile = True
            db.commit()

        if cloud_mirror_remote:
            storage = rclone_repository_service.build_mirror_storage(
                repository_id=repository.id,
                source_path=repository.path,
                source_backend=_mirror_source_backend_for_repository(repository),
                remote_id=cloud_mirror_remote.id,
                remote_path=repo_data.rclone_remote_path or "",
                sync_policy=repo_data.rclone_sync_policy,
                extra_flags=repo_data.rclone_extra_flags,
                sync_cron_expression=repo_data.rclone_sync_cron_expression,
                sync_timezone=repo_data.rclone_sync_timezone,
                sftp_ssh_key_id=repo_data.rclone_sftp_ssh_key_id,
            )
            db.add(storage)
            db.commit()
            if repo_data.rclone_sync_policy == "after_success":
                await rclone_repository_service.sync_repository(db, repository)

        # Determine response message
        already_existed = init_result.get("already_existed", False)
        if already_existed:
            message = "backend.success.repo.repositoryAlreadyExists"
            logger.info(
                "Existing repository added",
                name=repo_data.name,
                path=repo_path,
                user=current_user.username,
            )
        else:
            message = "backend.success.repo.repositoryCreated"
            logger.info(
                "Repository created",
                name=repo_data.name,
                path=repo_path,
                user=current_user.username,
            )

        # Sync repositories with MQTT to publish new repository
        try:
            mqtt_service.sync_state_with_db(db, reason="repository creation")
            logger.info(
                "Synced repositories with MQTT after creation", repo_id=repository.id
            )
        except Exception as e:
            logger.warning(
                "Failed to sync repositories with MQTT after creation",
                repo_id=repository.id,
                error=str(e),
            )

        repository_payload = {
            "id": repository.id,
            "name": repository.name,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "execution_target": repository.execution_target,
            "executor_type": repository.executor_type,
            "agent_machine_id": repository.agent_machine_id,
            **_agent_machine_summary(repository, db),
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
        }
        rclone_storage = _serialize_rclone_storage(repository, db)
        if rclone_storage:
            repository_payload["storage_backend"] = _primary_storage_backend(repository)
            repository_payload["rclone_storage"] = rclone_storage
            if repository.repository_type == "rclone":
                repository_payload["repository_type"] = "rclone"
        elif _is_direct_rclone_repository(repository):
            repository_payload["storage_backend"] = DIRECT_RCLONE_STORAGE_BACKEND
            repository_payload["repository_type"] = "rclone"

        return {
            "success": True,
            "message": message,
            "already_existed": already_existed,
            "repository": repository_payload,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to create repository", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToCreateRepository"},
        )


@router.post("/import")
async def import_repository(
    repo_data: RepositoryImport,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Import an existing Borg repository"""
    try:
        executor_type = _normalize_repository_executor(repo_data)
        _validate_upload_ratelimit_kib(repo_data.upload_ratelimit_kib)
        if _payload_uses_rclone(repo_data):
            _require_rclone_feature(db)
        if _is_direct_rclone_payload(repo_data):
            return await _import_direct_rclone_repository_record(
                repo_data, current_user, db
            )
        _reject_unsupported_rclone_borg2(repo_data)
        if _is_rclone_payload(repo_data):
            return await _import_rclone_repository_record(repo_data, current_user, db)
        _reject_borg2_only_url_for_borg1(
            repo_data.path,
            borg2=_uses_borg2_payload(repo_data),
            connection_id=repo_data.connection_id,
            agent=executor_type == "agent",
        )
        _reject_borg1_ssh_address_for_borg2(
            repo_data.path,
            borg2=_uses_borg2_payload(repo_data),
            connection_id=repo_data.connection_id,
        )
        if _uses_borg2_payload(repo_data):
            _require_borg2_feature(db)
            if executor_type == "agent":
                return await _create_agent_repository_record(
                    repo_data, current_user, db, imported=True
                )
            from app.api.v2.repositories import (
                RepositoryV2Import,
                import_repository as import_repository_v2,
            )

            v2_payload = RepositoryV2Import(**repo_data.model_dump(exclude_none=True))
            return await import_repository_v2(v2_payload, current_user, db)

        if executor_type == "agent":
            return await _create_agent_repository_record(
                repo_data, current_user, db, imported=True
            )

        # Validate connection_id and path
        repo_path = repo_data.path.strip()

        # Initialize SSH connection details
        ssh_host = None
        ssh_username = None
        ssh_port = None
        ssh_key_id_for_verify = None

        if not repo_data.connection_id:
            # Local repository
            # Ensure path is absolute
            # But first check if path looks like an SSH URL
            if repo_path.startswith("ssh://"):
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.repo.sshUrlWithoutConnectionId"},
                )

            if not os.path.isabs(repo_path):
                # If relative path, make it relative to data directory
                repo_path = os.path.join(settings.data_dir, repo_path)

            # Validate that the path is a valid absolute path
            repo_path = os.path.abspath(repo_path)

            # Check if repository directory exists
            if not os.path.exists(repo_path):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.repo.repositoryDirNotExist",
                        "params": {"path": repo_path},
                    },
                )

            # Check if it's a valid Borg repository by looking for Borg's config file.
            # A normal data directory can also contain a "config" subdirectory, which
            # Borg will later reject with IsADirectoryError during backup.
            config_path = os.path.join(repo_path, "config")
            if not os.path.isfile(config_path):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.repo.notValidBorgRepository",
                        "params": {"path": repo_path},
                    },
                )

        else:
            # Remote repository - get connection details
            connection_details = get_connection_details(repo_data.connection_id, db)
            ssh_host = connection_details["host"]
            ssh_username = connection_details["username"]
            ssh_port = connection_details["port"]
            ssh_key_id_for_verify = connection_details["ssh_key_id"]

            # Note: We don't check if borg is installed on the remote machine.
            # Some SSH hosts (like Hetzner Storagebox) use restricted shells that block
            # diagnostic commands like "which borg", but Borg commands still work.
            # If Borg is truly not installed, the borg info command will fail with a clear error.
            logger.info(
                "Skipping remote borg check for SSH repository",
                host=ssh_host,
                username=ssh_username,
            )

            # Build SSH repository path
            if repo_path.startswith("ssh://"):
                # Parse the SSH URL to extract the path component
                import re

                match = re.match(r"ssh://[^/]+(/.*)", repo_path)
                if match:
                    repo_path = match.group(1)
                else:
                    repo_path = (
                        repo_path.split("/", 3)[-1] if "/" in repo_path else repo_path
                    )

            # Apply SSH path prefix if configured (e.g., /volume1 for Synology)
            ssh_path_prefix = connection_details.get("ssh_path_prefix")
            if ssh_path_prefix:
                repo_path_for_ssh = apply_ssh_command_prefix(repo_path, ssh_path_prefix)
                logger.info(
                    "Applying SSH path prefix",
                    original_path=repo_path,
                    prefix=ssh_path_prefix,
                    final_path=repo_path_for_ssh,
                )
                repo_path = repo_path_for_ssh

            repo_path = (
                f"ssh://{ssh_username}@{ssh_host}:{ssh_port}/{repo_path.lstrip('/')}"
            )

        # Check if repository name already exists
        existing_repo = (
            db.query(Repository).filter(Repository.name == repo_data.name).first()
        )
        if existing_repo:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.repositoryNameExists"},
            )

        # Check if repository path already exists in database
        existing_path = (
            db.query(Repository).filter(Repository.path == repo_path).first()
        )
        if existing_path:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.repositoryPathExists"},
            )

        cloud_mirror_remote = _validate_cloud_mirror_payload(repo_data, db)
        await _preflight_cloud_mirror_path(repo_data, cloud_mirror_remote)

        # Write keyfile to disk before verification so borg can find it
        keyfile_path = None
        if repo_data.keyfile_content:
            keyfile_dir = os.path.expanduser("~/.config/borg/keys")
            os.makedirs(keyfile_dir, exist_ok=True)
            keyfile_name = _borg_keyfile_name(repo_path)
            keyfile_path = os.path.join(keyfile_dir, keyfile_name)
            with open(keyfile_path, "w") as f:
                f.write(repo_data.keyfile_content)
            os.chmod(keyfile_path, 0o600)
            logger.info("Wrote keyfile before verification", keyfile_path=keyfile_path)

        # Verify repository is accessible by running borg info
        logger.info("Verifying repository accessibility", path=repo_path)
        verify_result = await verify_existing_repository(
            repo_path,
            repo_data.passphrase,
            ssh_key_id_for_verify,
            repo_data.remote_path,
            repo_data.bypass_lock,
        )

        if not verify_result["success"]:
            # Clean up keyfile we wrote — verification failed so don't leave it on disk
            if keyfile_path and os.path.exists(keyfile_path):
                os.unlink(keyfile_path)
                logger.info(
                    "Removed keyfile after failed verification",
                    keyfile_path=keyfile_path,
                )

            raw_error_msg = (
                _borg_result_error(verify_result, for_display=False) or "Unknown error"
            )
            error_msg = bounded_operation_diagnostic(raw_error_msg)

            # Classify from the full reason, before redaction or display truncation.
            if (
                "passphrase" in raw_error_msg.lower()
                or "encrypted" in raw_error_msg.lower()
            ):
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.repo.encryptedPassphraseIncorrect"},
                )
            elif "not a valid repository" in raw_error_msg.lower():
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.repo.notValidBorgRepository",
                        "params": {"path": repo_path},
                    },
                )
            else:
                raise HTTPException(
                    status_code=repository_failure_status(verify_result),
                    detail={
                        "key": "backend.errors.repo.failedToVerifyRepository",
                        "message": error_msg,
                        "params": {"error": error_msg},
                    },
                )

        # Extract repository info from verification
        repo_info = verify_result.get("info", {})
        encryption_mode = repo_info.get("encryption", {}).get("mode", "unknown")

        (
            source_locations,
            source_connection_id,
            source_directories,
        ) = _normalize_repository_source_payload(
            db=db,
            source_locations=repo_data.source_locations,
            source_connection_id=repo_data.source_connection_id,
            source_directories=repo_data.source_directories,
        )
        source_directories_json = (
            json.dumps(source_directories) if source_directories else None
        )
        source_locations_json = (
            json.dumps(source_locations) if source_locations else None
        )

        # Serialize exclude patterns as JSON
        exclude_patterns_json = None
        if repo_data.exclude_patterns:
            exclude_patterns_json = json.dumps(repo_data.exclude_patterns)

        # Create repository record
        # Note: archive_count will be updated after creation via borg list
        repository = Repository(
            name=repo_data.name,
            path=repo_path,
            encryption=encryption_mode,
            compression=repo_data.compression,
            passphrase=repo_data.passphrase,
            source_directories=source_directories_json,
            exclude_patterns=exclude_patterns_json,
            connection_id=repo_data.connection_id,
            repository_type="ssh" if repo_data.connection_id else "local",
            remote_path=repo_data.remote_path,
            archive_count=0,  # Will be updated below
            pre_backup_script=repo_data.pre_backup_script,
            post_backup_script=repo_data.post_backup_script,
            hook_timeout=repo_data.hook_timeout,
            pre_hook_timeout=repo_data.pre_hook_timeout,
            post_hook_timeout=repo_data.post_hook_timeout,
            continue_on_hook_failure=repo_data.continue_on_hook_failure,
            pre_restore_script=repo_data.pre_restore_script,
            post_restore_script=repo_data.post_restore_script,
            pre_restore_hook_timeout=repo_data.pre_restore_hook_timeout,
            post_restore_hook_timeout=repo_data.post_restore_hook_timeout,
            continue_on_restore_hook_failure=repo_data.continue_on_restore_hook_failure,
            skip_on_hook_failure=repo_data.skip_on_hook_failure,
            mode=repo_data.mode,
            bypass_lock=repo_data.bypass_lock,
            custom_flags=repo_data.custom_flags,
            upload_ratelimit_kib=repo_data.upload_ratelimit_kib,
            source_ssh_connection_id=source_connection_id,
            source_locations=source_locations_json,
            execution_target=legacy_execution_target(
                executor_type="server",
                repository_location="ssh" if repo_data.connection_id else "local",
            ),
            executor_type="server",
            agent_machine_id=None,
        )

        db.add(repository)
        db.commit()
        db.refresh(repository)

        if keyfile_path:
            repository.has_keyfile = True
            db.commit()

        # Record the verified connect step and hand stats and archive listing
        # to the operations runner (spec section 7.4). The request no longer
        # waits on Borg for derived data.
        try:
            from app.services.operations.enqueue import record_import_connect

            record_import_connect(db, repository, user_id=current_user.id)
        except Exception as e:
            # A failed flush/chain build leaves the session unusable and may
            # leave a half-flushed import_connect row that a later commit on
            # this same session would persist without its follow-ups. Roll the
            # session back before continuing best-effort.
            db.rollback()
            logger.warning(
                "Failed to enqueue post-import operations",
                repository=repository.name,
                error=str(e),
            )

        if cloud_mirror_remote:
            storage = rclone_repository_service.build_mirror_storage(
                repository_id=repository.id,
                source_path=repository.path,
                source_backend=_mirror_source_backend_for_repository(repository),
                remote_id=cloud_mirror_remote.id,
                remote_path=repo_data.rclone_remote_path or "",
                sync_policy=repo_data.rclone_sync_policy,
                extra_flags=repo_data.rclone_extra_flags,
                sync_cron_expression=repo_data.rclone_sync_cron_expression,
                sync_timezone=repo_data.rclone_sync_timezone,
                sftp_ssh_key_id=repo_data.rclone_sftp_ssh_key_id,
            )
            db.add(storage)
            db.commit()
            if repo_data.rclone_sync_policy == "after_success":
                await rclone_repository_service.sync_repository(db, repository)

        logger.info(
            "Repository imported successfully",
            name=repo_data.name,
            path=repo_path,
            user=current_user.username,
        )

        # Sync repositories with MQTT to publish new repository
        try:
            mqtt_service.sync_state_with_db(db, reason="repository import")
            logger.info(
                "Synced repositories with MQTT after import", repo_id=repository.id
            )
        except Exception as e:
            logger.warning(
                "Failed to sync repositories with MQTT after import",
                repo_id=repository.id,
                error=str(e),
            )

        repository_payload = {
            "id": repository.id,
            "name": repository.name,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "archive_count": repository.archive_count,
            "execution_target": repository.execution_target,
            "executor_type": repository.executor_type,
            "agent_machine_id": repository.agent_machine_id,
            **_agent_machine_summary(repository, db),
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
        }
        rclone_storage = _serialize_rclone_storage(repository, db)
        if rclone_storage:
            repository_payload["storage_backend"] = _primary_storage_backend(repository)
            repository_payload["rclone_storage"] = rclone_storage
            if repository.repository_type == "rclone":
                repository_payload["repository_type"] = "rclone"
        elif _is_direct_rclone_repository(repository):
            repository_payload["storage_backend"] = DIRECT_RCLONE_STORAGE_BACKEND
            repository_payload["repository_type"] = "rclone"

        return {
            "success": True,
            "message": "backend.success.repo.repositoryImported",
            "repository": repository_payload,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to import repository", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToImportRepository"},
        )


@router.get("/{repo_id}/rclone/status")
def get_repository_rclone_status(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_rclone_feature(db)
    repository = _load_repository_with_access(repo_id, current_user, db, "viewer")
    try:
        return _serialize_rclone_storage(repository, db) or {}
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.rclone.invalidStorage", "message": str(exc)},
        ) from exc


@router.post("/{repo_id}/rclone/sync")
async def sync_repository_rclone(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_rclone_feature(db)
    repository = _load_repository_with_access(repo_id, current_user, db, "operator")

    async def _operation():
        try:
            return await rclone_repository_service.sync_repository(db, repository)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.rclone.invalidStorage",
                    "message": str(exc),
                },
            ) from exc

    return await run_serialized_repository_command(repo_id, _operation, scope="rclone")


@router.post("/{repo_id}/rclone/hydrate")
async def hydrate_repository_rclone(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_rclone_feature(db)
    repository = _load_repository_with_access(repo_id, current_user, db, "operator")

    async def _operation():
        try:
            return await rclone_repository_service.hydrate_repository(db, repository)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.rclone.invalidStorage",
                    "message": str(exc),
                },
            ) from exc

    return await run_serialized_repository_command(repo_id, _operation, scope="rclone")


@router.post("/{repo_id}/keyfile")
async def upload_keyfile(
    repo_id: int, keyfile: UploadFile = File(...), db: Session = Depends(get_db)
):
    """
    Upload a keyfile for a repository that uses keyfile or keyfile-blake2 encryption.

    This endpoint allows uploading keyfiles for existing repositories that were created
    elsewhere and use keyfile-based encryption modes.
    """
    try:
        # Get repository
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )

        # Verify repository uses keyfile encryption
        if repository.encryption not in ["keyfile", "keyfile-blake2"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.repo.encryptionKeyfileNotRequired",
                    "params": {"mode": repository.encryption},
                },
            )

        # Validate keyfile content
        content = await keyfile.read()
        if not content:
            raise HTTPException(
                status_code=400, detail={"key": "backend.errors.repo.keyfileEmpty"}
            )

        keyfile_name = _borg_keyfile_name(repository.path)

        # Store keyfile in ~/.config/borg/keys/ — the standard Borg keyfile location.
        # In Docker, entrypoint.sh symlinks ~/.config/borg/keys -> /data/borg_keys so files
        # go to the persistent volume automatically.  Running natively this resolves to the
        # real ~/.config/borg/keys/ directory that borg already scans.
        keyfile_dir = os.path.expanduser("~/.config/borg/keys")
        os.makedirs(keyfile_dir, exist_ok=True)

        keyfile_path = os.path.join(keyfile_dir, keyfile_name)

        # Write keyfile
        with open(keyfile_path, "wb") as f:
            f.write(content)

        # Set proper permissions (600 - owner read/write only)
        os.chmod(keyfile_path, 0o600)

        # Update repository to indicate it has a keyfile
        repository.has_keyfile = True
        db.commit()

        logger.info(
            "Keyfile uploaded successfully",
            repo_id=repo_id,
            repo_name=repository.name,
            keyfile_path=keyfile_path,
        )

        return {
            "success": True,
            "message": "backend.success.repo.keyfileUploaded",
            "keyfile_name": keyfile_name,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to upload keyfile", repo_id=repo_id, error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToUploadKeyfile"}
        )


def _has_exportable_keyfile(repository: Repository) -> bool:
    """Whether the repository's key is a keyfile that can be exported.

    `has_keyfile` marks a keyfile the server keeps: it is set when the server
    creates or imports a keyfile repository, or a key is uploaded. An agent
    repository's keyfile lives on its agent's machine, so its encryption
    mode says it; the agent exports the key there. A Borg 2 repository's
    encryption mode says it as well: Borg 2 repositories the server created
    before it set `has_keyfile` for them still have it false."""
    if repository.has_keyfile:
        return True
    if not (repository.encryption or "").startswith("keyfile"):
        return False
    return is_agent_executor(repository) or is_borg2(repository)


def _offers_keyfile_download(
    db: Session,
    repository: Repository,
    *,
    agents: Optional[Dict[int, AgentMachine]] = None,
) -> bool:
    """`has_keyfile` as the repository payload reports it: whether the key
    can be downloaded (the info dialog shows its button by it). An agent
    repository's key is exported by its agent, so an agent from before
    `repository.key_export` offers none; the download route refuses it.
    `agents` as in `_agent_machine_summary`."""
    if not _has_exportable_keyfile(repository):
        return False
    if not is_agent_executor(repository):
        return True
    return agent_supports_job(db, repository, AGENT_KEY_EXPORT_JOB_KIND, agents=agents)


@router.get("/{repo_id}/keyfile")
async def download_keyfile(repo_id: int, db: Session = Depends(get_db)):
    """Export and download the keyfile for a repository that uses keyfile encryption.

    Uses 'borg key export' so it works regardless of what the keyfile is named on disk
    (Borg-created repos use a hash-based filename; imported repos use our path-based convention).
    """
    repository = db.query(Repository).filter(Repository.id == repo_id).first()
    if not repository:
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.repo.repositoryNotFound"}
        )

    if not _has_exportable_keyfile(repository):
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.repo.repoHasNoKeyfile"}
        )
    if is_agent_executor(repository):
        # `borg key export` runs on the agent, never on the server; an agent
        # from before the job is refused. The upload above stays either way:
        # it keeps a copy of the key.
        if not agent_supports_job(db, repository, AGENT_KEY_EXPORT_JOB_KIND):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.repo.agentKeyfileExportUnsupported"},
            )
        from app.services.agent_key_export import export_agent_repository_key

        content = await export_agent_repository_key(db, repository)
        return Response(
            content=content,
            media_type="text/plain",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{_borg_keyfile_name(repository.path)}"'
                )
            },
        )

    try:
        import tempfile

        with tempfile.NamedTemporaryFile(delete=False, suffix=".key") as tmp:
            tmp_path = tmp.name

        try:
            result = await BorgRouter(repository).export_keyfile(tmp_path)
            if not result["success"]:
                raise HTTPException(
                    status_code=500,
                    detail={"key": "backend.errors.repo.failedToExportKeyfile"},
                )

            with open(tmp_path, "rb") as f:
                content = f.read()
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

        download_name = _borg_keyfile_name(repository.path)
        return Response(
            content=content,
            media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="{download_name}"'},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to download keyfile", repo_id=repo_id, error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedExportKeyfile"}
        )


@router.get("/{repo_id}/storage")
def get_repository_storage(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The stored size figures of one repository (#981) and the index work
    still pending for it (#1063), from the database alone. The archive
    header and the info dialog read this instead of the repository detail:
    the detail runs a live `borg info` for a server-executed repository,
    which would hold Borg's cache lock against the dialog's own `/info`
    call and make one of the two fail on a slow remote."""
    repository = db.query(Repository).filter(Repository.id == repo_id).first()
    if not repository:
        raise HTTPException(
            status_code=404,
            detail={"key": "backend.errors.repo.repositoryNotFound"},
        )
    _require_repository_access(db, current_user, repository, "viewer")
    # Local import: archive_index imports from this module.
    from app.api.archive_index import sync_state_for

    sync_state, last_synced_at = sync_state_for(db, repository)
    return {
        "repository_id": repository.id,
        "storage": storage_payload(_storage_summary_or_none(db, repository)),
        "index_pending_kinds": _index_pending_kinds_or_empty(db, repository),
        # The archive listing's freshness, so the dialog's "Updated" caption
        # covers the archive figures as well as the size.
        "sync_state": sync_state,
        "last_synced_at": last_synced_at,
    }


@router.get("/{repo_id}")
async def get_repository(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get repository details"""
    try:
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repository, "viewer")

        # Check system-wide bypass_lock_on_list setting
        from app.database.models import SystemSettings

        system_settings = db.query(SystemSettings).first()
        use_bypass_lock = repository.bypass_lock or (
            system_settings and system_settings.bypass_lock_on_list
        )

        # Get repository statistics
        stats = await get_repository_stats(repository, db, bypass_lock=use_bypass_lock)

        # The rest is read in a thread, and the request waits for that thread
        # holding no connection.
        end_read_keeping_loaded(db, repository)
        return await run_off_loop(_repository_detail_answer, db, repository, stats)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get repository", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToRetrieveRepository"},
        )


def _repository_detail_answer(
    db: Session, repository: Repository, stats: Dict[str, Any]
) -> Dict[str, Any]:
    """The repository detail's answer, with the session's read ended."""
    try:
        # computed before the payload is built: on a failure this rolls the
        # session back, which would expire every row the payload still reads
        storage = storage_payload(_storage_summary_or_none(db, repository))
        pending_kinds = _index_pending_kinds_or_empty(db, repository)
        try:
            sync_warning = archive_sync_warnings(db, [repository]).get(repository.id)
        except Exception as exc:
            db.rollback()
            logger.warning("Failed to compute archive sync warning", error=str(exc))
            sync_warning = None

        repository_payload = {
            "id": repository.id,
            "name": repository.name,
            "system_role": repository.system_role,
            "path": repository.path,
            "encryption": repository.encryption,
            "compression": repository.compression,
            "execution_target": repository.execution_target or "local",
            "executor_type": repository_executor_type(repository),
            "agent_machine_id": repository.agent_machine_id,
            **_agent_machine_summary(repository, db),
            "last_backup": format_datetime(repository.last_backup),
            "total_size": repository.total_size,
            "storage": storage,
            "index_pending_kinds": pending_kinds,
            "archive_sync_warning": sync_warning,
            "archive_count": repository.archive_count,
            "created_at": format_datetime(repository.created_at),
            "updated_at": format_datetime(repository.updated_at),
            "has_keyfile": _offers_keyfile_download(db, repository),
            "passphrase_unsaved": bool(repository.passphrase_unsaved),
            "source_ssh_connection_id": repository.source_ssh_connection_id,
            "source_directories": _decode_json_list_field(
                repository.source_directories
            ),
            "source_locations": mask_source_location_parameters(
                _repository_source_locations(repository),
                script_secret_names_lookup(db),
            ),
            "upload_ratelimit_kib": repository.upload_ratelimit_kib,
            "history_index_excludes": (
                list(DEFAULT_HISTORY_INDEX_EXCLUDES)
                if repository.history_index_excludes is None
                else repository.history_index_excludes
            ),
            "index_mode": index_mode_of(repository),
            "stats": stats,
        }
        rclone_storage = _serialize_rclone_storage(repository, db)
        if rclone_storage:
            repository_payload["storage_backend"] = _primary_storage_backend(repository)
            repository_payload["rclone_storage"] = rclone_storage
            if repository.repository_type == "rclone":
                repository_payload["repository_type"] = "rclone"
        elif _is_direct_rclone_repository(repository):
            repository_payload["storage_backend"] = DIRECT_RCLONE_STORAGE_BACKEND
            repository_payload["repository_type"] = "rclone"

        return {
            "success": True,
            "repository": repository_payload,
        }
    finally:
        db.rollback()


async def _apply_index_mode_change(
    db: Session, repository: Repository, *, changed: bool
) -> None:
    """Spec 6.8. Leaving `full` cancels the repository's queued index work,
    so a mode set to stop the diffs does not leave hours of them waiting in
    the queue. A running index is left to finish: the lane time is already
    spent, and the rows it writes are kept either way (the mode makes
    history stale, never deleted). Returning to `full` enqueues one
    reconcile run so the repository catches up without waiting for the tick.

    The mode is already committed when this runs, so the cancelling half is
    driven by the mode the repository now has rather than by `changed`: if a
    cancel fails partway, the same PUT sent again finishes the job, where a
    change-only guard would see no change and leave the rest queued. It is
    naturally idempotent, since it only ever looks at work still queued. The
    catch-up run is the half that must not repeat, so that one stays behind
    `changed` and does not fire on every edit of a `full` repository.
    """
    mode = index_mode_of(repository)
    if mode == "full":
        if not changed:
            return
        try:
            enqueue_reconcile_run(db, repository.id, force=True)
        except Exception as exc:
            # A catch-up run is a convenience; the tick will pick the
            # repository up within the hour. The mode change itself is
            # already stored and must not be undone by this.
            db.rollback()
            logger.warning(
                "Index mode catch-up run failed",
                repo_id=repository.id,
                error=str(exc),
            )
        return
    queued = (
        db.query(Operation)
        .filter(
            Operation.repository_id == repository.id,
            Operation.category == "index",
            Operation.status == "queued",
            Operation.kind.notin_(sorted(MODE_KINDS[mode])),
        )
        .all()
    )
    if not queued:
        return
    _relink_over_cancelled(db, repository.id, {op.id: op for op in queued})
    for operation in queued:
        # The rows were read before the relink commit, and the runner can
        # claim one in between. Only what is still waiting is cancelled;
        # anything that started is left to finish, as the mode promises.
        db.refresh(operation)
        if operation.status == "queued":
            await operation_runner.request_cancel(operation.id)


def _relink_over_cancelled(
    db: Session, repository_id: int, doomed: dict[int, Operation]
) -> None:
    """Point the queued work that survives a mode change at the nearest
    dependency that survives with it.

    A follow-up chain is linear and `stats` sits last, behind the history
    stages (`followups.FOLLOWUPS`), so cancelling the history of a queued
    chain would leave `stats` depending on a `cancelled` row. The runner
    reads that as a failed dependency and skips it, which loses the size
    refresh `archives` mode exists to keep and paints a failed stage on a
    repository the user just told us not to worry about. Rewritten and
    committed before the cancels, so the runner never sees the dangling
    state.
    """
    survivors = (
        db.query(Operation)
        .filter(
            Operation.repository_id == repository_id,
            Operation.status == "queued",
            Operation.depends_on_id.in_(sorted(doomed)),
            Operation.id.notin_(sorted(doomed)),
        )
        .all()
    )
    if not survivors:
        return
    for operation in survivors:
        dependency = operation.depends_on_id
        seen: set[int] = set()
        while dependency in doomed and dependency not in seen:
            seen.add(dependency)
            dependency = doomed[dependency].depends_on_id
        operation.depends_on_id = None if dependency in doomed else dependency
    db.commit()


class _RepositoryWithExecutor:
    """A repository read through the executor an update gives it, before the
    update stores that executor."""

    def __init__(self, repository: Repository, *, executor_type: str, agent_machine_id):
        self._repository = repository
        self.executor_type = executor_type
        self.agent_machine_id = agent_machine_id if executor_type == "agent" else None

    def __getattr__(self, name):
        return getattr(self._repository, name)


def _ssh_repository_path(
    repository: Repository, path: str, connection_id: int, db: Session
) -> str:
    """The ssh:// URL an update stores for a path on an SSH connection."""
    connection_details = get_connection_details(connection_id, db)
    raw = path
    # Extract plain path if it's already in SSH URL format
    if path.startswith("ssh://"):
        match = re.match(r"ssh://[^/]+(/.*)", path)
        path = match.group(1) if match else path.split("/", 3)[-1]

    # Apply SSH path prefix if configured
    ssh_path_prefix = connection_details.get("ssh_path_prefix")
    if ssh_path_prefix:
        path = apply_ssh_command_prefix(path, ssh_path_prefix)
        logger.info(
            "Applying SSH path prefix", original_path=path, prefix=ssh_path_prefix
        )

    borg1_url = f"ssh://{connection_details['username']}@{connection_details['host']}:{connection_details['port']}/{path.lstrip('/')}"
    # Borg 2 tells a relative path from an absolute one by the second slash,
    # which the text above cannot carry.
    return BorgRouter(repository).ssh_repository_url(
        raw, connection_details, borg1_url=borg1_url
    )


async def _verify_updated_passphrase(
    repository: Repository, db: Session, passphrase: str
) -> None:
    """Refuse a new passphrase the repository does not open with, so a wrong
    value is never stored. Runs the command of the info route."""
    router = BorgRouter(repository)
    cmd = router.build_repo_info_command(repository.path)
    use_bypass_lock, _ = _resolve_bypass_lock(repository, db, "bypass_lock_on_info")
    cmd.extend(
        router.remote_command_options(
            effective_repository_remote_path(repository), bypass_lock=use_bypass_lock
        )
    )

    # Preparing the command can commit its session (a host key pinned on
    # first use). A session of its own keeps the pending update out of that.
    command_db = SessionLocal()
    timeout = get_operation_timeouts(db)["info_timeout"]

    async def _operation():
        return await _run_repository_command(
            repository, command_db, cmd, timeout, passphrase=passphrase
        )

    try:
        returncode, _, stderr = await run_serialized_repository_command(
            repository.id, _operation
        )
        error_msg = stderr.decode(errors="replace").strip() if stderr else ""
    except asyncio.TimeoutError:
        returncode, error_msg = None, "Repository verification timed out"
    except Exception as e:
        returncode, error_msg = None, str(e)
    finally:
        command_db.close()
    if returncode == 0:
        return

    logger.warning(
        "Repository did not verify with the new passphrase",
        repo_id=repository.id,
        borg_exit_code=returncode,
        error=error_msg,
    )
    if "passphrase" in error_msg.lower() or "encrypted" in error_msg.lower():
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.encryptedPassphraseIncorrect"},
        )
    raise HTTPException(
        status_code=400,
        detail={
            "key": "backend.errors.repo.failedToVerifyRepository",
            "params": {
                "error": _borg_result_error(
                    {"stderr": error_msg, "return_code": returncode}
                )
                or "Unknown error"
            },
        },
    )


def _refuse_if_adopted(db: Session, repo_id: int) -> None:
    """Read from the database: another request may have set the role."""
    role = db.query(Repository.system_role).filter(Repository.id == repo_id).scalar()
    if role:
        raise HTTPException(
            status_code=409,
            detail={"key": "backend.errors.thisMachine.useGuidedChange"},
        )


@router.put("/{repo_id}")
async def update_repository(
    repo_id: int,
    repo_data: RepositoryUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    guided: bool = False,
):
    """Update repository"""
    try:
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repository, "operator")

        update_data = repo_data.model_dump(exclude_unset=True)
        if "upload_ratelimit_kib" in update_data:
            _validate_upload_ratelimit_kib(repo_data.upload_ratelimit_kib)
        # before anything below touches the repository (a new path is
        # initialized further down)
        if repo_data.custom_flags is not None:
            _validate_borg_flags(
                repo_data.custom_flags, "create", borg_major(repository)
            )

        # No response returns the passphrase, so the edit form submits a blank
        # one unless a new one was typed: blank keeps the stored value.
        passphrase_changed = bool(
            (repo_data.passphrase or "").strip()
            and repo_data.passphrase != repository.passphrase
        )

        # The This machine repository's location and secrets are in the
        # recovery kit; checked below, once the SSH path is rebuilt.
        was_system = bool(repository.system_role)
        kit_guarded = was_system and not guided
        old_connection_id = repository.connection_id
        if kit_guarded and passphrase_changed:
            # The field sets the passphrase Borg UI opens the repository with;
            # it does not change the repository's own. One the repository
            # does not open with is refused here, before the kit warning.
            submitted = (repo_data.path or "").strip()
            connection_id = (
                repo_data.connection_id
                if "connection_id" in update_data
                else repository.connection_id
            )
            # The form sends an SSH repository's path without the ssh:// part,
            # so compare the URL the update would store, not the text.
            same_path = (
                not submitted
                or submitted == repository.path
                or (
                    bool(connection_id)
                    and _ssh_repository_path(repository, submitted, connection_id, db)
                    == repository.path
                )
            )
            if same_path and repository_executor_type(repository) != "agent":
                await _verify_updated_passphrase(repository, db, repo_data.passphrase)
            raise HTTPException(
                status_code=409,
                detail={"key": "backend.errors.thisMachine.useGuidedChange"},
            )

        # Store raw path first (will be reconstructed for SSH below)
        raw_path = None
        target_executor_type = (
            normalize_executor_type(
                repo_data.executor_type if "executor_type" in update_data else None,
                execution_target=repo_data.execution_target
                if repo_data.execution_target is not None
                else repository.execution_target,
            )
            if (
                "executor_type" in update_data or repo_data.execution_target is not None
            )
            else repository_executor_type(repository)
        )
        _reject_scripts_the_executor_cannot_run(
            db, repository, repo_data, target_executor_type
        )

        target_connection_id = (
            repo_data.connection_id
            if "connection_id" in update_data
            else repository.connection_id
        )
        existing_rclone_storage = (
            db.query(RepositoryStorage)
            .filter(RepositoryStorage.repository_id == repository.id)
            .first()
        )
        existing_direct_rclone_repository = _is_direct_rclone_repository(
            repository, existing_rclone_storage
        )
        existing_cached_rclone_repository = bool(
            existing_rclone_storage
            and existing_rclone_storage.backend == "rclone"
            and repository.repository_type == "rclone"
            and not existing_direct_rclone_repository
        )
        rclone_update_fields = {
            "storage_backend",
            "rclone_remote_id",
            "rclone_remote_path",
            "rclone_sftp_ssh_key_id",
            "rclone_sync_policy",
            "rclone_sync_cron_expression",
            "rclone_sync_timezone",
            "rclone_extra_flags",
            "rclone_cache_path",
            "cloud_mirror_enabled",
            "rclone_remote_path_verified",
        }
        if existing_cached_rclone_repository:
            _strip_cached_rclone_noop_update_fields(repo_data, update_data)
        elif (
            not existing_rclone_storage
            and not existing_direct_rclone_repository
            and repo_data.cloud_mirror_enabled is not True
        ):
            _strip_disabled_rclone_noop_update_fields(update_data)
        requested_rclone_updates = rclone_update_fields.intersection(update_data)
        if (
            _is_direct_rclone_payload(repo_data)
            and not existing_direct_rclone_repository
        ):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.rclone.updateUnsupported"},
            )
        if existing_direct_rclone_repository:
            _validate_direct_rclone_update(repo_data, update_data)
            _strip_direct_rclone_noop_update_fields(update_data)
            requested_rclone_updates = set()
        rclone_gate_updates = _rclone_feature_gate_updates(
            repo_data, update_data, requested_rclone_updates
        )
        if rclone_gate_updates or (
            existing_direct_rclone_repository and bool(update_data)
        ):
            _require_rclone_feature(db)

        # The plan checks above commit the session (licensing state), so no
        # field goes on the row before them: a refused update stores nothing.
        if repo_data.name is not None:
            existing_repo = (
                db.query(Repository)
                .filter(Repository.name == repo_data.name, Repository.id != repo_id)
                .first()
            )
            if existing_repo:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.repo.repositoryNameExists"},
                )
            repository.name = repo_data.name

        sync_cloud_mirror_after_update = False
        index_mode_changed = False
        if requested_rclone_updates:
            storage = existing_rclone_storage
            is_direct_rclone_repository = repository.repository_type == "rclone"
            if "rclone_cache_path" in update_data:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.rclone.cachePathServerOwned"},
                )

            if (
                "storage_backend" in update_data
                and repo_data.storage_backend == "rclone"
                and not is_direct_rclone_repository
            ):
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.rclone.updateUnsupported"},
                )

            if (
                repo_data.cloud_mirror_enabled is False
                and storage
                and storage.backend == "rclone"
                and not is_direct_rclone_repository
            ):
                db.delete(storage)
                existing_rclone_storage = None
                storage = None
                _strip_disabled_rclone_noop_update_fields(update_data)

            should_enable_or_update_mirror = not is_direct_rclone_repository and (
                repo_data.cloud_mirror_enabled is True
                or (
                    bool(storage)
                    and storage.backend == "rclone"
                    and repo_data.cloud_mirror_enabled is not False
                )
            )

            should_update_direct_rclone = (
                bool(storage)
                and storage.backend == "rclone"
                and is_direct_rclone_repository
            )

            if not should_enable_or_update_mirror and not should_update_direct_rclone:
                has_meaningful_rclone_values = any(
                    update_data.get(key)
                    for key in (
                        "rclone_remote_id",
                        "rclone_remote_path",
                        "rclone_sftp_ssh_key_id",
                        "rclone_sync_policy",
                        "rclone_sync_cron_expression",
                        "rclone_sync_timezone",
                        "rclone_extra_flags",
                    )
                )
                if (
                    has_meaningful_rclone_values
                    or repo_data.storage_backend == "rclone"
                ):
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.updateUnsupported"},
                    )

            if should_enable_or_update_mirror:
                if target_executor_type == "agent":
                    target_agent_id = (
                        repo_data.agent_machine_id
                        if "agent_machine_id" in update_data
                        else repository.agent_machine_id
                    )
                    _require_agent_rclone_sync_capability(target_agent_id, db)
                elif (
                    _mirror_source_backend_for_repository(repository) == "ssh"
                    and not target_connection_id
                ):
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.rclone.mirrorUnsupportedPrimary"
                        },
                    )

            if should_enable_or_update_mirror and storage is None:
                if not repo_data.rclone_remote_id:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.remoteRequired"},
                    )
                if not repo_data.rclone_remote_path:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.remotePathRequired"},
                    )
                effective_sync_policy = repo_data.rclone_sync_policy or "after_success"
                if effective_sync_policy not in VALID_SYNC_POLICIES:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.invalidSyncPolicy"},
                    )
                _validate_rclone_schedule_payload(repo_data)
                _require_sftp_ssh_key(repo_data.rclone_sftp_ssh_key_id, db)
                remote = (
                    db.query(RcloneRemote)
                    .filter(RcloneRemote.id == repo_data.rclone_remote_id)
                    .first()
                )
                if not remote:
                    raise HTTPException(
                        status_code=404,
                        detail={"key": "backend.errors.rclone.remoteNotFound"},
                    )
                try:
                    await rclone_repository_service.preflight_remote_path(
                        remote,
                        repo_data.rclone_remote_path,
                        verified_non_empty=bool(repo_data.rclone_remote_path_verified),
                    )
                    storage = rclone_repository_service.build_mirror_storage(
                        repository_id=repository.id,
                        source_path=repository.path,
                        source_backend=_mirror_source_backend_for_repository(
                            repository
                        ),
                        remote_id=remote.id,
                        remote_path=repo_data.rclone_remote_path,
                        sync_policy=effective_sync_policy,
                        extra_flags=repo_data.rclone_extra_flags,
                        sync_cron_expression=repo_data.rclone_sync_cron_expression,
                        sync_timezone=repo_data.rclone_sync_timezone,
                    )
                except ValueError as exc:
                    message = str(exc)
                    key = (
                        "backend.errors.rclone.remotePathNotVerified"
                        if "not empty" in message
                        else "backend.errors.rclone.remotePathPreflightFailed"
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={"key": key, "message": message},
                    ) from exc
                db.add(storage)
                existing_rclone_storage = storage
                sync_cloud_mirror_after_update = storage.sync_policy == "after_success"

            if should_enable_or_update_mirror and storage is not None:
                rclone_remote_changed = "rclone_remote_id" in update_data
                rclone_remote_path_changed = "rclone_remote_path" in update_data
                if "rclone_remote_id" in update_data:
                    if not repo_data.rclone_remote_id:
                        raise HTTPException(
                            status_code=400,
                            detail={"key": "backend.errors.rclone.remoteRequired"},
                        )
                    remote = (
                        db.query(RcloneRemote)
                        .filter(RcloneRemote.id == repo_data.rclone_remote_id)
                        .first()
                    )
                    if not remote:
                        raise HTTPException(
                            status_code=404,
                            detail={"key": "backend.errors.rclone.remoteNotFound"},
                        )
                else:
                    remote = (
                        db.query(RcloneRemote)
                        .filter(RcloneRemote.id == storage.rclone_remote_id)
                        .first()
                    )
                    if not remote:
                        raise HTTPException(
                            status_code=404,
                            detail={"key": "backend.errors.rclone.remoteNotFound"},
                        )
                if rclone_remote_changed or rclone_remote_path_changed:
                    candidate_remote_path = (
                        repo_data.rclone_remote_path
                        if rclone_remote_path_changed
                        else storage.rclone_remote_path
                    )
                    if not candidate_remote_path:
                        raise HTTPException(
                            status_code=400,
                            detail={"key": "backend.errors.rclone.remotePathRequired"},
                        )
                    try:
                        await rclone_repository_service.preflight_remote_path(
                            remote,
                            candidate_remote_path,
                            verified_non_empty=bool(
                                repo_data.rclone_remote_path_verified
                            ),
                        )
                        if rclone_remote_changed:
                            storage.rclone_remote_id = remote.id
                        if rclone_remote_path_changed:
                            storage.rclone_remote_path = normalize_rclone_relative_path(
                                candidate_remote_path
                            )
                    except ValueError as exc:
                        message = str(exc)
                        key = (
                            "backend.errors.rclone.remotePathNotVerified"
                            if "not empty" in message
                            else "backend.errors.rclone.remotePathPreflightFailed"
                        )
                        raise HTTPException(
                            status_code=400,
                            detail={"key": key, "message": message},
                        ) from exc
                schedule_fields_changed = {
                    "rclone_sync_policy",
                    "rclone_sync_cron_expression",
                    "rclone_sync_timezone",
                }.intersection(update_data)
                if schedule_fields_changed:
                    try:
                        rclone_repository_service.configure_schedule(
                            storage,
                            sync_policy=repo_data.rclone_sync_policy
                            if "rclone_sync_policy" in update_data
                            else storage.sync_policy,
                            sync_cron_expression=repo_data.rclone_sync_cron_expression
                            if "rclone_sync_cron_expression" in update_data
                            else None,
                            sync_timezone=repo_data.rclone_sync_timezone
                            if "rclone_sync_timezone" in update_data
                            else None,
                        )
                    except Exception as exc:
                        _raise_rclone_schedule_error(exc)
                if "rclone_extra_flags" in update_data:
                    try:
                        storage.extra_flags = normalize_extra_flags(
                            repo_data.rclone_extra_flags
                        )
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "key": "backend.errors.rclone.invalidPayload",
                                "message": str(exc),
                            },
                        ) from exc
                _require_sftp_ssh_key(repo_data.rclone_sftp_ssh_key_id, db)
                _apply_mirror_source_strategy(storage, repository)

            if should_update_direct_rclone:
                storage = existing_rclone_storage
                if not storage or storage.backend != "rclone":
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.updateUnsupported"},
                    )
            if (
                "storage_backend" in update_data
                and repo_data.storage_backend != "rclone"
                and is_direct_rclone_repository
            ):
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.rclone.updateUnsupported"},
                )
            if should_update_direct_rclone and "rclone_remote_id" in update_data:
                if not repo_data.rclone_remote_id:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.remoteRequired"},
                    )
                remote = (
                    db.query(RcloneRemote)
                    .filter(RcloneRemote.id == repo_data.rclone_remote_id)
                    .first()
                )
                if not remote:
                    raise HTTPException(
                        status_code=404,
                        detail={"key": "backend.errors.rclone.remoteNotFound"},
                    )
                storage.rclone_remote_id = remote.id
            if should_update_direct_rclone and "rclone_remote_path" in update_data:
                if not repo_data.rclone_remote_path:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.rclone.remotePathRequired"},
                    )
                try:
                    storage.rclone_remote_path = normalize_rclone_relative_path(
                        repo_data.rclone_remote_path
                    )
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.rclone.invalidPayload",
                            "message": str(exc),
                        },
                    ) from exc
            if should_update_direct_rclone and {
                "rclone_sync_policy",
                "rclone_sync_cron_expression",
                "rclone_sync_timezone",
            }.intersection(update_data):
                try:
                    rclone_repository_service.configure_schedule(
                        storage,
                        sync_policy=repo_data.rclone_sync_policy
                        if "rclone_sync_policy" in update_data
                        else storage.sync_policy,
                        sync_cron_expression=repo_data.rclone_sync_cron_expression
                        if "rclone_sync_cron_expression" in update_data
                        else None,
                        sync_timezone=repo_data.rclone_sync_timezone
                        if "rclone_sync_timezone" in update_data
                        else None,
                    )
                except Exception as exc:
                    _raise_rclone_schedule_error(exc)
            if should_update_direct_rclone and "rclone_extra_flags" in update_data:
                try:
                    storage.extra_flags = normalize_extra_flags(
                        repo_data.rclone_extra_flags
                    )
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.rclone.invalidPayload",
                            "message": str(exc),
                        },
                    ) from exc

        if (
            existing_rclone_storage
            and existing_rclone_storage.backend == "rclone"
            and repository.repository_type == "rclone"
            and "path" in update_data
        ):
            update_data.pop("path")

        if "path" in update_data and repo_data.path is not None:
            raw_path = repo_data.path.strip()
            # An agent that is not connected takes a new path unchecked, so
            # an empty one is refused here, as when one is created.
            if not raw_path and target_executor_type == "agent":
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.repo.pathRequired"},
                )
            # The form sends the path with every edit; only a new one is checked.
            if raw_path != repository.path:
                if not target_connection_id:
                    _reject_unsafe_repository_location(raw_path)
                _reject_borg2_only_url_for_borg1(
                    raw_path,
                    borg2=is_borg2(repository),
                    connection_id=target_connection_id,
                    agent=target_executor_type == "agent",
                )
                _reject_borg1_ssh_address_for_borg2(
                    raw_path,
                    borg2=is_borg2(repository),
                    connection_id=target_connection_id,
                )

        target_path = raw_path if raw_path is not None else repository.path
        if target_executor_type == "agent":
            _reject_agent_repository_ssh_target(
                path=target_path,
                connection_id=target_connection_id,
                execution_target=repo_data.execution_target,
            )

        # Handle connection_id - allow null to clear (switch to local)
        if "connection_id" in update_data:
            repository.connection_id = repo_data.connection_id
            # Clear legacy fields when switching repository type
            if repo_data.connection_id is None:
                # Switching to local - clear SSH-related legacy fields
                repository.repository_type = "local"
                repository.host = None
                repository.port = 22
                repository.username = None
                repository.ssh_key_id = None
            else:
                # Switching to SSH - set repository_type (for backward compatibility with old code)
                repository.repository_type = "ssh"

        stored_passphrase = repository.passphrase
        if passphrase_changed:
            # The path handling below opens a changed path with it.
            repository.passphrase = repo_data.passphrase

        # Reconstruct path if connection_id or path changed (similar to create endpoint logic)
        path_changed = False
        old_path = repository.path
        if raw_path is not None or "connection_id" in update_data:
            # Determine the final connection_id (use updated value or existing)
            final_connection_id = (
                repo_data.connection_id
                if "connection_id" in update_data
                else repository.connection_id
            )

            # Use the raw_path if provided, otherwise use existing path
            path_to_use = raw_path if raw_path is not None else repository.path

            if final_connection_id:
                # Remote repository - reconstruct SSH URL
                final_path = _ssh_repository_path(
                    repository, path_to_use, final_connection_id, db
                )

                # Check if path already exists (for a different repository)
                existing_path = (
                    db.query(Repository)
                    .filter(Repository.path == final_path, Repository.id != repo_id)
                    .first()
                )
                if existing_path:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.repo.repositoryPathExists"},
                    )

                path_changed = final_path != old_path
                repository.path = final_path
            else:
                # Local repository - use path as-is
                existing_path = (
                    db.query(Repository)
                    .filter(Repository.path == path_to_use, Repository.id != repo_id)
                    .first()
                )
                if existing_path:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.repo.repositoryPathExists"},
                    )

                path_changed = path_to_use != old_path
                repository.path = path_to_use

            # Nothing is committed before this point, so a refusal stores nothing.
            if kit_guarded and (
                path_changed or repository.connection_id != old_connection_id
            ):
                raise HTTPException(
                    status_code=409,
                    detail={"key": "backend.errors.thisMachine.useGuidedChange"},
                )

            # If path changed, check if new path is a valid borg repository
            # If not, initialize it (like create mode does)
            if path_changed:
                logger.info(
                    "Repository path changed - checking if new path is valid borg repository",
                    repo_id=repo_id,
                    old_path=old_path,
                    new_path=repository.path,
                )

                # Get SSH key ID if using remote connection
                ssh_key_id_for_init = None
                if repository.connection_id:
                    connection_details = get_connection_details(
                        repository.connection_id, db
                    )
                    ssh_key_id_for_init = connection_details["ssh_key_id"]

                # Opened by the executor this update leaves the repository
                # with: an agent repository's path is a location on the agent,
                # not on this server. The executor fields are stored below.
                router_repository = repository
                if "agent" in (
                    target_executor_type,
                    repository_executor_type(repository),
                ):
                    router_repository = _RepositoryWithExecutor(
                        repository,
                        executor_type=target_executor_type,
                        agent_machine_id=(
                            repo_data.agent_machine_id
                            if "agent_machine_id" in update_data
                            else repository.agent_machine_id
                        ),
                    )
                router = BorgRouter(router_repository)
                info_result = await router.verify_repository(
                    ssh_key_id=ssh_key_id_for_init,
                    timeout=get_operation_timeouts(db)["info_timeout"],
                )

                if info_result.get("agent_offline"):
                    # An agent without a session cannot be asked; the path is
                    # taken as given, like an agent import.
                    logger.warning(
                        "New path not checked: the repository's agent is not connected",
                        repo_id=repo_id,
                        new_path=repository.path,
                    )
                elif info_result.get("success"):
                    logger.info(
                        "New path is already a valid borg repository - no initialization needed",
                        new_path=repository.path,
                    )
                else:
                    # Borg 1 answers with "error", Borg 2 with "stderr".
                    error_msg = (
                        info_result.get("error") or info_result.get("stderr") or ""
                    ).lower()
                    if "passphrase" in error_msg or "encrypted" in error_msg:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "key": "backend.errors.repo.encryptedPassphraseIncorrect"
                            },
                        )
                    # Only a location that holds no repository is initialized;
                    # a locked or unreachable one is not an empty directory.
                    if (
                        "does not exist" not in error_msg
                        and "not a valid repository" not in error_msg
                    ):
                        raise HTTPException(
                            status_code=400
                            if "failed to create/acquire the lock" in error_msg
                            else repository_failure_status(info_result),
                            detail={
                                "key": "backend.errors.repo.failedToVerifyRepository",
                                "message": _borg_result_error(info_result)
                                or "Unknown error",
                                "params": {
                                    "error": _borg_result_error(info_result)
                                    or "Unknown error"
                                },
                            },
                        )

                    logger.warning(
                        "New path holds no borg repository - initializing",
                        new_path=repository.path,
                        old_path=old_path,
                        borg_version=borg_major(repository),
                    )
                    # Adoption takes the same lock, and nothing waits between
                    # here and the commit, so a repository is never created
                    # for an edit that adoption then refuses.
                    async with _setup_lock:
                        if not was_system:
                            _refuse_if_adopted(db, repo_id)
                        init_result = await router.initialize_repository(
                            ssh_key_id=ssh_key_id_for_init,
                            init_timeout=get_operation_timeouts(db)["init_timeout"],
                        )
                    if not init_result["success"]:
                        raise HTTPException(
                            status_code=repository_failure_status(init_result),
                            detail=_repository_init_failure_detail(init_result),
                        )

                    logger.info(
                        "Successfully initialized borg repository at new path",
                        new_path=repository.path,
                        borg_version=borg_major(repository),
                    )

        if passphrase_changed and not path_changed:
            # Not verified yet, and the steps up to the verification may
            # commit the session: keep it off the row until then.
            repository.passphrase = stored_passphrase

        if repo_data.compression is not None:
            repository.compression = repo_data.compression

        source_settings_changed = any(
            key in update_data
            for key in (
                "source_locations",
                "source_directories",
                "source_connection_id",
            )
        )
        if source_settings_changed:
            if "source_locations" in update_data:
                if repo_data.source_locations:
                    source_locations_input = repo_data.source_locations
                    source_directories_input = None
                    source_connection_id_input = None
                elif "source_directories" in update_data and any(
                    str(path).strip() for path in repo_data.source_directories or []
                ):
                    source_locations_input = None
                    source_directories_input = repo_data.source_directories
                    source_connection_id_input = (
                        repo_data.source_connection_id
                        if "source_connection_id" in update_data
                        else repository.source_ssh_connection_id
                    )
                else:
                    source_locations_input = []
                    source_directories_input = None
                    source_connection_id_input = None
            else:
                source_locations_input = None
                source_directories_input = (
                    repo_data.source_directories
                    if "source_directories" in update_data
                    else _decode_json_list_field(repository.source_directories)
                )
                source_connection_id_input = (
                    repo_data.source_connection_id
                    if "source_connection_id" in update_data
                    else repository.source_ssh_connection_id
                )

            (
                source_locations,
                source_connection_id,
                source_directories,
            ) = _normalize_repository_source_payload(
                db=db,
                source_locations=source_locations_input,
                source_connection_id=source_connection_id_input,
                source_directories=source_directories_input,
                previous_source_locations=_previous_source_locations(repository),
            )
            repository.source_directories = (
                json.dumps(source_directories) if source_directories else None
            )
            repository.source_ssh_connection_id = source_connection_id
            repository.source_locations = (
                json.dumps(source_locations) if source_locations else None
            )

        if repo_data.exclude_patterns is not None:
            repository.exclude_patterns = (
                json.dumps(repo_data.exclude_patterns)
                if repo_data.exclude_patterns
                else None
            )

        if repo_data.remote_path is not None:
            repository.remote_path = repo_data.remote_path

        if repo_data.pre_backup_script is not None:
            repository.pre_backup_script = repo_data.pre_backup_script

        if repo_data.post_backup_script is not None:
            repository.post_backup_script = repo_data.post_backup_script

        # Password values (by the inline script's parameter names) are stored
        # encrypted; `***` keeps the stored value.
        if repo_data.pre_backup_script_parameters is not None:
            repository.pre_backup_script_parameters = seal_parameter_values(
                repo_data.pre_backup_script_parameters,
                inline_script_secret_names(repository.pre_backup_script),
                repository.pre_backup_script_parameters,
            )

        if repo_data.post_backup_script_parameters is not None:
            repository.post_backup_script_parameters = seal_parameter_values(
                repo_data.post_backup_script_parameters,
                inline_script_secret_names(repository.post_backup_script),
                repository.post_backup_script_parameters,
            )

        if repo_data.hook_timeout is not None:
            repository.hook_timeout = repo_data.hook_timeout

        if repo_data.pre_hook_timeout is not None:
            repository.pre_hook_timeout = repo_data.pre_hook_timeout

        if repo_data.post_hook_timeout is not None:
            repository.post_hook_timeout = repo_data.post_hook_timeout

        if repo_data.continue_on_hook_failure is not None:
            repository.continue_on_hook_failure = repo_data.continue_on_hook_failure

        if repo_data.skip_on_hook_failure is not None:
            repository.skip_on_hook_failure = repo_data.skip_on_hook_failure

        for field in (
            "pre_restore_script",
            "post_restore_script",
            "pre_restore_hook_timeout",
            "post_restore_hook_timeout",
            "continue_on_restore_hook_failure",
        ):
            if getattr(repo_data, field) is not None:
                setattr(repository, field, getattr(repo_data, field))

        if repo_data.mode is not None:
            repository.mode = repo_data.mode
            # If switching to observe mode, log it
            if repo_data.mode == "observe":
                logger.info(
                    "Repository switched to observability-only mode", repo_id=repo_id
                )

        if repo_data.bypass_lock is not None:
            repository.bypass_lock = repo_data.bypass_lock

        if repo_data.history_index_excludes is not None:
            repository.history_index_excludes = [
                p.strip() for p in repo_data.history_index_excludes if p and p.strip()
            ]

        if repo_data.index_mode is not None:
            index_mode_changed = repo_data.index_mode != index_mode_of(repository)
            repository.index_mode = repo_data.index_mode

        if repo_data.custom_flags is not None:
            repository.custom_flags = repo_data.custom_flags

        if "upload_ratelimit_kib" in update_data:
            repository.upload_ratelimit_kib = repo_data.upload_ratelimit_kib

        executor_changed = (
            "executor_type" in update_data or repo_data.execution_target is not None
        )
        previous_executor_type = repository_executor_type(repository)
        reopen_history = False
        if executor_changed:
            if target_executor_type == "agent":
                requested_agent_id = (
                    repo_data.agent_machine_id
                    if "agent_machine_id" in update_data
                    else repository.agent_machine_id
                )
                if _repository_has_cloud_mirror(repository, existing_rclone_storage):
                    agent = _require_agent_rclone_sync_capability(
                        requested_agent_id, db
                    )
                else:
                    agent = _require_queueable_agent(requested_agent_id, db)
                repository.executor_type = "agent"
                repository.execution_target = "agent"
                repository.agent_machine_id = agent.id
            else:
                repository.executor_type = "server"
                repository.execution_target = legacy_execution_target(
                    executor_type="server",
                    repository_location="ssh" if repository.connection_id else "local",
                )
                repository.agent_machine_id = None
                reopen_history = previous_executor_type == "agent"

        elif (
            "connection_id" in update_data
            and repository_executor_type(repository) == "server"
        ):
            repository.execution_target = legacy_execution_target(
                executor_type="server",
                repository_location="ssh" if repository.connection_id else "local",
            )

        elif "agent_machine_id" in update_data:
            if repository_executor_type(repository) != "agent":
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.repo.invalidExecutionTarget"},
                )
            if _repository_has_cloud_mirror(repository, existing_rclone_storage):
                agent = _require_agent_rclone_sync_capability(
                    repo_data.agent_machine_id, db
                )
            else:
                agent = _require_queueable_agent(repo_data.agent_machine_id, db)
            repository.agent_machine_id = agent.id

        if (
            existing_rclone_storage
            and existing_rclone_storage.backend == "rclone"
            and repository.repository_type != "rclone"
        ):
            # Applied here, after connection_id and the executor are updated,
            # so a PUT that switches to SSH keeps it (the strategy clears it
            # for any other source).
            if "rclone_sftp_ssh_key_id" in update_data:
                existing_rclone_storage.sftp_ssh_key_id = (
                    repo_data.rclone_sftp_ssh_key_id
                )
            _apply_mirror_source_strategy(existing_rclone_storage, repository)

        if passphrase_changed:
            # A changed path was opened with the new passphrase above. An
            # agent runs Borg itself, so its repositories take the value as
            # given, like an agent import. Verified before the first
            # statement of this update is sent, so that the wait for Borg
            # holds no write lock on the database.
            if not path_changed:
                if repository_executor_type(repository) != "agent":
                    await _verify_updated_passphrase(
                        repository, db, repo_data.passphrase
                    )
                repository.passphrase = repo_data.passphrase
            logger.info(
                "Repository passphrase updated",
                repo_id=repo_id,
                user=current_user.username,
            )

        if reopen_history:
            # On the server the history stage exists again: the archives an
            # agent left `skipped` go back to `pending` with a fresh retry
            # budget, and so does a `failed` one the agent's listing had not
            # marked yet (the same rule either way, not one that depends on
            # whether a listing ran in between), in the same transaction as
            # the executor change, so neither is stored without the other. A
            # mode that excludes the
            # history stage keeps them `pending`, which is what every archive
            # of such a repository reads as; a later return to `full` catches
            # them up (spec 6.8).
            db.query(Archive).filter(
                Archive.repository_id == repository.id,
                Archive.history_state.in_(("skipped", "failed")),
            ).update(
                {Archive.history_state: "pending", Archive.history_attempts: 0},
                synchronize_session=False,
            )

        repository.updated_at = datetime.utcnow()
        if not was_system and (
            path_changed
            or passphrase_changed
            or repository.connection_id != old_connection_id
        ):
            # An admin may have made it This machine's own while this request
            # waited for Borg: the plan excludes the location it had then.
            # Flushed first, so nothing can change the role before the commit.
            db.flush()
            _refuse_if_adopted(db, repo_id)
        db.commit()

        if repo_data.index_mode is not None:
            await _apply_index_mode_change(db, repository, changed=index_mode_changed)

        if (
            reopen_history
            and indexes_history(index_mode_of(repository))
            # a mode change to `full` in the same update queued its own
            # forced catch-up run just above; a second one would only
            # re-diff every archive
            and not (repo_data.index_mode is not None and index_mode_changed)
        ):
            # An index run for the reopened archives now rather than at the
            # hourly tick. Forced past the in-flight check: a listing the
            # agent's chain still has queued carries no history stage and
            # would not reach them. Best effort, like the mode catch-up.
            try:
                enqueue_reconcile_run(db, repository.id, force=True)
            except Exception as e:
                db.rollback()
                logger.error(
                    "Failed to queue the history index after the executor change",
                    repo_id=repository.id,
                    error=str(e),
                )
        if sync_cloud_mirror_after_update:
            try:
                _queue_initial_cloud_mirror_sync(db, repository)
            except Exception as e:
                db.rollback()
                logger.error(
                    "Failed to queue initial cloud mirror sync after repository update",
                    repo_id=repository.id,
                    repo_name=repository.name,
                    error=str(e),
                )

        logger.info("Repository updated", repo_id=repo_id, user=current_user.username)

        # Publish full MQTT state from DB after repository changes.
        try:
            mqtt_service.sync_state_with_db(db, reason="repository update")
            logger.info("Synced repositories with MQTT after update", repo_id=repo_id)
        except Exception as e:
            logger.warning(
                "Failed to sync repositories with MQTT after update",
                repo_id=repo_id,
                error=str(e),
            )

        return {"success": True, "message": "backend.success.repo.repositoryUpdated"}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        logger.error("Failed to update repository", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToUpdateRepository"},
        )


@router.delete("/{repo_id}")
async def delete_repository(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    confirm_system: bool = False,
):
    """Delete repository (admin only)"""
    require_any_role(
        current_user, "admin", detail_key="backend.errors.repo.adminAccessRequired"
    )
    try:
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repository, "operator")
        require_system_delete_confirmed(repository.system_role, confirm_system)

        # CRITICAL: Clean up all foreign key references before deleting repository
        # Some tables don't have CASCADE delete, so we must manually handle them

        from app.database.models import (
            RepositoryScript,
            ScheduledJob,
            ScheduledJobRepository,
            ScriptExecution,
        )

        # 3. Handle scheduled jobs
        # Set ScheduledJob.repository_id to NULL (for single-repo schedules)
        scheduled_jobs = (
            db.query(ScheduledJob).filter(ScheduledJob.repository_id == repo_id).all()
        )
        for job in scheduled_jobs:
            job.repository_id = None
        if scheduled_jobs:
            logger.info(
                "Unlinked scheduled jobs", repo_id=repo_id, count=len(scheduled_jobs)
            )

        # Delete junction table entries (this has CASCADE but delete manually to be safe)
        junction_entries = (
            db.query(ScheduledJobRepository)
            .filter(ScheduledJobRepository.repository_id == repo_id)
            .all()
        )
        for entry in junction_entries:
            db.delete(entry)
        if junction_entries:
            logger.info(
                "Deleted schedule-repository links",
                repo_id=repo_id,
                count=len(junction_entries),
            )

        # 4. Delete script associations (has CASCADE but delete manually to be explicit)
        script_associations = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.repository_id == repo_id)
            .all()
        )
        for assoc in script_associations:
            db.delete(assoc)
        if script_associations:
            logger.info(
                "Deleted script associations",
                repo_id=repo_id,
                count=len(script_associations),
            )

        # 5. Null out script execution references (repository_id is nullable, preserve history)
        script_exec_count = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.repository_id == repo_id)
            .update({"repository_id": None}, synchronize_session=False)
        )
        if script_exec_count:
            logger.info(
                "Unlinked script executions", repo_id=repo_id, count=script_exec_count
            )

        # 6. Finally, delete the repository itself
        db.delete(repository)
        db.commit()

        logger.info("Repository deleted", repo_id=repo_id, user=current_user.username)

        # Queue + publish MQTT cleanup for deleted repository
        try:
            mqtt_service.queue_deleted_repository_cleanup(db, repo_id)
            mqtt_service.sync_state_with_db(db, reason="repository deletion")
            logger.info("Queued MQTT cleanup for deleted repository", repo_id=repo_id)
        except Exception as e:
            logger.warning(
                "Failed to queue/publish MQTT cleanup for deleted repository",
                repo_id=repo_id,
                error=str(e),
            )

        return {"success": True, "message": "backend.success.repo.repositoryDeleted"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to delete repository", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToDeleteRepository"},
        )


@router.post("/{repo_id}/permanent-delete")
async def permanently_delete_repository(
    repo_id: int,
    request: RepositoryPermanentDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    confirm_system: bool = False,
):
    """Delete a local repository directory, then remove the Borg UI record."""
    require_any_role(
        current_user, "admin", detail_key="backend.errors.repo.adminAccessRequired"
    )
    try:
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repository, "operator")
        require_system_delete_confirmed(repository.system_role, confirm_system)

        if not request.understood or request.confirmation_phrase != repository.name:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.repo.permanentDeleteConfirmationMismatch"
                },
            )

        repository_wipe_service._ensure_no_conflicting_operations(db, repository)
        target = _permanent_delete_target(repository)

        # rmtree can delete a mounted repository's contents before failing to
        # remove its mount root. Refuse before touching any files, including
        # when a bind mount or nested mount is present, or when the mount
        # table cannot be read to prove there is none.
        mounted = fs.mount_points_at_or_under(str(target))
        if mounted is None or mounted:
            raise HTTPException(
                status_code=409,
                detail={
                    "key": "backend.errors.repo.permanentDeleteUnsafePath",
                    "message": (
                        "Cannot verify active mounts; repository files were not removed."
                        if mounted is None
                        else "A filesystem is mounted at or inside this repository; "
                        "repository files were not removed."
                    ),
                },
            )

        try:
            if not fs.remove_tree_without_crossing_mounts(str(target)):
                raise OSError(
                    "Repository removal was refused or could not be completed"
                )
        except OSError as exc:
            logger.error(
                "Failed to remove repository files",
                repo_id=repo_id,
                path=repository.path,
                error=str(exc),
            )
            raise HTTPException(
                status_code=500,
                detail={
                    "key": "backend.errors.repo.failedToRemoveRepositoryFiles",
                    "params": {"path": repository.path},
                },
            ) from exc

        # The outer route already required confirm_system for system repositories.
        await delete_repository(repo_id, current_user, db, confirm_system=True)
        logger.info(
            "Repository permanently deleted",
            repo_id=repo_id,
            path=str(target),
            user=current_user.username,
        )
        return {
            "success": True,
            "message": "backend.success.repo.repositoryPermanentlyDeleted",
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error("Failed to permanently delete repository", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToPermanentlyDeleteRepository"},
        )


@router.post("/{repo_id}/check")
@ends_read_on_return
def check_repository(
    repo_id: int,
    request: dict = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start a background check job for repository integrity"""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )

        # Extract max_duration from request body (default to 3600)
        max_duration = request.get("max_duration", 3600) if request else 3600
        check_extra_flags = (
            _normalize_check_flags(
                request.get("check_extra_flags"), borg_major(repository)
            )
            if request
            else None
        )
        try:
            validate_check_flags_for_max_duration(check_extra_flags, max_duration)
        except CheckFlagConflictError as exc:
            _raise_check_flag_conflict(exc)

        # The agent branch is gone: BorgRouter.check() already routes an agent
        # repository to its node and waits, so the executor covers all three
        # worlds (spec section 13 phase 5).
        check_job = start_maintenance(
            db,
            repository,
            "check",
            trigger="manual",
            params={
                "max_duration": max_duration,
                "extra_flags": check_extra_flags,
                "scheduled_check": False,
            },
            user_id=current_user.id,
            duplicate_error_key="backend.errors.repo.checkAlreadyRunning",
        )

        logger.info(
            "Check operation queued",
            operation_id=check_job.id,
            repository_id=repo_id,
            user=current_user.username,
        )

        return {
            "job_id": check_job.id,
            "status": "pending",
            "message": "backend.success.repo.checkJobStarted",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to start check job", error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToStartCheck"}
        )


@router.post("/{repo_id}/restore-check")
@ends_read_on_return
def restore_check_repository(
    repo_id: int,
    request: dict = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start a background restore verification job using the latest archive."""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )
        probe_paths, full_archive = _resolve_restore_check_targets(
            request=request,
            repository=repository,
        )
        _ensure_restore_check_mode_allowed(
            repository=repository,
            probe_paths=probe_paths,
            full_archive=full_archive,
        )
        is_canary_mode = _is_restore_check_canary_mode(
            probe_paths=probe_paths, full_archive=full_archive
        )
        if is_canary_mode:
            repository.restore_check_canary_enabled = True
            repository.restore_check_paths = json.dumps([])
            repository.restore_check_full_archive = False

        restore_check_job = start_maintenance(
            db,
            repository,
            "restore_check",
            trigger="manual",
            params={
                "probe_paths": json.dumps(probe_paths),
                "full_archive": full_archive,
                "scheduled_restore_check": False,
            },
            user_id=current_user.id,
            duplicate_error_key="backend.errors.repo.restoreCheckAlreadyRunning",
        )

        logger.info(
            "Restore check operation queued",
            operation_id=restore_check_job.id,
            repository_id=repo_id,
            user=current_user.username,
        )

        return {
            "job_id": restore_check_job.id,
            "status": "pending",
            "message": "backend.success.repo.restoreCheckJobStarted",
        }
    except HTTPException:
        raise
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.invalidRestoreCheckPaths"},
        )
    except Exception as e:
        logger.error("Failed to start restore check job", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToStartRestoreCheck"},
        )


@router.post("/{repo_id}/compact")
@ends_read_on_return
def compact_repository(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start a background compact job to free space"""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )

        compact_job = start_maintenance(
            db,
            repository,
            "compact",
            trigger="manual",
            params={"scheduled_compact": False},
            user_id=current_user.id,
            duplicate_error_key="backend.errors.repo.compactAlreadyRunning",
        )

        logger.info(
            "Compact operation queued",
            operation_id=compact_job.id,
            repository_id=repo_id,
            user=current_user.username,
        )

        return {
            "job_id": compact_job.id,
            "status": "pending",
            "message": "backend.success.repo.compactJobStarted",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to start compact job", error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToStartCompact"}
        )


@router.post("/{repo_id}/prune")
async def prune_repository(
    repo_id: int,
    request: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start a background prune job to remove old archives based on retention policy"""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )

        # Extract retention policy from request
        keep_hourly = request.get("keep_hourly", 0)
        keep_daily = request.get("keep_daily", 7)
        keep_weekly = request.get("keep_weekly", 4)
        keep_monthly = request.get("keep_monthly", 6)
        keep_quarterly = request.get("keep_quarterly", 0)
        keep_yearly = request.get("keep_yearly", 1)
        keep_within = _normalize_prune_keep_within(request.get("keep_within"))
        dry_run = request.get("dry_run", False)

        if not dry_run:
            prune_job = start_maintenance(
                db,
                repository,
                "prune",
                trigger="manual",
                params={
                    "keep_hourly": keep_hourly,
                    "keep_daily": keep_daily,
                    "keep_weekly": keep_weekly,
                    "keep_monthly": keep_monthly,
                    "keep_quarterly": keep_quarterly,
                    "keep_yearly": keep_yearly,
                    "keep_within": keep_within,
                    "scheduled_prune": False,
                },
                user_id=current_user.id,
                duplicate_error_key="backend.errors.repo.pruneAlreadyRunning",
            )
            logger.info(
                "Prune operation queued",
                operation_id=prune_job.id,
                repository_id=repo_id,
                user=current_user.username,
            )
            return {
                "job_id": prune_job.id,
                "status": "pending",
                "message": "backend.success.repo.pruneJobStarted",
            }

        from app.services.prune_preview import Retention, run_prune_dry_run

        prune_job, stdout_output = await run_prune_dry_run(
            db,
            repository,
            Retention(
                keep_hourly=keep_hourly,
                keep_daily=keep_daily,
                keep_weekly=keep_weekly,
                keep_monthly=keep_monthly,
                keep_quarterly=keep_quarterly,
                keep_yearly=keep_yearly,
                keep_within=keep_within,
            ),
            user_id=current_user.id,
        )
        logger.info(
            "Prune dry run finished",
            job_id=prune_job.id,
            repository_id=repo_id,
            user=current_user.username,
        )
        return {
            "job_id": prune_job.id,
            "status": prune_job.status,
            "dry_run": True,
            "prune_result": {
                "success": prune_job.status == "completed",
                "stdout": stdout_output,
                "stderr": prune_job.error_message or "",
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to start prune job", error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToStartPrune"}
        )


@router.post("/{repo_id}/wipe-preview")
async def preview_repository_wipe(
    repo_id: int,
    request: RepositoryWipePreviewRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a guarded dry-run preview for wiping repository archives."""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )
        return await repository_wipe_service.create_preview(
            db,
            repository,
            current_user,
            run_compact=request.run_compact,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to generate repository wipe preview", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToPreviewWipe"},
        )


@router.post("/{repo_id}/wipe")
async def execute_repository_wipe(
    repo_id: int,
    request: RepositoryWipeExecuteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Validate the preview and start repository contents wipe execution."""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )
        job = await repository_wipe_service.start_execution(
            db,
            repository,
            current_user,
            preview_id=request.preview_id,
            preview_fingerprint=request.preview_fingerprint,
            confirmation_phrase=request.confirmation_phrase,
            understood=request.understood,
            run_compact=request.run_compact,
        )
        # The runner dispatches it (spec 7.1); nothing is spawned here.
        return repository_wipe_service.serialize_job(job)
    except WipeArchiveSetChanged:
        raise HTTPException(
            status_code=409,
            detail={"key": "backend.errors.repo.wipePreviewStale"},
        )
    except WipeValidationError as e:
        raise HTTPException(status_code=e.status_code, detail={"key": e.detail_key})
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to start repository wipe", error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToStartWipe"}
        )


@router.get("/{repo_id}/wipe-jobs/{job_id}")
def get_repository_wipe_job(
    repo_id: int,
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get repository wipe job status and logs."""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )
        job = repository_wipe_service.resolve_job_or_preview(db, repository, job_id)
        if not job or job.repository_id != repository.id:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.wipeJobNotFound"},
            )
        return repository_wipe_service.serialize_job(
            job,
            include_preview=True,
            include_logs=True,
            log_save_policy=get_log_save_policy(db),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get repository wipe job", error=str(e), job_id=job_id)
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetWipeJob"}
        )


@router.post("/{repo_id}/wipe-jobs/{job_id}/cancel")
async def cancel_repository_wipe_preview(
    repo_id: int,
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record cancellation for a previewed or queued wipe job."""
    try:
        repository = get_repository_with_access(
            db, current_user, repo_id, required_role="operator"
        )
        return repository_wipe_service.cancel_preview(
            db,
            repository,
            current_user,
            job_id=job_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to cancel repository wipe preview", error=str(e), job_id=job_id
        )
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToCancelWipe"},
        )


@router.get("/{repo_id}/stats")
async def get_repository_statistics(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get repository statistics"""
    try:
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repository, "viewer")

        # Check system-wide bypass_lock_on_list setting
        from app.database.models import SystemSettings

        system_settings = db.query(SystemSettings).first()
        use_bypass_lock = repository.bypass_lock or (
            system_settings and system_settings.bypass_lock_on_list
        )

        # Get detailed statistics
        stats = await get_repository_stats(repository, db, bypass_lock=use_bypass_lock)

        return {"success": True, "stats": stats}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get repository statistics", error=str(e))
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetStatistics"}
        )


async def verify_existing_repository(
    path: str,
    passphrase: str = None,
    ssh_key_id: int = None,
    remote_path: str = None,
    bypass_lock: bool = False,
    borg_version: int = 1,
) -> Dict[str, Any]:
    """Verify an existing Borg repository by running borg info"""
    try:
        logger.info(
            "Verifying existing repository",
            path=path,
            has_passphrase=bool(passphrase),
            bypass_lock=bypass_lock,
        )
        repo_for_routing = SimpleNamespace(
            path=path,
            passphrase=passphrase,
            remote_path=remote_path,
            borg_version=borg_version,
            bypass_lock=bypass_lock,
        )
        return await BorgRouter(repo_for_routing).verify_repository(
            ssh_key_id=ssh_key_id,
            timeout=get_operation_timeouts()["info_timeout"],
        )
    except Exception as e:
        logger.error("Failed to verify repository", path=path, error=str(e))
        return {"success": False, "error": str(e)}


async def initialize_borg_repository(
    path: str,
    encryption: str,
    passphrase: str = None,
    ssh_key_id: int = None,
    remote_path: str = None,
    borg_version: int = 1,
) -> Dict[str, Any]:
    """Initialize a new Borg repository"""
    logger.info(
        "Starting repository initialization",
        path=path,
        encryption=encryption,
        has_passphrase=bool(passphrase),
        ssh_key_id=ssh_key_id,
        remote_path=remote_path,
        borg_version=borg_version,
    )
    repo_for_routing = SimpleNamespace(
        path=path,
        encryption=encryption,
        passphrase=passphrase,
        remote_path=remote_path,
        borg_version=borg_version,
    )
    result = await BorgRouter(repo_for_routing).initialize_repository(
        ssh_key_id=ssh_key_id,
        init_timeout=get_operation_timeouts()["init_timeout"],
    )
    if result.get("success"):
        result.setdefault("message", "backend.success.repo.repositoryInitialized")
        result.setdefault("already_existed", False)
    elif is_repository_exists_failure(result):
        return {
            "success": True,
            "message": "backend.success.repo.repositoryAlreadyExists",
            "already_existed": True,
        }
    return result


@router.get("/{repo_id}/archives/live")
async def list_repository_archives(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List archives straight from borg. The database-backed list is
    `GET /{repo_id}/archives` in `app/api/archive_index.py`; this route
    stays for the Archives page until phase 4.

    A server repository is listed by Borg: the request holds no pooled
    connection while it waits for its turn on the repository or for Borg,
    and reads in threads meanwhile, never waiting for a connection on the
    event loop."""

    def prepare():
        repository = _load_repository_with_access(repo_id, current_user, db, "viewer")
        if is_agent_executor(repository):
            # As before: its job is queued and awaited through the session.
            return repository, None
        use_bypass_lock, source = _resolve_bypass_lock(
            repository, db, "bypass_lock_on_list"
        )
        router = BorgRouter(repository)
        cmd = router.build_repo_list_command(repository.path)
        options = list(
            router.remote_command_options(effective_repository_remote_path(repository))
        )
        # BorgRouter returns a Borg 2 command for a Borg 2 repository, and Borg 2
        # has no --bypass-lock (see app/core/borg2.py), so the flag goes on only
        # where it exists.
        if use_bypass_lock and not router.is_v2:
            options.append("--bypass-lock")
        # Options must precede "--": Borg reads anything after it as an operand.
        boundary = cmd.index("--") if "--" in cmd else len(cmd)
        cmd[boundary:boundary] = options
        timeout = get_operation_timeouts(db)["list_timeout"]
        end_read_loaded(db, repository)
        return repository, (cmd, timeout, use_bypass_lock, source)

    async def _operation():
        repository, command = await run_off_loop(prepare)
        if command is None:
            agent_job = queue_agent_repository_operation_job(
                db,
                repository,
                job_kind="repository.list_archives",
            )
            await dispatch_agent_job_best_effort(db, agent_job, repository_id=repo_id)
            result = await wait_for_agent_repository_operation_job(
                db,
                agent_job.id,
                timeout_seconds=get_operation_timeouts(db)["list_timeout"],
            )
            archives_data = _parse_agent_json_result(result)
            archives = archives_data.get("archives", [])
            archives = _normalize_archive_listing_times(
                archives, timezone_name=agent_timezone_for_repository(db, repository)
            )
            archives = enrich_archives_with_backup_metadata(archives, repository, db)
            logger.info(
                "Agent repository archives listed successfully",
                repo_id=repo_id,
                agent_job_id=agent_job.id,
                count=len(archives),
            )
            return {
                "success": True,
                "archives": archives,
                "repository": {
                    "id": repository.id,
                    "name": repository.name,
                    "path": repository.path,
                },
            }

        cmd, timeout, use_bypass_lock, source = command
        stdout = await _run_repository_command_with_retries(
            repository,
            db,
            repo_id=repo_id,
            cmd=cmd,
            timeout=timeout,
            bypass_lock=use_bypass_lock,
            source=source,
            command_label="Executing borg list command",
            ssh_log_message="Using SSH key for archive list",
            failure_key="backend.errors.repo.failedToListArchives",
        )

        # Parse JSON output
        try:
            archives_data = json.loads(stdout.decode())
            archives = archives_data.get("archives", [])
            # The listing ran under TZ=UTC (_run_repository_command).
            archives = _normalize_archive_listing_times(archives, timezone_name="UTC")
            archives = await run_transaction_off_loop(
                db,
                enrich_archives_with_backup_metadata,
                archives,
                repository,
                db,
                keep=(repository,),
            )

            logger.info(
                "Archives listed successfully", repo_id=repo_id, count=len(archives)
            )

            return {
                "success": True,
                "archives": archives,
                "repository": {
                    "id": repository.id,
                    "name": repository.name,
                    "path": repository.path,
                },
            }
        except json.JSONDecodeError as e:
            logger.error("Failed to parse borg list output", error=str(e))
            raise HTTPException(
                status_code=500,
                detail={"key": "backend.errors.repo.failedParseArchiveList"},
            )

    # The wait for the repository's turn holds no connection.
    end_read_keeping_loaded(db, current_user)
    return await run_serialized_repository_command(repo_id, _operation)


@router.get("/{repo_id}/info")
async def get_repository_info(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get detailed repository information using borg info

    As the live archive list above: no pooled connection is held while the
    request waits for its turn on the repository or for Borg."""

    def prepare():
        repository = _load_repository_with_access(repo_id, current_user, db, "viewer")
        if is_agent_executor(repository):
            # As before: its job is queued and awaited through the session.
            return repository, None
        use_bypass_lock, source = _resolve_bypass_lock(
            repository, db, "bypass_lock_on_info"
        )
        router = BorgRouter(repository)
        cmd = router.build_repo_info_command(repository.path)
        cmd.extend(
            router.remote_command_options(effective_repository_remote_path(repository))
        )
        # BorgRouter returns a Borg 2 command for a Borg 2 repository, and Borg 2
        # has no --bypass-lock (see app/core/borg2.py), so the flag goes on only
        # where it exists.
        if use_bypass_lock and not router.is_v2:
            cmd.append("--bypass-lock")
        timeout = get_operation_timeouts(db)["info_timeout"]
        end_read_loaded(db, repository)
        return repository, (cmd, timeout, use_bypass_lock, source)

    async def _operation():
        repository, command = await run_off_loop(prepare)
        if command is None:
            agent_job = queue_agent_repository_operation_job(
                db,
                repository,
                job_kind="repository.info",
            )
            await dispatch_agent_job_best_effort(db, agent_job, repository_id=repo_id)
            result = await wait_for_agent_repository_operation_job(
                db,
                agent_job.id,
                timeout_seconds=get_operation_timeouts(db)["info_timeout"],
            )
            info_data = normalize_repo_info_encryption(_parse_agent_json_result(result))

            # The dialog's stats panel (the Borg 2 view in particular) is driven
            # by `archives`. Borg 2 `info --json` already carries the archive list
            # *with* per-archive stats (original_size, nfiles), so surface it —
            # otherwise the panel shows a false "no backups yet". Borg 1 repo-info
            # has no archives (its panel reads cache.stats instead), yielding [].
            archives = info_data.get("archives")
            archives = archives if isinstance(archives, list) else []

            logger.info(
                "Agent repository info retrieved successfully",
                repo_id=repo_id,
                agent_job_id=agent_job.id,
                archive_count=len(archives),
            )
            # The card renders the stored columns; sync them from the list just
            # fetched (Borg 2 only — the helper guards), or the dialog shows a
            # count the card contradicts.
            sync_archive_stats_from_info(repository, info_data, db)
            return {
                "success": True,
                "info": {
                    "repository": info_data.get("repository", {}),
                    "cache": info_data.get("cache", {}),
                    "encryption": info_data.get("encryption", {}),
                    "archives": archives,
                },
                "raw_output": info_data,
            }

        cmd, timeout, use_bypass_lock, source = command
        stdout = await _run_repository_command_with_retries(
            repository,
            db,
            repo_id=repo_id,
            cmd=cmd,
            timeout=timeout,
            bypass_lock=use_bypass_lock,
            source=source,
            command_label="Executing borg info command",
            ssh_log_message="Using SSH key for repository info",
            failure_key="backend.errors.repo.failedToGetRepositoryInfo",
        )

        # Parse JSON output
        try:
            info_data = normalize_repo_info_encryption(json.loads(stdout.decode()))

            # Extract relevant information
            repository_info = info_data.get("repository", {})
            cache_info = info_data.get("cache", {})
            encryption_info = info_data.get("encryption", {})

            logger.info("Repository info retrieved successfully", repo_id=repo_id)

            # Same sync as the agent branch above: the card renders the stored
            # columns (Borg 2 only — the helper guards).
            await run_transaction_off_loop(
                db, sync_archive_stats_from_info, repository, info_data, db
            )

            return {
                "success": True,
                "info": {
                    "repository": repository_info,
                    "cache": cache_info,
                    "encryption": encryption_info,
                },
                "raw_output": info_data,
            }
        except HTTPException:
            raise
        except json.JSONDecodeError as e:
            logger.error("Failed to parse borg info output", error=str(e))
            raise HTTPException(
                status_code=500,
                detail={"key": "backend.errors.repo.failedParseRepositoryInfo"},
            )
        except Exception as e:
            logger.error("Failed to get repository info", error=str(e))
            reason = bounded_operation_diagnostic(str(e) or type(e).__name__)
            raise HTTPException(
                status_code=500,
                detail={
                    "key": "backend.errors.repo.failedToGetRepositoryInfo",
                    "message": reason,
                    "params": {"error": reason},
                },
            )

    # The wait for the repository's turn holds no connection.
    end_read_keeping_loaded(db, current_user)
    return await run_serialized_repository_command(repo_id, _operation)


@router.post("/{repo_id}/break-lock")
async def break_repository_lock(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Break a stale lock on a repository (user-initiated)"""
    try:
        repository = _load_repository_with_access(repo_id, current_user, db, "operator")
        settings = db.query(SystemSettings).first()
        if settings and not settings.lock_breaking_enabled:
            raise HTTPException(
                status_code=403,
                detail={"key": "backend.errors.repo.lockBreakingDisabled"},
            )

        logger.warning(
            "User requested lock break", repo_id=repo_id, user=current_user.username
        )

        # Break the lock using borg break-lock
        env, temp_key_file = _prepare_repository_borg_env(repository, db)
        try:
            router = BorgRouter(repository)
            # The request holds no pooled connection while Borg, or the
            # repository's agent, breaks the lock.
            router.remote_path()
            end_read_loaded(db, repository, current_user)
            result = await router.break_lock(env=env)
        finally:
            cleanup_temp_key_file(temp_key_file)

        if result.get("success"):
            logger.info(
                "Successfully broke repository lock",
                repo_id=repo_id,
                user=current_user.username,
            )
            return {"success": True, "message": "backend.success.repo.lockBroken"}
        else:
            error_msg = _borg_result_error(result, for_display=False) or "Unknown error"
            logger.error("Failed to break lock", repo_id=repo_id, error=error_msg)
            reason = bounded_operation_diagnostic(error_msg)
            raise HTTPException(
                status_code=repository_failure_status(result),
                detail={
                    "key": "backend.errors.repo.failedToBreakLock",
                    "message": reason,
                    "params": {"error": reason},
                },
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error breaking repository lock", repo_id=repo_id, error=str(e))
        reason = bounded_operation_diagnostic(str(e) or type(e).__name__)
        raise HTTPException(
            status_code=repository_failure_status({"error": str(e)}),
            detail={
                "key": "backend.errors.repo.failedToBreakLock",
                "message": reason,
                "params": {"error": reason},
            },
        )


def _stats_last_modified(
    db: Session, repository: Repository, reported: Optional[datetime]
) -> Optional[datetime]:
    """Borg 1's `last_modified` as the info call just reported it, else the
    stored column; for Borg 2, which reports none, the last write the
    storage summary derives (#1262)."""
    if is_borg2(repository):
        summary = _storage_summary_or_none(db, repository)
        return summary.last_modified if summary else None
    return reported or repository.borg_last_modified


async def get_repository_stats(
    repository: Repository, db: Session, bypass_lock: bool = False
) -> Dict[str, Any]:
    """Get repository statistics

    A server repository's statistics come from Borg. The session's read ends
    before Borg runs, so the request holds no pooled connection meanwhile,
    and what is read afterwards is read in a thread: on the event loop, a
    wait for a connection would hold every request. `repository` stays
    loaded throughout."""
    if is_agent_executor(repository):
        return {
            "total_size": repository.total_size or "Unknown",
            "compressed_size": "Unknown",
            "deduplicated_size": "Unknown",
            "archive_count": repository.archive_count or 0,
            "last_modified": format_datetime(
                _stats_last_modified(db, repository, None)
            ),
            "total_size_source": repository.total_size_source,
            "encryption": repository.encryption or "Unknown",
            "executor": "agent",
        }

    temp_key_file = None
    try:
        env, temp_key_file = _prepare_repository_borg_env(
            repository, db, lock_wait=REQUEST_LOCK_WAIT
        )

        router = BorgRouter(repository)
        cmd = router.build_repo_info_command(repository.path)
        cmd.extend(
            router.remote_command_options(router.remote_path(), bypass_lock=bypass_lock)
        )
        # machine-parsed: render timestamps in UTC (Borg 1 prints them naive)
        info_env = dict(env or {})
        info_env["TZ"] = "UTC"
        end_read_loaded(db, repository)
        info_result = await borg._execute_command(cmd, env=info_env)

        if not info_result["success"]:
            return {
                "error": "Failed to get repository info",
                "details": info_result["stderr"],
            }

        # The info call just made carries Borg 1's own last_modified.
        reported = None
        try:
            payload = json.loads(info_result.get("stdout") or "{}")
            reported = _parse_borg_archive_time(
                (payload.get("repository") or {}).get("last_modified"),
                timezone_name="UTC",
            )
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
        last_modified = await run_transaction_off_loop(
            db, _stats_last_modified, db, repository, reported, keep=(repository,)
        )

        # Parse repository info (basic implementation)
        # In a real implementation, you would parse the borg info output
        stats = {
            "total_size": "Unknown",
            "compressed_size": "Unknown",
            "deduplicated_size": "Unknown",
            "archive_count": 0,
            "last_modified": format_datetime(last_modified),
            "total_size_source": repository.total_size_source,
            "encryption": "Unknown",
        }

        # Try to get archive count
        archives_data = await router.list_archives(env=env)
        if archives_data is not None:
            try:
                if archives_data:
                    stats["archive_count"] = len(archives_data)
            except:
                pass

        return stats
    except Exception as e:
        logger.error("Failed to get repository stats", error=str(e))
        return {"error": str(e)}
    finally:
        if temp_key_file and os.path.exists(temp_key_file):
            try:
                os.unlink(temp_key_file)
            except Exception:
                pass


# Check job endpoints
@router.get("/check-jobs/{job_id}")
def get_check_job_status(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get status of a check job"""
    try:
        job, _ = get_maintenance_job_with_repository(
            db,
            current_user,
            "check",
            job_id,
            not_found_key="backend.errors.repo.checkJobNotFound",
        )
        return serialize_job_status(
            job,
            include_progress=True,
            include_logs=True,
            log_save_policy=get_log_save_policy(db),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get check job status", error=str(e), job_id=job_id)
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetJobStatus"}
        )


@router.get("/{repo_id}/check-jobs")
def get_repository_check_jobs(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = 10,
    scheduled_only: bool = False,
):
    """Get recent check jobs for a repository"""
    try:
        jobs = get_repository_maintenance_jobs(
            db, current_user, repo_id, "check", limit=limit
        )
        if scheduled_only:
            jobs = [job for job in jobs if bool(getattr(job, "scheduled_check", False))]
        log_save_policy = get_log_save_policy(db)
        return {
            "jobs": [
                {
                    **serialize_job_summary(
                        job,
                        include_progress=True,
                        include_has_logs=True,
                        log_save_policy=log_save_policy,
                    ),
                    "scheduled_check": bool(getattr(job, "scheduled_check", False)),
                }
                for job in jobs
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get check jobs", error=str(e), repository_id=repo_id)
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetCheckJobs"}
        )


@router.get("/restore-check-jobs/{job_id}")
def get_restore_check_job_status(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get status of a restore verification job."""
    try:
        job, _ = get_maintenance_job_with_repository(
            db,
            current_user,
            "restore_check",
            job_id,
            not_found_key="backend.errors.repo.restoreCheckJobNotFound",
        )
        payload = serialize_job_status(
            job,
            include_progress=True,
            include_logs=True,
            include_has_logs=True,
            log_save_policy=get_log_save_policy(db),
        )
        probe_paths = json.loads(job.probe_paths) if job.probe_paths else []
        payload["archive_name"] = job.archive_name
        payload["probe_paths"] = probe_paths
        payload["full_archive"] = bool(job.full_archive)
        payload["mode"] = _get_restore_check_mode(
            probe_paths=probe_paths,
            full_archive=bool(job.full_archive),
        )
        return payload
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to get restore check job status", error=str(e), job_id=job_id
        )
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetJobStatus"}
        )


@router.get("/{repo_id}/restore-check-jobs")
def get_repository_restore_check_jobs(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = 10,
):
    """Get recent restore verification jobs for a repository."""
    from app.services.restore_check_coverage import ran_on_fields

    try:
        jobs = get_repository_maintenance_jobs(
            db, current_user, repo_id, "restore_check", limit=limit
        )
        log_save_policy = get_log_save_policy(db)
        return {
            "jobs": [
                (
                    lambda probe_paths: {
                        **serialize_job_summary(
                            job,
                            include_progress=True,
                            include_has_logs=True,
                            log_save_policy=log_save_policy,
                        ),
                        "archive_name": job.archive_name,
                        "probe_paths": probe_paths,
                        "full_archive": bool(job.full_archive),
                        "mode": _get_restore_check_mode(
                            probe_paths=probe_paths,
                            full_archive=bool(job.full_archive),
                        ),
                        **ran_on_fields(job.operation),
                    }
                )(json.loads(job.probe_paths) if job.probe_paths else [])
                for job in jobs
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to get restore check jobs", error=str(e), repository_id=repo_id
        )
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToGetRestoreCheckJobs"},
        )


# Compact job endpoints
@router.get("/compact-jobs/{job_id}")
def get_compact_job_status(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get status of a compact job"""
    try:
        job, _ = get_maintenance_job_with_repository(
            db,
            current_user,
            "compact",
            job_id,
            not_found_key="backend.errors.repo.compactJobNotFound",
        )
        return serialize_job_status(
            job,
            include_progress=True,
            include_logs=True,
            log_save_policy=get_log_save_policy(db),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get compact job status", error=str(e), job_id=job_id)
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetJobStatus"}
        )


@router.get("/{repo_id}/compact-jobs")
def get_repository_compact_jobs(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = 10,
):
    """Get recent compact jobs for a repository"""
    try:
        jobs = get_repository_maintenance_jobs(
            db, current_user, repo_id, "compact", limit=limit
        )
        log_save_policy = get_log_save_policy(db)
        return {
            "jobs": [
                serialize_job_summary(
                    job,
                    include_progress=True,
                    log_save_policy=log_save_policy,
                )
                for job in jobs
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get compact jobs", error=str(e), repository_id=repo_id)
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToGetCompactJobs"},
        )


@router.get("/prune-jobs/{job_id}")
def get_prune_job_status(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get status of a prune job"""
    try:
        job, _ = get_maintenance_job_with_repository(
            db,
            current_user,
            "prune",
            job_id,
            not_found_key="backend.errors.repo.pruneJobNotFound",
        )
        return serialize_job_status(
            job,
            include_logs=True,
            log_save_policy=get_log_save_policy(db),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get prune job status", error=str(e), job_id=job_id)
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetJobStatus"}
        )


@router.get("/{repo_id}/prune-jobs")
def get_repository_prune_jobs(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = 10,
):
    """Get recent prune jobs for a repository"""
    try:
        jobs = get_repository_maintenance_jobs(
            db, current_user, repo_id, "prune", limit=limit
        )
        log_save_policy = get_log_save_policy(db)
        return {
            "jobs": [
                serialize_job_summary(
                    job,
                    include_has_logs=True,
                    log_save_policy=log_save_policy,
                )
                for job in jobs
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get prune jobs", error=str(e), repository_id=repo_id)
        raise HTTPException(
            status_code=500, detail={"key": "backend.errors.repo.failedToGetPruneJobs"}
        )


# Helper endpoint to check if repository has running maintenance jobs
@router.get("/{repo_id}/running-jobs")
def get_running_jobs(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Check if repository has any running check, compact, or prune jobs"""
    try:
        repository = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repository:
            return _empty_running_jobs_response()
        _require_repository_access(db, current_user, repository, "viewer")
        # Force refresh from database to get latest values
        db.expire_all()

        # Phase 5 moved these four kinds to `operations`; nothing writes new
        # rows to their legacy tables any more. `active_maintenance_operation`
        # checks operations first and falls back to a legacy row a
        # pre-phase-5 install left active, so this stays accurate either way.
        def _job_or_legacy(kind: str):
            job = active_maintenance_operation(db, repo_id, kind)
            if isinstance(job, Operation):
                return MaintenanceJobFacade(db, job)
            return job

        check_job = _job_or_legacy("check")
        compact_job = _job_or_legacy("compact")
        prune_job = _job_or_legacy("prune")
        restore_check_job = _job_or_legacy("restore_check")

        # Phase 6 moved wipe to `operations` too; `active_wipe_operation`
        # checks that table first and falls back to a legacy row a pre-phase-6
        # install left active.
        wipe_operation = active_wipe_operation(db, repo_id)
        wipe_job = (
            WipeJobFacade(db, wipe_operation)
            if isinstance(wipe_operation, Operation)
            else wipe_operation
        )

        result = {
            "has_running_jobs": bool(
                check_job or compact_job or prune_job or restore_check_job or wipe_job
            ),
            "check_job": {
                "id": check_job.id,
                "status": check_job.status,
                "progress": check_job.progress,
                "progress_message": check_job.progress_message,
                "started_at": serialize_datetime(check_job.started_at),
            }
            if check_job
            else None,
            "compact_job": {
                "id": compact_job.id,
                "status": compact_job.status,
                "progress": compact_job.progress,
                "progress_message": compact_job.progress_message,
                "started_at": serialize_datetime(compact_job.started_at),
            }
            if compact_job
            else None,
            "prune_job": {
                "id": prune_job.id,
                "status": prune_job.status,
                "started_at": serialize_datetime(prune_job.started_at),
            }
            if prune_job
            else None,
            "restore_check_job": {
                "id": restore_check_job.id,
                "status": restore_check_job.status,
                "progress": restore_check_job.progress,
                "progress_message": restore_check_job.progress_message,
                "started_at": serialize_datetime(restore_check_job.started_at),
            }
            if restore_check_job
            else None,
            "wipe_job": {
                "id": wipe_job.id,
                "status": wipe_job.status,
                "phase": wipe_job.phase,
                "progress": wipe_job.progress,
                "progress_message": wipe_job.progress_message,
                "started_at": serialize_datetime(wipe_job.started_at),
            }
            if wipe_job
            else None,
        }

        logger.info("Running jobs API response", repository_id=repo_id, result=result)

        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get running jobs", error=str(e), repository_id=repo_id)
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToGetRunningJobs"},
        )


@router.put("/{repo_id}/check-schedule")
def update_check_schedule(
    repo_id: int,
    request: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update scheduled check configuration for repository"""
    try:
        repo = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repo:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repo, "operator")
        # Validate against the latest row: concurrent edits run in parallel.
        lock_repository_scope(db, repo)
        db.refresh(repo)

        # Update check schedule settings
        if "timezone" in request or "check_timezone" in request:
            try:
                repo.check_timezone = normalize_schedule_timezone(
                    request.get("timezone", request.get("check_timezone"))
                )
            except InvalidScheduleTimezone as e:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.schedule.invalidTimezone",
                        "params": {"error": str(e)},
                    },
                )

        cron_expression = request.get("cron_expression")
        if cron_expression is not None:
            # Set to None if empty string or "disabled"
            if not cron_expression or cron_expression.strip() == "":
                repo.check_cron_expression = None
                # Clearing the cron is "remove schedule" — also force toggle off
                # so the row reflects a clean removed state.
                repo.check_schedule_enabled = False
            else:
                # Validate cron expression
                try:
                    calculate_next_cron_run(
                        cron_expression,
                        schedule_timezone=repo.check_timezone
                        or DEFAULT_SCHEDULE_TIMEZONE,
                    )
                    repo.check_cron_expression = cron_expression
                except InvalidScheduleTimezone as e:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.schedule.invalidTimezone",
                            "params": {"error": str(e)},
                        },
                    )
                except Exception:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.repo.invalidCronExpression"},
                    )
                # Setting a cron implies the user wants it active. The toggle
                # request body can still override this by sending schedule_enabled
                # below.
                repo.check_schedule_enabled = True

        # Explicit toggle (independent of cron). Allows pause/resume without
        # losing the cron expression.
        schedule_enabled = request.get("schedule_enabled")
        if schedule_enabled is not None:
            repo.check_schedule_enabled = bool(schedule_enabled)

        max_duration = request.get("max_duration")
        if max_duration is not None:
            repo.check_max_duration = max_duration

        if "check_extra_flags" in request:
            repo.check_extra_flags = _normalize_check_flags(
                request.get("check_extra_flags"), borg_major(repo)
            )

        if repo.check_cron_expression and repo.check_schedule_enabled:
            try:
                validate_check_flags_for_max_duration(
                    repo.check_extra_flags, repo.check_max_duration
                )
            except CheckFlagConflictError as exc:
                _raise_check_flag_conflict(exc)

        notify_on_success = request.get("notify_on_success")
        if notify_on_success is not None:
            repo.notify_on_check_success = notify_on_success

        notify_on_failure = request.get("notify_on_failure")
        if notify_on_failure is not None:
            repo.notify_on_check_failure = notify_on_failure

        # Calculate next check time from cron expression
        if repo.check_cron_expression and repo.check_schedule_enabled:
            try:
                repo.next_scheduled_check = calculate_next_cron_run(
                    repo.check_cron_expression,
                    schedule_timezone=repo.check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
                )
            except Exception as e:
                logger.error(
                    "Failed to calculate next check time", error=str(e), repo_id=repo_id
                )
                repo.next_scheduled_check = None
        else:
            # Disabled - clear next scheduled check
            repo.next_scheduled_check = None

        db.commit()
        db.refresh(repo)

        logger.info(
            "Check schedule updated",
            repo_id=repo_id,
            cron_expression=repo.check_cron_expression,
            check_timezone=repo.check_timezone,
            next_check=repo.next_scheduled_check,
        )

        return {
            "success": True,
            "repository": {
                "id": repo.id,
                "name": repo.name,
                "check_cron_expression": repo.check_cron_expression,
                "check_schedule_enabled": bool(repo.check_schedule_enabled),
                "check_timezone": repo.check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
                "timezone": repo.check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
                "last_scheduled_check": serialize_datetime(repo.last_scheduled_check),
                "next_scheduled_check": serialize_datetime(repo.next_scheduled_check),
                "check_max_duration": repo.check_max_duration,
                "check_extra_flags": repo.check_extra_flags,
                "notify_on_check_success": repo.notify_on_check_success,
                "notify_on_check_failure": repo.notify_on_check_failure,
            },
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error("Failed to update check schedule", error=str(e), repo_id=repo_id)
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToUpdateCheckSchedule"},
        )


@router.put("/{repo_id}/restore-check-schedule")
def update_restore_check_schedule(
    repo_id: int,
    request: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update scheduled restore verification configuration for a repository."""
    try:
        repo = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repo:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repo, "operator")
        # Validate against the latest row: concurrent edits run in parallel.
        lock_repository_scope(db, repo)
        db.refresh(repo)

        if repo.mode == "observe":
            if "paths" in request:
                requested_paths = _normalize_restore_check_paths(request.get("paths"))
            else:
                requested_paths = _normalize_restore_check_paths(
                    json.loads(repo.restore_check_paths)
                    if repo.restore_check_paths
                    else []
                )
            requested_full_archive = (
                bool(request.get("full_archive"))
                if "full_archive" in request
                else bool(repo.restore_check_full_archive)
            )
            requested_cron_expression = request.get(
                "cron_expression", repo.restore_check_cron_expression
            )
            if requested_cron_expression and requested_cron_expression.strip():
                _ensure_restore_check_mode_allowed(
                    repository=repo,
                    probe_paths=requested_paths,
                    full_archive=requested_full_archive,
                )

        if "timezone" in request or "restore_check_timezone" in request:
            try:
                repo.restore_check_timezone = normalize_schedule_timezone(
                    request.get("timezone", request.get("restore_check_timezone"))
                )
            except InvalidScheduleTimezone as e:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.schedule.invalidTimezone",
                        "params": {"error": str(e)},
                    },
                )

        cron_expression = request.get("cron_expression")
        if cron_expression is not None:
            if not cron_expression or cron_expression.strip() == "":
                repo.restore_check_cron_expression = None
                repo.restore_check_schedule_enabled = False
            else:
                try:
                    calculate_next_cron_run(
                        cron_expression,
                        schedule_timezone=repo.restore_check_timezone
                        or DEFAULT_SCHEDULE_TIMEZONE,
                    )
                    repo.restore_check_cron_expression = cron_expression
                except InvalidScheduleTimezone as e:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.schedule.invalidTimezone",
                            "params": {"error": str(e)},
                        },
                    )
                except Exception:
                    raise HTTPException(
                        status_code=400,
                        detail={"key": "backend.errors.repo.invalidCronExpression"},
                    )
                repo.restore_check_schedule_enabled = True

        # Explicit toggle (independent of cron).
        schedule_enabled = request.get("schedule_enabled")
        if schedule_enabled is not None:
            repo.restore_check_schedule_enabled = bool(schedule_enabled)

        if "paths" in request:
            repo.restore_check_paths = json.dumps(
                _normalize_restore_check_paths(request.get("paths"))
            )

        full_archive = request.get("full_archive")
        if full_archive is not None:
            repo.restore_check_full_archive = bool(full_archive)

        restore_check_mode_changed = "paths" in request or full_archive is not None
        restore_check_paths = (
            json.loads(repo.restore_check_paths) if repo.restore_check_paths else []
        )
        restore_check_enabled = bool(repo.restore_check_cron_expression)
        if restore_check_enabled:
            _ensure_restore_check_mode_allowed(
                repository=repo,
                probe_paths=restore_check_paths,
                full_archive=bool(repo.restore_check_full_archive),
            )

        if cron_expression is not None and (
            not cron_expression or cron_expression.strip() == ""
        ):
            repo.restore_check_canary_enabled = False
        elif repo.mode == "observe":
            repo.restore_check_canary_enabled = False
        elif repo.restore_check_cron_expression and (
            cron_expression is not None or restore_check_mode_changed
        ):
            repo.restore_check_canary_enabled = _is_restore_check_canary_mode(
                probe_paths=restore_check_paths,
                full_archive=bool(repo.restore_check_full_archive),
            )

        notify_on_success = request.get("notify_on_success")
        if notify_on_success is not None:
            repo.notify_on_restore_check_success = notify_on_success

        notify_on_failure = request.get("notify_on_failure")
        if notify_on_failure is not None:
            repo.notify_on_restore_check_failure = notify_on_failure

        if repo.restore_check_cron_expression and repo.restore_check_schedule_enabled:
            try:
                repo.next_scheduled_restore_check = calculate_next_cron_run(
                    repo.restore_check_cron_expression,
                    schedule_timezone=repo.restore_check_timezone
                    or DEFAULT_SCHEDULE_TIMEZONE,
                )
            except Exception as e:
                logger.error(
                    "Failed to calculate next restore check time",
                    error=str(e),
                    repo_id=repo_id,
                )
                repo.next_scheduled_restore_check = None
        else:
            repo.next_scheduled_restore_check = None

        db.commit()
        db.refresh(repo)

        restore_check_paths = (
            json.loads(repo.restore_check_paths) if repo.restore_check_paths else []
        )

        return {
            "success": True,
            "repository": {
                "id": repo.id,
                "name": repo.name,
                "restore_check_cron_expression": repo.restore_check_cron_expression,
                "restore_check_schedule_enabled": bool(
                    repo.restore_check_schedule_enabled
                ),
                "restore_check_timezone": repo.restore_check_timezone
                or DEFAULT_SCHEDULE_TIMEZONE,
                "timezone": repo.restore_check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
                "restore_check_paths": restore_check_paths,
                "restore_check_full_archive": repo.restore_check_full_archive,
                "restore_check_canary_enabled": repo.restore_check_canary_enabled,
                "restore_check_mode": _get_restore_check_mode(
                    probe_paths=restore_check_paths,
                    full_archive=bool(repo.restore_check_full_archive),
                ),
                "last_restore_check": serialize_datetime(repo.last_restore_check),
                "last_scheduled_restore_check": serialize_datetime(
                    repo.last_scheduled_restore_check
                ),
                "next_scheduled_restore_check": serialize_datetime(
                    repo.next_scheduled_restore_check
                ),
                "notify_on_restore_check_success": repo.notify_on_restore_check_success,
                "notify_on_restore_check_failure": repo.notify_on_restore_check_failure,
            },
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(
            "Failed to update restore check schedule", error=str(e), repo_id=repo_id
        )
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToUpdateRestoreCheckSchedule"},
        )


@router.get("/{repo_id}/check-schedule")
def get_check_schedule(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get scheduled check configuration for repository"""
    try:
        repo = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repo:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repo, "viewer")

        cron_set = (
            repo.check_cron_expression is not None and repo.check_cron_expression != ""
        )
        return {
            "repository_id": repo.id,
            "repository_name": repo.name,
            "repository_path": repo.path,
            "check_cron_expression": repo.check_cron_expression,
            "check_schedule_enabled": bool(repo.check_schedule_enabled),
            "check_timezone": repo.check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
            "timezone": repo.check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
            "last_scheduled_check": serialize_datetime(repo.last_scheduled_check),
            "next_scheduled_check": serialize_datetime(repo.next_scheduled_check),
            "check_max_duration": repo.check_max_duration,
            "check_extra_flags": repo.check_extra_flags,
            "notify_on_check_success": repo.notify_on_check_success,
            "notify_on_check_failure": repo.notify_on_check_failure,
            # "enabled" means "will actually run": cron is set AND toggle is on.
            "enabled": cron_set and bool(repo.check_schedule_enabled),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get check schedule", error=str(e), repo_id=repo_id)
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToGetCheckSchedule"},
        )


@router.get("/{repo_id}/restore-check-schedule")
def get_restore_check_schedule(
    repo_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get scheduled restore verification configuration for a repository."""
    try:
        repo = db.query(Repository).filter(Repository.id == repo_id).first()
        if not repo:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.repo.repositoryNotFound"},
            )
        _require_repository_access(db, current_user, repo, "viewer")

        restore_check_paths = (
            json.loads(repo.restore_check_paths) if repo.restore_check_paths else []
        )

        cron_set = (
            repo.restore_check_cron_expression is not None
            and repo.restore_check_cron_expression != ""
        )
        return {
            "repository_id": repo.id,
            "repository_name": repo.name,
            "repository_path": repo.path,
            "restore_check_cron_expression": repo.restore_check_cron_expression,
            "restore_check_schedule_enabled": bool(repo.restore_check_schedule_enabled),
            "restore_check_timezone": repo.restore_check_timezone
            or DEFAULT_SCHEDULE_TIMEZONE,
            "timezone": repo.restore_check_timezone or DEFAULT_SCHEDULE_TIMEZONE,
            "restore_check_paths": restore_check_paths,
            "restore_check_full_archive": repo.restore_check_full_archive,
            "restore_check_canary_enabled": repo.restore_check_canary_enabled,
            "restore_check_mode": _get_restore_check_mode(
                probe_paths=restore_check_paths,
                full_archive=bool(repo.restore_check_full_archive),
            ),
            "last_restore_check": serialize_datetime(repo.last_restore_check),
            "last_scheduled_restore_check": serialize_datetime(
                repo.last_scheduled_restore_check
            ),
            "next_scheduled_restore_check": serialize_datetime(
                repo.next_scheduled_restore_check
            ),
            "notify_on_restore_check_success": repo.notify_on_restore_check_success,
            "notify_on_restore_check_failure": repo.notify_on_restore_check_failure,
            "enabled": cron_set and bool(repo.restore_check_schedule_enabled),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to get restore check schedule", error=str(e), repo_id=repo_id
        )
        raise HTTPException(
            status_code=500,
            detail={"key": "backend.errors.repo.failedToGetRestoreCheckSchedule"},
        )


class PassphraseRevealRequest(BaseModel):
    # The current password for local accounts; the repository's exact name for
    # accounts without one (OIDC, proxy auth).
    password: Optional[str] = None
    repository_name: Optional[str] = None


def _flagged_repository(db: Session, repo_id: int) -> Repository:
    repository = db.query(Repository).filter(Repository.id == repo_id).first()
    if not repository:
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.repo.repositoryNotFound"}
        )
    return repository


def _reauthenticated(user: User, repository: Repository, body) -> bool:
    # Proxy-auth and single sign-on users have no password to type; they type
    # the repository's name, as the web UI asks them to.
    if (
        not settings.disable_authentication
        and user.auth_source == "local"
        and user.password_hash
    ):
        return bool(body.password) and verify_password(
            body.password, user.password_hash
        )
    return body.repository_name is not None and secrets.compare_digest(
        body.repository_name.encode(), (repository.name or "").encode()
    )


@router.post("/{repo_id}/passphrase/reveal")
async def reveal_generated_passphrase(
    repo_id: int,
    body: PassphraseRevealRequest,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    """Show a passphrase Borg UI generated, until the user says it is saved.

    Browser sessions only, after re-authentication (spec 2026-11-14-mcp-server,
    5.9). Revealing does not clear the flag; acknowledging does.
    """
    repository = _flagged_repository(db, repo_id)
    if not repository.passphrase_unsaved:
        raise HTTPException(
            status_code=409,
            detail={"key": "backend.errors.repo.passphraseAlreadySaved"},
        )
    # bcrypt is slow on purpose; keep it off the event loop.
    if not await run_in_threadpool(_reauthenticated, current_user, repository, body):
        raise HTTPException(
            status_code=403, detail={"key": "backend.errors.repo.reauthFailed"}
        )
    # An acknowledgement may have landed while bcrypt ran: end this
    # transaction so the re-read sees it, and never show a saved passphrase.
    db.rollback()
    db.refresh(repository)
    if not repository.passphrase_unsaved:
        raise HTTPException(
            status_code=409,
            detail={"key": "backend.errors.repo.passphraseAlreadySaved"},
        )
    logger.warning(
        "passphrase revealed", repository_id=repository.id, user_id=current_user.id
    )
    return {
        "passphrase": repository.passphrase,
        "encryption": repository.encryption,
        "has_keyfile": bool(repository.has_keyfile),
    }


@router.post("/{repo_id}/passphrase/acknowledge", status_code=204)
def acknowledge_generated_passphrase(
    repo_id: int,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    """The user saved the generated passphrase; never show it again."""
    repository = _flagged_repository(db, repo_id)
    if repository.passphrase_unsaved:
        repository.passphrase_unsaved = False
        db.commit()
        logger.info(
            "generated passphrase acknowledged",
            repository_id=repository.id,
            user_id=current_user.id,
        )
    return Response(status_code=204)
