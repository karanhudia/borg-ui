"""What the "This machine" dashboard card shows, plus its nudge and re-point.

Spec: docs/engineering/specs/2026-11-20-this-machine.md, section 6.
"""

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.utils.source_locations import normalize_source_locations
from app.database.models import (
    Archive,
    BackupPlan,
    BackupPlanRepository,
    BackupPlanRun,
    BackupPlanRunRepository,
    Operation,
    Repository,
    SystemSettings,
    User,
)
from app.services import this_machine as tm
from app.services.operations.series import (
    _plans_for,
    _schedules_for,
    template_prefix,
)
from app.services.self_backup import (
    SUPPORTED_DATABASES,
    WARNING_PREFIX,
    database_kind,
)
from app.services.self_restore_swap import last_restore

PREVIOUS_HOST_REPOSITORY_NAME = "This machine (local, previous host)"
NUDGE_SNOOZE = timedelta(days=30)
TIMELINE_LENGTH = 48
MAX_SKIPPED_PATHS = 20
ACTIVE_RUN_STATUSES = ("pending", "running")
# Runs that did nothing say nothing about how protected the machine is.
IGNORED_RUN_STATUSES = ("skipped", "cancelled")
FAILED_RUN_STATUSES = ("failed", "partial")
SUCCESS_RUN_STATUSES = ("completed", "completed_with_warnings")
# Borg 1: "<path>: <syscall>: [Errno 13] Permission denied: '<name>'"
PERMISSION_DENIED = re.compile(r"^(/.+?): [\w.]+: \[Errno 13\] Permission denied")


def skipped_paths_from_log(text: str, host_root: Optional[Path]) -> list[str]:
    """Paths Borg could not read, as the host sees them, at most 20."""
    prefix = str(host_root).rstrip("/") if host_root else ""
    paths: list[str] = []
    for line in text.splitlines():
        match = PERMISSION_DENIED.match(line.strip())
        if not match:
            continue
        path = match.group(1)
        if prefix and path.startswith(prefix + "/"):
            path = path[len(prefix) :]
        if path not in paths:
            paths.append(path)
        if len(paths) == MAX_SKIPPED_PATHS:
            break
    return paths


def _device(path: Path) -> Optional[int]:
    """The device of the path, or of its nearest existing parent."""
    for candidate in (path, *path.parents):
        try:
            return os.stat(candidate).st_dev
        except OSError:
            continue
    return None


def is_off_machine(repo: Any, host_root_dev: Optional[int]) -> bool:
    """A copy survives this disk dying: SSH, an agent, rclone (direct or a
    mirror), or a local path on another device."""
    if repo.repository_type in ("ssh", "sftp", "rclone") or repo.connection_id:
        return True
    if repo.executor_type == "agent":
        return True
    storage = repo.storage
    if storage is not None and storage.rclone_remote_id:
        return True
    return host_root_dev is not None and _device(Path(repo.path)) != host_root_dev


def _plan_repositories(db: Session, plan: BackupPlan) -> list[Repository]:
    return (
        db.query(Repository)
        .join(BackupPlanRepository, BackupPlanRepository.repository_id == Repository.id)
        .filter(
            BackupPlanRepository.backup_plan_id == plan.id,
            BackupPlanRepository.enabled.is_(True),
        )
        .all()
    )


def _stand_in_repository(db: Session, plan: BackupPlan) -> Optional[Repository]:
    """With the system repository deleted, the plan's first enabled
    repository, so a plan that still backs up does not read as never backed
    up (#1764). It is an ordinary repository that may hold other plans'
    archives: the card reads only this plan's backups from it, it gets no
    system role, and re-point never acts on it."""
    return (
        db.query(Repository)
        .join(BackupPlanRepository, BackupPlanRepository.repository_id == Repository.id)
        .filter(
            BackupPlanRepository.backup_plan_id == plan.id,
            BackupPlanRepository.enabled.is_(True),
        )
        .order_by(BackupPlanRepository.execution_order, BackupPlanRepository.id)
        .first()
    )


