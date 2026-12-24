from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import structlog
from croniter import croniter
from sqlalchemy.orm import Session

from app.database.database import run_transaction_off_loop
from app.database.models import Operation, Repository, SystemSettings
from app.services.job_admission import lock_settings_row
from app.services.operations.backup_facade import backup_jobs_started_since
from app.services.job_history_retention import DEFAULT_CLEANUP_RETENTION_DAYS
from app.services.operations.vocab import SUCCESS_STATUSES
from app.services.notification_service import NotificationService, _sanitize_ssh_url
from app.utils.datetime_utils import serialize_datetime
from app.utils.schedule_time import (
    DEFAULT_SCHEDULE_TIMEZONE,
    get_container_timezone,
    normalize_schedule_timezone,
)


logger = structlog.get_logger()

DEFAULT_STALE_AFTER_DAYS = 3
DEFAULT_MONITORING_INTERVAL_HOURS = 24
DEFAULT_ALERT_COOLDOWN_HOURS = 24
DEFAULT_REPORT_FREQUENCY = "weekly"
DEFAULT_REPORT_HOUR_UTC = 8
DEFAULT_REPORT_WEEKDAY = 0
DEFAULT_REPORT_MONTHDAY = 1
DEFAULT_REPORT_CRON_EXPRESSION = "0 8 * * 1"
REPORT_FREQUENCIES = {"daily", "weekly", "monthly"}
REPORT_LIST_LIMIT = 10
RESTORE_CHECK_VERDICTS = SUCCESS_STATUSES | {"failed"}


def restore_check_ran_on(
    execution_mode: Optional[str], params: Optional[dict]
) -> tuple[str, Optional[str]]:
    """Where a restore check ran (spec 2026-12-15 phase 5): `host`, `agent`
    or `unknown`, and the agent's name as it was then. Rows copied from the
    legacy job tables say `server` whatever ran them, so they read unknown."""
    params = params or {}
    if not execution_mode or params.get("legacy_id") is not None:
        return "unknown", None
    if execution_mode == "agent":
        return "agent", params.get("agent_name")
    return "host", None


@dataclass(frozen=True)
class StaleRepository:
    id: int
    name: str
    path: str
    mode: str
    last_backup: Optional[datetime]
    days_since_backup: Optional[int]
    archive_count: int
    reason: str


@dataclass(frozen=True)
class BackupReport:
    title: str
    body: str
    repository_count: int
    stale_count: int
    recent_backup_count: int


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _to_utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _normalize_now(now: Optional[datetime]) -> datetime:
    if now is None:
        return _utc_now_naive()
    return _to_utc_naive(now)


def _get_or_create_settings(db: Session) -> SystemSettings:
    settings = db.query(SystemSettings).first()
    if settings:
        return settings

    settings = SystemSettings()
    db.add(settings)
    db.flush()
    return settings


def find_stale_repositories(
    db: Session,
    now: datetime,
    *,
    stale_after_days: int,
    include_observe_repos: bool,
) -> list[StaleRepository]:
    """Return repositories with no known backup newer than the configured age."""
    now_naive = _normalize_now(now)
    stale: list[StaleRepository] = []

    repositories = db.query(Repository).order_by(Repository.id.asc()).all()
    for repo in repositories:
        mode = repo.mode or "full"
        if mode == "observe" and not include_observe_repos:
            continue

        if repo.last_backup is None:
            stale.append(
                StaleRepository(
                    id=repo.id,
                    name=repo.name,
                    path=repo.path,
                    mode=mode,
                    last_backup=None,
                    days_since_backup=None,
                    archive_count=repo.archive_count or 0,
                    reason="never_backed_up",
                )
            )
            continue

        last_backup = _to_utc_naive(repo.last_backup)
        days_since_backup = (now_naive - last_backup).days
        if days_since_backup >= stale_after_days:
            stale.append(
                StaleRepository(
                    id=repo.id,
                    name=repo.name,
                    path=repo.path,
                    mode=mode,
                    last_backup=last_backup,
                    days_since_backup=days_since_backup,
                    archive_count=repo.archive_count or 0,
                    reason="stale",
                )
            )

    return stale


