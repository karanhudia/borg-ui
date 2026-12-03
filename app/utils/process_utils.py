"""
Utility functions for process management and orphan detection
"""

import json
import os
import subprocess
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Optional
import structlog
from datetime import datetime, timedelta
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, object_session
from app.config import settings
from app.core.borg_router import BorgRouter
from app.utils.borg_env import (
    cleanup_temp_key_file,
    effective_repository_remote_path,
    get_standard_ssh_opts,
)
from app.database.models import (
    AgentJob,
    BackupPlanRun,
    BackupPlanRunRepository,
    Operation,
    Repository,
    ScriptExecution,
)
from app.services.operations.backup_facade import (
    BackupJobFacade,
    backup_jobs_in_maintenance,
    backup_result_summary,
)
from app.services.operations.restore_facade import RestoreJobFacade
from app.utils.backup_maintenance import (
    COMPLETED_BACKUP_STATUSES,
    MAINTENANCE_STATUS_KIND,
    RUNNING_BACKUP_MAINTENANCE_FAILURES,
)
from app.utils.ssh_utils import (
    resolve_repo_ssh_key_file,
    resolve_repository_ssh_connection,
)

logger = structlog.get_logger()

ACTIVE_PLAN_RUN_STATUSES = {"pending", "running"}
SUCCESS_PLAN_REPOSITORY_STATUSES = {"completed", "completed_with_warnings"}
WARNING_PLAN_REPOSITORY_STATUSES = {"completed_with_warnings", "skipped"}
CONTAINER_RESTARTED_DURING_BACKUP = json.dumps(
    {"key": "backend.errors.service.containerRestartedDuringBackup"}
)
CONTAINER_RESTARTED_DURING_OPERATION = json.dumps(
    {"key": "backend.errors.service.containerRestartedDuringOperation"}
)
# On a run a restart interrupted after its pre-backup scripts ran, until its
# post-backup scripts ran after the restart without a failure (#1385).
POST_BACKUP_HOOKS_AFTER_RESTART = json.dumps(
    {"key": "backend.errors.service.postBackupHooksAfterRestart"}
)
# On a run cancelled after its pre-backup scripts ran, until its post-backup
# scripts ran without a failure.
POST_BACKUP_HOOKS_AFTER_CANCEL = json.dumps(
    {"key": "backend.errors.service.postBackupHooksAfterCancel"}
)
POST_BACKUP_HOOK_MARKERS = (
    POST_BACKUP_HOOKS_AFTER_RESTART,
    POST_BACKUP_HOOKS_AFTER_CANCEL,
)
# The script executions the pre-backup and the post-backup scripts of a plan
# run leave, each before it starts.
PRE_BACKUP_SCRIPT_HOOK_TYPES = ("pre-backup", "source-pre-backup")
POST_BACKUP_SCRIPT_HOOK_TYPES = ("post-backup", "source-post-backup")
# On a server backup a restart interrupted after its repository's
# pre-backup hooks ran, until its post-backup hooks ran after the restart
# without a failure (#1429).
BACKUP_POST_HOOKS_AFTER_RESTART = json.dumps(
    {"key": "backend.errors.service.backupPostHooksAfterRestart"}
)
# In a backup's params once its post-backup hooks after a restart ended
# without settling it: the line stays, and a later start does not report it
# again.
BACKUP_POST_HOOKS_REPORTED = "postHooksAfterRestartReported"
# The same line and the same flag on a server-side restore (#1646).
RESTORE_POST_HOOKS_AFTER_RESTART = json.dumps(
    {"key": "backend.errors.restore.postRestoreHooksAfterRestart"}
)
RESTORE_POST_HOOKS_REPORTED = BACKUP_POST_HOOKS_REPORTED


def backup_hook_result(status: Optional[str]) -> str:
    """The result a backup's post-backup hooks hear for its status."""
    return {"completed": "success", "completed_with_warnings": "warning"}.get(
        status or "", "failure"
    )


def _plan_repository_failed(status: Optional[str]) -> bool:
    return (
        status not in SUCCESS_PLAN_REPOSITORY_STATUSES
        and status not in WARNING_PLAN_REPOSITORY_STATUSES
    )


def _fail_backup_plan_child_after_restart(
    child: BackupPlanRunRepository, now: datetime, message: str
) -> None:
    child.status = "failed"
    child.completed_at = child.completed_at or now
    child.error_message = child.error_message or message


def _finalize_interrupted_backup_plan_run(
    run: BackupPlanRun, now: datetime, message: str
) -> None:
    statuses = [child.status for child in run.repositories]

    if not statuses:
        run.status = "failed"
        run.error_message = run.error_message or message
    else:
        has_success = any(
            status in SUCCESS_PLAN_REPOSITORY_STATUSES for status in statuses
        )
        has_cancelled = any(status == "cancelled" for status in statuses)
        has_failure = any(_plan_repository_failed(status) for status in statuses)
        has_warning = any(
            status in WARNING_PLAN_REPOSITORY_STATUSES for status in statuses
        )

        if has_cancelled and not has_success:
            run.status = "cancelled"
        elif has_success and (has_failure or has_cancelled):
            run.status = "partial"
        elif has_failure:
            run.status = "failed"
        elif has_warning:
            run.status = "completed_with_warnings"
        else:
            run.status = "completed"

        if run.status in {"failed", "partial"}:
            run.error_message = run.error_message or message

    run.completed_at = run.completed_at or now


