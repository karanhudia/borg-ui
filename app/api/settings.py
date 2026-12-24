import asyncio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime, timezone
import secrets
import structlog
from croniter import croniter

from app.database.database import (
    ends_read_on_return,
    get_db,
    queries_in_threads,
    run_off_loop,
)
from app.database.models import User, Repository, SystemSettings
from app.services import analytics_sender, backup_monitoring_service
from app.core.authorization import authorize_request
from app.core.security import (
    BcryptPassword,
    encrypt_secret,
    get_current_user,
    get_current_admin_user,
    require_any_role,
    get_password_hash,
    update_user_password,
    taken_user_key,
    user_creation_turn,
    verify_password,
)
from app.core.login_sessions import current_session_id, end_user_sessions
from app.core.user_deletion import detach_user_delete_references
from app.core.features import (
    FEATURES,
    Plan,
    get_current_plan,
    require_feature_access,
    USER_LIMITS,
)
from app.core.permissions import (
    GLOBAL_ROLE_RANK,
    REPOSITORY_ROLE_RANK,
    default_repository_role_for_global_role,
    normalize_repository_role_for_global_role,
)
from app.config import get_runtime_app_version, settings as app_settings
from app.services.analytics_identity import analytics_keys
from app.services.cache_service import archive_cache
from app.utils.datetime_utils import serialize_datetime
from app.utils.schedule_time import (
    DEFAULT_SCHEDULE_TIMEZONE,
    InvalidScheduleTimezone,
    get_container_timezone,
    normalize_schedule_timezone,
)

logger = structlog.get_logger()
router = APIRouter(tags=["settings"], dependencies=[Depends(authorize_request)])


def _off_loop(fn, *args, **kwargs):
    """Run a blocking call in the threadpool. A module-local hop, so that a
    test can patch it without touching `asyncio.to_thread` for the process."""
    return asyncio.to_thread(fn, *args, **kwargs)


# One cleanup pass at a time in this process: two passes over the same files
# would report each other's deletions as errors. (Per event loop; a second
# worker process would not see it.)
_log_cleanup_lock = asyncio.Lock()


def _cleanup_logs_off_request(bind, max_age_days: int, max_total_size_mb: int) -> dict:
    """The log cleanup pass with a session of its own on the request's
    engine (`bind`), for the threadpool: the pass stats and deletes every
    log file past the limits, and the request's session stays with the
    request. The pass takes its snapshot of running jobs at its start, as
    it always did."""
    from app.services.log_manager import log_manager

    db = Session(bind=bind)
    try:
        return log_manager.cleanup_logs_combined(
            db=db,
            max_age_days=max_age_days,
            max_total_size_mb=max_total_size_mb,
            dry_run=False,
        )
    finally:
        db.close()


# Default timeout values (built-in)
DEFAULT_TIMEOUTS = {
    "mount_timeout": 120,
    "info_timeout": 600,
    "list_timeout": 600,
    "init_timeout": 300,
    "backup_timeout": 3600,
    "source_size_timeout": 3600,
}
DEFAULT_DASHBOARD_HEALTH_THRESHOLDS = {
    "dashboard_backup_warning_days": 3,
    "dashboard_backup_critical_days": 7,
    "dashboard_check_warning_days": 7,
    "dashboard_check_critical_days": 30,
    "dashboard_compact_warning_days": 30,
    "dashboard_compact_critical_days": 60,
    "dashboard_restore_check_warning_days": 14,
    "dashboard_restore_check_critical_days": 30,
    "dashboard_observe_freshness_warning_days": 2,
    "dashboard_observe_freshness_critical_days": 7,
}
MAX_DASHBOARD_HEALTH_THRESHOLD_DAYS = 3650
MAX_BACKUP_MONITORING_DAYS = 3650
MAX_BACKUP_MONITORING_INTERVAL_HOURS = 24 * 30
MAX_BACKUP_REPORT_HOUR_UTC = 23
MAX_BACKUP_REPORT_MONTHDAY = 28
VALID_BACKUP_REPORT_FREQUENCIES = {"daily", "weekly", "monthly"}
BACKUP_MONITORING_FEATURE_FIELDS = {
    "backup_monitoring_enabled",
    "backup_monitoring_stale_after_days",
    "backup_monitoring_interval_hours",
    "backup_monitoring_alert_cooldown_hours",
    "backup_monitoring_include_observe_repos",
}
BACKUP_REPORT_FEATURE_FIELDS = {
    "backup_reports_enabled",
    "backup_reports_frequency",
    "backup_reports_cron_expression",
    "backup_reports_timezone",
    "backup_reports_hour_utc",
    "backup_reports_weekday",
    "backup_reports_monthday",
    "backup_reports_include_summary",
    "backup_reports_include_stale_repositories",
    "backup_reports_include_recent_activity",
    "backup_reports_include_restore_checks",
}
DEFAULT_BACKUP_REPORT_CRON_EXPRESSION = "0 8 * * 1"
DASHBOARD_HEALTH_THRESHOLD_PAIRS = (
    ("dashboard_backup_warning_days", "dashboard_backup_critical_days"),
    ("dashboard_check_warning_days", "dashboard_check_critical_days"),
    ("dashboard_compact_warning_days", "dashboard_compact_critical_days"),
    ("dashboard_restore_check_warning_days", "dashboard_restore_check_critical_days"),
    (
        "dashboard_observe_freshness_warning_days",
        "dashboard_observe_freshness_critical_days",
    ),
)


def _active_oidc_admin_count(db: Session) -> int:
    return (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            User.role == "admin",
            User.oidc_subject.isnot(None),
            User.oidc_subject != "",
        )
        .count()
    )


def get_effective_timeout(db_value, env_value, default_value):
    """
    Get the effective timeout value and its source.
    Priority: DB (if different from default) > Env > Default

    Returns: (value, source) where source is:
    - "saved" if using DB value that differs from default
    - "env" if using env var that differs from default
    - None if value equals default
    """
    # If DB value equals default, treat as not set (allow env to override)
    if db_value == default_value:
        db_value = None

    # Determine effective value and source
    if db_value is not None:
        # DB has a non-default value
        return (db_value, "saved")
    elif env_value != default_value:
        # Env var differs from default
        return (env_value, "env")
    else:
        # Use default
        return (default_value, None)


def get_effective_dashboard_health_threshold(
    settings: SystemSettings, field_name: str
) -> int:
    value = getattr(settings, field_name, None)
    if value is not None:
        return value
    return DEFAULT_DASHBOARD_HEALTH_THRESHOLDS[field_name]


def _validate_report_cron_expression(cron_expression: str) -> None:
    try:
        croniter(cron_expression, datetime.now(timezone.utc))
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "key": "backend.errors.settings.invalidBackupReportSchedule",
                "params": {"field": "backup_reports_cron_expression"},
            },
        ) from exc


# Pydantic models for request/response
from pydantic import BaseModel, Field


class UserCreate(BaseModel):
    username: str
    password: BcryptPassword
    email: Optional[str] = None
    role: str = "viewer"
    full_name: Optional[str] = None


class UserUpdate(BaseModel):
    username: Optional[str] = None
    full_name: Optional[str] = None
    email: Optional[str] = None
    is_active: Optional[bool] = None
    role: Optional[str] = None
    auth_source: Optional[str] = None
    oidc_subject: Optional[str] = None


class PasswordChange(BaseModel):
    current_password: str
    new_password: BcryptPassword


class PasswordReset(BaseModel):
    new_password: BcryptPassword


class UserPreferencesUpdate(BaseModel):
    analytics_enabled: Optional[bool] = None
    analytics_consent_given: Optional[bool] = None
    # An Allow from the consent dialog: a slow one must not replace a newer answer.
    only_if_unanswered: bool = False