def is_monitoring_due(
    settings: SystemSettings, now: datetime, *, force: bool = False
) -> bool:
    if force:
        return True
    if not settings.backup_monitoring_enabled:
        return False

    interval_hours = (
        settings.backup_monitoring_interval_hours or DEFAULT_MONITORING_INTERVAL_HOURS
    )
    last_checked = settings.backup_monitoring_last_checked_at
    if last_checked is None:
        return True

    return _normalize_now(now) - _to_utc_naive(last_checked) >= timedelta(
        hours=interval_hours
    )


def _alert_cooldown_elapsed(settings: SystemSettings, now: datetime) -> bool:
    cooldown_hours = (
        settings.backup_monitoring_alert_cooldown_hours
        if settings.backup_monitoring_alert_cooldown_hours is not None
        else DEFAULT_ALERT_COOLDOWN_HOURS
    )
    if cooldown_hours <= 0:
        return True
    last_alert = settings.backup_monitoring_last_alert_sent_at
    if last_alert is None:
        return True

    return _normalize_now(now) - _to_utc_naive(last_alert) >= timedelta(
        hours=cooldown_hours
    )


# The database work of the monitoring and the report runs in threads
# (`run_transaction_off_loop`), each step ending its transaction: the alert or
# the report is sent in between, and no lock or connection is held while it
# is. The monitoring's check is recorded before its alert is sent (the
# alert's preparation committed it there before), and so is a due report's
# window; the alert, and a report sent by hand, after they were sent.


def _monitoring_check(
    db: Session, now: datetime, force: bool, claimed: list
) -> Optional[tuple[list[StaleRepository], int, bool]]:
    """The stale repositories, the age they are stale after, and whether an
    alert is due; None when the monitoring is not due. The check is recorded
    here, under the settings row's lock and before any alert is sent: a
    second scheduler (a process being replaced runs one until it is
    stopped) then finds it not due, and sends no second alert."""
    settings = _get_or_create_settings(db)
    if not is_monitoring_due(settings, now, force=force):
        return None  # without the lock: on SQLite it is the write lock
    lock_settings_row(db, settings)
    if not is_monitoring_due(settings, now, force=force):
        return None
    stale_after_days = (
        settings.backup_monitoring_stale_after_days or DEFAULT_STALE_AFTER_DAYS
    )
    stale_repositories = find_stale_repositories(
        db,
        now,
        stale_after_days=stale_after_days,
        include_observe_repos=settings.backup_monitoring_include_observe_repos,
    )
    alert_due = bool(stale_repositories) and _alert_cooldown_elapsed(settings, now)
    checked_before = settings.backup_monitoring_last_checked_at
    settings.backup_monitoring_last_checked_at = now
    db.commit()
    # handed out at once: a caller cancelled while this thread finishes
    # still learns that the check was recorded
    claimed.append((checked_before, alert_due))
    return stale_repositories, stale_after_days, alert_due


def _reopen_monitoring_check(
    db: Session, now: datetime, checked_before: Optional[datetime]
) -> None:
    """The alert could not be prepared: the check counts as not made, and
    the next pass tries again (as when the check was recorded with the
    alert). Unless a later check has been recorded meanwhile. The failed
    preparation may have left its transaction aborted (PostgreSQL refuses
    every statement in it): it is rolled back first."""
    db.rollback()
    settings = db.query(SystemSettings).first()
    if settings is None:
        return
    lock_settings_row(db, settings)
    if settings.backup_monitoring_last_checked_at == now:
        settings.backup_monitoring_last_checked_at = checked_before
        db.commit()


def _record_alert_sent(db: Session, now: datetime) -> None:
    settings = _get_or_create_settings(db)
    settings.backup_monitoring_last_alert_sent_at = now
    db.commit()


