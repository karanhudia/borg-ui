""" "This machine" API: set up and report on the host protection plan."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.backup_plans import require_link_can_run
from app.core.security import (
    check_repo_access,
    get_current_admin_user,
    get_current_user,
    refuse_mcp_internal,
)
from app.database.database import get_db
from app.database.models import Repository, User
from app.services import recovery_kit
from app.services import self_restore
from app.services import this_machine as tm
from app.services import this_machine_status as tms
from app.services.operations.vocab import STAGES
from app.services.self_backup import SUPPORTED_DATABASES

router = APIRouter(
    prefix="/this-machine",
    tags=["This machine"],
    dependencies=[Depends(refuse_mcp_internal)],
)


class RestoreCheck(BaseModel):
    status: str
    finished_at: Optional[datetime] = None


class TimelineEntry(BaseModel):
    archive_id: int
    name: str
    created_at: datetime
    changed_bytes: Optional[int] = None


class LastRestore(BaseModel):
    status: Literal["applied", "rolled_back"]
    error: Optional[str] = None
    at: Optional[datetime] = None
    recovery_error: Optional[str] = None
    rollback_dir: Optional[str] = None


class AdoptableRepository(BaseModel):
    id: int
    name: str
    path: str


class ThisMachineStatus(BaseModel):
    enabled: bool
    configured: bool
    plan_id: Optional[int] = None
    repository_id: Optional[int] = None
    state: Literal["protected", "running", "warning", "failed", "not_set_up"]
    last_snapshot_at: Optional[datetime] = None
    next_snapshot_at: Optional[datetime] = None
    space_used_bytes: Optional[int] = None
    last_restore_check: Optional[RestoreCheck] = None
    self_backup_supported: bool
    self_backup_included_last_run: bool
    read_all_access: bool
    skipped_paths: list[str]
    off_machine: bool
    in_data_volume: bool
    sources_missing: bool
    repository_missing: bool = False
    remote_only: bool = False
    nudge_dismissed_until: Optional[datetime] = None
    kit_current: bool
    kit_prompt: bool
    kit_downloaded_at: Optional[datetime] = None
    last_restore: Optional[LastRestore] = None
    new_databases: list[str]
    timeline: list[TimelineEntry]
    adoptable_repositories: list[AdoptableRepository] = []


@router.get("", response_model=ThisMachineStatus)
def get_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    status = tms.build_status(db)
    repository = (
        db.get(Repository, status["repository_id"]) if status["repository_id"] else None
    )
    if not _can_view(db, current_user, repository):
        status["timeline"] = []
    if current_user.role != "admin":
        # Only an admin can choose one; names and paths stay theirs to see.
        # Skipped folders come from every destination of the run, not only
        # from the repository a viewer has access to.
        status.update(adoptable_repositories=[], skipped_paths=[])
        last = status["last_restore"]
        if last:
            # Restore errors and the rollback folder name host paths.
            status["last_restore"] = {"status": last["status"], "at": last["at"]}
    return status


def _can_view(db: Session, user: User, repository: Optional[Repository]) -> bool:
    """Archive names are the repository's to show. With no
    system repository left, only admins see them."""
    if user.role == "admin":
        return True
    if repository is None:
        return False
    try:
        check_repo_access(db, user, repository, "viewer")
    except HTTPException:
        return False
    return True


@router.post("/nudge/dismiss")
def dismiss_nudge(
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    return {"nudge_dismissed_until": tms.dismiss_nudge(db)}


class AdoptRepository(BaseModel):
    repository_id: int


@router.post("/repository")
async def adopt_repository(
    body: AdoptRepository,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """Make a rebuilt repository This machine's own (#1764)."""
    return await tms.adopt_repository(db, current_user, body.repository_id)


