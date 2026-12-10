from __future__ import annotations

import asyncio
import json
import os
import shlex
import time
from types import SimpleNamespace
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import structlog
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, joinedload

from app.utils.ssh_host_validation import ssh_destination
from app.config import settings
from app.core.borg_major import is_borg2
from app.core.borg_router import BorgRouter
from app.core.security import decrypt_secret
from app.database.database import (
    SessionLocal,
    checkout_can_wait,
    run_off_loop,
    run_transaction_off_loop,
)
from app.database.models import (
    AgentJob,
    AgentMachine,
    BackupPlan,
    BackupPlanRepository,
    BackupPlanScript,
    BackupPlanRun,
    BackupPlanRunRetryLineage,
    BackupPlanRunRepository,
    Operation,
    Repository,
    Script,
    ScriptExecution,
    SSHConnection,
    SSHKey,
)
from app.services.operations.maintenance_start import (
    fail_inline_maintenance,
    failure_text,
    finish_inline_maintenance,
    start_inline_maintenance,
)
from app.services.self_backup import (
    clear_staging,
    run_self_backup_step,
    self_backup_paths,
    with_self_backup_paths,
)
from app.services.this_machine import (
    APP_STATE_EXCLUDES,
    THIS_MACHINE_ROLE,
    compact_due,
)
from app.services.backup_plan_policy import (
    BORG2_FEATURE,
    PLAN_REQUIRED_SKIP_REASON,
    evaluate_backup_plan_access,
    plan_required_message,
)
from app.services.backup_route_planner import (
    execution_mode_for_route,
    plan_repository_route,
)
from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
from app.services.agent_presence import (
    AGENT_OFFLINE_SKIP_REASON,
    agent_is_gone,
    agent_is_offline,
)
from app.services.job_admission import (
    OPERATION_BACKUP,
    PLAN_BACKUP_READ_WAIT_SECONDS,
    READ_WORK_CANCELLED,
    admit_repository_with_read_work_wait,
    lock_backup_plan_scope,
    refused_by_write_work,
)
from app.services.repository_executor import (
    TERMINAL_AGENT_STATUSES,
    get_agent_job_for_backup,
    is_agent_executor,
    queue_agent_script_job,
    wait_for_agent_script_job,
)
from app.services.upload_ratelimit_policies import resolve_scheduled_upload_ratelimit
from app.services.notification_service import notification_service
from app.services.restore_check_service import restore_check_service
from app.services.script_executor import execute_script
from app.services.template_service import get_system_variables
from app.utils.process_utils import (
    CONTAINER_RESTARTED_DURING_BACKUP,
    POST_BACKUP_HOOK_MARKERS,
    POST_BACKUP_HOOKS_AFTER_CANCEL,
    POST_BACKUP_HOOKS_AFTER_RESTART,
    PRE_BACKUP_SCRIPT_HOOK_TYPES,
    _mark_post_backup_scripts_unsettled,
    _post_backup_scripts_after_restart,
    _post_backup_scripts_still_pending,
    pre_backup_scripts_started,
)
from app.services.operations.backup_facade import (
    create_backup_operation,
    refresh_backup_job,
    resolve_backup_job,
    wait_out_backup_operation,
)
from app.services.operations.enqueue import wake_runner
from app.services.operations.series import plan_prune_match
from app.services.operations.events import broadcast_operation_updated
from app.services.operations.runner import REPOSITORY_BUSY_KEY, operation_runner
from app.services.operations.vocab import TERMINAL_STATUSES
from app.utils.archive_names import build_archive_name
from app.utils.http_detail import detail_text
from app.utils.script_params import SYSTEM_VARIABLE_PREFIX
from app.utils.ssh_host_keys import host_key_ssh_opts
from app.utils.ssh_utils import ssh_key_auth_args, write_ssh_key_to_tempfile
from app.utils.schedule_time import calculate_next_cron_run, to_utc_naive
from app.utils.source_locations import (
    decode_source_locations,
    plan_script_host_id,
    single_remote_connection_id,
)
from app.services.schedule_availability import (
    location_probe_targets,
    source_locations_available,
)

logger = structlog.get_logger()

ACTIVE_PLAN_RUN_STATUSES = {"pending", "running"}
TERMINAL_PLAN_RUN_STATUSES = {
    "completed",
    "completed_with_warnings",
    "partial",
    "failed",
    "cancelled",
}
# A repository row nothing may reopen: its run is over, or `cancel_run`
# closed it.
TERMINAL_PLAN_RUN_REPOSITORY_STATUSES = {
    "completed",
    "completed_with_warnings",
    "failed",
    "cancelled",
}
SUCCESS_BACKUP_STATUSES = {"completed", "completed_with_warnings"}
# The message on a repository a run skipped because its agent was away.
AGENT_OFFLINE_MESSAGE = "Skipped: agent offline; the backup was not started."
WARNING_BACKUP_STATUSES = {"completed_with_warnings", "skipped"}
CANCELLED_MESSAGE = '{"key": "backend.errors.backup.cancelledByUser"}'
# An agent's post-backup hook waits this long for the agent unless it sets a
# timeout of its own: an agent that is away must not hold the run, which no
# cancel ends while its post-backup hooks run (#1385).
POST_BACKUP_AGENT_HOOK_TIMEOUT_SECONDS = 3600
# How often the post-backup scripts after a restart look whether an agent
# backup the restart left running has ended.
AGENT_BACKUP_END_POLL_SECONDS = 5.0
RESTORE_CHECK_CANCEL_POLL_SECONDS = 2
# How often a plan's backup asks again for a repository that another plan
# run, or other write work, still holds (#1706).
REPOSITORY_TURN_POLL_SECONDS = 5.0
# What that wait returns when the run's pre-backup scripts stood it down
# meanwhile: no backup of the run may start any more.
REPOSITORY_WAIT_STOOD_DOWN = "stood_down"


class RunEndedBeforeStart(Exception):
    """The run reached a final status between its commit and its launch."""


@dataclass(frozen=True)
class PlanRunContext:
    plan_id: int
    plan_name: str
    source_type: str
    source_ssh_connection_id: Optional[int]
    source_directories: list[str]
    source_locations: list[dict[str, Any]]
    exclude_patterns: list[str]
    archive_name_template: str
    compression: str
    custom_flags: Optional[str]
    upload_ratelimit_kib: Optional[int]
    upload_ratelimit_schedule_policies: list[dict[str, Any]]
    repository_run_mode: str
    max_parallel_repositories: int
    failure_behavior: str
    pre_backup_script_id: Optional[int]
    post_backup_script_id: Optional[int]
    pre_backup_script_parameters: dict[str, Any]
    post_backup_script_parameters: dict[str, Any]
    script_hooks: list[dict[str, Any]]
    run_repository_scripts: bool
    run_prune_after: bool
    prune_scope_to_plan: bool
    run_compact_after: bool
    run_check_after: bool
    run_restore_check_after: bool
    check_max_duration: int
    check_extra_flags: Optional[str]
    prune_keep_hourly: int
    prune_keep_daily: int
    prune_keep_weekly: int
    prune_keep_monthly: int
    prune_keep_quarterly: int
    prune_keep_yearly: int
    prune_keep_within: Optional[str]
    repository_count: int
    timestamp: str
    date: str
    time_str: str
    unix_timestamp: str
    system_role: Optional[str] = None


@dataclass(frozen=True)
class RepositoryRunContext:
    repository_id: int
    repository_name: str
    execution_order: int
    compression: str
    custom_flags: Optional[str]
    upload_ratelimit_kib: Optional[int]
    failure_behavior: str


def _json_list(value: Optional[str]) -> list[str]:
    if not value:
        return []
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    return decoded if isinstance(decoded, list) else []


def _json_dict_list(value: Optional[str]) -> list[dict[str, Any]]:
    if not value:
        return []
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(decoded, list):
        return []
    return [item for item in decoded if isinstance(item, dict)]


def _is_failure(status: Optional[str]) -> bool:
    return (
        status not in SUCCESS_BACKUP_STATUSES and status not in WARNING_BACKUP_STATUSES
    )


def _is_success(status: Optional[str]) -> bool:
    return status in SUCCESS_BACKUP_STATUSES


