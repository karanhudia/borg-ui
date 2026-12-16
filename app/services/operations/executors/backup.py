"""The backup executor (spec 6.3, section 13 phase 8).

A thin shell in the shape phase 5 established: the work stays in
`backup_service.execute_backup` (local and SSHFS sources, or the remote
service it delegates to) or in the agent transport; the shell loads the
repository, hands the service or the agent queue the inputs `params`
carries, watches the runner's cancel flag, and turns the row's final status
into an `Outcome`. Notifications and MQTT publishes stay where they are: the
service sends them for server backups, the agent transport for agent
backups. The runner enqueues the index chain on success (spec 7.4); the one
failure that still changed the repository, a post-backup hook failing after
`borg create` succeeded, enqueues the chain from here (Appendix B).

An agent repository's own hooks are agent scripts, run from here around the
agent backup (`_run_agent_backup`); a failure they cause after the agent
transport has notified is notified from here.
"""

import asyncio
import json
from datetime import datetime, timezone
from typing import Optional

import structlog

from app.utils.datetime_utils import utc_now
from app.database.database import check_out_off_loop, run_transaction_off_loop

from app.database.models import Operation, Repository, ScriptExecution
from app.services.agent_job_dispatcher import (
    dispatch_agent_cancel_if_connected,
    dispatch_agent_job_best_effort,
)
from app.services.operations import executors
from app.services.operations.backup_facade import (
    AGENT_PARAMS,
    CANCEL_MESSAGES,
    CANCELLED_BY_USER,
    AGENT_OUTCOME_APPLIED_AT,
    SERVICE_PARAMS,
    BackupJobFacade,
    admission_ignore_for,
    backup_result_summary,
    failed_after_create,
    resolve_backup_job,
)
from app.services.operations.executors.maintenance import cancel_watcher
from app.services.operations.runner import Outcome, ends_its_reads
from app.services.operations.vocab import TERMINAL_STATUSES
from app.services.agent_job_notifications import notify_backup_job_finished
from app.services.agent_presence import AGENT_OFFLINE_SKIP_REASON
from app.services.agent_repository_hooks import (
    SKIPPED,
    AgentHookResult,
    HookResume,
    agent_hooks,
    hooks_left_to_finish,
    hooks_on_record,
    result_hooks_heard,
    run_agent_repository_hooks,
    unrunnable_repository_scripts,
)
from app.services.job_admission import (
    ACTIVE_AGENT_STATUSES,
    OPERATION_BACKUP,
    ensure_repository_admission,
)
from app.services.repository_executor import (
    EXECUTOR_AGENT,
    SUCCESSFUL_AGENT_STATUSES,
    TERMINAL_AGENT_STATUSES,
    agent_runs_backup,
    cancel_agent_backup_job,
    get_agent_job_for_backup,
    is_agent_executor,
    queue_agent_backup_job,
    wait_for_agent_backup_job,
)

logger = structlog.get_logger()

# The operations vocabulary, which includes `skipped`: a pre-backup script can
# stand the backup down gracefully, and `backup_service` writes that word and
# returns. Reading it as unfinished would record a failure instead.
_TERMINAL = TERMINAL_STATUSES

# In an agent backup's params once its task got past the repository's
# post-backup hooks: a hook enabled later is not one a restart left unrun.
POST_HOOKS_ENDED = "postBackupHooksEnded"
# In an agent backup's params from the moment its task chooses the
# post-backup hooks to run: the result they are told and when they were
# chosen, which a task that finishes them after a restart goes by.
POST_HOOKS_CHOSEN = "postBackupHooksChosen"
# In the params of a backup its post-backup hooks failed, once the chain for
# its archive is queued: a task that takes the backup up again for the hooks
# an error left unrun does not queue it a second time.
POST_CREATE_CHAIN_QUEUED = "postCreateChainQueued"


async def _cancel_server_backup(operation_id: int) -> bool:
    from app.services.backup_service import _uses_remote_execution, backup_service
    from app.services.remote_backup_service import remote_backup_service
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        job = resolve_backup_job(db, operation_id)
        remote = job is not None and _uses_remote_execution(job)
    finally:
        db.close()
    if remote:
        return await remote_backup_service.cancel_remote_backup(operation_id)
    return await backup_service.cancel_backup(operation_id)