def _plan_backups(db: Session, plan: BackupPlan, repository: Repository):
    """This plan's successful backups to the repository."""
    return (
        db.query(BackupPlanRunRepository)
        .join(
            BackupPlanRun,
            BackupPlanRun.id == BackupPlanRunRepository.backup_plan_run_id,
        )
        .filter(
            BackupPlanRun.backup_plan_id == plan.id,
            BackupPlanRunRepository.repository_id == repository.id,
            BackupPlanRunRepository.status.in_(SUCCESS_RUN_STATUSES),
        )
    )


def _series_of(source: Any, repository: Repository) -> Optional[str]:
    """The series a plan's or schedule's archives get in the repository."""
    return template_prefix(
        source.archive_name_template,
        job_name=source.name,
        repo_name=repository.name,
    )


def _plan_series(
    db: Session, plan: BackupPlan, repository: Repository
) -> Optional[str]:
    """The series this plan's archives get in the repository, which outlives
    the run rows job-history cleanup deletes. None when another plan or
    schedule there names its archives the same way."""
    series = _series_of(plan, repository)
    siblings = [p for p in _plans_for(db, repository) if p.id != plan.id]
    siblings += _schedules_for(db, repository)
    if not series or any(_series_of(s, repository) == series for s in siblings):
        return None
    return series


def _plan_archives(db: Session, plan: BackupPlan, repository: Repository):
    """This plan's archives in the repository: the ones its runs made, and
    the ones of its series."""
    made_by_plan = _plan_backups(db, plan, repository).with_entities(
        BackupPlanRunRepository.backup_operation_id
    )
    own = Archive.backup_operation_id.in_(made_by_plan)
    series = _plan_series(db, plan, repository)
    if series is not None:
        own = or_(own, Archive.series == series)
    return db.query(Archive).filter(Archive.repository_id == repository.id, own)


def _plan_snapshot_at(
    db: Session, plan: BackupPlan, repository: Repository
) -> Optional[datetime]:
    """This plan's newest backup to the repository, from its runs or, once
    cleanup took those, from its archives."""
    run = (
        _plan_backups(db, plan, repository)
        .with_entities(func.max(BackupPlanRunRepository.completed_at))
        .scalar()
    )
    archive = (
        _plan_archives(db, plan, repository)
        .with_entities(func.max(Archive.start))
        .scalar()
    )
    return max((t for t in (run, archive) if t is not None), default=None)


def _sources_missing(plan: BackupPlan, repository: Optional[Repository]) -> bool:
    """The plan points at folders of another host (restored onto a new one)."""
    sources = json.loads(plan.source_directories or "[]")
    if sources and not any(Path(p).exists() for p in sources):
        return True
    return repository is not None and _repository_gone(repository)


def _repository_gone(repository: Repository) -> bool:
    """No Borg repository at the path; on a new host the folder may exist
    empty."""
    return not (Path(repository.path) / "config").exists()


def _settings_row(db: Session) -> SystemSettings:
    row = db.query(SystemSettings).first()
    if row is None:
        row = SystemSettings()
        db.add(row)
        db.commit()
    return row


def _last_run(db: Session, plan: BackupPlan) -> Optional[BackupPlanRun]:
    return (
        db.query(BackupPlanRun)
        .filter(
            BackupPlanRun.backup_plan_id == plan.id,
            BackupPlanRun.status.notin_(IGNORED_RUN_STATUSES),
        )
        .order_by(BackupPlanRun.created_at.desc(), BackupPlanRun.id.desc())
        .first()
    )


def _state(
    last_run: Optional[BackupPlanRun],
    active: bool,
    read_all: bool,
    has_snapshot: bool,
) -> str:
    if active:
        return "running"
    status = last_run.status if last_run else None
    if status in FAILED_RUN_STATUSES:
        return "failed"
    if status == "completed_with_warnings" or not read_all:
        return "warning"
    if status == "completed" or has_snapshot:
        return "protected"
    return "warning"