class SystemSettingsUpdate(BaseModel):
    # Operation timeouts (in seconds)
    backup_timeout: Optional[int] = None
    mount_timeout: Optional[int] = None
    info_timeout: Optional[int] = None
    list_timeout: Optional[int] = None
    init_timeout: Optional[int] = None
    source_size_timeout: Optional[int] = None

    max_concurrent_backups: Optional[int] = None
    max_concurrent_scheduled_backups: Optional[int] = None
    max_concurrent_scheduled_checks: Optional[int] = None
    max_concurrent_maintenance: Optional[int] = None
    maintenance_counts_toward_backup_limit: Optional[bool] = None
    log_retention_days: Optional[int] = None
    log_save_policy: Optional[str] = None
    log_max_total_size_mb: Optional[int] = None
    log_cleanup_on_startup: Optional[bool] = None
    email_notifications: Optional[bool] = None
    webhook_url: Optional[str] = None
    auto_cleanup: Optional[bool] = None
    cleanup_retention_days: Optional[int] = None
    bypass_lock_on_info: Optional[bool] = (
        None  # Use --bypass-lock for all borg info commands (beta)
    )
    bypass_lock_on_list: Optional[bool] = (
        None  # Use --bypass-lock for all borg list commands (beta)
    )
    lock_breaking_enabled: Optional[bool] = None
    borg2_fast_browse_beta_enabled: Optional[bool] = None
    stats_refresh_interval_minutes: Optional[int] = (
        None  # How often to refresh repository stats (0 = disabled)
    )
    auto_prune_preview: Optional[bool] = None
    dashboard_backup_warning_days: Optional[int] = None
    dashboard_backup_critical_days: Optional[int] = None
    dashboard_check_warning_days: Optional[int] = None
    dashboard_check_critical_days: Optional[int] = None
    dashboard_compact_warning_days: Optional[int] = None
    dashboard_compact_critical_days: Optional[int] = None
    dashboard_restore_check_warning_days: Optional[int] = None
    dashboard_restore_check_critical_days: Optional[int] = None
    dashboard_observe_freshness_warning_days: Optional[int] = None
    dashboard_observe_freshness_critical_days: Optional[int] = None
    backup_monitoring_enabled: Optional[bool] = None
    backup_monitoring_stale_after_days: Optional[int] = None
    backup_monitoring_interval_hours: Optional[int] = None
    backup_monitoring_alert_cooldown_hours: Optional[int] = None
    backup_monitoring_include_observe_repos: Optional[bool] = None
    backup_reports_enabled: Optional[bool] = None
    backup_reports_frequency: Optional[str] = None
    backup_reports_cron_expression: Optional[str] = None
    backup_reports_timezone: Optional[str] = None
    backup_reports_hour_utc: Optional[int] = None
    backup_reports_weekday: Optional[int] = None
    backup_reports_monthday: Optional[int] = None
    backup_reports_include_summary: Optional[bool] = None
    backup_reports_include_stale_repositories: Optional[bool] = None
    backup_reports_include_recent_activity: Optional[bool] = None
    backup_reports_include_restore_checks: Optional[bool] = None

    # MQTT settings
    personal_notifications_enabled: Optional[bool] = None
    mqtt_enabled: Optional[bool] = None
    mqtt_broker_url: Optional[str] = None
    mqtt_broker_port: Optional[int] = None
    mqtt_username: Optional[str] = None
    mqtt_password: Optional[str] = None
    mqtt_client_id: Optional[str] = None
    mqtt_qos: Optional[int] = None
    mqtt_tls_enabled: Optional[bool] = None
    mqtt_tls_ca_cert: Optional[str] = None
    mqtt_tls_client_cert: Optional[str] = None
    mqtt_tls_client_key: Optional[str] = None

    # Metrics settings
    metrics_enabled: Optional[bool] = None
    metrics_require_auth: Optional[bool] = None
    metrics_token: Optional[str] = None
    rotate_metrics_token: Optional[bool] = None

    # Deployment profile
    deployment_type: Optional[str] = None
    enterprise_name: Optional[str] = None

    # Built-in OIDC / SSO settings
    oidc_enabled: Optional[bool] = None
    oidc_disable_local_auth: Optional[bool] = None
    oidc_provider_name: Optional[str] = None
    oidc_discovery_url: Optional[str] = None
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[str] = None
    clear_oidc_client_secret: Optional[bool] = None
    oidc_token_auth_method: Optional[str] = None
    oidc_scopes: Optional[str] = None
    oidc_redirect_uri_override: Optional[str] = None
    oidc_end_session_endpoint_override: Optional[str] = None
    oidc_claim_username: Optional[str] = None
    oidc_claim_email: Optional[str] = None
    oidc_claim_full_name: Optional[str] = None
    oidc_group_claim: Optional[str] = None
    oidc_role_claim: Optional[str] = None
    oidc_admin_groups: Optional[str] = None
    oidc_all_repositories_role_claim: Optional[str] = None
    oidc_new_user_mode: Optional[str] = None
    oidc_new_user_template_username: Optional[str] = None
    oidc_default_role: Optional[str] = None
    oidc_default_all_repositories_role: Optional[str] = None