async def _cancel_agent_backup(operation_id: int) -> bool:
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        job = resolve_backup_job(db, operation_id)
        if job is None:
            return True
        agent_job = get_agent_job_for_backup(db, job)
        if agent_job is None:
            return False
        cancel_agent_backup_job(db, job)
        db.commit()
        await dispatch_agent_cancel_if_connected(agent_job)
        return True
    finally:
        db.close()


def _enqueue_post_create_chain(ctx, operation: Operation) -> None:
    from app.services.operations.followups import enqueue_followups

    # The archive exists although the row failed, so the chain hangs off
    # nothing rather than inheriting the failure.
    enqueue_followups(ctx.db, operation, depends_on_id=None)


async def _queue_and_wait_agent_backup(ctx, job, repository, params) -> None:
    if ctx.resumed:
        # The job the agent kept running through the restart, ended since
        # or not: never a second one.
        agent_job = get_agent_job_for_backup(ctx.db, job)
        if agent_job is None:
            raise RuntimeError("the backup's agent job is gone")
    else:
        # Raises the admission's 409 while the repository is busy, which the
        # runner turns into a deferral (spec 7.1 step 5).
        agent_job = queue_agent_backup_job(
            ctx.db,
            job,
            repository,
            **{
                AGENT_PARAMS[key]: params[key]
                for key in AGENT_PARAMS
                if params.get(key) is not None
            },
        )
    ctx.db.commit()
    # The backup is the agent's from here on: a server shutdown leaves it
    # running, and the next process waits on the same job again
    # (`OperationRunner.drain`, `attach_recovered`).
    await dispatch_agent_job_best_effort(
        ctx.db,
        agent_job,
        source="operation_runner",
        operation_id=ctx.operation_id,
        repository_id=repository.id,
    )
    watcher = asyncio.create_task(cancel_watcher(ctx, _cancel_agent_backup))
    try:
        await wait_for_agent_backup_job(
            ctx.db, agent_job.id, ctx.operation_id, ctx.cancelled
        )
    finally:
        watcher.cancel()


def _hook_failure_message(key: str, hooks) -> str:
    return json.dumps(
        {"key": key, "params": {"failed": hooks.failed, "total": hooks.executed}}
    )


async def _run_post_hooks(ctx, repository, backup_result: str) -> AgentHookResult:
    """The post-backup hooks. An exception one of them raises is logged and
    counted as a failed hook, from the records they left, and never raised in
    place of the operation's own outcome: a cancel stays a cancel, and a busy
    repository's 409 still reaches the runner as a deferral. A backup
    resumed after a restart finishes the hooks the last process left."""
    try:
        return await run_agent_repository_hooks(
            ctx.db,
            repository,
            operation_id=ctx.operation_id,
            hook_type="post-backup",
            backup_result=backup_result,
            resume=_hook_resume(ctx.db, ctx.operation_id) if ctx.resumed else None,
        )
    except Exception as exc:
        ctx.db.rollback()
        logger.warning(
            "Post-backup hooks raised",
            operation_id=ctx.operation_id,
            repository_id=repository.id,
            error=str(exc),
        )
        statuses = [
            row.status
            for row in ctx.db.query(ScriptExecution.status).filter(
                ScriptExecution.operation_id == ctx.operation_id,
                ScriptExecution.hook_type == "post-backup",
            )
        ]
        failed = sum(1 for status in statuses if status not in ("completed", "warning"))
        return AgentHookResult(
            executed=max(len(statuses), 1), failed=max(failed, 1), aborted=True
        )


