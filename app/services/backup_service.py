from __future__ import annotations

import asyncio
import os
import json
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
import structlog
from sqlalchemy.orm import Session
from app.services.storage_usage import format_bytes
from app.database.models import Repository, RepositoryScript, SystemSettings
from app.database.database import (
    TURN_MISSED,
    JobLiveValues,
    JobSessionTurns,
    SessionLocal,
)
from app.config import settings
from app.core.borg_router import BorgRouter
from app.core.borg_errors import (
    format_error_message,
    is_borg_warning_exit_code,
    is_lock_error,
)
from app.services.notification_service import notification_service
from app.services.script_executor import execute_script
from app.services.script_library_executor import (
    ScriptLibraryExecutor,
    hook_timeout,
    inline_hook_script,
)
from app.services.mqtt_service import mqtt_service
from app.services.mount_service import stable_sshfs_temp_root
from app.services.operations.backup_facade import (
    CANCEL_MESSAGES,
    CANCELLED_BY_USER,
    backup_result_summary,
    refresh_backup_job,
    resolve_backup_job,
    wait_out_backup_operation,
)
from app.services.rclone_repository_service import rclone_repository_service
from app.services.restore_check_canary import (
    ensure_restore_canary,
    should_include_restore_canary,
    to_restore_canary_archive_source_path,
)
from app.services.filesystem_snapshot_service import (
    PreparedFilesystemSnapshot,
    build_filesystem_snapshot_plans,
)
from app.utils.borg_flags import parse_borg_flags
from app.utils.fs import (
    mount_points_covering,
    remove_tree_without_crossing_mounts,
)
from app.utils.ssh_paths import resolve_sshfs_source_path
from app.services.self_backup import read_all_env, with_self_backup_comment
from app.utils.source_locations import (
    decode_source_locations,
    flatten_source_locations,
)
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    setup_borg_env,
    with_lock_wait,
)
from app.services.repository_command_lock import (
    acquire_repository_command_lock,
    run_serialized_repository_command,
)
from app.utils.ssh_utils import (
    resolve_repo_ssh_key_file,  # noqa: F401
    resolve_ssh_key_file_by_id,
)  # Backward-compatible patch target for tests

from app.services.process_cancel import (
    communicate_or_kill,
    terminate_process,
    terminate_tracked_process,
)
from app.utils.borg_arguments import validate_source

logger = structlog.get_logger()

REMOTE_EXECUTION_MODES = {"remote_ssh", "remote_direct"}


def _parse_created_archive(lines: list[str]) -> dict | None:
    """The archive `borg create --json` reported, read from the tail of its
    output (`archive` of the pretty-printed result document, which is the
    last top-level `{` ... `}` in the stream; --log-json lines may follow
    it). None when the output carries no such document."""
    starts = [i for i, line in enumerate(lines) if line.strip() == "{"]
    if not starts:
        return None
    start = starts[-1]
    for end in range(start + 1, len(lines)):
        if lines[end].strip() != "}":
            continue
        try:
            document = json.loads("\n".join(lines[start : end + 1]))
        except json.JSONDecodeError:
            continue
        archive = document.get("archive") if isinstance(document, dict) else None
        return archive if isinstance(archive, dict) else None
    return None


def _parse_created_archive_id(lines: list[str]) -> str | None:
    """The id of the archive `borg create --json` reported, or None."""
    archive = _parse_created_archive(lines)
    archive_id = archive.get("id") if archive else None
    return archive_id if isinstance(archive_id, str) and archive_id else None


_CREATED_ARCHIVE_COUNTERS = (
    "original_size",
    "compressed_size",
    "deduplicated_size",
    "nfiles",
)


def _apply_created_archive_stats(job, lines: list[str]) -> None:
    """Copy the final counters of the archive `borg create --json` reported
    onto the backup. Borg 2 reports what the archive added
    (`deduplicated_size`) only here: its `info` has sizes and files, never
    that figure. A counter the document lacks keeps the backup's value."""
    archive = _parse_created_archive(lines)
    stats = archive.get("stats") if archive else None
    if not isinstance(stats, dict):
        return
    for key in _CREATED_ARCHIVE_COUNTERS:
        value = stats.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            setattr(job, key, value)


def _backup_job_name(db: Session, job) -> str | None:
    """The schedule's name a backup's notifications carry, if any."""
    if not job.scheduled_job_id:
        return None
    from app.database.models import ScheduledJob

    scheduled_job = (
        db.query(ScheduledJob).filter(ScheduledJob.id == job.scheduled_job_id).first()
    )
    return scheduled_job.name if scheduled_job else None


def _uses_remote_execution(job) -> bool:
    return (job.execution_mode or "").strip().lower() in REMOTE_EXECUTION_MODES or (
        job.route_strategy or ""
    ).strip().lower() == "remote_direct"


def _source_preparation_error_message(reason: str) -> str:
    """Pass an actionable cause through the backup's keyed failure handler."""
    from app.utils.redaction import redact_secrets

    diagnostic = redact_secrets(reason)
    if len(diagnostic) > 1000:
        marker = "\n... [truncated] ...\n"
        diagnostic = diagnostic[:200] + marker + diagnostic[-(800 - len(marker)) :]
    return json.dumps(
        {
            "key": "backend.errors.service.failedPrepareSourcePathsDetails",
            "params": {"error": diagnostic},
        }
    )


def _restore_canary_error(key: str, **params: str) -> RuntimeError:
    """Source preparation failure carrying a translatable error key."""
    return RuntimeError(
        json.dumps({"key": f"backend.errors.service.{key}", "params": params})
    )


def _remote_path_of_mount(mount_point: str, temp_root: str) -> str:
    """Remote path an SSHFS mount under the shared temp root stands for."""
    for root in (os.path.abspath(temp_root), os.path.realpath(temp_root)):
        relative = os.path.relpath(mount_point, root)
        if relative == ".":
            return "/"
        if relative != ".." and not relative.startswith("../"):
            return "/" + relative
    return mount_point


# How often a running backup writes its progress, reads its status to hear of
# a cancel request, and syncs the MQTT state.
PROGRESS_WRITE_INTERVAL = 3.0
CANCELLATION_HEARTBEAT_INTERVAL = 3.0
PROGRESS_SYNC_INTERVAL = 15.0


class _LiveProgress(JobLiveValues):
    """The progress of a running backup as plain values on the event loop.
    The job's rows belong to the session, which only the turns in threads
    use while Borg runs (`JobSessionTurns`)."""

    WRITTEN = (
        "original_size",
        "compressed_size",
        "deduplicated_size",
        "nfiles",
        "backup_speed",
        "estimated_time_remaining",
        "current_file",
        "progress_percent",
    )

    def __init__(self, job):
        super().__init__(job, *self.WRITTEN)
        # written by the size calculation, in its own session: read only
        self.total_expected_size = job.total_expected_size

    @property
    def progress(self):
        percent = self.progress_percent
        return None if percent is None else int(percent)

    @progress.setter
    def progress(self, value):
        self.progress_percent = None if value is None else float(value)