@router.get("/system")
async def get_system_settings(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get system settings"""
    try:
        # Get settings from database or use defaults
        settings = db.query(SystemSettings).first()
        if not settings:
            # Create default settings - but NOT timeout values
            # Timeout values stay NULL so env vars can be used as fallback
            settings = SystemSettings(
                max_concurrent_backups=1,
                max_concurrent_scheduled_backups=2,
                max_concurrent_scheduled_checks=4,
                log_retention_days=30,
                email_notifications=False,
                webhook_url="",
                auto_cleanup=True,
                cleanup_retention_days=90,
                **DEFAULT_DASHBOARD_HEALTH_THRESHOLDS,
            )
            db.add(settings)
            db.commit()
            db.refresh(settings)

        # The log storage figures are not part of this answer: they cost a
        # stat of every log file, this route is requested on every page, and
        # the log tab reads them from /system/logs/storage.

        # Calculate effective timeout values and their sources
        mount_timeout, mount_source = get_effective_timeout(
            settings.mount_timeout,
            app_settings.borg_mount_timeout,
            DEFAULT_TIMEOUTS["mount_timeout"],
        )
        info_timeout, info_source = get_effective_timeout(
            settings.info_timeout,
            app_settings.borg_info_timeout,
            DEFAULT_TIMEOUTS["info_timeout"],
        )
        list_timeout, list_source = get_effective_timeout(
            settings.list_timeout,
            app_settings.borg_list_timeout,
            DEFAULT_TIMEOUTS["list_timeout"],
        )
        init_timeout, init_source = get_effective_timeout(
            settings.init_timeout,
            app_settings.borg_init_timeout,
            DEFAULT_TIMEOUTS["init_timeout"],
        )
        backup_timeout, backup_source = get_effective_timeout(
            settings.backup_timeout,
            app_settings.backup_timeout,
            DEFAULT_TIMEOUTS["backup_timeout"],
        )
        source_size_timeout, source_size_source = get_effective_timeout(
            settings.source_size_timeout,
            app_settings.source_size_timeout,
            DEFAULT_TIMEOUTS["source_size_timeout"],
        )

        return {
            "success": True,
            "settings": {
                # Operation timeouts (effective values)
                "backup_timeout": backup_timeout,
                "mount_timeout": mount_timeout,
                "info_timeout": info_timeout,
                "list_timeout": list_timeout,
                "init_timeout": init_timeout,
                "source_size_timeout": source_size_timeout,
                # Timeout sources: "saved" (from DB), "env" (from env var), or null (default)
                "timeout_sources": {
                    "backup_timeout": backup_source,
                    "mount_timeout": mount_source,
                    "info_timeout": info_source,
                    "list_timeout": list_source,
                    "init_timeout": init_source,
                    "source_size_timeout": source_size_source,
                },
                # Other settings
                "max_concurrent_backups": settings.max_concurrent_backups,
                "max_concurrent_scheduled_backups": settings.max_concurrent_scheduled_backups
                if settings.max_concurrent_scheduled_backups is not None
                else 2,
                "max_concurrent_scheduled_checks": settings.max_concurrent_scheduled_checks
                if settings.max_concurrent_scheduled_checks is not None
                else 4,
                # 0: no cap, which a NULL column also means.
                "max_concurrent_maintenance": settings.max_concurrent_maintenance or 0,
                "maintenance_counts_toward_backup_limit": bool(
                    settings.maintenance_counts_toward_backup_limit
                ),
                "log_retention_days": settings.log_retention_days,
                "log_save_policy": settings.log_save_policy,
                "log_max_total_size_mb": settings.log_max_total_size_mb,
                "log_cleanup_on_startup": settings.log_cleanup_on_startup,
                "email_notifications": settings.email_notifications,
                "webhook_url": settings.webhook_url,
                "auto_cleanup": settings.auto_cleanup,
                "cleanup_retention_days": settings.cleanup_retention_days,
                "bypass_lock_on_info": settings.bypass_lock_on_info,
                "bypass_lock_on_list": settings.bypass_lock_on_list,
                "lock_breaking_enabled": settings.lock_breaking_enabled,
                "borg2_fast_browse_beta_enabled": settings.borg2_fast_browse_beta_enabled,
                "stats_refresh_interval_minutes": settings.stats_refresh_interval_minutes
                if settings.stats_refresh_interval_minutes is not None
                else 60,
                "last_stats_refresh": serialize_datetime(settings.last_stats_refresh),
                "auto_prune_preview": settings.auto_prune_preview is not False,
                **{
                    field_name: get_effective_dashboard_health_threshold(
                        settings, field_name
                    )
                    for field_name in DEFAULT_DASHBOARD_HEALTH_THRESHOLDS
                },
                "backup_monitoring_enabled": settings.backup_monitoring_enabled,
                "backup_monitoring_stale_after_days": settings.backup_monitoring_stale_after_days
                if settings.backup_monitoring_stale_after_days is not None
                else 3,
                "backup_monitoring_interval_hours": settings.backup_monitoring_interval_hours
                if settings.backup_monitoring_interval_hours is not None
                else 24,
                "backup_monitoring_alert_cooldown_hours": settings.backup_monitoring_alert_cooldown_hours
                if settings.backup_monitoring_alert_cooldown_hours is not None
                else 24,
                "backup_monitoring_include_observe_repos": settings.backup_monitoring_include_observe_repos,
                "backup_monitoring_last_checked_at": serialize_datetime(
                    settings.backup_monitoring_last_checked_at
                ),
                "backup_monitoring_last_alert_sent_at": serialize_datetime(
                    settings.backup_monitoring_last_alert_sent_at
                ),
                "backup_reports_enabled": settings.backup_reports_enabled,
                "backup_reports_frequency": settings.backup_reports_frequency
                or "weekly",
                "backup_reports_cron_expression": settings.backup_reports_cron_expression
                or DEFAULT_BACKUP_REPORT_CRON_EXPRESSION,
                "backup_reports_timezone": settings.backup_reports_timezone
                or get_container_timezone(DEFAULT_SCHEDULE_TIMEZONE),
                "backup_reports_hour_utc": settings.backup_reports_hour_utc
                if settings.backup_reports_hour_utc is not None
                else 8,
                "backup_reports_weekday": settings.backup_reports_weekday
                if settings.backup_reports_weekday is not None
                else 0,
                "backup_reports_monthday": settings.backup_reports_monthday
                if settings.backup_reports_monthday is not None
                else 1,
                "backup_reports_include_summary": settings.backup_reports_include_summary,
                "backup_reports_include_stale_repositories": settings.backup_reports_include_stale_repositories,
                "backup_reports_include_recent_activity": settings.backup_reports_include_recent_activity,
                "backup_reports_include_restore_checks": settings.backup_reports_include_restore_checks,
                "backup_reports_last_sent_at": serialize_datetime(
                    settings.backup_reports_last_sent_at
                ),
                "app_version": get_runtime_app_version(),
                # MQTT settings
                "personal_notifications_enabled": bool(
                    settings.personal_notifications_enabled
                ),
                "mqtt_enabled": settings.mqtt_enabled,
                "mqtt_broker_url": settings.mqtt_broker_url,
                "mqtt_broker_port": settings.mqtt_broker_port,
                "mqtt_username": settings.mqtt_username,
                "mqtt_client_id": settings.mqtt_client_id,
                "mqtt_qos": settings.mqtt_qos,
                "mqtt_tls_enabled": settings.mqtt_tls_enabled,
                "mqtt_tls_ca_cert": settings.mqtt_tls_ca_cert,
                "mqtt_tls_client_cert": settings.mqtt_tls_client_cert,
                "mqtt_tls_client_key": settings.mqtt_tls_client_key,
                "mqtt_password_set": bool(
                    settings.mqtt_password
                ),  # Indicate if password is set (without exposing it)
                "metrics_enabled": settings.metrics_enabled
                if settings.metrics_enabled is not None
                else False,
                "metrics_require_auth": settings.metrics_require_auth
                if settings.metrics_require_auth is not None
                else False,
                "metrics_token_set": bool(settings.metrics_token),
                "oidc_enabled": settings.oidc_enabled,
                "oidc_disable_local_auth": settings.oidc_disable_local_auth,
                "oidc_provider_name": settings.oidc_provider_name or "Single sign-on",
                "oidc_discovery_url": settings.oidc_discovery_url,
                "oidc_client_id": settings.oidc_client_id,
                "oidc_client_secret_set": bool(settings.oidc_client_secret_encrypted),
                "oidc_token_auth_method": settings.oidc_token_auth_method
                or "client_secret_post",
                "oidc_scopes": settings.oidc_scopes or "openid profile email",
                "oidc_redirect_uri_override": settings.oidc_redirect_uri_override,
                "oidc_end_session_endpoint_override": settings.oidc_end_session_endpoint_override,
                "oidc_claim_username": settings.oidc_claim_username
                or "preferred_username",
                "oidc_claim_email": settings.oidc_claim_email or "email",
                "oidc_claim_full_name": settings.oidc_claim_full_name or "name",
                "oidc_group_claim": settings.oidc_group_claim,
                "oidc_role_claim": settings.oidc_role_claim,
                "oidc_admin_groups": settings.oidc_admin_groups,
                "oidc_all_repositories_role_claim": settings.oidc_all_repositories_role_claim,
                "oidc_new_user_mode": settings.oidc_new_user_mode or "viewer",
                "oidc_new_user_template_username": settings.oidc_new_user_template_username,
                "oidc_default_role": settings.oidc_default_role or "viewer",
                "oidc_default_all_repositories_role": settings.oidc_default_all_repositories_role
                or "viewer",
                "oidc_active_admin_count": _active_oidc_admin_count(db),
            },
        }
    except Exception as e:
        logger.error("Failed to get system settings", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedRetrieveSystemSettings",
                "params": {"error": str(e)},
            },
        )


@router.put("/system")
async def update_system_settings(
    settings_update: SystemSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update system settings (admin only)"""
    try:
        # Validate log management settings
        warnings = []

        if settings_update.log_save_policy is not None:
            valid_policies = ["failed_only", "failed_and_warnings", "all_jobs"]
            if settings_update.log_save_policy not in valid_policies:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.invalidLogSavePolicy",
                        "params": {"policies": ", ".join(valid_policies)},
                    },
                )

        if settings_update.log_max_total_size_mb is not None:
            if settings_update.log_max_total_size_mb < 10:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.logSizeTooSmall"},
                )

            # Check if new limit is below current usage
            from app.services.log_manager import log_manager

            try:
                # a stat of every log file: off the event loop
                log_storage = await _off_loop(log_manager.calculate_log_storage)
                if log_storage["total_size_mb"] > settings_update.log_max_total_size_mb:
                    warnings.append(
                        f"Warning: Current log storage ({log_storage['total_size_mb']} MB) exceeds new limit "
                        f"({settings_update.log_max_total_size_mb} MB). Consider running log cleanup."
                    )
            except Exception as e:
                logger.warning(
                    "Failed to check log storage for validation", error=str(e)
                )

        concurrency_fields = {
            "max_concurrent_backups": settings_update.max_concurrent_backups,
            "max_concurrent_scheduled_backups": settings_update.max_concurrent_scheduled_backups,
            "max_concurrent_scheduled_checks": settings_update.max_concurrent_scheduled_checks,
            "max_concurrent_maintenance": settings_update.max_concurrent_maintenance,
        }
        for field_name, value in concurrency_fields.items():
            if value is not None and value < 0:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.invalidConcurrencyLimit",
                        "params": {"field": field_name},
                    },
                )

        dashboard_threshold_updates = {
            field_name: getattr(settings_update, field_name)
            for field_name in DEFAULT_DASHBOARD_HEALTH_THRESHOLDS
        }
        for field_name, value in dashboard_threshold_updates.items():
            if value is not None and (
                value < 1 or value > MAX_DASHBOARD_HEALTH_THRESHOLD_DAYS
            ):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.invalidDashboardHealthThreshold",
                        "params": {
                            "field": field_name,
                            "max": MAX_DASHBOARD_HEALTH_THRESHOLD_DAYS,
                        },
                    },
                )

        monitoring_numeric_updates = {
            "backup_monitoring_stale_after_days": settings_update.backup_monitoring_stale_after_days,
            "backup_monitoring_interval_hours": settings_update.backup_monitoring_interval_hours,
            "backup_monitoring_alert_cooldown_hours": settings_update.backup_monitoring_alert_cooldown_hours,
        }
        for field_name, value in monitoring_numeric_updates.items():
            if value is not None:
                max_value = (
                    MAX_BACKUP_MONITORING_INTERVAL_HOURS
                    if field_name != "backup_monitoring_stale_after_days"
                    else MAX_BACKUP_MONITORING_DAYS
                )
                min_value = (
                    0 if field_name == "backup_monitoring_alert_cooldown_hours" else 1
                )
                if value < min_value or value > max_value:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "key": "backend.errors.settings.invalidBackupMonitoringSetting",
                            "params": {"field": field_name, "max": max_value},
                        },
                    )

        if settings_update.backup_reports_frequency is not None:
            if (
                settings_update.backup_reports_frequency
                not in VALID_BACKUP_REPORT_FREQUENCIES
            ):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.invalidBackupReportFrequency",
                        "params": {
                            "frequencies": ", ".join(
                                sorted(VALID_BACKUP_REPORT_FREQUENCIES)
                            )
                        },
                    },
                )
        if settings_update.backup_reports_cron_expression is not None:
            _validate_report_cron_expression(
                settings_update.backup_reports_cron_expression
            )
        if settings_update.backup_reports_timezone is not None:
            try:
                settings_update.backup_reports_timezone = normalize_schedule_timezone(
                    settings_update.backup_reports_timezone
                )
            except InvalidScheduleTimezone as exc:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.schedule.invalidTimezone",
                        "params": {"error": str(exc)},
                    },
                ) from exc
        if settings_update.backup_reports_hour_utc is not None and (
            settings_update.backup_reports_hour_utc < 0
            or settings_update.backup_reports_hour_utc > MAX_BACKUP_REPORT_HOUR_UTC
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.invalidBackupReportSchedule",
                    "params": {"field": "backup_reports_hour_utc"},
                },
            )
        if settings_update.backup_reports_weekday is not None and (
            settings_update.backup_reports_weekday < 0
            or settings_update.backup_reports_weekday > 6
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.invalidBackupReportSchedule",
                    "params": {"field": "backup_reports_weekday"},
                },
            )
        if settings_update.backup_reports_monthday is not None and (
            settings_update.backup_reports_monthday < 1
            or settings_update.backup_reports_monthday > MAX_BACKUP_REPORT_MONTHDAY
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.invalidBackupReportSchedule",
                    "params": {"field": "backup_reports_monthday"},
                },
            )

        if any(
            getattr(settings_update, field_name) is not None
            for field_name in BACKUP_MONITORING_FEATURE_FIELDS
        ):
            require_feature_access(db, "alerting_monitoring")
        if any(
            getattr(settings_update, field_name) is not None
            for field_name in BACKUP_REPORT_FEATURE_FIELDS
        ):
            require_feature_access(db, "backup_reports")

        settings = db.query(SystemSettings).first()
        if not settings:
            settings = SystemSettings()
            db.add(settings)

        def resolve_dashboard_threshold(field_name: str) -> int:
            updated_value = dashboard_threshold_updates[field_name]
            if updated_value is not None:
                return updated_value
            current_value = getattr(settings, field_name, None)
            if current_value is not None:
                return current_value
            return DEFAULT_DASHBOARD_HEALTH_THRESHOLDS[field_name]

        for warning_field, critical_field in DASHBOARD_HEALTH_THRESHOLD_PAIRS:
            if resolve_dashboard_threshold(warning_field) > resolve_dashboard_threshold(
                critical_field
            ):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.invalidDashboardHealthThresholdOrder",
                        "params": {
                            "warning_field": warning_field,
                            "critical_field": critical_field,
                        },
                    },
                )

        # Update settings
        # Operation timeouts - save NULL if value equals default OR env value (so env/default can be used)
        # This ensures "from env" shows correctly when value matches env var
        if settings_update.mount_timeout is not None:
            if settings_update.mount_timeout in (
                DEFAULT_TIMEOUTS["mount_timeout"],
                app_settings.borg_mount_timeout,
            ):
                settings.mount_timeout = None
            else:
                settings.mount_timeout = settings_update.mount_timeout
        if settings_update.info_timeout is not None:
            if settings_update.info_timeout in (
                DEFAULT_TIMEOUTS["info_timeout"],
                app_settings.borg_info_timeout,
            ):
                settings.info_timeout = None
            else:
                settings.info_timeout = settings_update.info_timeout
        if settings_update.list_timeout is not None:
            if settings_update.list_timeout in (
                DEFAULT_TIMEOUTS["list_timeout"],
                app_settings.borg_list_timeout,
            ):
                settings.list_timeout = None
            else:
                settings.list_timeout = settings_update.list_timeout
        if settings_update.init_timeout is not None:
            if settings_update.init_timeout in (
                DEFAULT_TIMEOUTS["init_timeout"],
                app_settings.borg_init_timeout,
            ):
                settings.init_timeout = None
            else:
                settings.init_timeout = settings_update.init_timeout
        if settings_update.backup_timeout is not None:
            if settings_update.backup_timeout in (
                DEFAULT_TIMEOUTS["backup_timeout"],
                app_settings.backup_timeout,
            ):
                settings.backup_timeout = None
            else:
                settings.backup_timeout = settings_update.backup_timeout
        if settings_update.source_size_timeout is not None:
            if settings_update.source_size_timeout in (
                DEFAULT_TIMEOUTS["source_size_timeout"],
                app_settings.source_size_timeout,
            ):
                settings.source_size_timeout = None
            else:
                settings.source_size_timeout = settings_update.source_size_timeout
        # Other settings
        if settings_update.max_concurrent_backups is not None:
            settings.max_concurrent_backups = settings_update.max_concurrent_backups
        if settings_update.max_concurrent_scheduled_backups is not None:
            settings.max_concurrent_scheduled_backups = (
                settings_update.max_concurrent_scheduled_backups
            )
        if settings_update.max_concurrent_scheduled_checks is not None:
            settings.max_concurrent_scheduled_checks = (
                settings_update.max_concurrent_scheduled_checks
            )
        if settings_update.max_concurrent_maintenance is not None:
            settings.max_concurrent_maintenance = (
                settings_update.max_concurrent_maintenance
            )
        if settings_update.maintenance_counts_toward_backup_limit is not None:
            settings.maintenance_counts_toward_backup_limit = (
                settings_update.maintenance_counts_toward_backup_limit
            )
        if settings_update.log_retention_days is not None:
            settings.log_retention_days = settings_update.log_retention_days
        if settings_update.log_save_policy is not None:
            settings.log_save_policy = settings_update.log_save_policy
        if settings_update.log_max_total_size_mb is not None:
            settings.log_max_total_size_mb = settings_update.log_max_total_size_mb
        if settings_update.log_cleanup_on_startup is not None:
            settings.log_cleanup_on_startup = settings_update.log_cleanup_on_startup
        if settings_update.email_notifications is not None:
            settings.email_notifications = settings_update.email_notifications
        if settings_update.webhook_url is not None:
            settings.webhook_url = settings_update.webhook_url
        if settings_update.auto_cleanup is not None:
            settings.auto_cleanup = settings_update.auto_cleanup
        if settings_update.cleanup_retention_days is not None:
            settings.cleanup_retention_days = settings_update.cleanup_retention_days
        if settings_update.bypass_lock_on_info is not None:
            settings.bypass_lock_on_info = settings_update.bypass_lock_on_info
        if settings_update.bypass_lock_on_list is not None:
            settings.bypass_lock_on_list = settings_update.bypass_lock_on_list
        if settings_update.lock_breaking_enabled is not None:
            settings.lock_breaking_enabled = settings_update.lock_breaking_enabled
        if settings_update.borg2_fast_browse_beta_enabled is not None:
            settings.borg2_fast_browse_beta_enabled = (
                settings_update.borg2_fast_browse_beta_enabled
            )
        if settings_update.stats_refresh_interval_minutes is not None:
            settings.stats_refresh_interval_minutes = (
                settings_update.stats_refresh_interval_minutes
            )
        if settings_update.auto_prune_preview is not None:
            settings.auto_prune_preview = settings_update.auto_prune_preview
        for field_name, value in dashboard_threshold_updates.items():
            if value is not None:
                setattr(settings, field_name, value)
        if settings_update.backup_monitoring_enabled is not None:
            settings.backup_monitoring_enabled = (
                settings_update.backup_monitoring_enabled
            )
        if settings_update.backup_monitoring_stale_after_days is not None:
            settings.backup_monitoring_stale_after_days = (
                settings_update.backup_monitoring_stale_after_days
            )
        if settings_update.backup_monitoring_interval_hours is not None:
            settings.backup_monitoring_interval_hours = (
                settings_update.backup_monitoring_interval_hours
            )
        if settings_update.backup_monitoring_alert_cooldown_hours is not None:
            settings.backup_monitoring_alert_cooldown_hours = (
                settings_update.backup_monitoring_alert_cooldown_hours
            )
        if settings_update.backup_monitoring_include_observe_repos is not None:
            settings.backup_monitoring_include_observe_repos = (
                settings_update.backup_monitoring_include_observe_repos
            )
        if settings_update.backup_reports_enabled is not None:
            settings.backup_reports_enabled = settings_update.backup_reports_enabled
        if settings_update.backup_reports_frequency is not None:
            settings.backup_reports_frequency = settings_update.backup_reports_frequency
        if settings_update.backup_reports_cron_expression is not None:
            settings.backup_reports_cron_expression = (
                settings_update.backup_reports_cron_expression
            )
        if settings_update.backup_reports_timezone is not None:
            settings.backup_reports_timezone = settings_update.backup_reports_timezone
        if settings_update.backup_reports_hour_utc is not None:
            settings.backup_reports_hour_utc = settings_update.backup_reports_hour_utc
        if settings_update.backup_reports_weekday is not None:
            settings.backup_reports_weekday = settings_update.backup_reports_weekday
        if settings_update.backup_reports_monthday is not None:
            settings.backup_reports_monthday = settings_update.backup_reports_monthday
        if settings_update.backup_reports_include_summary is not None:
            settings.backup_reports_include_summary = (
                settings_update.backup_reports_include_summary
            )
        if settings_update.backup_reports_include_stale_repositories is not None:
            settings.backup_reports_include_stale_repositories = (
                settings_update.backup_reports_include_stale_repositories
            )
        if settings_update.backup_reports_include_recent_activity is not None:
            settings.backup_reports_include_recent_activity = (
                settings_update.backup_reports_include_recent_activity
            )
        if settings_update.backup_reports_include_restore_checks is not None:
            settings.backup_reports_include_restore_checks = (
                settings_update.backup_reports_include_restore_checks
            )

        if settings_update.personal_notifications_enabled is not None:
            settings.personal_notifications_enabled = (
                settings_update.personal_notifications_enabled
            )

        # MQTT settings
        if settings_update.mqtt_enabled is not None:
            settings.mqtt_enabled = settings_update.mqtt_enabled
        if settings_update.mqtt_broker_url is not None:
            settings.mqtt_broker_url = settings_update.mqtt_broker_url
        if settings_update.mqtt_broker_port is not None:
            settings.mqtt_broker_port = settings_update.mqtt_broker_port
        if settings_update.mqtt_username is not None:
            settings.mqtt_username = settings_update.mqtt_username
        if settings_update.mqtt_password is not None:
            if settings_update.mqtt_password == "":
                settings.mqtt_password = None
            else:
                settings.mqtt_password = settings_update.mqtt_password
        if settings_update.mqtt_client_id is not None:
            settings.mqtt_client_id = settings_update.mqtt_client_id
        if settings_update.mqtt_qos is not None:
            settings.mqtt_qos = settings_update.mqtt_qos
        if settings_update.mqtt_tls_enabled is not None:
            settings.mqtt_tls_enabled = settings_update.mqtt_tls_enabled
        if settings_update.mqtt_tls_ca_cert is not None:
            settings.mqtt_tls_ca_cert = settings_update.mqtt_tls_ca_cert
        if settings_update.mqtt_tls_client_cert is not None:
            settings.mqtt_tls_client_cert = settings_update.mqtt_tls_client_cert
        if settings_update.mqtt_tls_client_key is not None:
            settings.mqtt_tls_client_key = settings_update.mqtt_tls_client_key

        generated_metrics_token = None

        # Metrics settings
        if settings_update.metrics_enabled is not None:
            settings.metrics_enabled = settings_update.metrics_enabled
        if settings_update.metrics_require_auth is not None:
            settings.metrics_require_auth = settings_update.metrics_require_auth
        if settings_update.metrics_token is not None:
            if settings_update.metrics_token == "":
                settings.metrics_token = None
            else:
                settings.metrics_token = settings_update.metrics_token
                generated_metrics_token = settings.metrics_token
        if settings_update.rotate_metrics_token:
            settings.metrics_token = secrets.token_urlsafe(32)
            generated_metrics_token = settings.metrics_token
        elif settings.metrics_require_auth and not settings.metrics_token:
            settings.metrics_token = secrets.token_urlsafe(32)
            generated_metrics_token = settings.metrics_token

        # Keep persisted metrics state internally consistent when the endpoint is disabled.
        if settings.metrics_enabled is False:
            settings.metrics_require_auth = False

        if settings_update.deployment_type is not None:
            if settings_update.deployment_type not in ("individual", "enterprise"):
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.invalidDeploymentType"},
                )
            settings.deployment_type = settings_update.deployment_type

        if settings_update.enterprise_name is not None:
            settings.enterprise_name = settings_update.enterprise_name.strip() or None

        valid_oidc_new_user_modes = {"deny", "viewer", "pending", "template"}
        if (
            settings_update.oidc_new_user_mode is not None
            and settings_update.oidc_new_user_mode not in valid_oidc_new_user_modes
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.invalidOidcNewUserMode",
                    "params": {"modes": ", ".join(sorted(valid_oidc_new_user_modes))},
                },
            )

        if (
            settings_update.oidc_default_role is not None
            and settings_update.oidc_default_role not in GLOBAL_ROLE_RANK
        ):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.settings.invalidOidcDefaultRole"},
            )

        if (
            settings_update.oidc_default_all_repositories_role is not None
            and settings_update.oidc_default_all_repositories_role
            not in REPOSITORY_ROLE_RANK
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.invalidOidcDefaultRepositoryRole"
                },
            )

        valid_oidc_token_auth_methods = {"client_secret_post", "client_secret_basic"}
        if (
            settings_update.oidc_token_auth_method is not None
            and settings_update.oidc_token_auth_method
            not in valid_oidc_token_auth_methods
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.invalidOidcTokenAuthMethod",
                    "params": {
                        "methods": ", ".join(sorted(valid_oidc_token_auth_methods))
                    },
                },
            )

        if settings_update.oidc_enabled is not None:
            settings.oidc_enabled = settings_update.oidc_enabled
        if settings_update.oidc_disable_local_auth is not None:
            settings.oidc_disable_local_auth = settings_update.oidc_disable_local_auth
        if settings_update.oidc_provider_name is not None:
            settings.oidc_provider_name = (
                settings_update.oidc_provider_name.strip() or "Single sign-on"
            )
        if settings_update.oidc_discovery_url is not None:
            settings.oidc_discovery_url = (
                settings_update.oidc_discovery_url.strip() or None
            )
        if settings_update.oidc_client_id is not None:
            settings.oidc_client_id = settings_update.oidc_client_id.strip() or None
        if settings_update.clear_oidc_client_secret:
            settings.oidc_client_secret_encrypted = None
        elif settings_update.oidc_client_secret is not None:
            if settings_update.oidc_client_secret == "":
                settings.oidc_client_secret_encrypted = None
            else:
                settings.oidc_client_secret_encrypted = encrypt_secret(
                    settings_update.oidc_client_secret
                )
        if settings_update.oidc_token_auth_method is not None:
            settings.oidc_token_auth_method = settings_update.oidc_token_auth_method
        if settings_update.oidc_scopes is not None:
            settings.oidc_scopes = (
                settings_update.oidc_scopes.strip() or "openid profile email"
            )
        if settings_update.oidc_redirect_uri_override is not None:
            settings.oidc_redirect_uri_override = (
                settings_update.oidc_redirect_uri_override.strip() or None
            )
        if settings_update.oidc_end_session_endpoint_override is not None:
            settings.oidc_end_session_endpoint_override = (
                settings_update.oidc_end_session_endpoint_override.strip() or None
            )
        if settings_update.oidc_claim_username is not None:
            settings.oidc_claim_username = (
                settings_update.oidc_claim_username.strip() or "preferred_username"
            )
        if settings_update.oidc_claim_email is not None:
            settings.oidc_claim_email = (
                settings_update.oidc_claim_email.strip() or "email"
            )
        if settings_update.oidc_claim_full_name is not None:
            settings.oidc_claim_full_name = (
                settings_update.oidc_claim_full_name.strip() or "name"
            )
        if settings_update.oidc_group_claim is not None:
            settings.oidc_group_claim = settings_update.oidc_group_claim.strip() or None
        if settings_update.oidc_role_claim is not None:
            settings.oidc_role_claim = settings_update.oidc_role_claim.strip() or None
        if settings_update.oidc_admin_groups is not None:
            settings.oidc_admin_groups = (
                settings_update.oidc_admin_groups.strip() or None
            )
        if settings_update.oidc_all_repositories_role_claim is not None:
            settings.oidc_all_repositories_role_claim = (
                settings_update.oidc_all_repositories_role_claim.strip() or None
            )
        if settings_update.oidc_new_user_mode is not None:
            settings.oidc_new_user_mode = settings_update.oidc_new_user_mode
        if settings_update.oidc_new_user_template_username is not None:
            settings.oidc_new_user_template_username = (
                settings_update.oidc_new_user_template_username.strip() or None
            )
        if settings_update.oidc_default_role is not None:
            settings.oidc_default_role = settings_update.oidc_default_role
        if settings_update.oidc_default_all_repositories_role is not None:
            settings.oidc_default_all_repositories_role = (
                normalize_repository_role_for_global_role(
                    settings.oidc_default_role or "viewer",
                    settings_update.oidc_default_all_repositories_role,
                )
            )

        if (
            settings.oidc_new_user_mode == "template"
            and not settings.oidc_new_user_template_username
        ):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.settings.oidcTemplateUserRequired"},
            )

        if settings.oidc_disable_local_auth and not settings.oidc_enabled:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.settings.oidcLocalAuthRequiresOidc"},
            )

        if settings.oidc_disable_local_auth and _active_oidc_admin_count(db) <= 0:
            raise HTTPException(
                status_code=400,
                detail={
                    "key": "backend.errors.settings.oidcLocalAuthRequiresOidcAdmin"
                },
            )

        if settings.oidc_enabled and (
            not settings.oidc_discovery_url
            or not settings.oidc_client_id
            or not settings.oidc_client_secret_encrypted
        ):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.settings.oidcConfigurationIncomplete"},
            )

        settings.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(settings)

        # Reconfigure MQTT runtime immediately so in-memory enabled state tracks
        # changes to mqtt_enabled without restart.
        try:
            from app.services.mqtt_service import (
                mqtt_service,
                build_mqtt_runtime_config,
            )

            mqtt_config = build_mqtt_runtime_config(settings)
            mqtt_service.configure(mqtt_config)

            if mqtt_config["enabled"]:
                mqtt_service.sync_state_with_db(db, reason="settings_update")
        except Exception as mqtt_error:
            logger.warning(
                "Failed to apply MQTT runtime reconfiguration", error=str(mqtt_error)
            )

        logger.info("System settings updated", user=current_user.username)

        response = {
            "success": True,
            "message": "backend.success.settings.systemSettingsUpdated",
            "settings": {
                field_name: get_effective_dashboard_health_threshold(
                    settings, field_name
                )
                for field_name in DEFAULT_DASHBOARD_HEALTH_THRESHOLDS
            },
        }
        if generated_metrics_token:
            response["generated_metrics_token"] = generated_metrics_token
        if warnings:
            response["warnings"] = warnings

        return response
    except HTTPException:
        # Re-raise HTTP exceptions (like validation errors) as-is
        raise
    except Exception as e:
        logger.error("Failed to update system settings", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedUpdateSystemSettings",
                "params": {"error": str(e)},
            },
        )