def _hooks_chosen(operation) -> tuple[Optional[str], Optional[datetime]]:
    """The result the backup's task told its post-backup hooks and when it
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


def _hook_resume(db, operation_id: int) -> HookResume:
    """The bounds of a backup's post-backup hooks when a resumed task
    finishes them: they belong to the attempt its agent job ran, and are
    the ones assigned when the backup's task chose them. A backup whose
    task never got that far uses when the server applied its agent outcome.
    Older rows fall back to the job's last write, which late logs can move;
    the first recorded hook still bounds that fallback."""
    operation = db.get(Operation, operation_id)
    agent_job = get_agent_job_for_backup(db, operation)
    ended = bool((operation.params or {}).get(POST_HOOKS_ENDED))
    since = agent_job.created_at if agent_job is not None else None
    chosen_at = _hooks_chosen(operation)[1]
    if chosen_at is not None:
        return HookResume(since=since, assigned_by=chosen_at, ended=ended)
    marker = (operation.params or {}).get(AGENT_OUTCOME_APPLIED_AT)
    try:
        applied_at = datetime.fromisoformat(marker)
    except (TypeError, ValueError):
        applied_at = None
    if applied_at is not None and applied_at.tzinfo is not None:
        applied_at = applied_at.astimezone(timezone.utc).replace(tzinfo=None)
    if agent_job is None:
        return HookResume(assigned_by=applied_at or operation.completed_at, ended=ended)
    assigned_by = applied_at or agent_job.updated_at or operation.completed_at
    first = hooks_on_record(db, operation_id, "post-backup", since)
    if first and first[0].started_at and assigned_by:
        assigned_by = min(assigned_by, first[0].started_at)
    return HookResume(since=since, assigned_by=assigned_by, ended=ended)


def _hooks_failed_it(db, job) -> bool:
    """Whether the backup ended well and its post-backup hooks failed it
    afterwards. The message alone does not say so: a failed agent job's
    own text reaches the row too."""
    return failed_after_create(job.status, job.error_message) and (
        _agent_finished_backup(db, job)
    )


def _result_before_hooks(db, operation) -> str:
    """What the post-backup hooks of an ended backup hear when none of them
    was queued yet. A backup they failed afterwards ended well before."""
    if _hooks_failed_it(db, operation):
        key = json.loads(operation.error_message)["key"]
        return "success" if key.endswith(".postBackupHooksFailed") else "warning"
    return _post_hook_result(operation.status)


def _pre_hooks_ran(db, operation_id: int) -> bool:
    """Whether a pre-backup hook of this backup started, from the record
    each one leaves (`script_executions`)."""
    return (
        db.query(ScriptExecution.id)
        .filter(
            ScriptExecution.operation_id == operation_id,
            ScriptExecution.hook_type == "pre-backup",
        )
        .first()
        is not None
    )


def _recorded_pre_hook_warnings(db, operation_id: int) -> list[str]:
    """What the pre-backup hooks of a backup left to say before a server
    restart: the messages of those that ended with a warning, or failed
    without stopping the backup. The backup went on to the agent, so each
    was one it could go on after."""
    return [
        message
        for (message,) in db.query(ScriptExecution.error_message)
        .filter(
            ScriptExecution.operation_id == operation_id,
            ScriptExecution.hook_type == "pre-backup",
            ScriptExecution.status.in_(("warning", "failed")),
            ScriptExecution.error_message.isnot(None),
        )
        .order_by(ScriptExecution.id)
    ]


def _post_hook_result(status: Optional[str]) -> str:
    """What a backup's post-backup hooks hear for the status it ended with."""
    return {
        "completed": "success",
        "completed_with_warnings": "warning",
        # skipped after a pre-backup hook ran (#1331): the hooks hear what
        # they hear after a skipping pre-backup hook
        "skipped": SKIPPED,
    }.get(status or "", "failure")


def _agent_finished_backup(db, job) -> bool:
    """Whether the agent reported the backup done. Its Borg ended by itself
    then: a cancel accepted meanwhile reached the agent too late to stop
    anything, and the archive exists."""
    agent_job = get_agent_job_for_backup(db, job)
    return agent_job is not None and agent_job.status in SUCCESSFUL_AGENT_STATUSES


def _post_hooks_left(db, repository, operation) -> bool:
    """Whether a post-backup hook due for the way the backup ended has not
    ended (`HookResume` bounds which ones count)."""
    resume = _hook_resume(db, operation.id)
    return bool(
        hooks_left_to_finish(
            db,
            repository,
            operation_id=operation.id,
            hook_type="post-backup",
            backup_result=result_hooks_heard(
                db, operation.id, "post-backup", resume.since
            )
            or _hooks_chosen(operation)[0]
            or _result_before_hooks(db, operation),
            resume=resume,
        )
    )


