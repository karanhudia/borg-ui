from datetime import datetime
from pathlib import Path
import structlog
from sqlalchemy.orm import Session
from app.utils.proc_stat import get_process_start_time
from app.database.models import Repository
from app.database.database import JobSessionTurns, SessionLocal, check_out_off_loop
from app.config import settings
from app.core.borg import borg
from app.services.operations.job_facade import refresh_job, resolve_maintenance_job
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
    with_lock_wait,
)

from app.services.borg_job_process import (
    BorgJobRuns,
    classify_exit,
    run_borg_job_process,
)
from app.services.borg_job_record import JobWrites, write_log

logger = structlog.get_logger()

CANCELLATION_HEARTBEAT_INTERVAL = 3.0


class DeleteArchiveService:
    """Service for executing archive delete operations with real-time progress tracking"""

    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runs = BorgJobRuns()
        self.running_processes = self.runs.running_processes

    async def execute_delete(
        self, job_id: int, repository_id: int, archive_name: str, db: Session = None
    ):
        """Execute archive delete operation with progress tracking"""

        # Create a new database session for this background task
        db = SessionLocal()
        job = None
        temp_key_file = None
        writes = JobWrites(
            db, action="delete", job_id=job_id, repository_id=repository_id
        )
        self.runs.begin(job_id)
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
                await writes.write_missing_repository(job, datetime.utcnow())
                return

            # Update job status
            await writes.write(
                "start",
                job,
                status="running",
                started_at=datetime.utcnow(),
                progress_message="Starting archive deletion",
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

            # While Borg runs, the session and the job's rows are used in
            # threads only, one turn at a time. The commit of the PID below
            # ends the session's transaction, and with it its hold on a pooled
            # connection: nothing here reads the rows again before Borg has
            # ended.
            turns = JobSessionTurns(db, job_id=job_id, job_type="delete_archive")

            async def store_pid(process):
                """PID and start time, for orphan detection"""
                process_start_time = get_process_start_time(process.pid)
                await writes.write(
                    "store_pid",
                    job,
                    process_pid=process.pid,
                    process_start_time=process_start_time,
                    progress=50,
                    progress_message=f"Deleting archive {archive_name}",
                )

                logger.info(
                    "Stored PID tracking info",
                    job_id=job_id,
                    pid=process.pid,
                    start_time=process_start_time,
                )

            # In-memory log buffer
            log_buffer = []
            cancel_read = False

            def read_status_turn():
                nonlocal cancel_read
                refresh_job(db, job)
                cancel_read = job.status == "cancelled"
                return job.status

            def on_line(stream, line_str):
                """Keep what Borg prints on stderr."""
                if stream == "stderr" and line_str:
                    log_buffer.append(line_str)

            returncode = await run_borg_job_process(
                with_lock_wait(cmd, env),
                env=env,
                job_id=job_id,
                label="delete_archive",
                runs=self.runs,
                turns=turns,
                read_status=read_status_turn,
                heartbeat_interval=CANCELLATION_HEARTBEAT_INTERVAL,
                on_started=store_pid,
                on_line=on_line,
            )

            # the reads and the end write after Borg
            await check_out_off_loop(db)

            # By what the heartbeats read, not by the row as it is now: Borg
            # may have removed the archive before it was marked.
            status = classify_exit(returncode, cancelled=cancel_read)
            if status == "failed" and job_id in self.runs.cancel_requested:
                # A Borg that `cancel_delete` ended. One that finished before
                # the signal reached it keeps its own verdict.
                status = "cancelled"
            job.status = status

            # Handle process completion
            if status == "cancelled":
                job.progress_message = "Archive deletion cancelled"
                logger.info("Delete job cancelled", job_id=job_id)
            elif status == "completed":
                job.progress = 100
                job.progress_message = f"Archive {archive_name} deleted successfully"
                logger.info("Delete job completed", job_id=job_id)
            elif status == "completed_with_warnings":
                job.progress = 100
                job.progress_message = (
                    f"Archive {archive_name} deleted with warnings "
                    f"(exit code {returncode})"
                )
                job.error_message = (
                    f"Archive deletion completed with warnings (exit code {returncode})"
                )
                if log_buffer:
                    job.error_message += "\n\n" + "\n".join(
                        log_buffer[-50:]
                    )  # Last 50 lines
                logger.warning(
                    "Delete job completed with warnings",
                    job_id=job_id,
                    exit_code=returncode,
                )
            else:
                job.progress_message = "Archive deletion failed"
                # Capture error from stderr
                if log_buffer:
                    job.error_message = "\n".join(log_buffer[-50:])  # Last 50 lines
                logger.error("Delete job failed", job_id=job_id, return_code=returncode)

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
                log_file = self.log_dir / f"delete_archive_{job_id}.log"
                if write_log(log_file, "\n".join(log_buffer), job_id=job_id) is None:
                    job.log_file_path = str(log_file)
                    job.has_logs = True

            job.completed_at = completed_at
            await writes.write_end(job, ["progress", "progress_message"])

            logger.info("Delete job finished", job_id=job_id, status=status)

        except Exception as e:
            logger.error("Failed to execute delete job", job_id=job_id, error=str(e))
            await writes.write_failure(job, e, datetime.utcnow())
        finally:
            self.runs.end(job_id)
            cleanup_temp_key_file(temp_key_file)
            db.close()

    async def cancel_delete(self, job_id: int, db: Session) -> bool:
        """Cancel a running delete job.

        A tracked Borg is ended first, and `execute_delete` writes
        `cancelled` once it is gone: a row that reads `cancelled` no longer
        has a Borg holding the repository lock. True when the process has
        ended. A run with no process to end gets its mark and False is
        returned: the run ends Borg once it has started it. Only a job
        without a run is marked on its row.
        """
        process = self.running_processes.get(job_id)
        if process is not None and process.returncode is None:
            # Nothing is read here: the caller's connection goes back to the
            # pool for the wait on Borg.
            db.rollback()
            return await self.runs.cancel(job_id, "delete_archive")

        if job_id in self.runs.active_runs:
            if process is None:
                self.runs.request_cancel(job_id)
            return False

        job = resolve_maintenance_job(db, job_id, "delete_archive")
        if not job:
            raise ValueError(f"Delete job {job_id} not found")

        if job.status not in ("running", "cancelled"):
            raise ValueError(
                f"Delete job {job_id} is not running (status: {job.status})"
            )

        if job.status == "cancelled":
            # marked by an earlier call, and still nothing to end
            return False

        # Mark as cancelled in database
        job.status = "cancelled"
        db.commit()

        logger.info("Delete job marked for cancellation", job_id=job_id)
        return False


# Global service instance
delete_archive_service = DeleteArchiveService()