async def _run_stats_refresh_background(repo_ids: list, username: str):
    """Background task to refresh stats for all repositories.

    The refresh is the `stats` and `archive_sync` index chain (spec 8.1, 8.2),
    which the operations runner executes; this only enqueues it."""
    await run_off_loop(_enqueue_stats_refresh, repo_ids, username)


def _enqueue_stats_refresh(repo_ids: list, username: str) -> None:
    from app.database.database import SessionLocal
    from app.services.operations.enqueue import enqueue_chain

    db = SessionLocal()
    try:
        success_count = 0
        error_count = 0

        for repo_id in repo_ids:
            repo = db.query(Repository).filter(Repository.id == repo_id).first()
            if not repo:
                continue
            try:
                enqueue_chain(
                    db,
                    ["stats", "archive_sync"],
                    repository_id=repo.id,
                    trigger="manual",
                )
                success_count += 1
            except Exception as e:
                # `enqueue_chain` commits, so a failed commit leaves this
                # session unusable: without the rollback the next
                # repository's query raises and the rest of the list is
                # never enqueued.
                db.rollback()
                logger.error(
                    "Error refreshing stats for repository",
                    repo_id=repo.id,
                    repo_name=repo.name,
                    error=str(e),
                )
                error_count += 1

        # `last_stats_refresh` is not written here: the frontend reads it as
        # the signal that statistics have actually been refreshed, and the
        # `stats` executor sets it when the work finishes. Writing it at
        # enqueue time would stop the polling and show the old sizes as new.
        logger.info(
            "Background stats refresh enqueued",
            user=username,
            enqueued=success_count,
            errors=error_count,
        )
    except Exception as e:
        logger.error("Background stats refresh failed", error=str(e))
    finally:
        db.close()