def unfinished_agent_backups(db) -> list[Operation]:
    """Agent backups whose row has ended although the task that sees a
    backup through never did: the agent's report reached a process whose
    runner had not recovered yet, and closed the row by itself. Looked at
    are each repository's latest backup that started, ended by its agent
    job:

    - a successful one without the `result` the runner writes last. Its
      task still owes it all it does after the agent's verdict: the warning
      its pre-backup hooks or unrunnable scripts make of it, the
      post-backup hooks, the result;
    - any other one whose post-backup hooks due for the way it ended have
      not all ended: a service a pre-backup hook stopped is started again
      by them. Its task marks the row once it is past them
      (`POST_HOOKS_ENDED`), so a hook enabled later is not taken for one
      left unrun. Not a backup the agent never got (#1331) unless a
      pre-backup hook ran: its hooks do not run in the first place.

    The same finds a backup whose task a restart ended between two of its
    post-backup hooks. Each hook leaves a record, so the resumed task runs
    only those that never started and waits for one still running on the
    agent (`run_agent_repository_hooks`, `resume`). A backup its
    post-backup hooks failed is not looked at again once it carries the
    mark; without it an error ended the hooks short of some of them, and
    those are still owed."""
    from app.utils.process_utils import _latest_started_backups

    unfinished = []
    for operation in _latest_started_backups(db).filter(
        Operation.status.in_(tuple(_TERMINAL))
    ):
        params = operation.params or {}
        if "legacy_id" in params:
            # copied from the legacy table: it never had a result
            continue
        agent_job = get_agent_job_for_backup(db, operation)
        if agent_job is None or agent_job.status not in TERMINAL_AGENT_STATUSES:
            continue
        repository = db.get(Repository, operation.repository_id)
        if repository is None or not is_agent_executor(repository):
            continue
        if operation.status in ("completed", "completed_with_warnings"):
            if operation.result is None:
                unfinished.append(operation)
            continue
        if (
            not params.get("skip_hooks")
            and not (
                failed_after_create(operation.status, operation.error_message)
                and params.get(POST_HOOKS_ENDED)
            )
            and (
                operation.skip_reason != AGENT_OFFLINE_SKIP_REASON
                or _pre_hooks_ran(db, operation.id)
            )
            and _post_hooks_left(db, repository, operation)
        ):
            unfinished.append(operation)
    return unfinished


