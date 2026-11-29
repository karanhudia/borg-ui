""" "This machine" API: set up and report on the host protection plan."""

from dataclasses import asdict
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.backup_plans import require_link_can_run
from app.core.security import (
    get_current_admin_user,
    get_current_user,
    refuse_mcp_internal,
)
from app.database.database import get_db
from app.database.models import Repository, User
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
    new_databases: list[str]
    timeline: list[TimelineEntry]


@router.get("", response_model=ThisMachineStatus)
def get_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return tms.build_status(db)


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
    if not any(
        link.enabled and link.repository_id == repository.id
        for link in plan.repositories
    ):
        require_link_can_run(db, plan, repository)
    tm._ensure_link(db, plan, repository)
    return {"plan_id": plan.id, "repository_id": repository.id}