async def run_backup_monitoring(
    db: Session, now: Optional[datetime] = None, *, force: bool = False
) -> dict:
    now_naive = _normalize_now(now)
    claimed: list = []
    alert_sent = False
    try:
        checked = await run_transaction_off_loop(
            db, _monitoring_check, db, now_naive, force, claimed
        )
        if checked is None:
            return {"skipped": True, "reason": "not_due", "stale_count": 0}
        stale_repositories, stale_after_days, alert_due = checked
        if alert_due:
            await NotificationService.send_stale_backup_alert(
                db, stale_repositories, stale_after_days
            )
            alert_sent = True
            await run_transaction_off_loop(db, _record_alert_sent, db, now_naive)
    except BaseException:
        # The check is recorded, its alert was due and is not sent: the
        # preparation failed, or the scheduler was stopped meanwhile. The
        # check counts as not made, and the next pass tries again.
        if claimed and claimed[0][1] and not alert_sent:
            try:
                await run_transaction_off_loop(
                    db, _reopen_monitoring_check, db, now_naive, claimed[0][0]
                )
            except Exception as reopen_error:
                logger.warning(
                    "Failed to reopen the backup monitoring check",
                    error=str(reopen_error),
                )
        raise
    return {
        "skipped": False,
        "stale_count": len(stale_repositories),
        "alert_sent": alert_sent,
        "checked_at": serialize_datetime(now_naive),
        "repositories": [
            {
                "id": repo.id,
                "name": repo.name,
                "path": repo.path,
                "mode": repo.mode,
                "last_backup": serialize_datetime(repo.last_backup),
                "days_since_backup": repo.days_since_backup,
                "reason": repo.reason,
            }
            for repo in stale_repositories
        ],
    }


def _legacy_report_cron_expression(settings: SystemSettings) -> str:
    hour = settings.backup_reports_hour_utc
    if hour is None:
        hour = DEFAULT_REPORT_HOUR_UTC

    frequency = settings.backup_reports_frequency or DEFAULT_REPORT_FREQUENCY
    if frequency == "daily":
        return f"0 {hour} * * *"

    if frequency == "monthly":
        monthday = (
            settings.backup_reports_monthday
            if settings.backup_reports_monthday is not None
            else DEFAULT_REPORT_MONTHDAY
        )
        return f"0 {hour} {monthday} * *"

    weekday = (
        settings.backup_reports_weekday
        if settings.backup_reports_weekday is not None
        else DEFAULT_REPORT_WEEKDAY
    )
    cron_weekday = (weekday + 1) % 7
    return f"0 {hour} * * {cron_weekday}"


def _report_cron_expression(settings: SystemSettings) -> str:
    return (
        getattr(settings, "backup_reports_cron_expression", None)
        or _legacy_report_cron_expression(settings)
        or DEFAULT_REPORT_CRON_EXPRESSION
    )


def _report_timezone(settings: SystemSettings) -> str:
    return normalize_schedule_timezone(
        getattr(settings, "backup_reports_timezone", None)
        or get_container_timezone(DEFAULT_SCHEDULE_TIMEZONE)
    )


def _report_window_start(settings: SystemSettings, now: datetime) -> Optional[datetime]:
    try:
        schedule_timezone = _report_timezone(settings)
        schedule_tz = ZoneInfo(schedule_timezone)
        now_local = _to_utc_aware(now).astimezone(schedule_tz)
        cron = croniter(
            _report_cron_expression(settings), now_local + timedelta(seconds=1)
        )
        window_start = cron.get_prev(datetime)
        if window_start.tzinfo is None:
            window_start = window_start.replace(tzinfo=schedule_tz)
        return _to_utc_naive(window_start)
    except Exception:
        return None


