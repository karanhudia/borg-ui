from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload
from functools import partial
from typing import Any, Callable, Coroutine, Dict, List, NoReturn, Optional
from datetime import datetime, timedelta, timezone
import structlog
import asyncio
import contextvars
import itertools

from app.database.database import (
    SessionLocal,
    get_db,
    queries_in_threads,
    run_off_loop,
    run_transaction_off_loop,
)
from app.database.models import (
    Operation,
    User,
    ScheduledJob,
    ScheduledJobRepository,
    AvailabilityScheduleSkip,
    Repository,
    Script,
    SystemSettings,
    BackupPlan,
    BackupPlanRepository,
)
from app.core.authorization import authorize_request
from app.core.borg_major import is_borg2
from app.core.borg_router import BorgRouter
from app.core.features import FEATURES, has_feature
from app.core.security import get_current_user, check_repo_access
from app.config import settings
from app.services.operations.maintenance_start import (
    fail_inline_maintenance,
    finish_inline_maintenance,
    start_inline_maintenance,
)
from app.services.notification_service import notification_service
from app.services.backup_plan_policy import (
    BORG2_FEATURE,
    PLAN_REQUIRED_SKIP_REASON,
    plan_required_message,
)
from app.services.check_scheduler import run_due_scheduled_checks
from app.services.restore_check_scheduler import run_due_scheduled_restore_checks
from app.services.rclone_mirror_scheduler import dispatch_due_scheduled_rclone_mirrors
from app.services.job_admission import (
    ACTIVE_OPERATION_STATUSES,
    OPERATION_BACKUP,
    scheduled_backups_holding_capacity,
    ensure_repository_admission,
    get_scheduled_backup_limit,
    lock_backup_capacity_scope,
)
from app.utils.datetime_utils import serialize_datetime
from app.services.repository_executor import is_agent_executor
from app.services.agent_presence import backups_waiting_for_offline_agent
from app.services.operations.backup_facade import (
    create_backup_operation,
    refresh_backup_job,
    resolve_backup_job,
    wait_out_backup_operation,
)
from app.utils.script_param_secrets import (
    mask_parameter_values,
    script_secret_names_lookup,
    seal_parameter_values,
)
from app.utils.archive_names import build_archive_name
from app.utils.schedule_time import (
    DEFAULT_SCHEDULE_TIMEZONE,
    InvalidScheduleTimezone,
    calculate_next_cron_run,
    calculate_next_cron_runs,
    normalize_schedule_timezone,
    to_utc_naive,
)
from app.services.schedule_availability import (
    DEFAULT_AVAILABILITY_CHECK_INTERVAL_MINUTES,
    repositories_available,
    repository_probe_targets,
    validate_availability_intervals,
)

logger = structlog.get_logger()
router = APIRouter(tags=["schedule"], dependencies=[Depends(authorize_request)])
# This process's scheduled backup runs, by key, each with the id of the
# backup operation it holds now. A schedule of linked repositories holds none
# before its first backup, between two, and after its last, and a backup none
# during its prune and compact; its run still takes a slot then.
_active_scheduled_backup_runs: dict[str, Optional[int]] = {}
# The key of the scheduled run a task belongs to, for the task to note the
# backup it holds.
_scheduled_run_key: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "scheduled_backup_run_key", default=None
)
_linked_run_numbers = itertools.count(1)


def _record_availability_skip(
    db: Session,
    job: ScheduledJob,
    now: datetime,
    *,
    reason: str,
    detail: str,
) -> None:
    """Persist a neutral availability decision for Activity history."""
    db.add(
        AvailabilityScheduleSkip(
            scheduled_job_id=job.id,
            reason=reason,
            detail=detail,
            occurred_at=now,
            next_check_at=job.next_run,
        )
    )


# Pydantic models
from pydantic import BaseModel


class ScheduledJobCreate(BaseModel):
    name: str
    cron_expression: Optional[str] = None
    schedule_mode: str = "cron"
    availability_check_interval_minutes: int = (
        DEFAULT_AVAILABILITY_CHECK_INTERVAL_MINUTES
    )
    min_success_interval_minutes: int = 0
    timezone: Optional[str] = None
    repository: Optional[str] = None  # Legacy single-repo (by path)
    repository_id: Optional[int] = None  # Single-repo (by ID)
    repository_ids: Optional[List[int]] = None  # Multi-repo (list of repo IDs)
    enabled: bool = True
    description: Optional[str] = None
    archive_name_template: Optional[str] = (
        None  # Template for archive names (e.g., "{job_name}-{now}")
    )
    # Multi-repo settings
    run_repository_scripts: bool = (
        False  # Whether to run per-repository pre/post scripts
    )
    pre_backup_script_id: Optional[int] = None  # Schedule-level pre-backup script
    post_backup_script_id: Optional[int] = None  # Schedule-level post-backup script
    pre_backup_script_parameters: Optional[Dict[str, Any]] = (
        None  # Parameters for pre-backup script
    )
    post_backup_script_parameters: Optional[Dict[str, Any]] = (
        None  # Parameters for post-backup script
    )
    # Prune and compact settings
    run_prune_after: bool = False
    run_compact_after: bool = False
    prune_keep_hourly: int = 0
    prune_keep_daily: int = 7
    prune_keep_weekly: int = 4
    prune_keep_monthly: int = 6
    prune_keep_quarterly: int = 0
    prune_keep_yearly: int = 1
    prune_keep_within: Optional[str] = None


class ScheduledJobUpdate(BaseModel):
    name: Optional[str] = None
    cron_expression: Optional[str] = None
    schedule_mode: Optional[str] = None
    availability_check_interval_minutes: Optional[int] = None
    min_success_interval_minutes: Optional[int] = None
    timezone: Optional[str] = None
    repository: Optional[str] = None  # Legacy single-repo (by path)
    repository_id: Optional[int] = None  # Single-repo (by ID)
    repository_ids: Optional[List[int]] = None  # Multi-repo (list of repo IDs)
    enabled: Optional[bool] = None
    description: Optional[str] = None
    archive_name_template: Optional[str] = (
        None  # Template for archive names (e.g., "{job_name}-{now}")
    )
    # Multi-repo settings
    run_repository_scripts: Optional[bool] = None
    pre_backup_script_id: Optional[int] = None
    post_backup_script_id: Optional[int] = None
    pre_backup_script_parameters: Optional[Dict[str, Any]] = (
        None  # Parameters for pre-backup script
    )
    post_backup_script_parameters: Optional[Dict[str, Any]] = (
        None  # Parameters for post-backup script
    )
    # Prune and compact settings
    run_prune_after: Optional[bool] = None
    run_compact_after: Optional[bool] = None
    prune_keep_hourly: Optional[int] = None
    prune_keep_daily: Optional[int] = None
    prune_keep_weekly: Optional[int] = None
    prune_keep_monthly: Optional[int] = None
    prune_keep_quarterly: Optional[int] = None
    prune_keep_yearly: Optional[int] = None
    prune_keep_within: Optional[str] = None


class CronExpression(BaseModel):
    minute: str = "*"
    hour: str = "*"
    day_of_month: str = "*"
    month: str = "*"
    day_of_week: str = "*"
    timezone: Optional[str] = None


def _normalize_prune_keep_within(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _calculate_next_schedule_run(
    cron_expression: str,
    base_time: Optional[datetime] = None,
    schedule_timezone: Optional[str] = None,
) -> datetime:
    return calculate_next_cron_run(cron_expression, base_time, schedule_timezone)


def _next_scheduled_job_run(job: ScheduledJob, now: datetime) -> Optional[datetime]:
    """Return the next due time for cron and availability automations."""
    if job.schedule_mode == "availability":
        return now + timedelta(minutes=job.availability_check_interval_minutes)
    if not job.cron_expression:
        return None
    return _calculate_next_schedule_run(
        job.cron_expression,
        now,
        job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
    )


def _schedule_state(job: ScheduledJob) -> tuple:
    if job.schedule_mode == "availability":
        timing = (
            job.availability_check_interval_minutes,
            job.min_success_interval_minutes,
        )
    else:
        timing = (job.cron_expression, job.timezone or DEFAULT_SCHEDULE_TIMEZONE)
    return (job.schedule_mode, timing)


def _raise_invalid_schedule_timezone(exc: InvalidScheduleTimezone) -> NoReturn:
    raise HTTPException(
        status_code=400,
        detail={
            "key": "backend.errors.schedule.invalidTimezone",
            "params": {"error": str(exc)},
        },
    )


def _count_active_scheduled_backup_runs(db: Optional[Session] = None) -> int:
    """The scheduled backups that take a slot: the runs of this process, one
    each, whatever their backup does now (none yet, one running, one that
    has ended), and the active backups in the database that hold a slot and
    that none of those runs names: one started by hand, or by another
    process. A run whose unfinished backup waits for an agent that is away
    takes none, like that backup everywhere else (#1331).

    A run names its backup before it commits it, so a backup found in the
    database is one its run already names. A run that moves on to its next
    backup while the database is read would be counted with both: the
    database is read again until the runs stay as they were around it."""
    if db is None:
        return len(_active_scheduled_backup_runs)
    for _ in range(3):
        before = dict(_active_scheduled_backup_runs)
        holding = scheduled_backups_holding_capacity(db)
        named = [
            operation_id for operation_id in before.values() if operation_id is not None
        ]
        unfinished = [
            operation_id
            for (operation_id,) in db.query(Operation.id).filter(
                Operation.id.in_(named),
                Operation.status.in_(tuple(ACTIVE_OPERATION_STATUSES)),
            )
        ]
        waiting = backups_waiting_for_offline_agent(db, unfinished)
        runs = dict(_active_scheduled_backup_runs)
        if runs == before:
            break
    taking_a_slot = [
        operation_id for operation_id in runs.values() if operation_id not in waiting
    ]
    return len(taking_a_slot) + len(holding - set(runs.values()))


def _get_scheduler_concurrency_limits(db: Session) -> tuple[int, int]:
    lock_backup_capacity_scope(db)
    settings = db.query(SystemSettings).first()
    max_scheduled_backups = get_scheduled_backup_limit(db)
    max_scheduled_checks = (
        settings.max_concurrent_scheduled_checks
        if settings and settings.max_concurrent_scheduled_checks is not None
        else 4
    )
    return max_scheduled_backups, max_scheduled_checks


def _track_scheduled_backup_task(
    task: asyncio.Task, run_key: str, operation_id: Optional[int] = None
) -> None:
    _active_scheduled_backup_runs[run_key] = operation_id

    def _cleanup(_task: asyncio.Task) -> None:
        _active_scheduled_backup_runs.pop(run_key, None)

    task.add_done_callback(_cleanup)


def _note_backup_of_scheduled_run(operation_id: int) -> None:
    """The scheduled run of this task holds its slot with this backup now."""
    run_key = _scheduled_run_key.get()
    if run_key in _active_scheduled_backup_runs:
        _active_scheduled_backup_runs[run_key] = operation_id


def _dedupe_repository_ids(repository_ids: Optional[List[int]]) -> List[int]:
    if not repository_ids:
        return []

    seen: set[int] = set()
    unique_repo_ids: List[int] = []
    for repo_id in repository_ids:
        if repo_id not in seen:
            seen.add(repo_id)
            unique_repo_ids.append(repo_id)
    return unique_repo_ids


def _ensure_schedule_repository_allowed(repo: Optional[Repository]) -> None:
    if repo and repo.mode == "observe":
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.schedule.observabilityOnlyRepo",
                "params": {"name": repo.name},
            },
        )


def _get_schedule_target_repositories(
    db: Session,
    repository_path: Optional[str],
    repository_id: Optional[int],
    repository_ids: Optional[List[int]],
) -> tuple[Optional[Repository], Optional[Repository], List[Repository], List[int]]:
    legacy_repo = None
    if repository_path:
        legacy_repo = (
            db.query(Repository).filter(Repository.path == repository_path).first()
        )
        _ensure_schedule_repository_allowed(legacy_repo)

    single_repo = None
    if repository_id:
        single_repo = (
            db.query(Repository).filter(Repository.id == repository_id).first()
        )
        if single_repo is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "key": "backend.errors.schedule.repositoryNotFound",
                    "params": {"id": repository_id},
                },
            )
        _ensure_schedule_repository_allowed(single_repo)

    unique_repo_ids = _dedupe_repository_ids(repository_ids)
    multi_repos: List[Repository] = []
    for repo_id in unique_repo_ids:
        repo = db.query(Repository).filter_by(id=repo_id).first()
        if not repo:
            raise HTTPException(
                status_code=404,
                detail={
                    "key": "backend.errors.schedule.repositoryNotFound",
                    "params": {"id": repo_id},
                },
            )
        _ensure_schedule_repository_allowed(repo)
        multi_repos.append(repo)

    return legacy_repo, single_repo, multi_repos, unique_repo_ids