async def _run_agent_backup(ctx, job, repository, params) -> None:
    """An agent backup with the repository's own hooks around it (#1386).

    The hooks are agent scripts the server asks the agent to run
    (`agent_repository_hooks`), before and after the backup the agent runs.
    Once a pre-backup hook ran, the post-backup hooks run on every way out,
    a failed pre-backup hook, a skip and an error before the backup
    included, so a service a pre-backup hook stopped is started again. A
    backup resumed after a restart waits on its live agent job and runs no
    pre-backup hook a second time. The verdict is left on the row for
    `run_backup` to read.
    """
    db = ctx.db
    if params.get("skip_hooks"):
        await _queue_and_wait_agent_backup(ctx, job, repository, params)
        return

    unrunnable = unrunnable_repository_scripts(db, repository)
    live_job = get_agent_job_for_backup(db, job)
    resuming = ctx.resumed or (
        live_job is not None and live_job.status in ACTIVE_AGENT_STATUSES
    )
    warnings: list[str] = []
    pre_ran = False
    if resuming:
        # the pre-backup hooks ran before the restart; what they left to
        # say still counts
        warnings.extend(_recorded_pre_hook_warnings(db, ctx.operation_id))
    if not resuming:
        # A busy repository defers before any hook ran, not after.
        ensure_repository_admission(
            db, repository, OPERATION_BACKUP, ignore=admission_ignore_for(job)
        )
        try:
            pre = await run_agent_repository_hooks(
                db,
                repository,
                operation_id=ctx.operation_id,
                hook_type="pre-backup",
                is_cancelled=ctx.cancelled,
            )
        except Exception:
            # a hook that ran before the error is undone all the same
            db.rollback()
            if _pre_hooks_ran(db, ctx.operation_id):
                await _run_post_hooks(ctx, repository, "failure")
            raise
        pre_ran = pre.executed > 0
        warnings.extend(pre.warnings)
        if pre.skip_script:
            # what the pre-backup hooks did, the skipping one included, is
            # undone by the post-backup hooks that run "always"
            post = await _run_post_hooks(ctx, repository, SKIPPED)
            job.completed_at = datetime.utcnow()
            # a hard failure before the skip is not hidden by it (#1645):
            # the backup still does not run, but fails
            if post.success and pre.success:
                job.status = "skipped"
                job.error_message = f"Skipped by '{pre.skip_script}'"
                db.commit()
                return
            # a skip whose cleanup failed is not a graceful one
            job.status = "failed"
            job.error_message = "\n".join(
                _hook_failure_message(key, result)
                for key, result in (
                    ("backend.errors.service.preBackupHooksFailed", pre),
                    ("backend.errors.service.postBackupHooksAlsoFailed", post),
                )
                if not result.success
            )
            db.commit()
            await notify_backup_job_finished(db, job)
            return
        if not pre.success and not repository.continue_on_hook_failure:
            post = await _run_post_hooks(ctx, repository, "failure")
            job.status = "failed"
            job.error_message = _hook_failure_message(
                "backend.errors.service.preBackupHooksFailed", pre
            )
            if not post.success:
                job.error_message += "\n" + _hook_failure_message(
                    "backend.errors.service.postBackupHooksAlsoFailed", post
                )
            job.completed_at = datetime.utcnow()
            db.commit()
            await notify_backup_job_finished(db, job)
            return
        if not pre.success:
            # continue_on_hook_failure: the backup goes on, and says why
            warnings.extend(pre.failures)
        if ctx.cancelled():
            if pre_ran:
                await _run_post_hooks(ctx, repository, "failure")
            return

    try:
        await _queue_and_wait_agent_backup(ctx, job, repository, params)
    except Exception:
        if pre_ran:
            db.rollback()
            await _run_post_hooks(ctx, repository, "failure")
        raise

    db.expire_all()
    job = BackupJobFacade(db, db.get(Operation, ctx.operation_id))
    if job.operation.skip_reason == AGENT_OFFLINE_SKIP_REASON and not (
        pre_ran or _pre_hooks_ran(db, ctx.operation_id)
    ):
        # The agent never got the backup (#1331), and has nothing to undo:
        # its post-backup hooks would only wait for it as well. Once a
        # pre-backup hook ran, in this run or before a restart it resumed
        # from, they run, so a service it stopped is started again when the
        # agent is back.
        return
    status = job.status
    if ctx.cancelled() and not (
        status in ("completed", "completed_with_warnings")
        and _agent_finished_backup(db, job)
    ):
        status = "cancelled"
    backup_result = _post_hook_result(status)
    if backup_result == "success" and (unrunnable or warnings):
        # the backup ends with a warning, and its post-backup hooks hear so,
        # as they do after the server's rclone mirror warns
        backup_result = "warning"
    # a backup whose hooks an error stopped short: its row says so already
    hooks_failed_before = status == "failed" and _hooks_failed_it(db, job)
    operation = db.get(Operation, ctx.operation_id)
    chosen_result, chosen_at = _hooks_chosen(operation)
    resume = _hook_resume(db, ctx.operation_id) if ctx.resumed else None
    if resume is not None:
        # hooks the last process queued were told a result, and the rest
        # hear the same one: the row may have moved on since (a warning
        # those hooks left turns `completed` into a warning)
        if hooks_failed_before:
            backup_result = _result_before_hooks(db, job)
        backup_result = (
            result_hooks_heard(db, ctx.operation_id, "post-backup", resume.since)
            or chosen_result
            or backup_result
        )
    post = None
    if agent_hooks(db, repository, "post-backup", backup_result):
        if chosen_at is None:
            # Kept before the first hook is queued: what the hooks are
            # told, and the moment that bounds which ones are due. A task
            # that takes up a backup whose own task never chose keeps the
            # bound it found.
            at = (resume.assigned_by if resume is not None else None) or utc_now()
            operation.params = {
                **(operation.params or {}),
                POST_HOOKS_CHOSEN: {"result": backup_result, "at": at.isoformat()},
            }
            db.commit()
        # The agent transport has ended the row; it stays ended, so a restart
        # under the hooks keeps the agent's verdict. The runner holds the
        # repository's lane while this task runs (`_lanes_held`).
        post = await _run_post_hooks(ctx, repository, backup_result)
        warnings.extend(post.warnings)
        db.expire_all()
    # The mark of a task that got this far, which a failed backup has no
    # `result` for: only the hooks a restart left behind are finished later.
    # Not after an error that stopped the hooks short of some of them.
    operation = db.get(Operation, ctx.operation_id)
    if post is None or not post.aborted:
        operation.params = {**(operation.params or {}), POST_HOOKS_ENDED: True}
        db.commit()
    job = BackupJobFacade(db, operation)

    # The agent transport has notified the agent's verdict; a change the
    # hooks make to it is notified here.
    if post is not None and not post.success:
        if status in ("completed", "completed_with_warnings"):
            # the archive exists; `run_backup` enqueues its index chain
            job.status = "failed"
            job.error_message = _hook_failure_message(
                "backend.errors.service.postBackupHooksFailed"
                if status == "completed"
                else "backend.errors.service.backupWarningPostHooksFailed",
                post,
            )
            db.commit()
            await notify_backup_job_finished(db, job)
        elif status == "failed" and not hooks_failed_before:
            job.error_message = (job.error_message or "") + (
                "\n"
                + _hook_failure_message(
                    "backend.errors.service.postBackupHooksAlsoFailed", post
                )
            )
            db.commit()
        elif status == "skipped":
            # a skip whose cleanup failed is not a graceful one: what a
            # pre-backup hook stopped may still be stopped (#1331)
            job.status = "failed"
            job.error_message = (job.error_message or "") + (
                "\n"
                + _hook_failure_message(
                    "backend.errors.service.postBackupHooksAlsoFailed", post
                )
            )
            db.commit()
            await notify_backup_job_finished(db, job)
    elif status == "completed" and (unrunnable or warnings):
        job.status = "completed_with_warnings"
        messages = []
        if unrunnable:
            messages.append(
                {
                    "key": "backend.errors.service.agentRepositoryScriptsNotRun",
                    "params": {"scripts": ", ".join(unrunnable)},
                }
            )
        if warnings:
            messages.append(
                {
                    "key": "backend.errors.service.repositoryHookWarnings",
                    "params": {"warnings": "; ".join(warnings)},
                }
            )
        job.error_message = "\n".join(json.dumps(m) for m in messages)
        db.commit()
        await notify_backup_job_finished(db, job)


