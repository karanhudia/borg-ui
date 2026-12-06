"""A repository's own pre/post-backup hooks when an agent runs its backups.

The server cannot run a shell script for an agent repository: it would act
on the wrong machine. The hooks of such a repository are scripts its agent
publishes, assigned by name (`repository_scripts.agent_script_name`) and run
as `script.run` jobs before and after the agent backup, the way a plan's
agent hooks run, with the same contract: return code 0 = success, 1 =
warning (the backup proceeds), >1 = failure. What an assignment decides on
failure (skip the backup, continue, or count it as failed) is what it
decides for a server library script. Each run is a `script_executions` row
linked to the backup and to its agent job, which carries the output.

The agent goes on with a hook's job whatever becomes of the server, so the
hooks a server restart interrupted are finished from those rows
(`resume`): each hook of the operation runs at most once.

Inline shell scripts and server library assignments can never run for an
agent repository; `unrunnable_repository_scripts` names them so a backup can
say so instead of passing over them in silence.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import structlog
from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.database.models import (
    AgentJob,
    AgentMachine,
    Repository,
    RepositoryScript,
    ScriptExecution,
)
from app.services.agent_job_dispatcher import (
    dispatch_agent_cancel_if_connected,
    dispatch_agent_job_best_effort,
)
from app.services.operations.backup_facade import backup_job_link_columns
from app.services.repository_executor import (
    SCRIPT_AGENT_JOB_TYPE,
    TERMINAL_AGENT_STATUSES,
    queue_agent_script_job,
    wait_for_agent_script_job,
)
from app.services.script_library_executor import (
    HOOK_TYPES,
    RESTORE_HOOK_TYPES,
    hook_timeout,
    inline_hook_script,
)
from app.services.template_service import get_system_variables, status_env_key
from app.utils.http_detail import detail_text

logger = structlog.get_logger()

# The post-backup status a skipped backup hands its hooks: only those that
# run "always" match it.
SKIPPED = "skipped"


@dataclass
class AgentHookResult:
    executed: int = 0
    failed: int = 0
    # the pre-backup hook whose failure asks to skip the backup
    skip_script: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    # the messages of the hooks counted in `failed`
    failures: list[str] = field(default_factory=list)
    # an error stopped the hooks before each of them had its turn
    aborted: bool = False

    @property
    def success(self) -> bool:
        return self.failed == 0


def unrunnable_repository_scripts(db: Session, repository: Repository) -> list[str]:
    """The hooks of an agent repository its agent cannot run: the inline
    shell scripts and the enabled server library assignments."""
    names = [
        f"{hook_type} inline script"
        for hook_type in HOOK_TYPES
        if (inline_hook_script(repository, hook_type) or "").strip()
    ]
    library = (
        db.query(RepositoryScript)
        .options(joinedload(RepositoryScript.script))
        .filter(
            RepositoryScript.repository_id == repository.id,
            RepositoryScript.enabled == True,  # noqa: E712
            RepositoryScript.script_id.isnot(None),
        )
        .order_by(RepositoryScript.hook_type.desc(), RepositoryScript.execution_order)
        .all()
    )
    names.extend(
        f"{rs.hook_type} library script '{rs.script.name if rs.script else rs.script_id}'"
        for rs in library
    )
    return names


def agent_hooks(
    db: Session,
    repository: Repository,
    hook_type: str,
    backup_result: Optional[str] = None,
) -> list[RepositoryScript]:
    """The enabled agent hooks of `hook_type` in order; post-backup ones only
    when their run_on condition matches `backup_result`."""
    hooks = (
        db.query(RepositoryScript)
        .filter(
            RepositoryScript.repository_id == repository.id,
            RepositoryScript.hook_type == hook_type,
            RepositoryScript.enabled == True,  # noqa: E712
            RepositoryScript.agent_script_name.isnot(None),
        )
        .order_by(RepositoryScript.execution_order, RepositoryScript.id)
        .all()
    )
    if hook_type.startswith("post-"):
        hooks = [
            rs
            for rs in hooks
            if (rs.custom_run_on or "always") in ("always", backup_result)
        ]
    return hooks


@dataclass(frozen=True)
class HookResume:
    """What bounds the hooks of an operation taken up after a server
    restart. Records older than `since` belong to an earlier attempt of the
    operation (one the admission deferred after its hooks ran), not to this
    one. A hook without a record that was assigned after `assigned_by`, the
    operation's end, was never due for it; nor is any hook without a record
    once the operation's task got past its hooks (`ended`)."""

    since: Optional[datetime] = None
    assigned_by: Optional[datetime] = None
    ended: bool = False
    selected_hooks: Optional[list[dict]] = None