@router.post("/repoint")
async def repoint(
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    return await tms.repoint(db, current_user)


@router.get("/estimate")
def get_estimate(current_user: User = Depends(get_current_admin_user)) -> dict:
    sources, excludes, _, in_data_volume = tm.plan_sources()
    estimate = tm.estimate_size(sources, excludes)
    return {
        "bytes": estimate.bytes,
        "complete": estimate.complete,
        "in_data_volume": in_data_volume,
    }


@router.post("/setup", status_code=201)
async def setup(
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    return asdict(await tm.setup_this_machine(db, current_user))


@router.post("/repositories/{repository_id}")
def attach_repository(
    repository_id: int,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """The nudge's "add a disk / server" flow: back This machine up there too."""
    plan = tm.system_plan(db)
    repository = db.get(Repository, repository_id)
    if plan is None or repository is None:
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.thisMachine.notSetUp"}
        )
    link = next(
        (item for item in plan.repositories if item.repository_id == repository.id),
        None,
    )
    if link is None or not link.enabled:
        require_link_can_run(
            db, plan, repository, link.custom_flags_override if link else None
        )
    tm._ensure_link(db, plan, repository)
    return {"plan_id": plan.id, "repository_id": repository.id}


class RecoveryKit(BaseModel):
    code: str
    filename: str
    kit_b64: str
    fingerprint: str


class RecoveryKitSaved(BaseModel):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/recovery-kit", response_model=RecoveryKit)
def create_recovery_kit(
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """A new code every time; kits made earlier keep working until what they
    point at changes."""
    if tm.system_plan(db) is None:
        raise HTTPException(
            status_code=404, detail={"key": "backend.errors.thisMachine.notSetUp"}
        )
    try:
        return recovery_kit.create_kit(db)
    except recovery_kit.KitIncomplete as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "key": f"backend.errors.thisMachine.{exc.key}",
                "params": {"name": exc.name},
            },
        )


@router.post("/recovery-kit/saved")
def recovery_kit_saved(
    body: RecoveryKitSaved,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    return {"kit_downloaded_at": recovery_kit.record_saved(db, body.fingerprint)}


# A kit is a few kilobytes; anything far bigger is not one.
MAX_KIT_BYTES = 1 << 20


def _restore_error(status: int, key: str, **params) -> HTTPException:
    detail = {"key": f"backend.errors.thisMachine.{key}"}
    if params:
        detail["params"] = params
    return HTTPException(status_code=status, detail=detail)


async def _restore_source(
    kit: Optional[UploadFile] = File(None),
    code: Optional[str] = Form(None),
    path: Optional[str] = Form(None),
    passphrase: Optional[str] = Form(None),
    this_machine: bool = Form(False),
    db: Session = Depends(get_db),
) -> list[recovery_kit.KitRepository]:
    """A recovery kit plus its code, (advanced) a repository typed in, or,
    from the dashboard, the repositories of this machine's own plan."""
    if this_machine:
        return recovery_kit.build_kit_payload(db).repositories
    if kit is not None:
        data = await kit.read(MAX_KIT_BYTES + 1)
        if len(data) > MAX_KIT_BYTES:
            raise _restore_error(400, "kitInvalid")
        try:
            return recovery_kit.open_kit(data, code or "").repositories
        except recovery_kit.KitCodeMismatch:
            raise _restore_error(400, "kitCodeMismatch")
        except recovery_kit.KitInvalid:
            raise _restore_error(400, "kitInvalid")
    if path:
        # ponytail: a typed-in repository is local or reached with keys this
        # install already has; SSH details come with a kit.
        return [recovery_kit.KitRepository(name=path, path=path, passphrase=passphrase)]
    raise _restore_error(422, "restoreSourceMissing")


@router.post("/restore/inspect", response_model=list[self_restore.RestorableArchive])
async def inspect_restore(
    # Admin first: nobody else gets as far as opening a kit.
    current_user: User = Depends(get_current_admin_user),
    repositories: list = Depends(_restore_source),
) -> list:
    try:
        return await self_restore.list_restorable(
            repositories, runner=self_restore._default_runner
        )
    except self_restore.RestoreUnreachable as exc:
        raise _restore_error(
            422, "restoreUnreachable", error=exc.errors[-1] if exc.errors else ""
        )


@router.post("/restore", status_code=202)
async def restore(
    # Admin first: nobody else gets as far as opening a kit.
    current_user: User = Depends(get_current_admin_user),
    archive: str = Form(...),
    repository_index: int = Form(0),
    # The repository the snapshot was listed from (inspect returns it).
    repository_path: Optional[str] = Form(None),
    repositories: list = Depends(_restore_source),
    db: Session = Depends(get_db),
) -> dict:
    """Stage Borg UI's state from the archive and restart; the swap happens
    before the database opens on the next start."""
    if not 0 <= repository_index < len(repositories):
        raise _restore_error(422, "restoreSourceMissing")
    if repository_path and repositories[repository_index].path != repository_path:
        # This machine's repositories changed since the list was made.
        raise _restore_error(409, "restoreSourceChanged")
    if self_restore.unfinished_rollback(Path(self_restore.settings.data_dir)):
        # A previous restore's originals are still waiting to be put back;
        # the next start would deal with those first and drop this one.
        raise _restore_error(409, "restoreUnfinished")
    # The swap at start-up knows SQLite and PostgreSQL.
    if self_restore.database_kind() not in SUPPORTED_DATABASES:
        raise _restore_error(409, "restoreUnsupported")
    lock = self_restore.stage_lock()
    if lock.locked() or self_restore.restart_pending():
        raise _restore_error(409, "restoreInProgress")
    async with lock:
        # Nothing new starts while Borg UI's state is extracted; running jobs
        # end with the restart. Resumed if staging fails.
        settings_row = tms._settings_row(db)
        paused_before = list(settings_row.paused_stages or [])
        data_dir = Path(self_restore.settings.data_dir)
        # On disk first: a crash while extracting leaves no READY, and the
        # next start gives the user's own setting back from this record.
        self_restore.record_pause(data_dir, paused_before)
        settings_row.paused_stages = list(STAGES)
        db.commit()
        try:
            return await _stage_and_restart(
                repositories, repository_index, archive, paused_before
            )
        except BaseException:
            settings_row.paused_stages = paused_before
            db.commit()
            self_restore.clear_pause_record(data_dir)
            raise


async def _stage_and_restart(
    repositories, repository_index: int, archive: str, paused_before: list
) -> dict:
    try:
        await self_restore.stage_restore(
            repositories,
            repository_index,
            archive,
            data_dir=Path(self_restore.settings.data_dir),
            runner=self_restore._default_runner,
            paused_before=paused_before,
        )
    except self_restore.RestoreIncompatible as exc:
        raise _restore_error(409, "newerBackup", version=exc.version)
    except self_restore.RestoreOtherDatabase as exc:
        raise _restore_error(409, "restoreOtherDatabase", database=exc.database)
    except self_restore.RestoreIncomplete:
        raise _restore_error(422, "restoreIncomplete")
    except self_restore.RestoreSecretKeyOverride:
        raise _restore_error(409, "secretKeyOverride")
    except self_restore.RestoreUnreachable as exc:
        raise _restore_error(
            422, "restoreUnreachable", error=exc.errors[-1] if exc.errors else ""
        )
    self_restore.mark_restarting()
    self_restore.schedule_restart()
    return {"restarting": True}
