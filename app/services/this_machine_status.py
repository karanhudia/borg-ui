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
    ScheduledJob,
    ScheduledJobRepository,
    SystemSettings,
    User,
)
from app.services import this_machine as tm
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
SUCCEEDED_RUN_STATUSES = ("completed", "completed_with_warnings")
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


def _on_this_machine(repository: Repository) -> bool:
    """Where the repository itself lives: a cloud mirror of a local
    repository leaves it local."""
    return not (
        repository.repository_type in ("ssh", "sftp", "rclone")
        or repository.connection_id
        or repository.executor_type == "agent"
    )


def _usable_here(repository: Repository) -> bool:
    """A full Borg repository on this machine. One that cannot be read is
    not usable, not an error."""
    try:
        return (
            repository.mode != "observe"
            and _on_this_machine(repository)
            and not _repository_gone(repository)
        )
    except OSError:
        return False


def _adoptable(repository: Repository) -> bool:
    """A repository that can become This machine's own: a full Borg
    repository on this machine that can be excluded from the plan. A remote
    one would read as gone to re-point (`_repository_gone`), which would then
    replace it. One that cannot be read is left out, not an error."""
    try:
        # Usable first: a symlink loop is gone there, but resolving it raises.
        return _usable_here(repository) and tm.excludable_by_name(repository)
    except OSError:
        return False


def _adoptable_repositories(db: Session, plan: BackupPlan) -> list[dict]:
    """With the system repository deleted, the plan's repositories that can
    take its place (#1764)."""
    return [
        {"id": repo.id, "name": repo.name, "path": repo.path}
        for repo in _plan_repositories(db, plan)
        if _adoptable(repo)
    ]


def _last_remote_snapshot(
    db: Session, plan: BackupPlan, remote: list[Repository]
) -> Optional[datetime]:
    """When this plan last backed up to one of its remote repositories. Taken
    from its own runs: `last_backup` also counts other plans' backups."""
    return (
        db.query(func.max(BackupPlanRunRepository.completed_at))
        .join(
            BackupPlanRun,
            BackupPlanRunRepository.backup_plan_run_id == BackupPlanRun.id,
        )
        .filter(
            BackupPlanRun.backup_plan_id == plan.id,
            BackupPlanRunRepository.repository_id.in_([r.id for r in remote]),
            BackupPlanRunRepository.status.in_(SUCCEEDED_RUN_STATUSES),
        )
        .scalar()
    )


def _folders_missing(plan: BackupPlan) -> bool:
    sources = json.loads(plan.source_directories or "[]")
    return bool(sources) and not any(Path(p).exists() for p in sources)


def _sources_missing(plan: BackupPlan, repository: Optional[Repository]) -> bool:
    """The plan points at folders of another host (restored onto a new one)."""
    return _folders_missing(plan) or (
        repository is not None and _repository_gone(repository)
    )


def _used_elsewhere(db: Session, plan: BackupPlan, repository: Repository) -> bool:
    """Another plan or a schedule also backs up to this repository."""
    return (
        db.query(BackupPlanRepository.id)
        .filter(
            BackupPlanRepository.repository_id == repository.id,
            BackupPlanRepository.backup_plan_id != plan.id,
        )
        .first()
        or db.query(ScheduledJobRepository.id)
        .filter(ScheduledJobRepository.repository_id == repository.id)
        .first()
        or db.query(ScheduledJob.id)
        .filter(
            or_(
                ScheduledJob.repository_id == repository.id,
                ScheduledJob.repository == repository.path,
            )
        )
        .first()
    ) is not None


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
    has_repository: bool = True,
) -> str:
    if active:
        return "running"
    status = last_run.status if last_run else None
    if status in FAILED_RUN_STATUSES:
        return "failed"
    if not has_repository:
        # The card cannot show what protects the machine until a repository
        # is This machine's own again (#1764).
        return "warning"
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


