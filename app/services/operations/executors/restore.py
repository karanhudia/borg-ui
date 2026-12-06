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

from app.database.models import (
    AgentJob,
    Operation,
    Repository,
    RepositoryScript,
    ScriptExecution,
)
from app.services.agent_repository_hooks import (
    HookResume,
    LegacyHookOwnerAmbiguous,
    _server_reaped_in_flight,
    agent_hooks,
    finish_recorded_agent_hook_jobs,
    hooks_left_to_finish,
    hooks_on_record,
    link_recorded_agent_hook_jobs,
    recorded_agent_hook_jobs_left,
    result_hooks_heard,
)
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
from app.services.repository_executor import TERMINAL_AGENT_STATUSES, is_agent_executor
from app.services.restore_hooks import (
    RestoreHookResult,
    post_hooks_after_restart,
    run_restore_hooks,
)
from app.services.script_library_executor import hook_timeout
from app.utils.datetime_utils import utc_now
from app.utils.restore_layout import RESTORE_LAYOUT_PRESERVE_PATH

logger = structlog.get_logger()

_TERMINAL = ("completed", "completed_with_warnings", "failed", "cancelled")
POST_HOOKS_CHOSEN = "postRestoreHooksChosen"
POST_HOOKS_ENDED = "postRestoreHooksEnded"
POST_HOOKS_PENDING = "postRestoreHooksPending"


def _hooks_chosen(operation: Operation) -> tuple[str | None, datetime | None]:
    chosen = (operation.params or {}).get(POST_HOOKS_CHOSEN)
    if not isinstance(chosen, dict):
        return None, None
    result = chosen.get("result")
    try:
        at = datetime.fromisoformat(chosen.get("at"))
    except (TypeError, ValueError):
        at = None
    return (result if isinstance(result, str) and result else None), at


def _chosen_selection(operation: Operation) -> list[dict] | None:
    chosen = (operation.params or {}).get(POST_HOOKS_CHOSEN)
    selected = chosen.get("hooks") if isinstance(chosen, dict) else None
    return selected if isinstance(selected, list) else None


def _select_post_hooks(
    db, repository: Repository, result: str, *, assigned_by: datetime
) -> list[dict]:
    cutoff = (
        assigned_by.astimezone(timezone.utc).replace(tzinfo=None)
        if assigned_by.tzinfo
        else assigned_by
    )
    return [
        {
            "id": rs.id,
            "name": rs.agent_script_name,
            "continue_on_error": rs.continue_on_error,
            "skip_on_failure": rs.skip_on_failure,
            "timeout": rs.custom_timeout or hook_timeout(repository, "post-restore"),
        }
        for rs in agent_hooks(db, repository, "post-restore", result)
        if rs.created_at is None or rs.created_at <= cutoff
    ]


def _hook_resume(db, repository: Repository, operation: Operation) -> HookResume:
    """Keep the selected hooks and their result stable across more restarts."""
    agent_job = kept_agent_job(db, repository, operation)
    since = agent_job.created_at if agent_job else operation.started_at
    chosen_at = _hooks_chosen(operation)[1]
    assigned_by = chosen_at or (
        (agent_job.updated_at if agent_job else None) or operation.completed_at
    )
    if chosen_at is None:
        first = hooks_on_record(db, operation.id, "post-restore", since)
        if first and first[0].started_at:
            assigned_by = (
                min(assigned_by, first[0].started_at)
                if assigned_by
                else first[0].started_at
            )
    return HookResume(
        since=since,
        assigned_by=assigned_by,
        ended=bool((operation.params or {}).get(POST_HOOKS_ENDED)),
        selected_hooks=_chosen_selection(operation),
    )


def _post_result(status: str) -> str:
    return {
        "completed": "success",
        "completed_with_warnings": "warning",
    }.get(status, "failure")


def _extract_was_reopened(job: AgentJob) -> bool:
    payload = job.payload if isinstance(job.payload, dict) else {}
    return payload.get("restore_extract_waiting_for_stop") is True


