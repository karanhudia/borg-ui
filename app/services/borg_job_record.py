"""What a job that runs Borg records of itself.

The services keep the verdict, the messages and the order of the steps, and
share how a step is stored.
"""

from datetime import datetime
from pathlib import Path
from typing import Optional

import structlog

from app.services.borg_job_process import LogWindow
from app.utils.db_retries import commit_with_retry

logger = structlog.get_logger()

# What every service sets on its job at the end.
END_FIELDS = (
    "status",
    "completed_at",
    "error_message",
    "log_file_path",
    "has_logs",
)


class JobWrites:
    """The writes of one job to its rows, each a transaction of its own.

    A locked SQLite database rolls a write back, and with it every value that
    was set and not stored yet: the values are set again for each attempt.
    `action` names the job in the log, with the step behind it."""

    def __init__(self, db, *, action: str, job_id: int, repository_id: int) -> None:
        self._db = db
        self._action = action
        self._context = {"job_id": job_id, "repository_id": repository_id}

    async def write(self, step: str, job, /, **values) -> None:
        """Set `values` on the job and commit."""
        await self._commit(step, [(job, values)])

    async def write_end(
        self, job, fields=(), repository=None, repository_fields=()
    ) -> None:
        """Commit the end of the job as it is set on the rows: `END_FIELDS`,
        and what `fields` and `repository_fields` name besides."""
        rows = [(job, (*END_FIELDS, *fields)), (repository, repository_fields)]
        await self._commit(
            "finalize",
            [
                (row, {name: getattr(row, name) for name in names})
                for row, names in rows
            ],
        )

    async def write_missing_repository(self, job, completed_at) -> None:
        repository_id = self._context["repository_id"]
        await self.write(
            "missing_repo",
            job,
            status="failed",
            error_message=f"Repository not found (ID: {repository_id})",
            completed_at=completed_at,
        )

    async def write_failure(self, job, error: Exception, completed_at) -> bool:
        """Record that the run broke off with `error`, and whether that
        worked. It does not where the job was deleted meanwhile, nor for a run
        that had not read its job yet (None)."""
        if job is None:
            return False
        try:
            await self.write(
                "fail",
                job,
                status="failed",
                error_message=str(error),
                completed_at=completed_at,
            )
        except Exception as exc:
            logger.warning(
                "Could not update job status (job may have been deleted during execution)",
                error=str(exc),
                **self._context,
            )
            self._db.rollback()
            return False
        return True

    async def _commit(self, step: str, rows: list) -> None:
        def set_values() -> None:
            for row, values in rows:
                for name, value in values.items():
                    setattr(row, name, value)

        await commit_with_retry(
            self._db,
            prepare=set_values,
            logger=logger,
            action=f"{self._action}_{step}",
            **self._context,
        )


def write_log(log_file: Path, text: str, *, job_id: int) -> Optional[Exception]:
    """Write a job's log file. An error is logged and returned, not raised:
    without its log the job keeps Borg's verdict."""
    try:
        log_file.write_text(text)
    except Exception as exc:
        logger.error(
            "Failed to save the job's log",
            job_id=job_id,
            log_file=str(log_file),
            error=str(exc),
        )
        return exc
    logger.info("Job's log saved", job_id=job_id, log_file=str(log_file))
    return None


def save_log(
    job, log_dir: Path, kind: str, log_window: LogWindow, *, job_id: int
) -> Optional[Exception]:
    """`write_log` to a file named after the job and the time, and what the
    job says of it."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = log_dir / f"{kind}_job_{job_id}_{stamp}.log"
    error = write_log(log_file, "\n".join(log_window.lines()), job_id=job_id)
    if error is None:
        job.log_file_path = str(log_file)
        job.has_logs = True
        job.logs = f"Logs saved to: {log_file.name}"
    else:
        job.has_logs = False
        job.logs = f"Failed to save logs: {error}"
    return error