@router.post("/refresh-stats")
@queries_in_threads
async def refresh_all_stats(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    Manually trigger a refresh of all repository statistics.
    Runs in the background and returns immediately.
    Check last_stats_refresh timestamp to know when it completed.
    """
    try:
        # The database work runs in a thread; the task starts here, on the
        # loop it belongs to.
        def repositories() -> tuple[str, list[int]]:
            username = current_user.username
            logger.info("Manual stats refresh triggered", user=username)

            # Get all repository IDs
            repos = db.query(Repository).all()
            repo_ids = [r.id for r in repos]
            db.rollback()  # the read is over: the connection goes back
            return username, repo_ids

        username, repo_ids = await run_off_loop(repositories)

        if not repo_ids:
            return {
                "success": True,
                "message": "backend.success.settings.noRepositoriesToRefresh",
                "repository_count": 0,
            }

        # Start background task
        asyncio.create_task(_run_stats_refresh_background(repo_ids, username))

        return {
            "success": True,
            "message": {
                "key": "backend.success.settings.statsRefreshStarted",
                "params": {"count": len(repo_ids)},
            },
            "repository_count": len(repo_ids),
        }
    except Exception as e:
        logger.error("Failed to start stats refresh", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedStartStatsRefresh",
                "params": {"error": str(e)},
            },
        )


@router.post("/backup-monitoring/run")
async def run_backup_monitoring_now(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Manually run backup freshness monitoring."""
    require_any_role(
        current_user, "admin", detail_key="backend.errors.settings.adminAccessRequired"
    )
    require_feature_access(db, "alerting_monitoring")
    try:
        return await backup_monitoring_service.run_backup_monitoring(
            db, datetime.now(timezone.utc), force=True
        )
    except Exception as e:
        logger.error("Failed to run backup monitoring", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedRunBackupMonitoring",
                "params": {"error": str(e)},
            },
        )


