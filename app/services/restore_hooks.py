"""A repository's pre-restore and post-restore hooks (#1518).

The same mechanism as the backup hooks: library scripts assigned with hook
type `pre-restore` / `post-restore`, else the repository's inline restore
script; for an agent repository, the agent scripts assigned to those hook
types, run on the agent. Besides the usual `BORG_UI_*` variables a hook gets
BORG_UI_ARCHIVE_NAME and BORG_UI_RESTORE_DESTINATION, and a post-restore hook
BORG_UI_RESTORE_STATUS (`success`, `warning` or `failure`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, Optional

import structlog
from sqlalchemy.orm import Session

from app.database.models import Repository
from app.services.agent_repository_hooks import run_agent_repository_hooks
from app.services.repository_executor import is_agent_executor

logger = structlog.get_logger()


@dataclass
class RestoreHookResult:
    executed: int = 0
    failed: int = 0
    logs: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.failed == 0

    def error(self, key: str) -> str:
        return json.dumps(
            {
                "key": f"backend.errors.restore.{key}",
                "params": {"failed": self.failed, "total": self.executed},
            }
        )


async def run_restore_hooks(
    db: Session,
    repository: Repository,
    hook_type: str,
    *,
    operation_id: int,
    archive: Optional[str],
    destination: Optional[str],
    restore_result: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> RestoreHookResult:
    """Run the repository's `hook_type` hooks. An exception is logged and
    counted as a failed hook, never raised in place of the restore's own
    outcome."""
    extra_env = {
        "BORG_UI_ARCHIVE_NAME": archive or "",
        "BORG_UI_RESTORE_DESTINATION": destination or "",
    }
    try:
        if is_agent_executor(repository):
            agent = await run_agent_repository_hooks(
                db,
                repository,
                operation_id=operation_id,
                hook_type=hook_type,
                backup_result=restore_result,
                is_cancelled=is_cancelled,
                extra_env=extra_env,
            )
            return RestoreHookResult(
                agent.executed, agent.failed, agent.warnings + agent.failures
            )

        from app.services.backup_service import backup_service

        result = await backup_service._execute_hooks(
            db=db,
            repo_record=repository,
            hook_type=hook_type,
            backup_result=restore_result,
            job_id=operation_id,
            extra_env=extra_env,
        )
        return RestoreHookResult(
            result["scripts_executed"],
            result["scripts_failed"],
            list(result["execution_logs"]),
        )
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Restore hooks raised",
            operation_id=operation_id,
            repository_id=repository.id,
            hook_type=hook_type,
            error=str(exc),
        )
        return RestoreHookResult(1, 1, [f"{hook_type} hooks failed: {exc}"])