def pre_backup_scripts_started(db: Session, run_id: int) -> bool:
    """Whether a pre-backup script of the run started, from the script
    execution each records before it starts."""
    return (
        db.query(ScriptExecution.id)
        .filter(
            ScriptExecution.backup_plan_run_id == run_id,
            ScriptExecution.hook_type.in_(PRE_BACKUP_SCRIPT_HOOK_TYPES),
        )
        .first()
        is not None
    )


def _post_backup_scripts_after_restart(db: Session, run_id: int) -> Optional[str]:
    """What the restart left of the run's post-backup scripts, from the
    script executions each leaves before it starts: "pending" when a
    pre-backup script started and no post-backup script did, "interrupted"
    when a post-backup script started on a run the restart found active,
    since which of them still had to run is unknown, else None."""
    hook_types = {
        hook_type
        for (hook_type,) in db.query(ScriptExecution.hook_type)
        .filter(ScriptExecution.backup_plan_run_id == run_id)
        .distinct()
    }
    if hook_types & set(POST_BACKUP_SCRIPT_HOOK_TYPES):
        return "interrupted"
    if hook_types & set(PRE_BACKUP_SCRIPT_HOOK_TYPES):
        return "pending"
    return None


def _post_backup_scripts_still_pending(
    db: Session,
    live_plan_run_ids: Collection[int],
    plan_id: Optional[int] = None,
) -> list[int]:
    """Finished runs, of every plan or of `plan_id`, that still say their
    post-backup scripts are to run, after a restart or a cancel, and none of
    them started: the restart came before they did. A run whose plan is gone
    has none to run."""
    query = db.query(BackupPlanRun.id)
    if plan_id is not None:
        query = query.filter(BackupPlanRun.backup_plan_id == plan_id)
    query = query.filter(
        BackupPlanRun.status.notin_(ACTIVE_PLAN_RUN_STATUSES),
        BackupPlanRun.backup_plan_id.isnot(None),
        or_(
            *(
                BackupPlanRun.error_message.contains(marker)
                for marker in POST_BACKUP_HOOK_MARKERS
            )
        ),
    )
    if live_plan_run_ids:
        query = query.filter(BackupPlanRun.id.notin_(live_plan_run_ids))
    return [
        run_id
        for (run_id,) in query.order_by(BackupPlanRun.id)
        if _post_backup_scripts_after_restart(db, run_id) == "pending"
    ]


def _backup_post_hooks_state(
    db: Session,
    operation_id: int,
    pre_hook: str = "pre-backup",
    post_hook: str = "post-backup",
) -> Optional[str]:
    """What a restart left of the post-backup hooks of a server backup, from
    the script executions its repository's hooks leave, each before it
    starts: "pending" when a pre-backup hook started and no post-backup hook
    did, "interrupted" when a post-backup hook started, since which of them
    still had to run is unknown, else None. Agent hooks run on the agent and
    are not looked at. The same for a restore, with its hook types."""
    hook_types = {
        hook_type
        for (hook_type,) in db.query(ScriptExecution.hook_type)
        .filter(
            ScriptExecution.operation_id == operation_id,
            ScriptExecution.agent_script_name.is_(None),
        )
        .distinct()
    }
    if post_hook in hook_types:
        return "interrupted"
    if pre_hook in hook_types:
        return "pending"
    return None


def backup_post_hooks_settled(
    db: Session, operation: Operation, hook_type: str = "post-backup"
) -> bool:
    """Whether every library post-backup hook the backup's result makes due
    ran to a success: then the restart came after them. An inline script
    leaves no record, so a repository without library post-backup hooks is
    never settled this way. The same for a restore's post-restore hooks."""
    from app.database.models import RepositoryScript
    from app.services.script_library_executor import ScriptLibraryExecutor

    if operation.repository_id is None:
        return False
    configured = (
        db.query(RepositoryScript)
        .filter(
            RepositoryScript.repository_id == operation.repository_id,
            RepositoryScript.hook_type == hook_type,
            RepositoryScript.enabled == True,  # noqa: E712
            RepositoryScript.script_id.isnot(None),
        )
        .all()
    )
    if not configured:
        return False
    result = backup_hook_result(operation.status)
    should_run = ScriptLibraryExecutor(db)._should_run_script
    due = {
        rs.script_id
        for rs in configured
        if should_run(rs.custom_run_on or rs.script.run_on, result)
    }
    succeeded = {
        script_id
        for (script_id,) in db.query(ScriptExecution.script_id).filter(
            ScriptExecution.operation_id == operation.id,
            ScriptExecution.hook_type == hook_type,
            ScriptExecution.status == "completed",
        )
    }
    return due <= succeeded