def _timeline(db: Session, repository: Optional[Repository]) -> list[dict]:
    if repository is None:
        return []
    archives = (
        db.query(Archive)
        .filter(Archive.repository_id == repository.id)
        .order_by(Archive.start.desc())
        .limit(TIMELINE_LENGTH)
        .all()
    )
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
    repository = tm.system_repository(db)
    host_root = tm._host_root()
    read_all = tm.has_read_all(host_root)
    if repository is not None:
        in_data_volume = tm.repository_in_data_volume(repository)
    else:
        _, _, _, in_data_volume = tm.plan_sources()
    status = {
        "enabled": settings.this_machine_enabled,
        "configured": plan is not None,
        "plan_id": plan.id if plan else None,
        "repository_id": repository.id if repository else None,
        "state": "not_set_up",
        "last_snapshot_at": repository.last_backup if repository else None,
        "next_snapshot_at": plan.next_run if plan else None,
        "space_used_bytes": repository.total_size_bytes if repository else None,
        "last_restore_check": _last_restore_check(db, repository),
        "self_backup_supported": database_kind() in SUPPORTED_DATABASES,
        "self_backup_included_last_run": False,
        "read_all_access": read_all,
        "skipped_paths": [],
        "off_machine": False,
        "in_data_volume": in_data_volume,
        "sources_missing": False,
        "repository_missing": False,
        "remote_only": False,
        "nudge_dismissed_until": _settings_row(db).this_machine_nudge_dismissed_until,
        "kit_current": False,
        "kit_prompt": False,
        "kit_downloaded_at": _settings_row(db).recovery_kit_downloaded_at,
        "last_restore": last_restore(Path(settings.data_dir)),
        # ponytail: database discovery is Pro (app/core/features.py) and keeps
        # no record of what it found, so nothing to compare against yet.
        "new_databases": [],
        "timeline": _timeline(db, repository),
        "adoptable_repositories": [],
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
            finished,
            active,
            read_all,
            status["last_snapshot_at"] is not None,
            has_repository=repository is not None,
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
        sources_missing=_sources_missing(plan, repository),
        # The folders are here, so it may only be a disk that is not connected.
        repository_missing=(
            repository is not None
            and _repository_gone(repository)
            and not _folders_missing(plan)
        ),
    )
    # Imported here: the kit builds on this module.
    from app.services.recovery_kit import kit_current

    status["kit_current"] = kit_current(db, _settings_row(db).recovery_kit_fingerprint)
    status["kit_prompt"] = status["off_machine"] and not status["kit_current"]
    if repository is None:
        status["adoptable_repositories"] = _adoptable_repositories(db, plan)
        repositories = _plan_repositories(db, plan)
        remote = [
            repo
            for repo in repositories
            if repo.mode != "observe" and not _on_this_machine(repo)
        ]
        # Not `adoptable`: a local copy that cannot be adopted is still one.
        if remote and not any(_usable_here(repo) for repo in repositories):
            # Backing up to a NAS or server only is a choice, not a fault: the
            # state follows the runs, once one has reached a remote copy.
            last_snapshot = _last_remote_snapshot(db, plan, remote)
            state = _state(finished, active, read_all, last_snapshot is not None)
            if state == "protected" and last_snapshot is None:
                state = "warning"
            status.update(remote_only=True, last_snapshot_at=last_snapshot, state=state)
    return status


def dismiss_nudge(db: Session, now: Optional[datetime] = None) -> datetime:
    row = _settings_row(db)
    row.this_machine_nudge_dismissed_until = (now or datetime.utcnow()) + NUDGE_SNOOZE
    db.commit()
    return row.this_machine_nudge_dismissed_until


async def adopt_repository(db: Session, user: User, repository_id: int) -> dict:
    """Make one of the plan's repositories This machine's own after the
    system repository was deleted (#1764), so the card and every guard of a
    system repository apply to it. Only an admin's explicit choice does
    this: setup never takes over a repository a user made."""
    async with tm._setup_lock:
        plan = tm.system_plan(db)
        if plan is None:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.thisMachine.notSetUp"}
            )
        current = tm.system_repository(db)
        if current is not None and current.id != repository_id:
            raise HTTPException(
                status_code=409,
                detail={"key": "backend.errors.thisMachine.hasRepository"},
            )
        repository = next(
            (r for r in _plan_repositories(db, plan) if r.id == repository_id), None
        )
        if repository is None or not _adoptable(repository):
            raise HTTPException(
                status_code=422,
                detail={"key": "backend.errors.thisMachine.cannotAdopt"},
            )
        # The role comes last, so a step that fails leaves nothing half
        # adopted; choosing the same repository again finishes the rest.
        await _activate_restore_check(db, user, repository)
        tm._ensure_repository_excluded(db, plan, repository)
        repository.system_role = tm.THIS_MACHINE_ROLE
        # For good, like a run: it may hold archives from before, and
        # re-point takes the role away again when its disk is unplugged.
        repository.holds_app_state = True
        db.commit()
        return {"plan_id": plan.id, "repository_id": repository.id}