@router.post("/backup-reports/send")
async def send_backup_report_now(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Manually send a backup health report."""
    require_any_role(
        current_user, "admin", detail_key="backend.errors.settings.adminAccessRequired"
    )
    require_feature_access(db, "backup_reports")
    try:
        return await backup_monitoring_service.send_backup_report_now(
            db, datetime.now(timezone.utc)
        )
    except Exception as e:
        logger.error("Failed to send backup report", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedSendBackupReport",
                "params": {"error": str(e)},
            },
        )


@router.get("/backup-reports/restore-checks.csv")
def download_restore_check_report(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Restore verification report as CSV: every repository's restore-check
    coverage, for auditors."""
    from fastapi.responses import Response

    from app.services.restore_check_coverage import restore_check_coverage_csv

    require_any_role(
        current_user, "admin", detail_key="backend.errors.settings.adminAccessRequired"
    )
    require_feature_access(db, "backup_reports")
    now = datetime.now(timezone.utc)
    body = restore_check_coverage_csv(db, db.query(Repository).all(), now)
    filename = f"restore-verification-{now:%Y-%m-%d}.csv"
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/users")
def get_users(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_admin_user)
):
    """Get all users (admin only)"""
    try:
        users = db.query(User).all()
        return {
            "success": True,
            "users": [
                {
                    "id": user.id,
                    "username": user.username,
                    "full_name": user.full_name,
                    "email": user.email,
                    "is_active": user.is_active,
                    "role": user.role,
                    "all_repositories_role": user.all_repositories_role,
                    "auth_source": getattr(user, "auth_source", "local"),
                    "oidc_subject": getattr(user, "oidc_subject", None),
                    "created_at": serialize_datetime(user.created_at),
                    "last_login": serialize_datetime(user.last_login),
                }
                for user in users
            ],
        }
    except Exception as e:
        logger.error("Failed to get users", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedRetrieveUsers",
                "params": {"error": str(e)},
            },
        )


@router.post("/users")
@ends_read_on_return
def create_user(
    user_data: UserCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new user (admin only)"""
    try:
        created_by = current_user.username
        hashed_password = get_password_hash(user_data.password)

        with user_creation_turn:
            # Check user limit by plan
            current_plan = get_current_plan(db)
            user_count = db.query(User).count()
            limit = USER_LIMITS[current_plan]
            if limit is not None and user_count >= limit:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "key": "backend.errors.plan.userLimitReached",
                        # The paywall behind the limit, so the app counts it like
                        # any other blocked feature.
                        "feature": "extra_users",
                        # Pro lifts the Community limit; past Pro's, only Enterprise does.
                        "required": (
                            FEATURES["extra_users"].value
                            if current_plan == Plan.COMMUNITY
                            else Plan.ENTERPRISE.value
                        ),
                        "current": current_plan.value,
                        "limit": limit,
                    },
                )

            # Check if username already exists
            existing_user = (
                db.query(User).filter(User.username == user_data.username).first()
            )
            if existing_user:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.usernameAlreadyExists"},
                )

            # Check if email already exists
            existing_email = (
                db.query(User).filter(User.email == user_data.email).first()
            )
            if existing_email:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.emailAlreadyExists"},
                )

            # Create new user
            new_user = User(
                username=user_data.username,
                full_name=user_data.full_name,
                email=user_data.email,
                password_hash=hashed_password,
                role=user_data.role,
                all_repositories_role=default_repository_role_for_global_role(
                    user_data.role
                ),
                is_active=True,
            )

            db.add(new_user)
            try:
                db.commit()
            except IntegrityError:
                # An account update can take the username or email after the
                # checks; the turn above is only taken by creations.
                db.rollback()
                taken = taken_user_key(db, user_data.username, user_data.email)
                if taken is None:
                    raise
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.usernameAlreadyExists"
                        if taken == "username"
                        else "backend.errors.settings.emailAlreadyExists"
                    },
                )
            db.refresh(new_user)

        logger.info(
            "User created",
            username=user_data.username,
            created_by=created_by,
        )

        return {
            "success": True,
            "message": "backend.success.settings.userCreated",
            "user": {
                "id": new_user.id,
                "username": new_user.username,
                "full_name": new_user.full_name,
                "email": new_user.email,
                "is_active": new_user.is_active,
                "role": new_user.role,
                "all_repositories_role": new_user.all_repositories_role,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to create user", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedCreateUser",
                "params": {"error": str(e)},
            },
        )


@router.put("/users/{user_id}")
async def update_user(
    user_id: int,
    user_data: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update user (admin only)"""
    try:
        fields_set = getattr(user_data, "model_fields_set", None)
        if fields_set is None:
            fields_set = getattr(user_data, "__fields_set__", set())
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.settings.userNotFound"}
            )

        # Update user fields
        if user_data.username is not None:
            # Check if username already exists
            existing_user = (
                db.query(User)
                .filter(User.username == user_data.username, User.id != user_id)
                .first()
            )
            if existing_user:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.usernameAlreadyExists"},
                )
            user.username = user_data.username

        if user_data.full_name is not None:
            user.full_name = user_data.full_name.strip() or None

        if user_data.email is not None:
            # Check if email already exists
            existing_email = (
                db.query(User)
                .filter(User.email == user_data.email, User.id != user_id)
                .first()
            )
            if existing_email:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.emailAlreadyExists"},
                )
            user.email = user_data.email

        if user_data.is_active is not None:
            user.is_active = user_data.is_active
            if not user_data.is_active:
                end_user_sessions(db, user.id)

        if user_data.role is not None:
            user.role = user_data.role
            user.all_repositories_role = normalize_repository_role_for_global_role(
                user.role,
                user.all_repositories_role,
            )

        if user_data.auth_source is not None:
            if user_data.auth_source not in {"local", "oidc"}:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "key": "backend.errors.settings.invalidAuthSource",
                        "params": {"sources": "local, oidc"},
                    },
                )
            user.auth_source = user_data.auth_source

        if "oidc_subject" in fields_set:
            oidc_subject = (
                user_data.oidc_subject.strip() if user_data.oidc_subject else None
            )
            oidc_subject = oidc_subject or None
            if oidc_subject:
                existing_subject_user = (
                    db.query(User)
                    .filter(User.oidc_subject == oidc_subject, User.id != user_id)
                    .first()
                )
                if existing_subject_user is not None:
                    raise HTTPException(
                        status_code=409,
                        detail={"key": "backend.errors.auth.oidcIdentityConflict"},
                    )
                user.auth_source = "oidc"
            else:
                user.oidc_last_id_token_encrypted = None
                if user.auth_source == "oidc":
                    user.auth_source = "local"
            user.oidc_subject = oidc_subject

        user.updated_at = datetime.utcnow()
        db.commit()

        logger.info("User updated", user_id=user_id, updated_by=current_user.username)

        return {"success": True, "message": "backend.success.settings.userUpdated"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update user", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedUpdateUser",
                "params": {"error": str(e)},
            },
        )


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete user (admin only)"""
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.settings.userNotFound"}
            )

        # Prevent deleting the last admin user
        if user.is_admin:
            admin_count = db.query(User).filter(User.role == "admin").count()
            if admin_count <= 1:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.cannotDeleteLastAdmin"},
                )

        # Prevent deleting yourself
        if user.id == current_user.id:
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.settings.cannotDeleteOwnAccount"},
            )

        detach_user_delete_references(db, user.id)
        db.delete(user)
        db.commit()

        logger.info("User deleted", user_id=user_id, deleted_by=current_user.username)

        return {"success": True, "message": "backend.success.settings.userDeleted"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to delete user", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedDeleteUser",
                "params": {"error": str(e)},
            },
        )


@router.post("/users/{user_id}/reset-password")
@ends_read_on_return
def reset_user_password(
    user_id: int,
    password_data: PasswordReset,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Reset user password (admin only)"""
    try:
        reset_by = current_user.username
        hashed_password = get_password_hash(password_data.new_password)

        # One write by id: a user deleted meanwhile is not found, not a 500.
        reset = (
            db.query(User)
            .filter(User.id == user_id)
            .update(
                {"password_hash": hashed_password, "updated_at": datetime.utcnow()},
                synchronize_session=False,
            )
        )
        if reset != 1:
            db.rollback()
            raise HTTPException(
                status_code=404, detail={"key": "backend.errors.settings.userNotFound"}
            )
        end_user_sessions(db, user_id)
        db.commit()

        logger.info("User password reset", user_id=user_id, reset_by=reset_by)

        return {"success": True, "message": "backend.success.settings.passwordReset"}
    except HTTPException:
        raise  # Re-raise HTTP exceptions to preserve status codes
    except Exception as e:
        logger.error("Failed to reset user password", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedResetPassword",
                "params": {"error": str(e)},
            },
        )


