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
way out, so a service a pre-restore hook stopped is started again. A cancel
ends a running pre-restore hook, never a post-restore hook.

A restore whose extract runs on a managed agent goes on through a server
restart: the run taken up again (`ctx.resumed`) waits on the agent job that
is there, then runs the post-restore hooks as the first run would have.

Its hooks run on the agent too, each leaving a record. A restore that ended
while a restart kept its task from its post-restore hooks, or from the last
of them, is taken up for those (#1646, `unfinished_agent_restores`): a hook
that ended counts as it ended, one still running on the agent is waited for,
and only one that never started runs.
"""

import asyncio
from datetime import datetime, timezone
from typing import Optional

import structlog

from app.database.database import check_out_off_loop, run_transaction_off_loop
from app.database.models import Operation, Repository, RepositoryScript
from app.services.agent_repository_hooks import (
    HookResume,
    hooks_on_record,
    result_hooks_heard,
    wait_for_hooks_in_flight,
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
from app.services.operations.runner import Outcome, ends_its_reads
from app.services.repository_executor import is_agent_executor
from app.services.restore_hooks import (
    RestoreHookResult,
    post_hooks_after_restart,
    run_restore_hooks,
)
from app.utils.datetime_utils import utc_now
from app.utils.process_utils import (
    RESTORE_POST_HOOKS_AFTER_RESTART,
    RESTORE_POST_HOOKS_REPORTED,
)
from app.utils.restore_layout import RESTORE_LAYOUT_PRESERVE_PATH

logger = structlog.get_logger()

_TERMINAL = ("completed", "completed_with_warnings", "failed", "cancelled")
# In an agent restore's params from its start, when its repository has agent
# restore hooks: a restart that keeps its task from the post-restore hooks
# leaves them owed. A restore from before this mark is never taken up.
AGENT_HOOKS_OWED = "restoreAgentHooksOwed"
# From the moment the task chooses the post-restore hooks to run: the result
# they are told and when they were chosen, which a task that finishes them
# after a restart goes by.
POST_HOOKS_CHOSEN = "postRestoreHooksChosen"
# Once the task got past the post-restore hooks: a hook enabled later is not
# one a restart left unrun.
POST_HOOKS_ENDED = "postRestoreHooksEnded"
_POST_HOOK_FAILURE_KEYS = ("postRestoreHooksFailed", "postRestoreHooksAlsoFailed")


def _has_agent_restore_hooks(db, repository: Repository) -> bool:
    return (
        db.query(RepositoryScript.id)
        .filter(
            RepositoryScript.repository_id == repository.id,
            RepositoryScript.hook_type.in_(("pre-restore", "post-restore")),
            RepositoryScript.enabled == True,  # noqa: E712
            RepositoryScript.agent_script_name.isnot(None),
        )
        .first()
        is not None
    )


def _hooks_to_see_through(db, repository: Repository, operation: Operation) -> bool:
    """Whether a restore that never got past its hooks has any: one of its
    own on record, or one assigned to the repository."""
    return bool(
        hooks_on_record(db, operation.id, "pre-restore")
        or hooks_on_record(db, operation.id, "post-restore")
    ) or _has_agent_restore_hooks(db, repository)


def _post_result(status: Optional[str]) -> str:
    """What a restore's post-restore hooks hear for the status it ended with."""
    return {
        "completed": "success",
        "completed_with_warnings": "warning",
    }.get(status or "", "failure")


def _hooks_chosen(operation: Operation) -> tuple[Optional[str], Optional[datetime]]:
    """The result the restore's task told its post-restore hooks and when it
    chose them (`POST_HOOKS_CHOSEN`); (None, None) when it never did."""
    chosen = (operation.params or {}).get(POST_HOOKS_CHOSEN)
    if not isinstance(chosen, dict):
        return None, None
    result = chosen.get("result")
    try:
        at = datetime.fromisoformat(chosen.get("at"))
    except (TypeError, ValueError):
        at = None
    return (result if isinstance(result, str) and result else None), at


def _hook_resume(db, repository: Repository, operation: Operation) -> HookResume:
    """The bounds of a restore's post-restore hooks when a resumed task
    finishes them: the ones assigned when the restore's task chose them. A
    restore whose task never got that far has no such moment; its hooks
    were due when it ended, or when the first of them started."""
    agent_job = kept_agent_job(db, repository, operation)
    since = agent_job.created_at if agent_job is not None else operation.started_at
    ended = bool((operation.params or {}).get(POST_HOOKS_ENDED))
    chosen_at = _hooks_chosen(operation)[1]
    if chosen_at is not None:
        return HookResume(
            since=since, assigned_by=chosen_at, ended=ended, count_unassigned=True
        )
    assigned_by = operation.completed_at
    first = hooks_on_record(db, operation.id, "post-restore", since)
    if first and first[0].started_at and assigned_by:
        assigned_by = min(assigned_by, first[0].started_at)
    return HookResume(
        since=since, assigned_by=assigned_by, ended=ended, count_unassigned=True
    )


def _result_for_hooks(db, operation: Operation, resume: HookResume) -> str:
    """What the post-restore hooks a resumed task finishes hear: what the
    hooks already queued were told, else what the task chose, else what the
    restore's status gives."""
    return (
        result_hooks_heard(db, operation.id, "post-restore", resume.since)
        or _hooks_chosen(operation)[0]
        or _post_result(operation.status)
    )


def unfinished_agent_restores(db) -> list[Operation]:
    """Agent restores that ended although the task that sees a restore
    through never got past its post-restore hooks (#1646): the restart came
    after the extract's verdict was on the row, or the recovery failed a
    restore it found between its pre-restore hooks and its extract. Looked
    at are the restores that carry `AGENT_HOOKS_OWED` and not the mark of a
    recovery that reported them:

    - one whose task never marked it as past its hooks (`POST_HOOKS_ENDED`),
      when it has hooks (`_hooks_to_see_through`): it is owed the hooks that
      have not ended and what they make of it;
    - a completed one without the count the runner writes last, which is
      then all it is owed.

    Each hook leaves a record, so the resumed task runs only those that
    never started and waits for one still running on the agent."""
    unfinished = []
    for operation in db.query(Operation).filter(
        Operation.kind == "restore",
        Operation.status.in_(_TERMINAL),
        Operation.repository_id.isnot(None),
    ):
        params = operation.params or {}
        if not params.get(AGENT_HOOKS_OWED) or params.get(RESTORE_POST_HOOKS_REPORTED):
            continue
        completed = operation.status in ("completed", "completed_with_warnings")
        ended = bool(params.get(POST_HOOKS_ENDED))
        if ended and not (completed and "nfiles" not in (operation.result or {})):
            continue
        repository = db.get(Repository, operation.repository_id)
        if repository is None or not is_agent_executor(repository):
            continue
        if ended or _hooks_to_see_through(db, repository, operation):
            unfinished.append(operation)
    return unfinished


def _own_post_hooks_after_restart(operation_id: int, repository_id: int) -> None:
    """The pre-restore hooks of a later restore of the repository wait for
    this task (`wait_for_post_hooks_after_restart`)."""
    task = asyncio.current_task()
    if task is None:
        return
    post_hooks_after_restart[operation_id] = (repository_id, task)

    def _done(done: asyncio.Task) -> None:
        owner = post_hooks_after_restart.get(operation_id)
        if owner is not None and owner[1] is done:
            post_hooks_after_restart.pop(operation_id, None)

    task.add_done_callback(_done)


def _without_restart_line(message: Optional[str]) -> list[str]:
    return [
        line
        for line in (message or "").split("\n")
        if line and line != RESTORE_POST_HOOKS_AFTER_RESTART
    ]


async def _hooks_in_flight_ended(ctx, repository: Repository, hook_type: str) -> bool:
    """Wait for the `hook_type` hooks a restart found on the agent, also
    ones whose assignment is gone since, so no later hook starts beside
    one of them. False when an error kept the wait from its end: what
    follows them does not run then."""
    try:
        await wait_for_hooks_in_flight(
            ctx.db, repository, operation_id=ctx.operation_id, hook_type=hook_type
        )
    except Exception as exc:
        ctx.db.rollback()
        logger.warning(
            "Waiting for the restore's hooks on the agent failed",
            operation_id=ctx.operation_id,
            hook_type=hook_type,
            error=str(exc),
        )
        return False
    return True


async def _take_up_post_hooks(ctx, repository: Repository) -> bool:
    """Before the post-restore hooks of a restore taken up after it ended:
    the restore says that they have not run, and a pre-restore hook the
    restart found on the agent is waited for (`_hooks_in_flight_ended`)."""
    _own_post_hooks_after_restart(ctx.operation_id, repository.id)
    operation = ctx.db.get(Operation, ctx.operation_id)
    if not (operation.params or {}).get(POST_HOOKS_ENDED):
        operation.error_message = "\n".join(
            [
                *_without_restart_line(operation.error_message),
                RESTORE_POST_HOOKS_AFTER_RESTART,
            ]
        )
        ctx.db.commit()
    return await _hooks_in_flight_ended(ctx, repository, "pre-restore")


@ends_its_reads
async def run_restore(ctx) -> Outcome:
    """The shell's own reads and writes of `ctx.db` are turns in a thread,
    and the session holds no connection while the restore service runs. The
    hook service and the agent paths query through `ctx.db` on the event
    loop, as before: the session gets its connection in a thread before
    each of them (`check_out_off_loop`)."""
    kept = [ctx.operation]

    def load() -> Optional[tuple[Repository, RestoreJobFacade]]:
        repository = (
            ctx.db.get(Repository, ctx.repository_id)
            if ctx.repository_id is not None
            else None
        )
        if repository is None:
            return None
        job = RestoreJobFacade(ctx.db, ctx.db.get(Operation, ctx.operation_id))
        kept.extend((repository, job._details))
        if is_agent_executor(repository) and not ctx.resumed:
            # also without a hook assigned now: one enabled while this
            # restore waits for its turn runs for it
            job.operation.params = {
                **(job.operation.params or {}),
                AGENT_HOOKS_OWED: True,
            }
        # also a details row the facade had to create
        ctx.db.commit()
        return repository, job

    loaded = await run_transaction_off_loop(ctx.db, load, keep=kept)
    if loaded is None:
        return Outcome(status="skipped", skip_reason="repository_missing")
    repository, job = loaded

    params = ctx.params
    hook_context = dict(
        operation_id=ctx.operation_id, archive=job.archive, destination=job.destination
    )
    agent_repository = is_agent_executor(repository)
    # ended before the restart, and taken up for its post-restore hooks
    taken_up = ctx.resumed and agent_repository and job.operation.status in _TERMINAL
    await check_out_off_loop(ctx.db)
    # a hook still on the agent whose end an error kept this task from
    hooks_unsettled = False
    if taken_up:
        hooks_unsettled = not await _take_up_post_hooks(ctx, repository)
    if ctx.resumed:
        # The agent kept the extract running through a restart: the
        # pre-restore hooks ran before it (their output went with that
        # process), and nothing is queued a second time
        # (`OperationRunner.attach_recovered`).
        pre = RestoreHookResult()
        await _wait_on_kept_agent_restore(ctx, repository)
    else:
        pre = await _run_pre_restore_hooks(ctx, repository, hook_context)
        # The hooks' read ends here, with the rows loaded for what follows.
        await run_transaction_off_loop(ctx.db, lambda: None, keep=kept)
        # a cancel that arrived while the pre-restore hooks ran stops the
        # restore before it writes anything; the post-restore hooks still run
        # below
        if (
            pre.success or repository.continue_on_restore_hook_failure
        ) and not ctx.cancelled():
            await _execute_restore(ctx, repository, job, params)

    cancelled_by_now = ctx.cancelled()
    (
        job,
        hooks_failed,
        status,
        post_result,
        owed,
        resume,
    ) = await run_transaction_off_loop(
        ctx.db,
        _after_service,
        ctx,
        repository,
        pre,
        agent_repository,
        cancelled_by_now,
        keep=kept,
    )
    await check_out_off_loop(ctx.db)
    if resume is not None and not hooks_unsettled:
        hooks_unsettled = not await _hooks_in_flight_ended(
            ctx, repository, "post-restore"
        )
    if hooks_unsettled:
        post = RestoreHookResult(
            1,
            1,
            ["post-restore hooks not run: a hook is still unsettled"],
            aborted=True,
        )
    else:
        post = await run_restore_hooks(
            ctx.db,
            repository,
            "post-restore",
            restore_result=post_result,
            resume=resume,
            **hook_context,
        )
    job, hooks_failed, unsettled = await run_transaction_off_loop(
        ctx.db,
        _after_post_hooks,
        ctx,
        pre,
        post,
        status,
        hooks_failed,
        owed,
        taken_up,
        keep=kept,
    )
    if hooks_failed or unsettled:
        # the service notified its own verdict, if it ran; the hooks changed it
        await check_out_off_loop(ctx.db)
        await _notify_hook_failure(ctx.db, job)

    # the last look at the flag: the verdict turn goes by it
    cancel_requested = ctx.cancel_decided()
    return await run_transaction_off_loop(
        ctx.db, _verdict, ctx, job, cancel_requested, keep=(ctx.operation,)
    )


def _after_service(
    ctx,
    repository: Repository,
    pre: RestoreHookResult,
    agent_repository: bool,
    cancelled_by_now: bool,
) -> tuple:
    """One turn after the restore service: the row it left, what a failed
    pre-restore hook makes of it, and what the post-restore hooks are told."""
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

    status = "cancelled" if cancelled_by_now else operation.status
    post_result = _post_result(status)
    owed = agent_repository and bool((operation.params or {}).get(AGENT_HOOKS_OWED))
    resume = None
    if owed:
        if ctx.resumed:
            # hooks the last process queued were told a result, and the rest
            # hear the same one
            resume = _hook_resume(ctx.db, repository, operation)
            post_result = _result_for_hooks(ctx.db, operation, resume)
        if _hooks_chosen(operation)[1] is None:
            # Kept before the first hook is queued: what the hooks are told,
            # and the moment that bounds which ones are due. A task that
            # takes up a restore whose own task never chose keeps the bound
            # it found.
            at = (resume.assigned_by if resume is not None else None) or utc_now()
            operation.params = {
                **(operation.params or {}),
                POST_HOOKS_CHOSEN: {"result": post_result, "at": at.isoformat()},
            }
            ctx.db.commit()
    return job, hooks_failed, status, post_result, owed, resume


def _after_post_hooks(
    ctx,
    pre: RestoreHookResult,
    post: RestoreHookResult,
    status: str,
    hooks_failed: bool,
    owed: bool,
    taken_up: bool,
) -> tuple[RestoreJobFacade, bool, bool]:
    """One turn after the post-restore hooks: what they make of the restore.
    Returns the job, whether hooks failed it, and whether a restore taken
    up for its hooks is left unsettled."""
    ctx.db.expire_all()
    operation = ctx.db.get(Operation, ctx.operation_id)
    job = RestoreJobFacade(ctx.db, operation)
    # a pass an error broke off left its line on the restore already
    said_before = any(
        key in (operation.error_message or "") for key in _POST_HOOK_FAILURE_KEYS
    )
    if not post.success and status != "cancelled" and not said_before:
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
    if owed and not post.aborted:
        # The mark of a task that got this far. Not after an error that
        # stopped the hooks short of some of them: those are still owed.
        operation.params = {**(operation.params or {}), POST_HOOKS_ENDED: True}
    unsettled = taken_up and not (post.success and not post.aborted)
    if taken_up:
        lines = _without_restart_line(operation.error_message)
        if unsettled:
            # the line stays, and is reported once: a later start leaves it
            lines.append(RESTORE_POST_HOOKS_AFTER_RESTART)
            operation.params = {
                **(operation.params or {}),
                RESTORE_POST_HOOKS_REPORTED: True,
            }
        operation.error_message = "\n".join(lines) or None
    ctx.db.commit()
    return job, hooks_failed, unsettled


# Keys of a side-by-side restore in the operation's result.
_SIDE_BY_SIDE_RESULT = ("side_by_side", "side_by_side_left_out")


def _side_by_side_result(operation: Operation) -> dict:
    """What the service recorded of a side-by-side restore. The runner's
    terminal write replaces the row's result with the outcome's."""
    recorded = operation.result or {}
    return {key: recorded[key] for key in _SIDE_BY_SIDE_RESULT if key in recorded}


def _verdict(ctx, job: RestoreJobFacade, cancel_requested: bool) -> Outcome:
    """What the restore came to, read from its row and finished on it: one
    turn."""
    operation = job.operation
    if cancel_requested:
        # The cancel route killed the process and wrote `cancelled`; the
        # service's read loop may have written `failed` for the killed process
        # after that. The flag is the truth (spec 7.7): restore the verdict
        # and the message the route chose, and let the runner keep it.
        operation.status = "cancelled"
        if operation.error_message not in CANCEL_MESSAGES:
            operation.error_message = CANCELLED_BY_USER
        ctx.db.commit()
        return Outcome(
            status="failed",
            result=_side_by_side_result(operation) or None,
            error_message=operation.error_message,
        )

    status = operation.status
    if status not in _TERMINAL:
        # Still running means the service returned without recording a
        # verdict, which is a bug in the service, not a success.
        return Outcome(
            status="failed",
            error_message=job.error_message or "restore returned no result",
        )
    if status in ("completed", "completed_with_warnings"):
        result = {"nfiles": job.nfiles or 0, "restored_size": job.restored_size or 0}
        return Outcome(
            status=status, result={**result, **_side_by_side_result(operation)}
        )
    # `Outcome` has no cancelled status (spec 6.3 gives that to the row, not to
    # the executor's verdict); a row the service itself marked cancelled (an
    # agent that reported `canceled`) reaches the runner as a failure shape
    # with the row already saying cancelled, and the runner keeps the row.
    return Outcome(
        status="failed",
        result=_side_by_side_result(operation) or None,
        error_message=job.error_message,
    )


async def _run_pre_restore_hooks(
    ctx, repository: Repository, hook_context: dict
) -> RestoreHookResult:
    """The pre-restore hooks. A cancel of the restore ends the running one:
    on the server here, on an agent through `is_cancelled`. Hooks ended that
    way are no failed hooks."""
    hooks = run_restore_hooks(
        ctx.db,
        repository,
        "pre-restore",
        is_cancelled=ctx.cancelled,
        **hook_context,
    )
    if is_agent_executor(repository):
        return await hooks

    # as a task, so that the cancel can end them
    hooks = asyncio.create_task(hooks)
    ended_by_cancel = False

    async def end_hooks(operation_id: int) -> bool:
        # The watcher stops after this: a second cancellation would cut the
        # end of the script short.
        nonlocal ended_by_cancel
        ended_by_cancel = hooks.cancel()
        return True

    watcher = asyncio.create_task(cancel_watcher(ctx, end_hooks))
    try:
        return await hooks
    except asyncio.CancelledError:
        if not ended_by_cancel or asyncio.current_task().cancelling():
            # this task itself was cancelled
            raise
    finally:
        watcher.cancel()
    logger.info(
        "Restore cancelled during its pre-restore hooks",
        operation_id=ctx.operation_id,
    )
    # the cancelled hooks may have left the session mid-write
    ctx.db.rollback()
    return RestoreHookResult()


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
            # Absent on a restore queued before this was recorded: then the
            # stricter rule applies.
            confine_to_mounts=params.get("confine_to_mounts", True),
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
