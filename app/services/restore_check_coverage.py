"""Restore-check coverage across repositories (spec 2026-12-15 phase 2).

One row per repository: its schedule, its newest verdict, its last pass and
its verdicts in the last 30 days. Phase 3's CSV export reads the same rows.
"""

import csv
import io
import json
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database.models import Operation, Repository, SystemSettings
from app.services.backup_monitoring_service import (
    RESTORE_CHECK_VERDICTS,
    restore_check_ran_on,
)
from app.services.operations.vocab import SUCCESS_STATUSES
from app.services.job_history_retention import DEFAULT_CLEANUP_RETENTION_DAYS
from app.utils.datetime_utils import serialize_datetime
from app.utils.schedule_time import DEFAULT_SCHEDULE_TIMEZONE, to_utc_naive

COVERAGE_WINDOW_DAYS = 30
STATUSES = ("verified", "failing", "stale", "never_verified")


def _mode(repo: Repository) -> str:
    if repo.restore_check_full_archive:
        return "full_archive"
    try:
        paths = json.loads(repo.restore_check_paths or "[]")
    except (TypeError, ValueError):
        paths = []
    return "probe_paths" if paths else "canary"


def _last_pass(
    repo: Repository, newest_pass: Optional[datetime], verdict: Optional[Operation]
) -> Optional[datetime]:
    """The newest of `last_restore_check`, the newest passing operation and the
    newest verdict when it is a pass. Each read sees checks that finished
    before it: a check finishing after the repository was loaded updated the
    row, not the copy here, and one finishing between the pass query and the
    verdict query shows only in the verdict. The durable column outlives a
    pruned operation."""
    candidates = [repo.last_restore_check, newest_pass]
    if verdict is not None and verdict.status in SUCCESS_STATUSES:
        candidates.append(verdict.completed_at)
    return max((to_utc_naive(c) for c in candidates if c), default=None)


def ran_on_fields(operation: Operation) -> dict:
    """`ran_on` and `agent` of a restore-check operation, for an API row."""
    ran_on, agent = restore_check_ran_on(operation.execution_mode, operation.params)
    return {"ran_on": ran_on, "agent": agent}


def _status(last_pass: Optional[datetime], last_verdict, window_start: datetime) -> str:
    # A failure newer than the last pass wins: the current state is the
    # evidence. A pass newer than the failure wins even if its operation was
    # deleted, since last_restore_check keeps it. A failure pruned by
    # retention is not seen; the coverage says so when retention is shorter
    # than the window.
    if (
        last_verdict is not None
        and last_verdict.status == "failed"
        and last_verdict.completed_at is not None
        and (last_pass is None or to_utc_naive(last_verdict.completed_at) > last_pass)
    ):
        return "failing"
    if last_pass is None:
        return "never_verified"
    if last_pass >= window_start:
        return "verified"
    return "stale"