@router.post("/change-password")
@ends_read_on_return
def change_password(
    request: Request,
    password_data: PasswordChange,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change current user's password; the user's other login sessions end."""
    try:
        # Verify current password
        checked_hash = current_user.password_hash
        if not verify_password(password_data.current_password, checked_hash):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
            )

        # Update password, unless it was changed since the check, and clear
        # the must_change_password flag with it
        if not update_user_password(
            db,
            current_user.id,
            checked_hash,
            get_password_hash(password_data.new_password),
            keep_session_id=current_session_id(request),
            must_change_password=False,
            updated_at=datetime.utcnow(),
        ):
            raise HTTPException(
                status_code=400,
                detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
            )

        logger.info("Password changed", username=current_user.username)

        return {"success": True, "message": "backend.success.settings.passwordChanged"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to change password", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedChangePassword",
                "params": {"error": str(e)},
            },
        )


@router.get("/profile")
def get_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get current user's profile"""
    settings = db.query(SystemSettings).first()
    deployment_type = settings.deployment_type if settings else "individual"
    enterprise_name = settings.enterprise_name if settings else None

    return {
        "success": True,
        "profile": {
            "id": current_user.id,
            "username": current_user.username,
            "full_name": current_user.full_name,
            "email": current_user.email,
            "is_active": current_user.is_active,
            "is_admin": current_user.is_admin,
            "role": current_user.role,
            "must_change_password": current_user.must_change_password,
            "created_at": serialize_datetime(current_user.created_at),
            "last_login": serialize_datetime(current_user.last_login),
            "deployment_type": deployment_type,
            "enterprise_name": enterprise_name,
        },
    }


@router.put("/profile")
async def update_profile(
    profile_data: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update current user's profile"""
    try:
        # Update user fields
        if profile_data.username is not None:
            # Check if username already exists
            existing_user = (
                db.query(User)
                .filter(
                    User.username == profile_data.username, User.id != current_user.id
                )
                .first()
            )
            if existing_user:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.usernameAlreadyExists"},
                )
            current_user.username = profile_data.username

        if profile_data.full_name is not None:
            current_user.full_name = profile_data.full_name.strip() or None

        if profile_data.email is not None:
            # Check if email already exists
            existing_email = (
                db.query(User)
                .filter(User.email == profile_data.email, User.id != current_user.id)
                .first()
            )
            if existing_email:
                raise HTTPException(
                    status_code=400,
                    detail={"key": "backend.errors.settings.emailAlreadyExists"},
                )
            current_user.email = profile_data.email

        current_user.updated_at = datetime.utcnow()
        db.commit()

        logger.info("Profile updated", username=current_user.username)

        return {"success": True, "message": "backend.success.settings.profileUpdated"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update profile", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedUpdateProfile",
                "params": {"error": str(e)},
            },
        )


@router.get("/preferences")
def get_preferences(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Get current user's preferences"""
    return {
        "success": True,
        "preferences": {
            "analytics_enabled": current_user.analytics_enabled
            if hasattr(current_user, "analytics_enabled")
            else True,
            "analytics_consent_given": current_user.analytics_consent_given
            if hasattr(current_user, "analytics_consent_given")
            else False,
            **analytics_keys(db, current_user.id),
        },
    }


@router.put("/preferences")
def update_preferences(
    preferences: UserPreferencesUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update current user's preferences"""
    try:
        if preferences.only_if_unanswered:
            db.refresh(current_user, with_for_update=True)
            # Analytics already off is a no, whether or not an answer was recorded.
            if (
                current_user.analytics_consent_given
                or current_user.analytics_enabled is False
            ):
                return {
                    "success": True,
                    "message": "backend.success.settings.preferencesUpdated",
                }
        if preferences.analytics_enabled is not None:
            current_user.analytics_enabled = preferences.analytics_enabled
        if preferences.analytics_consent_given is not None:
            current_user.analytics_consent_given = preferences.analytics_consent_given

        current_user.updated_at = datetime.utcnow()
        db.commit()
        if preferences.analytics_enabled is not None:
            analytics_sender.invalidate_consent_cache()

        logger.info(
            "User preferences updated",
            username=current_user.username,
            analytics_enabled=preferences.analytics_enabled,
            analytics_consent_given=preferences.analytics_consent_given,
        )

        return {
            "success": True,
            "message": "backend.success.settings.preferencesUpdated",
        }
    except Exception as e:
        logger.error("Failed to update preferences", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedUpdatePreferences",
                "params": {"error": str(e)},
            },
        )


@router.post("/system/cleanup")
async def cleanup_system(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Run system cleanup (admin only)"""
    try:
        # Get system settings
        settings = db.query(SystemSettings).first()
        if not settings:
            # Create default settings if they don't exist
            settings = SystemSettings(
                backup_timeout=3600,
                max_concurrent_backups=1,
                log_retention_days=30,
                email_notifications=False,
                webhook_url="",
                auto_cleanup=True,
                cleanup_retention_days=90,
            )
            db.add(settings)
            db.commit()
            db.refresh(settings)

        # Apply the DB retention windows now (log content after
        # log_retention_days, finished job rows after cleanup_retention_days —
        # the same pass the daily scheduler runs).

        from app.services.job_history_retention import run_retention_once

        # Runs on its own session created inside the worker thread — SQLite
        # connections are thread-affine, so the request session must not cross.
        cleanup_results = await asyncio.to_thread(run_retention_once)

        # SQLite only frees pages internally on DELETE; VACUUM rewrites the
        # file so it actually shrinks. Deliberately manual-only (this endpoint,
        # not the scheduler): it rewrites the whole database and blocks other
        # writers while it runs. Postgres handles this via autovacuum.
        from app.database.database import engine

        # Release this request session's read transaction first: VACUUM runs
        # on its own connection and needs exclusive access - an open snapshot
        # here would make it wait on us.
        db.commit()

        if engine.dialect.name == "sqlite":

            def _vacuum():
                with engine.connect().execution_options(
                    isolation_level="AUTOCOMMIT"
                ) as conn:
                    conn.exec_driver_sql("VACUUM")

            await asyncio.to_thread(_vacuum)
            cleanup_results["vacuumed"] = True

        logger.info(
            "System cleanup completed",
            user=current_user.username,
            results=cleanup_results,
        )

        return {
            "success": True,
            "message": "backend.success.settings.systemCleanupCompleted",
            "results": cleanup_results,
        }
    except Exception as e:
        error_msg = str(e) if str(e) else "Unknown error occurred"
        logger.error("Failed to run system cleanup", error=error_msg)
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedRunSystemCleanup",
                "params": {"error": error_msg},
            },
        )


@router.get("/system/logs/storage")
async def get_log_storage_stats(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    Get detailed log storage statistics.

    Returns comprehensive information about log files including:
    - Total size and file count
    - Breakdown by job type
    - Oldest and newest log dates
    - Usage percentage against configured limit
    """
    try:
        from app.services.log_manager import log_manager

        # Get system settings for limit
        settings = db.query(SystemSettings).first()
        if not settings:
            settings = SystemSettings()
            db.add(settings)
            db.commit()

        # Calculate log storage: a stat of every log file, off the event loop
        log_storage = await _off_loop(log_manager.calculate_log_storage)

        # Calculate usage percentage
        usage_percent = 0
        if settings.log_max_total_size_mb and settings.log_max_total_size_mb > 0:
            usage_percent = min(
                100,
                int(
                    (log_storage["total_size_mb"] / settings.log_max_total_size_mb)
                    * 100
                ),
            )

        return {
            "success": True,
            "storage": {
                "total_size_bytes": log_storage["total_size_bytes"],
                "total_size_mb": log_storage["total_size_mb"],
                "file_count": log_storage["file_count"],
                "oldest_log_date": serialize_datetime(log_storage["oldest_log_date"]),
                "newest_log_date": serialize_datetime(log_storage["newest_log_date"]),
                "files_by_type": log_storage["files_by_type"],
                "usage_percent": usage_percent,
                "limit_mb": settings.log_max_total_size_mb,
                "retention_days": settings.log_retention_days,
            },
        }
    except Exception as e:
        logger.error("Failed to get log storage stats", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedGetLogStorageStats",
                "params": {"error": str(e)},
            },
        )


@router.post("/system/logs/cleanup")
async def manual_log_cleanup(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    Manually trigger log cleanup based on current settings.

    This endpoint:
    - Requires admin access
    - Reads log_retention_days and log_max_total_size_mb from settings
    - Protects logs for running jobs
    - Performs age-based cleanup first, then size-based cleanup
    - Returns detailed cleanup statistics
    """
    try:
        from app.services.log_manager import log_manager

        # Get system settings
        settings = db.query(SystemSettings).first()
        if not settings:
            settings = SystemSettings()
            db.add(settings)
            db.commit()

        max_age_days = settings.log_retention_days or 30
        max_total_size_mb = settings.log_max_total_size_mb or 500

        logger.info(
            "Manual log cleanup triggered",
            user=current_user.username,
            max_age_days=max_age_days,
            max_total_size_mb=max_total_size_mb,
        )

        # Off the event loop: the pass stats and deletes every log file past
        # the limits, which stalled every other request while it ran. One
        # pass at a time; a second request waits for the first.
        async with _log_cleanup_lock:
            result = await _off_loop(
                _cleanup_logs_off_request,
                db.get_bind(),
                max_age_days,
                max_total_size_mb,
            )

        # Get updated storage stats (a stat of every log file, off the loop)
        log_storage = await _off_loop(log_manager.calculate_log_storage)

        logger.info(
            "Manual log cleanup completed",
            user=current_user.username,
            deleted_count=result["total_deleted_count"],
            size_freed_mb=result["total_deleted_size_mb"],
        )

        if result["total_deleted_count"] > 0:
            message = {
                "key": "backend.success.settings.logCleanupCompleted",
                "params": {
                    "count": result["total_deleted_count"],
                    "sizeMb": result["total_deleted_size_mb"],
                },
            }
        else:
            message = {
                "key": "backend.success.settings.logCleanupNoop",
                "params": {
                    "retentionDays": max_age_days,
                    "sizeLimitMb": max_total_size_mb,
                },
            }

        return {
            "success": result["success"],
            "message": message,
            "cleanup_results": {
                "age_cleanup": {
                    "deleted_count": result["age_cleanup"]["deleted_count"],
                    "deleted_size_mb": result["age_cleanup"]["deleted_size_mb"],
                    "skipped_count": result["age_cleanup"]["skipped_count"],
                },
                "size_cleanup": {
                    "deleted_count": result["size_cleanup"]["deleted_count"],
                    "deleted_size_mb": result["size_cleanup"]["deleted_size_mb"],
                    "skipped_count": result["size_cleanup"]["skipped_count"],
                    "final_size_mb": result["size_cleanup"]["final_size_mb"],
                },
                "total_deleted_count": result["total_deleted_count"],
                "total_deleted_size_mb": result["total_deleted_size_mb"],
                "errors": result["total_errors"],
            },
            "current_storage": {
                "total_size_mb": log_storage["total_size_mb"],
                "file_count": log_storage["file_count"],
            },
        }
    except Exception as e:
        logger.error(
            "Failed to run manual log cleanup", user=current_user.username, error=str(e)
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedRunLogCleanup",
                "params": {"error": str(e)},
            },
        )


# ============================================================================
# Cache Management Endpoints
# ============================================================================


@router.get("/cache/stats")
async def get_cache_stats(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    Get cache statistics and configuration.

    Returns:
    - Backend type (redis/in-memory)
    - Cache statistics (hits, misses, hit rate, size, entry count)
    - Current settings (TTL, max size)
    - Availability status

    Admin only (see ENDPOINT_POLICIES): redis_url can carry a password.
    """
    try:
        # Get cache stats from service
        stats = await archive_cache.get_stats()

        # Get database settings
        settings = db.query(SystemSettings).first()
        if not settings:
            settings = SystemSettings()
            db.add(settings)
            db.commit()

        # Combine with database settings
        stats["cache_ttl_minutes"] = settings.cache_ttl_minutes
        stats["cache_max_size_mb"] = settings.cache_max_size_mb
        stats["redis_url"] = settings.redis_url
        stats["browse_max_items"] = settings.browse_max_items
        stats["browse_max_memory_mb"] = settings.browse_max_memory_mb

        return stats

    except Exception as e:
        logger.error("Failed to get cache stats", error=str(e))
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedGetCacheStats",
                "params": {"error": str(e)},
            },
        )