def _require_schedule_payload_access(
    db: Session,
    current_user: User,
    repository_path: Optional[str],
    repository_id: Optional[int],
    repository_ids: Optional[List[int]],
    required_role: str,
) -> tuple[Optional[Repository], Optional[Repository], List[Repository], List[int]]:
    legacy_repo, single_repo, multi_repos, unique_repo_ids = (
        _get_schedule_target_repositories(
            db,
            repository_path,
            repository_id,
            repository_ids,
        )
    )

    for repo in [legacy_repo, single_repo, *multi_repos]:
        if repo:
            check_repo_access(db, current_user, repo, required_role)

    return legacy_repo, single_repo, multi_repos, unique_repo_ids


def _get_schedule_repositories(db: Session, job: ScheduledJob) -> List[Repository]:
    repositories: List[Repository] = []
    seen_ids: set[int] = set()

    if job.repository_id:
        repo = db.query(Repository).filter(Repository.id == job.repository_id).first()
        if repo and repo.id not in seen_ids:
            repositories.append(repo)
            seen_ids.add(repo.id)

    if job.repository:
        repo = db.query(Repository).filter(Repository.path == job.repository).first()
        if repo and repo.id not in seen_ids:
            repositories.append(repo)
            seen_ids.add(repo.id)

    repo_links = (
        db.query(ScheduledJobRepository)
        .filter_by(scheduled_job_id=job.id)
        .order_by(ScheduledJobRepository.execution_order)
        .all()
    )
    for link in repo_links:
        if link.repository_id in seen_ids:
            continue
        repo = db.query(Repository).filter(Repository.id == link.repository_id).first()
        if repo:
            repositories.append(repo)
            seen_ids.add(repo.id)

    return repositories


def _require_schedule_access(
    db: Session, current_user: User, job: ScheduledJob, required_role: str
) -> List[Repository]:
    repositories = _get_schedule_repositories(db, job)

    if not repositories and current_user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={"key": "backend.errors.auth.insufficientPermissions"},
        )

    for repo in repositories:
        check_repo_access(db, current_user, repo, required_role)

    return repositories


def _get_backup_plan_repositories(plan: BackupPlan) -> List[Repository]:
    repositories = []
    for link in sorted(plan.repositories, key=lambda item: item.execution_order):
        if link.enabled and link.repository:
            repositories.append(link.repository)
    return repositories


def _require_backup_plan_schedule_access(
    db: Session, current_user: User, plan: BackupPlan, required_role: str
) -> List[Repository]:
    repositories = _get_backup_plan_repositories(plan)

    if not repositories and current_user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={"key": "backend.errors.auth.insufficientPermissions"},
        )

    for repo in repositories:
        check_repo_access(db, current_user, repo, required_role)

    return repositories


def _resolve_backup_plan_next_run(
    plan: BackupPlan, now: datetime
) -> Optional[datetime]:
    now_utc = to_utc_naive(now)
    if plan.next_run and to_utc_naive(plan.next_run) > now_utc:
        return to_utc_naive(plan.next_run)
    if not plan.cron_expression:
        return None
    try:
        return _calculate_next_schedule_run(
            plan.cron_expression,
            now_utc,
            plan.timezone or DEFAULT_SCHEDULE_TIMEZONE,
        )
    except Exception:
        return None


@router.get("/")
def get_scheduled_jobs(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get all scheduled jobs"""
    try:
        jobs = db.query(ScheduledJob).all()
        result_jobs = []
        secret_names = script_secret_names_lookup(db)

        for job in jobs:
            try:
                _require_schedule_access(db, current_user, job, "viewer")
            except HTTPException:
                continue
            # Get repository_ids from junction table
            repo_links = (
                db.query(ScheduledJobRepository)
                .filter_by(scheduled_job_id=job.id)
                .order_by(ScheduledJobRepository.execution_order)
                .all()
            )

            # Deduplicate repository IDs while preserving order (in case of database corruption)
            if repo_links:
                seen = set()
                repository_ids = []
                for link in repo_links:
                    if link.repository_id not in seen:
                        seen.add(link.repository_id)
                        repository_ids.append(link.repository_id)

                # Log if duplicates were found in database
                if len(repository_ids) != len(repo_links):
                    logger.warning(
                        "Found duplicate repository IDs in junction table",
                        schedule_id=job.id,
                        total_links=len(repo_links),
                        unique_repos=len(repository_ids),
                    )
            else:
                repository_ids = None

            result_jobs.append(
                {
                    "id": job.id,
                    "name": job.name,
                    "cron_expression": job.cron_expression,
                    "schedule_mode": job.schedule_mode,
                    "availability_check_interval_minutes": job.availability_check_interval_minutes,
                    "min_success_interval_minutes": job.min_success_interval_minutes,
                    "timezone": job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                    "repository": job.repository,
                    "repository_id": job.repository_id,
                    "repository_ids": repository_ids,
                    "enabled": job.enabled,
                    "last_run": serialize_datetime(job.last_run),
                    "next_run": serialize_datetime(job.next_run),
                    "created_at": serialize_datetime(job.created_at),
                    "updated_at": serialize_datetime(job.updated_at),
                    "description": job.description,
                    "archive_name_template": job.archive_name_template,
                    # Multi-repo settings
                    "run_repository_scripts": job.run_repository_scripts,
                    "pre_backup_script_id": job.pre_backup_script_id,
                    "post_backup_script_id": job.post_backup_script_id,
                    "pre_backup_script_parameters": mask_parameter_values(
                        job.pre_backup_script_parameters,
                        secret_names(job.pre_backup_script_id),
                    ),
                    "post_backup_script_parameters": mask_parameter_values(
                        job.post_backup_script_parameters,
                        secret_names(job.post_backup_script_id),
                    ),
                    # Prune and compact settings
                    "run_prune_after": job.run_prune_after,
                    "run_compact_after": job.run_compact_after,
                    "prune_keep_hourly": job.prune_keep_hourly,
                    "prune_keep_daily": job.prune_keep_daily,
                    "prune_keep_weekly": job.prune_keep_weekly,
                    "prune_keep_monthly": job.prune_keep_monthly,
                    "prune_keep_quarterly": job.prune_keep_quarterly,
                    "prune_keep_yearly": job.prune_keep_yearly,
                    "prune_keep_within": job.prune_keep_within,
                    "last_prune": serialize_datetime(job.last_prune),
                    "last_compact": serialize_datetime(job.last_compact),
                }
            )

        return {"success": True, "jobs": result_jobs}
    except Exception as e:
        logger.error("Failed to get scheduled jobs", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedRetrieveScheduledJobs",
                "params": {"error": str(e)},
            },
        )


@router.post("/")
async def create_scheduled_job(
    job_data: ScheduledJobCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new scheduled job"""
    try:
        _, _, _, unique_repo_ids = _require_schedule_payload_access(
            db,
            current_user,
            job_data.repository,
            job_data.repository_id,
            job_data.repository_ids,
            "operator",
        )
        logger.info(
            "STEP 0: Schedule creation request received",
            job_name=job_data.name,
            user=current_user.username,
            repository_ids=job_data.repository_ids,
            repository_id=job_data.repository_id,
            repository=job_data.repository,
        )

        # Check for orphaned schedules (diagnostic)
        try:
            # Find schedules with no junction entries
            all_schedules = db.query(ScheduledJob).all()
            orphaned_schedules = []

            for sched in all_schedules:
                junction_count = (
                    db.query(ScheduledJobRepository)
                    .filter_by(scheduled_job_id=sched.id)
                    .count()
                )

                # Check if this is a multi-repo schedule (has repository_ids but no legacy fields)
                is_multi_repo = not sched.repository_id and not sched.repository

                if is_multi_repo and junction_count == 0:
                    orphaned_schedules.append(
                        {
                            "id": sched.id,
                            "name": sched.name,
                            "created_at": str(sched.created_at)
                            if hasattr(sched, "created_at")
                            else None,
                        }
                    )

            if orphaned_schedules:
                logger.warning(
                    "STEP 0.1: Found orphaned schedules in database",
                    count=len(orphaned_schedules),
                    orphaned=orphaned_schedules[:5],
                )  # Limit to first 5
            else:
                logger.info("STEP 0.1: No orphaned schedules found in database")

            # Check for orphaned junction entries (entries pointing to non-existent schedules)
            # AND clean them up immediately to prevent UNIQUE constraint errors
            all_junction_entries = db.query(ScheduledJobRepository).all()
            orphaned_junctions_objects = []  # Store actual objects for deletion
            orphaned_junctions_info = []  # Store info for logging

            for junction in all_junction_entries:
                schedule_exists = (
                    db.query(ScheduledJob)
                    .filter_by(id=junction.scheduled_job_id)
                    .first()
                )
                if not schedule_exists:
                    orphaned_junctions_objects.append(
                        junction
                    )  # Save object for deletion
                    orphaned_junctions_info.append(
                        {
                            "id": junction.id,
                            "scheduled_job_id": junction.scheduled_job_id,
                            "repository_id": junction.repository_id,
                            "execution_order": junction.execution_order,
                        }
                    )

            if orphaned_junctions_info:
                logger.error(
                    "STEP 0.2: Found orphaned junction entries (pointing to deleted schedules)",
                    count=len(orphaned_junctions_info),
                    orphaned=orphaned_junctions_info[:10],
                )  # Limit to first 10

                # STEP 0.3: Clean up orphans immediately (don't wait for migration)
                logger.warning(
                    "STEP 0.3: Cleaning up orphaned junction entries before creating schedule",
                    count=len(orphaned_junctions_objects),
                )

                for junction in orphaned_junctions_objects:
                    db.delete(junction)

                db.commit()
                logger.info(
                    "STEP 0.3: Orphaned junction entries cleaned up successfully"
                )
            else:
                logger.info("STEP 0.2: No orphaned junction entries found")

        except Exception as check_error:
            logger.warning(
                "STEP 0.4: Could not check/clean orphaned data", error=str(check_error)
            )
            # Continue anyway - the atomic transaction + rollback will protect us

        if job_data.schedule_mode not in {"cron", "availability"}:
            raise HTTPException(
                status_code=422, detail={"key": "backend.errors.schedule.invalidMode"}
            )
        try:
            validate_availability_intervals(
                job_data.availability_check_interval_minutes,
                job_data.min_success_interval_minutes,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"key": "backend.errors.schedule.invalidAvailabilityInterval"},
            ) from exc

        # Validate timezone for both trigger types. Cron parsing only applies
        # to the fixed-time trigger; availability schedules start polling now.
        try:
            schedule_timezone = normalize_schedule_timezone(job_data.timezone)
            if job_data.schedule_mode == "availability":
                next_run = to_utc_naive(datetime.now(timezone.utc))
            else:
                if not job_data.cron_expression:
                    raise ValueError("cron expression is required")
                next_run = _calculate_next_schedule_run(
                    job_data.cron_expression, schedule_timezone=schedule_timezone
                )
        except InvalidScheduleTimezone as e:
            _raise_invalid_schedule_timezone(e)
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.schedule.invalidCronExpression",
                    "params": {"error": str(e)},
                },
            )

        # Check if job name already exists
        existing_job = (
            db.query(ScheduledJob).filter(ScheduledJob.name == job_data.name).first()
        )
        if existing_job:
            raise HTTPException(
                status_code=400, detail={"key": "backend.errors.schedule.jobNameExists"}
            )

        if job_data.repository_ids:
            logger.info(
                "STEP 1: Received repository_ids from frontend",
                repository_ids=job_data.repository_ids,
                count=len(job_data.repository_ids),
                job_name=job_data.name,
            )

            # Log deduplication results
            if len(unique_repo_ids) != len(job_data.repository_ids):
                logger.warning(
                    "STEP 2: Removed duplicate repository IDs",
                    original=job_data.repository_ids,
                    cleaned=unique_repo_ids,
                    removed_count=len(job_data.repository_ids) - len(unique_repo_ids),
                )
            else:
                logger.info(
                    "STEP 2: No duplicates found, using all repository IDs",
                    unique_repo_ids=unique_repo_ids,
                )

        # Create scheduled job
        secret_names = script_secret_names_lookup(db)
        scheduled_job = ScheduledJob(
            name=job_data.name,
            cron_expression=(
                job_data.cron_expression if job_data.schedule_mode == "cron" else None
            ),
            schedule_mode=job_data.schedule_mode,
            availability_check_interval_minutes=job_data.availability_check_interval_minutes,
            min_success_interval_minutes=job_data.min_success_interval_minutes,
            timezone=schedule_timezone,
            repository=job_data.repository,  # Legacy
            repository_id=job_data.repository_id,  # Single-repo by ID
            enabled=job_data.enabled,
            next_run=next_run,
            description=job_data.description,
            archive_name_template=job_data.archive_name_template,
            # Multi-repo settings
            run_repository_scripts=job_data.run_repository_scripts,
            pre_backup_script_id=job_data.pre_backup_script_id,
            post_backup_script_id=job_data.post_backup_script_id,
            pre_backup_script_parameters=seal_parameter_values(
                job_data.pre_backup_script_parameters,
                secret_names(job_data.pre_backup_script_id),
            ),
            post_backup_script_parameters=seal_parameter_values(
                job_data.post_backup_script_parameters,
                secret_names(job_data.post_backup_script_id),
            ),
            # Prune and compact settings
            run_prune_after=job_data.run_prune_after,
            run_compact_after=job_data.run_compact_after,
            prune_keep_hourly=job_data.prune_keep_hourly,
            prune_keep_daily=job_data.prune_keep_daily,
            prune_keep_weekly=job_data.prune_keep_weekly,
            prune_keep_monthly=job_data.prune_keep_monthly,
            prune_keep_quarterly=job_data.prune_keep_quarterly,
            prune_keep_yearly=job_data.prune_keep_yearly,
            prune_keep_within=_normalize_prune_keep_within(job_data.prune_keep_within),
        )

        logger.info(
            "STEP 3: Adding ScheduledJob to database",
            job_name=job_data.name,
            repository_field=job_data.repository,
            repository_id_field=job_data.repository_id,
        )

        db.add(scheduled_job)
        db.flush()  # Assign ID without committing
        db.refresh(scheduled_job)

        logger.info(
            "STEP 4: ScheduledJob flushed (ID assigned, not committed yet)",
            schedule_id=scheduled_job.id,
            schedule_name=scheduled_job.name,
        )

        # Create junction table entries for multi-repo schedule with deduplicated list
        if unique_repo_ids:
            # Check if there are any existing junction entries for this schedule_id (shouldn't be any)
            existing_entries = (
                db.query(ScheduledJobRepository)
                .filter_by(scheduled_job_id=scheduled_job.id)
                .all()
            )

            if existing_entries:
                logger.error(
                    "STEP 5: UNEXPECTED - Found existing junction entries for newly created schedule!",
                    schedule_id=scheduled_job.id,
                    existing_count=len(existing_entries),
                    existing_entries=[
                        (e.repository_id, e.execution_order) for e in existing_entries
                    ],
                )
            else:
                logger.info(
                    "STEP 5: No existing junction entries (as expected)",
                    schedule_id=scheduled_job.id,
                )

            logger.info(
                "STEP 6: Creating junction table entries",
                schedule_id=scheduled_job.id,
                repository_ids=unique_repo_ids,
                count=len(unique_repo_ids),
            )
            for order, repo_id in enumerate(unique_repo_ids):
                logger.debug(
                    "STEP 6.%d: Creating junction entry",
                    order,
                    schedule_id=scheduled_job.id,
                    repository_id=repo_id,
                    execution_order=order,
                )

                repo_link = ScheduledJobRepository(
                    scheduled_job_id=scheduled_job.id,
                    repository_id=repo_id,
                    execution_order=order,
                )
                db.add(repo_link)

            # Check what's pending in the session before commit
            pending_entries = [
                obj for obj in db.new if isinstance(obj, ScheduledJobRepository)
            ]
            logger.info(
                "STEP 7: Junction entries in session before COMMIT",
                count=len(pending_entries),
                entries=[
                    (e.scheduled_job_id, e.repository_id, e.execution_order)
                    for e in pending_entries
                ],
            )

            # Commit everything together (schedule + junction entries) - atomic transaction
            db.commit()

            logger.info(
                "STEP 8: Schedule and junction entries committed successfully (ATOMIC COMMIT)",
                schedule_id=scheduled_job.id,
                repo_count=len(unique_repo_ids),
            )

            # Verify what was actually saved
            saved_entries = (
                db.query(ScheduledJobRepository)
                .filter_by(scheduled_job_id=scheduled_job.id)
                .all()
            )
            logger.info(
                "STEP 9: Verification - Junction entries in database after commit",
                schedule_id=scheduled_job.id,
                saved_count=len(saved_entries),
                saved_entries=[
                    (e.repository_id, e.execution_order) for e in saved_entries
                ],
            )
        else:
            # No multi-repo setup (legacy single-repo), commit now
            db.commit()
            logger.info(
                "STEP 5: Legacy single-repo schedule committed",
                schedule_id=scheduled_job.id,
            )

        logger.info(
            "Scheduled job created", name=job_data.name, user=current_user.username
        )

        return {
            "success": True,
            "message": "backend.success.schedule.scheduledJobCreated",
            "job": {
                "id": scheduled_job.id,
                "name": scheduled_job.name,
                "cron_expression": scheduled_job.cron_expression,
                "schedule_mode": scheduled_job.schedule_mode,
                "availability_check_interval_minutes": (
                    scheduled_job.availability_check_interval_minutes
                ),
                "min_success_interval_minutes": (
                    scheduled_job.min_success_interval_minutes
                ),
                "timezone": scheduled_job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                "repository": scheduled_job.repository,
                "enabled": scheduled_job.enabled,
                "next_run": serialize_datetime(scheduled_job.next_run),
            },
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        # Capture schedule_id BEFORE rollback (to avoid PendingRollbackError when accessing .id)
        schedule_id_for_logging = None
        try:
            if "scheduled_job" in locals() and hasattr(scheduled_job, "id"):
                schedule_id_for_logging = scheduled_job.id
        except:
            pass  # Ignore if we can't get the ID

        db.rollback()  # Rollback any partial changes
        error_msg = str(e)
        error_type = type(e).__name__

        # Comprehensive error logging
        logger.error(
            "ERROR: Failed to create scheduled job - rolled back transaction",
            error_type=error_type,
            error_msg=error_msg,
            job_name=job_data.name,
            received_repository_ids=job_data.repository_ids,
            unique_repository_ids=unique_repo_ids
            if "unique_repo_ids" in locals()
            else None,
            schedule_id=schedule_id_for_logging,
        )

        # Check for UNIQUE constraint error
        if "UNIQUE constraint failed" in error_msg:
            logger.error(
                "ERROR: UNIQUE constraint violation detected",
                full_error=error_msg,
                job_data=job_data.dict(),
            )

            # Note: Cannot query database after rollback (would cause PendingRollbackError)
            # The diagnostic logs in STEP 5 already show existing entries

            raise HTTPException(
                status_code=500,
                detail={
                    "key": "backend.errors.schedule.dbConstraintError",
                    "params": {"error": error_msg},
                },
            )

        logger.error("Failed to create scheduled job", error=error_msg)
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedCreateScheduledJob",
                "params": {"error": error_msg},
            },
        )