def _latest_started_backups(db: Session):
    """Each repository's latest backup that started. A later one's own hooks
    ran since, so what an earlier one's pre-backup hooks did is not that
    one's to undo any more."""
    latest = (
        db.query(func.max(Operation.id))
        .filter(
            Operation.kind == "backup",
            Operation.repository_id.isnot(None),
            Operation.started_at.isnot(None),
        )
        .group_by(Operation.repository_id)
    )
    return db.query(Operation).filter(Operation.id.in_(latest.scalar_subquery()))


def backup_post_hooks_after_restart(
    db: Session,
) -> list[tuple[int, Optional[int], str]]:
    """The server backups whose post-backup hooks a restart left unrun
    (#1429), as (operation id, repository id, state), state as in
    `_backup_post_hooks_state`. Called before the runner's own recovery:

    - a backup still `running` is one the restart interrupted (the runner
      fails it right after this);
    - a completed backup writes its outcome before its archive statistics
      and its post-backup hooks; one whose task never reached its end has
      no `result`, which the runner writes after it. Only the repository's
      latest backup that started is looked at;
    - a backup a restart caught after an earlier one is found again from
      its message, until a recovery reported it: one whose post-backup
      hooks had not started runs them, one whose hooks a second restart
      interrupted is reported.

    Each one found is marked in the same commit, so a restart before its
    post-backup hooks start finds it again."""
    return _post_hooks_after_restart(
        db,
        kind="backup",
        marker=BACKUP_POST_HOOKS_AFTER_RESTART,
        hooks=("pre-backup", "post-backup"),
        result_summary=lambda operation: backup_result_summary(
            BackupJobFacade(db, operation)
        ),
        unended=_latest_started_backups(db).filter(
            Operation.status.in_(("completed", "completed_with_warnings"))
        ),
        # `result` is JSON: a row the runner never wrote it on may hold SQL
        # NULL or JSON null, so it is read rather than filtered on
        ended=lambda operation: operation.result is not None,
    )


def restore_result_summary(db: Session, operation: Operation) -> dict:
    """The `result` the runner writes on a completed restore, beside what
    the restore itself kept there."""
    job = RestoreJobFacade(db, operation)
    return {
        **(operation.result or {}),
        "nfiles": job.nfiles or 0,
        "restored_size": job.restored_size or 0,
    }


def restore_post_hooks_after_restart(
    db: Session,
) -> list[tuple[int, Optional[int], str]]:
    """The server-side restores whose post-restore hooks a restart left
    unrun (#1646), found and marked by the rules of
    `backup_post_hooks_after_restart`, with two differences. Restores of one
    repository run side by side, so every completed one that never reached
    its end is looked at, not the latest only. And a restore keeps entries
    of its own in `result` before its post-restore hooks, so the runner's
    write is told by the count it adds. A restore on a managed agent runs
    its hooks on the agent and is not looked at."""
    pre_hook_ran = db.query(ScriptExecution.operation_id).filter(
        ScriptExecution.hook_type == "pre-restore",
        ScriptExecution.agent_script_name.is_(None),
        ScriptExecution.operation_id.isnot(None),
    )
    return _post_hooks_after_restart(
        db,
        kind="restore",
        marker=RESTORE_POST_HOOKS_AFTER_RESTART,
        hooks=("pre-restore", "post-restore"),
        result_summary=lambda operation: restore_result_summary(db, operation),
        unended=db.query(Operation).filter(
            Operation.kind == "restore",
            Operation.status.in_(("completed", "completed_with_warnings")),
            Operation.id.in_(pre_hook_ran),
        ),
        ended=lambda operation: "nfiles" in (operation.result or {}),
    )


def _post_hooks_after_restart(
    db: Session,
    *,
    kind: str,
    marker: str,
    hooks: tuple[str, str],
    result_summary: Callable[[Operation], dict],
    unended,
    ended: Callable[[Operation], bool],
) -> list[tuple[int, Optional[int], str]]:
    """`unended` are the completed operations to look at, `ended` whether
    the runner's task reached the end of one."""
    found: list[tuple[int, Optional[int], str]] = []
    candidates = {
        operation.id: operation
        for operation in db.query(Operation).filter(
            Operation.kind == kind,
            or_(
                Operation.status == "running",
                Operation.error_message.contains(marker)
                & Operation.status.notin_(("queued", "running")),
            ),
        )
    }
    for operation in unended:
        # a row copied from the legacy table never had one
        legacy = "legacy_id" in (operation.params or {})
        if not ended(operation) and not legacy:
            candidates.setdefault(operation.id, operation)
    for _operation_id, operation in sorted(candidates.items()):
        marked = marker in (operation.error_message or "")
        if marked and (operation.params or {}).get(BACKUP_POST_HOOKS_REPORTED):
            continue
        state = _backup_post_hooks_state(db, operation.id, *hooks)
        if state is None:
            continue
        if state == "interrupted" and backup_post_hooks_settled(
            db, operation, hooks[1]
        ):
            # the restart came after its post hooks
            if operation.status in ("completed", "completed_with_warnings"):
                operation.result = result_summary(operation)
            if marked:
                # a recovery that ran them all and was cut off before it
                # could say so
                operation.error_message = (
                    "\n".join(
                        line
                        for line in operation.error_message.split("\n")
                        if line and line != marker
                    )
                    or None
                )
            continue
        if not marked:
            operation.error_message = "\n".join(
                filter(None, [operation.error_message, marker])
            )
        found.append((operation.id, operation.repository_id, state))
    db.commit()
    return found


