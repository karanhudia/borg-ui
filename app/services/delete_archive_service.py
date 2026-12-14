import asyncio
from datetime import datetime
from pathlib import Path
import structlog
from sqlalchemy.orm import Session
from app.utils.proc_stat import get_process_start_time
from app.database.models import Repository
from app.database.database import JobSessionTurns, SessionLocal
from app.config import settings
from app.core.borg import borg
from app.core.borg_errors import is_borg_warning_exit_code
from app.services.operations.job_facade import refresh_job, resolve_maintenance_job
from app.utils.db_retries import commit_with_retry
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
    with_lock_wait,
)

from app.services.process_cancel import (
    end_unread_process,
    heartbeats_while_running,
    terminate_process,
    terminate_tracked_process,
)

logger = structlog.get_logger()

CANCELLATION_HEARTBEAT_INTERVAL = 3.0


class DeleteArchiveService:
    """Service for executing archive delete operations with real-time progress tracking"""

    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.running_processes = {}  # Track running processes by job_id
        # Jobs whose process `cancel_delete` is ending or has ended.
        self.cancel_requested = set()

    async def execute_delete(
        self, job_id: int, repository_id: int, archive_name: str, db: Session = None
    ):
        """Execute archive delete operation with progress tracking"""

        # Create a new database session for this background task
        db = SessionLocal()

        temp_key_file = None
        try:
            # Get job
            job = resolve_maintenance_job(db, job_id, "delete_archive")
            if not job:
                logger.error("Delete archive job not found", job_id=job_id)
                return

            # Get repository
            repository = (
                db.query(Repository).filter(Repository.id == repository_id).first()
            )
            if not repository:
                logger.error("Repository not found", repository_id=repository_id)
                completed_at = datetime.utcnow()

                def persist_missing_repo_state():
                    job.status = "failed"
                    job.error_message = f"Repository not found (ID: {repository_id})"
                    job.completed_at = completed_at

                await commit_with_retry(
                    db,
                    prepare=persist_missing_repo_state,
                    logger=logger,
                    action="delete_missing_repo",
                    job_id=job_id,
                    repository_id=repository_id,
                )
                return

            # Update job status
            started_at = datetime.utcnow()

            def persist_start_state():
                job.status = "running"
                job.started_at = started_at
                job.progress_message = "Starting archive deletion"

            await commit_with_retry(
                db,
                prepare=persist_start_state,
                logger=logger,
                action="delete_start",
                job_id=job_id,
                repository_id=repository_id,
            )

            env, temp_key_file = build_repository_borg_env(
                repository,
                db,
                keepalive=True,
            )

            # Build command
            cmd = [borg.borg_cmd, "delete", "--stats", "--progress"]
            if remote_path := effective_repository_remote_path(repository):
                cmd.extend(["--remote-path", remote_path])
            cmd.extend(["--", f"{repository.path}::{archive_name}"])

            logger.info(
                "Starting borg delete",
                job_id=job_id,
                repository=repository.path,
                archive=archive_name,
                command=" ".join(cmd),
            )

            # Execute command
            process = await asyncio.create_subprocess_exec(
                *with_lock_wait(cmd, env),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )

            # Store PID and start time for orphan detection
            process_start_time = get_process_start_time(process.pid)

            def persist_pid_tracking():
                job.process_pid = process.pid
                job.process_start_time = process_start_time
                job.progress = 50
                job.progress_message = f"Deleting archive {archive_name}"

            await commit_with_retry(
                db,
                prepare=persist_pid_tracking,
                logger=logger,
                action="delete_store_pid",
                job_id=job_id,
                repository_id=repository_id,
            )

            # While Borg runs, the session and the job's rows are used in
            # threads only, one turn at a time. The commit above has ended
            # the session's transaction, and with it its hold on a pooled
            # connection: nothing here reads the rows again before Borg has
            # ended.
            turns = JobSessionTurns(db, job_id=job_id, job_type="delete_archive")

            logger.info(
                "Stored PID tracking info",
                job_id=job_id,
                pid=process.pid,
                start_time=process_start_time,
            )

            # Track this process so it can be cancelled
            self.running_processes[job_id] = process

            # Flag to track cancellation
            cancelled = False

            # In-memory log buffer
            log_buffer = []

            def read_status_turn():
                refresh_job(db, job)
                return job.status

            async def check_cancellation():
                """Periodic heartbeat to check for cancellation"""
                nonlocal cancelled
                async for _ in heartbeats_while_running(
                    process, CANCELLATION_HEARTBEAT_INTERVAL
                ):
                    if cancelled:
                        break
                    if await turns.heartbeat(read_status_turn) == "cancelled":
                        logger.info(
                            "Delete job cancelled, terminating process", job_id=job_id
                        )
                        cancelled = True
                        await terminate_process(process, job_id, "delete_archive")
                        break

            async def stream_logs():
                """Stream log output from process"""
                nonlocal cancelled
                try:
                    async for line in process.stderr:
                        if cancelled:
                            # Read on to the end: the exit is only reported once
                            # the pipe is closed.
                            continue

                        line_str = line.decode("utf-8", errors="replace").strip()
                        if line_str:
                            log_buffer.append(line_str)

                except Exception as e:
                    logger.error("Error reading process output", error=str(e))

            async def stop_delete():
                nonlocal cancelled
                logger.info("Delete task cancelled", job_id=job_id)
                cancelled = True
                await end_unread_process(process, job_id, "delete_archive")

            # Run both tasks concurrently. A heartbeat in its turn is waited
            # for, also by a task that is cancelled meanwhile: its thread
            # uses the session.
            await turns.follow(check_cancellation(), stream_logs(), stop=stop_delete)

            # Wait for process to complete
            if process.returncode is None:
                await process.wait()

            # Clean up process tracking
            self.running_processes.pop(job_id, None)

            # A Borg that `cancel_delete` ended. One that finished before
            # the signal reached it keeps its own verdict.
            if (
                job_id in self.cancel_requested
                and process.returncode != 0
                and not is_borg_warning_exit_code(process.returncode)
            ):
                cancelled = True

            # Handle process completion
            if cancelled:
                job.status = "cancelled"
                job.progress_message = "Archive deletion cancelled"
                logger.info("Delete job cancelled", job_id=job_id)
            elif process.returncode == 0:
                job.status = "completed"
                job.progress = 100
                job.progress_message = f"Archive {archive_name} deleted successfully"
                logger.info("Delete job completed", job_id=job_id)
            elif is_borg_warning_exit_code(process.returncode):
                # Warning (legacy exit code 1 or modern exit codes 100-127)
                job.status = "completed_with_warnings"
                job.progress = 100
                job.progress_message = f"Archive {archive_name} deleted with warnings (exit code {process.returncode})"
                job.error_message = f"Archive deletion completed with warnings (exit code {process.returncode})"
                if log_buffer:
                    job.error_message += "\n\n" + "\n".join(
                        log_buffer[-50:]
                    )  # Last 50 lines
                logger.warning(
                    "Delete job completed with warnings",
                    job_id=job_id,
                    exit_code=process.returncode,
                )
            else:
                job.status = "failed"
                job.progress_message = "Archive deletion failed"
                # Capture error from stderr
                if log_buffer:
                    job.error_message = "\n".join(log_buffer[-50:])  # Last 50 lines
                logger.error(
                    "Delete job failed", job_id=job_id, return_code=process.returncode
                )

            # A deleted archive is recorded on its backup job - the same mark
            # the prune paths set. The row stays as the run's record.
            # one completion time for the job row and for the mark on the
            # backup job of the deleted archive
            completed_at = datetime.utcnow()
            if job.status in ("completed", "completed_with_warnings"):
                from app.services.job_history_retention import (
                    mark_jobs_of_pruned_archives,
                )

                mark_jobs_of_pruned_archives(
                    db,
                    repository_id,
                    {archive_name},
                    created_before=job.started_at,
                    pruned_at=completed_at,
                )

            # Save logs
            if log_buffer:
                log_file_path = self.log_dir / f"delete_archive_{job_id}.log"
                with open(log_file_path, "w") as f:
                    f.write("\n".join(log_buffer))
                job.log_file_path = str(log_file_path)
                job.has_logs = True

            final_status = job.status
            final_progress = job.progress
            final_progress_message = job.progress_message
            final_error_message = job.error_message
            final_log_file_path = job.log_file_path
            final_has_logs = job.has_logs

            def persist_final_state():
                job.status = final_status
                job.progress = final_progress
                job.progress_message = final_progress_message
                job.error_message = final_error_message
                job.log_file_path = final_log_file_path
                job.has_logs = final_has_logs
                job.completed_at = completed_at

            await commit_with_retry(
                db,
                prepare=persist_final_state,
                logger=logger,
                action="delete_finalize",
                job_id=job_id,
                repository_id=repository_id,
            )

            logger.info("Delete job finished", job_id=job_id, status=job.status)

        except Exception as e:
            logger.error("Failed to execute delete job", job_id=job_id, error=str(e))
            try:
                completed_at = datetime.utcnow()

                error_message = str(e)

                def persist_failure_state():
                    job.status = "failed"
                    job.error_message = error_message
                    job.completed_at = completed_at

                await commit_with_retry(
                    db,
                    prepare=persist_failure_state,
                    logger=logger,
                    action="delete_fail",
                    job_id=job_id,
                    repository_id=repository_id,
                )
            except:
                pass
        finally:
            self.cancel_requested.discard(job_id)
            cleanup_temp_key_file(temp_key_file)
            db.close()

    async def cancel_delete(self, job_id: int, db: Session) -> bool:
        """Cancel a running delete job.

        A tracked Borg is ended first, and `execute_delete` writes
        `cancelled` once it is gone: a row that reads `cancelled` no longer
        has a Borg holding the repository lock. True when the process has
        ended. With nothing tracked yet the row is marked and False is
        returned: the run's heartbeat reads the mark, and a caller that asks
        again ends the process once it is tracked.
        """
        process = self.running_processes.get(job_id)
        if process is not None and process.returncode is None:
            self.cancel_requested.add(job_id)
            # Nothing is read here: the caller's connection goes back to the
            # pool for the wait on Borg.
            db.rollback()
            return await terminate_tracked_process(
                self.running_processes, job_id, "delete_archive"
            )

        job = resolve_maintenance_job(db, job_id, "delete_archive")
        if not job:
            raise ValueError(f"Delete job {job_id} not found")

        if job.status == "cancelled":
            # marked by an earlier call, and still nothing to end
            return False

        if job.status != "running":
            raise ValueError(
                f"Delete job {job_id} is not running (status: {job.status})"
            )

        # Mark as cancelled in database
        job.status = "cancelled"
        db.commit()

        logger.info("Delete job marked for cancellation", job_id=job_id)
        return False


# Global service instance
delete_archive_service = DeleteArchiveService()