def _backup_executor(ctx, job, repository) -> str:
    """Where the backup runs, decided now from the repository's current
    executor rather than the one it was queued with: a repository moved to
    an agent (or back) while the backup waited has its Borg on the other
    side now. A backup resumed after a restart whose agent job is still live
    stays with that job."""
    if ctx.resumed or is_agent_executor(repository):
        return EXECUTOR_AGENT
    if ctx.params.get("executor") == EXECUTOR_AGENT:
        live_job = get_agent_job_for_backup(ctx.db, job)
        if live_job is not None and live_job.status in ACTIVE_AGENT_STATUSES:
            return EXECUTOR_AGENT
    return "server"


def _record_backup_executor(ctx, job, repository, executor: str) -> None:
    """Store a changed executor on the row, with the execution mode the
    creation site would have given it, so the cancel path and the UI read
    where the backup runs."""
    from app.services.backup_route_planner import apply_repository_route_to_backup_job

    operation = ctx.db.get(Operation, ctx.operation_id)
    logger.info(
        "Backup executor follows the repository",
        operation_id=ctx.operation_id,
        repository_id=repository.id,
        queued_executor=ctx.params.get("executor"),
        executor=executor,
    )
    operation.params = {**(operation.params or {}), "executor": executor}
    if executor == EXECUTOR_AGENT:
        job.route_strategy = None
        job.execution_mode = EXECUTOR_AGENT
    else:
        job.execution_mode = "local"
        apply_repository_route_to_backup_job(job, repository)
    ctx.db.commit()