def _mark_post_backup_scripts_unsettled(run: BackupPlanRun) -> None:
    """Say on a finished run that its post-backup scripts have not run to an
    end: what its pre-backup scripts stopped may still be stopped."""
    if run.status == "completed":
        run.status = "completed_with_warnings"
    run.error_message = "\n".join(
        [run.error_message or CONTAINER_RESTARTED_DURING_BACKUP]
        + [POST_BACKUP_HOOKS_AFTER_RESTART]
    )


def _cancel_queued_run_operations(
    db: Session, run: BackupPlanRun, now: datetime
) -> int:
    """Cancel the operations an interrupted run queued and never started.
    The run is finished, so they would run without it: its status would not
    follow them, and a backup of the run would hold its repository against
    the plan's next run. Follow-ups of its finished work refresh the
    repository, not the run, and still run."""
    return (
        db.query(Operation)
        .filter(
            Operation.backup_plan_run_id == run.id,
            Operation.status == "queued",
            Operation.trigger == "plan",
        )
        .update(
            {
                Operation.status: "cancelled",
                Operation.error_message: func.coalesce(
                    Operation.error_message, CONTAINER_RESTARTED_DURING_BACKUP
                ),
                Operation.completed_at: now,
            },
            synchronize_session=False,
        )
    )


def _agent_kept_backup_running(db: Session, child: BackupPlanRunRepository) -> bool:
    """Whether the repository's backup is one its agent kept running through
    the restart, so that the repository's part of the run is not over.

    Either it still runs: the runner's recovery keeps that operation and
    waits on the agent job again. Or the agent's report has ended it since,
    in a process that had not recovered yet, with no task behind it: the
    row then carries the agent's verdict but not the `result` the runner
    writes last, and the run has not seen it through (its maintenance, the
    repository's status). A backup that has its result ended before the
    restart; what the restart interrupted then was the run's maintenance."""
    from app.services.job_admission import ACTIVE_AGENT_STATUSES
    from app.services.repository_executor import (
        TERMINAL_AGENT_STATUSES,
        get_agent_job_for_backup,
    )

    if child.backup_operation_id is None:
        return False
    operation = db.get(Operation, child.backup_operation_id)
    if operation is None:
        return False
    agent_job = get_agent_job_for_backup(db, operation)
    if agent_job is None:
        return False
    if operation.status == "running":
        return agent_job.status in ACTIVE_AGENT_STATUSES
    return (
        operation.status != "queued"
        and operation.result is None
        and agent_job.status in TERMINAL_AGENT_STATUSES
    )


def _normalize_interrupted_backup_plan_runs(
    db: Session,
    now: datetime,
    interrupted_runs: Optional[list[BackupPlanRun]] = None,
    pending_post_hooks: Optional[list[int]] = None,
    agent_backups_running: Optional[list[int]] = None,
) -> int:
    """Finish active backup plan run rows that cannot resume after a restart,
    with the operations they queued and never started. The runs whose
    post-backup scripts are still to run are added to `pending_post_hooks`.

    A run with a backup its agent kept running is not finished here when the
    caller takes `agent_backups_running`: it is added to that list and stays
    active until those backups ended, with only the repositories that were
    not running on an agent failed."""
    if interrupted_runs is None:
        interrupted_runs = (
            db.query(BackupPlanRun)
            .filter(BackupPlanRun.status.in_(ACTIVE_PLAN_RUN_STATUSES))
            .all()
        )

    for run in interrupted_runs:
        kept = (
            [
                child.id
                for child in run.repositories
                if child.status in ACTIVE_PLAN_RUN_STATUSES
                and _agent_kept_backup_running(db, child)
            ]
            if agent_backups_running is not None
            else []
        )
        for child in run.repositories:
            if child.status in ACTIVE_PLAN_RUN_STATUSES and child.id not in kept:
                _fail_backup_plan_child_after_restart(
                    child, now, CONTAINER_RESTARTED_DURING_BACKUP
                )
        if kept:
            cancelled_operations = _cancel_queued_run_operations(db, run, now)
            agent_backups_running.append(run.id)
            logger.info(
                "Backup plan run left open after restart for its agent backups",
                backup_plan_run_id=run.id,
                backup_plan_id=run.backup_plan_id,
                agent_backups=len(kept),
                cancelled_operations=cancelled_operations,
            )
            continue

        _finalize_interrupted_backup_plan_run(
            run, now, CONTAINER_RESTARTED_DURING_BACKUP
        )
        # Post-backup scripts still to run run after the restart; one the
        # restart interrupted does not run twice, so the run says so.
        post_scripts = _post_backup_scripts_after_restart(db, run.id)
        if post_scripts is not None:
            _mark_post_backup_scripts_unsettled(run)
            if post_scripts == "pending" and pending_post_hooks is not None:
                pending_post_hooks.append(run.id)
        cancelled_operations = _cancel_queued_run_operations(db, run, now)

        logger.info(
            "Normalized interrupted backup plan run after restart",
            backup_plan_run_id=run.id,
            backup_plan_id=run.backup_plan_id,
            status=run.status,
            cancelled_operations=cancelled_operations,
        )

    return len(interrupted_runs)