async def _activate_restore_check(
    db: Session, user: User, repository: Repository
) -> None:
    """The weekly restore check a system repository has, running: an adopted
    repository may carry a schedule someone paused."""
    await tm._ensure_restore_check(db, user, repository)
    if not repository.restore_check_schedule_enabled:
        from app.api.repositories import update_restore_check_schedule

        update_restore_check_schedule(
            repository.id, {"schedule_enabled": True}, user, db
        )
        db.refresh(repository)


async def repoint(db: Session, user: User) -> dict:
    """Point This machine at the host Borg UI runs on now. Folders and
    excludes are worked out again; a local repository that is gone is
    replaced, and its record is kept and unlinked. It may be on a disk that is
    only unplugged, so its name and path change only when it holds the default
    folder and nothing else backs up to it. With only the
    repository deleted (#1764), a new one is created and the plan keeps its
    folders and excludes."""
    async with tm._setup_lock:
        plan = tm.system_plan(db)
        if plan is None:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.thisMachine.notSetUp"}
            )
        sources, excludes, repo_path, _ = tm.plan_sources()
        repository = tm.system_repository(db)
        if _sources_missing(plan, repository):
            # Before the old repository is retired: a retry after a failed
            # create no longer sees that the host has changed.
            plan.source_directories = json.dumps(sources)
            # Backups read source_locations first, so both move together.
            plan.source_locations = json.dumps(
                normalize_source_locations(
                    source_type="local", source_directories=sources
                )
            )
            if repository is not None:
                # It may not be where this host's default is, and one that is
                # gone may come back with its disk.
                excludes = tm.with_repository_excluded(excludes, repository)
            plan.exclude_patterns = json.dumps(excludes)
            db.commit()
        if repository is not None and _repository_gone(repository):
            db.query(BackupPlanRepository).filter(
                BackupPlanRepository.backup_plan_id == plan.id,
                BackupPlanRepository.repository_id == repository.id,
            ).delete()
            repository.system_role = None
            if repository.path == str(repo_path) and not _used_elsewhere(
                db, plan, repository
            ):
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
                # Nothing is at the new path, so its checks stop. Their times are
                # kept for a record whose path is set back by hand.
                repository.check_schedule_enabled = False
                repository.next_scheduled_check = None
                repository.restore_check_schedule_enabled = False
                repository.next_scheduled_restore_check = None
                repository.path = f"{repository.path} (previous host {repository.id})"
                storage = repository.storage
                if storage is not None and storage.cache_path:
                    # The mirror goes with the record. Left on the default
                    # folder, its next sync would replace the old cloud copy,
                    # maybe the last one, with the new repository.
                    storage.cache_path = repository.path
                    storage.sync_policy = "manual"
                    storage.next_scheduled_sync_at = None
            db.commit()
            repository = None
        if repository is None:
            # The default folder may be in use, or hold a repository a user
            # made or one that was removed from Borg UI.
            repo_path, _ = tm.free_snapshot_location(
                db, tm._host_root(), Path(settings.data_dir)
            )
            repository = await tm._create_repository(
                db, user, repo_path, name=tm.free_repository_name(db)
            )
        # Outside the create: a retry after a failed first try fills it in.
        await tm._ensure_restore_check(db, user, repository)
        tm._ensure_repository_excluded(db, plan, repository)
        tm._ensure_link(db, plan, repository)
        return {"plan_id": plan.id, "repository_id": repository.id}