def _post_hooks_left(
    db,
    repository: Repository,
    operation: Operation,
    *,
    ambiguous_is_owed: bool = True,
) -> bool:
    resume = _hook_resume(db, repository, operation)
    if recorded_agent_hook_jobs_left(db, operation.id, "post-restore", resume.since):
        return True
    result = (
        result_hooks_heard(db, operation.id, "post-restore", resume.since)
        or _hooks_chosen(operation)[0]
        or _post_result(operation.status)
    )
    try:
        return bool(
            hooks_left_to_finish(
                db,
                repository,
                operation_id=operation.id,
                hook_type="post-restore",
                backup_result=result,
                resume=resume,
            )
        )
    except LegacyHookOwnerAmbiguous:
        return ambiguous_is_owed


def _agent_hooks_owed(db, repository: Repository, operation: Operation) -> bool:
    params = operation.params or {}
    if "legacy_id" in params:
        return False
    result_missing = operation.status in (
        "completed",
        "completed_with_warnings",
    ) and "nfiles" not in (operation.result or {})
    if result_missing:
        return True
    if recorded_agent_hook_jobs_left(
        db, operation.id, "pre-restore", operation.started_at
    ):
        return True
    if params.get(POST_HOOKS_ENDED):
        return recorded_agent_hook_jobs_left(
            db, operation.id, "post-restore", operation.started_at
        )
    if params.get(POST_HOOKS_PENDING):
        return True
    chosen = _hooks_chosen(operation)[0]
    if chosen:
        return True
    extract = kept_agent_job(db, repository, operation)
    if extract is not None and (
        _server_reaped_in_flight(extract) or _extract_was_reopened(extract)
    ):
        # A server reap cannot release cleanup. If the agent already
        # reported, its persisted marker still holds the operation verdict.
        return True
    recorded = (
        db.query(ScriptExecution.id)
        .filter(
            ScriptExecution.operation_id == operation.id,
            ScriptExecution.hook_type.in_(("pre-restore", "post-restore")),
            ScriptExecution.agent_script_name.isnot(None),
        )
        .first()
    )
    if not recorded:
        # Today's assignments alone cannot prove that cleanup of a
        # historical terminal restore was interrupted.
        return False
    if recorded_agent_hook_jobs_left(
        db, operation.id, "post-restore", operation.started_at
    ):
        return True
    # Without a selection marker, ambiguity alone is no evidence that a
    # historical terminal restore owes a hook. A definite missing hook still
    # needs recovery after an interrupted or cancelled restore.
    return _post_hooks_left(db, repository, operation, ambiguous_is_owed=False)


def _has_agent_restore_hook(db, repository: Repository) -> bool:
    return bool(
        db.query(RepositoryScript.id)
        .filter(
            RepositoryScript.repository_id == repository.id,
            RepositoryScript.hook_type.in_(("pre-restore", "post-restore")),
            RepositoryScript.enabled == True,  # noqa: E712
            RepositoryScript.agent_script_name.isnot(None),
        )
        .first()
    )


def unfinished_agent_restores(db) -> list[Operation]:
    """Terminal agent restores whose selected cleanup or verdict is owed."""
    unfinished = []
    for operation in db.query(Operation).filter(
        Operation.kind == "restore",
        Operation.status.in_(_TERMINAL),
    ):
        repository = db.get(Repository, operation.repository_id)
        if (
            repository is not None
            and is_agent_executor(repository)
            and _agent_hooks_owed(db, repository, operation)
        ):
            unfinished.append(operation)
    return unfinished


def _track_post_hooks_after_restart(operation_id: int, repository_id: int) -> None:
    """Let later pre-restore hooks wait for this resumed cleanup task."""
    task = asyncio.current_task()
    if task is None:
        return
    post_hooks_after_restart[operation_id] = (repository_id, task)

    def remove(done: asyncio.Task) -> None:
        current = post_hooks_after_restart.get(operation_id)
        if current is not None and current[1] is done:
            post_hooks_after_restart.pop(operation_id, None)

    task.add_done_callback(remove)


