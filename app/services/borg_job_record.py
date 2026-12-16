"""What a job that runs Borg records of itself.

The services keep the verdict, the messages and the order of the steps, and
share how a step is stored.
"""

import structlog

from app.utils.db_retries import commit_with_retry

logger = structlog.get_logger()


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