def _has_running_check_child(db: Session, backup_job) -> bool:
    """True while a check operation is running on the backup's repository."""
    if backup_job.repository_id is None:
        return False
    return (
        db.query(Operation.id)
        .filter(
            Operation.kind == "check",
            Operation.status == "running",
            Operation.repository_id == backup_job.repository_id,
        )
        .first()
        is not None
    )


def _mark_backup_maintenance_failed(
    backup_job,
    previous_state: str,
    now: datetime,
) -> None:
    backup_job.completed_at = backup_job.completed_at or now
    if backup_job.status not in COMPLETED_BACKUP_STATUSES:
        backup_job.status = "failed"
        backup_job.error_message = (
            backup_job.error_message or CONTAINER_RESTARTED_DURING_OPERATION
        )
    backup_job.maintenance_status = RUNNING_BACKUP_MAINTENANCE_FAILURES[previous_state]


def _mark_stale_backup_maintenance_failed(db: Session, now: datetime) -> int:
    """
    Normalize backup rows left in running maintenance states after a restart.

    This handles stale backup rows even when the corresponding maintenance
    child job row is already gone or no longer marked as running.
    """
    stale_backup_jobs = backup_jobs_in_maintenance(db)

    normalized_count = 0
    for backup_job in stale_backup_jobs:
        previous_state = backup_job.maintenance_status
        if previous_state == "running_check" and _has_running_check_child(
            db, backup_job
        ):
            continue

        _mark_backup_maintenance_failed(backup_job, previous_state, now)
        normalized_count += 1
        logger.info(
            "Normalized stale backup maintenance state after restart",
            backup_job_id=backup_job.id,
            repository=backup_job.repository,
            previous_maintenance_status=previous_state,
            new_maintenance_status=backup_job.maintenance_status,
        )

    return normalized_count


# A backup row stuck in a running maintenance state for longer than this (with no
# live child job) is reconciled at runtime. Kept generous so genuinely-running
# maintenance whose child row is written a moment later is never killed; the
# liveness guard below is the primary protection.
MAINTENANCE_RECONCILE_AFTER = timedelta(minutes=5)


def _has_running_maintenance_child(
    db: Session, backup_job, maintenance_status: str
) -> bool:
    """True if a maintenance child operation for this repo is still running.

    The child operation is created `running` for both server-side and
    agent-delegated maintenance, so it is a reliable liveness signal. An agent
    maintenance job names no backup, so we correlate by repository (mirroring
    _has_running_check_child).
    """
    kind = MAINTENANCE_STATUS_KIND.get(maintenance_status)
    if kind is None or backup_job.repository_id is None:
        return False
    return (
        db.query(Operation.id)
        .filter(
            Operation.repository_id == backup_job.repository_id,
            Operation.kind == kind,
            Operation.status == "running",
        )
        .first()
        is not None
    )


def _strip_tz(value: datetime) -> datetime:
    """Drop tzinfo so a possibly-aware DB value compares with naive utcnow()."""
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def reconcile_stale_backup_maintenance(
    db: Session,
    *,
    now: Optional[datetime] = None,
    reap_after: timedelta = MAINTENANCE_RECONCILE_AFTER,
) -> int:
    """Normalize backup rows stuck in a running maintenance state, at RUNTIME.

    ``_mark_stale_backup_maintenance_failed`` runs only at startup and assumes
    nothing is live. This runs periodically, so it must not kill genuinely
    running maintenance: it skips any row whose maintenance child job is still
    'running', and only reaps rows older than ``reap_after``.

    This closes the gap where an agent-delegated maintenance op fails without
    writing a terminal ``maintenance_status`` -- the child job reaper only fires
    on a 'running' child, and the agent-job reaper propagates via backup_job_id
    (which repository maintenance jobs do not carry). Returns the count reaped.
    """
    # Normalize to naive UTC so the age comparison holds even if a caller passes
    # a tz-aware `now` (DB datetimes are naive UTC).
    now = _strip_tz(now or datetime.utcnow())
    cutoff = now - reap_after

    stuck = backup_jobs_in_maintenance(db)

    reaped = 0
    for backup_job in stuck:
        state = backup_job.maintenance_status
        # 1) genuinely in-progress maintenance -> leave alone
        if _has_running_maintenance_child(db, backup_job, state):
            continue
        # 2) age guard (a backup has no updated_at; completed_at is set when the
        #    backup phase finished, i.e. before maintenance started)
        activity = backup_job.completed_at or backup_job.created_at
        if activity is not None and _strip_tz(activity) > cutoff:
            continue
        _mark_backup_maintenance_failed(backup_job, state, now)
        reaped += 1
        logger.info(
            "Reconciled stale backup maintenance state at runtime",
            backup_job_id=backup_job.id,
            repository=backup_job.repository,
            previous_maintenance_status=state,
            new_maintenance_status=backup_job.maintenance_status,
        )

    if reaped:
        db.commit()

    return reaped