async def _apply_reopened_extract_verdict(ctx, agent_job_id: int) -> bool:
    """Commit the original worker's verdict before choosing post hooks."""
    from app.services.restore_service import restore_service

    while True:
        try:
            ctx.db.expire_all()
            agent_job = ctx.db.get(AgentJob, agent_job_id)
            if agent_job is None or agent_job.status not in TERMINAL_AGENT_STATUSES:
                return False
            operation = ctx.db.get(Operation, ctx.operation_id)
            if operation is None:
                return True
            if operation.status == "cancelled":
                # Cancellation is explicit and must not be overwritten by
                # the extract's later report. Clear the durable wait marker
                # so the next restart does not schedule this verdict again.
                if _extract_was_reopened(agent_job):
                    payload = dict(agent_job.payload)
                    payload.pop("restore_extract_waiting_for_stop", None)
                    agent_job.payload = payload
                    ctx.db.commit()
                return True
            job = RestoreJobFacade(ctx.db, operation)
            operation.error_message = None
            restore_service._apply_agent_restore_terminal(ctx.db, job, agent_job)
            payload = dict(agent_job.payload or {})
            payload.pop("restore_extract_waiting_for_stop", None)
            agent_job.payload = payload
            ctx.db.commit()
            break
        except Exception as exc:
            ctx.db.rollback()
            logger.warning(
                "Retrying recovered extract verdict write",
                operation_id=ctx.operation_id,
                agent_job_id=agent_job_id,
                error=str(exc),
            )
            await asyncio.sleep(0.5)
    try:
        await restore_service._notify_agent_restore(ctx.db, job)
    except Exception as exc:
        logger.warning(
            "Could not notify recovered extract verdict",
            operation_id=ctx.operation_id,
            error=str(exc),
        )
    return True


async def _wait_for_terminal_extract(
    ctx, repository: Repository, *, reaped_before_wait: bool = False
) -> None:
    """Keep cleanup behind an agent extract that still runs on a terminal row."""
    agent_job = kept_agent_job(
        ctx.db, repository, ctx.db.get(Operation, ctx.operation_id)
    )
    if agent_job is None:
        return
    reopened = reaped_before_wait or _extract_was_reopened(agent_job)
    while True:
        ctx.db.expire_all()
        current = ctx.db.get(AgentJob, agent_job.id)
        if current is not None and _server_reaped_in_flight(current):
            # A server timeout did not stop Borg on the agent. Reopen the job
            # so the original worker can still report, and keep cleanup held.
            changed = (
                ctx.db.query(AgentJob)
                .filter(
                    AgentJob.id == current.id,
                    AgentJob.status == "failed",
                    AgentJob.error_message == current.error_message,
                    AgentJob.result.is_(None),
                )
                .update(
                    {
                        AgentJob.status: "cancel_requested",
                        AgentJob.completed_at: None,
                        AgentJob.payload: {
                            **(current.payload or {}),
                            "restore_extract_waiting_for_stop": True,
                        },
                    },
                    synchronize_session=False,
                )
            )
            if changed:
                ctx.db.commit()
                reopened = True
            else:
                ctx.db.rollback()
            continue
        if current is None or current.status in TERMINAL_AGENT_STATUSES:
            if current is not None and (reopened or _extract_was_reopened(current)):
                if not await _apply_reopened_extract_verdict(ctx, current.id):
                    continue
            return
        ctx.db.rollback()
        await asyncio.sleep(0.5)