@router.get("/cron-presets")
def get_cron_presets(current_user: User = Depends(get_current_user)):
    """Get common cron expression presets"""
    presets = [
        {
            "name": "Every Minute",
            "expression": "* * * * *",
            "description": "Run every minute",
        },
        {
            "name": "Every 5 Minutes",
            "expression": "*/5 * * * *",
            "description": "Run every 5 minutes",
        },
        {
            "name": "Every 15 Minutes",
            "expression": "*/15 * * * *",
            "description": "Run every 15 minutes",
        },
        {
            "name": "Every Hour",
            "expression": "0 * * * *",
            "description": "Run every hour",
        },
        {
            "name": "Every 6 Hours",
            "expression": "0 */6 * * *",
            "description": "Run every 6 hours",
        },
        {
            "name": "Daily at Midnight",
            "expression": "0 0 * * *",
            "description": "Run daily at midnight",
        },
        {
            "name": "Daily at 2 AM",
            "expression": "0 2 * * *",
            "description": "Run daily at 2 AM",
        },
        {
            "name": "Weekly on Sunday",
            "expression": "0 0 * * 0",
            "description": "Run weekly on Sunday at midnight",
        },
        {
            "name": "Monthly on 1st",
            "expression": "0 0 1 * *",
            "description": "Run monthly on the 1st at midnight",
        },
        {
            "name": "Weekdays at 9 AM",
            "expression": "0 9 * * 1-5",
            "description": "Run weekdays at 9 AM",
        },
        {
            "name": "Weekends at 6 AM",
            "expression": "0 6 * * 0,6",
            "description": "Run weekends at 6 AM",
        },
    ]

    return {"success": True, "presets": presets}