# An agent maintenance job carries no operation link on the agent job row, so a
# maintenance operation is correlated to its agent job via the payload's
# maintenance_job {kind, id}.
_ACTIVE_AGENT_STATUSES = ("queued", "claimed", "cancel_requested", "running")


def active_agent_maintenance_jobs(db: Session) -> set[tuple[str, int]]:
    """The `(kind, id)` of every maintenance operation a live agent job is
    carrying, read once so a reap pass can check many rows against it.
    `operations` is the only id space left, so the payload's `table` marker
    is not consulted: a payload written before the collapse names an id from
    a table that is gone, which cannot be mapped to the operation the copy
    became, and counting it as-is at worst keeps another row of the same kind
    alive for one pass rather than reaping a live one."""
    active = (
        db.query(AgentJob.payload)
        .filter(
            AgentJob.job_type == "repository",
            AgentJob.status.in_(_ACTIVE_AGENT_STATUSES),
        )
        .all()
    )
    refs: set[tuple[str, int]] = set()
    for (payload,) in active:
        operation = payload.get("operation") if isinstance(payload, dict) else None
        maintenance_job = (
            operation.get("maintenance_job") if isinstance(operation, dict) else None
        )
        if not isinstance(maintenance_job, dict):
            continue
        kind, job_id = maintenance_job.get("kind"), maintenance_job.get("id")
        if not kind or job_id is None:
            continue
        try:
            # The payload is JSON, so the id can arrive as a string; it has to
            # match `Operation.id` or a live operation reads as orphaned.
            refs.add((str(kind), int(job_id)))
        except (TypeError, ValueError):
            continue
    return refs


def has_active_agent_job_for(
    db: Session, maintenance_kind: str, maintenance_operation_id: int
) -> bool:
    """True if a live agent job is carrying this maintenance operation."""
    return (
        maintenance_kind,
        maintenance_operation_id,
    ) in active_agent_maintenance_jobs(db)


def reconcile_orphaned_maintenance_operations(
    db: Session,
    *,
    now: Optional[datetime] = None,
    reap_after: timedelta = MAINTENANCE_RECONCILE_AFTER,
    reaped_operation_ids: Optional[list[int]] = None,
) -> int:
    """Fail `running` maintenance operations of agent-executed repositories
    that no agent job is working on.

    A caller that runs maintenance inline (post-backup prune, compact, check)
    creates the operation `running` and hands it to the agent; when the agent
    job is refused or lost, only that caller could close the row. If it does
    not, the operation counts as active write work and every backup of the
    repository is refused until a restart. Startup recovery applies this
    rule to every row; at runtime it is safe only where liveness is provable,
    which is the agent case: the agent job carries the operation's id, so a
    `running` operation with no live agent job has nothing behind it. The
    executor is read from the row (`execution_mode`, recorded when the
    inline operation was created), not from the repository's current
    setting. A server-side operation is left alone: the Borg process runs
    in this process, a prune records no pid, and the runner's own tasks
    carry no marker on the row. The age guard covers the moment between
    creating the row and queueing its agent job. The ids of the rows it
    failed are appended to `reaped_operation_ids` (when given) so the caller,
    which runs this in a worker thread, can broadcast the change from the
    event loop.
    """
    from app.services.operations.job_facade import MAINTENANCE_KINDS
    from app.services.operations.runner import operation_runner

    now = _strip_tz(now or datetime.utcnow())
    cutoff = now - reap_after

    candidates = (
        db.query(
            Operation.id,
            Operation.kind,
            Operation.repository_id,
            Operation.started_at,
            Operation.created_at,
        )
        .filter(
            Operation.kind.in_(MAINTENANCE_KINDS),
            Operation.status == "running",
            Operation.execution_mode == "agent",
            Operation.process_pid.is_(None),
        )
        .all()
    )
    if not candidates:
        return 0
    live = active_agent_maintenance_jobs(db)
    reaped = 0
    for operation_id, kind, repository_id, started_at, created_at in candidates:
        started = started_at or created_at
        if started is not None and _strip_tz(started) > cutoff:
            continue  # its agent job may be queued a moment later
        if operation_id in operation_runner.running_tasks:
            continue  # the runner is executing it in this process
        if (kind, operation_id) in live:
            continue  # dispatched, the agent is on it
        # A guarded UPDATE: only a row that
        # is still `running` is touched, so a caller that closed it meanwhile
        # keeps its own terminal status. A locked database on one row must
        # not end the pass for the others.
        try:
            updated = (
                db.query(Operation)
                .filter(Operation.id == operation_id, Operation.status == "running")
                .update(
                    {
                        Operation.status: "failed",
                        Operation.error_message: func.coalesce(
                            Operation.error_message,
                            "orphaned: no agent job is working on this operation",
                        ),
                        Operation.completed_at: func.coalesce(
                            Operation.completed_at, now
                        ),
                    },
                    synchronize_session=False,
                )
            )
            if not updated:
                db.rollback()  # closed by its caller between the read and the update
                continue
            if has_active_agent_job_for(db, kind, operation_id):
                db.rollback()  # queued between the read and the update
                continue
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning(
                "Could not reap an orphaned maintenance operation",
                operation_id=operation_id,
                kind=kind,
                error=str(exc),
            )
            continue
        reaped += 1
        if reaped_operation_ids is not None:
            reaped_operation_ids.append(operation_id)
        logger.info(
            "Reaped orphaned running maintenance operation",
            operation_id=operation_id,
            kind=kind,
            repository_id=repository_id,
        )

    return reaped