def restore_check_coverage(
    db: Session, repositories: list[Repository], now: datetime
) -> dict:
    now = to_utc_naive(now)
    window_start = now - timedelta(days=COVERAGE_WINDOW_DAYS)
    ids = [repo.id for repo in repositories]

    counts: dict[tuple[int, str], int] = {}
    latest: dict[int, Operation] = {}
    newest_pass: dict[int, datetime] = {}
    if ids:
        verdict_ops = (
            Operation.kind == "restore_check",
            Operation.status.in_(RESTORE_CHECK_VERDICTS),
            Operation.repository_id.in_(ids),
        )
        for repo_id, status, count in (
            db.query(Operation.repository_id, Operation.status, func.count())
            .filter(
                *verdict_ops,
                Operation.completed_at >= window_start,
                # an agent's clock can run ahead: its stamp is kept as sent
                Operation.completed_at <= now,
            )
            .group_by(Operation.repository_id, Operation.status)
        ):
            passed = "failed" if status == "failed" else "passed"
            counts[(repo_id, passed)] = counts.get((repo_id, passed), 0) + count
        newest_pass = dict(
            db.query(Operation.repository_id, func.max(Operation.completed_at))
            .filter(*verdict_ops, Operation.status.in_(SUCCESS_STATUSES))
            .group_by(Operation.repository_id)
            .all()
        )
        newest = (
            db.query(
                Operation.repository_id.label("repo_id"),
                func.max(Operation.completed_at).label("completed_at"),
            )
            .filter(*verdict_ops)
            .group_by(Operation.repository_id)
            .subquery()
        )
        for op in (
            db.query(Operation)
            .join(
                newest,
                (Operation.repository_id == newest.c.repo_id)
                & (Operation.completed_at == newest.c.completed_at),
            )
            .filter(*verdict_ops)
            .order_by(Operation.id)
        ):
            latest[op.repository_id] = op  # same finish time: the later row

    rows = []
    for repo in sorted(repositories, key=lambda r: (r.name or "").lower()):
        verdict = latest.get(repo.id)
        last_pass = _last_pass(repo, newest_pass.get(repo.id), verdict)
        scheduled = bool(repo.restore_check_cron_expression)
        enabled = scheduled and bool(repo.restore_check_schedule_enabled)
        rows.append(
            {
                "repository_id": repo.id,
                "repository_name": repo.name,
                "repository_path": repo.path,
                "status": _status(last_pass, verdict, window_start),
                "schedule": (
                    {
                        "cron_expression": repo.restore_check_cron_expression,
                        "timezone": repo.restore_check_timezone
                        or DEFAULT_SCHEDULE_TIMEZONE,
                        "enabled": enabled,
                        "mode": _mode(repo),
                    }
                    if scheduled
                    else None
                ),
                "next_run": (
                    serialize_datetime(repo.next_scheduled_restore_check)
                    if enabled
                    else None
                ),
                "last_verdict": (
                    {
                        "status": verdict.status,
                        "completed_at": serialize_datetime(verdict.completed_at),
                        "operation_id": verdict.id,
                        **ran_on_fields(verdict),
                    }
                    if verdict is not None
                    else None
                ),
                "last_passed_at": serialize_datetime(last_pass),
                "passed_30d": counts.get((repo.id, "passed"), 0),
                "failed_30d": counts.get((repo.id, "failed"), 0),
            }
        )

    settings: Optional[SystemSettings] = db.query(SystemSettings).first()
    retention_days = (
        settings.cleanup_retention_days if settings else None
    ) or DEFAULT_CLEANUP_RETENTION_DAYS
    return {
        "generated_at": serialize_datetime(now),
        "window_days": COVERAGE_WINDOW_DAYS,
        "window_start": serialize_datetime(window_start),
        "retention_days": retention_days,
        "retention_shorter_than_window": retention_days < COVERAGE_WINDOW_DAYS,
        "summary": {
            "total": len(rows),
            **{s: sum(1 for r in rows if r["status"] == s) for s in STATUSES},
        },
        "repositories": rows,
    }


CSV_COLUMNS = (
    "repository",
    "repository_path",
    "status",
    "schedule",
    "schedule_timezone",
    "schedule_enabled",
    "check_mode",
    "last_verdict",
    "last_verdict_at",
    "ran_on",
    "agent",
    "last_passed_at",
    "next_run",
    "passed_30d",
    "failed_30d",
    "history_retention_days",
    "history_shorter_than_window",
    "window_start",
    "generated_at",
)


def _cell(value) -> str:
    """A text cell a spreadsheet will not run as a formula (OWASP CSV injection)."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def restore_check_coverage_csv(
    db: Session, repositories: list[Repository], now: datetime
) -> str:
    """The restore verification report (spec phase 3): one row per repository."""
    coverage = restore_check_coverage(db, repositories, now)
    out = io.StringIO()
    # RFC 4180 CRLF: QUOTE_MINIMAL then quotes a CR inside a cell too
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for row in coverage["repositories"]:
        schedule = row["schedule"] or {}
        verdict = row["last_verdict"] or {}
        writer.writerow(
            _cell(value)
            for value in (
                row["repository_name"],
                row["repository_path"],
                row["status"],
                schedule.get("cron_expression"),
                schedule.get("timezone"),
                "yes" if schedule.get("enabled") else "no",
                schedule.get("mode"),
                verdict.get("status"),
                verdict.get("completed_at"),
                verdict.get("ran_on"),
                verdict.get("agent"),
                row["last_passed_at"],
                row["next_run"],
                row["passed_30d"],
                row["failed_30d"],
                # older checks, failures included, are not in the counts
                coverage["retention_days"],
                "yes" if coverage["retention_shorter_than_window"] else "no",
                coverage["window_start"],
                coverage["generated_at"],
            )
        )
    return out.getvalue()
