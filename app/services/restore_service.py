import asyncio
import structlog
import json
import os
import time
from pathlib import Path
from datetime import date, datetime, timezone
from typing import Any, Optional
from types import SimpleNamespace

from app.database.models import AgentMachine, Repository, SSHConnection
from app.config import settings
from app.database.database import JobLiveValues, JobSessionTurns, SessionLocal
from app.core.borg_errors import RestoreRefused, is_borg_warning_exit_code
from app.core.borg_router import BorgRouter
from app.services.operations.restore_facade import resolve_restore_job
from app.services.notification_service import notification_service
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
    get_standard_ssh_opts,
    with_lock_wait,
)
from app.utils.restore_layout import (
    RESTORE_LAYOUT_PRESERVE_PATH,
    compute_restore_strip_components,
)

from app.services.process_cancel import terminate_tracked_process
from app.services import side_by_side_restore
from app.utils.http_detail import detail_text, structured_detail
from app.utils.local_paths import is_restore_destination_allowed
from app.utils.borg_arguments import validate_operand
from app.utils.restore_errors import restore_error_detail, zero_file_restore_detail

logger = structlog.get_logger()

# How often a running restore writes its progress.
PROGRESS_WRITE_INTERVAL = 2.0

# What a restore's progress sets while Borg extracts.
_LIVE_RESTORE_PROGRESS = (
    "restored_size",
    "original_size",
    "progress_percent",
    "current_file",
    "nfiles",
    "restore_speed",
    "estimated_time_remaining",
)


# Statuses that mean the restore job has already reached a terminal outcome.
_RESTORE_TERMINAL_STATUSES = {
    "completed",
    "completed_with_warnings",
    "failed",
    "cancelled",
}

# Upper bounds so a delegated restore cannot wait on the agent forever. A job the
# agent never claims (agent offline) fails after the claim timeout; a job whose
# agent dies mid-run fails once it stops making progress for the stall timeout.
# requeue_stale_agent_jobs only requeues claimed/running jobs on a live agent's
# heartbeat, so it never gives a queued or dead-agent job a terminal path.
_AGENT_RESTORE_CLAIM_TIMEOUT_SECONDS = 120
_AGENT_RESTORE_STALL_TIMEOUT_SECONDS = 600
# An agent reports a keepalive while its Borg is silent (0.1.7), which holds
# off the stall timeout; this bounds how long a job may keep doing so without
# any progress, so a hung but live process is not waited on forever.
_AGENT_RESTORE_NO_PROGRESS_MAX_SECONDS = 6 * 3600
# How often a cancel re-reads an agent job whose status moved under it.
_AGENT_CANCEL_TRANSITION_ATTEMPTS = 3
# An agent that reads `target.existing_files` of a restore (0.1.17, #1261);
# an older one refuses an occupied Borg 2 destination whatever was chosen.
AGENT_RESTORE_EXISTING_FILES_CAPABILITY = "repository.restore.existing_files"


def refusal_error_message(exc) -> str:
    """The job error for a refused start: the validator's own `{key, params}`
    when it has one, so the UI translates it with its params."""
    detail = getattr(exc, "detail", None)
    structured = structured_detail(detail)
    if structured:
        return json.dumps(structured)
    return json.dumps(
        {
            "key": "backend.errors.restore.failedStartRestore",
            "params": {"error": detail_text(detail)},
        }
    )


def _agent_result_return_code(agent_job) -> Optional[int]:
    result = agent_job.result if isinstance(agent_job.result, dict) else {}
    code = result.get("return_code")
    return code if isinstance(code, int) else None