@router.get("/upcoming-jobs")
def get_upcoming_jobs(
    hours: int = Query(24, description="Hours to look ahead"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get upcoming scheduled jobs"""
    try:
        jobs = db.query(ScheduledJob).filter(ScheduledJob.enabled == True).all()
        upcoming_jobs = []

        now = to_utc_naive(datetime.now(timezone.utc))
        end_time = now + timedelta(hours=hours)

        for job in jobs:
            try:
                _require_schedule_access(db, current_user, job, "viewer")
                next_run = _calculate_next_schedule_run(
                    job.cron_expression,
                    now,
                    job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                )

                if next_run <= end_time:
                    repo_links = (
                        db.query(ScheduledJobRepository)
                        .filter_by(scheduled_job_id=job.id)
                        .order_by(ScheduledJobRepository.execution_order)
                        .all()
                    )
                    repository_ids = [link.repository_id for link in repo_links]
                    upcoming_jobs.append(
                        {
                            "id": job.id,
                            "type": "schedule",
                            "name": job.name,
                            "repository": job.repository,
                            "repository_id": job.repository_id,
                            "repository_ids": repository_ids,
                            "next_run": serialize_datetime(next_run),
                            "cron_expression": job.cron_expression,
                            "timezone": job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                        }
                    )
            except:
                continue

        plans = (
            db.query(BackupPlan)
            .options(
                joinedload(BackupPlan.repositories).joinedload(
                    BackupPlanRepository.repository
                )
            )
            .filter(
                BackupPlan.enabled == True,
                BackupPlan.schedule_enabled == True,
            )
            .all()
        )
        for plan in plans:
            try:
                repositories = _require_backup_plan_schedule_access(
                    db, current_user, plan, "viewer"
                )
                next_run = _resolve_backup_plan_next_run(plan, now)
                if not next_run or next_run > end_time:
                    continue

                upcoming_jobs.append(
                    {
                        "id": plan.id,
                        "type": "backup_plan",
                        "name": plan.name,
                        "repository": None,
                        "repository_id": None,
                        "repository_ids": [repo.id for repo in repositories],
                        "next_run": serialize_datetime(next_run),
                        "cron_expression": plan.cron_expression,
                        "timezone": plan.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                    }
                )
            except Exception:
                continue

        # Sort by next run time
        upcoming_jobs.sort(key=lambda x: x["next_run"])

        return {"success": True, "upcoming_jobs": upcoming_jobs, "hours_ahead": hours}
    except Exception as e:
        logger.error("Failed to get upcoming jobs", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedGetUpcomingJobs",
                "params": {"error": str(e)},
            },
        )


@router.get("/{job_id}")
def get_scheduled_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get scheduled job details"""
    try:
        job = db.query(ScheduledJob).filter(ScheduledJob.id == job_id).first()
        if not job:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.schedule.scheduledJobNotFound"},
            )
        _require_schedule_access(db, current_user, job, "viewer")

        # Calculate next run times
        try:
            next_runs = [
                serialize_datetime(next_dt)
                for next_dt in calculate_next_cron_runs(
                    job.cron_expression,
                    count=5,
                    schedule_timezone=job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                )
            ]
        except:
            next_runs = []

        return {
            "success": True,
            "job": {
                "id": job.id,
                "name": job.name,
                "cron_expression": job.cron_expression,
                "schedule_mode": job.schedule_mode,
                "availability_check_interval_minutes": job.availability_check_interval_minutes,
                "min_success_interval_minutes": job.min_success_interval_minutes,
                "timezone": job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                "repository": job.repository,
                "enabled": job.enabled,
                "last_run": serialize_datetime(job.last_run),
                "next_run": serialize_datetime(job.next_run),
                "next_runs": next_runs,
                "created_at": serialize_datetime(job.created_at),
                "updated_at": serialize_datetime(job.updated_at),
                "description": job.description,
                "archive_name_template": job.archive_name_template,
                # Prune and compact settings
                "run_prune_after": job.run_prune_after,
                "run_compact_after": job.run_compact_after,
                "prune_keep_hourly": job.prune_keep_hourly,
                "prune_keep_daily": job.prune_keep_daily,
                "prune_keep_weekly": job.prune_keep_weekly,
                "prune_keep_monthly": job.prune_keep_monthly,
                "prune_keep_quarterly": job.prune_keep_quarterly,
                "prune_keep_yearly": job.prune_keep_yearly,
                "prune_keep_within": job.prune_keep_within,
                "last_prune": serialize_datetime(job.last_prune),
                "last_compact": serialize_datetime(job.last_compact),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get scheduled job", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedRetrieveScheduledJob",
                "params": {"error": str(e)},
            },
        )


@router.put("/{job_id}")
async def update_scheduled_job(
    job_id: int,
    job_data: ScheduledJobUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update scheduled job"""
    try:
        job = db.query(ScheduledJob).filter(ScheduledJob.id == job_id).first()
        if not job:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.schedule.scheduledJobNotFound"},
            )
        _require_schedule_access(db, current_user, job, "operator")

        _, _, _, unique_repo_ids = _require_schedule_payload_access(
            db,
            current_user,
            job_data.repository,
            job_data.repository_id,
            job_data.repository_ids,
            "operator",
        )

        # Update fields
        if job_data.name is not None:
            # Check if name already exists
            existing_job = (
                db.query(ScheduledJob)
                .filter(ScheduledJob.name == job_data.name, ScheduledJob.id != job_id)
                .first()
            )
            if existing_job:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.schedule.jobNameExists"},
                )
            job.name = job_data.name

        schedule_fields_sent = (
            job_data.cron_expression is not None
            or "timezone" in job_data.model_fields_set
            or job_data.schedule_mode is not None
            or job_data.availability_check_interval_minutes is not None
            or job_data.min_success_interval_minutes is not None
        )
        next_run_recomputed = False
        if schedule_fields_sent:
            next_schedule_mode = job_data.schedule_mode or job.schedule_mode
            next_check_interval = (
                job_data.availability_check_interval_minutes
                if job_data.availability_check_interval_minutes is not None
                else job.availability_check_interval_minutes
            )
            next_min_success_interval = (
                job_data.min_success_interval_minutes
                if job_data.min_success_interval_minutes is not None
                else job.min_success_interval_minutes
            )
            if next_schedule_mode not in {"cron", "availability"}:
                raise HTTPException(
                    status_code=422,
                    detail={"key": "backend.errors.schedule.invalidMode"},
                )
            try:
                validate_availability_intervals(
                    next_check_interval, next_min_success_interval
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "key": "backend.errors.schedule.invalidAvailabilityInterval"
                    },
                ) from exc
            try:
                next_schedule_timezone = normalize_schedule_timezone(
                    job_data.timezone
                    if "timezone" in job_data.model_fields_set
                    else job.timezone
                )
                if next_schedule_mode == "availability":
                    next_cron_expression = None
                    next_run = to_utc_naive(datetime.now(timezone.utc))
                else:
                    next_cron_expression = (
                        job_data.cron_expression
                        if job_data.cron_expression is not None
                        else job.cron_expression
                    )
                    if not next_cron_expression:
                        raise ValueError("cron expression is required")
                    next_run = _calculate_next_schedule_run(
                        next_cron_expression, schedule_timezone=next_schedule_timezone
                    )
            except InvalidScheduleTimezone as e:
                _raise_invalid_schedule_timezone(e)
            except Exception as e:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.schedule.invalidCronExpression",
                        "params": {"error": str(e)},
                    },
                )

            previous_schedule = _schedule_state(job)
            job.cron_expression = next_cron_expression
            job.schedule_mode = next_schedule_mode
            job.availability_check_interval_minutes = next_check_interval
            job.min_success_interval_minutes = next_min_success_interval
            job.timezone = next_schedule_timezone
            # An unchanged schedule keeps its next_run: recomputing it from now
            # would skip a run that is already due but not yet dispatched.
            if job.next_run is None or _schedule_state(job) != previous_schedule:
                job.next_run = next_run
                next_run_recomputed = True

        if job_data.repository is not None:
            job.repository = job_data.repository

        was_enabled = job.enabled

        if job_data.enabled is not None:
            job.enabled = job_data.enabled
            if job.enabled and not was_enabled and not next_run_recomputed:
                try:
                    job.next_run = (
                        to_utc_naive(datetime.now(timezone.utc))
                        if job.schedule_mode == "availability"
                        else _calculate_next_schedule_run(
                            job.cron_expression,
                            schedule_timezone=job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                        )
                    )
                except InvalidScheduleTimezone as e:
                    _raise_invalid_schedule_timezone(e)
                except Exception as e:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.schedule.invalidCronExpression",
                            "params": {"error": str(e)},
                        },
                    )

        if job_data.description is not None:
            job.description = job_data.description

        if job_data.archive_name_template is not None:
            job.archive_name_template = job_data.archive_name_template

        # Update prune and compact settings
        if job_data.run_prune_after is not None:
            job.run_prune_after = job_data.run_prune_after

        if job_data.run_compact_after is not None:
            job.run_compact_after = job_data.run_compact_after

        if job_data.prune_keep_hourly is not None:
            job.prune_keep_hourly = job_data.prune_keep_hourly

        if job_data.prune_keep_daily is not None:
            job.prune_keep_daily = job_data.prune_keep_daily

        if job_data.prune_keep_weekly is not None:
            job.prune_keep_weekly = job_data.prune_keep_weekly

        if job_data.prune_keep_monthly is not None:
            job.prune_keep_monthly = job_data.prune_keep_monthly

        if job_data.prune_keep_quarterly is not None:
            job.prune_keep_quarterly = job_data.prune_keep_quarterly

        if job_data.prune_keep_yearly is not None:
            job.prune_keep_yearly = job_data.prune_keep_yearly

        if "prune_keep_within" in job_data.model_fields_set:
            job.prune_keep_within = _normalize_prune_keep_within(
                job_data.prune_keep_within
            )

        # Update multi-repo settings
        if job_data.repository_id is not None:
            job.repository_id = job_data.repository_id

        if job_data.run_repository_scripts is not None:
            job.run_repository_scripts = job_data.run_repository_scripts

        if "pre_backup_script_id" in job_data.model_fields_set:
            job.pre_backup_script_id = job_data.pre_backup_script_id

        if "post_backup_script_id" in job_data.model_fields_set:
            job.post_backup_script_id = job_data.post_backup_script_id

        # Password values are stored encrypted; `***` keeps the stored one.
        secret_names = script_secret_names_lookup(db)
        if job_data.pre_backup_script_parameters is not None:
            job.pre_backup_script_parameters = seal_parameter_values(
                job_data.pre_backup_script_parameters,
                secret_names(job.pre_backup_script_id),
                job.pre_backup_script_parameters,
            )

        if job_data.post_backup_script_parameters is not None:
            job.post_backup_script_parameters = seal_parameter_values(
                job_data.post_backup_script_parameters,
                secret_names(job.post_backup_script_id),
                job.post_backup_script_parameters,
            )

        # Handle repository_ids update (multi-repo)
        if job_data.repository_ids is not None:
            # Log if duplicates were found
            if len(unique_repo_ids) != len(job_data.repository_ids):
                logger.warning(
                    "Removed duplicate repository IDs from request",
                    original=job_data.repository_ids,
                    cleaned=unique_repo_ids,
                )

            # Delete existing junction table entries
            db.query(ScheduledJobRepository).filter_by(scheduled_job_id=job_id).delete()

            # Create new junction table entries with deduplicated list
            for order, repo_id in enumerate(unique_repo_ids):
                repo_link = ScheduledJobRepository(
                    scheduled_job_id=job_id,
                    repository_id=repo_id,
                    execution_order=order,
                )
                db.add(repo_link)

            logger.info(
                "Updated multi-repo schedule",
                schedule_id=job_id,
                repo_count=len(unique_repo_ids),
            )

        job.updated_at = datetime.now(timezone.utc)
        db.commit()

        logger.info("Scheduled job updated", job_id=job_id, user=current_user.username)

        return {
            "success": True,
            "message": "backend.success.schedule.scheduledJobUpdated",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()  # Rollback any partial changes
        logger.error(
            "Failed to update scheduled job - rolled back transaction", error=str(e)
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedUpdateScheduledJob",
                "params": {"error": str(e)},
            },
        )


@router.delete("/{job_id}")
def delete_scheduled_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete scheduled job (operator or admin only)"""
    try:
        job = db.query(ScheduledJob).filter(ScheduledJob.id == job_id).first()
        if not job:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.schedule.scheduledJobNotFound"},
            )
        _require_schedule_access(db, current_user, job, "operator")

        # Step 1: Set scheduled_job_id to NULL for every backup linked to this
        # schedule. This preserves backup history while breaking the link.
        db.query(Operation).filter_by(scheduled_job_id=job_id).update(
            {"scheduled_job_id": None}, synchronize_session=False
        )

        # Step 2: Manually delete junction table entries
        # (CASCADE doesn't work if tables were created before foreign keys were enabled)
        db.query(ScheduledJobRepository).filter_by(scheduled_job_id=job_id).delete()

        # Step 3: Now delete the schedule
        db.delete(job)
        db.commit()

        logger.info("Scheduled job deleted", job_id=job_id, user=current_user.username)

        return {
            "success": True,
            "message": "backend.success.schedule.scheduledJobDeleted",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error("Failed to delete scheduled job", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedDeleteScheduledJob",
                "params": {"error": str(e)},
            },
        )


@router.post("/{job_id}/toggle")
def toggle_scheduled_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Toggle scheduled job enabled/disabled state"""
    try:
        job = db.query(ScheduledJob).filter(ScheduledJob.id == job_id).first()
        if not job:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.schedule.scheduledJobNotFound"},
            )
        _require_schedule_access(db, current_user, job, "operator")

        job.enabled = not job.enabled
        if job.enabled:
            try:
                job.next_run = (
                    to_utc_naive(datetime.now(timezone.utc))
                    if job.schedule_mode == "availability"
                    else _calculate_next_schedule_run(
                        job.cron_expression,
                        schedule_timezone=job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
                    )
                )
            except InvalidScheduleTimezone as e:
                _raise_invalid_schedule_timezone(e)
            except Exception as e:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.schedule.invalidCronExpression",
                        "params": {"error": str(e)},
                    },
                )
        job.updated_at = datetime.now(timezone.utc)
        db.commit()

        logger.info(
            "Scheduled job toggled",
            job_id=job_id,
            enabled=job.enabled,
            user=current_user.username,
        )

        message = (
            "backend.success.schedule.scheduledJobEnabled"
            if job.enabled
            else "backend.success.schedule.scheduledJobDisabled"
        )
        return {"success": True, "message": message, "enabled": job.enabled}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to toggle scheduled job", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedToggleScheduledJob",
                "params": {"error": str(e)},
            },
        )


@router.post("/{job_id}/duplicate")
async def duplicate_scheduled_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Duplicate a scheduled job with a new name"""
    try:
        # Get the original job
        original_job = db.query(ScheduledJob).filter(ScheduledJob.id == job_id).first()
        if not original_job:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.schedule.scheduledJobNotFound"},
            )
        _require_schedule_access(db, current_user, original_job, "operator")

        # Generate a unique name for the copy
        base_name = f"Copy of {original_job.name}"
        new_name = base_name
        counter = 1

        while db.query(ScheduledJob).filter(ScheduledJob.name == new_name).first():
            counter += 1
            new_name = f"{base_name} ({counter})"

        # Calculate the appropriate first run for the duplicate.
        try:
            next_run = (
                to_utc_naive(datetime.now(timezone.utc))
                if original_job.schedule_mode == "availability"
                else _calculate_next_schedule_run(
                    original_job.cron_expression,
                    schedule_timezone=original_job.timezone
                    or DEFAULT_SCHEDULE_TIMEZONE,
                )
            )
        except InvalidScheduleTimezone as e:
            _raise_invalid_schedule_timezone(e)
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.schedule.invalidCronExpression",
                    "params": {"error": str(e)},
                },
            )

        # Create the duplicate job
        duplicated_job = ScheduledJob(
            name=new_name,
            cron_expression=original_job.cron_expression,
            schedule_mode=original_job.schedule_mode,
            availability_check_interval_minutes=(
                original_job.availability_check_interval_minutes
            ),
            min_success_interval_minutes=original_job.min_success_interval_minutes,
            timezone=original_job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
            repository=original_job.repository,
            repository_id=original_job.repository_id,
            enabled=False,  # Disable by default
            next_run=next_run,
            description=original_job.description,
            archive_name_template=original_job.archive_name_template,
            run_repository_scripts=original_job.run_repository_scripts,
            pre_backup_script_id=original_job.pre_backup_script_id,
            post_backup_script_id=original_job.post_backup_script_id,
            run_prune_after=original_job.run_prune_after,
            run_compact_after=original_job.run_compact_after,
            prune_keep_hourly=original_job.prune_keep_hourly,
            prune_keep_daily=original_job.prune_keep_daily,
            prune_keep_weekly=original_job.prune_keep_weekly,
            prune_keep_monthly=original_job.prune_keep_monthly,
            prune_keep_quarterly=original_job.prune_keep_quarterly,
            prune_keep_yearly=original_job.prune_keep_yearly,
            prune_keep_within=original_job.prune_keep_within,
        )

        db.add(duplicated_job)
        db.flush()  # Assign ID without committing
        db.refresh(duplicated_job)

        # Copy multi-repo associations if they exist
        original_repo_links = (
            db.query(ScheduledJobRepository)
            .filter_by(scheduled_job_id=job_id)
            .order_by(ScheduledJobRepository.execution_order)
            .all()
        )

        if original_repo_links:
            # Deduplicate repository IDs while preserving order
            seen = set()
            unique_repo_links = []
            for link in original_repo_links:
                if link.repository_id not in seen:
                    seen.add(link.repository_id)
                    unique_repo_links.append(link)

            # Log if duplicates were found
            if len(unique_repo_links) != len(original_repo_links):
                logger.warning(
                    "Removed duplicate repository entries from original schedule",
                    original_job_id=job_id,
                    original_count=len(original_repo_links),
                    unique_count=len(unique_repo_links),
                    removed_count=len(original_repo_links) - len(unique_repo_links),
                )

            # Create junction entries with deduplicated list
            for order, link in enumerate(unique_repo_links):
                new_link = ScheduledJobRepository(
                    scheduled_job_id=duplicated_job.id,
                    repository_id=link.repository_id,
                    execution_order=order,  # Use sequential order
                )
                db.add(new_link)

            # Commit everything together (schedule + junction entries)
            db.commit()
            logger.info(
                "Duplicated multi-repo associations",
                original_job_id=job_id,
                new_job_id=duplicated_job.id,
                repo_count=len(unique_repo_links),
            )
        else:
            # No multi-repo associations (legacy single-repo), commit now
            db.commit()

        logger.info(
            "Scheduled job duplicated",
            original_job_id=job_id,
            new_job_id=duplicated_job.id,
            new_name=new_name,
            user=current_user.username,
        )

        return {
            "success": True,
            "message": "backend.success.schedule.scheduledJobDuplicated",
            "job": {
                "id": duplicated_job.id,
                "name": duplicated_job.name,
                "enabled": duplicated_job.enabled,
                "cron_expression": duplicated_job.cron_expression,
                "timezone": duplicated_job.timezone or DEFAULT_SCHEDULE_TIMEZONE,
            },
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()  # Rollback any partial changes
        logger.error(
            "Failed to duplicate scheduled job - rolled back transaction", error=str(e)
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedDuplicateScheduledJob",
                "params": {"error": str(e)},
            },
        )