@router.post("/cache/clear")
async def clear_cache(
    repository_id: Optional[int] = Query(
        None, description="Repository ID to clear cache for (or None for all)"
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Clear archive cache.

    - If repository_id provided: Clear cache for that repository only
    - If repository_id is None: Clear all cache entries

    Requires admin access.

    Returns:
    - Number of cache entries cleared
    """
    try:
        if repository_id is not None:
            # Validate repository exists
            repository = (
                db.query(Repository).filter(Repository.id == repository_id).first()
            )
            if not repository:
                raise HTTPException(
                    status_code=404,
                    detail={"key": "backend.errors.repo.repositoryNotFound"},
                )

            # Clear cache for specific repository
            cleared_count = await archive_cache.clear_repository(repository_id)
            logger.info(
                "Cache cleared for repository",
                user=current_user.username,
                repository_id=repository_id,
                cleared_count=cleared_count,
            )

            return {
                "cleared_count": cleared_count,
                "repository_id": repository_id,
                "message": "backend.success.settings.cacheCleared",
            }
        else:
            # Clear all cache
            cleared_count = await archive_cache.clear_all()
            logger.info(
                "Cache cleared (all repositories)",
                user=current_user.username,
                cleared_count=cleared_count,
            )

            return {
                "cleared_count": cleared_count,
                "repository_id": None,
                "message": "backend.success.settings.allCacheCleared",
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to clear cache",
            user=current_user.username,
            repository_id=repository_id,
            error=str(e),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedClearCache",
                "params": {"error": str(e)},
            },
        )


class CacheSettingsUpdate(BaseModel):
    cache_ttl_minutes: Optional[int] = Field(None, ge=1, le=10080)
    cache_max_size_mb: Optional[int] = Field(None, ge=100, le=10240)
    redis_url: Optional[str] = None
    browse_max_items: Optional[int] = Field(None, ge=100_000, le=50_000_000)
    browse_max_memory_mb: Optional[int] = Field(None, ge=100, le=16384)


@router.put("/cache/settings")
async def update_cache_settings(
    body: Optional[CacheSettingsUpdate] = None,
    # Query parameters are kept for older clients. redis_url can carry a
    # password, so new clients send everything in the JSON body instead.
    cache_ttl_minutes: Optional[int] = Query(
        None, ge=1, le=10080, description="Cache TTL in minutes (1-10080)"
    ),
    cache_max_size_mb: Optional[int] = Query(
        None, ge=100, le=10240, description="Max cache size in MB (100-10240)"
    ),
    redis_url: Optional[str] = Query(
        None,
        deprecated=True,
        description="Deprecated: send redis_url in the JSON body, the URL may carry a password",
    ),
    browse_max_items: Optional[int] = Query(
        None,
        ge=100_000,
        le=50_000_000,
        description="Max items to load when browsing archives (100k-50M)",
    ),
    browse_max_memory_mb: Optional[int] = Query(
        None,
        ge=100,
        le=16384,
        description="Max memory for archive browsing in MB (100MB-16GB)",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Update cache settings.

    Settings are read from the JSON body; query parameters are a deprecated
    fallback. A value in the body wins over the same query parameter.

    Parameters:
    - cache_ttl_minutes: Cache time-to-live in minutes (1 minute to 7 days)
    - cache_max_size_mb: Maximum cache size in megabytes (100MB to 10GB)
    - redis_url: External Redis URL (optional). Use empty string to clear and use local Redis.
    - browse_max_items: Maximum number of files to load when browsing archives (100k to 50M)
    - browse_max_memory_mb: Maximum memory allowed for archive browsing (100MB to 16GB)

    Note: TTL changes only affect new cache entries. Existing entries keep their original TTL.
    Note: Browse limits prevent OOM when viewing archives with millions of files.

    Requires admin access.

    Returns:
    - Updated settings
    - Redis connection result if redis_url was changed
    """
    if body is not None:
        cache_ttl_minutes = body.cache_ttl_minutes or cache_ttl_minutes
        cache_max_size_mb = body.cache_max_size_mb or cache_max_size_mb
        if body.redis_url is not None:
            redis_url = body.redis_url
        browse_max_items = body.browse_max_items or browse_max_items
        browse_max_memory_mb = body.browse_max_memory_mb or browse_max_memory_mb

    if (
        cache_ttl_minutes is None
        and cache_max_size_mb is None
        and redis_url is None
        and browse_max_items is None
        and browse_max_memory_mb is None
    ):
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.settings.atLeastOneSettingRequired"},
        )

    try:
        # Get or create system settings
        settings = db.query(SystemSettings).first()
        if not settings:
            settings = SystemSettings()
            db.add(settings)

        # Track changes for logging
        changes = {}
        reconfigure_result = None

        # Update Redis URL if provided
        if redis_url is not None:
            old_url = settings.redis_url
            settings.redis_url = redis_url if redis_url.strip() else None
            if old_url != settings.redis_url:
                changes["redis_url"] = {"old": old_url, "new": settings.redis_url}

            # Reconfigure cache service with new Redis URL
            try:
                reconfigure_result = archive_cache.reconfigure(
                    redis_url=settings.redis_url,
                    cache_max_size_mb=cache_max_size_mb or settings.cache_max_size_mb,
                )

                if not reconfigure_result["success"]:
                    logger.warning(
                        "Redis reconfiguration failed, using fallback",
                        redis_url=settings.redis_url,
                        backend=reconfigure_result["backend"],
                    )
            except Exception as reconfig_error:
                logger.error(
                    "Failed to reconfigure cache service",
                    redis_url=settings.redis_url,
                    error=str(reconfig_error),
                )
                raise HTTPException(
                    status_code=500,
                    detail={
                        "key": "backend.errors.settings.failedConnectRedis",
                        "params": {"error": str(reconfig_error)},
                    },
                )

        # Update TTL
        if cache_ttl_minutes is not None:
            old_ttl = settings.cache_ttl_minutes
            settings.cache_ttl_minutes = cache_ttl_minutes
            changes["cache_ttl_minutes"] = {"old": old_ttl, "new": cache_ttl_minutes}

            # Update config for new cache entries
            app_settings.cache_ttl_seconds = cache_ttl_minutes * 60

        # Update max size
        if cache_max_size_mb is not None:
            old_size = settings.cache_max_size_mb
            settings.cache_max_size_mb = cache_max_size_mb
            changes["cache_max_size_mb"] = {"old": old_size, "new": cache_max_size_mb}

            # Update config for cache service
            app_settings.cache_max_size_mb = cache_max_size_mb

            # If we didn't already reconfigure for redis_url, reconfigure for size
            if redis_url is None and reconfigure_result is None:
                try:
                    reconfigure_result = archive_cache.reconfigure(
                        cache_max_size_mb=cache_max_size_mb
                    )
                except Exception as reconfig_error:
                    logger.warning(
                        "Failed to reconfigure cache size", error=str(reconfig_error)
                    )

        # Update browse limits
        if browse_max_items is not None:
            old_items = settings.browse_max_items
            settings.browse_max_items = browse_max_items
            changes["browse_max_items"] = {"old": old_items, "new": browse_max_items}

        if browse_max_memory_mb is not None:
            old_memory = settings.browse_max_memory_mb
            settings.browse_max_memory_mb = browse_max_memory_mb
            changes["browse_max_memory_mb"] = {
                "old": old_memory,
                "new": browse_max_memory_mb,
            }

        db.commit()

        logger.info(
            "Cache settings updated", user=current_user.username, changes=changes
        )

        response = {
            "cache_ttl_minutes": settings.cache_ttl_minutes,
            "cache_max_size_mb": settings.cache_max_size_mb,
            "redis_url": settings.redis_url,
            "browse_max_items": settings.browse_max_items,
            "browse_max_memory_mb": settings.browse_max_memory_mb,
            "message": "backend.success.settings.cacheSettingsUpdated",
        }

        # Add reconfiguration result if available
        if reconfigure_result:
            response["backend"] = reconfigure_result["backend"]
            response["connection_info"] = reconfigure_result.get("connection_info")

        return response

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(
            "Failed to update cache settings", user=current_user.username, error=str(e)
        )
        raise HTTPException(
            status_code=500,
            detail={
                "key": "backend.errors.settings.failedUpdateCacheSettings",
                "params": {"error": str(e)},
            },
        )
