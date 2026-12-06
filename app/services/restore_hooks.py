"""A repository's pre-restore and post-restore hooks (#1518).

The same mechanism as the backup hooks: library scripts assigned with hook
type `pre-restore` / `post-restore`, else the repository's inline restore
script; for an agent repository, the agent scripts assigned to those hook
types, run on the agent. Besides the usual `BORG_UI_*` variables a hook gets
BORG_UI_ARCHIVE_NAME and BORG_UI_RESTORE_DESTINATION, and a post-restore hook
BORG_UI_RESTORE_STATUS (`success`, `warning` or `failure`).

A server-side restore a restart interrupted after its pre-restore hooks ran
gets its post-restore hooks after the restart (#1646), by the rules a backup
has (#1429): `recover_post_hooks_after_restart`.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Callable, Optional

import structlog
from sqlalchemy.orm import Session

from app.database.models import Operation, Repository, RepositoryScript
from app.services.agent_repository_hooks import (
    HookResume,
    outcomes_no_longer_assigned,
    run_agent_repository_hooks,
)
from app.services.repository_executor import is_agent_executor

logger = structlog.get_logger()

# The tasks running the post-restore hooks a restart left unrun, by restore,
# each with its repository.
post_hooks_after_restart: dict[int, tuple[Optional[int], asyncio.Task]] = {}


@dataclass
class RestoreHookResult:
    executed: int = 0
    failed: int = 0
    logs: list[str] = field(default_factory=list)
    # an error stopped the hooks before each of them had its turn
    aborted: bool = False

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
    resume: Optional[HookResume] = None,
) -> RestoreHookResult:
    """Run the repository's `hook_type` hooks. An exception is logged and
    counted as a failed hook, never raised in place of the restore's own
    outcome. `resume` finishes the agent hooks a server restart interrupted
    (`run_agent_repository_hooks`).

    Pre-restore hooks first wait for post-restore hooks a restart left to run
    for the repository (#1646): those undo what an earlier restore's
    pre-restore hooks did, not what these do."""
    if hook_type == "pre-restore":
        await wait_for_post_hooks_after_restart(repository.id)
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
                resume=resume,
            )
            executed, failed = agent.executed, agent.failed
            logs = agent.warnings + agent.failures
            if resume is not None:
                gone = outcomes_no_longer_assigned(
                    db,
                    repository,
                    operation_id=operation_id,
                    hook_type=hook_type,
                    backup_result=restore_result,
                    resume=resume,
                )
                executed += gone.executed
                failed += gone.failed
                logs += gone.warnings + gone.failures
            return RestoreHookResult(executed, failed, logs)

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
        return RestoreHookResult(
            1, 1, [f"{hook_type} hooks failed: {exc}"], aborted=True
        )


def recover_post_hooks_after_restart(
    restores: list[tuple[int, Optional[int], str]],
) -> None:
    """Settle the post-restore hooks of the restores a restart left them
    unrun on (`restore_post_hooks_after_restart`), each in a task of its own.
    The pre-restore hooks of a later restore of the same repository wait for
    them."""
    for operation_id, repository_id, state in restores:
        task = asyncio.create_task(_post_hooks_after_restart(operation_id, state))
        post_hooks_after_restart[operation_id] = (repository_id, task)
        task.add_done_callback(
            lambda _task, key=operation_id: post_hooks_after_restart.pop(key, None)
        )


async def wait_for_post_hooks_after_restart(repository_id: int) -> None:
    """Until the post-restore hooks a restart left to run for any restore of
    the repository ended."""
    tasks = [
        task
        for repo_id, task in list(post_hooks_after_restart.values())
        if repo_id == repository_id
    ]
    if tasks:
        await asyncio.wait(tasks)


def _post_hooks_leave_records(db: Session, repository: Repository) -> bool:
    """Whether the repository's post-restore hooks are library scripts, which
    record each run; an inline script records none, so whether it already ran
    cannot be told."""
    from app.services.script_library_executor import inline_hook_script

    return db.query(RepositoryScript.id).filter(
        RepositoryScript.repository_id == repository.id,
        RepositoryScript.hook_type == "post-restore",
        RepositoryScript.enabled == True,  # noqa: E712
    ).first() is not None or not inline_hook_script(repository, "post-restore")


async def _post_hooks_after_restart(operation_id: int, state: str) -> None:
    """The post-restore hooks of a server-side restore a restart caught after
    its pre-restore hooks ran, once the runner's recovery ended the restore,
    with the result its status gives (an interrupted one is a failure). The
    startup sweep left a line on the restore saying that they have not run;
    it goes when they ran without a failure and stays, with a notification,
    when not. Hooks whose start is unknown do not run twice: ones a restart
    interrupted ("interrupted"), and an inline post-restore script, which
    leaves no record."""
    from app.database.database import SessionLocal
    from app.services.notification_service import notification_service
    from app.services.operations.backup_facade import wait_out_backup_operation
    from app.services.operations.restore_facade import RestoreJobFacade
    from app.utils.process_utils import (
        RESTORE_POST_HOOKS_AFTER_RESTART,
        RESTORE_POST_HOOKS_REPORTED,
        _backup_post_hooks_state,
        backup_hook_result,
        backup_post_hooks_settled,
        restore_result_summary,
    )

    try:
        await wait_out_backup_operation(operation_id)
    except Exception as exc:
        logger.error(
            "Waiting for the interrupted restore failed",
            operation_id=operation_id,
            error=str(exc),
        )
        return
    db = SessionLocal()
    try:
        operation = db.get(Operation, operation_id)
        if operation is None:
            return
        job = RestoreJobFacade(db, operation)
        repository = (
            db.get(Repository, operation.repository_id)
            if operation.repository_id is not None
            else None
        )
        completed = operation.status in ("completed", "completed_with_warnings")
        post = RestoreHookResult()
        ran = False
        failure = ""
        # why the notification goes, in words: the row's lines are keys
        reason = "they had started before the restart and are not run again"
        # Read again after the wait: hooks a process still running its
        # restore ran meanwhile are not run a second time.
        if (
            _backup_post_hooks_state(db, operation_id, "pre-restore", "post-restore")
            == "interrupted"
        ):
            state = "interrupted"
        if state == "interrupted" and backup_post_hooks_settled(
            db, operation, "post-restore"
        ):
            ran = True  # they all ran to a success
        elif repository is None:
            failure = "Repository no longer exists"
            reason = "the repository no longer exists"
        elif is_agent_executor(repository):
            # the hooks on record ran on the server; the repository's hooks
            # now run on its agent, which is another place
            reason = (
                "the repository was given to a managed agent since, and its "
                "hooks now run there"
            )
        elif state == "pending" and not _post_hooks_leave_records(db, repository):
            reason = (
                "an inline post-restore script leaves no record, so it is not run again"
            )
        elif state == "pending":
            logger.info(
                "Running post-restore hooks after the restart",
                operation_id=operation_id,
                repository_id=repository.id,
            )
            ran = True
            post = await run_restore_hooks(
                db,
                repository,
                "post-restore",
                operation_id=operation_id,
                archive=job.archive,
                destination=job.destination,
                restore_result=backup_hook_result(operation.status),
            )
            if not post.success:
                # as the restore's own run words it
                failure = post.error(
                    "postRestoreHooksFailed"
                    if completed
                    else "postRestoreHooksAlsoFailed"
                )
                reason = f"{post.failed}/{post.executed} post-restore scripts failed"

        settled = ran and not failure
        lines = [
            line
            for line in (operation.error_message or "").split("\n")
            if line and line != RESTORE_POST_HOOKS_AFTER_RESTART
        ]
        if not settled:
            lines += [RESTORE_POST_HOOKS_AFTER_RESTART, *filter(None, [failure])]
            if completed:
                # as when its post-restore hooks fail in its own run: the
                # line is shown on a failed restore only
                operation.status = "failed"
            # reported once: a later start leaves the line as it is
            operation.params = {
                **(operation.params or {}),
                RESTORE_POST_HOOKS_REPORTED: True,
            }
        operation.error_message = "\n".join(lines) or None
        if post.logs:
            job.logs = "\n".join([job.logs, *post.logs] if job.logs else post.logs)
        if operation.status in (
            "completed",
            "completed_with_warnings",
        ) and "nfiles" not in (operation.result or {}):
            # what the runner writes once the restore ended: a later restart
            # does not take it for one interrupted again
            operation.result = restore_result_summary(db, operation)
        db.commit()
        if not settled:
            try:
                await notification_service.send_restore_failure(
                    db,
                    job.repository,
                    job.archive,
                    "Post-restore hooks after the restart did not run cleanly: "
                    f"{reason}. Check what the pre-restore hooks stopped.",
                    None,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to send restore failure notification", error=str(exc)
                )
    except Exception as exc:
        db.rollback()
        logger.error(
            "Post-restore hooks after the restart failed",
            operation_id=operation_id,
            error=str(exc),
        )
    finally:
        db.close()