class LegacyHookOwnerAmbiguous(RuntimeError):
    """A pre-ID hook record cannot safely authorize replay of an assignment."""


def hooks_on_record(
    db: Session, operation_id: int, hook_type: str, since: Optional[datetime] = None
) -> list[ScriptExecution]:
    """The records the agent hooks of `hook_type` left for this operation, in
    the order they started."""
    query = db.query(ScriptExecution).filter(
        ScriptExecution.operation_id == operation_id,
        ScriptExecution.hook_type == hook_type,
        ScriptExecution.agent_script_name.isnot(None),
    )
    if since is not None:
        query = query.filter(ScriptExecution.started_at >= since)
    return query.order_by(ScriptExecution.id).all()


def _hooks_with_records(
    db: Session,
    hooks: list[RepositoryScript],
    *,
    operation_id: int,
    hook_type: str,
    resume: HookResume,
    backup_result: Optional[str],
) -> list[tuple[RepositoryScript, Optional[ScriptExecution]]]:
    """Each of `hooks` that counts for the resumed operation, with the
    record it left. The records of a script name go to its assignments in
    order, so a script assigned twice needs two of them."""
    records = hooks_on_record(db, operation_id, hook_type, resume.since)
    unmatched = list(records)
    selected_names = {rs.agent_script_name for rs in hooks}
    enabled_selected_ids: Optional[set[int]] = None
    if resume.selected_hooks is not None and hooks:
        enabled_selected_ids = {
            row.id
            for row in db.query(RepositoryScript.id)
            .filter(
                RepositoryScript.id.in_([rs.id for rs in hooks]),
                RepositoryScript.repository_id == hooks[0].repository_id,
                RepositoryScript.hook_type == hook_type,
                RepositoryScript.enabled == True,  # noqa: E712
            )
            .all()
        }
    # Older execution rows have no assignment id. Account for assignments
    # disabled since the run, so their earlier same-name records do not get
    # handed to a later enabled assignment. Where history cannot distinguish
    # two identical assignments, their original order is the best evidence.
    legacy_owner: dict[int, int] = {}
    if hooks and any(record.repository_script_id is None for record in records):
        assignments = (
            db.query(RepositoryScript)
            .filter(
                RepositoryScript.repository_id == hooks[0].repository_id,
                RepositoryScript.hook_type == hook_type,
                RepositoryScript.agent_script_name.isnot(None),
            )
            .order_by(RepositoryScript.execution_order, RepositoryScript.id)
            .all()
        )
        used = {
            r.repository_script_id
            for r in records
            if r.repository_script_id is not None
        }
        for record in records:
            if (
                record.repository_script_id is not None
                or record.agent_script_name not in selected_names
            ):
                continue
            if hook_type == "post-restore" and not resume.ended:
                # The current assignment table cannot prove who owned a
                # pre-ID record: its original owner may have been deleted.
                # Crediting a surviving same-name assignment could skip its
                # hook, and replaying it could run the original hook twice.
                raise LegacyHookOwnerAmbiguous(
                    f"Ambiguous legacy {hook_type} hook owner for "
                    f"'{record.agent_script_name}' in operation {operation_id}; "
                    "manual review is required before replay."
                )
            candidates = [
                rs
                for rs in assignments
                if rs.id not in used
                and rs.agent_script_name == record.agent_script_name
                and (
                    not hook_type.startswith("post-")
                    or (rs.custom_run_on or "always") in ("always", backup_result)
                )
                and (
                    rs.created_at is None
                    or rs.created_at <= record.started_at + timedelta(seconds=1)
                )
            ]
            if (
                len(candidates) > 1
                and hook_type in RESTORE_HOOK_TYPES
                and not (hook_type == "post-restore" and resume.ended)
            ):
                raise LegacyHookOwnerAmbiguous(
                    f"Ambiguous legacy {hook_type} hook owner for "
                    f"'{record.agent_script_name}' in operation {operation_id}; "
                    "manual review is required before replay."
                )
            owner = candidates[0] if candidates else None
            if owner is not None:
                legacy_owner[record.id] = owner.id
                used.add(owner.id)
    matched = []
    for rs in hooks:
        # New records name their assignment. A same-name record belonging to
        # a disabled or deleted assignment must never satisfy this one.
        own = next((r for r in unmatched if r.repository_script_id == rs.id), None)
        if own is None:
            own = next(
                (
                    r
                    for r in unmatched
                    if r.repository_script_id is None
                    and legacy_owner.get(r.id) == rs.id
                ),
                None,
            )
        if not (
            resume.assigned_by is None
            or rs.created_at is None
            or rs.created_at <= resume.assigned_by
        ):
            # Assigned later. It counts only with a record of its own, which
            # the task left when it chose the hooks after that moment: it
            # takes no record of an earlier assignment and is not run anew.
            if own is not None and own.started_at >= rs.created_at:
                unmatched.remove(own)
                matched.append((rs, own))
            continue
        if own is not None:
            unmatched.remove(own)
            matched.append((rs, own))
        elif not resume.ended and (
            enabled_selected_ids is None or rs.id in enabled_selected_ids
        ):
            matched.append((rs, None))
    return matched