def _report_activity_period_start(settings: SystemSettings, now: datetime) -> datetime:
    now_naive = _normalize_now(now)
    frequency = settings.backup_reports_frequency or DEFAULT_REPORT_FREQUENCY

    if frequency == "daily":
        return now_naive - timedelta(days=1)

    if frequency == "monthly":
        year = now_naive.year
        month = now_naive.month - 1
        if month == 0:
            year -= 1
            month = 12
        day = min(now_naive.day, calendar.monthrange(year, month)[1])
        return now_naive.replace(year=year, month=month, day=day)

    return now_naive - timedelta(days=7)


def is_report_due(
    settings: SystemSettings, now: datetime, *, force: bool = False
) -> bool:
    if force:
        return True
    if not settings.backup_reports_enabled:
        return False
    if (settings.backup_reports_frequency or DEFAULT_REPORT_FREQUENCY) not in (
        REPORT_FREQUENCIES
    ):
        return False

    window_start = _report_window_start(settings, now)
    if window_start is None:
        return False

    last_sent = settings.backup_reports_last_sent_at
    if last_sent is None:
        return True
    return _to_utc_naive(last_sent) < window_start


def build_backup_report(
    db: Session,
    settings: SystemSettings,
    now: Optional[datetime] = None,
    *,
    repository_ids: Optional[set] = None,
) -> BackupReport:
    """The report for every repository, or only for ``repository_ids``
    (a personal service's own report)."""
    now_naive = _normalize_now(now)
    query = db.query(Repository)
    if repository_ids is not None:
        query = query.filter(Repository.id.in_(repository_ids))
    repositories = query.order_by(Repository.name.asc()).all()
    stale_repositories = [
        repo
        for repo in find_stale_repositories(
            db,
            now_naive,
            stale_after_days=settings.backup_monitoring_stale_after_days
            or DEFAULT_STALE_AFTER_DAYS,
            include_observe_repos=settings.backup_monitoring_include_observe_repos,
        )
        if repository_ids is None or repo.id in repository_ids
    ]
    period_start = _report_activity_period_start(settings, now_naive)
    recent_jobs = backup_jobs_started_since(
        db, period_start, until=now_naive, limit=10, repository_ids=repository_ids
    )

    lines = [f"Backup report generated {serialize_datetime(now_naive)}", ""]
    if settings.backup_reports_include_summary:
        total_archives = sum(repo.archive_count or 0 for repo in repositories)
        lines.extend(
            [
                "Summary",
                f"- Repositories: {len(repositories)}",
                f"- Total archives: {total_archives}",
                f"- Stale repositories: {len(stale_repositories)}",
                "",
            ]
        )

    if settings.backup_reports_include_stale_repositories:
        lines.append("Stale repositories")
        if stale_repositories:
            for repo in stale_repositories:
                freshness = (
                    "never backed up"
                    if repo.reason == "never_backed_up"
                    else f"{repo.days_since_backup} day(s) old"
                )
                lines.append(f"- {repo.name}: {freshness}")
        else:
            lines.append("- None")
        lines.append("")

    if settings.backup_reports_include_recent_activity:
        lines.append("Recent backup activity")
        lines.append(
            "Activity window: "
            f"{serialize_datetime(period_start)} to {serialize_datetime(now_naive)}"
        )
        if recent_jobs:
            names = {repo.id: repo.name for repo in repositories}
            for job in recent_jobs:
                started_at = serialize_datetime(job.started_at)
                label = _sanitize_ssh_url(str(job.repository))
                # Without the user part, two addresses can read the same
                if job.repository_id in names:
                    label = f"{names[job.repository_id]} ({label})"
                lines.append(f"- {label}: {job.status} at {started_at}")
        else:
            lines.append("- No backup jobs started in this activity window")
        lines.append("")

    if settings.backup_reports_include_restore_checks:
        lines.extend(
            _restore_check_lines(
                db, settings, repositories, period_start, now_naive, repository_ids
            )
        )

    return BackupReport(
        title="Borg UI backup report",
        body="\n".join(lines).strip(),
        repository_count=len(repositories),
        stale_count=len(stale_repositories),
        recent_backup_count=len(recent_jobs),
    )


