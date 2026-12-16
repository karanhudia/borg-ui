"""
Notification settings API endpoints.

Provides CRUD operations for notification configurations.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime
from pydantic import BaseModel, Field, model_validator

from app.database.database import get_db
from app.database.models import NotificationSettings, Repository
from app.services.notification_service import notification_service
from app.api.auth import get_current_user, User
from app.core.security import require_role_dependency
from app.utils.datetime_utils import serialize_datetime

# Admin only: settings hold provider secrets in service_url, and /test makes
# the server send requests to arbitrary URLs.
router = APIRouter(
    prefix="/api/notifications",
    tags=["notifications"],
    dependencies=[
        Depends(
            require_role_dependency(
                "admin", detail_key="backend.errors.settings.adminAccessRequired"
            )
        )
    ],
)


# Pydantic models
class NotificationSettingsCreate(BaseModel):
    name: str = Field(
        ..., min_length=1, max_length=255, description="User-friendly name"
    )
    service_url: str = Field(
        ...,
        description="Apprise service URL (e.g., slack://token/). Use json:// or jsons:// for JSON webhooks.",
    )
    enabled: bool = Field(default=True)
    title_prefix: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Optional prefix for notification titles (e.g., '[Production]')",
    )
    include_job_name_in_title: bool = Field(
        default=False, description="Include job/schedule name in notification title"
    )
    notify_on_backup_start: bool = Field(default=False)
    notify_on_backup_success: bool = Field(default=False)
    notify_on_backup_warning: bool = Field(default=False)
    notify_on_backup_failure: bool = Field(default=True)
    notify_on_restore_success: bool = Field(default=False)
    notify_on_restore_failure: bool = Field(default=True)
    notify_on_check_success: bool = Field(default=False)
    notify_on_check_failure: bool = Field(default=True)
    notify_on_restore_check_success: bool = Field(default=False)
    notify_on_restore_check_failure: bool = Field(default=True)
    notify_on_schedule_failure: bool = Field(default=True)
    notify_on_stale_backup: bool = Field(default=True)
    notify_on_backup_report: bool = Field(default=True)
    monitor_all_repositories: bool = Field(
        default=True, description="If True, applies to all repositories"
    )
    repository_ids: Optional[List[int]] = Field(
        default=None,
        description="List of repository IDs to monitor (only used if monitor_all_repositories is False)",
    )


class NotificationSettingsUpdate(BaseModel):
    name: Optional[str] = None
    service_url: Optional[str] = None
    enabled: Optional[bool] = None
    title_prefix: Optional[str] = None
    include_job_name_in_title: Optional[bool] = None
    notify_on_backup_start: Optional[bool] = None
    notify_on_backup_success: Optional[bool] = None
    notify_on_backup_warning: Optional[bool] = None
    notify_on_backup_failure: Optional[bool] = None
    notify_on_restore_success: Optional[bool] = None
    notify_on_restore_failure: Optional[bool] = None
    notify_on_check_success: Optional[bool] = None
    notify_on_check_failure: Optional[bool] = None
    notify_on_restore_check_success: Optional[bool] = None
    notify_on_restore_check_failure: Optional[bool] = None
    notify_on_schedule_failure: Optional[bool] = None
    notify_on_stale_backup: Optional[bool] = None
    notify_on_backup_report: Optional[bool] = None
    monitor_all_repositories: Optional[bool] = None
    repository_ids: Optional[List[int]] = None

    @model_validator(mode="before")
    @classmethod
    def _no_null_for_required_columns(cls, data):
        # Omitted means unchanged; an explicit null would only fail the
        # NOT NULL constraint at commit. title_prefix may be cleared.
        if isinstance(data, dict):
            nulls = sorted(
                key
                for key, value in data.items()
                if value is None and key not in ("title_prefix", "repository_ids")
            )
            if nulls:
                raise ValueError(f"may not be null: {', '.join(nulls)}")
        return data


class RepositoryInfo(BaseModel):
    id: int
    name: str

    class Config:
        from_attributes = True


class NotificationSettingsResponse(BaseModel):
    id: int
    name: str
    service_url: str
    enabled: bool
    title_prefix: Optional[str]
    include_job_name_in_title: bool
    notify_on_backup_start: bool
    notify_on_backup_success: bool
    notify_on_backup_warning: bool
    notify_on_backup_failure: bool
    notify_on_restore_success: bool
    notify_on_restore_failure: bool
    notify_on_check_success: bool
    notify_on_check_failure: bool
    notify_on_restore_check_success: bool
    notify_on_restore_check_failure: bool
    notify_on_schedule_failure: bool
    notify_on_stale_backup: bool
    notify_on_backup_report: bool
    monitor_all_repositories: bool
    repositories: List[RepositoryInfo]
    created_at: datetime
    updated_at: datetime
    last_used_at: Optional[datetime]

    class Config:
        from_attributes = True
        json_encoders = {datetime: lambda v: serialize_datetime(v)}


class TestNotificationRequest(BaseModel):
    service_url: str = Field(..., description="Apprise service URL to test")


def _instance_settings(db: Session):
    """Instance services only: a user's personal service never shows here."""
    return db.query(NotificationSettings).filter(
        NotificationSettings.owner_user_id.is_(None)
    )