def is_process_alive(pid: int, stored_start_time: int) -> bool:
    """
    Check if a process with given PID and start_time is still running

    Args:
        pid: Process ID to check
        stored_start_time: Start time in jiffies when process was created

    Returns:
        True if process is alive and matches stored start_time
        False if process is dead OR PID was reused by different process
    """
    if not pid or not stored_start_time:
        return False

    try:
        # Try to read /proc/[pid]/stat
        with open(f"/proc/{pid}/stat", "r") as f:
            stat_data = f.read()

        # Extract current start_time
        # Format: pid (comm) state ppid ... starttime (22nd field)
        fields = stat_data.split(")")[1].split()
        current_start_time = int(fields[19])

        # Compare with stored start_time
        if current_start_time == stored_start_time:
            # Same process! It's still alive
            return True
        else:
            # PID was reused by a different process
            logger.info(
                "PID reused by different process",
                pid=pid,
                stored_start_time=stored_start_time,
                current_start_time=current_start_time,
            )
            return False

    except FileNotFoundError:
        # /proc/[pid] doesn't exist - process is dead
        logger.info("Process not found in /proc", pid=pid)
        return False
    except Exception as e:
        logger.error("Error checking process", pid=pid, error=str(e))
        return False


def break_repository_lock(repository: Repository) -> bool:
    """
    Break the lock on a repository

    Args:
        repository: Repository model instance

    Returns:
        True if lock was successfully broken, False otherwise
    """
    temp_key_file = None
    try:
        try:
            db = object_session(repository)
        except Exception:
            db = None
        connection = resolve_repository_ssh_connection(repository, db) if db else None
        router = BorgRouter(repository)
        remote_path = effective_repository_remote_path(repository, db)
        cmd = router.build_break_lock_command(
            repository_path=repository.path,
            remote_path=remote_path,
        )

        # Set environment variables
        env = os.environ.copy()
        env.update(router.remote_path_env(remote_path))
        if repository.passphrase:
            env["BORG_PASSPHRASE"] = repository.passphrase

        # For remote repos, use the same resolved connection for the Borg
        # remote command and SSH identity, including legacy ssh:// URLs.
        if connection:
            temp_key_file = resolve_repo_ssh_key_file(repository, db)
            ssh_opts = get_standard_ssh_opts(
                include_key_path=temp_key_file, connection=connection, db=db
            )
            env["BORG_RSH"] = f"ssh {' '.join(ssh_opts)}"
        elif repository.connection_id:
            # The connection could not be resolved here, usually because the
            # repository arrived without a session. Its id is enough to load
            # the row and honour its pinned host key, which beats connecting
            # to a pinned host with verification turned down.
            ssh_opts = get_standard_ssh_opts(connection_id=repository.connection_id)
            env["BORG_RSH"] = f"ssh {' '.join(ssh_opts)}"

        router.prepare_env(env)

        # Execute break-lock command
        result = subprocess.run(
            cmd, env=env, capture_output=True, text=True, timeout=30
        )

        if result.returncode == 0:
            logger.info(
                "Successfully broke repository lock",
                repository_id=repository.id,
                repository_path=repository.path,
            )
            return True
        else:
            logger.error(
                "Failed to break repository lock",
                repository_id=repository.id,
                returncode=result.returncode,
                stderr=result.stderr,
            )
            return False

    except Exception as e:
        logger.error(
            "Error breaking repository lock", repository_id=repository.id, error=str(e)
        )
        return False
    finally:
        cleanup_temp_key_file(temp_key_file)


def _is_remote_repository(repository: Repository, db: Session) -> bool:
    """Return whether a repository may still have a live remote Borg process."""
    path = getattr(repository, "path", "") or ""
    repository_type = (getattr(repository, "repository_type", "") or "").lower()
    return bool(
        resolve_repository_ssh_connection(repository, db)
        or getattr(repository, "connection_id", None)
        or repository_type == "ssh"
        or path.startswith("ssh://")
    )