class BackupService:
    """Service for executing backups with real-time log streaming"""

    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.running_processes = {}  # Track running backup processes by job_id
        # The pre-backup hooks a backup waits for, as a task by job_id, and
        # the jobs whose task a cancel has stopped.
        self.pre_hook_tasks = {}
        self.cancelled_pre_hooks = set()
        # The jobs a run of `execute_backup` is under way for, and those whose
        # run `cancel_backup` signalled: that run writes their verdict.
        self.active_runs = set()
        self.cancel_requested = set()
        self.error_msgids = {}  # Track error message IDs by job_id
        self.log_buffers = {}  # Track in-memory log buffers by job_id (for running jobs)
        self.ssh_mounts = {}  # Track SSH mount IDs by job_id: {job_id: [mount_id, ...]}
        self.filesystem_snapshots = {}  # Track btrfs/zfs snapshots by job_id
        # The post-backup hooks a restart left to run, by backup operation
        # id: (repository id, task) (#1429).
        self.post_hooks_after_restart: dict[int, tuple[int | None, asyncio.Task]] = {}

    def _resolve_grouped_source_paths(
        self, db: Session, source_locations: list[dict]
    ) -> list[str]:
        from app.database.models import SSHConnection

        source_paths: list[str] = []
        for location in source_locations:
            paths = location.get("paths") or []
            if location.get("source_type") == "remote":
                connection_id = location.get("source_ssh_connection_id")
                connection = (
                    db.query(SSHConnection)
                    .filter(SSHConnection.id == connection_id)
                    .first()
                )
                if not connection:
                    raise ValueError(
                        f"SSH connection {connection_id} not found for remote source"
                    )
                source_paths.extend(
                    f"ssh://{connection.username}@{connection.host}:{connection.port}"
                    f"{resolve_sshfs_source_path(path, connection.default_path)}"
                    for path in paths
                )
            else:
                source_paths.extend(paths)

        return source_paths

    def _get_operation_timeouts(self, db: Session = None) -> dict:
        """
        Get operation timeouts from database settings, with fallback to config values.
        UI settings take priority over environment variables.

        Returns:
            dict with keys: info_timeout, list_timeout, init_timeout, backup_timeout
        """
        timeouts = {
            "info_timeout": settings.borg_info_timeout,
            "list_timeout": settings.borg_list_timeout,
            "backup_timeout": settings.backup_timeout,
            "source_size_timeout": settings.source_size_timeout,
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
                    if system_settings.backup_timeout:
                        timeouts["backup_timeout"] = system_settings.backup_timeout
                    if system_settings.source_size_timeout:
                        timeouts["source_size_timeout"] = (
                            system_settings.source_size_timeout
                        )
            finally:
                if close_session:
                    db.close()
        except Exception as e:
            logger.warning(
                "Failed to get timeouts from DB, using config defaults", error=str(e)
            )

        return timeouts

    async def _run_hook(
        self, script: str, hook_name: str, timeout: int, job_id: int
    ) -> dict:
        """
        Run a pre or post backup hook script using the shared script executor.

        This method delegates to the shared execute_script() function,
        ensuring identical behavior with the test endpoint.

        Args:
            script: Shell script to execute
            hook_name: Name of the hook (for logging)
            timeout: Timeout in seconds
            job_id: Backup job ID

        Returns:
            dict with success, stdout, stderr, returncode
        """
        logger.info(
            f"Running {hook_name} hook", job_id=job_id, script_preview=script[:100]
        )

        # Use the shared script executor (same as test endpoint)
        # This guarantees identical execution environment and behavior
        result = await execute_script(
            script=script,
            timeout=float(timeout),
            env=os.environ.copy(),
            context=f"{hook_name} (job {job_id})",
        )

        # Map result format to what the backup service expects
        return {
            "success": result["success"],
            "returncode": result["exit_code"],
            "stdout": result["stdout"],
            "stderr": result["stderr"],
        }

    async def _execute_hooks(
        self,
        db: Session,
        repo_record: Repository,
        hook_type: str,  # 'pre-backup', 'post-backup', 'pre-restore', 'post-restore'
        backup_result: str = None,  # 'success', 'failure', 'warning' (for post hooks)
        job_id: int = None,
        extra_env: dict = None,
    ) -> dict:
        """
        Execute hooks using script library OR inline scripts (backward compatible)

        Priority:
        1. Check if repository has script library scripts configured
        2. If yes, use ScriptLibraryExecutor
        3. If no, fall back to inline scripts (old behavior)

        Returns:
            dict with success, execution_logs, scripts_executed, scripts_failed
        """
        # Check if repository uses script library
        has_library_scripts = (
            db.query(RepositoryScript)
            .filter(
                RepositoryScript.repository_id == repo_record.id,
                RepositoryScript.hook_type == hook_type,
                RepositoryScript.enabled == True,
            )
            .count()
            > 0
        )

        if has_library_scripts:
            # Use script library
            logger.info(
                "Using script library for hooks",
                repository_id=repo_record.id,
                hook_type=hook_type,
            )

            executor = ScriptLibraryExecutor(db)
            result = await executor.execute_hooks(
                repository_id=repo_record.id,
                hook_type=hook_type,
                backup_result=backup_result,
                backup_job_id=job_id,
                extra_env=extra_env,
            )

            return {
                "success": result["success"],
                "execution_logs": result["execution_logs"],
                "scripts_executed": result["scripts_executed"],
                "scripts_failed": result["scripts_failed"],
                "using_library": True,
                "should_skip": result.get("should_skip", False),
                "skip_script_name": result.get("skip_script_name"),
            }

        else:
            # Fall back to inline scripts (backward compatibility)
            inline_script = inline_hook_script(repo_record, hook_type)

            if not inline_script:
                # No scripts configured
                return {
                    "success": True,
                    "execution_logs": [],
                    "scripts_executed": 0,
                    "scripts_failed": 0,
                    "using_library": False,
                }

            logger.info(
                "Using inline script (legacy)",
                repository_id=repo_record.id,
                hook_type=hook_type,
                backup_result=backup_result,
            )

            # Execute inline script
            executor = ScriptLibraryExecutor(db)
            result = await executor.execute_inline_script(
                script_content=inline_script,
                script_type=hook_type,
                timeout=hook_timeout(repo_record, hook_type),
                repository=repo_record,
                backup_job_id=job_id,
                backup_result=backup_result,
                extra_env=extra_env,
            )

            return {
                "success": result["success"],
                "execution_logs": result["logs"],
                "scripts_executed": 1,
                "scripts_failed": 0 if result["success"] else 1,
                "using_library": False,
            }

    async def _run_post_hooks_after_early_exit(
        self,
        db: Session,
        repo_record: Repository,
        job_id: int,
        hook_logs: list[str],
        backup_result: str = "failure",
    ) -> str:
        """The post-backup hooks of a backup that ends before `borg create`
        ran to its end, after a pre-backup hook ran (#1385), with the failure
        result, as the failure after `borg create` runs them, or with
        `backup_result` (a skip, #1427). Their output
        joins `hook_logs`. Returns the line to append to the error message
        when one of them failed, else "". An exception a hook raises is
        logged and counted as a failure, never raised in place of the
        backup's own outcome."""
        logger.info(
            "Executing post-backup hooks (early exit)",
            job_id=job_id,
            repository_id=repo_record.id,
        )
        try:
            hook_result = await self._execute_hooks(
                db=db,
                repo_record=repo_record,
                hook_type="post-backup",
                backup_result=backup_result,
                job_id=job_id,
            )
        except Exception as exc:
            db.rollback()
            logger.warning(
                "Post-backup hooks raised (early exit)",
                job_id=job_id,
                error=str(exc),
            )
            hook_logs.append(f"Post-backup hooks failed: {exc}")
            hook_result = {"success": False, "scripts_failed": 1, "scripts_executed": 1}
        hook_logs.extend(hook_result.get("execution_logs") or [])
        if hook_result["success"]:
            return ""
        logger.warning(
            "Post-backup hooks also failed",
            job_id=job_id,
            scripts_failed=hook_result["scripts_failed"],
        )
        return "\n" + json.dumps(
            {
                "key": "backend.errors.service.postBackupHooksAlsoFailed",
                "params": {
                    "failed": hook_result["scripts_failed"],
                    "total": hook_result["scripts_executed"],
                },
            }
        )

    def recover_post_hooks_after_restart(
        self, backups: list[tuple[int, int | None, str]]
    ) -> None:
        """Settle the post-backup hooks of the server backups a restart left
        them unrun on (`backup_post_hooks_after_restart`, #1429), each in a
        task of its own. A backup of the same repository waits for them
        before its own pre-backup hooks run."""
        for operation_id, repository_id, state in backups:
            task = asyncio.create_task(
                self._post_hooks_after_restart(operation_id, state)
            )
            if asyncio.isfuture(task):  # not a test's patched create_task
                self.post_hooks_after_restart[operation_id] = (repository_id, task)
                task.add_done_callback(
                    lambda _task, key=operation_id: self.post_hooks_after_restart.pop(
                        key, None
                    )
                )

    async def wait_for_post_hooks_after_restart(
        self,
        *,
        operation_id: int | None = None,
        repository_id: int | None = None,
    ) -> None:
        """Until the post-backup hooks a restart left to run for backup
        `operation_id`, or for any backup of `repository_id`, ended."""
        tasks = [
            task
            for key, (repo_id, task) in list(self.post_hooks_after_restart.items())
            if key == operation_id
            or (repository_id is not None and repo_id == repository_id)
        ]
        if tasks:
            await asyncio.wait(tasks)

    async def _post_hooks_after_restart(self, operation_id: int, state: str) -> None:
        """The post-backup hooks of a server backup a restart caught after
        its pre-backup hooks ran, once the runner's recovery ended the
        backup, with the result its status gives (an interrupted one is a
        failure). The startup sweep left a line on the backup saying that
        they have not run; it goes when they ran without a failure and
        stays, with a notification, when not. Hooks whose start is unknown
        do not run twice: ones a restart interrupted ("interrupted"), and
        an inline post-backup script, which leaves no record; the backup
        keeps the line and is notified."""
        from app.utils.process_utils import (
            BACKUP_POST_HOOKS_AFTER_RESTART,
            BACKUP_POST_HOOKS_REPORTED,
            _backup_post_hooks_state,
            backup_hook_result,
            backup_post_hooks_settled,
        )

        try:
            await wait_out_backup_operation(operation_id)
        except Exception as exc:
            logger.error(
                "Waiting for the interrupted backup failed",
                job_id=operation_id,
                error=str(exc),
            )
            return
        db = SessionLocal()
        try:
            job = resolve_backup_job(db, operation_id)
            if job is None:
                return
            repo_record = (
                db.query(Repository).filter(Repository.id == job.repository_id).first()
                if job.repository_id is not None
                else None
            )
            hook_logs: list[str] = []
            ran = False
            failure = ""
            # why the notification goes, in words: the row's lines are keys
            reason = "they had started before the restart and are not run again"
            # Read again after the wait: hooks a process still running its
            # backup ran meanwhile are not run a second time.
            if _backup_post_hooks_state(db, operation_id) == "interrupted":
                state = "interrupted"
            if state == "interrupted" and backup_post_hooks_settled(db, job.operation):
                ran = True  # they all ran to a success
            elif repo_record is None:
                failure = "Repository no longer exists"
                reason = "the repository no longer exists"
            elif state == "pending" and not self._post_hooks_leave_records(
                db, repo_record
            ):
                reason = (
                    "an inline post-backup script leaves no record, so it is "
                    "not run again"
                )
            elif state == "pending":
                logger.info(
                    "Running post-backup hooks after the restart",
                    job_id=operation_id,
                    repository_id=repo_record.id,
                )
                backup_result = backup_hook_result(job.status)
                ran = True
                failure = (
                    await self._run_post_hooks_after_early_exit(
                        db, repo_record, operation_id, hook_logs, backup_result
                    )
                ).lstrip("\n")
                job = resolve_backup_job(db, operation_id)
                if failure:
                    counts = json.loads(failure)["params"]
                    reason = (
                        f"{counts['failed']}/{counts['total']} post-backup "
                        "scripts failed"
                    )

            settled = ran and not failure
            lines = [
                line
                for line in (job.error_message or "").split("\n")
                if line and line != BACKUP_POST_HOOKS_AFTER_RESTART
            ]
            if not settled:
                lines += [BACKUP_POST_HOOKS_AFTER_RESTART, *filter(None, [failure])]
                if job.status == "completed":
                    job.status = "completed_with_warnings"
                # reported once: a later start leaves the line as it is
                job.operation.params = {
                    **(job.operation.params or {}),
                    BACKUP_POST_HOOKS_REPORTED: True,
                }
            job.error_message = "\n".join(lines) or None
            if hook_logs:
                job.logs = "\n".join([job.logs, *hook_logs] if job.logs else hook_logs)
            if (
                job.status in ("completed", "completed_with_warnings")
                and job.operation.result is None
            ):
                # what the runner writes once the backup ended: a later
                # restart does not take it for one interrupted again
                job.operation.result = backup_result_summary(job)
            db.commit()
            if not settled:
                try:
                    await notification_service.send_backup_failure(
                        db,
                        job.repository,
                        "Post-backup hooks after the restart did not run "
                        f"cleanly: {reason}. Check what the pre-backup hooks "
                        "stopped.",
                        operation_id,
                        _backup_job_name(db, job),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to send backup failure notification",
                        error=str(exc),
                    )
        except Exception as exc:
            db.rollback()
            logger.error(
                "Post-backup hooks after the restart failed",
                job_id=operation_id,
                error=str(exc),
            )
        finally:
            db.close()

    @staticmethod
    def _post_hooks_leave_records(db: Session, repo_record: Repository) -> bool:
        """Whether the repository's post-backup hooks are library scripts,
        which record each run (`script_executions`); an inline script
        records none, so whether it already ran cannot be told."""
        return (
            db.query(RepositoryScript.id)
            .filter(
                RepositoryScript.repository_id == repo_record.id,
                RepositoryScript.hook_type == "post-backup",
                RepositoryScript.enabled == True,  # noqa: E712
            )
            .first()
            is not None
            or not repo_record.post_backup_script
        )

    async def _sync_rclone_after_borg(
        self,
        db: Session,
        repo_record: Repository | None,
        job,
    ) -> bool:
        if (
            not repo_record
            or not repo_record.storage
            or repo_record.storage.backend != "rclone"
        ):
            return True
        if repo_record.storage.sync_policy != "after_success":
            repo_record.storage.sync_status = "pending"
            db.commit()
            return True

        status = await rclone_repository_service.sync_repository(db, repo_record)
        if status.get("sync_status") == "current":
            return True

        sync_error = (
            status.get("last_sync_error") or "rclone sync failed after Borg completed"
        )
        job.status = "completed_with_warnings"
        job.error_message = self._merge_rclone_sync_warning(
            job.error_message, sync_error
        )
        db.commit()
        logger.warning(
            "Rclone sync failed after successful Borg backup",
            job_id=job.id,
            repository_id=repo_record.id,
            error=sync_error,
        )
        return False

    def _merge_rclone_sync_warning(
        self, existing_error_message: str | None, sync_error: str
    ) -> str:
        rclone_warning = {
            "key": "backend.errors.rclone.syncFailedAfterBackup",
            "params": {"error": sync_error},
        }
        if not existing_error_message:
            return json.dumps(rclone_warning)

        try:
            existing_payload = json.loads(existing_error_message)
        except (TypeError, json.JSONDecodeError):
            rclone_warning["params"]["previous_error"] = existing_error_message
            return json.dumps(rclone_warning)

        if not isinstance(existing_payload, dict):
            rclone_warning["params"]["previous_error"] = existing_payload
            return json.dumps(rclone_warning)

        params = existing_payload.get("params")
        if not isinstance(params, dict):
            params = {}
        params["rclone_error"] = sync_error
        params["rclone_key"] = "backend.errors.rclone.syncFailedAfterBackup"
        existing_payload["params"] = params
        return json.dumps(existing_payload)

    def rotate_logs(self, db: Session = None):
        """
        Rotate backup log files using configurable size + age based rotation.

        Reads settings from database:
        - log_retention_days: Maximum age of logs
        - log_max_total_size_mb: Maximum total size of all logs

        Uses log_manager service for cleanup with protection for running jobs.

        Args:
            db: Database session (required to query settings and running jobs)
        """
        try:
            # Import log_manager here to avoid circular dependency
            from app.services.log_manager import log_manager

            if not self.log_dir.exists():
                return

            # If no database session provided, create one
            if db is None:
                db = SessionLocal()
                close_db = True
            else:
                close_db = False

            try:
                # Get system settings
                system_settings = db.query(SystemSettings).first()
                if not system_settings:
                    system_settings = SystemSettings()
                    db.add(system_settings)
                    db.commit()

                max_age_days = system_settings.log_retention_days or 30
                max_total_size_mb = system_settings.log_max_total_size_mb or 500

                logger.info(
                    "Starting log rotation",
                    max_age_days=max_age_days,
                    max_total_size_mb=max_total_size_mb,
                )

                # Use log_manager for combined cleanup (age + size)
                result = log_manager.cleanup_logs_combined(
                    db=db,
                    max_age_days=max_age_days,
                    max_total_size_mb=max_total_size_mb,
                    dry_run=False,
                )

                if result["success"]:
                    logger.info(
                        "Log rotation completed successfully",
                        total_deleted=result["total_deleted_count"],
                        size_freed_mb=result["total_deleted_size_mb"],
                        age_deleted=result["age_cleanup"]["deleted_count"],
                        size_deleted=result["size_cleanup"]["deleted_count"],
                    )
                else:
                    logger.warning(
                        "Log rotation completed with errors",
                        total_deleted=result["total_deleted_count"],
                        size_freed_mb=result["total_deleted_size_mb"],
                        errors=result["total_errors"],
                    )

            finally:
                if close_db:
                    db.close()

        except Exception as e:
            logger.error("Log rotation failed", error=str(e))

    def get_log_buffer(self, job_id: int, tail_lines: int = 500) -> tuple[list, bool]:
        """
        Get the last N lines from the in-memory log buffer for a running job.

        Args:
            job_id: The backup job ID
            tail_lines: Number of lines to return from the end of buffer (default 500)

        Returns:
            Tuple of (log_lines, buffer_exists)
            - log_lines: List of log lines (most recent tail_lines lines)
            - buffer_exists: True if buffer was created (even if empty), False if job hasn't started yet
        """
        buffer_exists = job_id in self.log_buffers
        buffer = self.log_buffers.get(job_id, [])

        # Debug logging
        logger.info(
            "get_log_buffer called",
            job_id=job_id,
            buffer_exists=buffer_exists,
            buffer_size=len(buffer),
            all_job_ids=list(self.log_buffers.keys()),
        )

        # Return last N lines (tail) and existence flag
        tail = buffer[-tail_lines:] if len(buffer) > tail_lines else buffer
        return (tail, buffer_exists)

    async def _update_archive_stats(
        self,
        db: Session,
        job_id: int,
        repository_path: str,
        archive_name: str,
        env: dict,
    ):
        """Update backup job with final archive statistics"""
        try:
            job = resolve_backup_job(db, job_id)
            if not job:
                logger.warning("Job not found for stats update", job_id=job_id)
                return

            repo_record = (
                db.query(Repository).filter(Repository.path == repository_path).first()
            )
            if not repo_record:
                logger.warning(
                    "Repository record not found for archive stats update",
                    repository=repository_path,
                )
                return
            router = BorgRouter(repo_record)

            # Get timeouts from DB settings (with fallback to config)
            timeouts = self._get_operation_timeouts(db)

            # A Borg 2 series reuses one name, which from its second archive
            # on matches more than one and Borg 2 refuses (rc 4): the id the
            # backup recorded names the one archive (#1327).
            archive_ref = (
                f"aid:{job.archive_id}"
                if router.is_v2 and job.archive_id
                else archive_name
            )

            async def _operation():
                info_cmd = router.build_archive_info_command(
                    repository_path, archive_ref
                )
                info_process = await asyncio.create_subprocess_exec(
                    *with_lock_wait(info_cmd, env),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                info_stdout, info_stderr = await communicate_or_kill(
                    info_process, timeout=timeouts["info_timeout"]
                )

                if info_process.returncode == 0:
                    try:
                        info_data = json.loads(info_stdout.decode())
                        archives = info_data.get("archives", [])
                        if archives:
                            archive_info = archives[0]
                            stats = archive_info.get("stats", {})

                            # Update job with final statistics
                            job.original_size = stats.get(
                                "original_size", job.original_size or 0
                            )
                            job.compressed_size = stats.get(
                                "compressed_size", job.compressed_size or 0
                            )
                            job.deduplicated_size = stats.get(
                                "deduplicated_size", job.deduplicated_size or 0
                            )
                            job.nfiles = stats.get("nfiles", job.nfiles or 0)

                            db.commit()
                            logger.info(
                                "Updated archive statistics",
                                job_id=job_id,
                                archive=archive_name,
                                original_size=job.original_size,
                                compressed_size=job.compressed_size,
                                deduplicated_size=job.deduplicated_size,
                                nfiles=job.nfiles,
                            )
                    except json.JSONDecodeError as e:
                        logger.warning(
                            "Failed to parse borg info output for archive",
                            job_id=job_id,
                            error=str(e),
                        )
                else:
                    logger.warning(
                        "Failed to get archive info",
                        job_id=job_id,
                        archive=archive_name,
                        returncode=info_process.returncode,
                    )

            await run_serialized_repository_command(repo_record.id, _operation)

        except asyncio.TimeoutError:
            logger.warning("Timeout while updating archive stats", job_id=job_id)
        except Exception as e:
            logger.error("Failed to update archive stats", job_id=job_id, error=str(e))

    async def _calculate_source_size(
        self,
        source_paths: list[str],
        exclude_patterns: list[str] = None,
        key_file: str = None,
        key_files_by_ssh_target: dict[tuple[str, str, str], str] = None,
        login_relative_ssh_targets: set[tuple[str, str, str]] = None,
    ) -> int:
        """Calculate total size of source directories in bytes.

        Delegates to calculate_path_size_bytes with the configured timeout.
        Supports local paths and SSH URLs; applies Borg-compatible exclude patterns.
        """
        from app.utils.fs import calculate_path_size_bytes

        timeout = self._get_operation_timeouts()["source_size_timeout"]
        return await calculate_path_size_bytes(
            source_paths,
            exclude_patterns,
            timeout,
            key_file=key_file,
            key_files_by_ssh_target=key_files_by_ssh_target,
            login_relative_ssh_targets=login_relative_ssh_targets,
        )

    def _resolve_source_size_ssh_key_files(
        self, db: Session, source_paths: list[str]
    ) -> dict[tuple[str, str, str], str]:
        """Resolve SSH key files for remote source size calculations."""
        from app.database.models import SSHConnection

        key_files_by_target = {}
        key_files_by_key_id = {}

        for source_path in source_paths:
            if not source_path.startswith("ssh://"):
                continue

            parsed = self._parse_ssh_url(source_path)
            if not parsed:
                continue

            username = parsed["username"]
            host = parsed["host"]
            port = str(parsed["port"])
            connection = (
                db.query(SSHConnection)
                .filter(
                    SSHConnection.host == host,
                    SSHConnection.username == username,
                    SSHConnection.port == int(port),
                )
                .first()
            )

            ssh_key_id = getattr(connection, "ssh_key_id", None)
            if not ssh_key_id:
                continue

            key_file = key_files_by_key_id.get(ssh_key_id)
            if key_file is None:
                key_file = resolve_ssh_key_file_by_id(ssh_key_id, db=db)
                if key_file:
                    key_files_by_key_id[ssh_key_id] = key_file

            if key_file:
                key_files_by_target[(username, host, port)] = key_file

        return key_files_by_target

    def _resolve_source_size_login_relative_targets(
        self, db: Session, source_paths: list[str]
    ) -> set[tuple[str, str, str]]:
        """Resolve SSH targets where source paths may be login-relative."""
        from app.database.models import SSHConnection

        targets = set()
        for source_path in source_paths:
            if not source_path.startswith("ssh://"):
                continue

            parsed = self._parse_ssh_url(source_path)
            if not parsed:
                continue

            username = parsed["username"]
            host = parsed["host"]
            port = str(parsed["port"])
            remote_path = parsed["path"]
            connection = (
                db.query(SSHConnection)
                .filter(
                    SSHConnection.host == host,
                    SSHConnection.username == username,
                    SSHConnection.port == int(port),
                )
                .first()
            )
            default_path = getattr(connection, "default_path", None)
            normalized_default_path = (default_path or "").strip()
            if remote_path.startswith("/./") or normalized_default_path in {"", "/"}:
                targets.add((username, host, port))

        return targets

    async def _calculate_and_update_size_background(
        self, job_id: int, source_paths: list[str], exclude_patterns: list[str] = None
    ):
        """
        Background task to calculate source size and update job record
        Runs without blocking the backup start

        Args:
            job_id: The backup job ID
            source_paths: List of source directory paths
            exclude_patterns: List of patterns to exclude (same format as Borg excludes)
        """
        temp_source_key_files = set()
        try:
            if exclude_patterns is None:
                exclude_patterns = []

            logger.info(
                "Background size calculation started",
                job_id=job_id,
                source_paths=source_paths,
                path_count=len(source_paths),
                exclude_count=len(exclude_patterns),
            )

            key_files_by_ssh_target = None
            login_relative_ssh_targets = None
            if any(path.startswith("ssh://") for path in source_paths):
                db = SessionLocal()
                try:
                    key_files_by_ssh_target = self._resolve_source_size_ssh_key_files(
                        db, source_paths
                    )
                    login_relative_ssh_targets = (
                        self._resolve_source_size_login_relative_targets(
                            db, source_paths
                        )
                    )
                    temp_source_key_files.update(key_files_by_ssh_target.values())
                finally:
                    db.close()

            total_expected_size = await self._calculate_source_size(
                source_paths,
                exclude_patterns,
                key_files_by_ssh_target=key_files_by_ssh_target,
                login_relative_ssh_targets=login_relative_ssh_targets,
            )

            if total_expected_size > 0:
                # Update the job record with the calculated size
                db = SessionLocal()
                try:
                    job = resolve_backup_job(db, job_id)
                    if job and job.status == "running":
                        job.total_expected_size = total_expected_size
                        db.commit()
                        logger.info(
                            "Background size calculation completed and job updated",
                            job_id=job_id,
                            total_expected_size=total_expected_size,
                            size_formatted=format_bytes(total_expected_size),
                        )
                    else:
                        logger.info(
                            "Background size calculation completed but job no longer running",
                            job_id=job_id,
                        )
                finally:
                    db.close()
            else:
                logger.warning(
                    "Background size calculation completed but returned 0 - check paths accessibility",
                    job_id=job_id,
                    source_paths=source_paths,
                    message="ETA and progress percentage will not be available",
                )

        except Exception as e:
            logger.error(
                "Error in background size calculation",
                job_id=job_id,
                error=str(e),
                error_type=type(e).__name__,
                source_paths=source_paths,
            )
        finally:
            for key_file in temp_source_key_files:
                cleanup_temp_key_file(key_file)

    def _validate_local_source_paths_exist(
        self,
        source_paths: list[str],
        skip_paths: set[str] | None = None,
        read_all: bool = False,
    ) -> None:
        if read_all:
            # This machine backups: the app user cannot see under root-only
            # folders (Docker keeps /var/lib/docker at 0710), but Borg with
            # read-all can, and reports anything truly missing as a warning.
            return
        skip_paths = skip_paths or set()
        missing_paths = [
            source_path
            for source_path in source_paths
            if source_path not in skip_paths
            and not source_path.startswith("ssh://")
            and not os.path.lexists(source_path)
        ]
        if not missing_paths:
            return

        logger.error(
            "Backup source path does not exist",
            missing_paths=missing_paths,
            missing_count=len(missing_paths),
        )
        raise ValueError(
            json.dumps(
                {
                    "key": "backend.errors.filesystem.pathNotFound",
                    "params": {"path": missing_paths[0]},
                }
            )
        )

    def _parse_ssh_url(self, ssh_url: str) -> dict:
        """
        Parse SSH URL to extract connection details
        Format: ssh://user@host:port/path
        Returns: dict with keys: username, host, port, path
        """
        match = re.match(r"ssh://([^@]+)@([^:]+):(\d+)(/.*)", ssh_url)
        if match:
            username, host, port, path = match.groups()
            return {"username": username, "host": host, "port": port, "path": path}
        return None

    async def _prepare_source_paths(
        self,
        source_paths: list[str],
        job_id: int,
        source_connection_id: int = None,
        stable_sshfs_temp_root: str | None = None,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """
        Prepare source paths for backup by mounting SSH URLs via SSHFS
        Uses the new mount_service with proper SSH key authentication.

        Optimized to mount multiple paths from the same SSH connection under a single shared temp root,
        which allows proper working directory usage and avoids exclude pattern conflicts.

        Args:
            source_paths: List of paths to prepare (may include SSH URLs)
            job_id: Backup job ID
            source_connection_id: SSH connection ID for remote data source (if applicable)

        Returns: tuple of (processed_paths, ssh_mount_info)
            - processed_paths: list of paths to backup (SSH URLs replaced with relative paths from temp_root)
            - ssh_mount_info: list of (temp_root, relative_path) tuples for SSH mounts
                Where relative_path is the path relative to temp_root that preserves original structure
        """
        from app.services.mount_service import mount_service
        from app.database.models import SSHConnection
        from collections import defaultdict

        processed_paths = []
        mount_ids = []
        ssh_mount_info = []  # Track (temp_root, relative_path) for SSH mounts

        db = SessionLocal()
        try:
            # First pass: Parse and group SSH paths by connection_id
            ssh_paths_by_connection = defaultdict(
                list
            )  # connection_id -> [(ssh_url, parsed_data), ...]
            local_paths = []

            for path in source_paths:
                if path.startswith("ssh://"):
                    # Parse SSH URL: ssh://user@host:port/path
                    parsed = self._parse_ssh_url(path)
                    if not parsed:
                        logger.error(
                            "Failed to parse SSH URL", path=path, job_id=job_id
                        )
                        raise ValueError(
                            _source_preparation_error_message(
                                f"Invalid backup source SSH URL: {path}"
                            )
                        )

                    # Use provided connection_id if available, otherwise lookup by host/user/port
                    connection = None
                    if source_connection_id:
                        connection = (
                            db.query(SSHConnection)
                            .filter(SSHConnection.id == source_connection_id)
                            .first()
                        )
                        if not connection:
                            logger.error(
                                "SSH connection not found by ID",
                                connection_id=source_connection_id,
                                path=path,
                                job_id=job_id,
                            )
                            raise ValueError(
                                _source_preparation_error_message(
                                    f"SSH connection {source_connection_id} for backup source {path} was not found"
                                )
                            )
                    else:
                        # Fallback: Find SSHConnection matching host/user/port
                        connection = (
                            db.query(SSHConnection)
                            .filter(
                                SSHConnection.host == parsed["host"],
                                SSHConnection.username == parsed["username"],
                                SSHConnection.port == int(parsed["port"]),
                            )
                            .first()
                        )

                        if not connection:
                            logger.error(
                                "No SSH connection found for host",
                                host=parsed["host"],
                                username=parsed["username"],
                                port=parsed["port"],
                                path=path,
                                job_id=job_id,
                            )
                            raise ValueError(
                                _source_preparation_error_message(
                                    f"SSH connection for backup source {path} was not found"
                                )
                            )

                    ssh_paths_by_connection[connection.id].append(
                        (path, parsed, connection)
                    )
                else:
                    # Local path - use as-is
                    local_paths.append(path)

            # Second pass: Mount SSH paths. Reuse the first SSHFS temp root across
            # source connections so Borg can run from one cwd and store relative
            # remote paths instead of /tmp/sshfs_mount_* implementation paths.
            shared_ssh_temp_root = (
                stable_sshfs_temp_root if ssh_paths_by_connection else None
            )
            for connection_id, paths_data in ssh_paths_by_connection.items():
                remote_paths = [parsed["path"] for _, parsed, _ in paths_data]
                connection = paths_data[0][2]  # Get connection from first item

                logger.info(
                    "Mounting SSH paths from same connection",
                    connection_id=connection_id,
                    host=connection.host,
                    path_count=len(remote_paths),
                    remote_paths=remote_paths,
                    job_id=job_id,
                )

                try:
                    # Mount all paths from this connection under a single shared temp root
                    mount_kwargs = {
                        "connection_id": connection_id,
                        "remote_paths": remote_paths,
                        "job_id": job_id,
                        # Backup sources must reproduce the source on restore: mount
                        # with faithful symlink handling (no dereference, keep
                        # absolute/broken links). See mount_service._sshfs_symlink_options.
                        "preserve_symlinks": True,
                    }
                    if shared_ssh_temp_root is not None:
                        mount_kwargs["temp_root"] = shared_ssh_temp_root

                    (
                        temp_root,
                        mount_info_list,
                    ) = await mount_service.mount_ssh_paths_shared(**mount_kwargs)
                    if shared_ssh_temp_root is None:
                        shared_ssh_temp_root = temp_root

                    # Own successful mounts immediately, including incomplete results:
                    # a later connection or canary staging may fail before returning.
                    mount_ids.extend(mount_id for mount_id, _ in mount_info_list)
                    self.ssh_mounts[job_id] = mount_ids
                    if len(mount_info_list) != len(paths_data):
                        raise RuntimeError(
                            f"SSH connection {connection_id} prepared {len(mount_info_list)} "
                            f"of {len(paths_data)} backup source paths"
                        )

                    # Process mount results
                    for (mount_id, relative_path), (original_url, parsed, _) in zip(
                        mount_info_list, paths_data
                    ):
                        processed_paths.append(relative_path)
                        ssh_mount_info.append((temp_root, relative_path))

                        logger.info(
                            "Mounted SSH path for backup (shared temp root)",
                            original=original_url,
                            temp_root=temp_root,
                            relative_path=relative_path,
                            mount_id=mount_id,
                            connection_id=connection_id,
                            job_id=job_id,
                        )

                except Exception as e:
                    logger.error(
                        "Failed to mount SSH paths from connection",
                        connection_id=connection_id,
                        path_count=len(remote_paths),
                        error=str(e),
                        error_type=type(e).__name__,
                        job_id=job_id,
                    )
                    raise RuntimeError(
                        _source_preparation_error_message(
                            f"Failed to prepare backup sources for SSH connection {connection_id}: {e}"
                        )
                    ) from e

            # Add local paths at the end. Borg UI's managed restore canary is a
            # local path, but when the backup cwd is an SSHFS root we stage that
            # tiny generated payload under the same cwd so it still archives as
            # .borg-ui/restore-canaries/... instead of an absolute data-dir path.
            prepared_local_paths = []
            for local_path in local_paths:
                canary_archive_path = to_restore_canary_archive_source_path(
                    local_path, settings.data_dir
                )
                if canary_archive_path and shared_ssh_temp_root:
                    source = Path(local_path)
                    target = Path(shared_ssh_temp_root) / canary_archive_path
                    # An SSH source mounted at or above the target (remote "/"
                    # mounts at the temp root) puts it on the source host.
                    covering = mount_points_covering(str(target), shared_ssh_temp_root)
                    if covering is None:
                        logger.error(
                            "Refusing to stage restore canary: mount table unavailable",
                            staged_path=str(target),
                            job_id=job_id,
                        )
                        raise _restore_canary_error(
                            "restoreCanaryMountTableUnavailable"
                        )
                    if covering:
                        remote_path = _remote_path_of_mount(
                            covering[0], shared_ssh_temp_root
                        )
                        logger.error(
                            "Refusing to stage restore canary inside an SSH source mount",
                            staged_path=str(target),
                            mount_point=covering[0],
                            remote_path=remote_path,
                            job_id=job_id,
                        )
                        raise _restore_canary_error(
                            "restoreCanaryInsideSshMount", remotePath=remote_path
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # The SSHFS mounts live under the same root.
                    if not remove_tree_without_crossing_mounts(str(target)):
                        logger.error(
                            "Could not replace staged restore canary",
                            staged_path=str(target),
                            job_id=job_id,
                        )
                        raise _restore_canary_error(
                            "restoreCanaryReplaceFailed", path=str(target)
                        )
                    if source.is_dir():
                        shutil.copytree(source, target)
                    else:
                        shutil.copy2(source, target)
                    prepared_local_paths.append(canary_archive_path)
                    logger.info(
                        "Staged restore canary under SSH backup cwd",
                        source=str(source),
                        staged_path=str(target),
                        archive_path=canary_archive_path,
                        job_id=job_id,
                    )
                else:
                    prepared_local_paths.append(local_path)

            processed_paths.extend(prepared_local_paths)

            logger.info(
                "Source paths prepared",
                total_paths=len(source_paths),
                ssh_path_count=len(ssh_mount_info),
                local_path_count=len(local_paths),
                connection_count=len(ssh_paths_by_connection),
                job_id=job_id,
            )

            return processed_paths, ssh_mount_info

        except Exception:
            # The mount service cleans a connection that fails mid-mount; we
            # must also release successfully prepared earlier connections.
            try:
                await self._cleanup_ssh_mounts(job_id)
            except Exception as cleanup_error:
                logger.warning(
                    "Failed to cleanup SSH mounts after source preparation failure",
                    job_id=job_id,
                    error=str(cleanup_error),
                )
            raise
        finally:
            db.close()

    async def _cleanup_ssh_mounts(self, job_id: int):
        """
        Cleanup all SSH mounts for a job using mount_service

        NOTE: mount_ssh_paths_shared() returns duplicate mount_ids when multiple files
        share the same parent directory. We deduplicate before unmounting to avoid
        trying to unmount the same mount multiple times.

        Example:
          - Backup: /home/user/file1.txt, /home/user/file2.txt
          - mount_ssh_paths_shared returns: [(mount_id_A, path1), (mount_id_A, path2)]
          - self.ssh_mounts[job_id] = [mount_id_A, mount_id_A]
          - We deduplicate to: [mount_id_A] before unmounting
        """
        from app.services.mount_service import mount_service

        if job_id not in self.ssh_mounts:
            return

        mount_ids = self.ssh_mounts[job_id]

        # CRITICAL: Deduplicate mount_ids before unmounting
        # mount_ssh_paths_shared() reuses mount_ids for files in the same parent,
        # so the list can contain duplicates (e.g., [id1, id1, id1, id2, id2])
        unique_mount_ids = list(
            dict.fromkeys(mount_ids)
        )  # Preserves order, removes duplicates

        logger.info(
            "Cleaning up SSH mounts",
            job_id=job_id,
            total_mount_refs=len(mount_ids),
            unique_mounts=len(unique_mount_ids),
        )

        if len(unique_mount_ids) < len(mount_ids):
            logger.debug(
                "Deduplicated mount_ids (multiple files shared same parent)",
                original_count=len(mount_ids),
                unique_count=len(unique_mount_ids),
                duplicates_removed=len(mount_ids) - len(unique_mount_ids),
                job_id=job_id,
            )

        # Get mount info for all unique mounts and sort by path depth (deepest first)
        mount_infos = []
        for mount_id in unique_mount_ids:
            mount_info = mount_service.get_mount(mount_id)
            if mount_info:
                mount_infos.append((mount_id, mount_info))
            else:
                logger.warning(
                    "Mount not found in active mounts", mount_id=mount_id, job_id=job_id
                )

        # Sort by mount point path length (longer = deeper = unmount first)
        # This correctly handles parent-child relationships:
        # - /tmp/.../home/alex/test-backup-source (longer)
        # - /tmp/.../home/alex (shorter, is parent, unmount last)
        mount_infos.sort(key=lambda x: len(x[1].mount_point), reverse=True)

        logger.debug(
            "Unmounting in depth order",
            job_id=job_id,
            order=[mi.mount_point for _, mi in mount_infos],
        )

        # Unmount in sorted order (deepest first)
        for mount_id, mount_info in mount_infos:
            try:
                success = await mount_service.unmount(mount_id)
                if success:
                    logger.debug(
                        "Successfully unmounted",
                        mount_id=mount_id,
                        mount_point=mount_info.mount_point,
                        job_id=job_id,
                    )
                else:
                    logger.warning(
                        "Failed to unmount",
                        mount_id=mount_id,
                        mount_point=mount_info.mount_point,
                        job_id=job_id,
                    )
            except Exception as e:
                logger.error(
                    "Error during unmount",
                    mount_id=mount_id,
                    mount_point=mount_info.mount_point,
                    error=str(e),
                    job_id=job_id,
                )

        # Remove from tracking
        del self.ssh_mounts[job_id]

    async def _run_filesystem_snapshot_command(
        self, command: list[str], *, job_id: int, action: str
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=300)
        except asyncio.TimeoutError as exc:
            await terminate_process(process, job_id, f"filesystem snapshot {action}")
            raise RuntimeError(
                f"Filesystem snapshot {action} timed out after 300 seconds"
            ) from exc
        if process.returncode != 0:
            stderr_text = stderr.decode("utf-8", errors="replace").strip()
            stdout_text = stdout.decode("utf-8", errors="replace").strip()
            message = stderr_text or stdout_text or f"exit {process.returncode}"
            raise RuntimeError(f"Filesystem snapshot {action} failed: {message}")
        logger.info(
            "Filesystem snapshot command completed",
            job_id=job_id,
            action=action,
            command=command,
        )

    async def _prepare_filesystem_snapshots(
        self,
        source_paths: list[str],
        source_locations: list[dict],
        job_id: int,
    ) -> tuple[list[str], list[PreparedFilesystemSnapshot]]:
        snapshot_plans = build_filesystem_snapshot_plans(
            source_locations,
            job_id=job_id,
        )
        if not snapshot_plans:
            return source_paths, []

        created: list[PreparedFilesystemSnapshot] = []
        for plan in snapshot_plans:
            if plan.provider == "btrfs":
                Path(plan.backup_path).parent.mkdir(parents=True, exist_ok=True)
            created.append(plan)
            self.filesystem_snapshots[job_id] = list(created)
            for command in plan.create_commands:
                await self._run_filesystem_snapshot_command(
                    command,
                    job_id=job_id,
                    action="create",
                )

        source_to_snapshot_path = {
            plan.source_path: plan.backup_path for plan in snapshot_plans
        }
        prepared_source_paths = [
            source_to_snapshot_path.get(source_path, source_path)
            for source_path in source_paths
        ]
        logger.info(
            "Prepared filesystem snapshot source paths",
            job_id=job_id,
            snapshot_count=len(created),
            source_count=len(source_paths),
        )
        return prepared_source_paths, created

    async def _cleanup_filesystem_snapshots(self, job_id: int) -> None:
        snapshot_plans = self.filesystem_snapshots.pop(job_id, [])
        if not snapshot_plans:
            return

        for plan in reversed(snapshot_plans):
            for command in plan.cleanup_commands:
                try:
                    await self._run_filesystem_snapshot_command(
                        command,
                        job_id=job_id,
                        action="cleanup",
                    )
                except Exception as e:
                    logger.warning(
                        "Filesystem snapshot cleanup command failed",
                        job_id=job_id,
                        provider=plan.provider,
                        source_path=plan.source_path,
                        command=command,
                        error=str(e),
                    )

        cleanup_paths = list(
            dict.fromkeys(
                path for plan in snapshot_plans for path in plan.cleanup_paths
            )
        )
        cleanup_paths.sort(key=len, reverse=True)
        for cleanup_path in cleanup_paths:
            # A snapshot whose cleanup command failed is still its own
            # filesystem under here; the guard leaves it alone.
            if not remove_tree_without_crossing_mounts(cleanup_path):
                logger.warning(
                    "Filesystem snapshot staging cleanup incomplete",
                    job_id=job_id,
                    path=cleanup_path,
                )

    def _resolve_backup_command_paths(
        self,
        processed_source_paths: list[str],
        ssh_mount_info: list[tuple[str, str]],
        job_id: int,
    ) -> tuple[list[str], str | None]:
        backup_cwd = None
        backup_paths = processed_source_paths

        if ssh_mount_info:
            ssh_path_count = len(ssh_mount_info)
            temp_roots = list(
                dict.fromkeys(temp_root for temp_root, _ in ssh_mount_info)
            )

            if len(temp_roots) == 1:
                backup_cwd = temp_roots[0]
                backup_paths = [
                    # An absolute SSH source such as /-data becomes -data
                    # under this cwd. Keep its path meaning and operand shape.
                    f"./{relative_path}"
                    if relative_path.startswith("-")
                    else relative_path
                    for _, relative_path in ssh_mount_info
                ] + processed_source_paths[ssh_path_count:]
                logger.info(
                    "Using cwd for SSH mount backup (preserves original path structure)",
                    cwd=backup_cwd,
                    backup_paths=backup_paths,
                    job_id=job_id,
                )
            else:
                logger.warning(
                    "Multiple SSH mounts with different temp roots - using absolute paths",
                    temp_root_count=len(temp_roots),
                    job_id=job_id,
                )
                backup_paths = [
                    os.path.join(temp_root, relative_path)
                    for temp_root, relative_path in ssh_mount_info
                ]
                backup_paths.extend(processed_source_paths[ssh_path_count:])

        rewritten_paths = []
        has_canary_path = False
        for path in backup_paths:
            canary_archive_path = to_restore_canary_archive_source_path(
                path, settings.data_dir
            )
            if canary_archive_path:
                rewritten_paths.append(canary_archive_path)
                has_canary_path = True
            else:
                rewritten_paths.append(path)

        if has_canary_path:
            backup_paths = rewritten_paths
            if backup_cwd is None:
                backup_cwd = str(Path(settings.data_dir))
                logger.info(
                    "Using hidden archive path for restore canary",
                    cwd=backup_cwd,
                    job_id=job_id,
                )
            else:
                logger.info(
                    "Using hidden archive path for restore canary with existing backup cwd",
                    cwd=backup_cwd,
                    job_id=job_id,
                )

        return backup_paths, backup_cwd

    async def execute_backup(
        self,
        job_id: int,
        repository: str,
        db: Session = None,
        archive_name: str = None,
        skip_hooks: bool = False,
        source_directories: list[str] = None,
        source_ssh_connection_id: int = None,
        source_locations: list[dict] = None,
        exclude_patterns_override: list[str] = None,
        compression_override: str = None,
        custom_flags_override: str = None,
        upload_ratelimit_kib: int = None,
        read_all: bool = False,
    ):
        """Execute backup using borg directly for better control

        Args:
            job_id: Backup job ID
            repository: Repository path
            db: Database session (optional, will create new if not provided)
            archive_name: Optional custom archive name (if None, will use default manual-backup naming)
            skip_hooks: If True, skip pre/post-backup hook execution (used by multi-repo schedules that
                        manage hook execution explicitly to avoid running scripts twice)
            source_directories: Optional source path override for backup plans.
            source_ssh_connection_id: Optional SSH source connection for source_directories.
            source_locations: Optional grouped source path override for backup plans.
            exclude_patterns_override: Optional exclude pattern override for backup plans.
            compression_override: Optional compression override for backup plans.
            custom_flags_override: Optional custom flags override for backup plans.
            upload_ratelimit_kib: Optional Borg upload rate limit in KiB/s.
        """

        # Use provided session or create a new one
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        temp_key_file = None  # Track SSH key file for cleanup
        borg_command_lock = None
        sshfs_cache_lock = None
        # Once a pre-backup hook ran, every way out runs the post-backup
        # hooks once (#1385): what a pre-backup hook stopped is started again.
        pre_hooks_ran = False
        post_hooks_ran = False
        hook_logs = []
        self.active_runs.add(job_id)

        try:
            # Get job
            job = resolve_backup_job(db, job_id)
            if not job:
                logger.error("Job not found", job_id=job_id)
                return

            # Get job/schedule name for notifications
            job_name = _backup_job_name(db, job)

            # Check if this is a remote backup
            if _uses_remote_execution(job):
                logger.info("Delegating to remote backup service", job_id=job_id)
                from app.services.remote_backup_service import remote_backup_service

                # Get repository record
                repo_record = (
                    db.query(Repository).filter(Repository.path == repository).first()
                )
                if not repo_record:
                    raise Exception(f"Repository not found: {repository}")
                effective_upload_ratelimit_kib = (
                    upload_ratelimit_kib
                    if upload_ratelimit_kib is not None
                    else repo_record.upload_ratelimit_kib
                )

                remote_source_paths = (
                    flatten_source_locations(source_locations)
                    if source_locations is not None
                    else source_directories
                    if source_directories is not None
                    else json.loads(repo_record.source_directories or "[]")
                )
                remote_exclude_patterns = (
                    exclude_patterns_override
                    if exclude_patterns_override is not None
                    else json.loads(repo_record.exclude_patterns or "[]")
                )
                remote_compression = compression_override or repo_record.compression
                remote_custom_flags = (
                    custom_flags_override
                    if custom_flags_override is not None
                    else repo_record.custom_flags
                )
                remote_source_connection_id = (
                    source_ssh_connection_id
                    if source_directories is not None
                    else job.source_ssh_connection_id
                )

                # Execute remote backup
                await remote_backup_service.execute_remote_backup(
                    job_id=job_id,
                    source_ssh_connection_id=remote_source_connection_id,
                    repository_id=repo_record.id,
                    source_paths=remote_source_paths,
                    exclude_patterns=remote_exclude_patterns,
                    compression=remote_compression,
                    custom_flags=remote_custom_flags,
                    upload_ratelimit_kib=effective_upload_ratelimit_kib,
                    skip_hooks=skip_hooks,
                )
                return

            # No log files - maximum performance
            # Try to update status - may fail if job was deleted after we queried it
            try:
                job.status = "running"
                job.started_at = datetime.utcnow()
                db.commit()
                mqtt_service.sync_state_with_db(db, reason="backup started")
            except Exception as status_error:
                # Job was deleted while starting - exit gracefully
                logger.warning(
                    "Could not update job to running status (job may have been deleted)",
                    job_id=job_id,
                    error=str(status_error),
                )
                return

            # Build borg create command directly
            # Format: borg create --progress --stats --list REPOSITORY::ARCHIVE PATH [PATH ...]
            # Use local time for archive names so they're meaningful to users
            if not archive_name:
                repo_for_archive_name = None
                try:
                    repo_for_archive_name = (
                        db.query(Repository)
                        .filter(Repository.path == repository)
                        .first()
                    )
                except Exception as e:
                    logger.warning(
                        "Could not look up repository for archive naming",
                        repository=repository,
                        error=str(e),
                    )

                if (
                    repo_for_archive_name
                    and getattr(repo_for_archive_name, "borg_version", 1) == 2
                ):
                    archive_name = "manual-backup"
                else:
                    archive_name = (
                        f"manual-backup-{datetime.now().strftime('%Y-%m-%dT%H:%M:%S')}"
                    )

            # Store archive name on the job for later reference
            try:
                job = resolve_backup_job(db, job_id)
                if job:
                    job.archive_name = archive_name
                    db.commit()
            except Exception as e:
                logger.warning(
                    "Could not save archive_name on job", job_id=job_id, error=str(e)
                )

            # Set environment variables for borg
            env = setup_borg_env()

            # Look up repository record to get passphrase and repository-specific settings.
            # Backup plans may override source/config while still targeting the repository.
            source_paths = None  # No default - must be configured
            exclude_patterns = []  # Default no exclusions
            compression = "lz4"  # Default compression
            effective_upload_ratelimit_kib = upload_ratelimit_kib
            router = None
            normalized_locations = None
            using_source_override = (
                source_directories is not None or source_locations is not None
            )
            try:
                repo_record = (
                    db.query(Repository).filter(Repository.path == repository).first()
                )
                if repo_record:
                    if effective_upload_ratelimit_kib is None:
                        effective_upload_ratelimit_kib = (
                            repo_record.upload_ratelimit_kib
                        )
                    router = BorgRouter(repo_record)
                    # Check if repository is in observability-only mode
                    if repo_record.mode == "observe":
                        error_msg = "Cannot create backups for observability-only repositories. This repository is configured for browsing and restoring existing archives only."
                        logger.error(
                            error_msg, repository=repository, mode=repo_record.mode
                        )
                        raise ValueError(error_msg)
                    # Get compression setting from repository or caller override.
                    if compression_override:
                        compression = compression_override
                        logger.info(
                            "Using compression override",
                            repository=repository,
                            compression=compression,
                        )
                    elif repo_record.compression:
                        compression = repo_record.compression
                        logger.info(
                            "Using compression from repository",
                            repository=repository,
                            compression=compression,
                        )

                    if source_locations is not None:
                        normalized_locations = decode_source_locations(
                            json.dumps(source_locations),
                            source_type="mixed",
                            source_directories=source_directories or [],
                        )
                        source_dirs = flatten_source_locations(normalized_locations)
                        source_paths = self._resolve_grouped_source_paths(
                            db, normalized_locations
                        )
                    elif using_source_override:
                        source_dirs = source_directories or []
                    elif repo_record.source_locations:
                        stored_source_dirs = []
                        if repo_record.source_directories:
                            try:
                                stored_source_dirs = json.loads(
                                    repo_record.source_directories
                                )
                            except json.JSONDecodeError:
                                stored_source_dirs = []
                        normalized_locations = decode_source_locations(
                            repo_record.source_locations,
                            source_ssh_connection_id=repo_record.source_ssh_connection_id,
                            source_directories=stored_source_dirs,
                        )
                        source_dirs = flatten_source_locations(normalized_locations)
                        source_paths = self._resolve_grouped_source_paths(
                            db, normalized_locations
                        )
                    elif repo_record.source_directories:
                        try:
                            source_dirs = json.loads(repo_record.source_directories)
                        except json.JSONDecodeError as e:
                            error_msg = (
                                f"Could not parse source_directories JSON: {str(e)}"
                            )
                            logger.error(error_msg, repository=repository)
                            raise ValueError(error_msg)
                    else:
                        error_msg = "No source directories configured for this repository. Please add source directories in repository settings."
                        logger.error(error_msg, repository=repository)
                        raise ValueError(error_msg)

                    if not source_dirs or not isinstance(source_dirs, list):
                        error_msg = "No source directories configured for this backup."
                        logger.error(error_msg, repository=repository)
                        raise ValueError(error_msg)

                    effective_source_ssh_connection_id = (
                        None
                        if source_locations is not None
                        else source_ssh_connection_id
                        if source_directories is not None
                        else repo_record.source_ssh_connection_id
                    )

                    # Check if this is a remote source (pull-based backup)
                    if source_locations is not None:
                        logger.info(
                            "Using grouped source locations",
                            repository=repository,
                            source_locations=normalized_locations,
                            source_directories=source_paths,
                        )
                    elif normalized_locations is not None:
                        logger.info(
                            "Using stored grouped source locations",
                            repository=repository,
                            source_locations=normalized_locations,
                            source_directories=source_paths,
                        )
                    elif effective_source_ssh_connection_id:
                        from app.database.models import SSHConnection

                        connection = (
                            db.query(SSHConnection)
                            .filter(
                                SSHConnection.id == effective_source_ssh_connection_id
                            )
                            .first()
                        )

                        if connection:
                            # Convert source paths from the SFTP/browsing view into
                            # executable SSH paths for SSHFS mounts.
                            source_paths = [
                                f"ssh://{connection.username}@{connection.host}:{connection.port}{resolve_sshfs_source_path(path, connection.default_path)}"
                                for path in source_dirs
                            ]
                            logger.info(
                                "Using remote source directories (pull-based backup)",
                                repository=repository,
                                connection_id=connection.id,
                                connection_host=connection.host,
                                source_directories=source_paths,
                            )
                        else:
                            error_msg = f"SSH connection {effective_source_ssh_connection_id} not found for remote source"
                            logger.error(error_msg, repository=repository)
                            raise ValueError(
                                _source_preparation_error_message(error_msg)
                            )
                    else:
                        # Local source paths
                        source_paths = source_dirs
                        logger.info(
                            "Using local source directories",
                            repository=repository,
                            source_directories=source_paths,
                        )

                    # Parse exclude patterns from JSON if available, or use caller override.
                    if exclude_patterns_override is not None:
                        exclude_patterns = exclude_patterns_override
                        logger.info(
                            "Using exclude pattern override",
                            repository=repository,
                            exclude_patterns=exclude_patterns,
                        )
                    elif repo_record.exclude_patterns:
                        try:
                            patterns = json.loads(repo_record.exclude_patterns)
                            if (
                                patterns
                                and isinstance(patterns, list)
                                and len(patterns) > 0
                            ):
                                exclude_patterns = patterns
                                logger.info(
                                    "Using exclude patterns from repository",
                                    repository=repository,
                                    exclude_patterns=exclude_patterns,
                                )
                        except json.JSONDecodeError as e:
                            logger.warning(
                                "Could not parse exclude_patterns JSON",
                                repository=repository,
                                error=str(e),
                            )
                else:
                    error_msg = f"Repository record not found in database: {repository}"
                    logger.error(error_msg, repository=repository)
                    raise ValueError(error_msg)
            except ValueError:
                # Re-raise ValueError (from source_directories validation)
                raise
            except Exception as e:
                error_msg = f"Could not look up repository record: {str(e)}"
                logger.error(error_msg, error=str(e))
                raise ValueError(error_msg)

            router.validate_local_repository_access()

            if should_include_restore_canary(repo_record):
                canary_path = ensure_restore_canary(repo_record)
                if str(canary_path) not in source_paths:
                    source_paths = [*source_paths, str(canary_path)]
                    logger.info(
                        "Added restore canary to backup source paths",
                        job_id=job_id,
                        repository_id=repo_record.id,
                        canary_path=str(canary_path),
                    )

            snapshot_source_paths = {
                path
                for location in normalized_locations or []
                if location.get("snapshot")
                for path in location.get("paths") or []
            }
            source_paths_for_existence_check = list(source_paths)

            if normalized_locations is not None:
                (
                    source_paths,
                    _snapshot_plans,
                ) = await self._prepare_filesystem_snapshots(
                    source_paths,
                    normalized_locations,
                    job_id,
                )

            # Use repository path as-is (already contains full SSH URL for SSH repos)
            actual_repository_path = repository

            # Setup SSH-specific configuration if this is an SSH repository
            env, temp_key_file = build_repository_borg_env(
                repo_record,
                db,
                keepalive=True,
                base_env=env,
            )
            # This machine only: lets the image's borg wrapper read every file.
            env.update(read_all_env(read_all))
            if temp_key_file:
                logger.info(
                    "Using SSH key for remote repository",
                    repository=actual_repository_path,
                )

                # Set BORG_REMOTE_PATH if specified (path to borg binary on remote)
                if repo_record.remote_path:
                    env["BORG_REMOTE_PATH"] = repo_record.remote_path
                    logger.info(
                        "Using custom remote borg path",
                        remote_path=repo_record.remote_path,
                        repository=actual_repository_path,
                    )

            if repo_record:
                # not under the post-backup hooks a restart left to run for an
                # earlier backup of this repository (#1429)
                await self.wait_for_post_hooks_after_restart(
                    repository_id=repo_record.id
                )

            # Run pre-backup hooks (script library or inline)
            if repo_record and not skip_hooks:
                logger.info(
                    "Executing pre-backup hooks", job_id=job_id, repository=repository
                )
                # a hook may have started before an error the call raises
                pre_hooks_ran = True
                # as a task, so that `cancel_backup` can end them
                pre_hooks = asyncio.ensure_future(
                    self._execute_hooks(
                        db=db,
                        repo_record=repo_record,
                        hook_type="pre-backup",
                        job_id=job_id,
                    )
                )
                self.pre_hook_tasks[job_id] = pre_hooks
                try:
                    hook_result = await pre_hooks
                except asyncio.CancelledError:
                    if (
                        job_id not in self.cancelled_pre_hooks
                        or asyncio.current_task().cancelling()
                    ):
                        # this task itself was cancelled
                        raise
                    hook_result = None
                finally:
                    del self.pre_hook_tasks[job_id]
                    self.cancelled_pre_hooks.discard(job_id)

                if hook_result is None:
                    logger.info(
                        "Backup cancelled during its pre-backup hooks",
                        job_id=job_id,
                        repository_id=repo_record.id,
                    )
                    # the cancelled hooks may have left the session mid-write
                    db.rollback()
                    post_hooks_ran = True
                    post_hook_error = await self._run_post_hooks_after_early_exit(
                        db, repo_record, job_id, hook_logs
                    )
                    # the cancel wrote the row while the hooks ended
                    refresh_backup_job(db, job)
                    if post_hook_error:
                        job.error_message = (
                            job.error_message + post_hook_error
                            if job.error_message
                            else post_hook_error.lstrip("\n")
                        )
                    job.logs = "\n".join(hook_logs)
                    db.commit()
                    return

                pre_hooks_ran = hook_result["scripts_executed"] > 0

                # Add hook logs
                if hook_result["execution_logs"]:
                    hook_logs.extend(hook_result["execution_logs"])

                logger.info(
                    "Pre-backup hooks completed",
                    scripts_executed=hook_result["scripts_executed"],
                    scripts_failed=hook_result["scripts_failed"],
                    using_library=hook_result["using_library"],
                )

                if not hook_result["success"]:
                    # There are two independent skip mechanisms, but only one can be active per backup
                    # because _run_hook always uses *either* library scripts *or* the inline script —
                    # never both.  Priority within the library path is first-fail-wins: the first
                    # script marked skip_on_failure that fails triggers the skip and the remaining
                    # assignments are not evaluated.

                    # Library-script path: RepositoryScript.skip_on_failure on the assignment
                    # signals a graceful skip (e.g. "not the leader node, stand down").
                    if hook_result.get("should_skip"):
                        skip_script = hook_result.get(
                            "skip_script_name", "pre-backup script"
                        )
                        logger.info(
                            "Backup skipped gracefully by pre-backup script",
                            job_id=job_id,
                            script=skip_script,
                        )
                        # What the pre-backup scripts did, the skipping one
                        # included, is undone by the post-backup hooks that
                        # run "always", as on an agent repository (#1427).
                        post_hooks_ran = True
                        post_error = await self._run_post_hooks_after_early_exit(
                            db,
                            repo_record,
                            job_id,
                            hook_logs,
                            backup_result="skipped",
                        )
                        job.logs = "\n".join(hook_logs)
                        job.completed_at = datetime.utcnow()
                        # a hard failure before the skip is not hidden by it
                        # (#1645): the backup still does not run, but fails
                        pre_failed = hook_result["scripts_failed"] > 0
                        if not post_error and not pre_failed:
                            job.status = "skipped"
                            job.error_message = f"Skipped by '{skip_script}'"
                            db.commit()
                            return
                        # a skip whose cleanup failed is not a graceful one
                        job.status = "failed"
                        job.error_message = (
                            json.dumps(
                                {
                                    "key": "backend.errors.service.preBackupHooksFailed",
                                    "params": {
                                        "failed": hook_result["scripts_failed"],
                                        "total": hook_result["scripts_executed"],
                                    },
                                }
                            )
                            + post_error
                            if pre_failed
                            else post_error.lstrip("\n")
                        )
                        db.commit()
                        try:
                            await notification_service.send_backup_failure(
                                db, repository, job.error_message, job_id, job_name
                            )
                        except Exception as e:
                            logger.warning(
                                "Failed to send backup failure notification",
                                error=str(e),
                            )
                        return

                    # Inline-script path: Repository.skip_on_hook_failure on the repo itself.
                    # Only reached when no library scripts are assigned (using_library=False).
                    if not hook_result.get("using_library") and getattr(
                        repo_record, "skip_on_hook_failure", False
                    ):
                        logger.info(
                            "Backup skipped gracefully by inline pre-backup script",
                            job_id=job_id,
                        )
                        job.status = "skipped"
                        job.error_message = "Skipped by pre-backup script"
                        job.logs = "\n".join(hook_logs)
                        job.completed_at = datetime.utcnow()
                        db.commit()
                        return

                    error_msg = json.dumps(
                        {
                            "key": "backend.errors.service.preBackupHooksFailed",
                            "params": {
                                "failed": hook_result["scripts_failed"],
                                "total": hook_result["scripts_executed"],
                            },
                        }
                    )
                    logger.error(
                        "Pre-backup hooks failed",
                        job_id=job_id,
                        scripts_failed=hook_result["scripts_failed"],
                        scripts_executed=hook_result["scripts_executed"],
                    )

                    # Check if we should continue or abort
                    if not repo_record.continue_on_hook_failure:
                        if pre_hooks_ran:
                            post_hooks_ran = True
                            error_msg += await self._run_post_hooks_after_early_exit(
                                db, repo_record, job_id, hook_logs
                            )
                        job.status = "failed"
                        job.error_message = error_msg
                        job.logs = "\n".join(hook_logs)
                        job.completed_at = datetime.utcnow()
                        db.commit()

                        # Send failure notification for pre-hook failure
                        try:
                            await notification_service.send_backup_failure(
                                db, repository, error_msg, job_id, job_name
                            )
                        except Exception as e:
                            logger.warning(
                                "Failed to send backup failure notification",
                                error=str(e),
                            )

                        return
                    else:
                        logger.warning(
                            "Pre-backup hooks failed but continuing anyway",
                            job_id=job_id,
                            continue_on_failure=True,
                        )

            self._validate_local_source_paths_exist(
                source_paths_for_existence_check,
                skip_paths=snapshot_source_paths,
                read_all=read_all,
            )

            if repo_record and repo_record.id:
                sshfs_cache_lock = await acquire_repository_command_lock(
                    repo_record.id,
                    scope="sshfs-cache",
                )
                logger.info(
                    "Acquired repository SSHFS cache lock for backup",
                    job_id=job_id,
                    repository_id=repo_record.id,
                )
                refresh_backup_job(db, job)
                if job.status == "cancelled":
                    logger.info(
                        "Backup cancelled while waiting for repository SSHFS cache lock",
                        job_id=job_id,
                        repository_id=repo_record.id,
                    )
                    if pre_hooks_ran:
                        post_hooks_ran = True
                        post_hook_error = await self._run_post_hooks_after_early_exit(
                            db, repo_record, job_id, hook_logs
                        )
                        if post_hook_error:
                            job.error_message = (
                                job.error_message + post_hook_error
                                if job.error_message
                                else post_hook_error.lstrip("\n")
                            )
                        job.logs = "\n".join(hook_logs)
                        db.commit()
                    return

            # Calculate total expected size of source directories in background
            # This runs asynchronously without blocking backup start
            # Progress percentage will update when calculation completes
            logger.info(
                "Starting background calculation of source directories size",
                source_paths=source_paths,
                job_id=job_id,
                exclude_patterns=exclude_patterns,
            )
            asyncio.create_task(
                self._calculate_and_update_size_background(
                    job_id, source_paths, exclude_patterns
                )
            )

            # Prepare source paths: mount SSH URLs via SSHFS
            logger.info(
                "Preparing source paths (mounting SSH URLs if needed)",
                source_paths=source_paths,
                source_connection_id=effective_source_ssh_connection_id,
                job_id=job_id,
            )
            processed_source_paths, ssh_mount_info = await self._prepare_source_paths(
                source_paths,
                job_id,
                source_connection_id=effective_source_ssh_connection_id,
                stable_sshfs_temp_root=stable_sshfs_temp_root(
                    repo_record.id if repo_record else None
                ),
            )
            if not processed_source_paths:
                logger.error(
                    "No valid source paths after processing (all SSH mounts failed?)",
                    job_id=job_id,
                )
                error_msg = json.dumps(
                    {"key": "backend.errors.service.failedPrepareSourcePaths"}
                )
                if pre_hooks_ran:
                    post_hooks_ran = True
                    error_msg += await self._run_post_hooks_after_early_exit(
                        db, repo_record, job_id, hook_logs
                    )
                    job.logs = "\n".join(hook_logs)
                job.status = "failed"
                job.error_message = error_msg
                job.completed_at = datetime.utcnow()
                db.commit()
                mqtt_service.sync_state_with_db(
                    db, reason="backup failed: no valid source paths"
                )

                # This early return never reaches the shared failure epilogue,
                # so the notification has to go out here.
                try:
                    await notification_service.send_backup_failure(
                        db, repository, job.error_message, job_id, job_name
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to send backup failure notification",
                        error=str(e),
                    )

                return
            logger.info(
                "Source paths prepared",
                original_count=len(source_paths),
                processed_count=len(processed_source_paths),
                ssh_mount_count=len(ssh_mount_info),
                job_id=job_id,
            )

            custom_flags_text = (
                custom_flags_override
                if custom_flags_override is not None
                else repo_record.custom_flags
                if repo_record
                else None
            )
            # A stored value the allowlist rejects fails the job here.
            custom_flag_list = parse_borg_flags(custom_flags_text, "create")
            if read_all:
                custom_flag_list = with_self_backup_comment(custom_flag_list, db)
            if custom_flag_list:
                logger.info(
                    "Added custom flags to borg create command",
                    job_id=job_id,
                    custom_flags=custom_flag_list,
                )

            cmd = router.build_backup_create_command(
                repository_path=actual_repository_path,
                archive_name=archive_name,
                compression=compression,
                exclude_patterns=exclude_patterns,
                custom_flags=custom_flag_list,
                upload_ratelimit_kib=effective_upload_ratelimit_kib,
            )
            # Only the create carries it, not the archive info that follows
            create_env = {
                **env,
                **router.backup_environment(effective_upload_ratelimit_kib),
            }

            backup_paths, backup_cwd = self._resolve_backup_command_paths(
                processed_source_paths,
                ssh_mount_info,
                job_id,
            )

            # Add all source paths to the command
            for source in backup_paths:
                validate_source(source)
            cmd.extend(backup_paths)

            logger.info(
                "Starting borg backup",
                job_id=job_id,
                repository=actual_repository_path,
                archive=archive_name,
                cwd=backup_cwd,
                command=" ".join(cmd),
            )

            # Send backup start notification (size will be updated by background task)
            try:
                await notification_service.send_backup_start(
                    db, repository, archive_name, source_paths, None, job_name
                )
            except Exception as e:
                logger.warning("Failed to send backup start notification", error=str(e))

            if repo_record and repo_record.id:
                borg_command_lock = await acquire_repository_command_lock(
                    repo_record.id
                )
                logger.info(
                    "Acquired repository command lock for borg backup",
                    job_id=job_id,
                    repository_id=repo_record.id,
                )
                refresh_backup_job(db, job)
                if job.status == "cancelled":
                    logger.info(
                        "Backup cancelled while waiting for repository command lock",
                        job_id=job_id,
                        repository_id=repo_record.id,
                    )
                    if pre_hooks_ran:
                        post_hooks_ran = True
                        post_hook_error = await self._run_post_hooks_after_early_exit(
                            db, repo_record, job_id, hook_logs
                        )
                        if post_hook_error:
                            job.error_message = (
                                job.error_message + post_hook_error
                                if job.error_message
                                else post_hook_error.lstrip("\n")
                            )
                        job.logs = "\n".join(hook_logs)
                        db.commit()
                    return

            # While Borg runs, the session and the job's rows are used in
            # threads only, one turn at a time; the loop keeps plain values.
            turns = JobSessionTurns(db, job_id=job_id, job_type="backup")
            live = _LiveProgress(job)
            # The session's read ends here, and with it its hold on a pooled
            # connection: what waits for one in a thread meanwhile must not
            # wait for the connection of a job whose own turn waits behind
            # it. Before Borg is started: a rollback that fails must not
            # leave a Borg behind that nothing follows.
            db.rollback()

            # Execute command - NO LOG FILE FOR MAXIMUM PERFORMANCE
            process = await asyncio.create_subprocess_exec(
                *with_lock_wait(cmd, create_env),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,  # Merge stderr into stdout
                env=create_env,
                cwd=backup_cwd,  # Use cwd for SSH mounts to get cleaner archive paths
            )
            process_wait_task = asyncio.get_running_loop().create_task(process.wait())

            # Track this process so it can be cancelled
            self.running_processes[job_id] = process
            # A cancel that landed after the last look and before this found
            # nothing to stop: end Borg now, before it can write an archive.
            stop_early = (
                asyncio.ensure_future(terminate_process(process, job_id, "backup"))
                if job_id in self.cancel_requested
                else None
            )

            # Flag to track cancellation
            cancelled = False

            # Track captured exit code from log messages (e.g., rc 105)
            # This is used if process.returncode is 0 but borg actually exited with a warning code
            captured_exit_code = None

            # Performance optimization: Batch database commits
            last_commit_time = asyncio.get_event_loop().time()
            live_progress_exposed = False

            # In-memory circular log buffer (for UI streaming)
            log_buffer = []
            MAX_BUFFER_SIZE = 1000  # Keep last 1000 lines (~100KB RAM)
            # Snapshot the count of pre-backup hook lines collected so far.
            # Used later to distinguish pre-hook lines from post-hook lines.
            pre_hook_count = len(hook_logs)

            # Store buffer reference for external access (Activity page)
            self.log_buffers[job_id] = log_buffer
            logger.info(
                "Created log buffer for job", job_id=job_id, buffer_id=id(log_buffer)
            )

            # Create temporary log file to capture ALL logs (not just buffer)
            temp_log_file = (
                self.log_dir
                / f"backup_job_{job_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
            )
            log_file_handle = None
            try:
                # 64KB buffer - optimal for log files, reduces disk I/O without excessive memory use
                log_file_handle = open(temp_log_file, "w", buffering=65536)
            except Exception as e:
                logger.warning(
                    "Failed to create log file, logs will only be in memory",
                    job_id=job_id,
                    error=str(e),
                )
                temp_log_file = None

            # Prepend pre-backup hook output so it appears at the top of the running
            # log view (the buffer is what get_job_logs reads for in-progress jobs).
            if hook_logs:
                log_buffer.extend(hook_logs)
                if log_file_handle:
                    for line in hook_logs:
                        log_file_handle.write(line + "\n")

            # Smart current_file tracking: Only show files taking >3 seconds
            file_start_times = {}  # Track when each file started processing
            last_shown_file = None

            # Speed tracking: Moving average over 30-second window
            speed_tracking = []  # List of (timestamp, original_size) tuples
            SPEED_WINDOW_SECONDS = 30  # Calculate speed over last 30 seconds

            def write_progress_turn(snapshot):
                snapshot.apply_to(job)
                db.commit()
                return job.total_expected_size

            async def write_progress(snapshot):
                expected = await turns.attempt(write_progress_turn, snapshot)
                if expected is not TURN_MISSED:
                    live.total_expected_size = expected

            def start_progress_write() -> None:
                """Begin a progress write with what is current now, not
                with what is when it gets its turn. While the previous one
                is still under way this one follows it instead, with what
                is current then."""
                turns.start(lambda: write_progress(live.copy()))

            def read_job_state_turn():
                refresh_backup_job(db, job)
                return job.status, job.total_expected_size

            async def sync_progress_state():
                """The MQTT state sync reads in a turn and publishes here,
                on the loop, where every other state sync publishes. What it
                read is dropped when another state sync has overtaken it
                meanwhile (`MQTTService.begin_state_sync`); it may have been
                the newer state, so it reads once more then."""
                for _ in range(2):
                    pending = mqtt_service.begin_state_sync(
                        reason="backup progress update"
                    )
                    if pending is None:
                        return
                    read = await turns.attempt(mqtt_service.read_state, pending, db)
                    if read is TURN_MISSED:
                        return
                    mqtt_service.publish_read_state(pending)
                    if not pending.overtaken:
                        return

            async def check_cancellation():
                """Periodic heartbeat to check for cancellation independent of log output"""
                nonlocal cancelled
                while not cancelled and not process_wait_task.done():
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(process_wait_task),
                            timeout=CANCELLATION_HEARTBEAT_INTERVAL,
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
                    state = await turns.heartbeat(read_job_state_turn)
                    if state is TURN_MISSED:
                        continue
                    status, live.total_expected_size = state
                    if status == "cancelled":
                        logger.info(
                            "Backup job cancelled (heartbeat), terminating process",
                            job_id=job_id,
                        )
                        cancelled = True
                        await terminate_process(process, job_id, "backup")
                        break

            async def stream_logs():
                """Stream log output from process and parse JSON progress"""
                nonlocal \
                    cancelled, \
                    last_commit_time, \
                    last_shown_file, \
                    speed_tracking, \
                    captured_exit_code, \
                    live_progress_exposed
                try:
                    async for line in process.stdout:
                        line_str = line.decode("utf-8", errors="replace").strip()

                        # Write to full log file (captures ALL logs for download)
                        if log_file_handle:
                            try:
                                log_file_handle.write(line_str + "\n")
                            except Exception:
                                pass  # Silently ignore write errors to avoid breaking backup

                        # Add to in-memory circular log buffer (for UI streaming)
                        log_buffer.append(line_str)
                        if len(log_buffer) > MAX_BUFFER_SIZE:
                            log_buffer.pop(0)  # Remove oldest line

                        if cancelled:
                            # Read on to the end: the exit is only reported
                            # once the pipe is closed. The lines are kept: a
                            # Borg that finished before the signal reached it
                            # still prints its result document (#1727).
                            continue

                        # Debug: Log first line added to buffer
                        if len(log_buffer) == 1:
                            logger.info(
                                "First log line added to buffer",
                                job_id=job_id,
                                buffer_id=id(log_buffer),
                            )

                        # Parse Borg progress output from the shared JSON contract
                        # used by Borg create with --log-json.
                        try:
                            if line_str and line_str[0] == "{":
                                json_msg = json.loads(line_str)
                                msg_type = json_msg.get("type")

                                # Parse archive_progress messages for real-time stats
                                if msg_type == "archive_progress":
                                    # Update size/file stats (in memory, no DB write yet)
                                    live.original_size = json_msg.get(
                                        "original_size", 0
                                    )
                                    live.compressed_size = json_msg.get(
                                        "compressed_size", 0
                                    )
                                    live.deduplicated_size = json_msg.get(
                                        "deduplicated_size", 0
                                    )
                                    live.nfiles = json_msg.get("nfiles", 0)

                                    # Calculate backup speed using moving average (30-second window)
                                    if live.original_size > 0:
                                        current_time = asyncio.get_event_loop().time()

                                        # Add current data point
                                        speed_tracking.append(
                                            (current_time, live.original_size)
                                        )

                                        # Remove data points older than window
                                        speed_tracking[:] = [
                                            (t, s)
                                            for t, s in speed_tracking
                                            if current_time - t <= SPEED_WINDOW_SECONDS
                                        ]

                                        # Calculate speed from moving average (need at least 2 data points)
                                        if len(speed_tracking) >= 2:
                                            time_diff = (
                                                speed_tracking[-1][0]
                                                - speed_tracking[0][0]
                                            )
                                            size_diff = (
                                                speed_tracking[-1][1]
                                                - speed_tracking[0][1]
                                            )

                                            if time_diff > 0 and size_diff > 0:
                                                # Speed in MB/s
                                                live.backup_speed = (
                                                    size_diff / (1024 * 1024)
                                                ) / time_diff
                                            elif time_diff > 0:
                                                # No size change yet (early in backup or deduplication)
                                                live.backup_speed = 0.0

                                        # Calculate progress percentage if we have expected size
                                        if (
                                            live.total_expected_size
                                            and live.total_expected_size > 0
                                        ):
                                            live.progress_percent = min(
                                                100.0,
                                                (
                                                    live.original_size
                                                    / live.total_expected_size
                                                )
                                                * 100.0,
                                            )

                                            # Calculate estimated time remaining (in seconds)
                                            remaining_bytes = (
                                                live.total_expected_size
                                                - live.original_size
                                            )
                                            if (
                                                remaining_bytes > 0
                                                and live.backup_speed > 0
                                            ):
                                                # Speed is in MB/s, convert remaining bytes to MB
                                                remaining_mb = remaining_bytes / (
                                                    1024 * 1024
                                                )
                                                live.estimated_time_remaining = int(
                                                    remaining_mb / live.backup_speed
                                                )
                                            else:
                                                live.estimated_time_remaining = 0

                                    # SMART CURRENT_FILE TRACKING: Only show files taking >3 seconds
                                    current_path = json_msg.get("path", "")
                                    if current_path:
                                        current_time = asyncio.get_event_loop().time()

                                        # Track when this file started
                                        if current_path not in file_start_times:
                                            file_start_times[current_path] = (
                                                current_time
                                            )

                                        # Check how long this file has been processing
                                        file_duration = (
                                            current_time
                                            - file_start_times[current_path]
                                        )

                                        if file_duration > 3.0:
                                            # Large/slow file - worth showing to user
                                            if current_path != live.current_file:
                                                live.current_file = current_path
                                                last_shown_file = current_path
                                                # Write at once so frontend sees it on next poll
                                                start_progress_write()
                                                last_commit_time = (
                                                    asyncio.get_event_loop().time()
                                                )
                                        elif current_path != last_shown_file:
                                            # Fast file - don't show it, keep showing last large file or clear it
                                            if (
                                                last_shown_file
                                                and last_shown_file
                                                not in file_start_times
                                            ):
                                                # Last shown file is done, clear the display
                                                live.current_file = None
                                                last_shown_file = None

                                        # Clean up old file tracking (keep memory usage low)
                                        if len(file_start_times) > 100:
                                            # Remove files we finished more than 10 seconds ago
                                            old_files = [
                                                f
                                                for f, t in file_start_times.items()
                                                if current_time - t > 10.0
                                                and f != current_path
                                            ]
                                            for old_file in old_files:
                                                del file_start_times[old_file]

                                    # Check if finished
                                    finished = json_msg.get("finished", False)
                                    if finished:
                                        # Archive is complete
                                        live.progress = 100
                                        live.progress_percent = 100.0
                                        logger.info(
                                            "Archive creation finished", job_id=job_id
                                        )
                                    else:
                                        # Show indeterminate progress (1%) while backup is running
                                        if not live.progress and live.original_size > 0:
                                            live.progress = 1
                                            live.progress_percent = 1.0

                                    # Persist the first live progress snapshot immediately so
                                    # polling clients can observe a running job before short
                                    # backups complete and roll straight into the terminal state.
                                    has_live_progress = any(
                                        [
                                            (live.original_size or 0) > 0,
                                            (live.nfiles or 0) > 0,
                                            bool(live.current_file),
                                            (live.backup_speed or 0) > 0,
                                        ]
                                    )
                                    if has_live_progress and not live_progress_exposed:
                                        start_progress_write()
                                        live_progress_exposed = True
                                        last_commit_time = (
                                            asyncio.get_event_loop().time()
                                        )

                                    # PERFORMANCE OPTIMIZATION: Batched commits (every 3 seconds)
                                    current_time = asyncio.get_event_loop().time()
                                    if (
                                        current_time - last_commit_time
                                        >= PROGRESS_WRITE_INTERVAL
                                    ):
                                        start_progress_write()
                                        last_commit_time = current_time
                                        logger.debug(
                                            "Batched commit: progress update",
                                            job_id=job_id,
                                            nfiles=live.nfiles,
                                            original_size=live.original_size,
                                        )

                                # Parse progress_percent messages for percentage
                                elif msg_type == "progress_percent":
                                    finished = json_msg.get("finished", False)
                                    if finished:
                                        live.progress_percent = 100
                                        live.progress = 100
                                    else:
                                        current = json_msg.get("current", 0)
                                        total = json_msg.get("total", 1)
                                        if total > 0:
                                            progress_value = int(
                                                (current / total) * 100
                                            )
                                            live.progress_percent = progress_value
                                            live.progress = progress_value

                                    # Batched commit (no immediate commit)
                                    current_time = asyncio.get_event_loop().time()
                                    if (
                                        current_time - last_commit_time
                                        >= PROGRESS_WRITE_INTERVAL
                                    ):
                                        start_progress_write()
                                        last_commit_time = current_time

                                # Parse file_status messages for current file
                                elif msg_type == "file_status":
                                    status = json_msg.get("status", "")
                                    path = json_msg.get("path", "")
                                    if path:
                                        # Apply same smart filtering
                                        file_duration = (
                                            asyncio.get_event_loop().time()
                                            - file_start_times.get(
                                                path, asyncio.get_event_loop().time()
                                            )
                                        )
                                        if file_duration > 3.0:
                                            live.current_file = f"[{status}] {path}"
                                            last_shown_file = path

                                # Parse log_message for errors with msgid
                                elif msg_type == "log_message":
                                    levelname = json_msg.get("levelname", "")
                                    message = json_msg.get("message", "")
                                    msgid = json_msg.get("msgid", "")

                                    if levelname in ["ERROR", "CRITICAL"] and msgid:
                                        # Store error msgid for later use
                                        if job_id not in self.error_msgids:
                                            self.error_msgids[job_id] = []
                                        self.error_msgids[job_id].append(
                                            {
                                                "msgid": msgid,
                                                "message": message,
                                                "levelname": levelname,
                                            }
                                        )
                                        logger.error(
                                            "Borg error detected",
                                            job_id=job_id,
                                            msgid=msgid,
                                            message=message,
                                        )

                                    # Also capture exit code from warning messages (e.g., "terminating with warning status, rc 105")
                                    if levelname == "WARNING" and "rc " in message:
                                        rc_match = re.search(r"rc\s+(\d+)", message)
                                        if rc_match:
                                            captured_rc = int(rc_match.group(1))
                                            # Store captured exit code for later status determination
                                            # This will be used if process.returncode is 0 but borg actually exited with a warning
                                            captured_exit_code = captured_rc
                                            logger.info(
                                                "Captured exit code from log message",
                                                job_id=job_id,
                                                exit_code=captured_rc,
                                                message=message,
                                            )

                        except (json.JSONDecodeError, ValueError):
                            pass
                        except Exception as e:
                            logger.warning(
                                "Failed to parse JSON progress",
                                job_id=job_id,
                                error=str(e),
                                line=line_str[:100],
                            )

                except asyncio.CancelledError:
                    logger.info("Log streaming cancelled", job_id=job_id)
                    raise

            # Define a task to periodically sync state with DB for MQTT
            async def periodic_sync_state():
                """Periodically sync state with DB for MQTT progress updates"""
                nonlocal cancelled
                try:
                    while not cancelled and not process_wait_task.done():
                        # Sync state with DB every 15 seconds to publish progress updates
                        try:
                            await sync_progress_state()
                        except Exception as e:
                            # best effort, as the turns: the next one syncs
                            logger.warning(
                                "MQTT progress sync failed",
                                job_id=job_id,
                                error=str(e),
                            )
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(process_wait_task),
                                timeout=PROGRESS_SYNC_INTERVAL,
                            )
                            break
                        except asyncio.TimeoutError:
                            pass
                except asyncio.CancelledError:
                    logger.info("Periodic sync state task cancelled", job_id=job_id)
                    raise
                except Exception as e:
                    logger.error(
                        "Error in periodic sync state task", job_id=job_id, error=str(e)
                    )

            async def stop_borg():
                nonlocal cancelled
                logger.info("Backup task cancelled", job_id=job_id)
                cancelled = True
                await terminate_process(process, job_id, "backup")

            async def write_last_progress():
                await write_progress(live.copy())
                logger.debug("Final progress write completed", job_id=job_id)

            # Run all tasks concurrently; the last state is written after the
            # write still under way, also for a task that is cancelled.
            await turns.follow(
                check_cancellation(),
                stream_logs(),
                periodic_sync_state(),
                stop=stop_borg,
                last=write_last_progress,
            )

            # Wait for process to complete if not already terminated
            if not process_wait_task.done():
                await process_wait_task

            # No turn runs any more: the rows are the loop's again, with the
            # last progress on them whether or not its turn got through. A
            # cancel may have written the row meanwhile.
            refresh_backup_job(db, job)
            live.apply_to(job)

            # The archive Borg made, by id, when the create command printed
            # its --json result (Borg 2): the post-backup restore check
            # targets that exact archive (#1232).
            created_archive_id = _parse_created_archive_id(log_buffer)
            if created_archive_id:
                job.archive_id = created_archive_id
            _apply_created_archive_stats(job, log_buffer)

            def publish_terminal_state(reason: str):
                """Persist a terminal state before slow post-processing runs."""
                if job.completed_at is None:
                    job.completed_at = datetime.utcnow()
                db.commit()
                mqtt_service.sync_state_with_db(db, reason=reason)

            # Use the actual exit code from the process, or fall back to captured code from logs
            # This handles cases where borg sends the exit code in log messages but process.returncode is 0
            actual_returncode = process.returncode
            if (
                actual_returncode == 0
                and captured_exit_code is not None
                and captured_exit_code != 0
            ):
                # Process exited with 0 but logs indicated a different code (e.g., 105 for warnings)
                logger.info(
                    "Using exit code from log messages instead of process return code",
                    job_id=job_id,
                    process_returncode=actual_returncode,
                    captured_exit_code=captured_exit_code,
                )
                actual_returncode = captured_exit_code

            if borg_command_lock is not None:
                borg_command_lock.release()
                borg_command_lock = None
                logger.info(
                    "Released repository command lock for borg backup",
                    job_id=job_id,
                    repository_id=repo_record.id if repo_record else None,
                )

            # A cancel makes a cancelled backup only when it stopped Borg. A
            # Borg that finished before the signal reached it, with or without
            # a warning, has written its archive, and keeps its verdict (#1727).
            cancel_seen = (
                cancelled
                or job_id in self.cancel_requested
                or job.status == "cancelled"
            )
            borg_stopped = actual_returncode != 0 and not is_borg_warning_exit_code(
                actual_returncode
            )
            if cancel_seen and not borg_stopped:
                logger.info(
                    "Borg finished before the cancel reached it",
                    job_id=job_id,
                    returncode=actual_returncode,
                )
                if job.error_message in CANCEL_MESSAGES:
                    job.error_message = None

            # Update job status using modern exit codes
            # 0 = success, 1 = warning (legacy), 2 = error (legacy)
            # Modern: 0 = success, 3-99 = errors, 100-127 = warnings
            if cancel_seen and borg_stopped:
                logger.info("Backup job was cancelled", job_id=job_id)
                job.status = "cancelled"
                if job.error_message not in CANCEL_MESSAGES:
                    job.error_message = CANCELLED_BY_USER
                publish_terminal_state("backup cancelled")
                if repo_record and not skip_hooks:
                    logger.info(
                        "Executing post-backup hooks (cancelled case)",
                        job_id=job_id,
                        repository=repository,
                    )
                    post_hooks_ran = True
                    hook_result = await self._execute_hooks(
                        db=db,
                        repo_record=repo_record,
                        hook_type="post-backup",
                        backup_result="failure",
                        job_id=job_id,
                    )

                    if hook_result["execution_logs"]:
                        hook_logs.extend(hook_result["execution_logs"])

                    logger.info(
                        "Post-backup hooks completed (cancelled case)",
                        scripts_executed=hook_result["scripts_executed"],
                        scripts_failed=hook_result["scripts_failed"],
                        using_library=hook_result["using_library"],
                    )

                    if not hook_result["success"]:
                        logger.warning(
                            "Post-backup hooks failed after cancellation",
                            job_id=job_id,
                            scripts_failed=hook_result["scripts_failed"],
                        )
            elif actual_returncode == 0:
                job.status = "completed"
                job.progress = 100
                publish_terminal_state("backup completed: borg create finished")
                # Update archive statistics with final deduplicated size
                await self._update_archive_stats(
                    db, job_id, repository, archive_name, env
                )
                rclone_sync_ok = await self._sync_rclone_after_borg(
                    db, repo_record, job
                )
                backup_result_for_hooks = "success" if rclone_sync_ok else "warning"

                # Run post-backup hooks (script library or inline)
                post_hook_failed = False
                if repo_record and not skip_hooks:
                    logger.info(
                        "Executing post-backup hooks",
                        job_id=job_id,
                        repository=repository,
                    )
                    post_hooks_ran = True
                    hook_result = await self._execute_hooks(
                        db=db,
                        repo_record=repo_record,
                        hook_type="post-backup",
                        backup_result=backup_result_for_hooks,
                        job_id=job_id,
                    )

                    # Add hook logs
                    if hook_result["execution_logs"]:
                        hook_logs.extend(hook_result["execution_logs"])

                    logger.info(
                        "Post-backup hooks completed",
                        scripts_executed=hook_result["scripts_executed"],
                        scripts_failed=hook_result["scripts_failed"],
                        using_library=hook_result["using_library"],
                    )

                    if not hook_result["success"]:
                        post_hook_failed = True
                        logger.warning(
                            "Post-backup hooks failed",
                            job_id=job_id,
                            scripts_failed=hook_result["scripts_failed"],
                        )
                        # Mark as failed if post-hooks fail
                        job.status = "failed"
                        job.error_message = json.dumps(
                            {
                                "key": "backend.errors.service.postBackupHooksFailed",
                                "params": {
                                    "failed": hook_result["scripts_failed"],
                                    "total": hook_result["scripts_executed"],
                                },
                            }
                        )
                        publish_terminal_state("backup failed after post-backup hooks")

                # Send notification after post-hook completes
                if post_hook_failed:
                    # The shared epilogue sends the failure notification once.
                    pass
                else:
                    # Send notification after successful Borg and optional rclone mirror.
                    try:
                        stats = {
                            "original_size": job.original_size,
                            "compressed_size": job.compressed_size,
                            "deduplicated_size": job.deduplicated_size,
                        }
                        if backup_result_for_hooks == "warning":
                            await notification_service.send_backup_warning(
                                db,
                                repository,
                                archive_name,
                                job.error_message,
                                stats,
                                job.completed_at,
                                job_name,
                                started_at=job.started_at,
                                nfiles=job.nfiles,
                            )
                        else:
                            await notification_service.send_backup_success(
                                db,
                                repository,
                                archive_name,
                                stats,
                                job.completed_at,
                                job_name,
                                started_at=job.started_at,
                                nfiles=job.nfiles,
                            )
                    except Exception as e:
                        logger.warning(
                            "Failed to send backup notification", error=str(e)
                        )

            elif is_borg_warning_exit_code(actual_returncode):
                # Warning (legacy exit code 1 or modern exit codes 100-127)
                job.status = "completed_with_warnings"
                job.progress = 100
                job.error_message = json.dumps(
                    {
                        "key": "backend.errors.service.backupCompletedWithWarning",
                        "params": {"exitCode": actual_returncode},
                    }
                )
                logger.warning(
                    "Backup completed with warning",
                    job_id=job_id,
                    exit_code=actual_returncode,
                )
                publish_terminal_state(
                    "backup completed with warnings: borg create finished"
                )
                # Update archive statistics with final deduplicated size
                await self._update_archive_stats(
                    db, job_id, repository, archive_name, env
                )
                await self._sync_rclone_after_borg(db, repo_record, job)

                # Run post-backup hooks even with warnings (script library or inline)
                post_hook_failed = False
                if repo_record and not skip_hooks:
                    logger.info(
                        "Executing post-backup hooks (warning case)",
                        job_id=job_id,
                        repository=repository,
                    )
                    post_hooks_ran = True
                    hook_result = await self._execute_hooks(
                        db=db,
                        repo_record=repo_record,
                        hook_type="post-backup",
                        backup_result="warning",
                        job_id=job_id,
                    )

                    # Add hook logs
                    if hook_result["execution_logs"]:
                        hook_logs.extend(hook_result["execution_logs"])

                    logger.info(
                        "Post-backup hooks completed (warning case)",
                        scripts_executed=hook_result["scripts_executed"],
                        scripts_failed=hook_result["scripts_failed"],
                        using_library=hook_result["using_library"],
                    )

                    if not hook_result["success"]:
                        post_hook_failed = True
                        logger.warning(
                            "Post-backup hooks failed",
                            job_id=job_id,
                            scripts_failed=hook_result["scripts_failed"],
                        )
                        # Mark as failed if post-hooks fail
                        job.status = "failed"
                        job.error_message = json.dumps(
                            {
                                "key": "backend.errors.service.backupWarningPostHooksFailed",
                                "params": {
                                    "failed": hook_result["scripts_failed"],
                                    "total": hook_result["scripts_executed"],
                                },
                            }
                        )
                        publish_terminal_state(
                            "backup failed after warning post-backup hooks"
                        )

                # Send notification after post-hook completes (for warning case)
                if post_hook_failed:
                    # The shared epilogue sends the failure notification once.
                    pass
                else:
                    # Send warning notification (backup completed with warnings but post-hook succeeded)
                    try:
                        stats = {
                            "original_size": job.original_size,
                            "compressed_size": job.compressed_size,
                            "deduplicated_size": job.deduplicated_size,
                        }
                        await notification_service.send_backup_warning(
                            db,
                            repository,
                            archive_name,
                            job.error_message,
                            stats,
                            job.completed_at,
                            job_name,
                            started_at=job.started_at,
                            nfiles=job.nfiles,
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to send backup warning notification", error=str(e)
                        )
            else:
                job.status = "failed"
                # Build comprehensive error message with msgid details
                error_parts = []
                lock_error_detected = False

                # Check if we have captured error msgids
                if job_id in self.error_msgids and self.error_msgids[job_id]:
                    # Use the first critical error or the first error
                    errors = self.error_msgids[job_id]
                    primary_error = next(
                        (e for e in errors if e["levelname"] == "CRITICAL"), errors[0]
                    )

                    # Check if this is a lock error (checks msgid and exit code)
                    if is_lock_error(
                        exit_code=actual_returncode, msgid=primary_error["msgid"]
                    ):
                        lock_error_detected = True
                        # Store repository path in error message for easy access
                        error_parts.append(f"LOCK_ERROR::{repository}")

                    # Format error with details and suggestions
                    formatted_error = format_error_message(
                        msgid=primary_error["msgid"],
                        original_message=primary_error["message"],
                        exit_code=actual_returncode,
                    )
                    error_parts.append(formatted_error)

                    # Add additional errors if present
                    if len(errors) > 1:
                        error_parts.append(
                            json.dumps(
                                {
                                    "key": "backend.errors.borg.additionalErrors",
                                    "params": {"count": len(errors) - 1},
                                }
                            )
                        )
                else:
                    # Fallback to simple exit code message
                    error_parts.append(
                        format_error_message(exit_code=actual_returncode)
                    )

                job.error_message = "\n".join(error_parts)
                publish_terminal_state("backup failed")

                # Log lock error for visibility
                if lock_error_detected:
                    msgid = (
                        primary_error["msgid"]
                        if job_id in self.error_msgids and self.error_msgids[job_id]
                        else None
                    )
                    logger.warning(
                        "Backup failed due to lock error",
                        job_id=job_id,
                        repository=repository,
                        msgid=msgid,
                        borg_exit_code=actual_returncode,
                    )

                # Run post-backup hooks on FAILURE (solves #85!)
                # Scripts with run_on='failure' or run_on='always' will execute
                if repo_record and not skip_hooks:
                    logger.info(
                        "Executing post-backup hooks (failure case)",
                        job_id=job_id,
                        repository=repository,
                    )
                    post_hooks_ran = True
                    hook_result = await self._execute_hooks(
                        db=db,
                        repo_record=repo_record,
                        hook_type="post-backup",
                        backup_result="failure",
                        job_id=job_id,
                    )

                    # Add hook logs
                    if hook_result["execution_logs"]:
                        hook_logs.extend(hook_result["execution_logs"])

                    logger.info(
                        "Post-backup hooks completed (failure case)",
                        scripts_executed=hook_result["scripts_executed"],
                        scripts_failed=hook_result["scripts_failed"],
                        using_library=hook_result["using_library"],
                    )

                    if not hook_result["success"]:
                        logger.warning(
                            "Post-backup hooks also failed",
                            job_id=job_id,
                            scripts_failed=hook_result["scripts_failed"],
                        )
                        # Append hook failure to error message
                        job.error_message += "\n" + json.dumps(
                            {
                                "key": "backend.errors.service.postBackupHooksAlsoFailed",
                                "params": {
                                    "failed": hook_result["scripts_failed"],
                                    "total": hook_result["scripts_executed"],
                                },
                            }
                        )
                    else:
                        logger.info(
                            "Post-backup hooks executed successfully despite backup failure",
                            job_id=job_id,
                        )

            if job.completed_at is None:
                job.completed_at = datetime.utcnow()

            # CONFIGURABLE LOG SAVING: Check system settings for log save policy
            # Get log save policy from SystemSettings
            system_settings = db.query(SystemSettings).first()
            if not system_settings:
                system_settings = SystemSettings()
                db.add(system_settings)
                db.commit()

            log_save_policy = system_settings.log_save_policy or "failed_and_warnings"

            # Determine if logs should be saved based on policy
            should_save_logs = False

            if log_save_policy == "all_jobs":
                # Save logs for all jobs
                should_save_logs = True
            elif log_save_policy == "failed_and_warnings":
                # Save if job failed/cancelled OR has warnings.
                # log_buffer already contains pre-hook lines; check it plus post-hook lines.
                post_hook_logs = hook_logs[pre_hook_count:]
                has_warnings = any(
                    "WARNING" in line or "ERROR" in line
                    for line in list(log_buffer) + list(post_hook_logs)
                )
                should_save_logs = (
                    job.status in ["failed", "cancelled"]
                    or actual_returncode not in [0, None]
                    or has_warnings
                )
            elif log_save_policy == "failed_only":
                # Save only if job failed/cancelled
                should_save_logs = job.status in [
                    "failed",
                    "cancelled",
                ] or actual_returncode not in [0, None]

            # Close the log file handle
            if log_file_handle:
                try:
                    log_file_handle.close()
                except Exception:
                    pass

            # Handle log file based on policy
            if should_save_logs:
                try:
                    # Append post-backup hook logs to the log file.
                    # Pre-backup hook lines were already written at buffer-creation time;
                    # only append the lines added after borg ran to avoid duplication.
                    post_hook_logs = hook_logs[pre_hook_count:]
                    if post_hook_logs and temp_log_file and temp_log_file.exists():
                        with open(temp_log_file, "a") as f:
                            f.write("\n=== Post-backup Hook Logs ===\n")
                            f.write("\n".join(post_hook_logs))
                            f.write("\n")

                    # Use the temp log file as the permanent log file (contains ALL logs)
                    if temp_log_file and temp_log_file.exists():
                        job.log_file_path = str(temp_log_file)
                        job.has_logs = True
                        job.logs = f"Logs saved to: {temp_log_file.name}"

                        # Count lines in file for logging
                        try:
                            with open(temp_log_file, "r") as f:
                                line_count = sum(1 for _ in f)
                        except Exception:
                            line_count = 0

                        logger.info(
                            "Full logs saved per policy",
                            job_id=job_id,
                            status=job.status,
                            policy=log_save_policy,
                            log_file=str(temp_log_file),
                            log_lines=line_count,
                        )
                    else:
                        # Fallback: save buffer if no temp file.
                        # log_buffer already contains pre-hook lines; only append post-hook.
                        fallback_log_file = (
                            self.log_dir
                            / f"backup_job_{job_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
                        )
                        post_hook_logs = hook_logs[pre_hook_count:]
                        combined_logs = list(log_buffer) + list(post_hook_logs)
                        fallback_log_file.write_text("\n".join(combined_logs))
                        job.log_file_path = str(fallback_log_file)
                        job.has_logs = True
                        job.logs = f"Logs saved to: {fallback_log_file.name}"
                        logger.warning(
                            "Using buffer fallback for logs",
                            job_id=job_id,
                            log_lines=len(combined_logs),
                        )
                except Exception as e:
                    job.has_logs = False
                    job.logs = f"Failed to save logs: {str(e)}"
                    logger.error("Failed to save log file", job_id=job_id, error=str(e))
            else:
                # Delete temp log file since policy says not to save
                if temp_log_file and temp_log_file.exists():
                    try:
                        temp_log_file.unlink()
                        logger.debug(
                            "Deleted temp log file per policy",
                            job_id=job_id,
                            policy=log_save_policy,
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to delete temp log file",
                            job_id=job_id,
                            error=str(e),
                        )

                # Save full transcript to job.logs so the completed-job view always
                # shows pre-hook + borg output + post-hook regardless of save policy.
                # log_buffer already contains pre-hook lines (prepended at creation);
                # append only post-hook lines to avoid duplication.
                post_hook_logs = hook_logs[pre_hook_count:]
                combined = list(log_buffer) + list(post_hook_logs)
                if combined:
                    job.logs = "\n".join(combined)
                    logger.info(
                        "Backup completed, full transcript stored in DB (no file per policy)",
                        job_id=job_id,
                        policy=log_save_policy,
                        lines=len(combined),
                    )
                else:
                    job.logs = None
                    logger.info(
                        "Backup completed, no logs saved per policy",
                        job_id=job_id,
                        policy=log_save_policy,
                    )

            db.commit()
            logger.info("Backup completed", job_id=job_id, status=job.status)
            mqtt_service.sync_state_with_db(db, reason="backup completed")

            # Send failure notification if backup failed
            if job.status == "failed":
                try:
                    await notification_service.send_backup_failure(
                        db,
                        repository,
                        job.error_message or "Unknown error",
                        job_id,
                        job_name,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to send backup failure notification", error=str(e)
                    )

        except Exception as e:
            logger.error("Backup execution failed", job_id=job_id, error=str(e))

            # Close log file handle if open
            if "log_file_handle" in locals() and log_file_handle:
                try:
                    log_file_handle.close()
                except Exception:
                    pass

            post_hook_error = ""
            if pre_hooks_ran and not post_hooks_ran:
                post_hooks_ran = True
                try:
                    # the error may have left the session unusable
                    db.rollback()
                    post_hook_error = await self._run_post_hooks_after_early_exit(
                        db, repo_record, job_id, hook_logs
                    )
                except Exception as hook_exc:
                    # the backup is still marked failed below
                    logger.warning(
                        "Post-backup hooks could not run after the failure",
                        job_id=job_id,
                        error=str(hook_exc),
                    )

            # Try to update job status - may fail if job was deleted during execution
            try:
                failure_text = str(e)
                job.status = "failed"
                try:
                    parsed_error = json.loads(failure_text)
                    job.error_message = (
                        failure_text
                        if isinstance(parsed_error, dict) and parsed_error.get("key")
                        else json.dumps({"key": "backend.errors.borg.unknownError"})
                    )
                except (TypeError, json.JSONDecodeError):
                    job.error_message = json.dumps(
                        {"key": "backend.errors.borg.unknownError"}
                    )
                job.error_message += post_hook_error
                job.completed_at = datetime.utcnow()
                if not job.logs:
                    job.logs = "\n".join([*hook_logs, failure_text])
                db.commit()
                mqtt_service.sync_state_with_db(
                    db, reason="backup failed with exception"
                )

                # Send failure notification
                try:
                    await notification_service.send_backup_failure(
                        db, repository, str(e) + post_hook_error, job_id, job_name
                    )
                except Exception as notif_error:
                    logger.warning(
                        "Failed to send backup failure notification",
                        error=str(notif_error),
                    )
            except Exception as commit_error:
                logger.warning(
                    "Could not update job status in current session, retrying with fresh session",
                    job_id=job_id,
                    error=str(commit_error),
                )
                db.rollback()
                retry_db = SessionLocal()
                try:
                    retry_job = resolve_backup_job(retry_db, job_id)
                    if retry_job:
                        retry_job.status = "failed"
                        try:
                            parsed_error = json.loads(str(e))
                            retry_job.error_message = (
                                str(e)
                                if isinstance(parsed_error, dict)
                                and parsed_error.get("key")
                                else json.dumps(
                                    {"key": "backend.errors.borg.unknownError"}
                                )
                            )
                        except (TypeError, json.JSONDecodeError):
                            retry_job.error_message = json.dumps(
                                {"key": "backend.errors.borg.unknownError"}
                            )
                        retry_job.error_message += post_hook_error
                        retry_job.completed_at = datetime.utcnow()
                        if not retry_job.logs:
                            retry_job.logs = "\n".join([*hook_logs, str(e)])
                        retry_db.commit()
                        mqtt_service.sync_state_with_db(
                            retry_db, reason="backup failed with exception (retry)"
                        )
                    else:
                        logger.warning(
                            "Could not find backup job during retry failure update",
                            job_id=job_id,
                        )
                except Exception as retry_error:
                    logger.warning(
                        "Could not update job status after retry (job may have been deleted during execution)",
                        job_id=job_id,
                        error=str(retry_error),
                    )
                    retry_db.rollback()
                finally:
                    retry_db.close()
        finally:
            if borg_command_lock is not None:
                try:
                    borg_command_lock.release()
                    logger.info(
                        "Released repository command lock during backup cleanup",
                        job_id=job_id,
                    )
                except RuntimeError:
                    pass
                borg_command_lock = None

            # Ensure log file handle is closed
            if "log_file_handle" in locals() and log_file_handle:
                try:
                    log_file_handle.close()
                    logger.debug("Closed log file handle", job_id=job_id)
                except Exception:
                    pass

            self.cancel_requested.discard(job_id)
            self.active_runs.discard(job_id)
            # Remove from running processes
            if job_id in self.running_processes:
                del self.running_processes[job_id]
                logger.debug("Removed backup process from tracking", job_id=job_id)

            # Clean up log buffer (no longer needed after job completes)
            if job_id in self.log_buffers:
                del self.log_buffers[job_id]
                logger.debug("Cleaned up log buffer", job_id=job_id)

            # Clean up error msgids
            if job_id in self.error_msgids:
                del self.error_msgids[job_id]

            # Clean up SSH mounts (unmount all SSHFS mounts for this job)
            try:
                await self._cleanup_filesystem_snapshots(job_id)
            except Exception as e:
                logger.error(
                    "Failed to cleanup filesystem snapshots",
                    job_id=job_id,
                    error=str(e),
                )

            try:
                await self._cleanup_ssh_mounts(job_id)
            except Exception as e:
                logger.error(
                    "Failed to cleanup SSH mounts", job_id=job_id, error=str(e)
                )

            if sshfs_cache_lock is not None:
                try:
                    sshfs_cache_lock.release()
                    logger.info(
                        "Released repository SSHFS cache lock after backup cleanup",
                        job_id=job_id,
                    )
                except RuntimeError:
                    pass
                sshfs_cache_lock = None

            # Clean up temporary SSH key file if it exists
            try:
                cleanup_temp_key_file(temp_key_file)
                if temp_key_file:
                    logger.debug(
                        "Cleaned up temporary SSH key file", temp_key_file=temp_key_file
                    )
            except Exception as e:
                logger.warning(
                    "Failed to delete temporary SSH key file",
                    temp_key_file=temp_key_file,
                    error=str(e),
                )

            # Close the database session only if we created it
            if close_db:
                db.close()

    async def wait_for_verdict(self, job_id: int, timeout: float = 10.0) -> bool:
        """Wait for a run `cancel_backup` signalled to write the verdict
        Borg's exit code gives it, at most `timeout` seconds. False when that
        run is still going: it writes the verdict itself when it ends."""
        deadline = time.monotonic() + timeout
        while job_id in self.cancel_requested and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return job_id not in self.cancel_requested

    async def cancel_backup(self, job_id: int) -> bool:
        """Cancel a running backup job by terminating its tracked process,
        or, before Borg has started, by ending the pre-backup hooks it waits
        for. Post-backup hooks are never stopped."""
        pre_hooks = self.pre_hook_tasks.get(job_id)
        if pre_hooks is not None and not pre_hooks.done():
            # once: a second cancellation would cut the end of the script short
            if job_id not in self.cancelled_pre_hooks:
                self.cancelled_pre_hooks.add(job_id)
                pre_hooks.cancel()
                logger.info("Cancelled pre-backup hooks", job_id=job_id)
            return True
        if job_id in self.active_runs:
            # The run, whether Borg has yet to start or has already exited,
            # decides from Borg's exit code whether this stopped it.
            self.cancel_requested.add(job_id)
        return await terminate_tracked_process(self.running_processes, job_id, "backup")


# Global instance
backup_service = BackupService()