def _sources_refusal(repository, params) -> Optional[str]:
    """The error a backup that changes executor gets for the source
    locations it was queued with (a plan's), or None. An agent's paths are
    no server paths, nor the other way round, so they are checked against
    the repository's new executor as the plan route checks them."""
    from app.services.backup_route_planner import plan_repository_route

    source_locations = params.get("source_locations")
    if not source_locations:
        return None
    route = plan_repository_route(repository, source_locations)
    if route.supported:
        return None
    return json.dumps({"key": route.reason_key, "params": route.display_params})


async def _stand_down(ctx) -> Outcome:
    """A backup cancelled before its Borg started: the row says so and
    nothing runs."""

    def write_cancelled() -> None:
        ctx.db.expire_all()
        operation = ctx.db.get(Operation, ctx.operation_id)
        operation.status = "cancelled"
        operation.error_message = CANCELLED_BY_USER
        ctx.db.commit()

    await run_transaction_off_loop(ctx.db, write_cancelled, keep=(ctx.operation,))
    return Outcome(status="failed", error_message=CANCELLED_BY_USER)


async def _enter_plan_slot(ctx) -> Optional[Outcome]:
    """A plan's backup runs its plan's pre-backup scripts now that it holds
    its slot, not when the plan run started, so a run waiting in the queue
    keeps nothing stopped while it waits. Returns the outcome of a backup
    the scripts (or a cancel while they ran) stood down, else None."""
    from app.services.backup_plan_execution_service import (
        backup_plan_execution_service,
    )

    if ctx.cancelled():
        # cancelled before its slot: the scripts stop nothing for it
        return await _stand_down(ctx)
    # no transaction held open while the scripts run: the read has ended
    verdict = await backup_plan_execution_service.enter_backup_slot(
        ctx.operation.backup_plan_run_id
    )
    if ctx.cancelled():
        # cancelled while the scripts ran: a cancel, whatever they decided
        return await _stand_down(ctx)
    if verdict.status == "skipped":
        return Outcome(
            status="skipped",
            skip_reason=verdict.message,
            error_message=verdict.message,
        )
    if verdict.status == "failed":
        return Outcome(status="failed", error_message=verdict.message)
    return None


@ends_its_reads
async def run_backup(ctx) -> Outcome:
    """The shell's reads and writes of `ctx.db` are turns in a thread, and
    the session holds no connection while the service runs. The agent path
    queries through `ctx.db` on the event loop and keeps its connection, as
    before."""
    from app.services.backup_service import backup_service

    kept = [ctx.operation]

    def load() -> Optional[Repository]:
        repository = (
            ctx.db.get(Repository, ctx.repository_id)
            if ctx.repository_id is not None
            else None
        )
        if repository is not None:
            kept.append(repository)
        return repository

    repository = await run_transaction_off_loop(ctx.db, load, keep=kept)
    if repository is None:
        return Outcome(status="skipped", skip_reason="repository_missing")

    params = ctx.params
    # A backup the agent kept running through a restart entered its plan's
    # slot before it: the plan's pre-backup scripts are not run again.
    if ctx.operation.backup_plan_run_id is not None and not ctx.resumed:
        stood_down = await _enter_plan_slot(ctx)
        if stood_down is not None:
            return stood_down

    def prepare() -> tuple[BackupJobFacade, str, Optional[str]]:
        """The job, where it runs, and the refusal of a backup that cannot
        run there."""
        # the plan's scripts may have run since the rows were read
        ctx.db.expire_all()
        job = BackupJobFacade(ctx.db, ctx.db.get(Operation, ctx.operation_id))
        kept.append(job.details)
        executor = _backup_executor(ctx, job, repository)
        refusal = None
        if executor != (params.get("executor") or "server"):
            refusal = _sources_refusal(repository, params)
            if refusal is not None:
                job.status = "failed"
                job.error_message = refusal
                job.completed_at = datetime.utcnow()
            else:
                _record_backup_executor(ctx, job, repository, executor)
        # also a details row the facade had to create
        ctx.db.commit()
        return job, executor, refusal

    job, executor, refusal = await run_transaction_off_loop(ctx.db, prepare, keep=kept)
    if refusal is not None:
        return Outcome(status="failed", error_message=refusal)
    if executor == EXECUTOR_AGENT:
        await check_out_off_loop(ctx.db)
        await _run_agent_backup(ctx, job, repository, params)
    else:
        if ctx.cancelled():
            # cancelled while the rows were read: there was no process to
            # stop then, so none is started now
            return await _stand_down(ctx)
        watcher = asyncio.create_task(cancel_watcher(ctx, _cancel_server_backup))
        try:
            await backup_service.execute_backup(
                ctx.operation_id,
                repository.path,
                None,
                **{key: params[key] for key in SERVICE_PARAMS if key in params},
            )
        finally:
            watcher.cancel()

    # the last look at the flag: the verdict turn goes by it
    cancel_requested = ctx.cancel_decided()
    return await run_transaction_off_loop(
        ctx.db, _verdict, ctx, executor, cancel_requested, keep=(ctx.operation,)
    )