def cleanup_orphaned_jobs(
    db: Session,
    live_plan_run_ids: Collection[int] = (),
    *,
    hold_for_post_hooks: Optional[Callable[[list[int]], None]] = None,
    agent_backups_running: Optional[list[int]] = None,
) -> list[int]:
    """Normalise what a restart leaves behind that the operations runner's
    own recovery (spec 7.6) does not cover: backup rows still in a running
    maintenance state, and backup plan runs left active. `live_plan_run_ids`
    are plan runs this process is executing; they are not left behind. It is
    the set the process keeps, not a copy: a start in a worker thread adds to
    it while this runs.
    Returns the plan runs whose post-backup scripts are still to run (#1385).
    `hold_for_post_hooks` gets them before this returns, and before the
    commit that shows the interrupted ones finished, to keep their plans busy
    until those scripts are launched.
    `agent_backups_running`, when given, receives the runs left active
    because an agent kept one of their backups running; they are held the
    same way, for the caller to follow those backups to their end.
    """
    logger.info("Checking for orphaned jobs...")

    now = datetime.utcnow()
    stale_backup_jobs = _mark_stale_backup_maintenance_failed(db, now)
    # A run that a worker thread commits meanwhile counts as live before its
    # row shows: so the rows are read first, then who is live.
    active_backup_plan_runs = [
        run
        for run in db.query(BackupPlanRun)
        .filter(BackupPlanRun.status.in_(ACTIVE_PLAN_RUN_STATUSES))
        .all()
        if run.id not in live_plan_run_ids
    ]
    # a copy from here on: that thread adds to the set meanwhile
    live_plan_run_ids = tuple(live_plan_run_ids)
    logger.info(
        "Found interrupted work",
        stale_backup_maintenance_jobs=stale_backup_jobs,
        active_backup_plan_runs=len(active_backup_plan_runs),
    )

    pending_post_hooks = _post_backup_scripts_still_pending(db, live_plan_run_ids)
    if not stale_backup_jobs and not active_backup_plan_runs:
        logger.info("No orphaned jobs found")
        if hold_for_post_hooks is not None:
            hold_for_post_hooks(pending_post_hooks)
        return pending_post_hooks

    normalized_plan_runs = _normalize_interrupted_backup_plan_runs(
        db, now, active_backup_plan_runs, pending_post_hooks, agent_backups_running
    )
    if normalized_plan_runs:
        logger.info(
            "Cleaned up interrupted backup plan runs",
            count=normalized_plan_runs,
        )

    # A start in a worker thread may read between this commit and the launch
    # of the post-backup scripts.
    if hold_for_post_hooks is not None:
        hold_for_post_hooks(pending_post_hooks + (agent_backups_running or []))
    db.commit()
    logger.info("Orphaned job cleanup completed")
    return pending_post_hooks


def cleanup_orphaned_mounts():
    """
    Cleanup stale FUSE mounts on container startup

    This function detects and cleans up orphaned SSHFS and Borg mounts
    that may have been left behind from container restarts or crashes.

    Should be called during application startup.
    """
    logger.info("Checking for orphaned mounts...")

    try:
        managed_mount_base = Path(settings.data_dir) / "mounts"

        result = subprocess.run(["mount"], capture_output=True, text=True, timeout=5)

        if result.returncode != 0:
            logger.warning("Failed to list mounts", returncode=result.returncode)
            return

        orphaned_count = 0

        for line in result.stdout.split("\n"):
            parts = line.split()
            if len(parts) < 3 or "on" not in parts:
                continue

            try:
                on_index = parts.index("on")
                if on_index + 1 >= len(parts):
                    continue
                mount_point = parts[on_index + 1]
            except (ValueError, IndexError):
                continue

            is_temp_mount = (
                "sshfs_mount_" in mount_point or "borg_backup_root_" in mount_point
            )
            is_managed_mount = False
            try:
                is_managed_mount = (
                    Path(mount_point)
                    .resolve()
                    .is_relative_to(managed_mount_base.resolve())
                )
            except Exception:
                pass

            if not is_temp_mount and not is_managed_mount:
                continue

            logger.info("Found orphaned mount", mount_point=mount_point)
            orphaned_count += 1

            try:
                cleanup_result = subprocess.run(
                    ["fusermount", "-uz", mount_point],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

                if cleanup_result.returncode == 0:
                    logger.info(
                        "Successfully unmounted orphaned mount",
                        mount_point=mount_point,
                    )
                else:
                    logger.warning(
                        "Failed to unmount orphaned mount",
                        mount_point=mount_point,
                        stderr=cleanup_result.stderr,
                    )
            except subprocess.TimeoutExpired:
                logger.warning(
                    "Timeout unmounting orphaned mount",
                    mount_point=mount_point,
                )
            except FileNotFoundError:
                try:
                    cleanup_result = subprocess.run(
                        ["umount", "-f", mount_point],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if cleanup_result.returncode == 0:
                        logger.info(
                            "Successfully unmounted orphaned mount (umount)",
                            mount_point=mount_point,
                        )
                except Exception as e:
                    logger.warning(
                        "Failed to unmount with umount",
                        mount_point=mount_point,
                        error=str(e),
                    )
            except Exception as e:
                logger.error(
                    "Error unmounting orphaned mount",
                    mount_point=mount_point,
                    error=str(e),
                )

        if managed_mount_base.exists():
            for child in managed_mount_base.iterdir():
                if not child.is_dir():
                    continue
                try:
                    if any(child.iterdir()):
                        continue
                    child.rmdir()
                    logger.debug(
                        "Removed orphaned managed mount directory",
                        mount_point=str(child),
                    )
                except Exception as e:
                    logger.debug(
                        "Could not remove managed mount directory",
                        mount_point=str(child),
                        error=str(e),
                    )

        if orphaned_count > 0:
            logger.info(
                "Orphaned mount cleanup completed", cleaned_up_count=orphaned_count
            )
        else:
            logger.info("No orphaned mounts found")

    except subprocess.TimeoutExpired:
        logger.error("Timeout while listing mounts")
    except Exception as e:
        logger.error("Failed orphan mount cleanup", error=str(e))