class RestoreService:
    """Service for managing restore operations"""

    def __init__(self):
        self.running_processes = {}  # Track running restore processes by job_id
        # Track agent job ids for agent-delegated restores, keyed by restore job_id.
        # The job's payload names the restore too (`operation.maintenance_job`),
        # which is how a process started after a restart finds it again.
        self.agent_restore_jobs = {}

    def _ensure_local_destination(self, destination: str) -> None:
        dest_path = Path(destination)
        if dest_path.exists():
            return

        missing_paths = []
        owner_source = dest_path
        while not owner_source.exists():
            missing_paths.append(owner_source)
            parent = owner_source.parent
            if parent == owner_source:
                break
            owner_source = parent

        owner_stat = owner_source.stat() if owner_source.exists() else None
        dest_path.mkdir(parents=True, exist_ok=True)

        if owner_stat is None or getattr(os, "geteuid", lambda: -1)() != 0:
            return

        for created_path in reversed(missing_paths):
            try:
                os.chown(str(created_path), owner_stat.st_uid, owner_stat.st_gid)
            except OSError as e:
                logger.warning(
                    "Failed to adjust restore destination owner",
                    path=str(created_path),
                    uid=owner_stat.st_uid,
                    gid=owner_stat.st_gid,
                    error=str(e),
                )

    async def execute_restore(
        self,
        job_id: int,
        repository_path: str,
        archive_name: str,
        destination: str,
        paths: list = None,
        repository_type: str = "local",
        destination_type: str = "local",
        destination_connection_id: Optional[int] = None,
        ssh_connection_id: Optional[int] = None,
        restore_layout: str = RESTORE_LAYOUT_PRESERVE_PATH,
        path_metadata: Optional[list] = None,
        existing_files: str = "refuse",
    ):
        """
        Execute a restore operation with progress tracking
        Routes to appropriate execution method based on repository and destination types

        Args:
            job_id: ID of the restore operation (or a pre-phase-7 restore_jobs row)
            repository_path: Path to the borg repository
            archive_name: Name of the archive to restore
            destination: Destination path for restore
            paths: Optional list of specific paths to restore (empty for full restore)
            repository_type: Type of repository ('local' or 'ssh')
            destination_type: Type of destination ('local' or 'ssh')
            destination_connection_id: SSH connection ID for SSH destinations
            ssh_connection_id: SSH connection ID for SSH repositories
            restore_layout: How selected archive paths should be laid out at destination
            path_metadata: Selected path type metadata from the archive browser
            existing_files: "refuse" (exact restore, an occupied Borg 2
                destination is refused) or "continue" (write into it, #1261)
        """
        validate_operand(archive_name, "archive selector")
        for path in paths or []:
            validate_operand(path, "restore path", archive_path=True)

        # Agent-executor repositories must run the extract on their managed
        # agent: the server can't reach the node's filesystem (or, for
        # agent-owned repos, the repository itself). Delegate like backups do.
        if self._is_agent_restore(repository_path):
            await self._execute_agent_restore(
                job_id,
                repository_path,
                archive_name,
                destination,
                paths,
                restore_layout=restore_layout,
                path_metadata=path_metadata,
                existing_files=existing_files,
            )
            return

        # Determine execution mode and route to appropriate method
        execution_mode = f"{repository_type}_to_{destination_type}"

        logger.info(
            "Routing restore operation",
            job_id=job_id,
            execution_mode=execution_mode,
            repository_type=repository_type,
            destination_type=destination_type,
        )

        if execution_mode == "local_to_local":
            await self._execute_local_to_local(
                job_id,
                repository_path,
                archive_name,
                destination,
                paths,
                restore_layout=restore_layout,
                path_metadata=path_metadata,
                existing_files=existing_files,
            )
        elif execution_mode == "ssh_to_local":
            await self._execute_ssh_to_local(
                job_id,
                repository_path,
                archive_name,
                destination,
                paths,
                restore_layout=restore_layout,
                path_metadata=path_metadata,
                existing_files=existing_files,
            )
        elif execution_mode == "local_to_ssh":
            await self._execute_local_to_ssh(
                job_id,
                repository_path,
                archive_name,
                destination,
                paths,
                destination_connection_id,
                restore_layout=restore_layout,
                path_metadata=path_metadata,
                existing_files=existing_files,
            )
        else:
            # This should never happen due to API validation, but handle it gracefully
            db_session = SessionLocal()
            try:
                job = resolve_restore_job(db_session, job_id)
                if job:
                    job.status = "failed"
                    job.error_message = json.dumps(
                        {
                            "key": "backend.errors.service.unsupportedExecutionMode",
                            "params": {"mode": execution_mode},
                        }
                    )
                    job.completed_at = datetime.now(timezone.utc)
                    db_session.commit()
            finally:
                db_session.close()
            logger.error(
                "Unsupported execution mode",
                execution_mode=execution_mode,
                job_id=job_id,
            )

    @staticmethod
    def _agent_restores_into_existing(db, repository: Repository) -> bool:
        agent = (
            db.get(AgentMachine, repository.agent_machine_id)
            if repository.agent_machine_id is not None
            else None
        )
        capabilities = (agent.capabilities if agent is not None else None) or []
        return AGENT_RESTORE_EXISTING_FILES_CAPABILITY in capabilities

    def _is_agent_restore(self, repository_path: str) -> bool:
        from app.services.repository_executor import is_agent_executor

        db = SessionLocal()
        try:
            repo = (
                db.query(Repository).filter(Repository.path == repository_path).first()
            )
            return bool(repo and is_agent_executor(repo))
        finally:
            db.close()

    async def _execute_agent_restore(
        self,
        job_id: int,
        repository_path: str,
        archive_name: str,
        destination: str,
        paths: list = None,
        *,
        restore_layout: str = RESTORE_LAYOUT_PRESERVE_PATH,
        path_metadata: Optional[list] = None,
        existing_files: str = "refuse",
    ):
        """Delegate a restore to the repository's managed agent.

        Queues a `repository.restore` agent job (borg extract into `destination`
        on the node), then mirrors the agent job's progress/status onto the
        restore row until it reaches a terminal state.
        """
        from fastapi import HTTPException
        from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
        from app.services.repository_executor import (
            queue_agent_repository_operation_job,
        )

        db = SessionLocal()
        try:
            job = resolve_restore_job(db, job_id)
            if not job:
                logger.error("Restore job not found", job_id=job_id)
                return
            repository = (
                db.query(Repository).filter(Repository.path == repository_path).first()
            )
            if not repository:
                job.status = "failed"
                job.error_message = json.dumps(
                    {"key": "backend.errors.restore.repositoryNotFound"}
                )
                job.completed_at = datetime.now(timezone.utc)
                db.commit()
                await self._notify_agent_restore(db, job)
                return
            # Borg 1 writes into such a directory and ignores the choice
            if (
                existing_files == "continue"
                and BorgRouter(repository).is_v2
                and not self._agent_restores_into_existing(db, repository)
            ):
                job.status = "failed"
                job.error_message = json.dumps(
                    {"key": "backend.errors.restore.agentCannotRestoreIntoExisting"}
                )
                job.completed_at = datetime.now(timezone.utc)
                db.commit()
                await self._notify_agent_restore(db, job)
                return

            job.status = "running"
            job.started_at = datetime.now(timezone.utc)
            db.commit()

            strip_components = compute_restore_strip_components(
                paths or [],
                restore_layout=restore_layout,
                path_metadata=path_metadata,
            )
            operation = {
                "archive": archive_name,
                "paths": list(paths or []),
                "target": {"type": "path", "path": destination},
            }
            if existing_files == "continue":
                # an agent before 0.1.17 does not read it and refuses an
                # occupied Borg 2 destination (see the capability check below)
                operation["target"]["existing_files"] = "continue"
            if strip_components:
                operation["strip_components"] = strip_components

            try:
                agent_job = queue_agent_repository_operation_job(
                    db,
                    repository,
                    job_kind="repository.restore",
                    operation=operation,
                    # the link a server restart finds the job by again; the
                    # agent does not read it
                    maintenance_job_kind="restore",
                    maintenance_job_id=job_id,
                )
            except HTTPException as exc:
                job.status = "failed"
                job.error_message = refusal_error_message(exc)
                job.completed_at = datetime.now(timezone.utc)
                db.commit()
                await self._notify_agent_restore(db, job)
                logger.error(
                    "Failed to queue agent restore job",
                    job_id=job_id,
                    error=str(exc.detail),
                )
                return

            self.agent_restore_jobs[job_id] = agent_job.id
            await dispatch_agent_job_best_effort(
                db,
                agent_job,
                repository_id=repository.id,
                archive=archive_name,
            )
            await self._await_agent_restore_job(db, job_id, agent_job.id)
        except Exception as exc:
            await self._fail_agent_restore_after_error(db, job_id, exc)
        finally:
            self.agent_restore_jobs.pop(job_id, None)
            db.close()

    async def resume_agent_restore(
        self, job_id: int, agent_job_id: Optional[int]
    ) -> None:
        """Take up a restore whose extract the agent kept running through a
        server restart: mirror the kept agent job (ended since or not) onto
        the restore row until it reaches a terminal state, as
        `_execute_agent_restore` does for the job it queued. Nothing is
        queued here. The stall bounds start again with this wait."""
        db = SessionLocal()
        try:
            job = resolve_restore_job(db, job_id)
            if not job:
                logger.error("Restore job not found", job_id=job_id)
                return
            if job.status in _RESTORE_TERMINAL_STATUSES:
                # Ended while no task waited, by a cancel: nothing to
                # mirror. The cancel may not have found the job, so the
                # agent is asked here (again).
                if job.status == "cancelled" and agent_job_id is not None:
                    await self._cancel_agent_restore(job_id, agent_job_id)
                return
            if agent_job_id is None:
                self._fail_agent_restore(db, job, "agent job not found")
                await self._notify_agent_restore(db, job)
                return
            # a cancel finds the job here, as in the run that queued it
            self.agent_restore_jobs[job_id] = agent_job_id
            await self._await_agent_restore_job(db, job_id, agent_job_id)
        except Exception as exc:
            await self._fail_agent_restore_after_error(db, job_id, exc)
        finally:
            self.agent_restore_jobs.pop(job_id, None)
            db.close()

    async def _fail_agent_restore_after_error(
        self, db, job_id: int, exc: Exception
    ) -> None:
        logger.error("Agent restore execution failed", job_id=job_id, error=str(exc))
        try:
            db.rollback()
            job = resolve_restore_job(db, job_id)
            if job and job.status not in _RESTORE_TERMINAL_STATUSES:
                job.status = "failed"
                job.error_message = json.dumps(
                    {
                        "key": "backend.errors.restore.failedStartRestore",
                        "params": {"error": str(exc)},
                    }
                )
                job.completed_at = datetime.now(timezone.utc)
                db.commit()
                await self._notify_agent_restore(db, job)
        except Exception:
            db.rollback()

    async def _await_agent_restore_job(
        self,
        db,
        job_id: int,
        agent_job_id: int,
        *,
        poll_interval_seconds: float = 1.0,
    ):
        from app.database.models import AgentJob
        from app.services.repository_executor import TERMINAL_AGENT_STATUSES

        started_at = time.monotonic()
        stale_since = started_at
        progress_since = started_at
        last_progress = None
        last_seen = None

        while True:
            db.expire_all()
            job = resolve_restore_job(db, job_id)
            if job is None:
                return
            # cancel_restore records the cancellation itself; stop mirroring.
            if job.status == "cancelled":
                return
            agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
            if agent_job is None:
                self._fail_agent_restore(db, job, "agent job not found")
                await self._notify_agent_restore(db, job)
                return

            self._mirror_agent_progress(job, agent_job)

            if agent_job.status in TERMINAL_AGENT_STATUSES:
                self._apply_agent_restore_terminal(db, job, agent_job)
                db.commit()
                await self._notify_agent_restore(db, job)
                return

            # Bound the wait: reset the stall timer whenever the agent job shows
            # any change, and fail if it never gets claimed or goes silent.
            now = time.monotonic()
            progress = (
                agent_job.status,
                agent_job.progress_percent,
                agent_job.current_file,
            )
            if progress != last_progress:
                last_progress = progress
                progress_since = now
                stale_since = now
            if agent_job.updated_at != last_seen:
                # Any report, the agent's keepalive (0.1.7) included, shows
                # the agent alive: a silent extract is not a stalled one.
                last_seen = agent_job.updated_at
                stale_since = now
            never_claimed = (
                agent_job.status == "queued"
                and now - started_at > _AGENT_RESTORE_CLAIM_TIMEOUT_SECONDS
            )
            went_silent = (
                now - stale_since > _AGENT_RESTORE_STALL_TIMEOUT_SECONDS
                or now - progress_since > _AGENT_RESTORE_NO_PROGRESS_MAX_SECONDS
            )
            if never_claimed or went_silent:
                message = "agent did not complete the restore in time"
                if not await self._stop_stalled_agent_job(db, agent_job, message):
                    # a verdict landed meanwhile: the next poll reads it
                    continue
                self._fail_agent_restore(db, job, message)
                await self._notify_agent_restore(db, job)
                return

            db.commit()
            await asyncio.sleep(poll_interval_seconds)

    async def _stop_stalled_agent_job(self, db, agent_job, message: str) -> bool:
        """A job no agent took is closed here, so it cannot be claimed and
        run after the restore was failed; one an agent runs is asked to
        stop, so Borg does not run on holding the repository. Conditional on
        the status just read: False when a verdict got there first, which is
        the restore's result rather than a timeout."""
        from app.database.models import AgentJob
        from app.services.agent_job_dispatcher import (
            dispatch_agent_cancel_if_connected,
        )

        from app.services.operations.executors.maintenance import (
            agent_machine_stops_on_cancel,
        )

        now = datetime.now(timezone.utc)
        if agent_job.status in ("claimed", "running", "cancel_requested"):
            # Only an agent that stops Borg on a cancel is asked: an older
            # one reports `canceled` at once and lets a silent Borg run on,
            # so its job stays live (admission keeps counting it) until it
            # reports or the reaper closes it.
            if not agent_machine_stops_on_cancel(db, agent_job.agent_machine_id):
                db.refresh(agent_job)
                return agent_job.status in ("claimed", "running", "cancel_requested")
            if agent_job.status != "cancel_requested":
                # a cancel already asked for is only sent again
                changed = (
                    db.query(AgentJob)
                    .filter(
                        AgentJob.id == agent_job.id,
                        AgentJob.status.in_(("claimed", "running")),
                    )
                    .update(
                        {
                            AgentJob.status: "cancel_requested",
                            AgentJob.updated_at: now,
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if not changed:
                    return False
                db.refresh(agent_job)
            await dispatch_agent_cancel_if_connected(agent_job)
            return True
        if agent_job.status == "queued":
            changed = (
                db.query(AgentJob)
                .filter(AgentJob.id == agent_job.id, AgentJob.status == "queued")
                .update(
                    {
                        AgentJob.status: "failed",
                        AgentJob.error_message: message,
                        AgentJob.completed_at: now,
                        AgentJob.updated_at: now,
                    },
                    synchronize_session=False,
                )
            )
            db.commit()
            return bool(changed)
        return False

    def _fail_agent_restore(self, db, job: Any, error: str) -> None:
        job.status = "failed"
        job.error_message = json.dumps(
            {
                "key": "backend.errors.restore.failedStartRestore",
                "params": {"error": error},
            }
        )
        job.completed_at = datetime.now(timezone.utc)
        db.commit()

    async def _notify_agent_restore(self, db, job: Any) -> None:
        """Mirror the local restore notifications for agent-delegated restores."""
        try:
            if job.status in ("completed", "completed_with_warnings"):
                await notification_service.send_restore_success(
                    db, job.repository, job.archive, job.destination, None, None
                )
            elif job.status in ("failed", "cancelled"):
                await notification_service.send_restore_failure(
                    db,
                    job.repository,
                    job.archive,
                    f"Agent restore of archive '{job.archive}' did not succeed "
                    f"(status: {job.status}).",
                    None,
                )
        except Exception as exc:
            logger.warning(
                "Failed to send agent restore notification",
                job_id=getattr(job, "id", None),
                error=str(exc),
            )

    def _mirror_agent_progress(self, job: Any, agent_job) -> None:
        if agent_job.progress_percent is not None:
            job.progress_percent = agent_job.progress_percent
        if agent_job.current_file:
            job.current_file = agent_job.current_file
        if agent_job.nfiles is not None:
            job.nfiles = agent_job.nfiles
        if agent_job.original_size is not None:
            job.original_size = agent_job.original_size

    def _apply_agent_restore_terminal(self, db, job: Any, agent_job) -> None:
        job.logs = self._collect_agent_job_logs(db, agent_job.id)
        job.completed_at = datetime.now(timezone.utc)

        if agent_job.status == "canceled":
            job.status = "cancelled"
            job.error_message = json.dumps(
                {"key": "backend.errors.restore.cancelledByUser"}
            )
            return
        if agent_job.status == "failed":
            job.status = "failed"
            return_code = _agent_result_return_code(agent_job)
            agent_message = getattr(agent_job, "error_message", None)
            if return_code is None and agent_message:
                # the agent gave up before Borg ran; its reason is the error
                job.error_message = json.dumps(
                    restore_error_detail("restoreFailedOnAgent", agent_message)
                )
                return
            result = agent_job.result if isinstance(agent_job.result, dict) else {}
            job.error_message = json.dumps(
                restore_error_detail(
                    "restoreFailedExitCode",
                    "\n".join(
                        value
                        for value in (
                            agent_message,
                            job.logs,
                            result.get("stderr_tail"),
                        )
                        if isinstance(value, str)
                    ),
                    exit_code=return_code if return_code is not None else -1,
                )
            )
            return

        # Completed. The agent only reports "completed" for exit code 0 or a borg
        # warning; a hard borg failure fails the agent job instead.
        result = agent_job.result if isinstance(agent_job.result, dict) else {}
        job.progress_percent = 100.0
        if result.get("warning"):
            job.status = "completed_with_warnings"
            return_code = result.get("return_code")
            job.error_message = json.dumps(
                {
                    "key": "backend.errors.service.restoreCompletedWithWarnings",
                    "params": {
                        "exitCode": return_code if isinstance(return_code, int) else 1
                    },
                }
            )
        else:
            job.status = "completed"

    def _collect_agent_job_logs(self, db, agent_job_id: int) -> str:
        from app.database.models import AgentJobLog

        logs = (
            db.query(AgentJobLog)
            .filter(AgentJobLog.agent_job_id == agent_job_id)
            .order_by(AgentJobLog.sequence.asc(), AgentJobLog.id.asc())
            .all()
        )
        return "\n".join(log.message for log in logs)

    async def _execute_local_to_local(
        self,
        job_id: int,
        repository_path: str,
        archive_name: str,
        destination: str,
        paths: list = None,
        restore_layout: str = RESTORE_LAYOUT_PRESERVE_PATH,
        path_metadata: Optional[list] = None,
        existing_files: str = "refuse",
    ):
        """
        Execute restore from local repository to local destination
        This is the original/existing implementation
        """
        # Create new database session
        db_session = SessionLocal()
        temp_key_file = None

        try:
            # Get job record
            job = resolve_restore_job(db_session, job_id)
            if not job:
                logger.error("Restore job not found", job_id=job_id)
                return

            # Get repository details for passphrase and remote_path
            repository = (
                db_session.query(Repository)
                .filter(Repository.path == repository_path)
                .first()
            )

            # Update job status to running - may fail if job was deleted after we queried it
            try:
                job.status = "running"
                job.started_at = datetime.now(timezone.utc)
                db_session.commit()
            except Exception as status_error:
                # Job was deleted while starting - exit gracefully
                logger.warning(
                    "Could not update job to running status (job may have been deleted)",
                    job_id=job_id,
                    error=str(status_error),
                )
                return

            logger.info(
                "Starting restore operation",
                job_id=job_id,
                repository=repository_path,
                archive=archive_name,
                destination=destination,
                paths=paths,
                restore_layout=restore_layout,
            )

            # The API confines non-admins to the mount points; re-check here
            # that no queued or replayed job writes into the app or its data.
            if not is_restore_destination_allowed(
                destination, paths, restore_layout, confine_to_mounts=False
            ):
                job.status = "failed"
                job.error_message = json.dumps(
                    {
                        "key": "backend.errors.restore.destinationNotAllowed",
                        "params": {"path": destination},
                    }
                )
                job.completed_at = datetime.now(timezone.utc)
                db_session.commit()
                return

            # Ensure destination directory exists
            dest_path = Path(destination)
            if not dest_path.exists():
                try:
                    self._ensure_local_destination(destination)
                    logger.info("Created destination directory", path=destination)
                except Exception as e:
                    logger.error("Failed to create destination directory", error=str(e))
                    job.status = "failed"
                    job.error_message = json.dumps(
                        restore_error_detail("failedCreateDestinationDir", str(e))
                    )
                    job.completed_at = datetime.now(timezone.utc)
                    db_session.commit()
                    return

            try:
                strip_components = compute_restore_strip_components(
                    paths or [],
                    restore_layout=restore_layout,
                    path_metadata=path_metadata,
                )
                repo_for_routing = repository or SimpleNamespace(
                    borg_version=1,
                    path=repository_path,
                    remote_path=None,
                    bypass_lock=False,
                    passphrase=None,
                )
                cmd = BorgRouter(repo_for_routing).build_restore_extract_command(
                    repository_path=repository_path,
                    archive_name=archive_name,
                    paths=paths or [],
                    remote_path=(
                        effective_repository_remote_path(repository)
                        if repository
                        else None
                    ),
                    bypass_lock=repository.bypass_lock if repository else False,
                    strip_components=strip_components,
                    destination=destination,
                    existing_files=existing_files,
                )

                # Set up environment
                if repository:
                    env, temp_key_file = build_repository_borg_env(
                        repository, db_session
                    )
                else:
                    env = os.environ.copy()
                    env["BORG_LOCK_WAIT"] = "180"
                    env["BORG_HOSTNAME_IS_UNIQUE"] = "yes"
                    env["BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK"] = "yes"
                    env["BORG_RELOCATED_REPO_ACCESS_IS_OK"] = "yes"
                    # modern exit codes, as setup_borg_env sets on the repository path
                    env.setdefault("BORG_EXIT_CODES", "modern")
                    env["BORG_RSH"] = f"ssh {' '.join(get_standard_ssh_opts())}"

                logger.info(
                    "Executing restore command", command=" ".join(cmd), cwd=destination
                )

                # While Borg runs, the session and the job's rows are used in
                # threads only, one turn at a time; the loop keeps plain values.
                # The session's read ends here, and with it its hold on a pooled
                # connection; before Borg is started, so that a rollback that
                # fails leaves no Borg behind.
                turns = JobSessionTurns(db_session, job_id=job_id, job_type="restore")
                live = JobLiveValues(job, *_LIVE_RESTORE_PROGRESS)
                db_session.rollback()

                # Execute command with progress tracking
                # Extract directly to destination (no temp directory)
                process = await asyncio.create_subprocess_exec(
                    *with_lock_wait(cmd, env),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    stdin=asyncio.subprocess.PIPE,  # Pipe stdin so we can close it
                    cwd=destination,
                    env=env,
                )

                # Close stdin immediately to prevent hanging on prompts
                if process.stdin:
                    process.stdin.close()

                # Track this process so it can be cancelled
                self.running_processes[job_id] = process

                # Track progress
                current_file = ""
                stdout_lines = []
                stderr_lines = []
                last_update_time = datetime.now(timezone.utc)
                seen_files = set()  # Track unique files
                nfiles = 0

                # Speed tracking: Moving average over 30-second window (same as backup jobs)
                speed_tracking = []  # List of (timestamp, restored_size) tuples
                SPEED_WINDOW_SECONDS = 30  # Calculate speed over last 30 seconds

                # Read stderr for progress (borg writes progress to stderr)
                # With --log-json, we get JSON progress messages
                async def read_stderr():
                    nonlocal current_file, last_update_time, nfiles, speed_tracking
                    buffer = b""

                    while True:
                        chunk = await process.stderr.read(8192)  # Read in chunks
                        if not chunk:
                            if not buffer:
                                break
                            chunk = b"\n"  # Process the final unterminated diagnostic.

                        buffer += chunk

                        # Split on both \r and \n to handle progress updates
                        while b"\r" in buffer or b"\n" in buffer:
                            # Find the next separator
                            r_pos = buffer.find(b"\r")
                            n_pos = buffer.find(b"\n")

                            # Use whichever comes first
                            if r_pos == -1:
                                pos = n_pos
                                sep_len = 1
                            elif n_pos == -1:
                                pos = r_pos
                                sep_len = 1
                            else:
                                pos = min(r_pos, n_pos)
                                sep_len = 1

                            if pos == -1:
                                break

                            line_bytes = buffer[:pos]
                            buffer = buffer[pos + sep_len :]

                            if not line_bytes:
                                continue

                            line_text = line_bytes.decode(
                                "utf-8", errors="replace"
                            ).strip()
                            if line_text:
                                stderr_lines.append(line_text)

                                # Parse JSON progress messages from stderr
                                try:
                                    # Check if line is JSON (starts with {)
                                    if line_text and line_text[0] == "{":
                                        json_msg = json.loads(line_text)
                                        msg_type = json_msg.get("type")

                                        # Parse progress_percent messages for restore progress
                                        if (
                                            msg_type == "progress_percent"
                                            and not json_msg.get("finished")
                                        ):
                                            # Extract byte counts and current file
                                            restored_size = json_msg.get("current", 0)
                                            original_size = json_msg.get("total", 0)
                                            file_info = json_msg.get("info", [])
                                            current_file = (
                                                file_info[0] if file_info else ""
                                            )

                                            # Update job with size stats
                                            live.restored_size = restored_size
                                            live.original_size = original_size

                                            # Calculate progress percentage
                                            if original_size > 0:
                                                live.progress_percent = min(
                                                    100.0,
                                                    (restored_size / original_size)
                                                    * 100.0,
                                                )

                                            # Count unique files
                                            if (
                                                current_file
                                                and current_file not in seen_files
                                            ):
                                                seen_files.add(current_file)
                                                nfiles = len(seen_files)

                                            live.current_file = current_file
                                            live.nfiles = nfiles

                                            # Calculate restore speed using moving average (30-second window)
                                            if restored_size > 0:
                                                current_time = (
                                                    asyncio.get_event_loop().time()
                                                )

                                                # Add current data point
                                                speed_tracking.append(
                                                    (current_time, restored_size)
                                                )

                                                # Remove data points older than window
                                                speed_tracking[:] = [
                                                    (t, s)
                                                    for t, s in speed_tracking
                                                    if current_time - t
                                                    <= SPEED_WINDOW_SECONDS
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
                                                        live.restore_speed = (
                                                            size_diff / (1024 * 1024)
                                                        ) / time_diff
                                                    elif time_diff > 0:
                                                        # No size change yet
                                                        live.restore_speed = 0.0

                                                    # Calculate estimated time remaining (in seconds)
                                                    remaining_bytes = (
                                                        original_size - restored_size
                                                    )
                                                    if (
                                                        remaining_bytes > 0
                                                        and live.restore_speed > 0
                                                    ):
                                                        # Speed is in MB/s, convert remaining bytes to MB
                                                        remaining_mb = (
                                                            remaining_bytes
                                                            / (1024 * 1024)
                                                        )
                                                        live.estimated_time_remaining = int(
                                                            remaining_mb
                                                            / live.restore_speed
                                                        )
                                                    else:
                                                        live.estimated_time_remaining = 0

                                            # Write every 2 seconds to reduce database
                                            # load, in a turn of its own: the stream
                                            # reads on meanwhile
                                            now = datetime.now(timezone.utc)
                                            if (
                                                (now - last_update_time).total_seconds()
                                                >= PROGRESS_WRITE_INTERVAL
                                            ):
                                                turns.start_write(job, live)
                                                last_update_time = now
                                                logger.info(
                                                    "Restore progress update",
                                                    job_id=job_id,
                                                    percent=live.progress_percent,
                                                    nfiles=nfiles,
                                                    speed_mb_s=live.restore_speed,
                                                    eta_seconds=live.estimated_time_remaining,
                                                    file=current_file[:50]
                                                    if current_file
                                                    else "",
                                                )
                                except json.JSONDecodeError:
                                    # Not JSON, ignore (might be non-JSON log messages)
                                    pass
                                except Exception as e:
                                    logger.debug(
                                        "Failed to parse progress line",
                                        line=line_text[:100],
                                        error=str(e),
                                    )

                # Read stdout for any output
                async def read_stdout():
                    async for line in process.stdout:
                        stdout_lines.append(line.decode().strip())

                # Wait for both streams and process completion. The progress
                # write still under way ends first, also when a stream fails
                # or the task is cancelled; no turn is made after that, and
                # the rows are the loop's again.
                try:
                    await turns.follow(read_stderr(), read_stdout(), strict=True)
                finally:
                    live.apply_to(job)
                await process.wait()

                # This machine: files root owns could not be written in place,
                # so they go next to the originals for the user to copy back.
                side_by_side: list = []
                if is_borg_warning_exit_code(
                    process.returncode
                ) and side_by_side_restore.eligible(
                    db_session, repository, destination, strip_components
                ):
                    side_by_side = await self._restore_side_by_side(
                        job_id,
                        repository,
                        repository_path,
                        archive_name,
                        stderr_lines,
                        env,
                    )
                    if side_by_side:
                        job.operation.result = {
                            **(job.operation.result or {}),
                            "side_by_side": side_by_side,
                        }

                # Final update
                if current_file:
                    job.current_file = current_file

                # Update job with results
                if process.returncode == 0:
                    # Extraction completed successfully (directly to destination)
                    job.status = "completed"
                    job.progress = 100
                    job.progress_percent = 100.0
                    job.completed_at = datetime.now(timezone.utc)
                    job.logs = f"STDOUT:\n{chr(10).join(stdout_lines) if stdout_lines else '(no output)'}\n\nSTDERR:\n{chr(10).join(stderr_lines) if stderr_lines else '(no output)'}"

                    logger.info(
                        "Restore completed successfully",
                        job_id=job_id,
                        repository=repository_path,
                        archive=archive_name,
                        destination=destination,
                        nfiles=nfiles,
                    )

                    # Send success notification
                    try:
                        await notification_service.send_restore_success(
                            db_session,
                            repository_path,
                            archive_name,
                            destination,
                            None,
                            None,
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to send restore success notification", error=str(e)
                        )
                elif is_borg_warning_exit_code(process.returncode):
                    # Exit code 1 or 100-127 can be warnings OR errors
                    # If no files were restored, treat as failure (likely permission/path error)
                    stderr_output = "\n".join(stderr_lines)

                    if nfiles == 0 and not side_by_side:
                        # No files restored - this is a failure, not a warning
                        job.status = "failed"

                        job.error_message = json.dumps(
                            zero_file_restore_detail(process.returncode, stderr_output)
                        )
                        job.completed_at = datetime.now(timezone.utc)
                        job.logs = f"STDOUT:\n{chr(10).join(stdout_lines) if stdout_lines else '(no output)'}\n\nSTDERR:\n{stderr_output if stderr_output else '(no output)'}"

                        logger.error(
                            "Restore failed - no files extracted",
                            job_id=job_id,
                            repository=repository_path,
                            archive=archive_name,
                            destination=destination,
                            exit_code=process.returncode,
                            nfiles=nfiles,
                        )

                        # Send failure notification
                        try:
                            await notification_service.send_restore_failure(
                                db_session,
                                repository_path,
                                archive_name,
                                job.error_message,
                                None,
                            )
                        except Exception as e:
                            logger.warning(
                                "Failed to send restore failure notification",
                                error=str(e),
                            )
                    else:
                        # Files were restored, but with warnings
                        job.status = "completed_with_warnings"
                        job.progress = 100
                        job.progress_percent = 100.0
                        job.completed_at = datetime.now(timezone.utc)

                        stderr_output = "\n".join(stderr_lines)
                        job.error_message = json.dumps(
                            {
                                "key": "backend.errors.service.restoreCompletedWithWarnings",
                                "params": {"exitCode": process.returncode},
                            }
                        )
                        job.logs = f"STDOUT:\n{chr(10).join(stdout_lines)}\n\nSTDERR:\n{stderr_output}"

                        logger.warning(
                            "Restore completed with warnings",
                            job_id=job_id,
                            repository=repository_path,
                            archive=archive_name,
                            destination=destination,
                            exit_code=process.returncode,
                            nfiles=nfiles,
                        )

                        # Send warning notification (use success notification with note about warnings)
                        try:
                            await notification_service.send_restore_success(
                                db_session,
                                repository_path,
                                archive_name,
                                destination,
                                None,
                                None,
                            )
                        except Exception as e:
                            logger.warning(
                                "Failed to send restore warning notification",
                                error=str(e),
                            )
                else:
                    job.status = "failed"
                    stderr_output = "\n".join(stderr_lines)
                    job.error_message = json.dumps(
                        restore_error_detail(
                            "restoreFailedExitCode",
                            stderr_output,
                            exit_code=process.returncode,
                        )
                    )
                    job.completed_at = datetime.now(timezone.utc)
                    job.logs = f"STDOUT:\n{chr(10).join(stdout_lines)}\n\nSTDERR:\n{stderr_output}"

                    logger.error(
                        "Restore failed",
                        job_id=job_id,
                        return_code=process.returncode,
                        error=stderr_output,
                    )

                    # Send failure notification
                    try:
                        await notification_service.send_restore_failure(
                            db_session,
                            repository_path,
                            archive_name,
                            job.error_message,
                            None,
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to send restore failure notification", error=str(e)
                        )

                db_session.commit()

            except RestoreRefused as refused:
                logger.warning(
                    "Restore refused", job_id=job_id, reason=refused.detail.get("key")
                )
                job.status = "failed"
                job.error_message = json.dumps(refused.detail)
                job.completed_at = datetime.now(timezone.utc)
                db_session.commit()
                try:
                    await notification_service.send_restore_failure(
                        db_session,
                        repository_path,
                        archive_name,
                        job.error_message,
                        None,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to send restore failure notification", error=str(e)
                    )

            except Exception as e:
                # Handle any unexpected errors during extraction
                logger.error(
                    "Unexpected error during extraction", job_id=job_id, error=str(e)
                )
                job.status = "failed"
                job.error_message = json.dumps(
                    restore_error_detail("restoreFailed", str(e))
                )
                job.completed_at = datetime.now(timezone.utc)
                db_session.commit()

        except Exception as e:
            logger.error("Restore execution failed", job_id=job_id, error=str(e))

            # Update job status to failed
            try:
                job = resolve_restore_job(db_session, job_id)
                if job:
                    job.status = "failed"
                    job.error_message = json.dumps(
                        restore_error_detail("restoreFailed", str(e))
                    )
                    job.completed_at = datetime.now(timezone.utc)
                    db_session.commit()

                    # Send failure notification
                    try:
                        await notification_service.send_restore_failure(
                            db_session, repository_path, archive_name, str(e), None
                        )
                    except Exception as notif_error:
                        logger.warning(
                            "Failed to send restore failure notification",
                            error=str(notif_error),
                        )
                else:
                    logger.warning(
                        "Could not update job status - job was deleted during execution",
                        job_id=job_id,
                    )
            except Exception as update_error:
                # Job may have been deleted while running - that's okay
                logger.warning(
                    "Could not update job status (job may have been deleted during execution)",
                    job_id=job_id,
                    error=str(update_error),
                )
                db_session.rollback()
        finally:
            # Remove from running processes
            if job_id in self.running_processes:
                del self.running_processes[job_id]
                logger.debug("Removed restore process from tracking", job_id=job_id)

            cleanup_temp_key_file(temp_key_file)
            db_session.close()

    async def _restore_side_by_side(
        self,
        job_id: int,
        repository: Repository,
        repository_path: str,
        archive_name: str,
        stderr_lines: list[str],
        env: dict,
    ) -> list[dict]:
        from app.services.this_machine import _host_root

        host_root = _host_root()
        fallback = (
            host_root / side_by_side_restore.FALLBACK_DIR
            if host_root is not None
            else Path(settings.data_dir) / "restored"
        )

        async def extract(member: str, into: Path) -> int:
            cmd = BorgRouter(repository).build_restore_extract_command(
                repository_path=repository_path,
                archive_name=archive_name,
                paths=[member],
                remote_path=effective_repository_remote_path(repository),
                bypass_lock=repository.bypass_lock,
                strip_components=0,
                destination=str(into),
                existing_files="refuse",
            )
            process = await asyncio.create_subprocess_exec(
                *with_lock_wait(cmd, env),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                cwd=str(into),
                env=env,
            )
            # Tracked so cancel_restore stops the recovery too.
            self.running_processes[job_id] = process
            await process.communicate()
            return process.returncode

        async def owners(member: str) -> list[tuple[str, int, int]]:
            cmd = BorgRouter(repository).build_archive_items_command(
                repository_path=repository_path,
                archive_name=archive_name,
                paths=[member],
                remote_path=effective_repository_remote_path(repository),
                bypass_lock=repository.bypass_lock,
            )
            process = await asyncio.create_subprocess_exec(
                *with_lock_wait(cmd, env),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                stdin=asyncio.subprocess.DEVNULL,
                env=env,
            )
            self.running_processes[job_id] = process
            stdout, _ = await process.communicate()
            return side_by_side_restore.owners_from_list_output(
                process.returncode, stdout.decode(errors="replace")
            )

        return await side_by_side_restore.restore_side_by_side(
            side_by_side_restore.denied_paths(stderr_lines),
            destination=Path("/"),
            host_root=host_root,
            fallback_root=fallback,
            today=date.today(),
            extract=extract,
            owners=owners,
        )

    async def cancel_restore(self, job_id: int) -> bool:
        """
        Cancel a running restore job by terminating its process

        Args:
            job_id: The restore job ID to cancel

        Returns:
            True if the process was found and terminated, False otherwise
        """
        # Agent-delegated restores are stopped by asking the agent to cancel.
        agent_job_id = self.agent_restore_jobs.get(job_id)
        if agent_job_id is None:
            agent_job_id = self._linked_agent_restore_job(job_id)
        if agent_job_id is not None:
            return await self._cancel_agent_restore(job_id, agent_job_id)

        return await terminate_tracked_process(
            self.running_processes, job_id, "restore"
        )

    def _linked_agent_restore_job(self, job_id: int) -> Optional[int]:
        """The live agent job of a restore no task of this process has
        registered: after a server restart, until the restore is taken up
        again. Found by the link the job's payload carries."""
        from app.database.models import Operation
        from app.services.operations.executors.maintenance import live_agent_job_id

        db = SessionLocal()
        try:
            operation = db.get(Operation, job_id)
            if operation is None or operation.kind != "restore":
                return None
            return live_agent_job_id(db, operation)
        except Exception as exc:
            logger.warning(
                "Could not look for the restore's agent job",
                job_id=job_id,
                error=str(exc),
            )
            return None
        finally:
            db.close()

    async def _cancel_agent_restore(self, job_id: int, agent_job_id: int) -> bool:
        from app.database.models import AgentJob
        from app.services.agent_job_dispatcher import (
            dispatch_agent_cancel_if_connected,
        )

        db = SessionLocal()
        try:
            agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
            if agent_job is None:
                return False
            from app.services.repository_executor import TERMINAL_AGENT_STATUSES

            now = datetime.now(timezone.utc)
            # Each write is conditional on the status it was decided from, so
            # a verdict that commits in between stands. A job that moved
            # meanwhile (claimed, or put back on the queue by a heartbeat) is
            # looked at again.
            for _ in range(_AGENT_CANCEL_TRANSITION_ATTEMPTS):
                # A job no agent has taken is cancelled outright: no agent
                # would pick up a `cancel_requested` one.
                taken = (
                    db.query(AgentJob)
                    .filter(AgentJob.id == agent_job_id, AgentJob.status == "queued")
                    .update(
                        {
                            AgentJob.status: "canceled",
                            AgentJob.completed_at: now,
                            AgentJob.error_message: "Cancelled by user",
                            AgentJob.updated_at: now,
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if taken:
                    return True
                db.refresh(agent_job)
                if agent_job.status in TERMINAL_AGENT_STATUSES:
                    # Finished meanwhile: nothing to stop, no command to send.
                    return False
                if agent_job.status == "cancel_requested":
                    break
                asked = (
                    db.query(AgentJob)
                    .filter(
                        AgentJob.id == agent_job_id,
                        AgentJob.status.in_(("claimed", "running")),
                    )
                    .update(
                        {
                            AgentJob.status: "cancel_requested",
                            AgentJob.updated_at: now,
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if asked:
                    db.refresh(agent_job)
                    if agent_job.status in TERMINAL_AGENT_STATUSES:
                        return False
                    if agent_job.status == "queued":
                        # a heartbeat that read the job before the request
                        # put it back on the queue over it
                        continue
                    break
            else:
                db.refresh(agent_job)
                if agent_job.status not in ("claimed", "running", "cancel_requested"):
                    return False
            # A retry only sends the command again: a write would count as
            # the agent's activity and hold off the stall timer and reaper.
            return await dispatch_agent_cancel_if_connected(agent_job)
        except Exception as exc:
            logger.error(
                "Failed to cancel agent restore", job_id=job_id, error=str(exc)
            )
            return False
        finally:
            db.close()

    async def _execute_ssh_to_local(
        self,
        job_id: int,
        repository_path: str,
        archive_name: str,
        destination: str,
        paths: list = None,
        restore_layout: str = RESTORE_LAYOUT_PRESERVE_PATH,
        path_metadata: Optional[list] = None,
        existing_files: str = "refuse",
    ):
        """
        Execute restore from SSH repository to local destination
        Uses borg's native SSH repository support
        Similar to local_to_local but repository is on remote server
        """
        # This is essentially the same as local_to_local since borg handles SSH repos natively
        # The repository_path should already be in SSH URL format (ssh://user@host/path)
        await self._execute_local_to_local(
            job_id,
            repository_path,
            archive_name,
            destination,
            paths,
            restore_layout=restore_layout,
            path_metadata=path_metadata,
            existing_files=existing_files,
        )

    async def _execute_local_to_ssh(
        self,
        job_id: int,
        repository_path: str,
        archive_name: str,
        destination: str,
        paths: list = None,
        destination_connection_id: int = None,
        restore_layout: str = RESTORE_LAYOUT_PRESERVE_PATH,
        path_metadata: Optional[list] = None,
        existing_files: str = "refuse",
    ):
        """
        Execute restore from local repository to SSH destination using SSHFS.
        Single-phase approach: Mount SSH destination and extract directly (no temp storage needed).
        """
        from app.services.mount_service import mount_service

        db_session = SessionLocal()
        mount_id = None
        temp_key_file = None

        try:
            # Get job record
            job = resolve_restore_job(db_session, job_id)
            if not job:
                logger.error("Restore job not found", job_id=job_id)
                return

            # Get repository details
            repository = (
                db_session.query(Repository)
                .filter(Repository.path == repository_path)
                .first()
            )

            # Get SSH connection details
            if not destination_connection_id:
                raise ValueError("SSH destination requires destination_connection_id")

            ssh_connection = (
                db_session.query(SSHConnection)
                .filter(SSHConnection.id == destination_connection_id)
                .first()
            )
            if not ssh_connection:
                raise ValueError(
                    f"SSH connection {destination_connection_id} not found"
                )

            # Update job status to running
            try:
                job.status = "running"
                job.started_at = datetime.now(timezone.utc)
                db_session.commit()
            except Exception as status_error:
                logger.warning(
                    "Could not update job to running status",
                    job_id=job_id,
                    error=str(status_error),
                )
                return

            logger.info(
                "Starting local→SSH restore via SSHFS",
                job_id=job_id,
                repository=repository_path,
                archive=archive_name,
                ssh_destination=f"{ssh_connection.username}@{ssh_connection.host}:{destination}",
                restore_layout=restore_layout,
            )

            # Mount SSH destination via SSHFS
            job.current_file = "Mounting SSH destination..."
            db_session.commit()

            logger.info("Mounting SSH destination", destination=destination)

            temp_root, mount_info_list = await mount_service.mount_ssh_paths_shared(
                connection_id=destination_connection_id,
                remote_paths=[destination],
                job_id=job_id,
                # Extract must write faithful symlinks. With follow_symlinks the
                # mount dereferences each just-created link, so borg's attr step
                # follows to the (often missing) target and fails with an I/O
                # error on every symlink. no_contain_symlinks avoids that and
                # keeps absolute/broken links intact. See _sshfs_symlink_options.
                preserve_symlinks=True,
            )

            if not mount_info_list:
                raise Exception("Failed to mount SSH destination")

            mount_id, relative_path = mount_info_list[0]
            mount_path = os.path.join(temp_root, relative_path)

            logger.info(
                "SSH destination mounted",
                mount_path=mount_path,
                mount_id=mount_id,
                destination=destination,
            )

            # Ensure mount directory exists
            os.makedirs(mount_path, exist_ok=True)

            strip_components = compute_restore_strip_components(
                paths or [],
                restore_layout=restore_layout,
                path_metadata=path_metadata,
            )
            repo_for_routing = repository or SimpleNamespace(
                borg_version=1,
                path=repository_path,
                remote_path=None,
                bypass_lock=False,
                passphrase=None,
            )
            cmd = BorgRouter(repo_for_routing).build_restore_extract_command(
                repository_path=repository_path,
                archive_name=archive_name,
                paths=paths or [],
                remote_path=(
                    effective_repository_remote_path(repository) if repository else None
                ),
                bypass_lock=repository.bypass_lock if repository else False,
                strip_components=strip_components,
                destination=mount_path,
                existing_files=existing_files,
            )

            # Set up environment
            if repository:
                env, temp_key_file = build_repository_borg_env(repository, db_session)
            else:
                env = os.environ.copy()
                env["BORG_LOCK_WAIT"] = "180"
                env["BORG_HOSTNAME_IS_UNIQUE"] = "yes"
                env["BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK"] = "yes"
                env["BORG_RELOCATED_REPO_ACCESS_IS_OK"] = "yes"
                # modern exit codes, as setup_borg_env sets on the repository path
                env.setdefault("BORG_EXIT_CODES", "modern")
                env["BORG_RSH"] = f"ssh {' '.join(get_standard_ssh_opts())}"

            logger.info(
                "Executing extraction to SSHFS mount",
                command=" ".join(cmd),
                cwd=mount_path,
            )

            # While Borg runs, the session and the job's rows are used in
            # threads only, one turn at a time; the loop keeps plain values.
            # The session's read ends here, and with it its hold on a pooled
            # connection; before Borg is started, so that a rollback that
            # fails leaves no Borg behind.
            turns = JobSessionTurns(db_session, job_id=job_id, job_type="restore")
            live = JobLiveValues(job, *_LIVE_RESTORE_PROGRESS)
            db_session.rollback()

            # Execute extraction (same logic as local restore)
            process = await asyncio.create_subprocess_exec(
                *with_lock_wait(cmd, env),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.PIPE,
                cwd=mount_path,
                env=env,
            )

            if process.stdin:
                process.stdin.close()

            self.running_processes[job_id] = process

            # Track extraction progress
            current_file = ""
            stderr_lines = []
            last_update_time = datetime.now(timezone.utc)
            seen_files = set()
            nfiles = 0
            speed_tracking = []
            SPEED_WINDOW_SECONDS = 30

            async def read_stderr():
                nonlocal current_file, last_update_time, nfiles, speed_tracking
                buffer = b""

                while True:
                    chunk = await process.stderr.read(8192)
                    if not chunk:
                        if not buffer:
                            break
                        chunk = b"\n"  # Process the final unterminated diagnostic.

                    buffer += chunk

                    while b"\r" in buffer or b"\n" in buffer:
                        r_pos = buffer.find(b"\r")
                        n_pos = buffer.find(b"\n")

                        if r_pos == -1:
                            pos = n_pos
                            sep_len = 1
                        elif n_pos == -1:
                            pos = r_pos
                            sep_len = 1
                        else:
                            pos = min(r_pos, n_pos)
                            sep_len = 1

                        if pos == -1:
                            break

                        line_bytes = buffer[:pos]
                        buffer = buffer[pos + sep_len :]

                        if not line_bytes:
                            continue

                        line_text = line_bytes.decode("utf-8", errors="replace").strip()
                        if line_text:
                            stderr_lines.append(line_text)

                            try:
                                if line_text and line_text[0] == "{":
                                    json_msg = json.loads(line_text)
                                    msg_type = json_msg.get("type")

                                    if (
                                        msg_type == "progress_percent"
                                        and not json_msg.get("finished")
                                    ):
                                        restored_size = json_msg.get("current", 0)
                                        original_size = json_msg.get("total", 0)
                                        file_info = json_msg.get("info", [])
                                        current_file = file_info[0] if file_info else ""

                                        live.restored_size = restored_size
                                        live.original_size = original_size

                                        if original_size > 0:
                                            live.progress_percent = min(
                                                100.0,
                                                (restored_size / original_size) * 100.0,
                                            )

                                        if (
                                            current_file
                                            and current_file not in seen_files
                                        ):
                                            seen_files.add(current_file)
                                            nfiles = len(seen_files)

                                        live.current_file = (
                                            f"Extracting: {current_file}"
                                        )
                                        live.nfiles = nfiles

                                        # Calculate speed
                                        if restored_size > 0:
                                            current_time = (
                                                asyncio.get_event_loop().time()
                                            )
                                            speed_tracking.append(
                                                (current_time, restored_size)
                                            )
                                            speed_tracking[:] = [
                                                (t, s)
                                                for t, s in speed_tracking
                                                if current_time - t
                                                <= SPEED_WINDOW_SECONDS
                                            ]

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
                                                    live.restore_speed = (
                                                        size_diff / (1024 * 1024)
                                                    ) / time_diff

                                                remaining_bytes = (
                                                    original_size - restored_size
                                                )
                                                if (
                                                    remaining_bytes > 0
                                                    and live.restore_speed > 0
                                                ):
                                                    remaining_mb = remaining_bytes / (
                                                        1024 * 1024
                                                    )
                                                    live.estimated_time_remaining = int(
                                                        remaining_mb
                                                        / live.restore_speed
                                                    )
                                                else:
                                                    live.estimated_time_remaining = 0

                                        now = datetime.now(timezone.utc)
                                        if (
                                            now - last_update_time
                                        ).total_seconds() >= PROGRESS_WRITE_INTERVAL:
                                            turns.start_write(job, live)
                                            last_update_time = now
                                            logger.info(
                                                "Restore progress",
                                                job_id=job_id,
                                                percent=live.progress_percent,
                                                file=current_file[:50]
                                                if current_file
                                                else "",
                                            )
                            except (json.JSONDecodeError, Exception) as e:
                                pass

            async def read_stdout():
                async for line in process.stdout:
                    pass  # Discard stdout

            # The progress write still under way ends first, also when a
            # stream fails or the task is cancelled; no turn is made after
            # that, and the rows are the loop's again.
            try:
                await turns.follow(read_stderr(), read_stdout(), strict=True)
            finally:
                live.apply_to(job)
            await process.wait()

            job.logs = "\n".join(stderr_lines[-100:])
            warning = is_borg_warning_exit_code(process.returncode)
            if process.returncode != 0 and (not warning or nfiles == 0):
                # Match local restores: a warning without extracted files must
                # not claim the restore succeeded merely because Borg finished.
                stderr_output = "\n".join(stderr_lines)
                job.status = "failed"
                job.error_message = json.dumps(
                    zero_file_restore_detail(process.returncode, stderr_output)
                    if warning
                    else restore_error_detail(
                        "restoreFailedExitCode",
                        stderr_output,
                        exit_code=process.returncode,
                    )
                )
                job.completed_at = datetime.now(timezone.utc)
                db_session.commit()
                try:
                    await notification_service.send_restore_failure(
                        db_session,
                        repository_path,
                        archive_name,
                        job.error_message,
                        None,
                    )
                except Exception as notification_error:
                    logger.warning(
                        "Failed to send restore failure notification",
                        error=str(notification_error),
                    )
                return

            if warning:
                logger.warning(
                    "Restore completed with warnings",
                    mount_path=mount_path,
                    nfiles=nfiles,
                )
            logger.info(
                "Restore extraction successful", mount_path=mount_path, nfiles=nfiles
            )

            # Mark as completed
            job.status = (
                "completed" if process.returncode == 0 else "completed_with_warnings"
            )
            if is_borg_warning_exit_code(process.returncode):
                # Any warning code, not just the legacy 1: this carries the
                # text the UI shows beside "completed with warnings", and a
                # modern warning (100-127) would otherwise leave it empty.
                job.error_message = json.dumps(
                    {
                        "key": "backend.errors.service.restoreCompletedWithWarnings",
                        "params": {"exitCode": process.returncode},
                    }
                )
            job.progress = 100
            job.progress_percent = 100.0
            job.completed_at = datetime.now(timezone.utc)
            job.current_file = "Restore completed"
            db_session.commit()

            logger.info(
                "Local→SSH restore completed successfully via SSHFS",
                job_id=job_id,
                repository=repository_path,
                archive=archive_name,
                destination=f"{ssh_connection.host}:{destination}",
                nfiles=nfiles,
            )

            # Send success notification
            try:
                await notification_service.send_restore_success(
                    db_session,
                    repository_path,
                    archive_name,
                    f"{ssh_connection.host}:{destination}",
                    None,
                    None,
                )
            except Exception as e:
                logger.warning(
                    "Failed to send restore success notification", error=str(e)
                )

        except Exception as e:
            logger.error("Local→SSH restore failed", job_id=job_id, error=str(e))

            try:
                job = resolve_restore_job(db_session, job_id)
                if job:
                    job.status = "failed"
                    job.error_message = json.dumps(
                        e.detail
                        if isinstance(e, RestoreRefused)
                        else restore_error_detail("restoreFailed", str(e))
                    )
                    job.completed_at = datetime.now(timezone.utc)
                    db_session.commit()

                    # Send failure notification
                    try:
                        await notification_service.send_restore_failure(
                            db_session,
                            repository_path,
                            archive_name,
                            job.error_message
                            if isinstance(e, RestoreRefused)
                            else str(e),
                            None,
                        )
                    except Exception as notif_error:
                        logger.warning(
                            "Failed to send restore failure notification",
                            error=str(notif_error),
                        )
            except Exception as update_error:
                logger.warning(
                    "Could not update job status",
                    job_id=job_id,
                    error=str(update_error),
                )
                db_session.rollback()

        finally:
            # Cleanup: Unmount SSHFS
            if mount_id:
                try:
                    logger.info("Unmounting SSH destination", mount_id=mount_id)
                    await mount_service.unmount(mount_id)
                except Exception as unmount_error:
                    logger.error(
                        "Failed to unmount SSH destination",
                        mount_id=mount_id,
                        error=str(unmount_error),
                    )

            # Remove from running processes
            cleanup_temp_key_file(temp_key_file)
            if job_id in self.running_processes:
                del self.running_processes[job_id]

            db_session.close()


# Global instance
restore_service = RestoreService()
