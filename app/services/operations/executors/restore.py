"""The restore executor (spec 6.3, section 13 phase 7).

A thin shell in the shape phase 5's maintenance executors established: the
work stays in `restore_service.execute_restore`, which drives the row through
`RestoreJobFacade` down whichever of its three paths applies (local
destination, SSH destination over SSHFS, managed agent); the shell loads the
repository, hands the service the inputs the details row and `params` carry,
watches the runner's cancel flag, and turns the row's final status into an
`Outcome`.

Restore is not exclusive (spec 6.3, Appendix B) and the legacy service took no
repository lock, so neither does this shell.

The repository's restore hooks (#1518) run here, around every restore however
it was started: a failed pre-restore hook cancels the restore unless the
repository continues on hook failure, and the post-restore hooks run on every
way out, so a service a pre-restore hook stopped is started again.

A restore whose extract runs on a managed agent goes on through a server
restart: the run taken up again (`ctx.resumed`) waits on the agent job that
is there, then runs the post-restore hooks as the first run would have.
"""

import asyncio
from datetime import datetime, timezone

import structlog

from app.database.models import Operation, Repository
from app.services.operations import executors
from app.services.operations.executors.maintenance import (
    agent_job_holds_the_verdict,
    cancel_watcher,
    kept_agent_job,
)
from app.services.operations.restore_facade import (
    CANCEL_MESSAGES,
    CANCELLED_BY_USER,
    RestoreJobFacade,
)
from app.services.operations.runner import Outcome
from app.services.restore_hooks import RestoreHookResult, run_restore_hooks
from app.utils.restore_layout import RESTORE_LAYOUT_PRESERVE_PATH

logger = structlog.get_logger()

_TERMINAL = ("completed", "completed_with_warnings", "failed", "cancelled")


async def run_restore(ctx) -> Outcome:
    repository = (
        ctx.db.get(Repository, ctx.repository_id)
        if ctx.repository_id is not None
        else None
    )
    if repository is None:
        return Outcome(status="skipped", skip_reason="repository_missing")

    job = RestoreJobFacade(ctx.db, ctx.db.get(Operation, ctx.operation_id))
    params = ctx.params
    hook_context = dict(
        operation_id=ctx.operation_id, archive=job.archive, destination=job.destination
    )
    if ctx.resumed:
        # The agent kept the extract running through a restart: the
        # pre-restore hooks ran before it (their output went with that
        # process), and nothing is queued a second time
        # (`OperationRunner.attach_recovered`).
        pre = RestoreHookResult()
        await _wait_on_kept_agent_restore(ctx, repository)
    else:
        pre = await run_restore_hooks(
            ctx.db,
            repository,
            "pre-restore",
            is_cancelled=ctx.cancelled,
            **hook_context,
        )
        # a cancel that arrived while the pre-restore hooks ran stops the
        # restore before it writes anything; the post-restore hooks still run
        # below
        if (
            pre.success or repository.continue_on_restore_hook_failure
        ) and not ctx.cancelled():
            await _execute_restore(ctx, repository, job, params)

    # The service ran in its own session and committed there. Expire this one
    # so the verdict it wrote is read back rather than assumed.
    ctx.db.expire_all()
    operation = ctx.db.get(Operation, ctx.operation_id)
    job = RestoreJobFacade(ctx.db, operation)
    hooks_failed = False
    if not (pre.success or repository.continue_on_restore_hook_failure):
        hooks_failed = True
        operation.status = "failed"
        operation.error_message = pre.error("preRestoreHooksFailed")
        operation.completed_at = datetime.now(timezone.utc)
        # kept even if a post-restore hook raises and rolls the session back
        ctx.db.commit()

    status = "cancelled" if ctx.cancelled() else operation.status
    post = await run_restore_hooks(
        ctx.db,
        repository,
        "post-restore",
        restore_result={
            "completed": "success",
            "completed_with_warnings": "warning",
        }.get(status, "failure"),
        **hook_context,
    )
    if not post.success and status != "cancelled":
        if status in ("completed", "completed_with_warnings"):
            hooks_failed = True
            operation.status = "failed"
            operation.error_message = post.error("postRestoreHooksFailed")
        else:
            operation.error_message = (
                (operation.error_message or "")
                + "\n"
                + post.error("postRestoreHooksAlsoFailed")
            )
    if pre.logs or post.logs:
        job.logs = "\n".join([*pre.logs, job.logs, *post.logs])
    ctx.db.commit()
    if hooks_failed:
        # the service notified its own verdict, if it ran; the hooks changed it
        await _notify_hook_failure(ctx.db, job)

    if ctx.cancelled():
        # The cancel route killed the process and wrote `cancelled`; the
        # service's read loop may have written `failed` for the killed process
        # after that. The flag is the truth (spec 7.7): restore the verdict
        # and the message the route chose, and let the runner keep it.
        operation.status = "cancelled"
        if operation.error_message not in CANCEL_MESSAGES:
            operation.error_message = CANCELLED_BY_USER
        ctx.db.commit()
        return Outcome(status="failed", error_message=operation.error_message)

    status = operation.status
    if status not in _TERMINAL:
        # Still running means the service returned without recording a
        # verdict, which is a bug in the service, not a success.
        return Outcome(
            status="failed",
            error_message=job.error_message or "restore returned no result",
        )
    if status in ("completed", "completed_with_warnings"):
        return Outcome(
            status=status,
            result={"nfiles": job.nfiles or 0, "restored_size": job.restored_size or 0},
        )
    # `Outcome` has no cancelled status (spec 6.3 gives that to the row, not to
    # the executor's verdict); a row the service itself marked cancelled (an
    # agent that reported `canceled`) reaches the runner as a failure shape
    # with the row already saying cancelled, and the runner keeps the row.
    return Outcome(status="failed", error_message=job.error_message)


async def _execute_restore(ctx, repository, job, params) -> None:
    from app.services.restore_service import restore_service

    watcher = asyncio.create_task(cancel_watcher(ctx, restore_service.cancel_restore))
    try:
        await restore_service.execute_restore(
            ctx.operation_id,
            repository.path,
            job.archive,
            job.destination,
            list(params.get("paths") or []),
            repository_type=job.repository_type or repository.repository_type,
            destination_type=job.destination_type or "local",
            destination_connection_id=job.destination_connection_id,
            ssh_connection_id=(
                repository.connection_id
                if repository.repository_type == "ssh"
                else None
            ),
            restore_layout=params.get("restore_layout") or RESTORE_LAYOUT_PRESERVE_PATH,
            path_metadata=list(params.get("path_metadata") or []),
            existing_files=params.get("existing_files") or "refuse",
        )
    finally:
        watcher.cancel()


async def _wait_on_kept_agent_restore(ctx, repository) -> None:
    from app.services.restore_service import restore_service

    agent_job = kept_agent_job(
        ctx.db, repository, ctx.db.get(Operation, ctx.operation_id)
    )
    watcher = asyncio.create_task(cancel_watcher(ctx, restore_service.cancel_restore))
    try:
        await restore_service.resume_agent_restore(
            ctx.operation_id, agent_job.id if agent_job is not None else None
        )
    finally:
        watcher.cancel()


async def _notify_hook_failure(db, job) -> None:
    from app.services.notification_service import notification_service

    try:
        await notification_service.send_restore_failure(
            db, job.repository, job.archive, job.error_message, None
        )
    except Exception as exc:
        logger.warning(
            "Failed to send restore hook failure notification",
            job_id=job.id,
            error=str(exc),
        )


executors.register("restore", run_restore, agent_work=agent_job_holds_the_verdict)
