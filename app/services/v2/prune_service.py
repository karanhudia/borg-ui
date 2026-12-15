"""Borg 2 prune service for shared scheduled/manual maintenance flows."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import structlog

from app.config import settings
from app.core.borg2 import _get_borg2_binary, borg2, ensure_borg2_repository_url
from app.core.borg_errors import is_borg_warning_exit_code
from app.database.database import (
    JobSessionTurns,
    SessionLocal,
    check_out_off_loop,
    run_off_loop,
)
from app.database.models import Repository
from app.services.operations.job_facade import (
    claim_running,
    refresh_job,
    resolve_maintenance_job,
)
from app.services.process_cancel import (
    heartbeats_while_running,
    terminate_process,
    terminate_tracked_process,
)
from app.utils.db_retries import commit_with_retry
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
)

logger = structlog.get_logger()

# How often a running prune reads its status to hear of a cancel request.
CANCELLATION_HEARTBEAT_INTERVAL = 1.0


class PruneV2Service:
    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.running_processes: dict = {}

    async def cancel_prune(self, job_id: int) -> bool:
        """Cancel a running borg2 prune job by terminating its tracked process."""
        return await terminate_tracked_process(
            self.running_processes, job_id, "borg2 prune"
        )

    async def run_prune(
        self,
        repo: Repository,
        keep_hourly: int,
        keep_daily: int,
        keep_weekly: int,
        keep_monthly: int,
        keep_quarterly: int,
        keep_yearly: int,
        dry_run: bool = False,
        keep_within: str | None = None,
    ) -> dict:
        """Execute a Borg 2 prune command and return the raw result."""
        return await borg2.prune_archives(
            repository=repo.path,
            keep_hourly=keep_hourly,
            keep_daily=keep_daily,
            keep_weekly=keep_weekly,
            keep_monthly=keep_monthly,
            keep_quarterly=keep_quarterly,
            keep_yearly=keep_yearly,
            dry_run=dry_run,
            keep_within=keep_within,
            passphrase=repo.passphrase,
            remote_path=effective_repository_remote_path(repo),
        )

    async def execute_prune(
        self,
        job_id: int,
        repository_id: int,
        keep_hourly: int,
        keep_daily: int,
        keep_weekly: int,
        keep_monthly: int,
        keep_quarterly: int,
        keep_yearly: int,
        dry_run: bool = False,
        _db=None,
        keep_within: str | None = None,
        match_archives: str | None = None,
    ):
        """Execute borg2 prune and persist results to the prune operation."""
        db = SessionLocal()
        temp_key_file = None
        try:
            # The session's reads before Borg and after it run on the loop:
            # after each commit their connection is checked out in a thread,
            # where a full pool waits.
            await check_out_off_loop(db)
            job = resolve_maintenance_job(db, job_id, "prune")
            if not job:
                logger.error("Borg2 prune job not found", job_id=job_id)
                return

            repo = db.query(Repository).filter(Repository.id == repository_id).first()
            if not repo:
                completed_at = datetime.now(timezone.utc)

                def persist_missing_repo_state():
                    job.status = "failed"
                    job.error_message = f"Repository not found (ID: {repository_id})"
                    job.completed_at = completed_at

                await commit_with_retry(
                    db,
                    prepare=persist_missing_repo_state,
                    logger=logger,
                    action="borg2_prune_missing_repo",
                    job_id=job_id,
                    repository_id=repository_id,
                )
                return

            started_at = datetime.now(timezone.utc)
            claimed = 0

            def persist_start_state():
                nonlocal claimed
                claimed = claim_running(db, job_id, "prune", started_at)

            await commit_with_retry(
                db,
                prepare=persist_start_state,
                logger=logger,
                action="borg2_prune_start",
                job_id=job_id,
                repository_id=repository_id,
            )
            if not claimed:
                logger.warning(
                    "Prune job reached a terminal state before start, skipping",
                    job_id=job_id,
                )
                return
            await check_out_off_loop(db)
            refresh_job(db, job)

            def persist_progress_state():
                job.progress = 10
                job.progress_message = "Pruning archives"

            await commit_with_retry(
                db,
                prepare=persist_progress_state,
                logger=logger,
                action="borg2_prune_progress",
                job_id=job_id,
                repository_id=repository_id,
            )

            # It reads the setting in a session of its own: before this one
            # holds a connection again, so it never waits for a second one.
            borg_cmd = await run_off_loop(_get_borg2_binary)
            await check_out_off_loop(db)
            env, temp_key_file = build_repository_borg_env(repo, db, keepalive=True)
            ensure_borg2_repository_url(repo.path)
            # the remote Borg command is in env (BORG_REMOTE_PATH)
            cmd = [borg_cmd, "-r", repo.path, "prune", "--list"]
            if keep_hourly > 0:
                cmd.extend(["--keep-hourly", str(keep_hourly)])
            if keep_daily > 0:
                cmd.extend(["--keep-daily", str(keep_daily)])
            if keep_weekly > 0:
                cmd.extend(["--keep-weekly", str(keep_weekly)])
            if keep_monthly > 0:
                cmd.extend(["--keep-monthly", str(keep_monthly)])
            if keep_quarterly > 0:
                cmd.extend(["--keep-3monthly", str(keep_quarterly)])
            if keep_yearly > 0:
                cmd.extend(["--keep-yearly", str(keep_yearly)])
            if keep_within and keep_within.strip():
                # Borg 2 has no --keep-within (nor --keep-last): --keep takes
                # either form, a count or an interval.
                cmd.extend(["--keep", keep_within.strip()])
            if dry_run:
                cmd.append("--dry-run")
            if match_archives:
                cmd.extend(["-a", match_archives])

            logger.info(
                "Starting borg2 prune",
                job_id=job_id,
                repository=repo.path,
                command=" ".join(cmd),
            )

            # While Borg runs, the session and the job's rows are used in
            # threads only, one turn at a time. The session's read ends here,
            # and with it its hold on a pooled connection; before Borg is
            # started, so that a rollback that fails leaves no Borg behind.
            turns = JobSessionTurns(db, job_id=job_id, job_type="prune")
            db.rollback()

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            self.running_processes[job_id] = process

            def read_status_turn():
                refresh_job(db, job)
                return job.status

            async def check_cancellation():
                async for _ in heartbeats_while_running(
                    process, CANCELLATION_HEARTBEAT_INTERVAL
                ):
                    if await turns.heartbeat(read_status_turn) == "cancelled":
                        logger.info("Borg2 prune cancelled, terminating", job_id=job_id)
                        await terminate_process(process, job_id, "borg2 prune")
                        break

            check_task = asyncio.create_task(check_cancellation())
            try:
                stdout_bytes, stderr_bytes = await process.communicate()
            finally:
                # A heartbeat in its turn is waited for, also by a task that
                # is cancelled meanwhile: its thread uses the session. That
                # cancellation is raised when the heartbeat has ended.
                check_task.cancel()
                cancelled = None
                while not check_task.done():
                    try:
                        await asyncio.wait({check_task})
                    except asyncio.CancelledError as exc:
                        cancelled = exc
                if cancelled is not None:
                    check_task.cancelled() or check_task.exception()
                    raise cancelled
                if not check_task.cancelled():
                    check_task.result()

            stdout = stdout_bytes.decode() if stdout_bytes else ""
            stderr = stderr_bytes.decode() if stderr_bytes else ""
            combined_output = "\n".join(
                part for part in [stdout, stderr] if part
            ).strip()
            log_file = self.log_dir / f"prune_job_{job_id}.log"
            if combined_output:
                # kept also when the wait for a connection below fails
                log_file.write_text(combined_output)

            await check_out_off_loop(db)
            if combined_output:
                job.log_file_path = str(log_file)
                job.has_logs = True

            if job.status == "cancelled":
                job.progress_message = "Prune cancelled"
            elif process.returncode == 0:
                job.status = "completed"
                job.progress = 100
                job.progress_message = "Prune completed successfully"
            elif is_borg_warning_exit_code(process.returncode):
                # the prune ran to completion (legacy exit 1, modern 100-127)
                job.status = "completed_with_warnings"
                job.progress = 100
                job.progress_message = (
                    f"Prune completed with warnings (exit code {process.returncode})"
                )
                job.error_message = job.progress_message
                logger.warning(
                    "Borg2 prune warnings", job_id=job_id, exit_code=process.returncode
                )
            else:
                job.status = "failed"
                job.progress_message = "Prune failed"
                job.error_message = stderr or stdout or "Prune failed"

            completed_at = datetime.now(timezone.utc)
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
                action="borg2_prune_finalize",
                job_id=job_id,
                repository_id=repository_id,
            )
        except Exception as e:
            logger.error("Borg2 prune service error", job_id=job_id, error=str(e))
            try:
                job = resolve_maintenance_job(db, job_id, "prune")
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
                        action="borg2_prune_fail",
                        job_id=job_id,
                        repository_id=repository_id,
                    )
            except Exception:
                pass
        finally:
            self.running_processes.pop(job_id, None)
            cleanup_temp_key_file(temp_key_file)
            db.close()


prune_v2_service = PruneV2Service()