def _skipped_paths(
    db: Session, run: Optional[BackupPlanRun], host_root: Optional[Path]
) -> list[str]:
    if run is None:
        return []
    paths: list[str] = []
    operations = (
        db.query(Operation)
        .join(
            BackupPlanRunRepository,
            BackupPlanRunRepository.backup_operation_id == Operation.id,
        )
        .filter(BackupPlanRunRepository.backup_plan_run_id == run.id)
        .all()
    )
    for operation in operations:
        if not operation.log_file_path:
            continue
        try:
            text = Path(operation.log_file_path).read_text(errors="replace")
        except OSError:
            continue
        for path in skipped_paths_from_log(text, host_root):
            if path not in paths:
                paths.append(path)
    return paths[:MAX_SKIPPED_PATHS]


def _last_restore_check(db: Session, repository: Optional[Repository]):
    if repository is None:
        return None
    operation = (
        db.query(Operation)
        .filter(
            Operation.repository_id == repository.id,
            Operation.kind == "restore_check",
            Operation.completed_at.isnot(None),
        )
        .order_by(Operation.completed_at.desc())
        .first()
    )
    if operation is None:
        return None
    return {"status": operation.status, "finished_at": operation.completed_at}


def _timeline(
    db: Session, repository: Optional[Repository], plan: Optional[BackupPlan] = None
) -> list[dict]:
    """The repository's latest archives; with a plan, only the plan's."""
    if repository is None:
        return []
    if plan is not None:
        query = _plan_archives(db, plan, repository)
    else:
        query = db.query(Archive).filter(Archive.repository_id == repository.id)
    archives = query.order_by(Archive.start.desc()).limit(TIMELINE_LENGTH).all()
    return [
        {
            "archive_id": archive.id,
            "name": archive.name,
            "created_at": archive.start,
            "changed_bytes": archive.deduplicated_size,
        }
        for archive in reversed(archives)
    ]