def _restart_marker(
    operation: Operation, *, settled: bool, reported: bool = False
) -> None:
    from app.utils.process_utils import (
        RESTORE_POST_HOOKS_AFTER_RESTART,
        RESTORE_POST_HOOKS_REPORTED,
    )

    lines = [
        line
        for line in (operation.error_message or "").split("\n")
        if line and line != RESTORE_POST_HOOKS_AFTER_RESTART
    ]
    if not settled:
        lines.append(RESTORE_POST_HOOKS_AFTER_RESTART)
        if reported:
            operation.params = {
                **(operation.params or {}),
                RESTORE_POST_HOOKS_REPORTED: True,
            }
    operation.error_message = "\n".join(lines) or None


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
    agent_repository = is_agent_executor(repository)
    hooks_only = (
        ctx.resumed
        and agent_repository
        and job.operation.status in _TERMINAL
        and _agent_hooks_owed(ctx.db, repository, job.operation)
    )
    if hooks_only and agent_repository:
        _track_post_hooks_after_restart(ctx.operation_id, repository.id)
    if (
        agent_repository
        and not ctx.resumed
        and _has_agent_restore_hook(ctx.db, repository)
    ):
        # A failed restore may commit its terminal row in the service before
        # control returns here. This marker makes that cleanup recoverable.
        job.operation.params = {
            **(job.operation.params or {}),
            POST_HOOKS_PENDING: True,
        }
        ctx.db.commit()
    if ctx.resumed:
        # The agent kept the extract running through a restart: the
        # pre-restore hooks ran before it (their output went with that
        # process), and nothing is queued a second time
        # (`OperationRunner.attach_recovered`).
        pre = RestoreHookResult()
        if hooks_only and agent_repository:
            await finish_recorded_agent_hook_jobs(
                ctx.db,
                repository,
                operation_id=ctx.operation_id,
                hook_type="pre-restore",
                since=job.operation.started_at,
                is_cancelled=ctx.cancelled,
            )
            pre = await run_restore_hooks(
                ctx.db,
                repository,
                "pre-restore",
                is_cancelled=ctx.cancelled,
                resume=HookResume(
                    since=job.operation.started_at,
                    assigned_by=job.operation.completed_at,
                    ended=True,
                ),
                **hook_context,
            )
        # A cancelled row may still have a live extract to cancel; the
        # service's resume call handles that even when the row is terminal.
        extract = (
            kept_agent_job(ctx.db, repository, ctx.db.get(Operation, ctx.operation_id))
            if agent_repository
            else None
        )
        reaped_before_wait = extract is not None and (
            _server_reaped_in_flight(extract) or _extract_was_reopened(extract)
        )
        if not reaped_before_wait:
            await _wait_on_kept_agent_restore(ctx, repository)
        if agent_repository:
            from app.services.restore_service import restore_service

            watcher = asyncio.create_task(
                cancel_watcher(ctx, restore_service.cancel_restore)
            )
            try:
                await _wait_for_terminal_extract(
                    ctx, repository, reaped_before_wait=reaped_before_wait
                )
            finally:
                watcher.cancel()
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
            (pre.success or repository.continue_on_restore_hook_failure)
            and not pre.blocked_reason
            and not ctx.cancelled()
        ):
            await _execute_restore(ctx, repository, job, params)

    # The service ran in its own session and committed there. Expire this one
    # so the verdict it wrote is read back rather than assumed.
    ctx.db.expire_all()
    operation = ctx.db.get(Operation, ctx.operation_id)
    job = RestoreJobFacade(ctx.db, operation)
    hooks_failed = False
    if (
        pre.blocked_reason
        or not (pre.success or repository.continue_on_restore_hook_failure)
    ) and operation.status not in ("completed", "completed_with_warnings", "cancelled"):
        hooks_failed = True
        operation.status = "failed"
        operation.error_message = pre.blocked_reason or pre.error(
            "preRestoreHooksFailed"
        )
        operation.completed_at = datetime.now(timezone.utc)
        # kept even if a post-restore hook raises and rolls the session back
        ctx.db.commit()

    status = "cancelled" if ctx.cancelled() else operation.status
    resume = (
        _hook_resume(ctx.db, repository, operation)
        if ctx.resumed and agent_repository
        else None
    )
    post_result = _post_result(status)
    chosen_result, chosen_at = (
        _hooks_chosen(operation) if agent_repository else (None, None)
    )
    if resume is not None:
        while True:
            try:
                link_recorded_agent_hook_jobs(
                    ctx.db, operation.id, "post-restore", resume.since
                )
                post_result = (
                    result_hooks_heard(
                        ctx.db, operation.id, "post-restore", resume.since
                    )
                    or chosen_result
                    or post_result
                )
                break
            except Exception as exc:
                ctx.db.rollback()
                logger.warning(
                    "Retrying restore post-hook selection read",
                    operation_id=ctx.operation_id,
                    error=str(exc),
                )
                await asyncio.sleep(0.5)
                ctx.db.expire_all()
    if agent_repository:
        if chosen_at is None:
            at = (resume.assigned_by if resume is not None else None) or utc_now()
            assigned_by = (
                resume.assigned_by
                if resume is not None and resume.assigned_by is not None
                else operation.completed_at or at
            )
            selected = _select_post_hooks(
                ctx.db, repository, post_result, assigned_by=assigned_by
            )
            operation.params = {
                **(operation.params or {}),
                POST_HOOKS_CHOSEN: {
                    "result": post_result,
                    "at": at.isoformat(),
                    "hooks": selected,
                },
            }
            resume = HookResume(
                # This is the first selection in the current task. Records
                # from a deferred earlier attempt must not satisfy it.
                since=resume.since if resume is not None else at,
                assigned_by=at,
                ended=resume.ended if resume is not None else False,
                selected_hooks=selected,
            )
        if hooks_only:
            _restart_marker(operation, settled=False)
        ctx.db.commit()
    if resume is not None:
        await finish_recorded_agent_hook_jobs(
            ctx.db,
            repository,
            operation_id=ctx.operation_id,
            hook_type="post-restore",
            since=resume.since,
        )
    while True:
        try:
            post = await run_restore_hooks(
                ctx.db,
                repository,
                "post-restore",
                restore_result=post_result,
                resume=resume,
                raise_on_error=ctx.resumed and agent_repository,
                **hook_context,
            )
            break
        except Exception as exc:
            # A newly queued hook may still be running after the wrapper's
            # polling fails. Keep this recovery task, and the repository's
            # next restore, waiting until the agent outcome is known.
            logger.warning(
                "Retrying restore post-hook recovery after transient error",
                operation_id=ctx.operation_id,
                error=str(exc),
            )
            await finish_recorded_agent_hook_jobs(
                ctx.db,
                repository,
                operation_id=ctx.operation_id,
                hook_type="post-restore",
                since=resume.since,
            )
            await asyncio.sleep(0.5)
            ctx.db.expire_all()
    ctx.db.expire_all()
    operation = ctx.db.get(Operation, ctx.operation_id)
    job = RestoreJobFacade(ctx.db, operation)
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
        if post.blocked_reason:
            operation.error_message = post.blocked_reason
    if pre.logs or post.logs:
        job.logs = "\n".join([*pre.logs, job.logs, *post.logs])
    if agent_repository:
        if post.blocked_reason or not _post_hooks_left(ctx.db, repository, operation):
            operation.params = {**(operation.params or {}), POST_HOOKS_ENDED: True}
        if hooks_only:
            _restart_marker(
                operation,
                settled=post.success
                and bool((operation.params or {}).get(POST_HOOKS_ENDED)),
                reported=not post.success,
            )
    ctx.db.commit()
    if hooks_failed or (hooks_only and not post.success):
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
            error_message=job.error_message
            if status == "completed_with_warnings"
            else None,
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


executors.register(
    "restore",
    run_restore,
    agent_work=agent_job_holds_the_verdict,
    owed_work=unfinished_agent_restores,
)