def _in_flight(db: Session, record: ScriptExecution) -> bool:
    """Whether the hook of this record is not done with: the record reads
    `running`, or an error on the server closed it without the outcome of
    its agent job, which goes on or has ended since with a return code the
    record never got."""
    if record.status == "running":
        return True
    if record.agent_job_id is None:
        return False
    agent_job = db.get(AgentJob, record.agent_job_id)
    if agent_job is None:
        return False
    if _server_reaped_in_flight(agent_job):
        return True
    if agent_job.status not in TERMINAL_AGENT_STATUSES:
        return True
    result = agent_job.result if isinstance(agent_job.result, dict) else {}
    return (
        record.status == "failed"
        and record.exit_code is None
        and result.get("return_code") is not None
    )


def _server_reaped_in_flight(job: AgentJob) -> bool:
    message = job.error_message or ""
    return (
        job.status == "failed"
        and message.startswith("Reaped by server:")
        and "never delivered" not in message
        and job.result is None
    )


def _deadline_passed(started_at: datetime, timeout_seconds: float) -> bool:
    # SQLite stores UTC without tzinfo; timestamp() would interpret it in
    # the server's local timezone instead.
    now = datetime.now(timezone.utc) if started_at.tzinfo else datetime.utcnow()
    return (now - started_at).total_seconds() >= timeout_seconds


def hooks_left_to_finish(
    db: Session,
    repository: Repository,
    *,
    operation_id: int,
    hook_type: str,
    backup_result: Optional[str],
    resume: HookResume,
) -> list[RepositoryScript]:
    """The hooks due for `backup_result` that have not ended for this
    operation: one still in flight (`_in_flight`), or one without a
    record."""
    return [
        rs
        for rs, record in _hooks_with_records(
            db,
            (
                _selected_hooks(resume.selected_hooks, repository, hook_type)
                if resume.selected_hooks is not None
                else agent_hooks(db, repository, hook_type, backup_result)
            ),
            operation_id=operation_id,
            hook_type=hook_type,
            resume=resume,
            backup_result=backup_result,
        )
        if record is None or _in_flight(db, record)
    ]


def recorded_agent_hook_jobs_left(
    db: Session,
    operation_id: int,
    hook_type: str,
    since: Optional[datetime] = None,
) -> bool:
    """Whether a recorded agent job still needs its outcome, enabled or not."""
    for execution in hooks_on_record(db, operation_id, hook_type, since):
        if not _in_flight(db, execution):
            continue
        if execution.agent_job_id is not None or _job_queued_without_link(
            db, execution, operation_id
        ):
            return True
    return False


