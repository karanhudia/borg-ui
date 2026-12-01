""" "This machine" API: set up and report on the host protection plan."""

from dataclasses import asdict
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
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
from app.services import this_machine as tm
from app.services import this_machine_status as tms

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


class ThisMachineStatus(BaseModel):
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
    nudge_dismissed_until: Optional[datetime] = None
    kit_current: bool
    kit_prompt: bool
    kit_downloaded_at: Optional[datetime] = None
    new_databases: list[str]
    timeline: list[TimelineEntry]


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
        status.update(timeline=[], skipped_paths=[])
    return status


def _can_view(db: Session, user: User, repository: Optional[Repository]) -> bool:
    """Archive names and host paths are the repository's to show. With no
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
    except recovery_kit.KitKeyfileMissing as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "key": "backend.errors.thisMachine.kitKeyfileMissing",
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
