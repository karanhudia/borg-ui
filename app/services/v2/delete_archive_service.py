"""Borg 2 archive delete service.

Mirrors delete_archive_service.py for Borg 2: deletes the archive, then runs
the compact that Borg 2 needs to free its space.
"""

from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
import structlog

from app.config import settings
from app.core.borg2 import _get_borg2_binary, ensure_borg2_repository_url
from app.database.database import (
    JobSessionTurns,
    SessionLocal,
    check_out_off_loop,
    run_off_loop,
)
from app.database.models import Repository
from app.services.borg_job_process import (
    BorgJobRuns,
    classify_exit,
    run_borg_job_process,
)
from app.services.borg_job_record import JobWrites
from app.services.operations.job_facade import (
    claim_running,
    refresh_job,
    resolve_maintenance_job,
)
from app.utils.borg_arguments import validate_operand
from app.utils.db_retries import commit_with_retry
from app.utils.borg_env import build_repository_borg_env, cleanup_temp_key_file

logger = structlog.get_logger()

# How often a running delete or compact reads its status to hear of a cancel
# request.
CANCELLATION_HEARTBEAT_INTERVAL = 3.0


class DeleteArchiveV2Service:
    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runs = BorgJobRuns()
        self.running_processes = self.runs.running_processes

    async def cancel_delete(self, job_id: int) -> bool:
        """Cancel a running borg2 delete by terminating its tracked process.

        Whichever of the two steps is in flight - the delete itself or the
        compact that follows it - is the one tracked. False while there is
        none: the run ends Borg once it has started it."""
        return await self.runs.cancel(job_id, "borg2 delete_archive")

    async def execute_delete(
        self, job_id: int, repository_id: int, archive_name: str, _db=None
    ):
        """Delete a Borg 2 archive and compact the repository to free space."""
        db = SessionLocal()
        job = None
        temp_key_file = None
        writes = JobWrites(
            db, action="borg2_delete", job_id=job_id, repository_id=repository_id
        )
        self.runs.begin(job_id)
        try:
            job = resolve_maintenance_job(db, job_id, "delete_archive")
            if not job:
                logger.error("Borg2 delete job not found", job_id=job_id)
                return

            repo = db.query(Repository).filter(Repository.id == repository_id).first()
            if not repo:
                await writes.write_missing_repository(job, datetime.now(timezone.utc))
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

            await writes.write(
                "progress", job, progress=10, progress_message="Deleting archive..."
            )

            # It reads the setting in a session of its own: before this one
            # holds a connection again, so it never waits for a second one.
            borg_cmd = await run_off_loop(_get_borg2_binary)
            await check_out_off_loop(db)
            env, temp_key_file = build_repository_borg_env(repo, db, keepalive=True)
            validate_operand(archive_name, "archive selector")
            repository_path = repo.path
            ensure_borg2_repository_url(repository_path)
            # the remote Borg command is in env (BORG_REMOTE_PATH)
            delete_cmd = [borg_cmd, "-r", repository_path, "delete", "--", archive_name]
            compact_cmd = [borg_cmd, "-r", repository_path, "compact"]

            cancel_read = False

            def read_status_turn():
                nonlocal cancel_read
                refresh_job(db, job)
                cancel_read = job.status == "cancelled"
                return job.status

            async def run_borg(cmd, label):
                """Run one of the two Borg commands; its exit code and the
                lines it printed on stderr."""
                logger.info(
                    "Starting Borg",
                    job_id=job_id,
                    kind=label,
                    repository=repository_path,
                    command=" ".join(cmd),
                )
                # While Borg runs, the session and the job's rows are used in
                # threads only, one turn at a time. The session's read ends
                # here, and with it its hold on a pooled connection; before
                # Borg is started, so that a rollback that fails leaves no
                # Borg behind.
                turns = JobSessionTurns(db, job_id=job_id, job_type="delete_archive")
                db.rollback()
                stderr_lines: list[str] = []

                def on_line(stream, line):
                    if stream == "stderr":
                        stderr_lines.append(line)

                returncode = await run_borg_job_process(
                    cmd,
                    env=env,
                    job_id=job_id,
                    label=label,
                    runs=self.runs,
                    turns=turns,
                    read_status=read_status_turn,
                    heartbeat_interval=CANCELLATION_HEARTBEAT_INTERVAL,
                    on_line=on_line,
                )
                # No turn runs any more: the rows are the loop's again, with a
                # connection checked out in a thread, where a full pool waits.
                await check_out_off_loop(db)
                return returncode, stderr_lines

            delete_code, delete_stderr = await run_borg(delete_cmd, "borg2 delete")
            # Borg's warning exit codes (legacy 1, modern 100-127): the delete
            # ran to completion, so the compact follows as after a clean one.
            status = classify_exit(delete_code, cancelled=cancel_read)

            if status == "failed":
                job.status = "failed"
                if delete_stderr:
                    job.error_message = "\n".join(delete_stderr)
                elif delete_code is None:
                    job.error_message = "Archive deletion failed: Borg did not exit"
                elif delete_code < 0:
                    job.error_message = f"Archive deletion failed: Borg was ended by signal {-delete_code}"
                else:
                    job.error_message = (
                        f"Archive deletion failed with exit code {delete_code}"
                    )
                job.completed_at = datetime.now(timezone.utc)
                await writes.write_end(job)
                logger.error(
                    "Borg2 delete archive failed",
                    job_id=job_id,
                    exit_code=delete_code,
                )
                return

            compacted = False
            if status != "cancelled":
                await writes.write(
                    "compact_transition",
                    job,
                    progress=60,
                    progress_message="Compacting repository to free space...",
                )
            if job_id in self.runs.cancel_requested:
                # A cancel that reached the delete once Borg had done its
                # work, or came after it: nobody would stop a compact started
                # now.
                logger.info(
                    "Borg2 delete cancelled, compact not started", job_id=job_id
                )
            elif status != "cancelled":
                try:
                    compact_code, compact_stderr = await run_borg(
                        compact_cmd, "borg2 compact"
                    )
                except OSError as exc:
                    # A compact that could not be started or read failed as
                    # any other: the archive was deleted.
                    compact_code, compact_stderr = None, [f"{exc}"]
                    await check_out_off_loop(db)
                compacted = classify_exit(compact_code) != "failed"
                if compact_code != 0:
                    # Not fatal: the archive was deleted.
                    logger.warning(
                        "Borg2 post-delete compact failed",
                        job_id=job_id,
                        exit_code=compact_code,
                        stderr="\n".join(compact_stderr),
                    )
                if cancel_read:
                    status = "cancelled"

            job.status = status
            if status == "cancelled":
                job.progress_message = "Archive deletion cancelled"
                logger.info("Borg2 delete job cancelled", job_id=job_id)
            elif status == "completed_with_warnings":
                job.progress = 100
                job.progress_message = (
                    f"Archive deleted with warnings (exit code {delete_code})"
                )
                job.error_message = (
                    f"Archive deletion completed with warnings "
                    f"(exit code {delete_code})"
                )
                if delete_stderr:
                    job.error_message += "\n\n" + "\n".join(delete_stderr[-50:])
                logger.warning(
                    "Borg2 archive deleted with warnings",
                    job_id=job_id,
                    archive=archive_name,
                    exit_code=delete_code,
                )
            else:
                job.progress = 100
                if compacted:
                    job.progress_message = "Archive deleted and repository compacted"
                else:
                    job.progress_message = (
                        "Archive deleted; the repository was not compacted, "
                        "its space is not freed"
                    )
                logger.info(
                    "Borg2 archive deleted successfully",
                    job_id=job_id,
                    archive=archive_name,
                )
            job.completed_at = datetime.now(timezone.utc)
            await writes.write_end(job, ["progress", "progress_message"])

        except Exception as e:
            logger.error(
                "Borg2 delete archive service error", job_id=job_id, error=str(e)
            )
            if job is None:
                # it failed before it had read its job
                with suppress(Exception):
                    job = resolve_maintenance_job(db, job_id, "delete_archive")
            await writes.write_failure(job, e, datetime.now(timezone.utc))
        finally:
            self.runs.end(job_id)
            cleanup_temp_key_file(temp_key_file)
            db.close()


delete_archive_v2_service = DeleteArchiveV2Service()
