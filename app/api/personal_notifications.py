"""A user's own notification services (spec 2026-12-15-user-notification-channels).

Any signed-in user, only rows they own. Creating, changing and testing need
the admin switch on, since a service URL makes the server connect wherever it
points; listing and deleting always work so a user can clean up.
"""

from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.notifications import (
    NotificationSettingsCreate,
    NotificationSettingsResponse,
    NotificationSettingsUpdate,
    TestNotificationRequest,
)
from app.api.operations import accessible_repository_ids
from app.core.security import get_current_user
from app.database.database import get_db, run_off_loop
from app.database.models import NotificationSettings, Repository, SystemSettings, User
from app.services.notification_service import notification_service

router = APIRouter(prefix="/api/personal-notifications", tags=["notifications"])

# Built for the whole instance today; phase 3 builds them per owner.
_NOT_YET_PERSONAL = ("notify_on_stale_backup", "notify_on_backup_report")


def _require_switch(db: Session) -> None:
    settings = db.query(SystemSettings).first()
    if not (settings and settings.personal_notifications_enabled):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.notifications.personalDisabled"},
        )


def _require_switch_and_release(db: Session) -> None:
    """For the test route: end the transaction before Apprise's network call,
    so a slow destination never holds a pooled connection."""
    try:
        _require_switch(db)
    finally:
        db.rollback()


def _own(db: Session, user: User, setting_id: int) -> NotificationSettings:
    setting = (
        db.query(NotificationSettings)
        .filter(
            NotificationSettings.id == setting_id,
            NotificationSettings.owner_user_id == user.id,
        )
        .first()
    )
    if not setting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.notifications.settingNotFound"},
        )
    return setting


def _viewable_repositories(
    db: Session, user: User, repository_ids: List[int]
) -> List[Repository]:
    repositories = db.query(Repository).filter(Repository.id.in_(repository_ids)).all()
    visible = accessible_repository_ids(db, user)
    if len(repositories) != len(set(repository_ids)) or (
        visible is not None and any(r.id not in visible for r in repositories)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.notifications.repositoryNotAccessible"},
        )
    return repositories


def _apply_repositories(db, user, setting, repository_ids) -> None:
    if setting.monitor_all_repositories or not repository_ids:
        setting.repositories = []
    else:
        setting.repositories = _viewable_repositories(db, user, repository_ids)


@router.get("", response_model=List[NotificationSettingsResponse])
def list_personal_notifications(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    return (
        db.query(NotificationSettings)
        .filter(NotificationSettings.owner_user_id == current_user.id)
        .all()
    )


@router.post(
    "", response_model=NotificationSettingsResponse, status_code=status.HTTP_201_CREATED
)
def create_personal_notification(
    setting_data: NotificationSettingsCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_switch(db)
    data = setting_data.model_dump()
    repository_ids = data.pop("repository_ids", None)
    data.update({field: False for field in _NOT_YET_PERSONAL})
    setting = NotificationSettings(**data, owner_user_id=current_user.id)
    _apply_repositories(db, current_user, setting, repository_ids)
    db.add(setting)
    db.commit()
    db.refresh(setting)
    return setting


@router.put("/{setting_id}", response_model=NotificationSettingsResponse)
def update_personal_notification(
    setting_id: int,
    setting_data: NotificationSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_switch(db)
    setting = _own(db, current_user, setting_id)
    data = setting_data.model_dump(exclude_unset=True)
    repository_ids = data.pop("repository_ids", None)
    for field in _NOT_YET_PERSONAL:
        data.pop(field, None)
    for key, value in data.items():
        setattr(setting, key, value)
    if repository_ids is not None or setting.monitor_all_repositories:
        _apply_repositories(db, current_user, setting, repository_ids)
    db.commit()
    db.refresh(setting)
    return setting


@router.delete("/{setting_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_personal_notification(
    setting_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    db.delete(_own(db, current_user, setting_id))
    db.commit()


@router.post("/test")
async def test_personal_notification(
    request: TestNotificationRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await run_off_loop(_require_switch_and_release, db)
    return await notification_service.test_notification(request.service_url)