def _capped(label: str, items: list[str]) -> list[str]:
    if not items:
        return []
    shown = items[:REPORT_LIST_LIMIT]
    lines = [f"- {label}: {item}" for item in shown]
    if len(items) > len(shown):
        lines.append(f"- and {len(items) - len(shown)} more")
    return lines


def _restore_check_lines(
    db: Session,
    settings: SystemSettings,
    repositories: list,
    period_start: datetime,
    now: datetime,
    repository_ids: Optional[set] = None,
) -> list[str]:
    """Restore-check verdicts in the activity window, and the repositories
    never verified. Cancelled and skipped runs are not verdicts. "Never
    verified" reads `last_restore_check`, set only by a passing check and
    kept when job-history retention prunes the operations: a repository
    whose checks only ever failed is not verified either."""
    verdicts = (
        db.query(
            Operation.status,
            Operation.completed_at,
            Operation.execution_mode,
            Operation.params,
            Repository.name,
        )
        .join(Repository, Operation.repository_id == Repository.id)
        .filter(
            Operation.kind == "restore_check",
            Operation.status.in_(RESTORE_CHECK_VERDICTS),
            Operation.completed_at >= period_start,
            Operation.completed_at <= now,
        )
        .order_by(Operation.completed_at.desc())
    )
    if repository_ids is not None:
        verdicts = verdicts.filter(Operation.repository_id.in_(repository_ids))
    verdicts = verdicts.all()
    failed = [v for v in verdicts if v.status == "failed"]
    never_verified = [
        repo.name for repo in repositories if repo.last_restore_check is None
    ]
    # Job-history retention deletes operations by age: a window longer than
    # it would silently miss the checks already pruned.
    retention_days = settings.cleanup_retention_days or DEFAULT_CLEANUP_RETENTION_DAYS
    retention_note = (
        [
            f"- Note: job history is kept {retention_days} day(s), shorter than "
            "this window; older checks are not counted"
        ]
        # plain numbers: a timedelta of a huge day count overflows
        if (now - period_start).total_seconds() > retention_days * 86400
        else []
    )
    places = [restore_check_ran_on(v.execution_mode, v.params) for v in verdicts]
    ran_on_counts = [
        f"{label} {count}"
        for word, label in (
            ("host", "Borg UI host"),
            ("agent", "agent"),
            ("unknown", "not recorded"),
        )
        if (count := sum(1 for place, _ in places if place == word))
    ]

    def where(place: str, agent: Optional[str]) -> str:
        if place == "host":
            return " on the Borg UI host"
        if place == "agent":
            return f" on agent {agent}" if agent else " on an agent"
        return ""

    return [
        "Restore checks",
        f"Window: {serialize_datetime(period_start)} to {serialize_datetime(now)}",
        *retention_note,
        f"- Passed: {len(verdicts) - len(failed)}, failed: {len(failed)}, "
        f"never verified: {len(never_verified)} repositories",
        *([f"- Ran on: {', '.join(ran_on_counts)}"] if ran_on_counts else []),
        *_capped(
            "Failed",
            [
                f"{v.name} at {serialize_datetime(v.completed_at)}{where(*place)}"
                for v, place in zip(verdicts, places)
                if v.status == "failed"
            ],
        ),
        *_capped("Never verified", never_verified),
        "",
    ]