def result_hooks_heard(
    db: Session, operation_id: int, hook_type: str, since: Optional[datetime] = None
) -> Optional[str]:
    """The result the hooks of `hook_type` already queued for this operation
    were told, from the first one's agent job; None when none was queued."""
    query = (
        db.query(AgentJob.payload)
        .join(ScriptExecution, ScriptExecution.agent_job_id == AgentJob.id)
        .filter(
            ScriptExecution.operation_id == operation_id,
            ScriptExecution.hook_type == hook_type,
        )
    )
    if since is not None:
        query = query.filter(ScriptExecution.started_at >= since)
    row = query.order_by(ScriptExecution.id).first()
    payload = row[0] if row else None
    env = payload.get("env") if isinstance(payload, dict) else None
    heard = env.get(status_env_key(hook_type)) if isinstance(env, dict) else None
    return heard if isinstance(heard, str) and heard else None


def _job_queued_without_link(
    db: Session, execution: ScriptExecution, operation_id: int
) -> Optional[AgentJob]:
    """The job of a record that reads `running` without a link, when it was
    queued all the same: a server from before the link and the job shared a
    commit could stop between the two. Found by what the job was given: the
    script, the operation and the hook type, and no record of its own."""
    linked = db.query(ScriptExecution.agent_job_id).filter(
        ScriptExecution.agent_job_id.isnot(None)
    )
    candidates = (
        db.query(AgentJob)
        .filter(
            AgentJob.job_type == SCRIPT_AGENT_JOB_TYPE,
            AgentJob.created_at >= execution.started_at,
            AgentJob.id.notin_(linked),
        )
        .order_by(AgentJob.id)
    )
    for job in candidates:
        payload = job.payload if isinstance(job.payload, dict) else {}
        script = payload.get("script")
        env = payload.get("env")
        if (
            isinstance(script, dict)
            and isinstance(env, dict)
            and script.get("name") == execution.agent_script_name
            and env.get("BORG_UI_JOB_ID") == str(operation_id)
            and env.get("BORG_UI_HOOK_TYPE") == execution.hook_type
        ):
            return job
    return None


def _recorded_outcome(execution: ScriptExecution) -> tuple[bool, Optional[str]]:
    """(hook_ok, message) of a hook that ended before a restart, as
    `_run_one` returned it then."""
    if execution.status == "completed":
        return True, None
    name = execution.agent_script_name
    message = (
        execution.error_message
        or f"Repository {execution.hook_type} agent script '{name}': {execution.status}"
    )
    return execution.status == "warning", message


def _policy(rs: RepositoryScript, repository: Repository, hook_type: str) -> dict:
    return {
        "continue_on_error": rs.continue_on_error,
        "skip_on_failure": rs.skip_on_failure,
        "timeout": float(rs.custom_timeout or hook_timeout(repository, hook_type)),
    }


def _selected_hooks(
    selected: list[dict], repository: Repository, hook_type: str
) -> list[RepositoryScript]:
    """Rebuild the post-hook selection made before the first server crash."""
    hooks = []
    for item in selected:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        rs = RepositoryScript(
            id=item["id"],
            repository_id=repository.id,
            hook_type=hook_type,
            agent_script_name=item.get("name"),
            continue_on_error=item.get("continue_on_error"),
            skip_on_failure=item.get("skip_on_failure", False),
            custom_timeout=item.get("timeout"),
        )
        hooks.append(rs)
    return hooks