def _database_source_location(
    source_locations: list[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    return next(
        (
            location
            for location in source_locations
            if isinstance(location.get("database"), dict)
        ),
        None,
    )


def _container_source_location(
    source_locations: list[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    return next(
        (
            location
            for location in source_locations
            if isinstance(location.get("container"), dict)
        ),
        None,
    )


def _database_script_env_for_location(
    location: Optional[dict[str, Any]], source_index: Optional[int] = None
) -> dict[str, str]:
    if not location:
        return {}

    database = location.get("database") or {}
    backup_paths = database.get("backup_paths") or location.get("paths") or []
    if not isinstance(backup_paths, list):
        backup_paths = []
    capture_mode = str(database.get("capture_mode") or "dump")
    dump_path = database.get("dump_path") or ""
    if capture_mode == "dump" and not dump_path and backup_paths:
        dump_path = str(backup_paths[0])

    return {
        "BORG_UI_DB_TEMPLATE_ID": str(database.get("template_id") or ""),
        "BORG_UI_DB_ENGINE": str(database.get("engine") or ""),
        "BORG_UI_DB_DISPLAY_NAME": str(database.get("display_name") or ""),
        "BORG_UI_DB_BACKUP_STRATEGY": str(database.get("backup_strategy") or ""),
        "BORG_UI_DB_CAPTURE_MODE": capture_mode,
        "BORG_UI_DB_SOURCE_PATH": str(database.get("detected_source_path") or ""),
        "BORG_UI_DB_DUMP_DIR": str(dump_path or ""),
        "BORG_UI_DB_BACKUP_PATHS": json.dumps(backup_paths),
        "BORG_UI_DB_DETECTION_LABEL": str(database.get("detection_label") or ""),
        "BORG_UI_DB_SCRIPT_EXECUTION_TARGET": str(
            database.get("script_execution_target") or "source"
        ),
        "BORG_UI_DB_SOURCE_INDEX": str(source_index or ""),
    }


def _database_script_env(source_locations: list[dict[str, Any]]) -> dict[str, str]:
    location = _database_source_location(source_locations)
    return _database_script_env_for_location(location)


def _container_script_env_for_location(
    location: Optional[dict[str, Any]], source_index: Optional[int] = None
) -> dict[str, str]:
    if not location:
        return {}

    container = location.get("container") or {}
    backup_paths = location.get("paths") or []
    if not isinstance(backup_paths, list):
        backup_paths = []
    export_path = container.get("export_path") or ""
    if not export_path and backup_paths:
        export_path = str(backup_paths[0])

    return {
        "BORG_UI_CONTAINER_NAME": str(container.get("container_name") or ""),
        "BORG_UI_CONTAINER_DISPLAY_NAME": str(
            container.get("display_name") or container.get("container_name") or ""
        ),
        "BORG_UI_CONTAINER_IMAGE": str(container.get("image") or ""),
        "BORG_UI_CONTAINER_BACKUP_MODE": str(container.get("backup_mode") or "export"),
        "BORG_UI_CONTAINER_EXPORT_DIR": str(export_path or ""),
        "BORG_UI_CONTAINER_BACKUP_PATHS": json.dumps(backup_paths),
        "BORG_UI_CONTAINER_SCRIPT_EXECUTION_TARGET": str(
            container.get("script_execution_target") or "source"
        ),
        "BORG_UI_CONTAINER_SOURCE_INDEX": str(source_index or ""),
    }


def _container_script_env(source_locations: list[dict[str, Any]]) -> dict[str, str]:
    location = _container_source_location(source_locations)
    return _container_script_env_for_location(location)


def _database_remote_source_connection_id_for_location(
    location: Optional[dict[str, Any]],
) -> Optional[int]:
    if not location:
        return None
    database = location.get("database") or {}
    if database.get("script_execution_target") != "source":
        return None
    if location.get("source_type") != "remote":
        return None
    connection_id = location.get("source_ssh_connection_id")
    return int(connection_id) if connection_id not in (None, "") else None


def _database_remote_source_connection_id(
    source_locations: list[dict[str, Any]],
) -> Optional[int]:
    location = _database_source_location(source_locations)
    return _database_remote_source_connection_id_for_location(location)


def _container_remote_source_connection_id_for_location(
    location: Optional[dict[str, Any]],
) -> Optional[int]:
    if not location:
        return None
    container = location.get("container") or {}
    if container.get("script_execution_target") != "source":
        return None
    if location.get("source_type") != "remote":
        return None
    connection_id = location.get("source_ssh_connection_id")
    return int(connection_id) if connection_id not in (None, "") else None


def _container_remote_source_connection_id(
    source_locations: list[dict[str, Any]],
) -> Optional[int]:
    location = _container_source_location(source_locations)
    return _container_remote_source_connection_id_for_location(location)


def _selection_script_assignments(
    source_locations: list[dict[str, Any]], hook_type: str, kind: str
) -> list[dict[str, Any]]:
    """Scripts attached to one kind of source selection (database, container,
    app), in execution order."""
    prefix = "pre" if hook_type == "source-pre-backup" else "post"
    assignments: list[dict[str, Any]] = []
    for source_index, location in enumerate(source_locations, start=1):
        selection = location.get(kind)
        if not isinstance(selection, dict):
            continue
        try:
            script_id = int(selection.get(f"{prefix}_backup_script_id"))
        except (TypeError, ValueError):
            continue
        if script_id <= 0:
            continue
        try:
            execution_order = int(
                selection.get("script_execution_order") or source_index
            )
        except (TypeError, ValueError):
            execution_order = source_index
        assignments.append(
            {
                "source_index": source_index,
                "execution_order": execution_order,
                "location": location,
                "script_id": script_id,
                "parameters": selection.get(f"{prefix}_backup_script_parameters") or {},
            }
        )

    return sorted(
        assignments,
        key=lambda assignment: (
            assignment["execution_order"],
            assignment["source_index"],
        ),
    )


def _database_source_script_assignments(
    source_locations: list[dict[str, Any]], hook_type: str
) -> list[dict[str, Any]]:
    return _selection_script_assignments(source_locations, hook_type, "database")


def _container_source_script_assignments(
    source_locations: list[dict[str, Any]], hook_type: str
) -> list[dict[str, Any]]:
    return _selection_script_assignments(source_locations, hook_type, "container")


def _app_remote_source_connection_id_for_location(
    location: Optional[dict[str, Any]],
) -> Optional[int]:
    # An app's check runs where the app is: on the SSH machine for remote sources.
    if not location:
        return None
    app = location.get("app") or {}
    if app.get("script_execution_target") != "source":
        return None
    if location.get("source_type") != "remote":
        return None
    connection_id = location.get("source_ssh_connection_id")
    return int(connection_id) if connection_id not in (None, "") else None


def _source_script_assignments(
    source_locations: list[dict[str, Any]], hook_type: str
) -> list[dict[str, Any]]:
    return sorted(
        [
            *_database_source_script_assignments(source_locations, hook_type),
            *_container_source_script_assignments(source_locations, hook_type),
            *_selection_script_assignments(source_locations, hook_type, "app"),
        ],
        key=lambda assignment: (
            assignment["execution_order"],
            assignment["source_index"],
            assignment["script_id"],
        ),
    )


def _decode_parameter_values(value: Optional[str]) -> dict[str, Any]:
    if not value:
        return {}
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _legacy_plan_script_hooks(plan: BackupPlan) -> list[dict[str, Any]]:
    hooks: list[dict[str, Any]] = []
    if plan.pre_backup_script_id:
        hooks.append(
            {
                "legacy": True,
                "script_id": plan.pre_backup_script_id,
                "hook_type": "pre-backup",
                "execution_order": 1,
                "enabled": True,
                "custom_timeout": None,
                "custom_run_on": None,
                "execution_target": None,
                "continue_on_error": False,
                "skip_on_failure": False,
                "parameter_values": plan.pre_backup_script_parameters or {},
                "default_run_on": plan.pre_backup_script.run_on
                if plan.pre_backup_script
                else "always",
            }
        )
    if plan.post_backup_script_id:
        hooks.append(
            {
                "legacy": True,
                "script_id": plan.post_backup_script_id,
                "hook_type": "post-backup",
                "execution_order": 1,
                "enabled": True,
                "custom_timeout": None,
                "custom_run_on": None,
                "execution_target": None,
                "continue_on_error": False,
                "skip_on_failure": False,
                "parameter_values": plan.post_backup_script_parameters or {},
                "default_run_on": plan.post_backup_script.run_on
                if plan.post_backup_script
                else "always",
            }
        )
    return hooks


def _plan_script_hooks(plan: BackupPlan) -> list[dict[str, Any]]:
    if not plan.script_hooks:
        return _legacy_plan_script_hooks(plan)
    explicit_hooks = [hook for hook in plan.script_hooks if hook.enabled]
    hook_order = {"pre-backup": 0, "post-backup": 1}
    return [
        {
            "legacy": False,
            "script_id": hook.script_id,
            "agent_script_name": hook.agent_script_name,
            "hook_type": hook.hook_type,
            "execution_order": hook.execution_order,
            "enabled": bool(hook.enabled),
            "custom_timeout": hook.custom_timeout,
            "custom_run_on": hook.custom_run_on,
            "execution_target": hook.execution_target or "server",
            "continue_on_error": bool(hook.continue_on_error),
            "skip_on_failure": bool(hook.skip_on_failure),
            "parameter_values": _decode_parameter_values(hook.parameter_values),
            "default_run_on": hook.script.run_on if hook.script else "always",
        }
        for hook in sorted(
            explicit_hooks,
            key=lambda item: (
                hook_order.get(item.hook_type, 99),
                item.execution_order,
                item.id,
            ),
        )
    ]


def _classify_agent_script_outcome(
    outcome: dict[str, Any], *, hook_type: str, script_name: str, scope: str = "Plan"
) -> tuple[bool, str, Optional[str]]:
    """Map an agent ``script.run`` outcome to (hook_ok, execution_status, message)
    per the agent-script contract: return code 0 = success, 1 = warning
    (non-fatal — the backup proceeds), >1 = failure. A job that did not complete
    (offline/timeout/crash) is a failure with the reported reason. `scope`
    names the hook's owner in the message: a plan or a repository."""
    result = outcome.get("result") or {}
    rc = result.get("return_code")
    if outcome.get("status") == "completed" and isinstance(rc, int):
        if rc == 0:
            return True, "completed", None
        if rc == 1:
            return True, "warning", f"exit code {rc} (warning)"
        return (
            False,
            "failed",
            f"{scope} {hook_type} agent script '{script_name}' failed with exit code {rc}",
        )
    message = outcome.get("error_message") or outcome.get("status") or "failed"
    return (
        False,
        "failed",
        f"{scope} {hook_type} agent script '{script_name}': {message}",
    )


def _update_children(
    db: Session,
    run_id: int,
    values: dict,
    *,
    repository_id: Optional[int] = None,
    from_statuses: tuple[str, ...] = ("pending",),
) -> int:
    """Move a run's repository rows on, in one statement, and only from the
    statuses they are allowed to move from. Returns how many rows moved.

    A cancellation can commit between a reader's look and its write: a plan
    worker that decided to skip a repository must not then overwrite the
    "cancelled" someone else already recorded. The WHERE clause is what makes
    that safe, so this has to stay one UPDATE rather than a read and a write.
    """
    q = db.query(BackupPlanRunRepository).filter(
        BackupPlanRunRepository.backup_plan_run_id == run_id,
        BackupPlanRunRepository.status.in_(from_statuses),
    )
    if repository_id is not None:
        q = q.filter(BackupPlanRunRepository.repository_id == repository_id)
    return q.update(values, synchronize_session=False)


def _write_bookkeeping(
    work: Callable[[Session], None], *, attempts: int = 4, delay: float = 0.5
) -> None:
    """Run one plan-run status write, waiting out a transiently locked database.

    These writes happen while a run is recording what went wrong, often while
    the index operations of other repositories hold the SQLite write lock.
    Losing one costs more than the wait: the row's real reason is replaced by
    "database is locked", and the repositories it was about to mark failed
    stay at `pending` forever.

    The whole read-and-mutate runs again on each attempt, in a session of its
    own. Retrying the commit alone would do nothing: a rollback expires the
    instances and discards their pending changes, so the second commit emits
    no UPDATE and returns as if it had written.
    """
    for attempt in range(attempts):
        db = SessionLocal()
        try:
            work(db)
            db.commit()
            return
        except OperationalError as exc:
            db.rollback()
            if "database is locked" not in str(exc).lower() or attempt == attempts - 1:
                raise
            logger.warning(
                "Plan run bookkeeping write locked, retrying",
                attempt=attempt + 1,
                error=str(exc),
            )
            time.sleep(delay * (attempt + 1))
        finally:
            db.close()


def _should_run_plan_script(run_on: str, backup_result: Optional[str]) -> bool:
    if run_on == "always":
        return True
    return run_on == backup_result


def _remote_script_body(script: str, env: dict[str, str]) -> str:
    export_lines = []
    for key, value in sorted(env.items()):
        if not key.replace("_", "").isalnum() or key[0].isdigit():
            continue
        export_lines.append(f"export {key}={shlex.quote(str(value))}")
    return "\n".join(export_lines + ["", script])


def _backup_agent_job(db: Session, *, operation_id: int) -> Optional[AgentJob]:
    job = resolve_backup_job(db, operation_id)
    return get_agent_job_for_backup(db, job) if job is not None else None


def _agent_job(db: Session, *, agent_job_id: int) -> Optional[AgentJob]:
    return db.get(AgentJob, agent_job_id)


def _notice_repository_path(plan: BackupPlan, feature: str) -> str:
    """The repository a plan-required notice names: a Borg 2 one when Borg 2
    is what is missing, so a notification scoped to it is the one sent."""
    repos = [
        link.repository
        for link in plan.repositories
        if link.enabled and link.repository is not None
    ]
    if feature == BORG2_FEATURE:
        repos = [repo for repo in repos if is_borg2(repo)] or repos
    return repos[0].path if repos else ""


async def _send_plan_required_notice(
    plan_name: str, repository_path: str, message: str
) -> None:
    """Its own session: the dispatcher's closes first."""
    db = SessionLocal()
    try:
        await notification_service.send_schedule_failure(
            db, plan_name, repository_path, message
        )
    except Exception as exc:
        logger.warning("Failed to send plan-required notice", error=str(exc))
    finally:
        db.close()


def _self_backup_in_thread() -> Optional[str]:
    db = SessionLocal()
    try:
        return run_self_backup_step(db)
    finally:
        db.close()


@dataclass
class PreHookVerdict:
    """What a plan run's pre-backup scripts decided for its backups: go
    ahead (`status` None, with the warning they left, if any), or stand
    down, `skipped` or `failed`, with `message`."""

    status: Optional[str] = None
    message: Optional[str] = None
    warning: Optional[str] = None


class _PreHookGate:
    """A plan run's pre-backup scripts, run once, when the first of its
    backups has its slot in the queue: the backup executor enters the gate
    right before `borg create` (`enter_backup_slot`), and every backup of
    the run that gets there waits for the same scripts. A run that waits in
    the queue behind other backups does not hold what they stop down while
    it waits, and one that never gets a slot runs none of them."""

    def __init__(self, work: Callable[[], Awaitable[PreHookVerdict]]) -> None:
        self._work = work
        self._task: Optional[asyncio.Future] = None

    async def enter(self) -> PreHookVerdict:
        if self._task is None:
            self._task = asyncio.ensure_future(self._work())
        # one backup's cancel must not stop the scripts the others wait for
        return await asyncio.shield(self._task)

    async def verdict(self) -> Optional[PreHookVerdict]:
        """None when no backup of the run got a slot; raises what the
        scripts raised."""
        if self._task is None:
            return None
        return await asyncio.shield(self._task)

    def stood_down(self) -> bool:
        """True once the scripts ended and no further backup may start."""
        if self._task is None or not self._task.done():
            return False
        if self._task.cancelled() or self._task.exception() is not None:
            return True
        return self._task.result().status is not None


class BackupPlanExecutionService:
    def __init__(self) -> None:
        # Runs this process started and is still executing: the startup sweep
        # (`cleanup_orphaned_jobs`) runs once the runner holds its lease and
        # must not fail them as interrupted by the restart (#1398).
        self.live_run_ids: set[int] = set()
        # Whether the startup sweep is over. It makes the finished runs
        # live whose post-backup scripts a restart left to run; a start
        # before it finds them in the database instead (`has_active_run`).
        self.startup_sweep_ran = False
        # The pre-backup gate of each run this process is executing.
        self._pre_hook_gates: dict[int, _PreHookGate] = {}

    @staticmethod
    def _next_plan_run(plan: BackupPlan, now: datetime) -> Optional[datetime]:
        """Return the next due time for either scheduling mode."""
        if plan.schedule_mode == "availability":
            return now + timedelta(minutes=plan.availability_check_interval_minutes)
        if not plan.cron_expression:
            return None
        return calculate_next_cron_run(
            plan.cron_expression,
            base_time=now,
            schedule_timezone=plan.timezone,
        )

    async def dispatch_due_runs(self, db: Session, now: datetime) -> int:
        """Start the due plans' runs. The database work runs in threads, one
        step at a time, each ending its transaction: on the loop, a wait for
        a lock or a connection would hold every request, and none is held
        while a source is probed or a task started here. Each step reads the
        plan again by its id, and skips a plan deleted meanwhile; the plan
        object itself is read in threads only: on the loop an attribute of
        it, expired by each transaction's end, would query again."""
        now = to_utc_naive(now)
        due_plans = await run_transaction_off_loop(db, self._due_plans, db, now)

        dispatched = 0
        for plan_id, plan in due_plans:
            # a failure of one plan's steps (a lock that timed out, a row
            # deleted between them) leaves the other plans and the rest of
            # the pass to run
            try:
                if await self._dispatch_due_plan(db, plan_id, plan, now):
                    dispatched += 1
            except Exception as exc:
                logger.error(
                    "Failed to dispatch scheduled backup plan",
                    backup_plan_id=plan_id,
                    error=str(exc),
                )
        return dispatched

    async def _dispatch_due_plan(
        self, db: Session, plan_id: int, plan: BackupPlan, now: datetime
    ) -> bool:
        """Start one due plan's run, and say whether it did."""
        step, sources = await run_transaction_off_loop(
            db, self._screen_due_plan, db, plan_id, now
        )
        if step == "skip":
            return False
        probed: Optional[tuple] = None
        if step == "probe":
            locations, source_type, ssh_connection_id = sources
            decision = await source_locations_available(
                db,
                locations,
                fallback_source_type=source_type,
                fallback_ssh_connection_id=ssh_connection_id,
            )
            probed = decision.targets
            if not decision.available:
                await run_transaction_off_loop(
                    db,
                    self._record_source_unavailable,
                    db,
                    plan_id,
                    now,
                    decision.reason,
                    probed,
                )
                return False
        notices: list[tuple] = []
        try:
            allowed, prior_run_id = await run_transaction_off_loop(
                db, self._check_access, db, plan_id, now, notices
            )
        finally:
            for notice in notices:
                asyncio.create_task(_send_plan_required_notice(*notice))
        if not allowed:
            return False
        try:
            return await self._start_scheduled_run(db, plan, now, probed=probed)
        except ValueError as exc:
            logger.error(
                "Failed to dispatch scheduled backup plan",
                backup_plan_id=plan_id,
                error=str(exc),
            )
            # create_run raises this before inserting a run. A ValueError
            # after a committed run leaves next_run due, so a blip retries
            # on the next minute instead of consuming the slot.
            if await run_transaction_off_loop(
                db,
                self._record_refusal_before_any_run,
                db,
                plan_id,
                prior_run_id,
                now,
                str(exc),
            ):
                await self._notify_dispatch_refusal(db, plan, str(exc))
            return False

    @staticmethod
    def _due_plans(db: Session, now: datetime) -> list[tuple[int, BackupPlan]]:
        due_plans = (
            db.query(BackupPlan)
            .options(
                joinedload(BackupPlan.repositories).joinedload(
                    BackupPlanRepository.repository
                )
            )
            .filter(
                BackupPlan.enabled == True,
                BackupPlan.schedule_enabled == True,
                BackupPlan.next_run <= now,
            )
            .order_by(BackupPlan.next_run.asc(), BackupPlan.id.asc())
            .all()
        )
        return [(plan.id, plan) for plan in due_plans]

    @staticmethod
    def _locked_due_plan(
        db: Session, plan_id: int, now: datetime
    ) -> Optional[BackupPlan]:
        """The plan, locked until the step's transaction ends and read under
        the lock, if it is still due: a step that writes a skip decides on
        it here. A plan switched off, moved or deleted since the dispatch
        found it due is left alone, and its new timing stays."""
        lock_backup_plan_scope(db, plan_id)
        plan = db.get(BackupPlan, plan_id)
        if plan is None:
            return None
        db.refresh(plan)
        still_due = (
            plan.enabled
            and plan.schedule_enabled
            and plan.next_run is not None
            and plan.next_run <= now
        )
        return plan if still_due else None

    def _screen_due_plan(
        self, db: Session, plan_id: int, now: datetime
    ) -> tuple[str, Optional[tuple]]:
        """`skip` (gone, busy, or a skip recorded here), `ready`, or `probe`
        with the sources that have to be available first."""
        plan = self._locked_due_plan(db, plan_id, now)
        if plan is None or self.has_active_run(db, plan.id):
            return "skip", None
        if plan.schedule_mode != "availability":
            return "ready", None
        allowed_at = self._minimum_interval_ends_at(db, plan)
        if allowed_at is not None and now < allowed_at:
            plan.next_run = min(
                allowed_at,
                now + timedelta(minutes=plan.availability_check_interval_minutes),
            )
            self._record_availability_skip(
                db,
                plan,
                now,
                reason="minimum_interval_not_elapsed",
                detail="Minimum interval after the last successful backup has not elapsed.",
            )
            db.commit()
            logger.info(
                "Availability schedule skipped: minimum success interval",
                backup_plan_id=plan.id,
            )
            return "skip", None
        return "probe", (
            decode_source_locations(plan.source_locations),
            plan.source_type,
            plan.source_ssh_connection_id,
        )

    def _record_source_unavailable(
        self,
        db: Session,
        plan_id: int,
        now: datetime,
        reason: Optional[str],
        probed: tuple,
    ) -> None:
        """Record the skip and move the next probe one check interval ahead.
        Unless the plan's sources were changed while they were probed
        (`probed`, the targets of the probe): the skip would be about sources
        it no longer has, so it stays due, and the next pass probes the new
        ones."""
        plan = self._locked_due_plan(db, plan_id, now)
        if plan is None or plan.schedule_mode != "availability":
            return
        if probed != self._probe_targets(db, plan):
            logger.info(
                "Availability plan sources changed during the probe",
                backup_plan_id=plan_id,
            )
            return
        plan.next_run = now + timedelta(
            minutes=plan.availability_check_interval_minutes
        )
        self._record_availability_skip(
            db,
            plan,
            now,
            reason="source_unavailable",
            detail=reason or "The backup source is unavailable.",
        )
        db.commit()
        logger.info(
            "Availability schedule skipped: source unavailable",
            backup_plan_id=plan.id,
            reason=reason,
        )

    def _check_access(
        self, db: Session, plan_id: int, now: datetime, notices: list[tuple]
    ) -> tuple[bool, Optional[int]]:
        """Whether the plan's features are licensed, with the plan's latest
        run before the start when they are. A refusal is recorded here; the
        notice of the first one since the plan last ran is appended to
        `notices`, for the dispatcher to send from the loop. A plan deleted
        meanwhile is not started."""
        plan = db.get(BackupPlan, plan_id)
        if plan is None:
            return False, None
        access_decision = evaluate_backup_plan_access(db, plan)
        if access_decision.allowed:
            return True, self._latest_run_id(db, plan.id)
        # the access check commits the session; the refusal is written under
        # the plan's lock, taken after it
        plan = self._locked_due_plan(db, plan_id, now)
        if plan is None:
            return False, None
        logger.warning(
            "Skipping scheduled backup plan due to feature access",
            backup_plan_id=plan.id,
            feature=access_decision.feature,
            required=access_decision.required.value,
            current=access_decision.current.value,
            reason=access_decision.reason,
        )
        # Shown in the run history, and announced once: a backup that
        # stops must not stop silently.
        first_refusal = not self._refused_since_last_run(db, plan)
        plan.next_run = self._next_plan_run(plan, now)
        self._record_availability_skip(
            db,
            plan,
            now,
            reason=PLAN_REQUIRED_SKIP_REASON,
            detail="",
            trigger="schedule",
        )
        db.commit()
        if first_refusal:
            notices.append(
                (
                    plan.name,
                    _notice_repository_path(plan, access_decision.feature),
                    plan_required_message(
                        access_decision.feature, access_decision.required
                    ),
                )
            )
        return False, None

    def _record_refusal_before_any_run(
        self,
        db: Session,
        plan_id: int,
        prior_run_id: Optional[int],
        now: datetime,
        error_message: str,
    ) -> bool:
        """Record the refusal of a start that inserted no run, and say
        whether it did: under the plan's lock, for a plan still due."""
        plan = self._locked_due_plan(db, plan_id, now)
        if plan is None or self._latest_run_id(db, plan.id) != prior_run_id:
            return False
        try:
            self._record_dispatch_refusal(db, plan, now, error_message)
            db.commit()
        except Exception as record_error:
            db.rollback()
            logger.error(
                "Failed to record dispatch refusal",
                backup_plan_id=plan.id,
                error=str(record_error),
            )
            return False
        return True

    async def _start_scheduled_run(
        self,
        db: Session,
        plan: BackupPlan,
        now: datetime,
        *,
        probed: Optional[tuple] = None,
    ) -> bool:
        """Start the plan's due run unless one is active, and say whether it
        did. A start by hand decides in a worker thread, under the plan's
        lock: so does this one, on what is committed by now. An availability
        plan whose sources were changed while they were probed (`probed`,
        the targets of the probe) stays due, and the next pass probes them.

        The whole transaction runs in a thread, from the lock to the commit.
        On the loop, the wait for the lock would hold every request; and a
        lock taken in a thread and kept across a turn of the loop would,
        where the lock is the database's one write lock, stop whatever
        writes on the loop next, with nothing left to give it back."""

        def work(created: list[int]) -> bool:
            lock_backup_plan_scope(db, plan.id)
            # the plan as it is now: it was read before the lock, and it
            # may have been changed while this waited for it
            db.refresh(plan)
            still_due = (
                plan.enabled
                and plan.schedule_enabled
                and plan.next_run is not None
                and plan.next_run <= now
            )
            if (
                not still_due
                or self.has_active_run(db, plan.id)
                or self._minimum_interval_not_elapsed(db, plan, now)
                or (probed is not None and probed != self._probe_targets(db, plan))
            ):
                db.rollback()
                return False
            # The feature access as it is now: a license that lapsed since
            # the check before the lock starts no run, and the plan stays due
            # for the next pass, which records the refusal. Without a commit:
            # it would end the plan's lock.
            if not evaluate_backup_plan_access(db, plan, commit=False).allowed:
                db.rollback()
                return False
            created.append(self.create_run(db, plan, trigger="schedule"))
            plan.last_run = now
            plan.next_run = self._next_plan_run(plan, now)
            db.commit()
            return True

        # a pool of the tests keeps its connection in its thread
        return await self.launch_after(
            db, work, in_thread=checkout_can_wait(db.get_bind())
        )

    @staticmethod
    def _probe_targets(db: Session, plan: BackupPlan) -> tuple:
        """The sources an availability probe of the plan would probe now."""
        return location_probe_targets(
            db,
            decode_source_locations(plan.source_locations),
            fallback_source_type=plan.source_type,
            fallback_ssh_connection_id=plan.source_ssh_connection_id,
        )

    @staticmethod
    def _minimum_interval_ends_at(db: Session, plan: BackupPlan) -> Optional[datetime]:
        """When the availability plan's minimum interval after its last
        successful run ends, or None without one. A run counts only with a
        repository that succeeded: one that skipped them all (a pre-backup
        script that skips the backup when it fails) backed nothing up."""
        if not plan.min_success_interval_minutes:
            return None
        last_success = (
            db.query(BackupPlanRun.completed_at)
            .filter(
                BackupPlanRun.backup_plan_id == plan.id,
                BackupPlanRun.status.in_(SUCCESS_BACKUP_STATUSES),
                BackupPlanRun.completed_at.isnot(None),
                BackupPlanRun.repositories.any(
                    BackupPlanRunRepository.status.in_(SUCCESS_BACKUP_STATUSES)
                ),
            )
            .order_by(BackupPlanRun.completed_at.desc())
            .first()
        )
        if not last_success:
            return None
        return to_utc_naive(last_success[0]) + timedelta(
            minutes=plan.min_success_interval_minutes
        )

    def _minimum_interval_not_elapsed(
        self, db: Session, plan: BackupPlan, now: datetime
    ) -> bool:
        """Asked again right before the start: a run of the plan may have
        succeeded since the dispatch looked, while it awaited the source
        probe. The plan stays due, and the next look records the skip."""
        if plan.schedule_mode != "availability":
            return False
        allowed_at = self._minimum_interval_ends_at(db, plan)
        return allowed_at is not None and now < allowed_at

    @staticmethod
    def _latest_run_id(db: Session, plan_id: int) -> Optional[int]:
        return (
            db.query(BackupPlanRun.id)
            .filter(BackupPlanRun.backup_plan_id == plan_id)
            .order_by(BackupPlanRun.id.desc())
            .limit(1)
            .scalar()
        )

    def _record_dispatch_refusal(
        self, db: Session, plan: BackupPlan, now: datetime, error_message: str
    ) -> None:
        """Store the refusal start_run raised before any run existed.

        Activity already lists a failed plan run with no child rows. Advance
        the schedule in the same commit so the minute loop does not insert
        another row until the next fire.
        """
        db.add(
            BackupPlanRun(
                backup_plan_id=plan.id,
                trigger="schedule",
                status="failed",
                error_message=error_message,
                started_at=now,
                completed_at=now,
                created_at=now,
            )
        )
        plan.last_run = now
        plan.next_run = self._next_plan_run(plan, now)

    async def _notify_dispatch_refusal(
        self, db: Session, plan: BackupPlan, error_message: str
    ) -> None:
        """Tell each linked repository this plan failed before a run existed.

        Disabled links are included: they are the channels a backup of this
        plan would have used. A plan with no repository still notifies once,
        under the plan name, so monitor-all settings fire. A notification
        error rolls back on its own and leaves the failed run committed.
        """

        def channels() -> tuple[list[str], str, int]:
            repositories = [
                link.repository.path
                for link in plan.repositories
                if link.repository is not None
            ]
            return repositories or [plan.name], plan.name, plan.id

        repositories, plan_name, plan_id = await run_transaction_off_loop(db, channels)
        for repository in repositories:
            try:
                await notification_service.send_backup_failure(
                    db,
                    repository,
                    error_message,
                    job_name=plan_name,
                )
            except Exception as exc:
                # a failed preparation has rolled the session back itself
                logger.warning(
                    "Failed to send backup failure notification",
                    backup_plan_id=plan_id,
                    error=str(exc),
                )

    @staticmethod
    def _record_availability_skip(
        db: Session,
        plan: BackupPlan,
        now: datetime,
        *,
        reason: str,
        detail: str,
        trigger: str = "availability",
    ) -> None:
        """Persist a neutral availability decision for the plan run history.

        A skipped poll is useful operator evidence, but it must not look like a
        failed backup or affect the successful-run interval calculation.
        """
        run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger=trigger,
            status="skipped",
            started_at=now,
            completed_at=now,
            skip_reason=reason,
            created_at=now,
        )
        db.add(run)
        db.flush()
        for link in plan.repositories:
            if link.enabled:
                db.add(
                    BackupPlanRunRepository(
                        backup_plan_run_id=run.id,
                        repository_id=link.repository_id,
                        status="skipped",
                        started_at=now,
                        completed_at=now,
                    )
                )

    @staticmethod
    def _refused_since_last_run(db: Session, plan: BackupPlan) -> bool:
        query = db.query(BackupPlanRun.id).filter(
            BackupPlanRun.backup_plan_id == plan.id,
            BackupPlanRun.skip_reason == PLAN_REQUIRED_SKIP_REASON,
        )
        if plan.last_run is not None:
            query = query.filter(BackupPlanRun.created_at > plan.last_run)
        return query.first() is not None

    def has_active_run(self, db: Session, plan_id: int) -> bool:
        runs = db.query(BackupPlanRun.id).filter(
            BackupPlanRun.backup_plan_id == plan_id
        )
        # read before the rows: the sweep makes live what it finds, and
        # only then is it over
        startup_sweep_ran = self.startup_sweep_ran
        active = BackupPlanRun.status.in_(ACTIVE_PLAN_RUN_STATUSES)
        if runs.filter(active).first() is not None:
            return True
        # A finished run whose post-backup scripts a restart left to run is
        # live from the startup sweep on, which launches them. The sweep
        # waits for the runner's lease; a start before it finds the run
        # here (#1543).
        if not startup_sweep_ran and _post_backup_scripts_still_pending(
            db, (), plan_id
        ):
            return True
        # A cancelled run is still running its post-backup hooks (#1385);
        # a new run's pre-backup hooks must not start under them. The rows
        # are read first, then who is live: the startup sweep makes a run
        # live before its commit shows it finished. A copy: a start in a
        # worker thread adds to the set meanwhile.
        live_run_ids = tuple(self.live_run_ids)
        if not live_run_ids:
            return False
        return runs.filter(BackupPlanRun.id.in_(live_run_ids)).first() is not None

    async def cancel_run(self, db: Session, run_id: int) -> dict[str, int | bool]:
        run = (
            db.query(BackupPlanRun)
            .options(
                joinedload(BackupPlanRun.repositories).joinedload(
                    BackupPlanRunRepository.backup_operation
                )
            )
            .filter(BackupPlanRun.id == run_id)
            .first()
        )
        if not run:
            raise ValueError("Backup plan run not found")
        if run.status in TERMINAL_PLAN_RUN_STATUSES:
            return {
                "cancelled_repositories": 0,
                "cancelled_backup_jobs": 0,
                "processes_terminated": 0,
                "already_terminal": True,
            }

        now = datetime.utcnow()
        cancelled_repositories = 0
        cancelled_backup_jobs = 0
        processes_terminated = 0

        run.status = "cancelled"
        run.completed_at = now
        run.error_message = CANCELLED_MESSAGE
        # The run's own task runs its post-backup scripts once its backups
        # ended; until they ran, the run says so, which also lets a restart
        # in between find them still to run (#1385).
        if pre_backup_scripts_started(db, run_id):
            run.error_message += "\n" + POST_BACKUP_HOOKS_AFTER_CANCEL

        for child in run.repositories:
            if child.status in TERMINAL_PLAN_RUN_REPOSITORY_STATUSES:
                continue

            # Every child's backup is an operation. The runner owns the kill,
            # so raise its flag and let the executor's watcher do the rest
            # (spec 7.7); the plan's own waiter would only get there on its
            # next poll, and not at all if this backend restarted.
            if child.backup_operation_id:
                job = resolve_backup_job(db, child.backup_operation_id)
                if job is not None and job.status not in TERMINAL_STATUSES:
                    was_running = job.status == "running"
                    if (
                        await operation_runner.request_cancel(child.backup_operation_id)
                        and was_running
                    ):
                        processes_terminated += 1
                    cancelled_backup_jobs += 1

            child.status = "cancelled"
            child.completed_at = now
            child.error_message = CANCELLED_MESSAGE
            cancelled_repositories += 1

        db.commit()
        return {
            "cancelled_repositories": cancelled_repositories,
            "cancelled_backup_jobs": cancelled_backup_jobs,
            "processes_terminated": processes_terminated,
            "already_terminal": False,
        }

    def refuse_active_run(self, db: Session, plan_id: int) -> None:
        """Answer 409 while the plan has an active run. Holds the plan's lock
        from here to the caller's commit, so of two starts the second finds
        the run of the first."""
        lock_backup_plan_scope(db, plan_id)
        if self.has_active_run(db, plan_id):
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail={"key": "backend.errors.backupPlans.runAlreadyActive"},
            )

    def start_run(self, db: Session, plan: BackupPlan, *, trigger: str) -> int:
        run_id = self.create_run(db, plan, trigger=trigger)
        self._launch(run_id)
        return run_id

    async def launch_after(
        self,
        db: Session,
        work: Callable[[list[int]], Any],
        *,
        in_thread: bool = True,
    ) -> Any:
        """Run `work` in a thread and launch, here on the loop, the runs it
        committed: it appends the id `create_run` or `create_retry_run` gives
        it to the list it is called with. They are launched as well when
        `work` fails after the commit or the caller is cancelled meanwhile.
        The thread has ended by then, and a committed run that nothing
        launches would stay pending and keep its plan busy until the next
        restart.

        `work` uses `db`, and work that fails gives the session's locks back
        before it leaves the thread: the plan's lock is not kept across a
        turn of the loop (see `_start_scheduled_run`)."""
        created: list[int] = []

        def in_one_transaction(created: list[int]) -> Any:
            try:
                return work(created)
            except BaseException:
                db.rollback()
                raise

        try:
            if not in_thread:
                return in_one_transaction(created)
            return await run_off_loop(in_one_transaction, created)
        finally:
            for run_id in created:
                self._launch(run_id)

    def _commit_as_live(self, db: Session, run_id: int) -> None:
        """Commit a new run as one this process executes. It counts as live
        before the commit shows it: the startup sweep fails every active run
        that is not, and it may run between this commit and the launch."""
        self.live_run_ids.add(run_id)
        try:
            db.commit()
        except BaseException:
            self.live_run_ids.discard(run_id)
            raise

    def create_run(self, db: Session, plan: BackupPlan, *, trigger: str) -> int:
        """Commit a new run of the plan for `_launch`, which has to follow."""
        enabled_links = [
            link
            for link in sorted(plan.repositories, key=lambda item: item.execution_order)
            if link.enabled
        ]
        if not enabled_links:
            raise ValueError("Backup plan has no enabled repositories")

        run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger=trigger,
            status="pending",
            created_at=datetime.utcnow(),
        )
        db.add(run)
        db.flush()

        for link in enabled_links:
            db.add(
                BackupPlanRunRepository(
                    backup_plan_run_id=run.id,
                    repository_id=link.repository_id,
                    status="pending",
                )
            )

        # read before the commit expires it: reading it after is a query,
        # and one that fails would leave the run committed and unlaunched
        run_id = run.id
        self._commit_as_live(db, run_id)
        return run_id

    def _launch(self, run_id: int, work: Optional[Awaitable[None]] = None) -> None:
        try:
            task = asyncio.create_task(
                work if work is not None else self.execute_run(run_id)
            )
        except BaseException:
            self.live_run_ids.discard(run_id)
            raise
        if asyncio.isfuture(task):
            self.live_run_ids.add(run_id)
            task.add_done_callback(lambda _task: self.live_run_ids.discard(run_id))
        else:  # a test's patched create_task: nothing runs, nothing ends
            self.live_run_ids.discard(run_id)

    def retry_failed_run(
        self,
        db: Session,
        source_run: BackupPlanRun,
        *,
        requested_by_user_id: Optional[int],
    ) -> int:
        run_id = self.create_retry_run(
            db, source_run, requested_by_user_id=requested_by_user_id
        )
        self._launch(run_id)
        return run_id

    def create_retry_run(
        self,
        db: Session,
        source_run: BackupPlanRun,
        *,
        requested_by_user_id: Optional[int],
    ) -> int:
        """Commit the retry of a failed run for `_launch`, which has to
        follow."""
        if source_run.status != "failed":
            raise ValueError("Only failed backup plan runs can be retried")
        if not source_run.backup_plan_id:
            raise ValueError("Backup plan run no longer references a plan")

        plan = (
            db.query(BackupPlan)
            .options(
                joinedload(BackupPlan.repositories).joinedload(
                    BackupPlanRepository.repository
                )
            )
            .filter(BackupPlan.id == source_run.backup_plan_id)
            .first()
        )
        if not plan:
            raise ValueError("Backup plan no longer exists")
        self.refuse_active_run(db, plan.id)

        enabled_repository_ids = [
            link.repository_id
            for link in sorted(plan.repositories, key=lambda item: item.execution_order)
            if link.enabled and link.repository
        ]
        enabled_repository_id_set = set(enabled_repository_ids)
        failed_repository_ids: list[int] = []
        skipped_repository_ids: list[int] = []

        source_children = sorted(
            source_run.repositories,
            key=lambda item: (
                item.repository_id is None,
                item.repository_id or 0,
                item.id,
            ),
        )
        for child in source_children:
            child_backup = (
                resolve_backup_job(db, child.backup_operation_id)
                if child.backup_operation_id
                else None
            )
            backup_status = child_backup.status if child_backup else None
            failed = child.status == "failed" or backup_status == "failed"
            if not failed or child.repository_id is None:
                continue
            if child.repository_id in enabled_repository_id_set:
                if child.repository_id not in failed_repository_ids:
                    failed_repository_ids.append(child.repository_id)
            else:
                skipped_repository_ids.append(child.repository_id)

        if not failed_repository_ids:
            raise ValueError("Backup plan run has no retryable failed repositories")

        selected_repository_ids = [
            repo_id
            for repo_id in enabled_repository_ids
            if repo_id in failed_repository_ids
        ]
        attempt_number = (source_run.retry_attempt or 1) + 1
        original_run_id = source_run.retry_original_run_id or source_run.id
        requested_at = datetime.utcnow()
        retry_run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="retry",
            status="pending",
            retry_original_run_id=original_run_id,
            retry_source_run_id=source_run.id,
            retry_attempt=attempt_number,
            retry_requested_by_user_id=requested_by_user_id,
            retry_requested_at=requested_at,
            created_at=requested_at,
        )
        db.add(retry_run)
        db.flush()

        for repository_id in selected_repository_ids:
            db.add(
                BackupPlanRunRepository(
                    backup_plan_run_id=retry_run.id,
                    repository_id=repository_id,
                    status="pending",
                )
            )

        db.add(
            BackupPlanRunRetryLineage(
                original_run_id=original_run_id,
                retry_source_run_id=source_run.id,
                attempt_number=attempt_number,
                requested_by_user_id=requested_by_user_id,
                requested_at=requested_at,
                created_run_id=retry_run.id,
                request_snapshot={
                    "kind": "backup_plan_run_retry",
                    "mode": "failed_only",
                    "source_run_id": source_run.id,
                    "source_run_status": source_run.status,
                    "backup_plan_id": plan.id,
                    "selected_repository_ids": selected_repository_ids,
                    "skipped_repository_ids": skipped_repository_ids,
                    "uses_current_plan_configuration": True,
                },
            )
        )
        retry_run_id = retry_run.id  # before the commit, as in `create_run`
        self._commit_as_live(db, retry_run_id)
        return retry_run_id

    async def execute_run(self, run_id: int) -> None:
        context: Optional[PlanRunContext] = None
        post_hooks_ran = False
        try:
            run_warnings: list[str] = []
            try:
                context, repositories = self._prepare_run(run_id)
            except RunEndedBeforeStart:
                logger.info("Backup plan run ended before it started", run_id=run_id)
                return
            # A repository whose agent is away gets no backup, and takes no
            # backup slot (#1331). Decided before the plan's own hooks, so a
            # run left with nothing to back up runs none of them.
            repositories = [
                repository
                for repository in repositories
                if not await self._skip_if_agent_offline(run_id, repository)
            ]
            if not repositories:
                self._finalize_run(run_id)
                return
            # The pre-backup scripts run when the first backup has its slot,
            # not now: a run waiting in the queue must not keep what they
            # stop down for the backups ahead of it.
            gate = _PreHookGate(
                partial(self._run_pre_backup_scripts, run_id, context, repositories)
            )
            self._pre_hook_gates[run_id] = gate
            try:
                if context.repository_run_mode == "parallel":
                    await self._execute_parallel(run_id, context, repositories)
                else:
                    await self._execute_series(run_id, context, repositories)
            finally:
                self._pre_hook_gates.pop(run_id, None)

            try:
                verdict = await gate.verdict()
            except Exception as exc:
                # A script that raised stands the run down like one that
                # failed: the repositories still pending are failed too.
                verdict = PreHookVerdict(status="failed", message=failure_text(exc))
            if verdict is None:
                # No backup got a slot (cancelled or failed while queued), so
                # no pre-backup script ran and no post-backup one has
                # anything to undo.
                self._finalize_run(run_id)
                return
            if verdict.status == "skipped":
                self._mark_pending_repositories_skipped(run_id, verdict.message)
                self._finalize_run(run_id, warning_message=verdict.message)
                return
            if verdict.status == "failed":
                await self._fail_pending_repositories_before_backup(
                    run_id, context, verdict.message
                )
                raise ValueError(verdict.message)
            # A successful pre-backup hook can still carry a warning (agent rc==1);
            # keep it so it reaches the final run state alongside post-hook warnings.
            if verdict.warning:
                run_warnings.append(verdict.warning)

            # A cancelled run is a failure to its post-backup hooks, as a
            # cancelled repository is in `_plan_backup_result` (#1385).
            backup_result = (
                "failure"
                if self._is_run_cancelled(run_id)
                else self._plan_backup_result(run_id)
            )
            post_hooks_ran = True
            post_warnings = await self._run_post_backup_scripts(
                run_id, context, backup_result
            )
            run_warnings.extend(post_warnings)
            await self._report_cleanup_of_cancelled_run(run_id, context, post_warnings)

            self._finalize_run(
                run_id,
                warning_message="; ".join(run_warnings) if run_warnings else None,
            )
        except Exception as exc:
            logger.error("Backup plan run failed", run_id=run_id, error=str(exc))
            messages = [str(exc)]
            # Once a pre-backup script ran, the post-backup ones run on this
            # way out too (#1385), unless they are where the error came from.
            try:
                if (
                    context is not None
                    and not post_hooks_ran
                    and self._pre_backup_scripts_ran(run_id)
                ):
                    post_hooks_ran = True
                    post_warnings = await self._run_post_backup_scripts(
                        run_id, context, "failure"
                    )
                    messages.extend(post_warnings)
                    await self._report_cleanup_of_cancelled_run(
                        run_id, context, post_warnings
                    )
            except Exception as hook_exc:
                # the run is still marked failed below
                logger.warning(
                    "Could not run post-backup scripts after the run failed",
                    run_id=run_id,
                    error=str(hook_exc),
                )
            self._mark_run_failed(run_id, "; ".join(messages))
        finally:
            if context is not None and context.system_role == THIS_MACHINE_ROLE:
                clear_staging(Path(settings.data_dir))

    async def enter_backup_slot(self, run_id: int) -> PreHookVerdict:
        """Called by the backup executor once the runner gave a backup of
        plan run `run_id` its slot, before anything else of the backup runs.
        The first call runs the plan's pre-backup scripts; every call waits
        for them and returns their verdict."""
        gate = self._pre_hook_gates.get(run_id)
        if gate is not None:
            return await gate.enter()
        db = SessionLocal()
        try:
            status = self._run_status(db, run_id)
        finally:
            db.close()
        if status is None or status in TERMINAL_PLAN_RUN_STATUSES:
            # the run ended (a restart failed it) and waits for no backup
            return PreHookVerdict(
                status="skipped", message="The backup plan run has ended"
            )
        # ponytail: the run lives in another process (a lease handover), whose
        # gate this one cannot reach; the backup waits in the queue until
        # that process has the runner, as for a busy repository.
        raise HTTPException(
            status_code=409, detail={"key": REPOSITORY_BUSY_KEY, "run_id": run_id}
        )

    async def _run_pre_backup_scripts(
        self,
        run_id: int,
        context: PlanRunContext,
        repositories: list[RepositoryRunContext],
    ) -> PreHookVerdict:
        # They do not run under the post-backup hooks a restart left to run
        # for an earlier backup of one of the run's repositories (#1429).
        from app.services.backup_service import backup_service

        for repository in repositories:
            await backup_service.wait_for_post_hooks_after_restart(
                repository_id=repository.repository_id
            )
        (
            pre_script_ok,
            pre_script_error,
            pre_script_skip,
        ) = await self._execute_plan_script_hooks(
            run_id,
            context,
            hook_type="pre-backup",
        )
        if pre_script_skip:
            return PreHookVerdict(
                status="skipped",
                message=pre_script_error or "Skipped by plan pre-backup script",
            )
        if not pre_script_ok:
            return PreHookVerdict(
                status="failed",
                message=pre_script_error or "Plan pre-backup script failed",
            )
        source_pre_ok, source_pre_error = await self._execute_source_scripts(
            run_id,
            context,
            hook_type="source-pre-backup",
        )
        if not source_pre_ok:
            return PreHookVerdict(
                status="failed",
                message=source_pre_error or "Database source pre-backup script failed",
            )
        warnings = [pre_script_error] if pre_script_error else []
        if context.system_role == THIS_MACHINE_ROLE:
            # Copies the database and walks host files: off the event loop,
            # with a session owned by that thread.
            self_backup_warning = await asyncio.to_thread(_self_backup_in_thread)
            if self_backup_warning:
                warnings.append(self_backup_warning)
        return PreHookVerdict(warning="; ".join(warnings) if warnings else None)

    async def _run_post_backup_scripts(
        self,
        run_id: int,
        context: PlanRunContext,
        backup_result: str,
    ) -> list[str]:
        """The source post-backup scripts, then the plan's post-backup hooks,
        with `backup_result`. Returns the warnings they leave. An exception
        is logged and returned as a warning, never raised in place of the
        run's own outcome."""
        warnings: list[str] = []
        try:
            source_post_ok, source_post_error = await self._execute_source_scripts(
                run_id,
                context,
                hook_type="source-post-backup",
                backup_result=backup_result,
            )
            if not source_post_ok:
                warnings.append(
                    source_post_error or "Database source post-backup script failed"
                )
        except Exception as exc:
            logger.warning(
                "Source post-backup scripts raised", run_id=run_id, error=str(exc)
            )
            warnings.append(f"Database source post-backup script failed: {exc}")
        try:
            (
                post_script_ok,
                post_script_error,
                _post_script_skip,
            ) = await self._execute_plan_script_hooks(
                run_id,
                context,
                hook_type="post-backup",
                backup_result=backup_result,
            )
            if not post_script_ok:
                warnings.append(post_script_error or "Plan post-backup script failed")
        except Exception as exc:
            logger.warning(
                "Backup plan post-backup scripts raised", run_id=run_id, error=str(exc)
            )
            warnings.append(f"Plan post-backup scripts failed: {exc}")
        return warnings

    @contextmanager
    def holding_for_post_hooks(self) -> Iterator[Callable[[list[int]], None]]:
        """Gives the startup sweep how to hold the runs whose post-backup
        scripts `recover_post_hooks_after_restart` launches next. They are
        live from when the sweep knows them, and before its commit shows the
        interrupted ones finished: a start in a worker thread that reads in
        between still finds their plans busy. A sweep that fails gives them
        up again."""
        held: set[int] = set()

        def hold(run_ids: list[int]) -> None:
            held.update(run_ids)
            self.live_run_ids.update(run_ids)

        try:
            yield hold
        except BaseException:
            self.live_run_ids.difference_update(held)
            raise

    def recover_post_hooks_after_restart(self, run_ids: list[int]) -> None:
        """Run the post-backup scripts of the runs a restart interrupted
        after their pre-backup scripts ran (#1385), each in a task of its
        own. A run is live while they run, so no new run of its plan starts
        its pre-backup scripts under them."""
        waiting = list(run_ids)
        try:
            while waiting:
                run_id = waiting.pop(0)
                self._launch(run_id, self._run_post_hooks_after_restart(run_id))
        finally:
            # held for a launch that did not come
            self.live_run_ids.difference_update(waiting)

    async def _run_post_hooks_after_restart(self, run_id: int) -> None:
        """The post-backup scripts of a run the restart interrupted, with the
        failure result, once its backups ended. The run is finalized and says
        that they have not run; that line goes when they ran without a
        warning, and stays, with what they reported, when not."""
        context: Optional[PlanRunContext] = None
        try:
            context = self._restart_context(run_id)
            if context is None:
                warnings = ["Backup plan no longer exists"]
            else:
                # The run's backup operations are over (the startup sweep
                # cancelled the queued ones, the runner's recovery failed the
                # running ones), but an agent backup the restart failed, or an
                # agent's pre-backup hook, may still run on its agent.
                await self._wait_for_the_runs_work_to_end(run_id)
                logger.info(
                    "Running backup plan post-backup scripts after the restart",
                    run_id=run_id,
                )
                warnings = await self._run_post_backup_scripts(
                    run_id, context, "failure"
                )
        except Exception as exc:
            logger.error(
                "Backup plan post-backup scripts after the restart failed",
                run_id=run_id,
                error=str(exc),
            )
            warnings = [str(exc)]
        await self._settle_post_hooks_after_restart(run_id, context, warnings)

    async def _wait_for_the_runs_work_to_end(self, run_id: int) -> None:
        """Until nothing of a run the restart interrupted is at work any
        more: its backup operations, their repositories' post-backup hooks
        a restart left to run (#1429), and the agent jobs of its backups and
        of its pre-backup hooks. The plan's post-backup scripts undo what
        its pre-backup scripts did, and must not run under any of them."""
        from app.services.backup_service import backup_service

        for operation_id in self._run_backup_operation_ids(run_id):
            await wait_out_backup_operation(operation_id)
            await backup_service.wait_for_post_hooks_after_restart(
                operation_id=operation_id
            )
            await self._wait_for_agent_job_to_end(
                partial(_backup_agent_job, operation_id=operation_id)
            )
        for agent_job_id in self._pre_backup_agent_job_ids(run_id):
            await self._wait_for_agent_job_to_end(
                partial(_agent_job, agent_job_id=agent_job_id)
            )

    def _restart_context(self, run_id: int) -> Optional[PlanRunContext]:
        db = SessionLocal()
        try:
            run = db.get(BackupPlanRun, run_id)
            plan = self._query_plan(db, run.backup_plan_id) if run else None
            if plan is None:
                return None
            context, _repositories = self._run_context(
                plan,
                [
                    link
                    for link in sorted(
                        plan.repositories, key=lambda item: item.execution_order
                    )
                    if link.enabled and link.repository
                ],
            )
            return context
        finally:
            db.close()

    @staticmethod
    async def _wait_for_agent_job_to_end(
        load: Callable[[Session], Optional[AgentJob]],
    ) -> None:
        """Until the agent job `load` reads, if there is one, ended. One the
        agent has not started yet belongs to the run the restart interrupted
        and is ended here, so it never starts later; one whose agent fell
        silent while running it is ended by the agent job reaper."""
        while True:
            db = SessionLocal()
            try:
                agent_job = load(db)
                if agent_job is None or agent_job.status in TERMINAL_AGENT_STATUSES:
                    return
                if agent_job.status == "queued":
                    now = datetime.utcnow()
                    # conditional: an agent claiming it meanwhile wins
                    ended = (
                        db.query(AgentJob)
                        .filter(
                            AgentJob.id == agent_job.id, AgentJob.status == "queued"
                        )
                        .update(
                            {
                                AgentJob.status: "canceled",
                                AgentJob.error_message: "interrupted by restart",
                                AgentJob.completed_at: now,
                                AgentJob.updated_at: now,
                            },
                            synchronize_session=False,
                        )
                    )
                    db.commit()
                    if ended:
                        return
            finally:
                db.close()
            await asyncio.sleep(AGENT_BACKUP_END_POLL_SECONDS)

    @staticmethod
    def _pre_backup_agent_job_ids(run_id: int) -> list[int]:
        db = SessionLocal()
        try:
            return [
                agent_job_id
                for (agent_job_id,) in db.query(ScriptExecution.agent_job_id).filter(
                    ScriptExecution.backup_plan_run_id == run_id,
                    ScriptExecution.hook_type.in_(PRE_BACKUP_SCRIPT_HOOK_TYPES),
                    ScriptExecution.agent_job_id.isnot(None),
                )
            ]
        finally:
            db.close()

    @staticmethod
    def _run_backup_operation_ids(run_id: int) -> list[int]:
        db = SessionLocal()
        try:
            return [
                operation_id
                for (operation_id,) in db.query(
                    BackupPlanRunRepository.backup_operation_id
                ).filter(
                    BackupPlanRunRepository.backup_plan_run_id == run_id,
                    BackupPlanRunRepository.backup_operation_id.isnot(None),
                )
            ]
        finally:
            db.close()

    async def _settle_post_hooks_after_restart(
        self,
        run_id: int,
        context: Optional[PlanRunContext],
        warnings: list[str],
    ) -> None:
        """Record on the run how its post-backup scripts ended after the
        restart; when they did not run cleanly, notify for each of its
        repositories, since what the pre-backup scripts stopped may still be
        stopped."""
        recorded: list[tuple[Optional[int], str]] = []
        message: Optional[str] = None

        def work(db: Session) -> None:
            nonlocal message
            run = db.get(BackupPlanRun, run_id)
            if run is None:
                return
            lines = [
                line
                for line in (run.error_message or "").split("\n")
                if line and line not in POST_BACKUP_HOOK_MARKERS
            ]
            if warnings:
                lines += [POST_BACKUP_HOOKS_AFTER_RESTART, *warnings]
            run.error_message = "\n".join(lines) or None
            message = run.error_message
            recorded[:] = [
                (child.backup_operation_id, child.repository.path)
                for child in run.repositories
                if child.repository is not None
            ]

        _write_bookkeeping(work)
        if warnings and message is not None:
            await self._notify_run_repositories(
                run_id,
                recorded,
                "Post-backup hooks after the restart did not run cleanly: "
                + "; ".join(warnings),
                context.plan_name if context else None,
            )

    async def _report_cleanup_of_cancelled_run(
        self, run_id: int, context: PlanRunContext, warnings: list[str]
    ) -> None:
        """A cancelled run keeps its status, which neither `_finalize_run`
        nor `_mark_run_failed` overwrites. The line `cancel_run` left saying
        its post-backup scripts are still to run goes when they ran without
        a warning; when not, it stays with the warnings they left, and each
        of its repositories is notified, since what the pre-backup scripts
        stopped may still be stopped."""
        recorded: list[tuple[Optional[int], str]] = []
        message: Optional[str] = None

        def work(db: Session) -> None:
            nonlocal message
            run = db.get(BackupPlanRun, run_id)
            if run is None or run.status != "cancelled":
                return
            lines = [
                line
                for line in (run.error_message or "").split("\n")
                if line and line != POST_BACKUP_HOOKS_AFTER_CANCEL
            ]
            if warnings:
                lines += [POST_BACKUP_HOOKS_AFTER_CANCEL, *warnings]
            run.error_message = "\n".join(lines) or None
            if warnings:
                message = run.error_message
                recorded[:] = [
                    (child.backup_operation_id, child.repository.path)
                    for child in run.repositories
                    if child.repository is not None
                ]

        _write_bookkeeping(work)
        if message is not None:
            await self._notify_run_repositories(
                run_id,
                recorded,
                "Post-backup hooks after the cancel did not run cleanly: "
                + "; ".join(warnings),
                context.plan_name,
            )

    @staticmethod
    async def _notify_run_repositories(
        run_id: int,
        recorded: list[tuple[Optional[int], str]],
        message: str,
        plan_name: Optional[str],
    ) -> None:
        db = SessionLocal()
        try:
            for operation_id, repository_path in recorded:
                try:
                    await notification_service.send_backup_failure(
                        db, repository_path, message, operation_id, plan_name
                    )
                except Exception as exc:
                    db.rollback()
                    logger.warning(
                        "Failed to send backup failure notification",
                        run_id=run_id,
                        error=str(exc),
                    )
        finally:
            db.close()

    @staticmethod
    def _pre_backup_scripts_ran(run_id: int) -> bool:
        db = SessionLocal()
        try:
            return pre_backup_scripts_started(db, run_id)
        finally:
            db.close()

    def _prepare_run(
        self, run_id: int
    ) -> tuple[PlanRunContext, list[RepositoryRunContext]]:
        db = SessionLocal()
        try:
            run = db.query(BackupPlanRun).filter(BackupPlanRun.id == run_id).first()
            if not run:
                raise ValueError(f"Backup plan run {run_id} not found")
            # A start commits the run in a thread and launches it afterwards:
            # a cancel in between is not overwritten here.
            if run.status in TERMINAL_PLAN_RUN_STATUSES:
                raise RunEndedBeforeStart(run_id)
            retry_repository_ids = (
                {
                    child.repository_id
                    for child in run.repositories
                    if child.repository_id is not None
                }
                if run.trigger == "retry"
                else None
            )

            plan = self._query_plan(db, run.backup_plan_id)
            if not plan:
                raise ValueError("Backup plan no longer exists")
            if not plan.enabled:
                raise ValueError("Backup plan is disabled")

            enabled_links = [
                link
                for link in sorted(
                    plan.repositories, key=lambda item: item.execution_order
                )
                if link.enabled and link.repository
            ]
            if retry_repository_ids is not None:
                enabled_links = [
                    link
                    for link in enabled_links
                    if link.repository_id in retry_repository_ids
                ]
            if not enabled_links:
                raise ValueError("Backup plan has no enabled repositories")

            context, repositories = self._run_context(plan, enabled_links)
            if plan.system_role == THIS_MACHINE_ROLE:
                # Before the first archive is written: from here on these
                # repositories hold Borg UI's database and secret key.
                for link in enabled_links:
                    link.repository.holds_app_state = True
            run.status = "running"
            run.started_at = datetime.utcnow()
            plan.last_run = run.started_at
            db.commit()
            return context, repositories
        finally:
            db.close()

    @staticmethod
    def _query_plan(db: Session, plan_id: int) -> Optional[BackupPlan]:
        return (
            db.query(BackupPlan)
            .options(
                joinedload(BackupPlan.repositories).joinedload(
                    BackupPlanRepository.repository
                ),
                joinedload(BackupPlan.script_hooks).joinedload(BackupPlanScript.script),
                joinedload(BackupPlan.pre_backup_script),
                joinedload(BackupPlan.post_backup_script),
            )
            .filter(BackupPlan.id == plan_id)
            .first()
        )

    @staticmethod
    def _run_context(
        plan: BackupPlan, enabled_links: list[BackupPlanRepository]
    ) -> tuple[PlanRunContext, list[RepositoryRunContext]]:
        """The context a run of `plan` over `enabled_links` executes in."""
        now = datetime.now()
        upload_policy_now = datetime.now(timezone.utc)
        context = PlanRunContext(
            plan_id=plan.id,
            plan_name=plan.name,
            source_type=plan.source_type,
            source_ssh_connection_id=plan.source_ssh_connection_id,
            source_directories=_json_list(plan.source_directories),
            source_locations=decode_source_locations(
                plan.source_locations,
                source_type=plan.source_type,
                source_ssh_connection_id=plan.source_ssh_connection_id,
                source_directories=_json_list(plan.source_directories),
            ),
            exclude_patterns=_json_list(plan.exclude_patterns),
            archive_name_template=plan.archive_name_template,
            compression=plan.compression,
            custom_flags=plan.custom_flags,
            upload_ratelimit_kib=plan.upload_ratelimit_kib,
            upload_ratelimit_schedule_policies=_json_dict_list(
                plan.upload_ratelimit_schedule_policies
            ),
            repository_run_mode=plan.repository_run_mode,
            max_parallel_repositories=max(1, plan.max_parallel_repositories or 1),
            failure_behavior=plan.failure_behavior,
            pre_backup_script_id=plan.pre_backup_script_id,
            post_backup_script_id=plan.post_backup_script_id,
            pre_backup_script_parameters=plan.pre_backup_script_parameters or {},
            post_backup_script_parameters=plan.post_backup_script_parameters or {},
            script_hooks=_plan_script_hooks(plan),
            run_repository_scripts=bool(plan.run_repository_scripts),
            run_prune_after=bool(plan.run_prune_after),
            prune_scope_to_plan=bool(plan.prune_scope_to_plan),
            run_compact_after=bool(plan.run_compact_after),
            system_role=plan.system_role,
            run_check_after=bool(plan.run_check_after),
            run_restore_check_after=bool(plan.run_restore_check_after),
            check_max_duration=plan.check_max_duration,
            check_extra_flags=plan.check_extra_flags,
            prune_keep_hourly=plan.prune_keep_hourly,
            prune_keep_daily=plan.prune_keep_daily,
            prune_keep_weekly=plan.prune_keep_weekly,
            prune_keep_monthly=plan.prune_keep_monthly,
            prune_keep_quarterly=plan.prune_keep_quarterly,
            prune_keep_yearly=plan.prune_keep_yearly,
            prune_keep_within=plan.prune_keep_within,
            repository_count=len(enabled_links),
            timestamp=now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3],
            date=now.strftime("%Y-%m-%d"),
            time_str=now.strftime("%H:%M:%S"),
            unix_timestamp=str(int(now.timestamp() * 1000)),
        )
        if plan.system_role == THIS_MACHINE_ROLE:
            directories, locations = with_self_backup_paths(
                context.source_directories,
                context.source_locations,
                self_backup_paths(Path(settings.data_dir)),
            )
            context = replace(
                context, source_directories=directories, source_locations=locations
            )
        else:
            missing = [
                pattern
                for pattern in APP_STATE_EXCLUDES
                if pattern not in context.exclude_patterns
            ]
            if missing:
                context = replace(
                    context, exclude_patterns=[*context.exclude_patterns, *missing]
                )
        repositories = []
        for link in enabled_links:
            base_upload_ratelimit_kib = (
                link.upload_ratelimit_kib_override
                if link.upload_ratelimit_kib_override is not None
                else context.upload_ratelimit_kib
                if context.upload_ratelimit_kib is not None
                else link.repository.upload_ratelimit_kib
            )
            repositories.append(
                RepositoryRunContext(
                    repository_id=link.repository_id,
                    repository_name=link.repository.name,
                    execution_order=link.execution_order,
                    compression=(
                        link.repository.compression or context.compression
                        if link.compression_source == "repository"
                        else link.compression_override
                        if link.compression_source == "custom"
                        and link.compression_override
                        else context.compression
                    ),
                    custom_flags=(
                        link.custom_flags_override
                        if link.custom_flags_override is not None
                        else context.custom_flags
                    ),
                    upload_ratelimit_kib=resolve_scheduled_upload_ratelimit(
                        base_upload_ratelimit_kib=base_upload_ratelimit_kib,
                        policies=context.upload_ratelimit_schedule_policies,
                        run_at=upload_policy_now,
                        timezone_name=plan.timezone,
                    ),
                    failure_behavior=(
                        link.failure_behavior_override or context.failure_behavior
                    ),
                )
            )

        return context, repositories

    async def _execute_series(
        self,
        run_id: int,
        context: PlanRunContext,
        repositories: list[RepositoryRunContext],
    ) -> None:
        for index, repository in enumerate(repositories):
            if self._is_run_cancelled(run_id):
                for skipped in repositories[index:]:
                    self._mark_repository_cancelled(run_id, skipped.repository_id)
                return
            status = await self._execute_repository(run_id, context, repository)
            if self._is_run_cancelled(run_id):
                for skipped in repositories[index + 1 :]:
                    self._mark_repository_cancelled(run_id, skipped.repository_id)
                return
            if repository.failure_behavior == "stop" and _is_failure(status):
                for skipped in repositories[index + 1 :]:
                    self._mark_repository_skipped(run_id, skipped.repository_id)
                return

    async def _execute_parallel(
        self,
        run_id: int,
        context: PlanRunContext,
        repositories: list[RepositoryRunContext],
    ) -> None:
        semaphore = asyncio.Semaphore(context.max_parallel_repositories)
        stop_event = asyncio.Event()

        async def worker(repository: RepositoryRunContext) -> None:
            if self._is_run_cancelled(run_id):
                self._mark_repository_cancelled(run_id, repository.repository_id)
                return
            if stop_event.is_set():
                self._mark_repository_skipped(run_id, repository.repository_id)
                return
            async with semaphore:
                if self._is_run_cancelled(run_id):
                    self._mark_repository_cancelled(run_id, repository.repository_id)
                    return
                if stop_event.is_set():
                    self._mark_repository_skipped(run_id, repository.repository_id)
                    return
                status = await self._execute_repository(run_id, context, repository)
                if repository.failure_behavior == "stop" and _is_failure(status):
                    stop_event.set()

        await asyncio.gather(*(worker(repository) for repository in repositories))

    async def _execute_source_scripts(
        self,
        run_id: int,
        context: PlanRunContext,
        *,
        hook_type: str,
        backup_result: Optional[str] = None,
    ) -> tuple[bool, Optional[str]]:
        """The source scripts of `hook_type` in order. A failing pre-backup
        script stops the ones after it: the backup does not start. Every
        post-backup script runs, since each undoes what its own source's
        pre-backup script did; the ones that fail are reported together, as
        the plan's post-backup hooks are (#1428)."""
        post = hook_type == "source-post-backup"
        errors: list[str] = []
        for assignment in _source_script_assignments(
            context.source_locations, hook_type
        ):
            try:
                ok, error = await self._execute_plan_script(
                    run_id,
                    context,
                    hook_type=hook_type,
                    backup_result=backup_result,
                    script_id=assignment["script_id"],
                    script_parameters=assignment["parameters"],
                    source_location=assignment["location"],
                    source_index=assignment["execution_order"],
                )
            except Exception as exc:
                if not post:
                    raise
                logger.warning(
                    "Source post-backup script raised",
                    run_id=run_id,
                    script_id=assignment["script_id"],
                    error=str(exc),
                )
                ok, error = False, f"Database source post-backup script failed: {exc}"
            if ok:
                continue
            if not post:
                return False, error
            errors.append(error or "Database source post-backup script failed")
        if errors:
            return False, "; ".join(errors)
        return True, None

    async def _execute_plan_script_hooks(
        self,
        run_id: int,
        context: PlanRunContext,
        *,
        hook_type: str,
        backup_result: Optional[str] = None,
    ) -> tuple[bool, Optional[str], bool]:
        warnings: list[str] = []
        for hook in context.script_hooks:
            if hook.get("hook_type") != hook_type or not hook.get("enabled", True):
                continue
            if hook_type == "post-backup":
                run_on = (
                    hook.get("custom_run_on") or hook.get("default_run_on") or "always"
                )
                if not _should_run_plan_script(str(run_on), backup_result):
                    continue

            kwargs: dict[str, Any] = {
                "hook_type": hook_type,
                "backup_result": backup_result,
            }
            if not hook.get("legacy"):
                kwargs.update(
                    {
                        "script_id": hook.get("script_id"),
                        "agent_script_name": hook.get("agent_script_name"),
                        "script_parameters": hook.get("parameter_values") or {},
                        "custom_timeout": hook.get("custom_timeout"),
                        "execution_target": hook.get("execution_target") or "server",
                    }
                )

            ok, error = await self._execute_plan_script(run_id, context, **kwargs)
            if ok:
                # A hook can succeed *with a warning* (agent rc==1): surface the
                # message without treating the hook as failed. Server library
                # hooks always return (True, None) here, so this is a no-op for
                # them.
                if error:
                    warnings.append(error)
                continue

            error_message = error or f"Plan {hook_type} script failed"
            if hook_type == "pre-backup" and hook.get("skip_on_failure"):
                return True, error_message, True
            if hook_type == "pre-backup" and hook.get("continue_on_error"):
                warnings.append(error_message)
                continue
            if hook_type == "pre-backup":
                return False, error_message, False
            warnings.append(error_message)

        if warnings and hook_type == "pre-backup":
            # Pre-backup warnings are non-fatal (the backup proceeds) but must
            # still surface in the final run state, so carry the joined message.
            return True, "; ".join(warnings), False
        if warnings:
            return False, "; ".join(warnings), False
        return True, None, False

    def _resolve_plan_agent(
        self, db: Session, plan_id: int
    ) -> tuple[Optional[AgentMachine], Optional[str]]:
        """The single agent that owns this plan's agent-executed repositories.
        A plan is bound to one repo → one agent, so more than one distinct agent
        is a misconfiguration we refuse rather than guess."""
        plan = (
            db.query(BackupPlan)
            .options(
                joinedload(BackupPlan.repositories).joinedload(
                    BackupPlanRepository.repository
                )
            )
            .filter(BackupPlan.id == plan_id)
            .first()
        )
        if not plan:
            return None, "Backup plan not found for agent script"
        agent_ids = {
            link.repository.agent_machine_id
            for link in plan.repositories
            if link.enabled
            and link.repository is not None
            and is_agent_executor(link.repository)
            and link.repository.agent_machine_id is not None
        }
        if not agent_ids:
            return None, (
                "Agent script hook requires an agent-executed repository in the plan"
            )
        if len(agent_ids) > 1:
            return None, (
                "Agent script hooks are only supported for plans bound to a single agent"
            )
        agent = (
            db.query(AgentMachine)
            .filter(AgentMachine.id == next(iter(agent_ids)))
            .first()
        )
        if not agent:
            return None, "Agent for this plan no longer exists"
        return agent, None

    def _build_agent_script_env(
        self,
        context: PlanRunContext,
        *,
        run_id: int,
        hook_type: str,
        backup_result: Optional[str],
    ) -> dict[str, str]:
        """The BORG_UI_* context passed to an agent script. No source secrets —
        the agent merges this over a minimal base and never sees agent secrets."""
        env: dict[str, str] = {}
        env.update(
            get_system_variables(backup_status=backup_result, hook_type=hook_type)
        )
        env.update(
            {
                "BORG_UI_BACKUP_PLAN_ID": str(context.plan_id),
                "BORG_UI_BACKUP_PLAN_NAME": context.plan_name,
                "BORG_UI_BACKUP_PLAN_RUN_ID": str(run_id),
                "BORG_UI_REPOSITORY_COUNT": str(context.repository_count),
                "BORG_UI_SOURCE_TYPE": context.source_type,
                "BORG_UI_SOURCE_DIRECTORIES": json.dumps(context.source_directories),
                "BORG_UI_HOOK_TYPE": hook_type,
            }
        )
        return {key: str(value) for key, value in env.items() if value is not None}

    async def _execute_agent_plan_script(
        self,
        run_id: int,
        context: PlanRunContext,
        *,
        hook_type: str,
        backup_result: Optional[str],
        agent_script_name: str,
        custom_timeout: Optional[int] = None,
    ) -> tuple[bool, Optional[str]]:
        db = SessionLocal()
        execution: Optional[ScriptExecution] = None
        start_time = time.time()

        def _finish(status_value: str, error_message: Optional[str], rc, out, err):
            if execution is not None:
                execution.status = status_value
                execution.completed_at = datetime.utcnow()
                execution.execution_time = time.time() - start_time
                execution.exit_code = rc
                execution.stdout = out
                execution.stderr = err
                execution.error_message = error_message
                db.commit()

        try:
            agent, resolve_error = self._resolve_plan_agent(db, context.plan_id)
            if agent is None:
                # Record the failure like every other failure path in this method,
                # so it shows up in the script-execution history, not just the log.
                db.add(
                    ScriptExecution(
                        script_id=None,
                        agent_script_name=agent_script_name,
                        backup_plan_id=context.plan_id,
                        backup_plan_run_id=run_id,
                        hook_type=hook_type,
                        status="failed",
                        started_at=datetime.utcnow(),
                        completed_at=datetime.utcnow(),
                        error_message=resolve_error,
                        triggered_by="backup_plan",
                    )
                )
                db.commit()
                return False, resolve_error

            execution = ScriptExecution(
                script_id=None,
                agent_script_name=agent_script_name,
                backup_plan_id=context.plan_id,
                backup_plan_run_id=run_id,
                hook_type=hook_type,
                status="running",
                started_at=datetime.utcnow(),
                triggered_by="backup_plan",
            )
            db.add(execution)
            db.commit()
            db.refresh(execution)

            env = self._build_agent_script_env(
                context, run_id=run_id, hook_type=hook_type, backup_result=backup_result
            )
            try:
                agent_job = queue_agent_script_job(
                    db, agent, script_name=agent_script_name, env=env
                )
            except HTTPException as exc:
                message = detail_text(exc.detail) or "agent cannot run scripts"
                _finish("failed", message, None, None, None)
                return (
                    False,
                    f"Plan {hook_type} agent script '{agent_script_name}': {message}",
                )

            # Link the execution to the agent job so the log endpoint can stream
            # the agent's live output (agent_job_logs) while the hook runs.
            execution.agent_job_id = agent_job.id
            db.commit()

            await dispatch_agent_job_best_effort(db, agent_job)

            timeout_seconds = (
                float(custom_timeout)
                if custom_timeout
                else POST_BACKUP_AGENT_HOOK_TIMEOUT_SECONDS
                if hook_type == "post-backup"
                else None
            )
            # A post-backup hook undoes what the pre-backup hooks did, so the
            # run's cancel, which it may be running for, does not stop it.
            outcome = await wait_for_agent_script_job(
                db,
                agent_job.id,
                is_cancelled=(
                    (lambda: False)
                    if hook_type == "post-backup"
                    else (lambda: self._is_run_cancelled(run_id))
                ),
                timeout_seconds=timeout_seconds,
            )
            result = outcome.get("result") or {}
            rc = result.get("return_code")
            stdout = result.get("stdout")
            stderr = result.get("stderr")

            hook_ok, exec_status, message = _classify_agent_script_outcome(
                outcome, hook_type=hook_type, script_name=agent_script_name
            )
            _finish(exec_status, message, rc, stdout, stderr)
            logger.info(
                "Agent plan script completed",
                backup_plan_id=context.plan_id,
                backup_plan_run_id=run_id,
                agent_script_name=agent_script_name,
                hook_type=hook_type,
                status=exec_status,
                return_code=rc,
            )
            # Return the message even when the hook is OK: rc==1 is a non-fatal
            # *warning* (backup proceeds) whose message must still surface in the
            # run's warning aggregation. rc==0 yields message=None (no warning).
            return hook_ok, message
        except Exception as exc:
            db.rollback()
            if execution is not None:
                execution.status = "failed"
                execution.completed_at = datetime.utcnow()
                execution.execution_time = time.time() - start_time
                execution.error_message = str(exc)
                db.commit()
            logger.error(
                "Agent plan script failed",
                backup_plan_id=context.plan_id,
                backup_plan_run_id=run_id,
                agent_script_name=agent_script_name,
                hook_type=hook_type,
                error=str(exc),
            )
            return False, str(exc)
        finally:
            db.close()

    async def _execute_plan_script(
        self,
        run_id: int,
        context: PlanRunContext,
        *,
        hook_type: str,
        backup_result: Optional[str] = None,
        script_id: Optional[int] = None,
        agent_script_name: Optional[str] = None,
        script_parameters: Optional[dict[str, Any]] = None,
        custom_timeout: Optional[int] = None,
        source_location: Optional[dict[str, Any]] = None,
        source_index: Optional[int] = None,
        execution_target: Optional[str] = None,
    ) -> tuple[bool, Optional[str]]:
        # Agent-published script: run it on the agent node over the same job path
        # as borg commands. This branch is reached only when the hook carries an
        # agent_script_name; every existing (library) hook falls straight through.
        if agent_script_name:
            return await self._execute_agent_plan_script(
                run_id,
                context,
                hook_type=hook_type,
                backup_result=backup_result,
                agent_script_name=agent_script_name,
                custom_timeout=custom_timeout,
            )

        if script_id is None:
            script_id = (
                context.pre_backup_script_id
                if hook_type == "pre-backup"
                else context.post_backup_script_id
            )
        if not script_id:
            return True, None

        if script_parameters is None:
            script_parameters = (
                context.pre_backup_script_parameters
                if hook_type == "pre-backup"
                else context.post_backup_script_parameters
            )

        db = SessionLocal()
        execution: Optional[ScriptExecution] = None
        start_time = time.time()
        try:
            script = db.query(Script).filter(Script.id == script_id).first()
            if not script:
                return False, f"Plan {hook_type} script not found"

            execution = ScriptExecution(
                script_id=script.id,
                backup_plan_id=context.plan_id,
                backup_plan_run_id=run_id,
                hook_type=hook_type,
                status="running",
                started_at=datetime.utcnow(),
                triggered_by="backup_plan",
            )
            db.add(execution)
            db.commit()
            db.refresh(execution)

            file_path = Path(settings.data_dir) / "scripts" / script.file_path
            if not file_path.exists():
                raise FileNotFoundError(f"Script file not found: {script.file_path}")

            source_connection = None
            database_remote_connection_id = (
                _database_remote_source_connection_id_for_location(source_location)
                if source_location is not None
                else _database_remote_source_connection_id(context.source_locations)
            )
            container_remote_connection_id = (
                _container_remote_source_connection_id_for_location(source_location)
                if source_location is not None
                else _container_remote_source_connection_id(context.source_locations)
            )
            app_remote_connection_id = _app_remote_source_connection_id_for_location(
                source_location
            )
            if execution_target == "server":
                # Chosen in the wizard: stay on the server even where a database
                # or container source runs its own scripts on the source host.
                # None (legacy plan columns, source scripts) keeps inheriting.
                database_remote_connection_id = None
                container_remote_connection_id = None
                app_remote_connection_id = None
            run_on_source_host = execution_target == "source"
            if run_on_source_host:
                source_connection_id = plan_script_host_id(context.source_locations)
                if source_connection_id is not None:
                    source_connection = (
                        db.query(SSHConnection)
                        .filter(SSHConnection.id == source_connection_id)
                        .first()
                    )
                if source_connection is None:
                    # Never fall back to the container: the script was written
                    # for the source host.
                    raise RuntimeError(
                        "Plan script is set to run on the source host, but the "
                        "plan has no source host to run it on"
                    )
            source_connection_id = (
                database_remote_connection_id
                or container_remote_connection_id
                or app_remote_connection_id
                or (
                    context.source_ssh_connection_id
                    if context.source_type == "remote"
                    else None
                )
            )
            if source_connection_id and not run_on_source_host:
                source_connection = (
                    db.query(SSHConnection)
                    .filter(SSHConnection.id == source_connection_id)
                    .first()
                )

            # Only what the script needs: the server's own environment (secrets,
            # DATABASE_URL) never goes over SSH to a source host.
            script_env: dict[str, str] = {}
            script_env.update(
                get_system_variables(
                    backup_status=backup_result,
                    hook_type=hook_type,
                    source_host=source_connection.host if source_connection else None,
                    source_port=source_connection.port if source_connection else None,
                    source_username=(
                        source_connection.username if source_connection else None
                    ),
                )
            )
            script_env.update(
                {
                    "BORG_UI_BACKUP_PLAN_ID": str(context.plan_id),
                    "BORG_UI_BACKUP_PLAN_NAME": context.plan_name,
                    "BORG_UI_BACKUP_PLAN_RUN_ID": str(run_id),
                    "BORG_UI_REPOSITORY_COUNT": str(context.repository_count),
                    "BORG_UI_SOURCE_TYPE": context.source_type,
                    "BORG_UI_SOURCE_DIRECTORIES": json.dumps(
                        context.source_directories
                    ),
                    "BORG_UI_SOURCE_LOCATIONS": json.dumps(context.source_locations),
                }
            )
            script_env.update(
                _database_script_env_for_location(source_location, source_index)
                if source_location is not None
                else _database_script_env(context.source_locations)
            )
            script_env.update(
                _container_script_env_for_location(source_location, source_index)
                if source_location is not None
                else _container_script_env(context.source_locations)
            )
            if source_connection:
                script_env.update(
                    {
                        "BORG_UI_SOURCE_HOST": source_connection.host or "",
                        "BORG_UI_SOURCE_PORT": str(source_connection.port or 22),
                        "BORG_UI_SOURCE_USERNAME": source_connection.username or "",
                    }
                )

            self._inject_script_parameters(script_env, script, script_parameters)

            script_content = file_path.read_text()
            execution_context = (
                f"backup-plan:{context.plan_id}:{hook_type}:script:{script.id}"
            )
            if source_location is not None:
                execution_context = f"{execution_context}:source:{source_index or ''}"
            if (
                run_on_source_host
                or database_remote_connection_id
                or container_remote_connection_id
                or app_remote_connection_id
            ) and source_connection:
                result = await self._execute_remote_source_script(
                    source_connection=source_connection,
                    script=script_content,
                    timeout=float(custom_timeout or script.timeout),
                    env=script_env,
                    context=execution_context,
                    run_id=run_id,
                    db=db,
                )
            else:
                result = await execute_script(
                    script=script_content,
                    timeout=float(custom_timeout or script.timeout),
                    env={**os.environ, **script_env},
                    context=execution_context,
                )

            execution.status = "completed" if result.get("success") else "failed"
            execution.completed_at = datetime.utcnow()
            execution.execution_time = time.time() - start_time
            execution.exit_code = result.get("exit_code")
            execution.stdout = result.get("stdout")
            execution.stderr = result.get("stderr")
            if not result.get("success"):
                stderr = result.get("stderr") or ""
                error = stderr.strip() or f"exit code {result.get('exit_code')}"
                execution.error_message = error

            script.last_used_at = datetime.utcnow()
            db.commit()

            if not result.get("success"):
                return False, f"Plan {hook_type} script '{script.name}' failed: {error}"

            logger.info(
                "Backup plan script completed",
                backup_plan_id=context.plan_id,
                backup_plan_run_id=run_id,
                script_id=script.id,
                hook_type=hook_type,
            )
            return True, None
        except Exception as exc:
            db.rollback()
            if execution is not None:
                execution.status = "failed"
                execution.completed_at = datetime.utcnow()
                execution.execution_time = time.time() - start_time
                execution.error_message = str(exc)
                execution.stderr = str(exc)
                db.commit()
            logger.error(
                "Backup plan script failed",
                backup_plan_id=context.plan_id,
                backup_plan_run_id=run_id,
                script_id=script_id,
                hook_type=hook_type,
                error=str(exc),
            )
            return False, str(exc)
        finally:
            db.close()

    async def _execute_remote_source_script(
        self,
        *,
        source_connection: SSHConnection,
        script: str,
        timeout: float,
        env: dict[str, str],
        context: str,
        run_id: int,
        db: Session,
    ) -> dict[str, Any]:
        if not source_connection.ssh_key_id:
            return {
                "success": False,
                "stdout": "",
                "stderr": "Remote source has no SSH key configured",
                "exit_code": -1,
                "execution_time": 0.0,
            }

        ssh_key = (
            db.query(SSHKey).filter(SSHKey.id == source_connection.ssh_key_id).first()
        )
        if not ssh_key:
            return {
                "success": False,
                "stdout": "",
                "stderr": f"SSH key {source_connection.ssh_key_id} not found",
                "exit_code": -1,
                "execution_time": 0.0,
            }

        key_file_path = write_ssh_key_to_tempfile(ssh_key)
        start_time = time.time()
        try:
            ssh_cmd = [
                "ssh",
                *ssh_key_auth_args(key_file_path),
                *host_key_ssh_opts(source_connection, db),
                "-o",
                "ServerAliveInterval=60",
                "-o",
                "ServerAliveCountMax=3",
                "-p",
                str(source_connection.port or 22),
                "--",
                ssh_destination(source_connection.username, source_connection.host),
                "/bin/bash -s",
            ]
            logger.info(
                "Executing backup plan script on remote source",
                backup_plan_run_id=run_id,
                host=source_connection.host,
                context=context,
            )
            process = await asyncio.create_subprocess_exec(
                *ssh_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(_remote_script_body(script, env).encode()),
                    timeout=timeout,
                )
                exit_code = process.returncode
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                execution_time = time.time() - start_time
                return {
                    "success": False,
                    "stdout": "",
                    "stderr": f"Script execution timed out after {timeout} seconds",
                    "exit_code": -1,
                    "execution_time": execution_time,
                }

            execution_time = time.time() - start_time
            stdout_str = stdout.decode("utf-8", errors="replace") if stdout else ""
            stderr_str = stderr.decode("utf-8", errors="replace") if stderr else ""
            return {
                "success": exit_code == 0,
                "stdout": stdout_str,
                "stderr": stderr_str,
                "exit_code": exit_code,
                "execution_time": execution_time,
            }
        except Exception as exc:
            return {
                "success": False,
                "stdout": "",
                "stderr": str(exc),
                "exit_code": -1,
                "execution_time": time.time() - start_time,
            }
        finally:
            if os.path.exists(key_file_path):
                os.unlink(key_file_path)

    def _inject_script_parameters(
        self,
        script_env: dict[str, str],
        script: Script,
        parameter_values: dict[str, Any],
    ) -> None:
        if not script.parameters:
            return

        parameters = json.loads(script.parameters)
        for param_def in parameters:
            param_name = param_def["name"]
            if param_name.startswith(SYSTEM_VARIABLE_PREFIX):
                continue

            default_value = param_def.get("default", "")
            value = parameter_values.get(param_name, default_value)
            if param_def.get("type", "text") == "password" and value:
                try:
                    value = decrypt_secret(value)
                except Exception:
                    logger.debug(
                        "Using stored plan script password parameter as provided",
                        script_id=script.id,
                        param_name=param_name,
                    )
            script_env[param_name] = "" if value is None else str(value)

    async def _execute_repository(
        self,
        run_id: int,
        context: PlanRunContext,
        repository_context: RepositoryRunContext,
    ) -> str:
        """Run one repository backup and record its terminal plan-run status."""
        db = SessionLocal()
        try:
            child = (
                db.query(BackupPlanRunRepository)
                .filter(
                    BackupPlanRunRepository.backup_plan_run_id == run_id,
                    BackupPlanRunRepository.repository_id
                    == repository_context.repository_id,
                )
                .first()
            )
            repo = (
                db.query(Repository)
                .filter(Repository.id == repository_context.repository_id)
                .first()
            )
            if not child or not repo:
                return "failed"
            gate = self._pre_hook_gates.get(run_id)
            if gate is not None and gate.stood_down():
                # the pre-backup scripts stood the run down; it records the
                # repositories still pending (`execute_run`)
                return "skipped"
            if await self._skip_if_agent_offline(run_id, repository_context):
                return "skipped"

            route = plan_repository_route(repo, context.source_locations)
            if not route.supported:
                raise ValueError(route.reason_key or "Unsupported backup route")
            # The plan's source connection, which need not be the repository's.
            # A plan with several locations stores none of its own ("mixed");
            # running on the source host then takes the one host they share,
            # which the route planner checked is the repository's.
            source_ssh_connection_id = (
                context.source_ssh_connection_id
                if context.source_type == "remote"
                else single_remote_connection_id(context.source_locations)
                if route.strategy == "remote_direct"
                else None
            )

            admission = await self._admit_repository_backup(db, run_id, repo)
            if admission == REPOSITORY_WAIT_STOOD_DOWN:
                # as above: the run records the repositories still pending
                return "skipped"
            if admission == READ_WORK_CANCELLED:
                child.status = "cancelled"
                child.completed_at = datetime.utcnow()
                child.error_message = CANCELLED_MESSAGE
                db.commit()
                return "cancelled"

            archive_name = build_archive_name(
                job_name=context.plan_name,
                repo_name=repository_context.repository_name,
                template=context.archive_name_template,
                timestamp=context.timestamp,
                date=context.date,
                time_str=context.time_str,
                unix_timestamp=context.unix_timestamp,
                stable_series=getattr(repo, "borg_version", 1) == 2,
            )

            backup_job = create_backup_operation(
                db,
                repo,
                trigger="plan",
                executor="agent" if is_agent_executor(repo) else "server",
                backup_plan_run_id=run_id,
                params={
                    "archive_name": archive_name,
                    "skip_hooks": not context.run_repository_scripts,
                    "source_directories": context.source_directories,
                    "source_ssh_connection_id": source_ssh_connection_id,
                    "source_locations": context.source_locations,
                    "exclude_patterns_override": context.exclude_patterns,
                    "compression_override": repository_context.compression,
                    "custom_flags_override": repository_context.custom_flags,
                    "upload_ratelimit_kib": repository_context.upload_ratelimit_kib,
                    "read_all": context.system_role == THIS_MACHINE_ROLE,
                },
                commit=False,
            )
            if not is_agent_executor(repo):
                backup_job.execution_mode = execution_mode_for_route(route)
            backup_job.route_strategy = route.strategy
            backup_job.source_ssh_connection_id = source_ssh_connection_id

            # `cancel_run` may have closed this row while the backup was
            # being prepared -- a window the wait for the repository above
            # holds open for minutes, or for hours behind another plan. It
            # closes a child it finds without a linked operation and has
            # nothing to cancel, so claiming the row
            # unconditionally would resurrect a cancelled repository and
            # hand the runner a backup no one can stop. Claim it only while
            # it is still open; the database re-checks the condition against
            # whatever `cancel_run` committed.
            claimed = (
                db.query(BackupPlanRunRepository)
                .filter(
                    BackupPlanRunRepository.id == child.id,
                    BackupPlanRunRepository.status.notin_(
                        tuple(TERMINAL_PLAN_RUN_REPOSITORY_STATUSES)
                    ),
                )
                .update(
                    {
                        BackupPlanRunRepository.backup_operation_id: backup_job.id,
                        BackupPlanRunRepository.status: "running",
                        BackupPlanRunRepository.started_at: datetime.utcnow(),
                    },
                    synchronize_session=False,
                )
            )
            if not claimed:
                # The rollback takes the uncommitted backup operation with
                # it, so the runner never sees it.
                db.rollback()
                logger.info(
                    "Backup plan repository was cancelled while its backup "
                    "was being prepared",
                    run_id=run_id,
                    repository_id=repository_context.repository_id,
                )
                return "cancelled"
            # Read before the commit expires the row, so reaching the wait
            # below needs no database read of its own.
            operation_id = backup_job.id
            db.commit()
            wake_runner()

            final_status = await self._see_repository_backup_through(
                db, run_id, context, child, repo, backup_job, operation_id
            )
            if final_status is None:
                return "cancelled"
            error_message = child.error_message
            if gate is not None and gate.stood_down():
                # This backup got the slot the pre-backup scripts ran in, and
                # stood down with them; the run decides for the rest, not
                # the repository's failure behavior.
                if final_status == "failed":
                    await self._notify_backup_failures(
                        run_id, context, [(operation_id, repo.path)], error_message
                    )
                return "skipped"
            return final_status
        except Exception as exc:
            # The failure is written through a session of its own. Whatever
            # this one still holds (a flushed operation, a write lock) would
            # make that write wait on this very task, so let it go first.
            try:
                db.rollback()
            except Exception as rollback_error:
                # A dead connection cannot roll back; dropping it releases
                # the lock all the same, and the failure still gets recorded.
                logger.warning(
                    "Could not roll back the failed repository's session",
                    run_id=run_id,
                    repository_id=repository_context.repository_id,
                    error=str(rollback_error),
                )
                db.invalidate()
            logger.error(
                "Backup plan repository execution failed",
                run_id=run_id,
                repository_id=repository_context.repository_id,
                error=str(exc),
            )
            try:
                error_message = failure_text(exc)
                await self._notify_backup_failures(
                    run_id,
                    context,
                    self._mark_repository_failed(
                        run_id, repository_context.repository_id, error_message
                    ),
                    error_message,
                )
            except Exception as bookkeeping_error:
                # The repository failed; recording that must not take the rest
                # of the run with it, or one locked write turns "check is
                # active on the repository" into "database is locked" and the
                # repositories still to run never get their turn.
                logger.error(
                    "Could not record backup plan repository failure",
                    run_id=run_id,
                    repository_id=repository_context.repository_id,
                    error=str(bookkeeping_error),
                )
            return "failed"
        finally:
            db.close()

    @staticmethod
    def _run_holding_repository(
        db: Session, run_id: int, repository_id: int
    ) -> Optional[int]:
        """The id of another live plan run whose backup of the repository,
        or the maintenance that follows it, is not over yet. The run's
        repository row stays `running` from the moment its backup is queued
        until its prune, compact and checks have ended; the backup operation
        alone ends before them."""
        row = (
            db.query(BackupPlanRunRepository.backup_plan_run_id)
            .join(
                BackupPlanRun,
                BackupPlanRun.id == BackupPlanRunRepository.backup_plan_run_id,
            )
            .filter(
                BackupPlanRunRepository.repository_id == repository_id,
                BackupPlanRunRepository.backup_plan_run_id != run_id,
                BackupPlanRunRepository.status == "running",
                BackupPlanRun.status.in_(tuple(ACTIVE_PLAN_RUN_STATUSES)),
            )
            .first()
        )
        return row[0] if row else None

    async def _admit_repository_backup(
        self, db: Session, run_id: int, repo: Repository
    ) -> str:
        """Admit the run's backup of `repo`, queueing behind whatever holds
        the repository instead of failing on it (#1706).

        Read work on the repository (an agent listing, a repository info,
        the history index's `repository.diff`) refuses a write at
        admission. Failing the repository for work that is about to finish
        turns a late backup into a failed one, so it is waited out, as the
        plan's prune and compact already do; read work that outlives the
        budget still fails the repository.

        Write work (another plan's backup, a prune, a check) and another
        plan run still busy with the repository are waited out for as long
        as they last, as a queued operation waits for the repository lane:
        two plans scheduled on one repository at the same time run one
        after the other. The other run's maintenance counts, because it
        starts only once that run's backup operation has ended. Asked under
        the admission's repository lock, so a run admitted meanwhile is
        seen. A cancel of the run ends the wait, and so does a verdict of
        the run's pre-backup scripts that stands it down: in a parallel run
        another repository's backup may run them while this one waits, and
        the run's cleanup must not wait on this repository's blocker.

        Returns `READ_WORK_ADMITTED` with the admission's lock still held,
        `READ_WORK_CANCELLED`, or `REPOSITORY_WAIT_STOOD_DOWN`.
        """
        waiting_for: Optional[str] = None
        # The refusal and the rollbacks below expire `repo`: reading its id
        # then would open a transaction this wait holds while it sleeps.
        repository_id = repo.id
        while True:
            try:
                # the wait for read work ends on a stand-down too, and the
                # cancel and the stand-down are told apart below
                admission = await admit_repository_with_read_work_wait(
                    db,
                    repo,
                    OPERATION_BACKUP,
                    timeout_seconds=PLAN_BACKUP_READ_WAIT_SECONDS,
                    transient_only=False,
                    is_cancelled=lambda: (
                        self._is_run_cancelled(run_id)
                        or self._backups_stood_down(run_id)
                    ),
                )
            except HTTPException as exc:
                if not refused_by_write_work(exc):
                    raise
                # the refusal released the admission's lock
                params = exc.detail.get("params") or {}
                holder = (
                    f"{params.get('active_operation')} "
                    f"{params.get('active_job_table')}:{params.get('active_job_id')}"
                )
            else:
                if admission == READ_WORK_CANCELLED:
                    if self._is_run_cancelled(run_id):
                        return READ_WORK_CANCELLED
                    if self._backups_stood_down(run_id):
                        return REPOSITORY_WAIT_STOOD_DOWN
                    return READ_WORK_CANCELLED
                if self._backups_stood_down(run_id):
                    # the scripts stood the run down while this admission
                    # passed: no backup may start, so let its lock go
                    db.rollback()
                    return REPOSITORY_WAIT_STOOD_DOWN
                other_run_id = self._run_holding_repository(db, run_id, repository_id)
                if other_run_id is None:
                    return admission
                # let the admission's lock go while this run waits its turn
                db.rollback()
                holder = f"backup plan run {other_run_id}"
            if holder != waiting_for:
                logger.info(
                    "Backup plan repository waits for its turn on the repository",
                    run_id=run_id,
                    repository_id=repository_id,
                    holder=holder,
                )
                waiting_for = holder
            if self._is_run_cancelled(run_id):
                return READ_WORK_CANCELLED
            if self._backups_stood_down(run_id):
                return REPOSITORY_WAIT_STOOD_DOWN
            await asyncio.sleep(REPOSITORY_TURN_POLL_SECONDS)

    def _backups_stood_down(self, run_id: int) -> bool:
        """Whether the run's pre-backup scripts ended with a verdict that
        lets none of its backups start."""
        gate = self._pre_hook_gates.get(run_id)
        return gate is not None and gate.stood_down()

    async def _see_repository_backup_through(
        self,
        db: Session,
        run_id: int,
        context: Optional[PlanRunContext],
        child: BackupPlanRunRepository,
        repo: Repository,
        backup_job,
        operation_id: int,
    ) -> Optional[str]:
        """Wait for a repository's backup operation, run the plan's
        maintenance after a success, and record the repository's status on
        the run, which is returned; None when a cancel of the run closed
        the repository instead. Also the way a backup is followed that its
        agent kept running through a server restart; without `context` (the
        plan is gone) no maintenance runs."""
        # A failed read of the operation is waited out, not taken for a
        # failed backup; the run id names the plan in every line logged
        # while waiting.
        with structlog.contextvars.bound_contextvars(run_id=run_id):
            final_status = await wait_out_backup_operation(
                operation_id,
                is_cancelled=lambda: self._is_run_cancelled(run_id),
            )
        refresh_backup_job(db, backup_job)

        if final_status in SUCCESS_BACKUP_STATUSES:
            if self._is_run_cancelled(run_id):
                self._close_repository_as_cancelled(db, run_id, child)
                return None

            maintenance_status = (
                await self._run_maintenance(db, backup_job, repo, context, run_id)
                if context is not None
                else None
            )
            if maintenance_status == "cancelled":
                self._close_repository_as_cancelled(db, run_id, child)
                return None
            if maintenance_status == "completed_with_warnings":
                final_status = "completed_with_warnings"

        # Only while the repository is still open: a cancel of the run closes
        # it at once (`cancel_run`), and a backup that then ends as failed
        # must not put its status over that.
        recorded = _update_children(
            db,
            run_id,
            {
                BackupPlanRunRepository.status: final_status,
                BackupPlanRunRepository.completed_at: (
                    backup_job.completed_at or datetime.utcnow()
                ),
                BackupPlanRunRepository.error_message: backup_job.error_message,
            },
            repository_id=child.repository_id,
            from_statuses=tuple(ACTIVE_PLAN_RUN_STATUSES),
        )
        db.commit()
        return final_status if recorded else None

    @staticmethod
    def _close_repository_as_cancelled(
        db: Session, run_id: int, child: BackupPlanRunRepository
    ) -> None:
        """Record a repository of a cancelled run as cancelled, unless the
        cancel has closed its row already: that row keeps what the cancel
        wrote, its time included."""
        _update_children(
            db,
            run_id,
            {
                BackupPlanRunRepository.status: "cancelled",
                BackupPlanRunRepository.completed_at: datetime.utcnow(),
                BackupPlanRunRepository.error_message: CANCELLED_MESSAGE,
            },
            repository_id=child.repository_id,
            from_statuses=tuple(ACTIVE_PLAN_RUN_STATUSES),
        )
        db.commit()

    def follow_agent_backups_after_restart(self, run_ids: list[int]) -> None:
        """Follow, each in a task of its own, the runs the startup sweep left
        active because an agent kept one of their backups running through
        the restart. A run is live while it is followed."""
        waiting = list(run_ids)
        try:
            while waiting:
                run_id = waiting.pop(0)
                self._launch(run_id, self._follow_agent_backups_after_restart(run_id))
        finally:
            # held for a launch that did not come
            self.live_run_ids.difference_update(waiting)

    async def _follow_agent_backups_after_restart(self, run_id: int) -> None:
        """What is left of a run the restart interrupted while an agent was
        running one of its backups: each of those backups is seen through as
        in the run itself, then the plan's post-backup scripts run with the
        result the run came to, and the run is finished. Its repositories
        that had not started stay interrupted; they are not started here."""
        context: Optional[PlanRunContext] = None
        warnings: list[str] = []
        post_scripts_reached = False
        try:
            context = self._restart_context(run_id)
            # The verdict of the pre-backup scripts went with the process;
            # a warning one of them left is on its execution.
            run_warnings = self._pre_backup_warnings(run_id)
            results = await asyncio.gather(
                *(
                    self._follow_agent_backup_after_restart(run_id, context, child_id)
                    for child_id in self._active_repository_ids(run_id)
                ),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    logger.error(
                        "Could not follow a backup plan repository after the restart",
                        run_id=run_id,
                        error=str(result),
                    )
            # Also a backup whose repository a cancel of the run closed
            # meanwhile: its agent may still be stopping it.
            await self._wait_for_the_runs_work_to_end(run_id)
            db = SessionLocal()
            try:
                post_scripts = _post_backup_scripts_after_restart(db, run_id)
            finally:
                db.close()
            # A backup of the run had its slot, so the run itself would run
            # its post-backup scripts now, with or without pre-backup ones.
            # Not the ones a restart interrupted: which of them still had to
            # run is unknown.
            post_scripts_reached = True
            if post_scripts != "interrupted":
                if context is not None:
                    backup_result = (
                        "failure"
                        if self._is_run_cancelled(run_id)
                        else self._plan_backup_result(run_id)
                    )
                    warnings = await self._run_post_backup_scripts(
                        run_id, context, backup_result
                    )
                    await self._report_cleanup_of_cancelled_run(
                        run_id, context, warnings
                    )
                elif post_scripts == "pending":
                    warnings = ["Backup plan no longer exists"]
            run_warnings.extend(warnings)
            self._finalize_run(
                run_id,
                warning_message="; ".join(run_warnings) if run_warnings else None,
            )
            self._record_restart_on_followed_run(run_id, post_scripts)
            db = SessionLocal()
            try:
                status = self._run_status(db, run_id)
            finally:
                db.close()
            if warnings and status in {"failed", "partial"}:
                # `_finalize_run` keeps a warning only on a run that
                # completed: what the pre-backup scripts stopped may still
                # be stopped, and the run says so as after any restart.
                await self._settle_post_hooks_after_restart(run_id, context, warnings)
        except Exception as exc:
            logger.error(
                "Backup plan run could not be followed after the restart",
                run_id=run_id,
                error=str(exc),
            )
            self._mark_run_failed(run_id, str(exc))
            if not post_scripts_reached:
                await self._leave_post_scripts_to_restart_recovery(run_id)

    async def _leave_post_scripts_to_restart_recovery(self, run_id: int) -> None:
        """A followed run that failed before its post-backup scripts: what
        its pre-backup scripts stopped is still stopped. The run says so,
        which is how a later restart finds it again, and the recovery of
        post-backup scripts after a restart takes it from here (it waits for
        the run's work and runs them with the failure result)."""
        pending = False

        def work(db: Session) -> None:
            nonlocal pending
            run = db.get(BackupPlanRun, run_id)
            if run is None or run.status in ACTIVE_PLAN_RUN_STATUSES:
                return
            if _post_backup_scripts_after_restart(db, run_id) != "pending":
                return
            _mark_post_backup_scripts_unsettled(run)
            pending = True

        try:
            _write_bookkeeping(work)
        except Exception as exc:
            logger.error(
                "Could not record the post-backup scripts still to run",
                run_id=run_id,
                error=str(exc),
            )
            return
        if pending:
            await self._run_post_hooks_after_restart(run_id)

    @staticmethod
    def _pre_backup_warnings(run_id: int) -> list[str]:
        """What the run's pre-backup scripts left to say: the messages of
        those that ended with a warning (an agent script's exit code 1) or
        failed without stopping the run, from the executions that recorded
        them. A backup of the run went on, so each was one it could go on
        after."""
        db = SessionLocal()
        try:
            return [
                message
                for (message,) in db.query(ScriptExecution.error_message)
                .filter(
                    ScriptExecution.backup_plan_run_id == run_id,
                    ScriptExecution.hook_type.in_(PRE_BACKUP_SCRIPT_HOOK_TYPES),
                    ScriptExecution.status.in_(("warning", "failed")),
                    ScriptExecution.error_message.isnot(None),
                )
                .order_by(ScriptExecution.id)
            ]
        finally:
            db.close()

    @staticmethod
    def _active_repository_ids(run_id: int) -> list[int]:
        db = SessionLocal()
        try:
            return [
                child_id
                for (child_id,) in db.query(BackupPlanRunRepository.id).filter(
                    BackupPlanRunRepository.backup_plan_run_id == run_id,
                    BackupPlanRunRepository.status.in_(tuple(ACTIVE_PLAN_RUN_STATUSES)),
                    BackupPlanRunRepository.backup_operation_id.isnot(None),
                )
            ]
        finally:
            db.close()

    async def _follow_agent_backup_after_restart(
        self, run_id: int, context: Optional[PlanRunContext], child_id: int
    ) -> None:
        db = SessionLocal()
        try:
            child = db.get(BackupPlanRunRepository, child_id)
            repo = db.get(Repository, child.repository_id) if child else None
            backup_job = (
                resolve_backup_job(db, child.backup_operation_id) if child else None
            )
            if child is None or repo is None or backup_job is None:
                return
            repository_id = repo.id
            operation_id = child.backup_operation_id
            # End the read, as the commit before this wait in
            # `_execute_repository` does: the session holds no pooled
            # connection while the backup runs.
            db.rollback()
            try:
                await self._see_repository_backup_through(
                    db, run_id, context, child, repo, backup_job, operation_id
                )
            except Exception as exc:
                db.rollback()
                self._mark_repository_failed(run_id, repository_id, failure_text(exc))
                raise
        finally:
            db.close()

    @staticmethod
    def _record_restart_on_followed_run(
        run_id: int, post_scripts: Optional[str]
    ) -> None:
        """Say on a followed run what the restart cost it: the repositories
        it never started, and post-backup scripts the restart interrupted."""

        def work(db: Session) -> None:
            run = db.get(BackupPlanRun, run_id)
            if run is None or run.status == "cancelled":
                return
            if not run.error_message and any(
                child.error_message == CONTAINER_RESTARTED_DURING_BACKUP
                for child in run.repositories
            ):
                run.error_message = CONTAINER_RESTARTED_DURING_BACKUP
            if post_scripts == "interrupted":
                _mark_post_backup_scripts_unsettled(run)

        _write_bookkeeping(work)

    async def _run_inline_maintenance(
        self,
        db: Session,
        backup_job: Any,
        operation: Operation,
        run_id: int,
        step: Callable[[], Awaitable[Any]],
    ) -> None:
        """Drive one inline maintenance operation to a terminal status.

        The router writes the status itself when the step runs. When it
        raises instead (an agent job refused by admission, a lost database),
        the operation the plan created `running` would otherwise stay that
        way and block the repository until the next restart: it is closed
        with the cause unless an agent is still working on it, the backup's
        maintenance state records the failed step, and the error propagates
        so the repository's run ends failed with that cause, as it did
        before, instead of starting the next step on a repository whose
        state is unknown."""
        operation_id, kind = operation.id, operation.kind
        try:
            await step()
        except Exception as exc:
            closed = await fail_inline_maintenance(db, operation, exc)
            try:
                backup_job.maintenance_status = f"{kind}_failed"
                db.commit()
            except Exception as commit_error:
                # the cause below must reach the run, not this commit's error
                db.rollback()
                logger.warning(
                    "Could not record the failed maintenance step",
                    run_id=run_id,
                    operation_id=operation_id,
                    error=str(commit_error),
                )
            logger.error(
                "Backup plan maintenance step failed",
                run_id=run_id,
                operation_id=operation_id,
                kind=kind,
                operation_closed=closed,
                error=str(exc),
            )
            raise
        db.refresh(operation)
        finish_inline_maintenance(db, operation)

    async def _run_maintenance(
        self,
        db: Session,
        backup_job: Any,
        repo: Repository,
        context: PlanRunContext,
        run_id: int,
    ) -> str:
        # The first failed step's label outlives later steps, so a run with
        # a failed prune does not end up reading "maintenance_completed".
        failed_status = None
        check_ok = True
        warned = False

        def record_step(
            kind: str, job: Operation, succeeded: Any = ("completed",)
        ) -> bool:
            nonlocal failed_status
            ok = job.status in succeeded
            if not ok:
                failed_status = failed_status or f"{kind}_failed"
            backup_job.maintenance_status = failed_status or f"{kind}_completed"
            db.commit()
            return ok

        if context.run_prune_after:
            if self._is_run_cancelled(run_id):
                return "cancelled"
            prune_job = start_inline_maintenance(
                db,
                repo,
                "prune",
                params={
                    "keep_hourly": context.prune_keep_hourly,
                    "keep_daily": context.prune_keep_daily,
                    "keep_weekly": context.prune_keep_weekly,
                    "keep_monthly": context.prune_keep_monthly,
                    "keep_quarterly": context.prune_keep_quarterly,
                    "keep_yearly": context.prune_keep_yearly,
                    "keep_within": context.prune_keep_within,
                    "scheduled_prune": False,
                },
                user_id=None,
                run_id=backup_job.operation.run_id,
                depends_on_id=backup_job.id,
            )
            backup_job.maintenance_status = "running_prune"
            db.commit()

            async def prune_step():
                # Resolved here, inside the step, so a refusal (another
                # source's archives match too, an agent too old for the
                # filter) closes the prune row failed with its reason
                # instead of pruning every archive (issue #1549).
                match_archives = (
                    plan_prune_match(
                        db,
                        SimpleNamespace(
                            id=context.plan_id,
                            name=context.plan_name,
                            archive_name_template=context.archive_name_template,
                        ),
                        repo,
                    )
                    if context.prune_scope_to_plan
                    else None
                )
                await BorgRouter(repo).prune(
                    job_id=prune_job.id,
                    keep_hourly=context.prune_keep_hourly,
                    keep_daily=context.prune_keep_daily,
                    keep_weekly=context.prune_keep_weekly,
                    keep_monthly=context.prune_keep_monthly,
                    keep_quarterly=context.prune_keep_quarterly,
                    keep_yearly=context.prune_keep_yearly,
                    dry_run=False,
                    keep_within=context.prune_keep_within,
                    match_archives=match_archives,
                    is_cancelled=lambda: self._is_run_cancelled(run_id),
                    wait_for_read_work=True,
                )

            await self._run_inline_maintenance(
                db, backup_job, prune_job, run_id, prune_step
            )
            if self._is_run_cancelled(run_id):
                return "cancelled"
            record_step("prune", prune_job)

        if context.run_compact_after and compact_due(
            context.system_role, repo.last_compact, datetime.utcnow()
        ):
            if self._is_run_cancelled(run_id):
                return "cancelled"
            compact_job = start_inline_maintenance(
                db,
                repo,
                "compact",
                params={"scheduled_compact": False},
                user_id=None,
                run_id=backup_job.operation.run_id,
                depends_on_id=backup_job.id,
            )
            backup_job.maintenance_status = "running_compact"
            db.commit()
            await self._run_inline_maintenance(
                db,
                backup_job,
                compact_job,
                run_id,
                lambda: BorgRouter(repo).compact(
                    compact_job.id,
                    is_cancelled=lambda: self._is_run_cancelled(run_id),
                    wait_for_read_work=True,
                ),
            )
            if self._is_run_cancelled(run_id):
                return "cancelled"
            record_step("compact", compact_job)

        if context.run_check_after:
            if self._is_run_cancelled(run_id):
                return "cancelled"
            check_job = start_inline_maintenance(
                db,
                repo,
                "check",
                params={
                    "scheduled_check": False,
                    "max_duration": context.check_max_duration,
                    "extra_flags": context.check_extra_flags,
                },
                user_id=None,
                run_id=backup_job.operation.run_id,
                depends_on_id=backup_job.id,
            )
            backup_job.maintenance_status = "running_check"
            db.commit()
            await self._run_inline_maintenance(
                db,
                backup_job,
                check_job,
                run_id,
                lambda: BorgRouter(repo).check(check_job.id),
            )
            if self._is_run_cancelled(run_id):
                return "cancelled"
            check_ok = record_step("check", check_job)

        # Last, so a repository the check just failed is not restore-checked.
        if context.run_restore_check_after and check_ok:
            if self._is_run_cancelled(run_id):
                return "cancelled"
            restore_check_job = start_inline_maintenance(
                db,
                repo,
                "restore_check",
                params={
                    # The archive this run just wrote, not whatever is newest.
                    "archive_name": (backup_job.operation.params or {}).get(
                        "archive_name"
                    ),
                    # The id Borg reported for it, when the backup recorded
                    # one: a Borg 2 series shares the name (#1232).
                    "archive_id": backup_job.archive_id,
                    "probe_paths": repo.restore_check_paths,
                    "full_archive": bool(repo.restore_check_full_archive),
                    "scheduled_restore_check": False,
                },
                user_id=None,
                run_id=backup_job.operation.run_id,
                depends_on_id=backup_job.id,
            )
            backup_job.maintenance_status = "running_restore_check"
            db.commit()
            await self._run_inline_maintenance(
                db,
                backup_job,
                restore_check_job,
                run_id,
                lambda: self._restore_check_until_cancelled(
                    db, repo, restore_check_job.id, run_id
                ),
            )
            if self._is_run_cancelled(run_id):
                return "cancelled"
            # borg's warning exit still restored; the run says so
            warned = restore_check_job.status == "completed_with_warnings"
            record_step("restore_check", restore_check_job, SUCCESS_BACKUP_STATUSES)

        if backup_job.maintenance_status and not failed_status:
            backup_job.maintenance_status = "maintenance_completed"
            db.commit()
        return "completed_with_warnings" if failed_status or warned else "completed"

    async def _restore_check_until_cancelled(
        self, db: Session, repo: Repository, operation_id: int, run_id: int
    ) -> None:
        """Run the restore check, stopping it if the plan run is cancelled.
        `cancel_run` only reaches the backup, which is done by now, and a
        full-archive extract can run for hours."""
        from app.services.operations.executors.maintenance import (
            cancel_agent_operation_job,
        )
        from app.services.repository_executor import is_agent_executor

        task = asyncio.ensure_future(
            restore_check_service.execute_restore_check(operation_id, repo.id)
        )
        stopped = False
        while not task.done():
            await asyncio.wait({task}, timeout=RESTORE_CHECK_CANCEL_POLL_SECONDS)
            if task.done() or stopped or not self._is_run_cancelled(run_id):
                continue
            # False means "ask again": the agent has not taken the job yet.
            if is_agent_executor(repo):
                stopped = await cancel_agent_operation_job(db, repo, operation_id)
                if not stopped:
                    # the check may still be waiting for its turn to list the
                    # archives, before there is a job to cancel
                    await restore_check_service.cancel_restore_check(operation_id)
            else:
                stopped = await restore_check_service.cancel_restore_check(operation_id)
        await task

    def _mark_repository_skipped(self, run_id: int, repository_id: int) -> None:
        """Mark a pending repository child as skipped."""

        def work(db: Session) -> None:
            """Apply the skipped state in a fresh retryable session."""
            _update_children(
                db,
                run_id,
                {"status": "skipped", "completed_at": datetime.utcnow()},
                repository_id=repository_id,
            )

        _write_bookkeeping(work)

    async def _skip_if_agent_offline(
        self, run_id: int, repository_context: RepositoryRunContext
    ) -> bool:
        """Skip the repository when it is an agent's and its agent is away:
        no backup is queued for it and no slot taken (#1331). The skip gets a
        skipped backup operation, as `_fail_repositories` gives a failure
        one, since the dashboard and the repository status read operations
        and never the plan run. It sends no notification: an agent away on
        purpose (a laptop) misses runs as a matter of course, and a
        repository left without a backup for long is what the stale-backup
        monitoring reports."""
        recorded: list[int] = []

        def work(db: Session) -> None:
            """Record the skip in a fresh retryable session."""
            recorded.clear()
            repo = db.get(Repository, repository_context.repository_id)
            if repo is None or not is_agent_executor(repo):
                return
            agent = (
                db.get(AgentMachine, repo.agent_machine_id)
                if repo.agent_machine_id is not None
                else None
            )
            if agent_is_gone(agent) or not agent_is_offline(agent):
                # An agent that is gone, rather than away, is a configuration
                # error: the normal path refuses its backup and reports it.
                return
            now = datetime.utcnow()
            backup_job = create_backup_operation(
                db,
                repo,
                trigger="plan",
                executor="agent",
                backup_plan_run_id=run_id,
                commit=False,
            )
            backup_job.status = "skipped"
            backup_job.operation.skip_reason = AGENT_OFFLINE_SKIP_REASON
            backup_job.error_message = AGENT_OFFLINE_MESSAGE
            backup_job.started_at = now
            backup_job.completed_at = now
            # The same conditional claim as `_update_children`: a child
            # someone cancelled since keeps its status, and the rollback takes
            # the uncommitted operation with it.
            claimed = (
                db.query(BackupPlanRunRepository)
                .filter(
                    BackupPlanRunRepository.backup_plan_run_id == run_id,
                    BackupPlanRunRepository.repository_id == repo.id,
                    BackupPlanRunRepository.status == "pending",
                )
                .update(
                    {
                        BackupPlanRunRepository.status: "skipped",
                        BackupPlanRunRepository.backup_operation_id: backup_job.id,
                        BackupPlanRunRepository.started_at: now,
                        BackupPlanRunRepository.completed_at: now,
                        BackupPlanRunRepository.error_message: AGENT_OFFLINE_MESSAGE,
                    },
                    synchronize_session=False,
                )
            )
            if not claimed:
                db.rollback()
                return
            recorded.append(backup_job.id)

        try:
            _write_bookkeeping(work)
        except Exception as exc:
            # The check must not cost the run: a repository it could not
            # decide on takes the normal path, as it did before (#1331).
            logger.warning(
                "Could not check the repository's agent before its backup",
                run_id=run_id,
                repository_id=repository_context.repository_id,
                error=str(exc),
            )
            return False
        if not recorded:
            return False
        logger.info(
            "Backup plan repository skipped: agent offline",
            run_id=run_id,
            repository_id=repository_context.repository_id,
        )
        db = SessionLocal()
        try:
            operation = db.get(Operation, recorded[0])
            if operation is not None:
                await broadcast_operation_updated(operation, db)
        except Exception as exc:
            # a courtesy to open pages; the skip is recorded
            logger.warning(
                "Failed to broadcast agent offline skip",
                run_id=run_id,
                operation_id=recorded[0],
                error=str(exc),
            )
        finally:
            db.close()
        return True

    def _mark_repository_cancelled(self, run_id: int, repository_id: int) -> None:
        """Mark a pending repository child as cancelled."""

        def work(db: Session) -> None:
            """Apply the cancelled state in a fresh retryable session."""
            _update_children(
                db,
                run_id,
                {
                    "status": "cancelled",
                    "completed_at": datetime.utcnow(),
                    "error_message": CANCELLED_MESSAGE,
                },
                repository_id=repository_id,
            )

        _write_bookkeeping(work)

    def _mark_repository_failed(
        self, run_id: int, repository_id: int, error_message: str
    ) -> list[tuple[int, str]]:
        """Mark a pending or running repository child as failed."""
        return self._fail_repositories(
            run_id,
            error_message,
            repository_id=repository_id,
            # This one runs after the repository's backup raised, so the
            # child is running rather than pending by then.
            from_statuses=("pending", "running"),
        )

    def _mark_pending_repositories_failed(
        self, run_id: int, error_message: str
    ) -> list[tuple[int, str]]:
        """Fail every pending repository child for a plan run."""
        return self._fail_repositories(run_id, error_message)

    def _fail_repositories(
        self,
        run_id: int,
        error_message: str,
        *,
        repository_id: Optional[int] = None,
        from_statuses: tuple[str, ...] = ("pending",),
    ) -> list[tuple[int, str]]:
        """Fail a run's repository children and give each one that has no
        backup operation yet a failed one.

        The dashboard, the repository status and the notifications read
        operations and never the plan run, so a repository that failed before
        its backup was created would otherwise show nowhere. Returns the
        operation id and repository path of each operation created. A
        cancelled run gets none: a cancellation is not a failed backup.
        """
        recorded: list[tuple[int, str]] = []

        def work(db: Session) -> None:
            """Apply the failed state in a fresh retryable session."""
            recorded.clear()
            now = datetime.utcnow()
            values = {
                "status": "failed",
                "completed_at": now,
                "error_message": error_message,
            }
            if self._run_status(db, run_id) == "cancelled":
                _update_children(
                    db,
                    run_id,
                    values,
                    repository_id=repository_id,
                    from_statuses=from_statuses,
                )
                return
            q = db.query(
                BackupPlanRunRepository.id,
                BackupPlanRunRepository.repository_id,
                BackupPlanRunRepository.backup_operation_id,
            ).filter(
                BackupPlanRunRepository.backup_plan_run_id == run_id,
                BackupPlanRunRepository.status.in_(from_statuses),
            )
            if repository_id is not None:
                q = q.filter(BackupPlanRunRepository.repository_id == repository_id)
            for child_id, child_repository_id, operation_id in q.order_by(
                BackupPlanRunRepository.id
            ).all():
                # The same conditional claim as `_update_children`: a child
                # someone cancelled since the read keeps its status and gets
                # no operation.
                claimed = (
                    db.query(BackupPlanRunRepository)
                    .filter(
                        BackupPlanRunRepository.id == child_id,
                        BackupPlanRunRepository.status.in_(from_statuses),
                    )
                    .update(values, synchronize_session=False)
                )
                repo = (
                    db.get(Repository, child_repository_id)
                    if child_repository_id
                    else None
                )
                # A child with an operation failed during or after its
                # backup, which has a row and a notification of its own.
                if not claimed or operation_id is not None or repo is None:
                    continue
                # Created uncommitted and failed at once, so the runner never
                # sees it queued. `started_at` is what the dashboard window
                # filters on; a row without it stays invisible.
                backup_job = create_backup_operation(
                    db,
                    repo,
                    trigger="plan",
                    executor="agent" if is_agent_executor(repo) else "server",
                    backup_plan_run_id=run_id,
                    commit=False,
                )
                backup_job.status = "failed"
                backup_job.error_message = error_message
                backup_job.started_at = now
                backup_job.completed_at = now
                db.query(BackupPlanRunRepository).filter(
                    BackupPlanRunRepository.id == child_id
                ).update(
                    {BackupPlanRunRepository.backup_operation_id: backup_job.id},
                    synchronize_session=False,
                )
                recorded.append((backup_job.id, repo.path))

        _write_bookkeeping(work)
        return recorded

    async def _fail_pending_repositories_before_backup(
        self, run_id: int, context: PlanRunContext, error_message: str
    ) -> None:
        """Fail the repositories of a run a pre-backup script aborted and send
        the backup-failure notification for each."""
        await self._notify_backup_failures(
            run_id,
            context,
            self._mark_pending_repositories_failed(run_id, error_message),
            error_message,
        )

    async def _notify_backup_failures(
        self,
        run_id: int,
        context: PlanRunContext,
        recorded: list[tuple[int, str]],
        error_message: str,
    ) -> None:
        """Announce the operations `_fail_repositories` created: an
        `operation.updated` event, since the runner never saw them and so
        never broadcast them, and the backup-failure notification."""
        if not recorded:
            return
        db = SessionLocal()
        try:
            for operation_id, repository_path in recorded:
                try:
                    operation = db.get(Operation, operation_id)
                    if operation is not None:
                        await broadcast_operation_updated(operation, db)
                except Exception as exc:
                    # the event is a courtesy to open pages; the notification
                    # below must still go out, and the run keeps its reason
                    logger.warning(
                        "Failed to broadcast plan failure operation",
                        run_id=run_id,
                        operation_id=operation_id,
                        error=str(exc),
                    )
                # The broadcast only reads, but a failed read it swallowed
                # itself leaves the transaction aborted; start the
                # notification from a clean one.
                db.rollback()
                try:
                    await notification_service.send_backup_failure(
                        db,
                        repository_path,
                        error_message,
                        operation_id,
                        context.plan_name,
                    )
                except Exception as exc:
                    # a failed write leaves the session unusable for the
                    # repositories still to notify
                    db.rollback()
                    logger.warning(
                        "Failed to send backup failure notification",
                        run_id=run_id,
                        operation_id=operation_id,
                        error=str(exc),
                    )
        finally:
            db.close()

    def _mark_pending_repositories_skipped(
        self, run_id: int, error_message: str
    ) -> None:
        """Skip every pending repository child for a plan run."""

        def work(db: Session) -> None:
            """Apply the skipped state to pending children in a fresh session."""
            _update_children(
                db,
                run_id,
                {
                    "status": "skipped",
                    "completed_at": datetime.utcnow(),
                    "error_message": error_message,
                },
            )

        _write_bookkeeping(work)

    def _plan_backup_result(self, run_id: int) -> str:
        db = SessionLocal()
        try:
            statuses = [
                status
                for (status,) in db.query(BackupPlanRunRepository.status)
                .filter(BackupPlanRunRepository.backup_plan_run_id == run_id)
                .all()
            ]
            if not statuses:
                return "failure"
            if any(_is_failure(status) for status in statuses):
                return "failure"
            if any(status in WARNING_BACKUP_STATUSES for status in statuses):
                return "warning"
            return "success"
        finally:
            db.close()

    def _finalize_run(
        self, run_id: int, *, warning_message: Optional[str] = None
    ) -> None:
        db = SessionLocal()
        try:
            run = (
                db.query(BackupPlanRun)
                .options(joinedload(BackupPlanRun.repositories))
                .filter(BackupPlanRun.id == run_id)
                .first()
            )
            if not run:
                return
            if run.status == "cancelled":
                return
            statuses = [child.status for child in run.repositories]
            if self._all_skipped_for_offline_agents(db, run):
                # Nothing was backed up: a skipped run, which an availability
                # plan's minimum interval does not count as a success.
                run.status = "skipped"
                run.skip_reason = AGENT_OFFLINE_SKIP_REASON
                run.error_message = "; ".join(
                    filter(None, (AGENT_OFFLINE_MESSAGE, warning_message))
                )
                run.completed_at = datetime.utcnow()
                db.commit()
                return
            has_success = any(_is_success(status) for status in statuses)
            has_failure = any(_is_failure(status) for status in statuses)
            has_cancelled = any(status == "cancelled" for status in statuses)
            has_warning = warning_message or any(
                status in WARNING_BACKUP_STATUSES for status in statuses
            )
            if has_cancelled and not has_success:
                run.status = "cancelled"
                run.completed_at = run.completed_at or datetime.utcnow()
                db.commit()
                return
            if has_success and (has_failure or has_cancelled):
                run.status = "partial"
            elif has_failure:
                run.status = "failed"
            elif has_warning:
                run.status = "completed_with_warnings"
            else:
                run.status = "completed"
            if warning_message and run.status == "completed_with_warnings":
                run.error_message = warning_message
            run.completed_at = datetime.utcnow()
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _all_skipped_for_offline_agents(db: Session, run: BackupPlanRun) -> bool:
        """Whether every repository of the run was skipped because its agent
        was away, before the backup started or by the reaper after it was
        queued (#1331)."""
        children = list(run.repositories)
        if not children or any(
            child.status != "skipped" or child.backup_operation_id is None
            for child in children
        ):
            return False
        reasons = {
            reason
            for (reason,) in db.query(Operation.skip_reason).filter(
                Operation.id.in_([child.backup_operation_id for child in children])
            )
        }
        return reasons == {AGENT_OFFLINE_SKIP_REASON}

    @staticmethod
    def _run_status(db: Session, run_id: int) -> Optional[str]:
        return (
            db.query(BackupPlanRun.status).filter(BackupPlanRun.id == run_id).scalar()
        )

    def _is_run_cancelled(self, run_id: int) -> bool:
        db = SessionLocal()
        try:
            return self._run_status(db, run_id) == "cancelled"
        finally:
            db.close()

    def _mark_run_failed(self, run_id: int, error_message: str) -> None:
        """Fail a plan run unless it has already been cancelled."""

        def work(db: Session) -> None:
            """Apply the run failure in a fresh retryable session."""
            run = db.query(BackupPlanRun).filter(BackupPlanRun.id == run_id).first()
            # A cancellation surfaces here as a generic hook/backup failure (the
            # agent script outcome classifies "canceled" as failed and raises).
            # Don't overwrite the run's "cancelled" status with "failed" -- same
            # guard as _finalize_run.
            if run and run.status != "cancelled":
                run.status = "failed"
                run.error_message = error_message
                run.completed_at = datetime.utcnow()

        _write_bookkeeping(work)


backup_plan_execution_service = BackupPlanExecutionService()