def _report_to_send(
    db: Session, now: datetime, force: bool, claimed: list
) -> Optional[BackupReport]:
    """The report to send, or None when it is not due. A due report's window
    is recorded here, under the settings row's lock and before the report is
    sent: a second scheduler (a process being replaced runs one until it is
    stopped) then finds it not due, and sends no second report. A report
    sent by hand (`force`) is recorded after it was sent.

    The record is the time of the pass, or the window's start where that is
    later: a pass within the second before a tick finds the window that
    starts at the tick due, and a record before that start would leave the
    window due for the pass after the tick."""
    settings = _get_or_create_settings(db)
    if force:
        return build_backup_report(db, settings, now)
    if not is_report_due(settings, now):
        return None  # without the lock: on SQLite it is the write lock
    lock_settings_row(db, settings)
    if not is_report_due(settings, now):
        return None
    report = build_backup_report(db, settings, now)
    sent_before = settings.backup_reports_last_sent_at
    claim = max(now, _report_window_start(settings, now) or now)
    settings.backup_reports_last_sent_at = claim
    db.commit()
    # handed out at once: a caller cancelled while this thread finishes
    # still learns that the window was recorded
    claimed.append((claim, sent_before))
    return report


def _reopen_report_window(
    db: Session, claim: datetime, sent_before: Optional[datetime]
) -> None:
    """The report was not sent: its window counts as not sent, and the next
    pass tries again. Unless a later report has been recorded meanwhile:
    the record is then no longer this pass's `claim`. The failed send may
    have left its transaction aborted: rolled back first."""
    db.rollback()
    settings = db.query(SystemSettings).first()
    if settings is None:
        return
    lock_settings_row(db, settings)
    if settings.backup_reports_last_sent_at == claim:
        settings.backup_reports_last_sent_at = sent_before
        db.commit()


def _record_report_sent(db: Session, now: datetime) -> None:
    """Record a report sent by hand, under the settings row's lock. A later
    window a scheduler has claimed meanwhile is not moved back: it would be
    found due again and sent a second time. The window counts as served by
    this report instead, recorded just after the claim: should the
    scheduler's send fail, its reopen no longer finds its own claim, and
    leaves the window recorded."""
    settings = _get_or_create_settings(db)
    lock_settings_row(db, settings)
    last_sent = settings.backup_reports_last_sent_at
    if last_sent is None or _to_utc_naive(last_sent) < now:
        settings.backup_reports_last_sent_at = now
    else:
        settings.backup_reports_last_sent_at = _to_utc_naive(last_sent) + timedelta(
            microseconds=1
        )
    db.commit()


async def send_backup_report_now(
    db: Session, now: Optional[datetime] = None, *, force: bool = True
) -> dict:
    now_naive = _normalize_now(now)
    claimed: list = []
    sent = False
    try:
        report = await run_transaction_off_loop(
            db, _report_to_send, db, now_naive, force, claimed
        )
        if report is None:
            return {"sent": False, "reason": "not_due", "repository_count": 0}

        def personal_report(repository_ids):
            own = build_backup_report(
                db,
                _get_or_create_settings(db),
                now_naive,
                repository_ids=repository_ids,
            )
            return own.title, own.body

        await NotificationService.send_backup_report(
            db, report.title, report.body, personal_report
        )
        sent = True
        if not claimed:
            await run_transaction_off_loop(db, _record_report_sent, db, now_naive)
    except BaseException:
        # The window is recorded and the report is not sent: its preparation
        # failed, or the scheduler was stopped meanwhile. The next pass tries
        # again.
        if claimed and not sent:
            try:
                await run_transaction_off_loop(
                    db, _reopen_report_window, db, *claimed[0]
                )
            except Exception as reopen_error:
                logger.warning(
                    "Failed to reopen the backup report window",
                    error=str(reopen_error),
                )
        raise
    return {
        "sent": True,
        "repository_count": report.repository_count,
        "stale_count": report.stale_count,
        "recent_backup_count": report.recent_backup_count,
        "sent_at": serialize_datetime(now_naive),
    }


async def run_backup_monitoring_and_reports(
    db: Session, now: Optional[datetime] = None
) -> dict:
    now_naive = _normalize_now(now)
    monitoring_result = await run_backup_monitoring(db, now_naive)
    # sent only when due: answers as a report that is not due otherwise
    report_result = await send_backup_report_now(db, now_naive, force=False)
    return {"monitoring": monitoring_result, "report": report_result}