def _hook_env(
    repository: Repository,
    *,
    operation_id: int,
    hook_type: str,
    backup_result: Optional[str],
    extra_env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    env = get_system_variables(
        repository_id=repository.id,
        repository_name=repository.name,
        repository_path=repository.path,
        backup_status=backup_result,
        hook_type=hook_type,
        job_id=operation_id,
    )
    env.update(extra_env or {})
    return {key: str(value) for key, value in env.items() if value is not None}


async def wait_for_recovered_agent_script_job(
    db: Session,
    agent_job_id: int,
    *,
    timeout_seconds: float,
    started_at: datetime,
    is_cancelled: Optional[Callable[[], bool]] = None,
    poll_interval_seconds: float = 0.5,
    cancel_retry_seconds: float = 5.0,
) -> dict:
    """Settle a restore hook only when it cannot still run on the agent.

    An undelivered job can be canceled locally. A delivered job stays active
    until its agent reports, even after its deadline or the server reaper.
    Reconnecting agents resend the cancel for cancel_requested jobs.
    """
    next_cancel_at = 0.0
    while True:
        db.expire_all()
        job = db.get(AgentJob, agent_job_id)
        if job is None:
            return {"status": "failed", "result": {}, "error_message": "job not found"}
        if _server_reaped_in_flight(job):
            changed = (
                db.query(AgentJob)
                .filter(
                    AgentJob.id == job.id,
                    AgentJob.status == "failed",
                    AgentJob.error_message == job.error_message,
                    AgentJob.result.is_(None),
                )
                .update(
                    {AgentJob.status: "cancel_requested", AgentJob.completed_at: None},
                    synchronize_session=False,
                )
            )
            if changed:
                db.commit()
            else:
                db.rollback()
            continue
        if job.status in TERMINAL_AGENT_STATUSES:
            return {
                "status": job.status,
                "result": job.result or {},
                "error_message": job.error_message,
            }
        if _deadline_passed(started_at, timeout_seconds) or (
            is_cancelled and is_cancelled()
        ):
            if job.status == "queued":
                changed = (
                    db.query(AgentJob)
                    .filter(AgentJob.id == job.id, AgentJob.status == "queued")
                    .update(
                        {
                            AgentJob.status: "canceled",
                            AgentJob.error_message: "agent script timed out before delivery",
                            AgentJob.completed_at: datetime.utcnow(),
                        },
                        synchronize_session=False,
                    )
                )
                if changed:
                    db.commit()
                else:
                    db.rollback()
                continue
            if job.status in ("claimed", "running"):
                changed = (
                    db.query(AgentJob)
                    .filter(AgentJob.id == job.id, AgentJob.status == job.status)
                    .update(
                        {AgentJob.status: "cancel_requested"}, synchronize_session=False
                    )
                )
                if changed:
                    db.commit()
                else:
                    db.rollback()
                continue
            if job.status == "cancel_requested" and time.monotonic() >= next_cancel_at:
                await dispatch_agent_cancel_if_connected(job)
                next_cancel_at = time.monotonic() + cancel_retry_seconds
        db.rollback()
        await asyncio.sleep(poll_interval_seconds)


async def _run_one(
    db: Session,
    repository: Repository,
    agent: Optional[AgentMachine],
    rs: RepositoryScript,
    *,
    operation_id: int,
    hook_type: str,
    backup_result: Optional[str],
    is_cancelled: Optional[Callable[[], bool]],
    extra_env: Optional[dict[str, str]] = None,
    execution: Optional[ScriptExecution] = None,
) -> tuple[bool, Optional[str]]:
    """Run one agent hook and record it; (hook_ok, message).

    `execution` is the record of a hook a server restart found in flight:
    with an agent job, the hook was queued and that job is waited on, never
    a second one, and its outcome is what the record says in the end;
    without, it never was and runs now, on the same record."""
    from app.services.backup_plan_execution_service import (
        _classify_agent_script_outcome,
    )

    name = rs.agent_script_name
    if execution is None:
        execution = ScriptExecution(
            script_id=None,
            agent_script_name=name,
            repository_script_id=rs.id,
            hook_policy=_policy(rs, repository, hook_type),
            repository_id=repository.id,
            **backup_job_link_columns(db, operation_id),
            hook_type=hook_type,
            status="running",
            started_at=datetime.utcnow(),
            triggered_by="restore" if hook_type in RESTORE_HOOK_TYPES else "backup",
        )
        db.add(execution)
        db.commit()
    elif execution.agent_job_id is None:
        earlier = _job_queued_without_link(db, execution, operation_id)
        if earlier is not None:
            execution.agent_job_id = earlier.id
        else:
            execution.started_at = datetime.utcnow()
        db.commit()
    started_at = execution.started_at or datetime.utcnow()

    def _finish(status_value, message, rc=None, stdout=None, stderr=None):
        execution.status = status_value
        execution.completed_at = datetime.utcnow()
        execution.execution_time = (execution.completed_at - started_at).total_seconds()
        execution.exit_code = rc
        execution.stdout = stdout
        execution.stderr = stderr
        execution.error_message = message
        db.commit()

    queued = execution.agent_job_id is not None
    restore_job = hook_type in RESTORE_HOOK_TYPES
    policy = execution.hook_policy or _policy(rs, repository, hook_type)
    timeout = float(policy["timeout"])
    if queued and not restore_job:
        # Backup hook recovery retains its original timeout behavior.
        timeout = max(0.0, timeout - (datetime.utcnow() - started_at).total_seconds())
    waiting_since = time.monotonic()
    if agent is None and not queued:
        message = f"Repository {hook_type} agent script '{name}': agent not found"
        _finish("failed", message)
        return False, message
    try:
        if queued:
            agent_job = db.get(AgentJob, execution.agent_job_id)
        else:
            try:
                queue_options = {}
                if restore_job:
                    restore_started_at = (
                        started_at.replace(tzinfo=timezone.utc)
                        if started_at.tzinfo is None
                        else started_at
                    )
                    queue_options["restore_hook_deadline"] = (
                        restore_started_at + timedelta(seconds=timeout)
                    )
                # The record gets its link in the commit that queues the
                # job, so a restart finds both or neither. The log endpoint
                # streams the agent's output through the link.
                agent_job = queue_agent_script_job(
                    db,
                    agent,
                    script_name=name,
                    env=_hook_env(
                        repository,
                        operation_id=operation_id,
                        hook_type=hook_type,
                        backup_result=backup_result,
                        extra_env=extra_env,
                    ),
                    execution=execution,
                    **queue_options,
                )
            except HTTPException as exc:
                reason = detail_text(exc.detail) or "agent cannot run scripts"
                message = f"Repository {hook_type} agent script '{name}': {reason}"
                _finish("failed", message)
                return False, message
        if agent_job is not None and (
            (not restore_job and timeout > 0)
            or (
                restore_job
                and not (
                    agent_job.status == "queued"
                    and _deadline_passed(started_at, timeout)
                )
            )
        ):
            # A queued job may still be dispatched before its deadline.
            # A queued job already past it is canceled without delivery by
            # the waiter below; an active job waits for an agent report.
            await dispatch_agent_job_best_effort(db, agent_job)

        if restore_job:
            outcome = await wait_for_recovered_agent_script_job(
                db,
                execution.agent_job_id,
                timeout_seconds=timeout,
                started_at=started_at,
                is_cancelled=None if queued else is_cancelled,
            )
        else:
            outcome = await wait_for_agent_script_job(
                db,
                execution.agent_job_id,
                is_cancelled=is_cancelled,
                timeout_seconds=max(0.0, timeout - (time.monotonic() - waiting_since)),
            )
        result = outcome.get("result") or {}
        hook_ok, status_value, message = _classify_agent_script_outcome(
            outcome, hook_type=hook_type, script_name=name, scope="Repository"
        )
        logger.info(
            "Repository agent script finished",
            repository_id=repository.id,
            operation_id=operation_id,
            agent_script_name=name,
            hook_type=hook_type,
            status=status_value,
            return_code=result.get("return_code"),
        )
        _finish(
            status_value,
            message,
            result.get("return_code"),
            result.get("stdout"),
            result.get("stderr"),
        )
        return hook_ok, message
    except Exception as exc:
        db.rollback()
        if restore_job and execution.agent_job_id is not None:
            # A transient database or polling failure does not settle the
            # agent job. Recovery will retry this record before cleanup.
            raise
        # A non-recoverable hook failure closes its history record.
        _finish("failed", f"Repository {hook_type} agent script '{name}': {exc}")
        raise


async def run_agent_repository_hooks(
    db: Session,
    repository: Repository,
    *,
    operation_id: int,
    hook_type: str,
    backup_result: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    extra_env: Optional[dict[str, str]] = None,
    resume: Optional[HookResume] = None,
) -> AgentHookResult:
    """Run the repository's agent hooks of `hook_type` (`agent_hooks`).

    Like the server's library hooks, a failed hook does not stop the hooks
    after it: a pre-backup hook marked skip_on_failure asks to skip the
    backup, one with continue_on_error (the default) becomes a warning, any
    other counts as failed and the caller decides.

    `resume` finishes the hooks of an operation a server restart
    interrupted, from the records they left: a hook that ended counts with
    the outcome it had, one in flight on the agent is waited for (also one
    an error on the server closed while its job went on, so the next hook
    never starts beside it), and only one that was never queued runs. A
    restore job past its deadline requests cancellation, then waits for the
    agent's terminal report; a local timeout cannot prove its script stopped.
    Backup hooks keep their original remaining-time budget.
    """
    result = AgentHookResult()
    hooks = (
        _selected_hooks(resume.selected_hooks, repository, hook_type)
        if resume is not None and resume.selected_hooks is not None
        else agent_hooks(db, repository, hook_type, backup_result)
    )
    if not hooks:
        return result
    recorded: list[tuple[RepositoryScript, Optional[ScriptExecution]]] = (
        [(rs, None) for rs in hooks]
        if resume is None
        else _hooks_with_records(
            db,
            hooks,
            operation_id=operation_id,
            hook_type=hook_type,
            resume=resume,
            backup_result=backup_result,
        )
    )

    agent = (
        db.get(AgentMachine, repository.agent_machine_id)
        if repository.agent_machine_id
        else None
    )
    for rs, execution in recorded:
        if is_cancelled is not None and is_cancelled():
            break
        if execution is not None and not _in_flight(db, execution):
            hook_ok, message = _recorded_outcome(execution)
        else:
            hook_ok, message = await _run_one(
                db,
                repository,
                agent,
                rs,
                operation_id=operation_id,
                hook_type=hook_type,
                backup_result=backup_result,
                is_cancelled=is_cancelled,
                extra_env=extra_env,
                execution=execution,
            )
        result.executed += 1
        if hook_ok:
            # return code 1: the hook passed with a warning
            if message:
                result.warnings.append(message)
            continue
        policy = execution.hook_policy if execution is not None else None
        skip_on_failure = (policy or {}).get("skip_on_failure", rs.skip_on_failure)
        continue_on_error = (policy or {}).get(
            "continue_on_error", rs.continue_on_error
        )
        if hook_type == "pre-backup" and skip_on_failure:
            result.skip_script = rs.agent_script_name
            return result
        if continue_on_error is None or continue_on_error:
            result.warnings.append(message)
            continue
        result.failed += 1
        result.failures.append(message)
    return result


async def finish_recorded_agent_hook_jobs(
    db: Session,
    repository: Repository,
    *,
    operation_id: int,
    hook_type: str,
    since: Optional[datetime] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> None:
    """Settle jobs a hook already queued, even if its assignment was disabled.

    A resumed operation must not start its cleanup while a pre-hook's agent
    job can still change the same files or service. The ordinary hook runner
    reads today's enabled assignments, so settle linked records first; it
    then reads the finished records and applies the enabled hooks' policy.
    """
    while True:
        try:
            agent = (
                db.get(AgentMachine, repository.agent_machine_id)
                if repository.agent_machine_id
                else None
            )
            link_recorded_agent_hook_jobs(db, operation_id, hook_type, since)
            for execution in hooks_on_record(db, operation_id, hook_type, since):
                if not _in_flight(db, execution) or execution.agent_job_id is None:
                    continue
                assignment = RepositoryScript(
                    repository_id=repository.id,
                    hook_type=hook_type,
                    agent_script_name=execution.agent_script_name,
                )
                if not _in_flight(db, execution):
                    continue
                await _run_one(
                    db,
                    repository,
                    agent,
                    assignment,
                    operation_id=operation_id,
                    hook_type=hook_type,
                    backup_result=None,
                    is_cancelled=is_cancelled,
                    execution=execution,
                )
            return
        except Exception as exc:
            db.rollback()
            logger.warning(
                "Retrying agent restore hook outcome after transient error",
                operation_id=operation_id,
                error=str(exc),
            )
            await asyncio.sleep(0.5)
            db.expire_all()


def link_recorded_agent_hook_jobs(
    db: Session,
    operation_id: int,
    hook_type: str,
    since: Optional[datetime] = None,
) -> None:
    """Restore orphaned job links before inspecting a hook's chosen result."""
    for execution in hooks_on_record(db, operation_id, hook_type, since):
        if execution.agent_job_id is not None or not _in_flight(db, execution):
            continue
        earlier = _job_queued_without_link(db, execution, operation_id)
        if earlier is not None:
            execution.agent_job_id = earlier.id
            db.commit()