# Endpoints
@router.get("", response_model=List[NotificationSettingsResponse])
def list_notification_settings(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """List all notification settings."""
    return _instance_settings(db).all()


@router.get("/{setting_id}", response_model=NotificationSettingsResponse)
def get_notification_setting(
    setting_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get notification setting by ID."""
    setting = (
        _instance_settings(db).filter(NotificationSettings.id == setting_id).first()
    )

    if not setting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.notifications.settingNotFound"},
        )

    return setting


@router.post(
    "", response_model=NotificationSettingsResponse, status_code=status.HTTP_201_CREATED
)
async def create_notification_setting(
    setting_data: NotificationSettingsCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create new notification setting."""
    # Extract repository_ids before creating setting
    data_dict = setting_data.model_dump()
    repository_ids = data_dict.pop("repository_ids", None)

    # Create setting
    setting = NotificationSettings(**data_dict)
    db.add(setting)
    db.flush()  # Flush to get the ID without committing

    # Associate repositories if monitor_all_repositories is False
    if not setting.monitor_all_repositories and repository_ids:
        repositories = (
            db.query(Repository).filter(Repository.id.in_(repository_ids)).all()
        )
        setting.repositories = repositories

    db.commit()
    db.refresh(setting)

    return setting


@router.put("/{setting_id}", response_model=NotificationSettingsResponse)
def update_notification_setting(
    setting_id: int,
    setting_data: NotificationSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update notification setting."""
    setting = (
        _instance_settings(db).filter(NotificationSettings.id == setting_id).first()
    )

    if not setting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.notifications.settingNotFound"},
        )

    # Update fields
    update_data = setting_data.model_dump(exclude_unset=True)
    repository_ids = update_data.pop("repository_ids", None)

    for key, value in update_data.items():
        setattr(setting, key, value)

    # Update repository associations if provided
    if repository_ids is not None:
        if not setting.monitor_all_repositories and repository_ids:
            repositories = (
                db.query(Repository).filter(Repository.id.in_(repository_ids)).all()
            )
            setting.repositories = repositories
        else:
            # Clear repository associations if monitoring all or no repos specified
            setting.repositories = []

    db.commit()
    db.refresh(setting)

    return setting


@router.delete("/{setting_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_notification_setting(
    setting_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete notification setting."""
    setting = (
        _instance_settings(db).filter(NotificationSettings.id == setting_id).first()
    )

    if not setting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.notifications.settingNotFound"},
        )

    db.delete(setting)
    db.commit()


@router.post("/test")
async def test_notification(
    request: TestNotificationRequest, current_user: User = Depends(get_current_user)
):
    """Test a notification service URL."""
    result = await notification_service.test_notification(request.service_url)
    return result
