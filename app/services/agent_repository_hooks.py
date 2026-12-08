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

import time
from dataclasses import dataclass, field
from datetime import datetime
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
from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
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
    # also count the records no enabled assignment answers for
    # (`_outcomes_no_longer_assigned`); the caller waited for their hooks
    count_unassigned: bool = False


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
) -> list[tuple[RepositoryScript, Optional[ScriptExecution]]]:
    """Each of `hooks` that counts for the resumed operation, with the
    record it left. The records of a script name go to its assignments in
    order, so a script assigned twice needs two of them."""
    by_name: dict[str, list[ScriptExecution]] = {}
    for record in hooks_on_record(db, operation_id, hook_type, resume.since):
        by_name.setdefault(record.agent_script_name, []).append(record)
    matched = []
    for rs in hooks:
        left = by_name.get(rs.agent_script_name, [])
        if not (
            resume.assigned_by is None
            or rs.created_at is None
            or rs.created_at <= resume.assigned_by
        ):
            # Assigned later. It counts only with a record of its own, which
            # the task left when it chose the hooks after that moment: it
            # takes no record of an earlier assignment and is not run anew.
            own = next((r for r in left if r.started_at >= rs.created_at), None)
            if own is not None:
                left.remove(own)
                matched.append((rs, own))
            continue
        if left:
            matched.append((rs, left.pop(0)))
        elif not resume.ended:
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
    if agent_job.status not in TERMINAL_AGENT_STATUSES:
        return True
    result = agent_job.result if isinstance(agent_job.result, dict) else {}
    return (
        record.status == "failed"
        and record.exit_code is None
        and result.get("return_code") is not None
    )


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
            agent_hooks(db, repository, hook_type, backup_result),
            operation_id=operation_id,
            hook_type=hook_type,
            resume=resume,
        )
        if record is None or _in_flight(db, record)
    ]


async def wait_for_hooks_in_flight(
    db: Session, repository: Repository, *, operation_id: int, hook_type: str
) -> None:
    """Wait out the `hook_type` hooks of this operation that a server restart
    found queued, each for what is left of its timeout, and close their
    records. Nothing is queued here: a hook that never reached its agent
    stays unrun. A record does not name its assignment, so the timeout is
    the longest one an assignment of the script has, enabled or not: no hook
    is given up on early."""
    assigned: dict[str, RepositoryScript] = {}
    for rs in db.query(RepositoryScript).filter(
        RepositoryScript.repository_id == repository.id,
        RepositoryScript.hook_type == hook_type,
        RepositoryScript.agent_script_name.isnot(None),
    ):
        longest = assigned.get(rs.agent_script_name)
        default = hook_timeout(repository, hook_type)
        if longest is None or (rs.custom_timeout or default) > (
            longest.custom_timeout or default
        ):
            assigned[rs.agent_script_name] = rs
    agent = (
        db.get(AgentMachine, repository.agent_machine_id)
        if repository.agent_machine_id
        else None
    )
    for record in hooks_on_record(db, operation_id, hook_type):
        if record.agent_job_id is None or not _in_flight(db, record):
            continue
        # a script no longer assigned has the repository's timeout
        rs = assigned.get(record.agent_script_name) or RepositoryScript(
            repository_id=repository.id,
            hook_type=hook_type,
            agent_script_name=record.agent_script_name,
        )
        await _run_one(
            db,
            repository,
            agent,
            rs,
            operation_id=operation_id,
            hook_type=hook_type,
            backup_result=None,
            is_cancelled=None,
            execution=record,
        )


def _outcomes_no_longer_assigned(
    db: Session,
    repository: Repository,
    answered: list[tuple[RepositoryScript, Optional[ScriptExecution]]],
    *,
    operation_id: int,
    hook_type: str,
    resume: HookResume,
) -> AgentHookResult:
    """What the hooks on record for a resumed operation came to that none
    of the `answered` assignments stands for: theirs was disabled or removed
    after they were queued. An assignment of the script still says whether
    a failure counts; without one it is a warning, the default."""
    taken = {record.id for _, record in answered if record is not None}
    strict = {
        rs.agent_script_name
        for rs in db.query(RepositoryScript).filter(
            RepositoryScript.repository_id == repository.id,
            RepositoryScript.hook_type == hook_type,
            RepositoryScript.continue_on_error == False,  # noqa: E712
        )
    }
    result = AgentHookResult()
    for record in hooks_on_record(db, operation_id, hook_type, resume.since):
        if record.id in taken:
            continue
        hook_ok, message = _recorded_outcome(record)
        result.executed += 1
        if not hook_ok and record.agent_script_name in strict:
            result.failed += 1
            result.failures.append(message)
        elif message:
            result.warnings.append(message)
    return result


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
    timeout = float(rs.custom_timeout or hook_timeout(repository, hook_type))
    if queued:
        # the time the hook has had on the agent counts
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
                )
            except HTTPException as exc:
                reason = detail_text(exc.detail) or "agent cannot run scripts"
                message = f"Repository {hook_type} agent script '{name}': {reason}"
                _finish("failed", message)
                return False, message
        if agent_job is not None and timeout > 0:
            # a job still queued goes to a connected agent now; one the
            # agent has taken is left as it is, and one whose time is up
            # is not sent any more
            await dispatch_agent_job_best_effort(db, agent_job)

        outcome = await wait_for_agent_script_job(
            db,
            execution.agent_job_id,
            is_cancelled=is_cancelled,
            # less what the dispatch took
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
        # an unexpected error still closes the record, so the history does
        # not show the hook running forever; the caller sees the error
        db.rollback()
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
    never starts beside it), and only one that was never queued runs. Its timeout is what is left of it.
    """
    result = AgentHookResult()
    hooks = agent_hooks(db, repository, hook_type, backup_result)
    if not hooks and not (resume is not None and resume.count_unassigned):
        return result
    recorded: list[tuple[RepositoryScript, Optional[ScriptExecution]]] = (
        [(rs, None) for rs in hooks]
        if resume is None
        else _hooks_with_records(
            db, hooks, operation_id=operation_id, hook_type=hook_type, resume=resume
        )
    )
    if resume is not None and resume.count_unassigned:
        # from the records as they are now, before a hook below adds its own
        result = _outcomes_no_longer_assigned(
            db,
            repository,
            recorded,
            operation_id=operation_id,
            hook_type=hook_type,
            resume=resume,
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
        if hook_type == "pre-backup" and rs.skip_on_failure:
            result.skip_script = rs.agent_script_name
            return result
        if rs.continue_on_error is None or rs.continue_on_error:
            result.warnings.append(message)
            continue
        result.failed += 1
        result.failures.append(message)
    return result
