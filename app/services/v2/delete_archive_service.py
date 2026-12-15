"""Borg 2 archive delete service.

Mirrors delete_archive_service.py but uses borg2 for the delete command and
automatically runs compact() afterwards — required in Borg 2 to free space.
"""

from datetime import datetime, timezone
from pathlib import Path
import structlog

from app.database.models import Repository
from app.database.database import SessionLocal
from app.core.borg2 import borg2
from app.core.borg_errors import is_borg_warning_exit_code
from app.config import settings
from app.services.operations.job_facade import claim_running, resolve_maintenance_job
from app.services.process_cancel import terminate_tracked_process
from app.utils.db_retries import commit_with_retry
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
)

logger = structlog.get_logger()


class DeleteArchiveV2Service:
    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.running_processes: dict = {}

    async def cancel_delete(self, job_id: int) -> bool:
        """Cancel a running borg2 delete by terminating its tracked process.

        Whichever of the two steps is in flight - the delete itself or the
        mandatory compact that follows it - is the one tracked, so a cancel
        during either releases the repository lock instead of leaving Borg
        holding it while the row says cancelled.
        """
        return await terminate_tracked_process(
            self.running_processes, job_id, "borg2 delete_archive"
        )

    async def execute_delete(
        self, job_id: int, repository_id: int, archive_name: str, _db=None
    ):
        """Delete a Borg 2 archive and compact the repository to free space."""
        db = SessionLocal()
        temp_key_file = None
        try:
            job = resolve_maintenance_job(db, job_id, "delete_archive")
            if not job:
                logger.error("Borg2 delete job not found", job_id=job_id)
                return

            repo = db.query(Repository).filter(Repository.id == repository_id).first()
            if not repo:

                def persist_missing_repo_state():
                    job.status = "failed"
                    job.error_message = "Repository not found"

                await commit_with_retry(
                    db,
                    prepare=persist_missing_repo_state,
                    logger=logger,
                    action="borg2_delete_missing_repo",
                    job_id=job_id,
                    repository_id=repository_id,
                )
                return

            started_at = datetime.now(timezone.utc)
            claimed = 0

            def persist_start_state():
                nonlocal claimed
                claimed = claim_running(db, job_id, "delete_archive", started_at)

            await commit_with_retry(
                db,
                prepare=persist_start_state,
                logger=logger,
                action="borg2_delete_start",
                job_id=job_id,
                repository_id=repository_id,
            )
            if not claimed:
                logger.warning(
                    "Delete job reached a terminal state before start, skipping",
                    job_id=job_id,
                )
                return

            def persist_progress_state():
                job.progress = 10
                job.progress_message = "Deleting archive..."

            await commit_with_retry(
                db,
                prepare=persist_progress_state,
                logger=logger,
                action="borg2_delete_progress",
                job_id=job_id,
                repository_id=repository_id,
            )

            env, temp_key_file = build_repository_borg_env(repo, db, keepalive=True)

            def track(process):
                self.running_processes[job_id] = process

            # Step 1: delete the archive
            delete_result = await borg2.delete_archive(
                repository=repo.path,
                archive=archive_name,
                passphrase=repo.passphrase,
                remote_path=effective_repository_remote_path(repo),
                env=env,
                on_process=track,
            )

            # Borg's warning exit codes (legacy 1, modern 100-127): the delete
            # ran to completion, so the compact follows as after a clean one.
            delete_exit_code = delete_result.get("return_code")
            delete_warned = is_borg_warning_exit_code(delete_exit_code)

            if not delete_result["success"] and not delete_warned:
                completed_at = datetime.now(timezone.utc)

                def persist_delete_failure():
                    job.status = "failed"
                    job.error_message = delete_result["stderr"]
                    job.completed_at = completed_at

                await commit_with_retry(
                    db,
                    prepare=persist_delete_failure,
                    logger=logger,
                    action="borg2_delete_delete_fail",
                    job_id=job_id,
                    repository_id=repository_id,
                )
                logger.error(
                    "Borg2 delete archive failed",
                    job_id=job_id,
                    stderr=delete_result["stderr"],
                )
                return

            # Step 2: compact (mandatory in borg2 to reclaim space)
            def persist_compact_transition():
                job.progress = 60
                job.progress_message = "Compacting repository to free space..."

            await commit_with_retry(
                db,
                prepare=persist_compact_transition,
                logger=logger,
                action="borg2_delete_compact_transition",
                job_id=job_id,
                repository_id=repository_id,
            )

            compact_result = await borg2.compact(
                repository=repo.path,
                passphrase=repo.passphrase,
                remote_path=effective_repository_remote_path(repo),
                env=env,
                on_process=track,
            )

            if not compact_result["success"]:
                # Compact failure is non-fatal — archive was deleted successfully
                logger.warning(
                    "Borg2 post-delete compact failed",
                    job_id=job_id,
                    stderr=compact_result["stderr"],
                )

            completed_at = datetime.now(timezone.utc)

            warning_message = None
            if delete_warned:
                warning_message = (
                    f"Archive deletion completed with warnings "
                    f"(exit code {delete_exit_code})"
                )
                stderr_lines = (delete_result.get("stderr") or "").splitlines()
                if stderr_lines:
                    warning_message += "\n\n" + "\n".join(stderr_lines[-50:])

            def persist_final_state():
                if delete_warned:
                    job.status = "completed_with_warnings"
                    job.progress_message = (
                        f"Archive deleted with warnings (exit code {delete_exit_code})"
                    )
                    job.error_message = warning_message
                else:
                    job.status = "completed"
                    job.progress_message = "Archive deleted and repository compacted"
                job.progress = 100
                job.completed_at = completed_at

            await commit_with_retry(
                db,
                prepare=persist_final_state,
                logger=logger,
                action="borg2_delete_finalize",
                job_id=job_id,
                repository_id=repository_id,
            )

            if delete_warned:
                logger.warning(
                    "Borg2 archive deleted with warnings",
                    job_id=job_id,
                    archive=archive_name,
                    exit_code=delete_exit_code,
                )
            else:
                logger.info(
                    "Borg2 archive deleted successfully",
                    job_id=job_id,
                    archive=archive_name,
                )

        except Exception as e:
            logger.error(
                "Borg2 delete archive service error", job_id=job_id, error=str(e)
            )
            try:
                job = resolve_maintenance_job(db, job_id, "delete_archive")
                if job:
                    completed_at = datetime.now(timezone.utc)

                    error_message = str(e)

                    def persist_failure_state():
                        job.status = "failed"
                        job.error_message = error_message
                        job.completed_at = completed_at

                    await commit_with_retry(
                        db,
                        prepare=persist_failure_state,
                        logger=logger,
                        action="borg2_delete_fail",
                        job_id=job_id,
                        repository_id=repository_id,
                    )
            except Exception:
                pass
        finally:
            self.running_processes.pop(job_id, None)
            cleanup_temp_key_file(temp_key_file)
            db.close()


delete_archive_v2_service = DeleteArchiveV2Service()