def build_status(db: Session, now: Optional[datetime] = None) -> dict:
    plan = tm.system_plan(db)
    system_repository = tm.system_repository(db)
    stand_in = (
        _stand_in_repository(db, plan)
        if system_repository is None and plan is not None
        else None
    )
    repository = system_repository or stand_in
    host_root = tm._host_root()
    read_all = tm.has_read_all(host_root)
    if system_repository is not None:
        in_data_volume = tm.repository_in_data_volume(system_repository)
    elif stand_in is not None:
        # A remote path means nothing on this filesystem.
        local = not is_off_machine(stand_in, None)
        in_data_volume = local and tm.repository_in_data_volume(stand_in)
    else:
        _, _, _, in_data_volume = tm.plan_sources()
    if stand_in is not None:
        last_snapshot_at = _plan_snapshot_at(db, plan, stand_in)
        timeline = _timeline(db, stand_in, plan)
    else:
        last_snapshot_at = system_repository.last_backup if system_repository else None
        timeline = _timeline(db, system_repository)
    status = {
        "enabled": settings.this_machine_enabled,
        "configured": plan is not None,
        "plan_id": plan.id if plan else None,
        "repository_id": repository.id if repository else None,
        "state": "not_set_up",
        "last_snapshot_at": last_snapshot_at,
        "next_snapshot_at": plan.next_run if plan else None,
        "space_used_bytes": repository.total_size_bytes if repository else None,
        # A stand-in's restore check says nothing about this plan's backups.
        "last_restore_check": _last_restore_check(db, system_repository),
        "self_backup_supported": database_kind() in SUPPORTED_DATABASES,
        "self_backup_included_last_run": False,
        "read_all_access": read_all,
        "skipped_paths": [],
        "off_machine": False,
        "in_data_volume": in_data_volume,
        "sources_missing": False,
        "nudge_dismissed_until": _settings_row(db).this_machine_nudge_dismissed_until,
        "kit_current": False,
        "kit_prompt": False,
        "kit_downloaded_at": _settings_row(db).recovery_kit_downloaded_at,
        "last_restore": last_restore(Path(settings.data_dir)),
        # ponytail: database discovery is Pro (app/core/features.py) and keeps
        # no record of what it found, so nothing to compare against yet.
        "new_databases": [],
        "timeline": timeline,
    }
    if plan is None:
        return status

    last_run = _last_run(db, plan)
    active = (
        db.query(BackupPlanRun.id)
        .filter(
            BackupPlanRun.backup_plan_id == plan.id,
            BackupPlanRun.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
        is not None
    )
    finished = (
        last_run if last_run and last_run.status not in ACTIVE_RUN_STATUSES else None
    )
    host_dev = _device(host_root) if host_root else _device(Path(settings.data_dir))
    status.update(
        state=_state(
            finished, active, read_all, status["last_snapshot_at"] is not None
        ),
        self_backup_included_last_run=(
            finished is not None
            and finished.status in ("completed", "completed_with_warnings")
            and WARNING_PREFIX not in (finished.error_message or "")
        ),
        skipped_paths=_skipped_paths(db, finished, host_root),
        off_machine=any(
            is_off_machine(repo, host_dev) for repo in _plan_repositories(db, plan)
        ),
        # A stand-in may be remote, and re-point replaces only the system
        # repository, so only that one can be missing.
        sources_missing=_sources_missing(plan, system_repository),
    )
    # Imported here: the kit builds on this module.
    from app.services.recovery_kit import kit_current

    status["kit_current"] = kit_current(db, _settings_row(db).recovery_kit_fingerprint)
    status["kit_prompt"] = status["off_machine"] and not status["kit_current"]
    return status


def dismiss_nudge(db: Session, now: Optional[datetime] = None) -> datetime:
    row = _settings_row(db)
    row.this_machine_nudge_dismissed_until = (now or datetime.utcnow()) + NUDGE_SNOOZE
    db.commit()
    return row.this_machine_nudge_dismissed_until


async def repoint(db: Session, user: User) -> dict:
    """Point This machine at the host Borg UI runs on now. Folders and
    excludes are worked out again; a local repository that is gone is
    replaced, and its record is kept, renamed and unlinked."""
    async with tm._setup_lock:
        plan = tm.system_plan(db)
        if plan is None:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.thisMachine.notSetUp"}
            )
        sources, excludes, repo_path, _ = tm.plan_sources()
        repository = tm.system_repository(db)
        if repository is not None and _repository_gone(repository):
            db.query(BackupPlanRepository).filter(
                BackupPlanRepository.backup_plan_id == plan.id,
                BackupPlanRepository.repository_id == repository.id,
            ).delete()
            repository.system_role = None
            # Names and paths are unique and the default folder is the same
            # on every host, so the kept record moves aside to free both. The
            # id keeps a second move from clashing with the first.
            taken = (
                db.query(Repository.id)
                .filter(Repository.name == PREVIOUS_HOST_REPOSITORY_NAME)
                .first()
            )
            repository.name = (
                f"{PREVIOUS_HOST_REPOSITORY_NAME} {repository.id}"
                if taken
                else PREVIOUS_HOST_REPOSITORY_NAME
            )
            repository.path = f"{repository.path} (previous host {repository.id})"
            db.commit()
            repository = None
        if repository is None:
            repository = await tm._create_repository(db, user, repo_path)
        # Outside the create: a retry after a failed first try fills it in.
        await tm._ensure_restore_check(db, user, repository)
        plan.source_directories = json.dumps(sources)
        # Backups read source_locations first, so both move together.
        plan.source_locations = json.dumps(
            normalize_source_locations(source_type="local", source_directories=sources)
        )
        plan.exclude_patterns = json.dumps(
            tm._excludes_for(tm._host_root(), repository, excludes, repo_path)
        )
        db.commit()
        tm._ensure_link(db, plan, repository)
        return {"plan_id": plan.id, "repository_id": repository.id}