@router.post("/{job_id}/run-now")
@queries_in_threads
async def run_scheduled_job_now(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Run a scheduled job immediately"""
    # The database work runs in a thread, which leaves the work it committed
    # in `to_launch`. The tasks start on the loop they belong to, once the
    # thread is done: also when it failed after the commit, or this request
    # was cancelled meanwhile.
    to_launch: list[Callable[[], Coroutine[Any, Any, None]]] = []

    def prepare() -> dict[str, Any]:
        from app.database.models import Repository

        job = db.query(ScheduledJob).filter(ScheduledJob.id == job_id).first()
        if not job:
            raise HTTPException(
                status_code=404,
                detail={"key": "backend.errors.schedule.scheduledJobNotFound"},
            )

        # Check if this is a multi-repo schedule or single-repo schedule
        repo_links = (
            db.query(ScheduledJobRepository).filter_by(scheduled_job_id=job.id).all()
        )
        _require_schedule_access(db, current_user, job, "operator")

        if repo_links:
            # Multi-repository schedule
            logger.info(
                "Running multi-repo schedule manually",
                job_id=job_id,
                repo_count=len(repo_links),
            )

            # Update last run time BEFORE starting task
            job.last_run = datetime.now(timezone.utc)
            job.updated_at = datetime.now(timezone.utc)
            db.commit()

            # Pass job_id instead of job object to avoid session issues
            to_launch.append(partial(execute_multi_repo_schedule_by_id, job_id))

            return {
                "message": "backend.success.schedule.scheduledJobStartedMulti",
                "status": "pending",
            }

        elif job.repository or job.repository_id:
            # Single-repository schedule (legacy or new format)
            # Get repository by path (legacy) or ID (new)
            if job.repository_id:
                repo = db.query(Repository).filter_by(id=job.repository_id).first()
            else:
                repo = (
                    db.query(Repository)
                    .filter(Repository.path == job.repository)
                    .first()
                )

            if not repo:
                raise HTTPException(
                    status_code=404,
                    detail={"key": "backend.errors.schedule.repositoryNotFound"},
                )

            ensure_repository_admission(db, repo, OPERATION_BACKUP)

            # Generate archive name
            _now = datetime.now()
            archive_name = build_archive_name(
                job_name=job.name,
                repo_name=repo.name,
                template=job.archive_name_template or None,
                timestamp=_now.strftime("%Y-%m-%dT%H:%M:%S"),
                date=_now.strftime("%Y-%m-%d"),
                time_str=_now.strftime("%H:%M:%S"),
                unix_timestamp=str(int(_now.timestamp())),
                stable_series=getattr(repo, "borg_version", 1) == 2,
            )

            backup_job = create_backup_operation(
                db,
                repo,
                trigger="schedule",
                executor=_backup_executor(repo),
                params={"archive_name": archive_name},
                scheduled_job_id=job.id,
            )

            # Execute backup with optional prune/compact asynchronously (non-blocking)
            to_launch.append(
                partial(
                    execute_scheduled_backup_with_maintenance,
                    backup_job.id,
                    repo.path,
                    job.id,
                    archive_name=archive_name,
                )
            )

            # Update last run time
            job.last_run = datetime.now(timezone.utc)
            job.updated_at = datetime.now(timezone.utc)
            db.commit()

            logger.info(
                "Scheduled job run manually",
                job_id=job_id,
                user=current_user.username,
                backup_job_id=backup_job.id,
            )

            started = {
                "job_id": backup_job.id,
                "status": "pending",
                "message": "backend.success.schedule.scheduledJobStarted",
            }
            db.rollback()  # the read is over: the connection goes back
            return started
        else:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.schedule.noRepositoriesConfigured"},
            )

    def prepare_in_one_transaction() -> dict[str, Any]:
        try:
            return prepare()
        except BaseException:
            # the admission's lock is not kept across a turn of the loop
            db.rollback()
            raise

    try:
        return await run_off_loop(prepare_in_one_transaction)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to run scheduled job", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedRunScheduledJob",
                "params": {"error": str(e)},
            },
        )
    finally:
        for work in to_launch:
            asyncio.create_task(work())


@router.post("/validate-cron")
def validate_cron_expression(
    cron_data: CronExpression, current_user: User = Depends(get_current_user)
):
    """Validate and preview cron expression"""
    try:
        # Build cron expression
        cron_expr = f"{cron_data.minute} {cron_data.hour} {cron_data.day_of_month} {cron_data.month} {cron_data.day_of_week}"

        # Validate timezone and cron expression
        try:
            schedule_timezone = normalize_schedule_timezone(cron_data.timezone)
            next_runs = [
                serialize_datetime(next_dt)
                for next_dt in calculate_next_cron_runs(
                    cron_expr,
                    count=10,
                    schedule_timezone=schedule_timezone,
                )
            ]
        except InvalidScheduleTimezone as e:
            return {
                "success": False,
                "error": str(e),
                "cron_expression": cron_expr,
            }
        except Exception as e:
            return {
                "success": False,
                "error": f"Invalid cron expression: {str(e)}",
                "cron_expression": cron_expr,
            }

        return {
            "success": True,
            "cron_expression": cron_expr,
            "timezone": schedule_timezone,
            "next_runs": next_runs,
            # croniter does not provide a stable human-readable description API
            # across versions. Return a safe fallback instead of failing the endpoint.
            "description": cron_expr,
        }
    except Exception as e:
        logger.error("Failed to validate cron expression", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.schedule.failedValidateCronExpression",
                "params": {"error": str(e)},
            },
        )


# Background task to check and run scheduled jobs
async def run_script_from_library(
    script: Script,
    db: Session,
    job_id: int = None,
    repository: Optional[Repository] = None,
    hook_type: Optional[str] = None,
    backup_result: Optional[str] = None,
    script_parameters: Optional[Dict[str, str]] = None,
):
    """Execute a script from the library

    Args:
        script: Script object from database
        db: Database session
        job_id: Optional backup job ID for context
        repository: Optional repository for BORG_UI_ variables
        hook_type: Optional hook type ('pre-backup' or 'post-backup')
        backup_result: Optional backup result ('success', 'failure', 'warning')
        script_parameters: Optional parameter values for the script
    """
    from app.services.script_executor import execute_script
    from app.services.template_service import get_system_variables
    from app.utils.script_params import SYSTEM_VARIABLE_PREFIX
    from app.core.security import decrypt_secret
    from pathlib import Path
    import os
    import json

    try:
        logger.info(
            "Executing schedule script", script_id=script.id, script_name=script.name
        )

        # Read script content from file
        full_path = Path(settings.data_dir) / "scripts" / script.file_path
        if not full_path.exists():
            raise Exception(f"Script file not found: {script.file_path}")
        script_content = full_path.read_text()

        # Build environment with system variables
        script_env = os.environ.copy()

        # Add BORG_UI_ system variables if repository context is provided
        if repository or hook_type or backup_result or job_id:
            system_vars = get_system_variables(
                repository_id=repository.id if repository else None,
                repository_name=repository.name if repository else None,
                repository_path=repository.path if repository else None,
                backup_status=backup_result,
                hook_type=hook_type,
                job_id=job_id,
            )
            script_env.update(system_vars)
            logger.info(
                "Added system variables to schedule script environment",
                script_id=script.id,
                system_vars=list(system_vars.keys()),
            )

        # Add script parameters if provided (always apply defaults even when script_parameters is None)
        if script.parameters:
            try:
                parameters = json.loads(script.parameters)

                for param_def in parameters:
                    param_name = param_def["name"]

                    # Skip system variables - they're already set above
                    if param_name.startswith(SYSTEM_VARIABLE_PREFIX):
                        continue

                    param_type = param_def.get("type", "text")
                    default_value = param_def.get("default", "")

                    # Get value from script_parameters or use default
                    value = (script_parameters or {}).get(param_name, default_value)

                    # Decrypt password-type parameters
                    if param_type == "password" and value:
                        try:
                            value = decrypt_secret(value)
                        except Exception as e:
                            logger.error(
                                "Failed to decrypt password parameter",
                                param_name=param_name,
                                error=str(e),
                            )
                            raise

                    # Add to environment
                    script_env[param_name] = value or ""

                logger.info(
                    "Added script parameters to environment",
                    script_id=script.id,
                    param_count=len(parameters),
                )
            except Exception as e:
                logger.error(
                    "Failed to prepare script parameters",
                    script_id=script.id,
                    error=str(e),
                )
                raise

        # Execute script with environment
        result = await execute_script(
            script=script_content,
            timeout=float(script.timeout),
            env=script_env,
            context=f"schedule:{script.name}",
        )

        if not result.get("success"):
            raise Exception(
                f"Script {script.name} failed: {result.get('stderr', 'Unknown error')}"
            )

        return result
    except Exception as e:
        logger.error("Script execution failed", script_name=script.name, error=str(e))
        raise


async def execute_multi_repo_schedule_by_id(scheduled_job_id: int):
    """Execute a multi-repository scheduled backup by job ID

    This wrapper function creates its own database session to avoid
    DetachedInstanceError when called from async tasks.

    Args:
        scheduled_job_id: The ScheduledJob ID to execute
    """
    # Create new database session for this async task
    db = SessionLocal()
    try:
        # Load the scheduled job
        scheduled_job = (
            db.query(ScheduledJob).filter(ScheduledJob.id == scheduled_job_id).first()
        )
        if not scheduled_job:
            logger.error("Scheduled job not found", scheduled_job_id=scheduled_job_id)
            return

        # Execute the multi-repo schedule
        await execute_multi_repo_schedule(scheduled_job, db)
    finally:
        db.close()


def _backup_executor(repository: Repository) -> str:
    """The executor a schedule's backup of `repository` runs on, chosen from
    the repository as the manual route and backup plans do (#1388)."""
    return "agent" if is_agent_executor(repository) else "server"


async def execute_multi_repo_schedule(scheduled_job: ScheduledJob, db: Session):
    """Execute a multi-repository scheduled backup

    Args:
        scheduled_job: The ScheduledJob object
        db: Database session
    """
    from app.database.models import Repository

    logger.info(
        "Executing multi-repo schedule",
        schedule_id=scheduled_job.id,
        name=scheduled_job.name,
    )

    # Get all repositories for this schedule (ordered)
    repo_links = (
        db.query(ScheduledJobRepository)
        .filter_by(scheduled_job_id=scheduled_job.id)
        .order_by(ScheduledJobRepository.execution_order)
        .all()
    )

    if not repo_links:
        logger.error(
            "No repositories found for multi-repo schedule",
            schedule_id=scheduled_job.id,
        )
        return

    repositories = []
    for link in repo_links:
        repo = db.query(Repository).filter_by(id=link.repository_id).first()
        if repo:
            repositories.append(repo)
        else:
            logger.warning("Repository not found", repo_id=link.repository_id)

    if not repositories:
        logger.error(
            "No valid repositories found for schedule", schedule_id=scheduled_job.id
        )
        return

    # Its pre-backup scripts do not run under the post-backup hooks a
    # restart left to run for an earlier backup of one of its repositories
    # (#1429).
    from app.services.backup_service import backup_service

    for repo in repositories:
        await backup_service.wait_for_post_hooks_after_restart(repository_id=repo.id)

    # 1. Run schedule-level pre-backup script (ONCE)
    if scheduled_job.pre_backup_script_id:
        try:
            script = (
                db.query(Script)
                .filter_by(id=scheduled_job.pre_backup_script_id)
                .first()
            )
            if script:
                # Execute schedule-level pre-backup script with parameters
                result = await run_script_from_library(
                    script=script,
                    db=db,
                    hook_type="pre-backup",
                    script_parameters=scheduled_job.pre_backup_script_parameters,
                )
                logger.info(
                    "Pre-backup script completed",
                    script_name=script.name,
                    exit_code=result.get("exit_code"),
                    stdout=result.get("stdout"),
                    stderr=result.get("stderr"),
                )
            else:
                logger.warning(
                    "Pre-backup script not found",
                    script_id=scheduled_job.pre_backup_script_id,
                )
        except Exception as e:
            logger.error("Pre-backup script failed, aborting schedule", error=str(e))
            return  # Abort entire schedule if pre-backup script fails

    # 2. Execute backups for each repository sequentially
    backup_jobs = []

    # Generate timestamp once for this schedule execution (with milliseconds for uniqueness)
    now = datetime.now()
    timestamp_now = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[
        :-3
    ]  # Include milliseconds (3 digits)
    timestamp_date = now.strftime("%Y-%m-%d")
    timestamp_time = now.strftime("%H:%M:%S")
    timestamp_unix = str(int(now.timestamp() * 1000))  # Unix timestamp in milliseconds

    for repo in repositories:
        try:
            logger.info(
                "Starting backup for repository",
                repo_name=repo.name,
                repo_path=repo.path,
            )

            ensure_repository_admission(db, repo, OPERATION_BACKUP)

            # Generate archive name
            archive_name = build_archive_name(
                job_name=scheduled_job.name,
                repo_name=repo.name,
                template=scheduled_job.archive_name_template or None,
                timestamp=timestamp_now,
                date=timestamp_date,
                time_str=timestamp_time,
                unix_timestamp=timestamp_unix,
                stable_series=getattr(repo, "borg_version", 1) == 2,
            )

            # The backup runs the repository's own pre/post-backup scripts
            # around `borg create` (on the agent for an agent repository), so
            # its pre-backup scripts end before the backup reads the sources
            # (#1431). The schedule flag controls whether the backup runs them.
            backup_job = create_backup_operation(
                db,
                repo,
                trigger="schedule",
                executor=_backup_executor(repo),
                params={
                    "archive_name": archive_name,
                    "skip_hooks": not scheduled_job.run_repository_scripts,
                },
                scheduled_job_id=scheduled_job.id,
                commit=False,
            )
            backup_jobs.append(backup_job)

            # A read of the backup that fails is waited out: its maintenance
            # follows the backup, not the read. The wait polls on a session of
            # its own, so this one ends its transaction first: a connection
            # held idle for the whole backup is one the runner cannot use, and
            # one a database may close under it. The id is read first: the
            # commit expires the row. The run names its backup before the
            # commit: the scheduler's count finds it in one place or both.
            operation_id = backup_job.id
            _note_backup_of_scheduled_run(operation_id)
            db.commit()
            from app.services.operations.enqueue import wake_runner

            wake_runner()  # a queued operation is committed only now
            await wait_out_backup_operation(operation_id)

            # Run prune/compact if enabled and backup succeeded
            refresh_backup_job(db, backup_job)
            if backup_job.status in ["completed", "completed_with_warnings"]:
                # A prune step that raised leaves the repository in a state the
                # next step cannot rely on: its agent may still be pruning (the
                # wait gave up), so compact is skipped for this run.
                maintenance_aborted = False
                # Run prune if enabled
                if scheduled_job.run_prune_after:
                    prune_job = None
                    try:
                        logger.info("Running scheduled prune", repository=repo.path)
                        prune_job = start_inline_maintenance(
                            db,
                            repo,
                            "prune",
                            params={
                                "keep_hourly": scheduled_job.prune_keep_hourly,
                                "keep_daily": scheduled_job.prune_keep_daily,
                                "keep_weekly": scheduled_job.prune_keep_weekly,
                                "keep_monthly": scheduled_job.prune_keep_monthly,
                                "keep_quarterly": scheduled_job.prune_keep_quarterly,
                                "keep_yearly": scheduled_job.prune_keep_yearly,
                                "keep_within": scheduled_job.prune_keep_within,
                                "scheduled_prune": True,
                            },
                            user_id=None,
                            run_id=backup_job.operation.run_id,
                            depends_on_id=backup_job.id,
                        )

                        # Update backup job status to show prune is running
                        backup_job.maintenance_status = "running_prune"
                        db.commit()

                        await BorgRouter(repo).prune(
                            job_id=prune_job.id,
                            keep_hourly=scheduled_job.prune_keep_hourly,
                            keep_daily=scheduled_job.prune_keep_daily,
                            keep_weekly=scheduled_job.prune_keep_weekly,
                            keep_monthly=scheduled_job.prune_keep_monthly,
                            keep_quarterly=scheduled_job.prune_keep_quarterly,
                            keep_yearly=scheduled_job.prune_keep_yearly,
                            dry_run=False,
                            keep_within=scheduled_job.prune_keep_within,
                            # an agent backup's archive listing may still
                            # hold the repository: wait it out, as plans do
                            wait_for_read_work=True,
                        )

                        # Refresh job to get updated status
                        db.refresh(prune_job)
                        finish_inline_maintenance(db, prune_job)

                        if prune_job.status == "completed":
                            scheduled_job.last_prune = datetime.now(timezone.utc)
                            backup_job.maintenance_status = "prune_completed"
                            db.commit()
                            logger.info(
                                "Scheduled prune completed", repository=repo.path
                            )
                        else:
                            backup_job.maintenance_status = "prune_failed"
                            db.commit()
                            logger.error(
                                "Scheduled prune failed",
                                repository=repo.path,
                                error=prune_job.error_message,
                            )
                    except Exception as e:
                        # Ensure maintenance_status is always cleared even if commit fails
                        try:
                            # Close the prune operation if it was created; it
                            # rolls the session back, so it goes first.
                            if prune_job is not None:
                                await fail_inline_maintenance(db, prune_job, e)
                            backup_job.maintenance_status = "prune_failed"
                            db.commit()
                        except Exception as commit_error:
                            logger.error(
                                "Failed to update prune status", error=str(commit_error)
                            )
                            # If commit fails, at least clear the running status in memory
                            backup_job.maintenance_status = None
                        maintenance_aborted = True
                        logger.error(
                            "Scheduled prune failed", repository=repo.path, error=str(e)
                        )

                # Run compact if enabled
                if scheduled_job.run_compact_after and not maintenance_aborted:
                    compact_job = None
                    try:
                        logger.info("Running scheduled compact", repository=repo.path)
                        compact_job = start_inline_maintenance(
                            db,
                            repo,
                            "compact",
                            params={"scheduled_compact": True},
                            user_id=None,
                            run_id=backup_job.operation.run_id,
                            depends_on_id=backup_job.id,
                        )

                        # Update backup job status to show compact is running
                        backup_job.maintenance_status = "running_compact"
                        db.commit()

                        await BorgRouter(repo).compact(
                            compact_job.id, wait_for_read_work=True
                        )

                        # Refresh job to get updated status
                        db.refresh(compact_job)
                        finish_inline_maintenance(db, compact_job)

                        if compact_job.status == "completed":
                            scheduled_job.last_compact = datetime.now(timezone.utc)
                            backup_job.maintenance_status = "compact_completed"
                            db.commit()
                            logger.info(
                                "Scheduled compact completed", repository=repo.path
                            )
                        else:
                            backup_job.maintenance_status = "compact_failed"
                            db.commit()
                            logger.error(
                                "Scheduled compact failed",
                                repository=repo.path,
                                error=compact_job.error_message,
                            )
                    except Exception as e:
                        # Ensure maintenance_status is always cleared even if commit fails
                        try:
                            # Close the compact operation if it was created; it
                            # rolls the session back, so it goes first.
                            if compact_job is not None:
                                await fail_inline_maintenance(db, compact_job, e)
                            backup_job.maintenance_status = "compact_failed"
                            db.commit()
                        except Exception as commit_error:
                            logger.error(
                                "Failed to update compact status",
                                error=str(commit_error),
                            )
                            backup_job.maintenance_status = None
                        logger.error(
                            "Scheduled compact failed",
                            repository=repo.path,
                            error=str(e),
                        )

            logger.info(
                "Backup completed for repository",
                repo_name=repo.name,
                status=backup_job.status,
            )

        except HTTPException as e:
            if e.status_code == 409:
                logger.info(
                    "Deferring multi-repo scheduled backup for active repository work",
                    schedule_id=scheduled_job.id,
                    repo_name=repo.name,
                    repo_path=repo.path,
                )
                raise
            logger.error(
                "Backup failed for repository", repo_name=repo.name, error=str(e)
            )
            # Continue with next repository even if this one fails
        except Exception as e:
            logger.error(
                "Backup failed for repository", repo_name=repo.name, error=str(e)
            )
            # Continue with next repository even if this one fails

    # 3. Run schedule-level post-backup script (ONCE, always runs)
    if scheduled_job.post_backup_script_id:
        try:
            script = (
                db.query(Script)
                .filter_by(id=scheduled_job.post_backup_script_id)
                .first()
            )
            if script:
                # Execute schedule-level post-backup script with parameters
                result = await run_script_from_library(
                    script=script,
                    db=db,
                    hook_type="post-backup",
                    script_parameters=scheduled_job.post_backup_script_parameters,
                )
                logger.info(
                    "Post-backup script completed",
                    script_name=script.name,
                    exit_code=result.get("exit_code"),
                    stdout=result.get("stdout"),
                    stderr=result.get("stderr"),
                )
            else:
                logger.warning(
                    "Post-backup script not found",
                    script_id=scheduled_job.post_backup_script_id,
                )
        except Exception as e:
            logger.error("Post-backup script failed", error=str(e))
            # Post-script failure doesn't affect job completion

    logger.info(
        "Multi-repo schedule completed",
        schedule_id=scheduled_job.id,
        total_repos=len(repositories),
        completed_jobs=len(
            [
                j
                for j in backup_jobs
                if j.status in ["completed", "completed_with_warnings"]
            ]
        ),
    )


async def execute_scheduled_backup_with_maintenance(
    backup_job_id: int,
    repository_path: str,
    scheduled_job_id: int,
    archive_name: str = None,
):
    """Execute backup and optionally run prune/compact after successful backup

    Args:
        backup_job_id: Backup job ID
        repository_path: Repository path
        scheduled_job_id: Scheduled job ID
        archive_name: Optional custom archive name
    """
    from app.database.models import Repository

    db = next(get_db())
    try:
        # The runner dispatches the row; wait for the verdict it writes. A
        # read that fails is waited out, or prune/compact would never run.
        await wait_out_backup_operation(backup_job_id)

        # Check if backup was successful (or completed with warnings)
        backup_job = resolve_backup_job(db, backup_job_id)
        if not backup_job or backup_job.status not in [
            "completed",
            "completed_with_warnings",
        ]:
            logger.info(
                "Backup did not complete successfully, skipping prune/compact",
                backup_job_id=backup_job_id,
                backup_status=backup_job.status if backup_job else "None",
            )
            return

        # Get scheduled job to check prune/compact settings
        scheduled_job = (
            db.query(ScheduledJob).filter(ScheduledJob.id == scheduled_job_id).first()
        )
        if not scheduled_job:
            return

        # Get repository info for prune/compact
        repo = db.query(Repository).filter(Repository.path == repository_path).first()
        if not repo:
            logger.error(
                "Repository not found for prune/compact", repository=repository_path
            )
            return

        # A prune step that raised leaves the repository in a state the next
        # step cannot rely on: its agent may still be pruning (the wait gave
        # up), so compact is skipped for this run.
        maintenance_aborted = False
        # Run prune if enabled
        if scheduled_job.run_prune_after:
            prune_job = None
            try:
                logger.info(
                    "Running scheduled prune",
                    scheduled_job_id=scheduled_job_id,
                    repository=repository_path,
                )

                # Create a prune operation for tracking and activity feed
                prune_job = start_inline_maintenance(
                    db,
                    repo,
                    "prune",
                    params={
                        "keep_hourly": scheduled_job.prune_keep_hourly,
                        "keep_daily": scheduled_job.prune_keep_daily,
                        "keep_weekly": scheduled_job.prune_keep_weekly,
                        "keep_monthly": scheduled_job.prune_keep_monthly,
                        "keep_quarterly": scheduled_job.prune_keep_quarterly,
                        "keep_yearly": scheduled_job.prune_keep_yearly,
                        "keep_within": scheduled_job.prune_keep_within,
                        "scheduled_prune": True,
                    },
                    user_id=None,
                    run_id=backup_job.operation.run_id,
                    depends_on_id=backup_job.id,
                )

                # Update backup job status to show prune is running
                backup_job.maintenance_status = "running_prune"
                db.commit()

                await BorgRouter(repo).prune(
                    job_id=prune_job.id,
                    keep_hourly=scheduled_job.prune_keep_hourly,
                    keep_daily=scheduled_job.prune_keep_daily,
                    keep_weekly=scheduled_job.prune_keep_weekly,
                    keep_monthly=scheduled_job.prune_keep_monthly,
                    keep_quarterly=scheduled_job.prune_keep_quarterly,
                    keep_yearly=scheduled_job.prune_keep_yearly,
                    dry_run=False,
                    keep_within=scheduled_job.prune_keep_within,
                    # an agent backup's archive listing may still hold the
                    # repository: wait it out, as plans do
                    wait_for_read_work=True,
                )

                # Refresh job to get updated status
                db.refresh(prune_job)
                finish_inline_maintenance(db, prune_job)

                if prune_job.status == "completed":
                    scheduled_job.last_prune = datetime.now(timezone.utc)
                    backup_job.maintenance_status = "prune_completed"
                    db.commit()
                    logger.info(
                        "Scheduled prune completed",
                        scheduled_job_id=scheduled_job_id,
                        prune_job_id=prune_job.id,
                    )
                else:
                    backup_job.maintenance_status = "prune_failed"
                    db.commit()
                    logger.error(
                        "Scheduled prune failed",
                        scheduled_job_id=scheduled_job_id,
                        prune_job_id=prune_job.id,
                        error=prune_job.error_message,
                    )

            except Exception as e:
                # Ensure maintenance_status is always cleared even if commit fails
                try:
                    # Close the prune operation if it was created; it rolls
                    # the session back, so it goes first.
                    if prune_job is not None:
                        await fail_inline_maintenance(db, prune_job, e)
                    backup_job.maintenance_status = "prune_failed"
                    db.commit()
                except Exception as commit_error:
                    logger.error(
                        "Failed to update prune status", error=str(commit_error)
                    )
                    # If commit fails, at least clear the running status in memory
                    backup_job.maintenance_status = None
                maintenance_aborted = True
                logger.error(
                    "Failed to run scheduled prune",
                    scheduled_job_id=scheduled_job_id,
                    error=str(e),
                )

        # Run compact if enabled, unless the prune step raised
        if scheduled_job.run_compact_after and not maintenance_aborted:
            compact_job = None
            try:
                logger.info(
                    "Running scheduled compact",
                    scheduled_job_id=scheduled_job_id,
                    repository=repository_path,
                )

                # Create a compact operation for tracking and activity feed
                compact_job = start_inline_maintenance(
                    db,
                    repo,
                    "compact",
                    params={"scheduled_compact": True},
                    user_id=None,
                    run_id=backup_job.operation.run_id,
                    depends_on_id=backup_job.id,
                )

                # Update backup job status to show compact is running
                backup_job.maintenance_status = "running_compact"
                db.commit()

                await BorgRouter(repo).compact(compact_job.id, wait_for_read_work=True)

                # Refresh job to get updated status
                db.refresh(compact_job)
                finish_inline_maintenance(db, compact_job)

                if compact_job.status == "completed":
                    scheduled_job.last_compact = datetime.now(timezone.utc)
                    backup_job.maintenance_status = "compact_completed"
                    db.commit()
                    logger.info(
                        "Scheduled compact completed",
                        scheduled_job_id=scheduled_job_id,
                        compact_job_id=compact_job.id,
                    )
                else:
                    backup_job.maintenance_status = "compact_failed"
                    db.commit()
                    logger.error(
                        "Scheduled compact failed",
                        scheduled_job_id=scheduled_job_id,
                        compact_job_id=compact_job.id,
                        error=compact_job.error_message,
                    )

            except Exception as e:
                # Ensure maintenance_status is always cleared even if commit fails
                try:
                    # Close the compact operation if it was created; it rolls
                    # the session back, so it goes first.
                    if compact_job is not None:
                        await fail_inline_maintenance(db, compact_job, e)
                    backup_job.maintenance_status = "compact_failed"
                    db.commit()
                except Exception as commit_error:
                    logger.error(
                        "Failed to update compact status", error=str(commit_error)
                    )
                    # If commit fails, at least clear the running status in memory
                    backup_job.maintenance_status = None
                logger.error(
                    "Failed to run scheduled compact",
                    scheduled_job_id=scheduled_job_id,
                    error=str(e),
                )

        # Mark maintenance as fully completed if we got this far
        if (
            backup_job.maintenance_status
            and "failed" not in backup_job.maintenance_status
        ):
            backup_job.maintenance_status = "maintenance_completed"
            db.commit()

    finally:
        db.close()


def _changed_since_screened(
    db: Session, job: ScheduledJob, now: datetime, probed: Optional[tuple]
) -> bool:
    """Whether the availability schedule must stay due instead of starting:
    asked after the repositories' admission, whose locks wait for an edit of
    a repository in progress. Its sources may have been changed since they
    were probed (`probed`, the targets of the probe), or a backup of it may
    have succeeded since it was screened (a run started by hand). The next
    pass probes the sources again, or records the skip."""
    if probed is not None and probed != repository_probe_targets(
        db, _availability_repository_ids(db, job)
    ):
        logger.info(
            "Availability schedule sources changed during the probe", job_id=job.id
        )
        return True
    allowed_at = _minimum_interval_ends_at(db, job)
    if allowed_at is not None and now < allowed_at:
        logger.info(
            "Availability schedule succeeded since it was screened", job_id=job.id
        )
        return True
    return False


def _launch_now_or_later(start: Callable[[], None], launches: Optional[list]) -> None:
    if launches is None:
        start()
    else:
        launches.append(start)


def _dispatch_due_scheduled_job(
    db: Session,
    job: ScheduledJob,
    now: datetime,
    launches: Optional[list[Callable[[], None]]] = None,
    *,
    probed: Optional[tuple] = None,
) -> Optional[str]:
    """Dispatch one due scheduled backup job and return its runtime tracking key.

    The backup's operation and the schedule's next run are committed
    together: a job claimed by `_claim_due_job` stays locked until both are
    written, and a second pass never finds it due with its backup already
    queued (or already over). The task that runs the backup is created only
    after that commit. With `launches`, it is not created here: a function
    that creates it is appended, for the scheduler to call on the event loop
    once this, run in a thread, has returned."""
    from app.database.models import Repository

    now = to_utc_naive(now)

    repo_links = (
        db.query(ScheduledJobRepository).filter_by(scheduled_job_id=job.id).all()
    )

    if repo_links:
        logger.info(
            "Dispatching multi-repo scheduled job",
            job_id=job.id,
            repo_count=len(repo_links),
        )
        repositories: list[Repository] = []
        for link in repo_links:
            repo = db.query(Repository).filter_by(id=link.repository_id).first()
            if repo:
                repositories.append(repo)
            else:
                logger.warning(
                    "Repository not found for multi-repo scheduled job",
                    job_id=job.id,
                    repository_id=link.repository_id,
                )

        if not repositories:
            logger.error(
                "Scheduled job has no valid repositories configured",
                job_id=job.id,
            )
            return None

        for repo in repositories:
            try:
                ensure_repository_admission(db, repo, OPERATION_BACKUP)
            except HTTPException as exc:
                if exc.status_code == 409:
                    logger.info(
                        "Deferring multi-repo scheduled backup for active repository work",
                        job_id=job.id,
                        repository_id=repo.id,
                        repository=repo.path,
                    )
                    return None
                raise

        # one key per run: a run may outlast the schedule's interval
        run_key = f"schedule:{job.id}:{next(_linked_run_numbers)}"

        def start(job_id: int = job.id, run_key: str = run_key) -> None:
            context = contextvars.copy_context()
            context.run(_scheduled_run_key.set, run_key)
            task = asyncio.create_task(
                execute_multi_repo_schedule_by_id(job_id), context=context
            )
            _track_scheduled_backup_task(task, run_key)

    elif job.repository or job.repository_id:
        if job.repository_id:
            repo = db.query(Repository).filter_by(id=job.repository_id).first()
        else:
            repo = (
                db.query(Repository).filter(Repository.path == job.repository).first()
            )

        if not repo:
            logger.error(
                "Repository not found for scheduled job",
                job_id=job.id,
                repository=job.repository or job.repository_id,
            )
            return None

        try:
            ensure_repository_admission(db, repo, OPERATION_BACKUP)
        except HTTPException as exc:
            if exc.status_code == 409:
                logger.info(
                    "Deferring scheduled backup for active repository work",
                    job_id=job.id,
                    repository_id=repo.id,
                    repository=repo.path,
                )
                return None
            raise
        # read again under the admission's lock: an edit of the repository
        # may have committed while it waited, and the operation copies the
        # repository's source from this row
        db.refresh(repo)

        _now = datetime.now()
        archive_name = build_archive_name(
            job_name=job.name,
            repo_name=repo.name,
            template=job.archive_name_template or None,
            timestamp=_now.strftime("%Y-%m-%dT%H:%M:%S"),
            date=_now.strftime("%Y-%m-%d"),
            time_str=_now.strftime("%H:%M:%S"),
            unix_timestamp=str(int(_now.timestamp())),
            stable_series=getattr(repo, "borg_version", 1) == 2,
        )

        backup_job = create_backup_operation(
            db,
            repo,
            trigger="schedule",
            executor=_backup_executor(repo),
            params={"archive_name": archive_name},
            scheduled_job_id=job.id,
            commit=False,
        )

        run_key = f"backup:{backup_job.id}"

        def start(
            backup_job_id: int = backup_job.id,
            repository_path: str = repo.path,
            job_id: int = job.id,
            run_key: str = run_key,
        ) -> None:
            task = asyncio.create_task(
                execute_scheduled_backup_with_maintenance(
                    backup_job_id,
                    repository_path,
                    job_id,
                    archive_name=archive_name,
                )
            )
            _track_scheduled_backup_task(task, run_key, backup_job_id)

    else:
        logger.error(
            "Scheduled job has no repositories configured",
            job_id=job.id,
        )
        return None

    if job.schedule_mode == "availability" and _changed_since_screened(
        db, job, now, probed
    ):
        db.rollback()
        return None

    job.last_run = now
    job.next_run = _next_scheduled_job_run(job, now)
    db.commit()
    from app.services.operations.enqueue import wake_runner

    wake_runner()  # a queued operation is committed only now
    _launch_now_or_later(start, launches)
    logger.info("Scheduled job started", job_id=job.id, name=job.name, run_key=run_key)
    return run_key


async def _send_schedule_failure(
    job_name: str, repository: Optional[str], error: str
) -> None:
    """Fire-and-forget alert on its own session; the caller's closes first."""
    db = SessionLocal()
    try:
        await notification_service.send_schedule_failure(
            db, job_name, repository, error
        )
    finally:
        db.close()


def _skip_if_plan_required(
    db: Session, job: ScheduledJob, now: datetime, notices: list[tuple]
) -> bool:
    """Skip, visibly, a due job whose Borg 2 repository the plan no longer covers.

    The run is recorded in Activity every time and announced once, on the
    first skip since the job last ran: a backup that stops must not stop
    silently. The announcement's arguments are appended to `notices`, for
    the scheduler to send from the event loop.
    """
    # the repositories `_dispatch_due_scheduled_job` would back up: the links
    # when there are any, the single repository otherwise
    repositories = [
        repo
        for repo in (
            db.get(Repository, link.repository_id)
            for link in db.query(ScheduledJobRepository).filter_by(
                scheduled_job_id=job.id
            )
        )
        if repo is not None
    ]
    if not repositories:
        single = (
            db.get(Repository, job.repository_id)
            if job.repository_id
            else db.query(Repository).filter(Repository.path == job.repository).first()
            if job.repository
            else None
        )
        repositories = [single] if single is not None else []
    borg2 = [repo for repo in repositories if is_borg2(repo)]
    if not borg2 or has_feature(db, BORG2_FEATURE):
        return False

    previous = db.query(AvailabilityScheduleSkip.id).filter(
        AvailabilityScheduleSkip.scheduled_job_id == job.id,
        AvailabilityScheduleSkip.reason == PLAN_REQUIRED_SKIP_REASON,
    )
    if job.last_run is not None:
        previous = previous.filter(AvailabilityScheduleSkip.occurred_at > job.last_run)
    first_refusal = previous.first() is None

    message = plan_required_message(BORG2_FEATURE, FEATURES[BORG2_FEATURE])
    job.next_run = _next_scheduled_job_run(job, now)
    _record_availability_skip(
        db, job, now, reason=PLAN_REQUIRED_SKIP_REASON, detail=message
    )
    db.commit()
    logger.info("Scheduled job skipped: plan does not include Borg 2", job_id=job.id)
    if first_refusal:
        notices.append((job.name, borg2[0].path, message))
    return True


# The scheduled backups' database work runs in threads, one step at a time,
# each ending its transaction (`run_transaction_off_loop`): on the loop, a
# wait for a lock or a connection would hold every request. Between the steps
# the dispatcher probes sources and starts tasks on the loop, and holds
# neither a lock nor a connection while it does. Rows are passed on by id.


def _due_scheduled_jobs(
    db: Session, now: datetime
) -> Optional[tuple[int, int, list[int]]]:
    """The limit, the free slots and the ids of the due jobs, in order; None
    when no backup may start."""
    max_scheduled_backups, _ = _get_scheduler_concurrency_limits(db)

    if max_scheduled_backups <= 0:
        logger.info("Scheduled backup dispatch disabled", limit=max_scheduled_backups)
        return None

    active_runs = _count_active_scheduled_backup_runs(db)
    available_slots = max_scheduled_backups - active_runs
    if available_slots <= 0:
        logger.info(
            "Scheduled backup capacity reached",
            limit=max_scheduled_backups,
            active=active_runs,
        )
        return None

    job_ids = [
        job_id
        for (job_id,) in db.query(ScheduledJob.id)
        .filter(
            ScheduledJob.enabled == True,
            ScheduledJob.next_run <= now,
        )
        .order_by(ScheduledJob.next_run.asc(), ScheduledJob.id.asc())
        .all()
    ]
    return max_scheduled_backups, available_slots, job_ids


def _still_due(job: Optional[ScheduledJob], now: datetime) -> bool:
    """Read again in each step: a job switched off, moved or deleted since
    it was found due is left alone, and its new timing is not overwritten."""
    return (
        job is not None
        and bool(job.enabled)
        and job.next_run is not None
        and to_utc_naive(job.next_run) <= now
    )


def _claim_due_job(db: Session, job_id: int, now: datetime) -> Optional[ScheduledJob]:
    """The job, locked until the step's transaction ends and read under the
    lock, if it is still due. A step that writes the job decides on it here:
    a request may have switched it off, moved or deleted it since the pass
    found it due, and a second pass (a process being replaced runs one until
    it is stopped) waits here until this one has committed the job's next
    run, and then finds it no longer due."""
    if db.get_bind().dialect.name == "sqlite":
        # the database's one write lock
        db.execute(
            text("UPDATE scheduled_jobs SET id = id WHERE id = :job_id"),
            {"job_id": job_id},
        )
        query = db.query(ScheduledJob)
    else:
        # FOR NO KEY UPDATE: two claims exclude each other, but an insert
        # that refers to the job (a run-now's operation, under the
        # repository's lock this claim waits for next) is not held up
        query = db.query(ScheduledJob).with_for_update(key_share=True)
    job = query.filter(ScheduledJob.id == job_id).populate_existing().one_or_none()
    return job if _still_due(job, now) else None


def _minimum_interval_ends_at(db: Session, job: ScheduledJob) -> Optional[datetime]:
    """When the availability schedule's minimum interval after its last
    successful backup ends, or None without one."""
    if not job.min_success_interval_minutes:
        return None
    last_success = (
        db.query(Operation.completed_at)
        .filter(
            Operation.kind == "backup",
            Operation.scheduled_job_id == job.id,
            Operation.status.in_(["completed", "completed_with_warnings"]),
            Operation.completed_at.isnot(None),
        )
        .order_by(Operation.completed_at.desc())
        .first()
    )
    if not last_success:
        return None
    return to_utc_naive(last_success[0]) + timedelta(
        minutes=job.min_success_interval_minutes
    )


def _availability_repository_ids(db: Session, job: ScheduledJob) -> list[int]:
    """The repositories whose sources an availability schedule probes: the
    links when there are any, the single repository otherwise."""
    linked_repositories = (
        db.query(Repository)
        .join(
            ScheduledJobRepository,
            ScheduledJobRepository.repository_id == Repository.id,
        )
        .filter(ScheduledJobRepository.scheduled_job_id == job.id)
        # A stable order: the probed targets are compared in the order given.
        .order_by(ScheduledJobRepository.execution_order, ScheduledJobRepository.id)
        .all()
    )
    if not linked_repositories and job.repository_id:
        repository = db.get(Repository, job.repository_id)
        linked_repositories = [repository] if repository else []
    if not linked_repositories and job.repository:
        repository = (
            db.query(Repository).filter(Repository.path == job.repository).first()
        )
        linked_repositories = [repository] if repository else []
    return [repository.id for repository in linked_repositories]


def _screen_due_job(
    db: Session, job_id: int, now: datetime, notices: list[tuple]
) -> tuple[str, Optional[list[int]]]:
    """What happens to the due job: `skipped` (recorded here), `dispatch`, or
    `probe` with the ids of the repositories whose sources have to be
    available first.
    `gone` for a job that is no longer due."""
    # Asked before the claim: on an install with no licensing row yet, the
    # first look creates it and commits, which would end the claim.
    has_feature(db, BORG2_FEATURE)
    job = _claim_due_job(db, job_id, now)
    if job is None:
        return "gone", None
    if _skip_if_plan_required(db, job, now, notices):
        return "skipped", None
    if job.schedule_mode != "availability":
        return "dispatch", None
    allowed_at = _minimum_interval_ends_at(db, job)
    if allowed_at is not None and now < allowed_at:
        job.next_run = min(
            allowed_at,
            now + timedelta(minutes=job.availability_check_interval_minutes),
        )
        _record_availability_skip(
            db,
            job,
            now,
            reason="minimum_interval_not_elapsed",
            detail="Minimum interval after the last successful backup has not elapsed.",
        )
        db.commit()
        logger.info(
            "Availability schedule skipped: minimum success interval",
            job_id=job_id,
        )
        return "skipped", None
    return "probe", _availability_repository_ids(db, job)


def _record_source_unavailable(
    db: Session,
    job_id: int,
    now: datetime,
    reason: str,
    screened: list[int],
    probed: Optional[tuple],
) -> None:
    """Record the skip and move the next probe one check interval ahead.
    Unless the schedule's repositories or their sources were changed while
    they were probed (`screened`, the repositories the reason is about, and
    `probed`, the targets of the probe): the skip would be about sources it
    no longer has, so it stays due, and the next pass probes the new ones."""
    job = _claim_due_job(db, job_id, now)
    if job is None or job.schedule_mode != "availability":
        return
    repository_ids = _availability_repository_ids(db, job)
    if repository_ids != screened or (
        probed is not None and probed != repository_probe_targets(db, repository_ids)
    ):
        logger.info(
            "Availability schedule sources changed during the probe", job_id=job_id
        )
        return
    job.next_run = now + timedelta(minutes=job.availability_check_interval_minutes)
    _record_availability_skip(
        db,
        job,
        now,
        reason="source_unavailable",
        detail=reason,
    )
    db.commit()
    logger.info(
        "Availability schedule skipped: source unavailable",
        job_id=job_id,
        reason=reason,
    )


class _CapacityReached(Exception):
    """No scheduled backup may start now: the limit is reached."""


def _dispatch_due_job_by_id(
    db: Session,
    job_id: int,
    now: datetime,
    launches: list[Callable[[], None]],
    probed: Optional[tuple] = None,
) -> Optional[str]:
    """Dispatch the job if it is still due and a slot is free. The capacity
    is counted again under its lock, held to the dispatch's commit: a second
    pass (a process being replaced runs one until it is stopped) may have
    started a backup since this pass counted at its start. `probed`: the
    targets of the availability probe, compared after the admission."""
    max_scheduled_backups, _ = _get_scheduler_concurrency_limits(db)
    if _count_active_scheduled_backup_runs(db) >= max_scheduled_backups:
        raise _CapacityReached()
    job = _claim_due_job(db, job_id, now)
    if job is None:
        return None
    return _dispatch_due_scheduled_job(db, job, now, launches, probed=probed)


def _record_failed_dispatch(
    db: Session, job_id: int, now: datetime
) -> Optional[tuple[str, Optional[str]]]:
    """Mark the job as run, unless another pass has dispatched it since,
    and return what its failure notice names."""
    job = _claim_due_job(db, job_id, now)
    if job is None:
        job = db.get(ScheduledJob, job_id)
        return (job.name, job.repository) if job is not None else None
    name, repository = job.name, job.repository
    job.last_run = now
    db.commit()
    return name, repository


def _send_schedule_failure_later(
    name: str, repository: Optional[str], error: str
) -> None:
    try:
        asyncio.create_task(_send_schedule_failure(name, repository, error))
    except Exception as notif_error:
        logger.warning(
            "Failed to send schedule failure notification",
            error=str(notif_error),
        )


async def dispatch_due_scheduled_backups(
    db: Session, now: Optional[datetime] = None
) -> None:
    """Dispatch due scheduled backup jobs through the shared scheduler."""
    now = to_utc_naive(now or datetime.now(timezone.utc))
    # The capacity is counted here for the pass, and again under its lock in
    # each dispatch, which holds it to its commit.
    due = await run_transaction_off_loop(db, _due_scheduled_jobs, db, now)
    if due is None:
        return
    max_scheduled_backups, available_slots, job_ids = due
    if not job_ids:
        return

    dispatched = 0
    skipped = 0
    for job_id in job_ids:
        if dispatched >= available_slots:
            break
        notices: list[tuple] = []
        launches: list[Callable[[], None]] = []
        probed: Optional[tuple] = None
        try:
            outcome, repository_ids = await run_transaction_off_loop(
                db, _screen_due_job, db, job_id, now, notices
            )
            if outcome in ("skipped", "gone"):
                skipped += 1
                continue
            if outcome == "probe":
                sources_available = False
                decision_reason = "No repositories are configured for this automation."
                if repository_ids:
                    decision = await repositories_available(db, repository_ids)
                    sources_available = decision.available
                    probed = decision.targets
                    decision_reason = (
                        decision.reason or "The backup source is unavailable."
                    )
                if not sources_available:
                    await run_transaction_off_loop(
                        db,
                        _record_source_unavailable,
                        db,
                        job_id,
                        now,
                        decision_reason,
                        repository_ids,
                        probed,
                    )
                    skipped += 1
                    continue
            run_key = await run_transaction_off_loop(
                db, _dispatch_due_job_by_id, db, job_id, now, launches, probed
            )
            if run_key:
                dispatched += 1
        except _CapacityReached:
            logger.info(
                "Scheduled backup capacity reached",
                limit=max_scheduled_backups,
            )
            break
        except Exception as e:
            logger.error("Failed to run scheduled job", job_id=job_id, error=str(e))
            if launches:
                # its backup was committed before the failure, and runs
                dispatched += 1
            try:
                failed = await run_transaction_off_loop(
                    db, _record_failed_dispatch, db, job_id, now
                )
            except Exception as record_error:
                # the next jobs and the rest of the pass still run
                logger.error(
                    "Failed to record a failed scheduled job",
                    job_id=job_id,
                    error=str(record_error),
                )
                failed = None
            if failed is not None:
                _send_schedule_failure_later(*failed, str(e))
        finally:
            # on the loop, after the thread
            for start in launches:
                start()
            for notice in notices:
                asyncio.create_task(_send_schedule_failure(*notice))

    deferred = len(job_ids) - dispatched - skipped
    if deferred > 0:
        logger.info(
            "Deferred due scheduled backups until capacity is available",
            deferred=deferred,
            dispatched=dispatched,
            limit=max_scheduled_backups,
        )


async def check_scheduled_jobs():
    """Check and execute scheduled backups and scheduled repository checks."""
    while True:
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            await dispatch_due_scheduled_backups(db, now)
            from app.services.backup_plan_execution_service import (
                backup_plan_execution_service,
            )

            await backup_plan_execution_service.dispatch_due_runs(db, now)
            await run_due_scheduled_checks(db, now)
            await run_due_scheduled_restore_checks(db, now)
            await run_transaction_off_loop(
                db, dispatch_due_scheduled_rclone_mirrors, db, now
            )
            await run_backup_monitoring_and_reports(db, now)

        except Exception as e:
            logger.error("Error in scheduled job checker", error=str(e))
        finally:
            db.close()

        # Wait for 1 minute before next check
        await asyncio.sleep(60)


async def run_backup_monitoring_and_reports(db: Session, now: datetime):
    """Run configured backup monitoring and report dispatch from the shared scheduler."""
    from app.services.backup_monitoring_service import (
        run_backup_monitoring_and_reports as run_service,
    )

    return await run_service(db, now)