def _verdict(ctx, executor: str, cancel_requested: bool) -> Outcome:
    """What the backup came to, read from the row the service left and
    finished on it: one turn."""
    # The service ran in its own session and committed there. Expire this one
    # so the verdict it wrote is read back rather than assumed.
    ctx.db.expire_all()
    operation = ctx.db.get(Operation, ctx.operation_id)
    job = BackupJobFacade(ctx.db, operation)

    status = operation.status
    # A backup whose Borg finished stands, whatever a cancel accepted while
    # it ran: the archive exists, so the row says what became of it (with
    # what the post-backup hooks made of it) and its chain follows. The
    # server's service writes such a verdict only for a Borg that finished
    # before the cancel's signal reached it (#1727); an agent's is checked
    # against what the agent reported.
    settled = (
        status in ("completed", "completed_with_warnings")
        or failed_after_create(status, job.error_message)
    ) and (executor != EXECUTOR_AGENT or _agent_finished_backup(ctx.db, job))
    if cancel_requested and not settled:
        operation.status = "cancelled"
        if operation.error_message not in CANCEL_MESSAGES:
            operation.error_message = CANCELLED_BY_USER
        ctx.db.commit()
        return Outcome(status="failed", error_message=operation.error_message)

    if status not in _TERMINAL:
        return Outcome(
            status="failed",
            error_message=job.error_message or "backup returned no result",
        )
    if status == "skipped":
        if operation.skip_reason == AGENT_OFFLINE_SKIP_REASON:
            # the reaper's skip keeps its reason and says why (#1331)
            return Outcome(
                status="skipped",
                skip_reason=operation.skip_reason,
                error_message=job.error_message,
            )
        return Outcome(status="skipped", skip_reason=job.error_message)
    if status in ("completed", "completed_with_warnings"):
        return Outcome(
            status=status,
            result=backup_result_summary(job),
            # the runner writes the outcome's message onto the row: a
            # warning keeps the one that says what it was
            error_message=(
                job.error_message if status == "completed_with_warnings" else None
            ),
            settled=settled,
        )
    if (
        failed_after_create(status, job.error_message)
        and (
            # an agent backup's message can be the agent's own text
            executor != EXECUTOR_AGENT or _agent_finished_backup(ctx.db, job)
        )
        and not (operation.params or {}).get(POST_CREATE_CHAIN_QUEUED)
    ):
        _enqueue_post_create_chain(ctx, operation)
        operation.params = {**(operation.params or {}), POST_CREATE_CHAIN_QUEUED: True}
        ctx.db.commit()
    return Outcome(status="failed", error_message=job.error_message)


executors.register(
    "backup",
    run_backup,
    agent_work=agent_runs_backup,
    owed_work=unfinished_agent_backups,
)
