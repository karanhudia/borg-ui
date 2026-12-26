from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.database.models import Repository, SystemSettings
from tests.utils.operations import seed_job_operation
from app.services.backup_monitoring_service import (
    build_backup_report,
    find_stale_repositories,
    is_monitoring_due,
    is_report_due,
    run_backup_monitoring,
    send_backup_report_now,
)


@pytest.mark.unit
def test_find_stale_repositories_includes_full_and_observe_repositories(db_session):
    now = datetime(2026, 5, 20, 9, 0, tzinfo=timezone.utc)
    repos = [
        Repository(
            name="Fresh",
            path="/repos/fresh",
            encryption="none",
            repository_type="local",
            mode="full",
            last_backup=now - timedelta(days=1),
            archive_count=8,
        ),
        Repository(
            name="Stale Full",
            path="/repos/stale-full",
            encryption="none",
            repository_type="local",
            mode="full",
            last_backup=now - timedelta(days=5, hours=2),
            archive_count=3,
        ),
        Repository(
            name="Stale Imported",
            path="/repos/stale-imported",
            encryption="none",
            repository_type="local",
            mode="observe",
            last_backup=now - timedelta(days=8),
            archive_count=12,
        ),
        Repository(
            name="Never Backed Up",
            path="/repos/never",
            encryption="none",
            repository_type="local",
            mode="full",
            last_backup=None,
            archive_count=0,
        ),
    ]
    db_session.add_all(repos)
    db_session.commit()

    stale = find_stale_repositories(
        db_session, now, stale_after_days=3, include_observe_repos=True
    )

    assert [repo.name for repo in stale] == [
        "Stale Full",
        "Stale Imported",
        "Never Backed Up",
    ]
    assert stale[0].days_since_backup == 5
    assert stale[1].mode == "observe"
    assert stale[2].reason == "never_backed_up"


@pytest.mark.unit
def test_find_stale_repositories_can_exclude_observe_repositories(db_session):
    now = datetime(2026, 5, 20, 9, 0, tzinfo=timezone.utc)
    db_session.add_all(
        [
            Repository(
                name="Stale Imported",
                path="/repos/stale-imported",
                encryption="none",
                repository_type="local",
                mode="observe",
                last_backup=now - timedelta(days=8),
                archive_count=12,
            ),
            Repository(
                name="Stale Managed",
                path="/repos/stale-managed",
                encryption="none",
                repository_type="local",
                mode="full",
                last_backup=now - timedelta(days=4),
                archive_count=4,
            ),
        ]
    )
    db_session.commit()

    stale = find_stale_repositories(
        db_session, now, stale_after_days=3, include_observe_repos=False
    )

    assert [repo.name for repo in stale] == ["Stale Managed"]


@pytest.mark.unit
def test_monitoring_due_respects_interval_hours():
    now = datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_monitoring_enabled=True,
        backup_monitoring_interval_hours=6,
        backup_monitoring_last_checked_at=now - timedelta(hours=5, minutes=59),
    )

    assert is_monitoring_due(settings, now) is False

    settings.backup_monitoring_last_checked_at = now - timedelta(hours=6)
    assert is_monitoring_due(settings, now) is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_run_backup_monitoring_respects_alert_cooldown(db_session):
    now = datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_monitoring_enabled=True,
        backup_monitoring_stale_after_days=3,
        backup_monitoring_interval_hours=1,
        backup_monitoring_alert_cooldown_hours=24,
        backup_monitoring_include_observe_repos=True,
        backup_monitoring_last_checked_at=now - timedelta(hours=2),
        backup_monitoring_last_alert_sent_at=now - timedelta(hours=2),
    )
    repo = Repository(
        name="Stale",
        path="/repos/stale",
        encryption="none",
        repository_type="local",
        last_backup=now - timedelta(days=10),
        archive_count=2,
    )
    db_session.add_all([settings, repo])
    db_session.commit()

    with patch(
        "app.services.backup_monitoring_service.NotificationService.send_stale_backup_alert",
        new=AsyncMock(),
    ) as mock_send:
        result = await run_backup_monitoring(db_session, now)

    assert result["stale_count"] == 1
    assert result["alert_sent"] is False
    mock_send.assert_not_awaited()
    db_session.refresh(settings)
    assert settings.backup_monitoring_last_checked_at == now.replace(tzinfo=None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_run_backup_monitoring_sends_alert_when_stale_and_cooldown_elapsed(
    db_session,
):
    now = datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_monitoring_enabled=True,
        backup_monitoring_stale_after_days=3,
        backup_monitoring_interval_hours=1,
        backup_monitoring_alert_cooldown_hours=24,
        backup_monitoring_include_observe_repos=True,
        backup_monitoring_last_checked_at=now - timedelta(hours=2),
        backup_monitoring_last_alert_sent_at=now - timedelta(days=2),
    )
    repo = Repository(
        name="Stale",
        path="/repos/stale",
        encryption="none",
        repository_type="local",
        last_backup=now - timedelta(days=10),
        archive_count=2,
    )
    db_session.add_all([settings, repo])
    db_session.commit()

    with patch(
        "app.services.backup_monitoring_service.NotificationService.send_stale_backup_alert",
        new=AsyncMock(),
    ) as mock_send:
        result = await run_backup_monitoring(db_session, now)

    assert result["stale_count"] == 1
    assert result["alert_sent"] is True
    mock_send.assert_awaited_once()
    db_session.refresh(settings)
    assert settings.backup_monitoring_last_alert_sent_at == now.replace(tzinfo=None)


@pytest.mark.unit
def test_report_due_supports_daily_weekly_and_monthly_windows():
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)  # Wednesday
    settings = SystemSettings(
        backup_reports_enabled=True,
        backup_reports_frequency="daily",
        backup_reports_hour_utc=8,
        backup_reports_last_sent_at=now - timedelta(days=1),
    )
    assert is_report_due(settings, now) is True

    settings.backup_reports_last_sent_at = now.replace(tzinfo=None)
    assert is_report_due(settings, now) is False

    settings.backup_reports_frequency = "weekly"
    settings.backup_reports_weekday = 2
    settings.backup_reports_last_sent_at = now - timedelta(days=8)
    assert is_report_due(settings, now) is True

    settings.backup_reports_frequency = "monthly"
    settings.backup_reports_monthday = 20
    settings.backup_reports_last_sent_at = datetime(2026, 4, 20, 9, 0)
    assert is_report_due(settings, now) is True


@pytest.mark.unit
def test_report_due_uses_configured_cron_and_timezone():
    now = datetime(2026, 5, 18, 3, 46, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_enabled=True,
        backup_reports_frequency="weekly",
        backup_reports_cron_expression="15 9 * * 1",
        backup_reports_timezone="Asia/Kolkata",
        backup_reports_last_sent_at=datetime(2026, 5, 11, 3, 45),
    )

    assert is_report_due(settings, now) is True

    settings.backup_reports_last_sent_at = datetime(2026, 5, 18, 3, 45)
    assert is_report_due(settings, now) is False


@pytest.mark.unit
def test_build_backup_report_respects_content_toggles(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_monitoring_stale_after_days=3,
        backup_monitoring_include_observe_repos=True,
        backup_reports_include_summary=True,
        backup_reports_include_stale_repositories=True,
        backup_reports_include_recent_activity=True,
    )
    repo = Repository(
        name="Stale",
        path="/repos/stale",
        encryption="none",
        repository_type="local",
        last_backup=now - timedelta(days=10),
        archive_count=2,
    )
    db_session.add_all([settings, repo])
    db_session.flush()
    seed_job_operation(
        db_session,
        "backup",
        repository="/repos/stale",
        status="completed",
        started_at=now - timedelta(hours=2),
        completed_at=now - timedelta(hours=1),
    )
    db_session.commit()

    report = build_backup_report(db_session, settings, now)

    assert report.repository_count == 1
    assert report.stale_count == 1
    assert "Repositories: 1" in report.body
    assert "Stale" in report.body
    assert "Recent backup activity" in report.body


@pytest.mark.unit
def test_build_backup_report_uses_daily_activity_window(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_frequency="daily",
        backup_reports_include_summary=False,
        backup_reports_include_stale_repositories=False,
        backup_reports_include_recent_activity=True,
    )
    db_session.add(settings)
    seed_job_operation(
        db_session,
        "backup",
        repository="/repos/recent",
        status="completed",
        started_at=now - timedelta(hours=3),
        completed_at=now - timedelta(hours=2),
    )
    seed_job_operation(
        db_session,
        "backup",
        repository="/repos/old",
        status="completed",
        started_at=now - timedelta(days=2),
        completed_at=now - timedelta(days=2) + timedelta(hours=1),
    )
    db_session.commit()

    report = build_backup_report(db_session, settings, now)

    assert report.recent_backup_count == 1
    assert "/repos/recent" in report.body
    assert "/repos/old" not in report.body
    assert "Activity window:" in report.body


@pytest.mark.unit
@pytest.mark.parametrize("personal", [False, True])
@pytest.mark.parametrize(
    "path, shown",
    [
        ("ssh://borg@host.example:23/repo", "ssh://host.example:23/repo"),
        ("ssh://borg:p@ss@host.example:23/repo", "ssh://host.example:23/repo"),
        ("/repos/user@recent", "/repos/user@recent"),
        ("/repos/a://b:c@d", "/repos/a://b:c@d"),
    ],
)
def test_build_backup_report_shows_the_address_without_its_user_part(
    db_session, path, shown, personal
):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(backup_reports_include_recent_activity=True)
    repository = Repository(name="recent", path=path, encryption="none")
    db_session.add_all([settings, repository])
    db_session.flush()
    seed_job_operation(
        db_session,
        "backup",
        repository=path,
        status="completed",
        started_at=now - timedelta(hours=3),
        completed_at=now - timedelta(hours=2),
    )
    db_session.commit()

    report = build_backup_report(
        db_session,
        settings,
        now,
        repository_ids={repository.id} if personal else None,
    )

    assert f"- recent ({shown}): completed at " in report.body


@pytest.mark.unit
def test_build_backup_report_tells_apart_accounts_on_the_same_host(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(backup_reports_include_recent_activity=True)
    db_session.add(settings)
    for user, status in (("alice", "completed"), ("bob", "failed")):
        path = f"ssh://{user}@host.example/./repo"
        db_session.add(Repository(name=f"{user}-docs", path=path, encryption="none"))
        seed_job_operation(
            db_session,
            "backup",
            repository=path,
            status=status,
            started_at=now - timedelta(hours=3),
            completed_at=now - timedelta(hours=2),
        )
    db_session.commit()

    report = build_backup_report(db_session, settings, now)

    assert "- alice-docs (ssh://host.example/./repo): completed at " in report.body
    assert "- bob-docs (ssh://host.example/./repo): failed at " in report.body


@pytest.mark.unit
def test_build_backup_report_uses_monthly_activity_window(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_frequency="monthly",
        backup_reports_include_summary=False,
        backup_reports_include_stale_repositories=False,
        backup_reports_include_recent_activity=True,
    )
    db_session.add(settings)
    seed_job_operation(
        db_session,
        "backup",
        repository="/repos/inside-window",
        status="completed",
        started_at=datetime(2026, 4, 20, 9, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 4, 20, 10, 0, tzinfo=timezone.utc),
    )
    seed_job_operation(
        db_session,
        "backup",
        repository="/repos/outside-window",
        status="completed",
        started_at=datetime(2026, 4, 19, 8, 30, tzinfo=timezone.utc),
        completed_at=datetime(2026, 4, 19, 9, 30, tzinfo=timezone.utc),
    )
    db_session.commit()

    report = build_backup_report(db_session, settings, now)

    assert report.recent_backup_count == 1
    assert "/repos/inside-window" in report.body
    assert "/repos/outside-window" not in report.body
    assert "2026-04-20T08:30:00+00:00 to 2026-05-20T08:30:00+00:00" in report.body


@pytest.mark.unit
@pytest.mark.asyncio
async def test_send_backup_report_now_dispatches_and_updates_last_sent(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_enabled=False,
        backup_reports_frequency="weekly",
        backup_reports_include_summary=True,
    )
    repo = Repository(
        name="Repo",
        path="/repos/repo",
        encryption="none",
        repository_type="local",
        last_backup=now - timedelta(days=1),
        archive_count=2,
    )
    db_session.add_all([settings, repo])
    db_session.commit()

    with patch(
        "app.services.backup_monitoring_service.NotificationService.send_backup_report",
        new=AsyncMock(),
    ) as mock_send:
        result = await send_backup_report_now(db_session, now)

    assert result["sent"] is True
    assert result["repository_count"] == 1
    mock_send.assert_awaited_once()
    db_session.refresh(settings)
    assert settings.backup_reports_last_sent_at == now.replace(tzinfo=None)


def _restore_check(db, path, status, completed_at, **where):
    seed_job_operation(
        db,
        "restore_check",
        repository=path,
        status=status,
        started_at=completed_at - timedelta(minutes=5),
        completed_at=completed_at,
        **where,
    )


@pytest.mark.unit
def test_build_backup_report_summarises_restore_checks(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_frequency="weekly",
        backup_reports_include_summary=False,
        backup_reports_include_stale_repositories=False,
        backup_reports_include_recent_activity=False,
        backup_reports_include_restore_checks=True,
    )
    naive_now = now.replace(tzinfo=None)
    db_session.add_all(
        [
            settings,
            Repository(
                name="docs",
                path="/repos/docs",
                encryption="none",
                last_restore_check=naive_now - timedelta(days=1),
            ),
            # passed long ago: its history is pruned, the pass is still on record
            Repository(
                name="pruned",
                path="/repos/pruned",
                encryption="none",
                last_restore_check=naive_now - timedelta(days=200),
            ),
        ]
    )
    _restore_check(
        db_session,
        "/repos/docs",
        "completed",
        now - timedelta(days=1),
        execution_mode="server",
    )
    _restore_check(
        db_session, "/repos/docs", "completed_with_warnings", now - timedelta(days=2)
    )
    _restore_check(
        db_session,
        "/repos/ledger",
        "failed",
        now - timedelta(hours=3),
        execution_mode="agent",
        params={"agent_id": 2, "agent_name": "ledger-box"},
    )
    # cancelled is no verdict, and a verdict before the window is not counted
    _restore_check(db_session, "/repos/ledger", "cancelled", now - timedelta(hours=1))
    _restore_check(db_session, "/repos/old", "failed", now - timedelta(days=30))
    db_session.add(
        Repository(name="unchecked", path="/repos/unchecked", encryption="none")
    )
    db_session.commit()

    body = build_backup_report(db_session, settings, now).body

    assert "Restore checks" in body
    assert "\nRestore checks\nWindow: " in body
    assert " to 2026-05-20T08:30:00+00:00\n- Passed" in body
    assert "job history is kept" not in body
    assert "- Passed: 2, failed: 1, never verified: 3 repositories" in body
    assert "- Ran on: Borg UI host 1, agent 1, not recorded 1" in body
    assert "- Failed: ledger at 2026-05-20T05:30:00+00:00 on agent ledger-box" in body
    # never passed: failed only (ledger, old) or never run (unchecked)
    for name in ("ledger", "old", "unchecked"):
        assert f"- Never verified: {name}" in body
    assert "Never verified: docs" not in body
    assert "Never verified: pruned" not in body
    assert "old at" not in body


@pytest.mark.unit
def test_build_backup_report_caps_restore_check_lists(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_include_summary=False,
        backup_reports_include_stale_repositories=False,
        backup_reports_include_recent_activity=False,
        backup_reports_include_restore_checks=True,
    )
    db_session.add(settings)
    db_session.add_all(
        Repository(name=f"repo{i:02d}", path=f"/repos/r{i}", encryption="none")
        for i in range(12)
    )
    db_session.commit()

    body = build_backup_report(db_session, settings, now).body

    assert "never verified: 12 repositories" in body
    assert "repo09" in body
    assert "repo10" not in body
    assert "and 2 more" in body


@pytest.mark.unit
def test_build_backup_report_omits_restore_checks_when_toggled_off(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(backup_reports_include_restore_checks=False)
    db_session.add(settings)
    _restore_check(db_session, "/repos/docs", "failed", now - timedelta(days=1))
    db_session.commit()

    body = build_backup_report(db_session, settings, now).body

    assert "Restore checks" not in body


@pytest.mark.unit
def test_build_backup_report_notes_retention_shorter_than_window(db_session):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_frequency="monthly",
        backup_reports_include_restore_checks=True,
        cleanup_retention_days=7,
    )
    db_session.add(settings)
    db_session.commit()

    body = build_backup_report(db_session, settings, now).body

    assert (
        "- Note: job history is kept 7 day(s), shorter than this window; "
        "older checks are not counted"
    ) in body


@pytest.mark.unit
@pytest.mark.parametrize("days", [1_000_000, 2_147_483_647])
def test_build_backup_report_survives_a_huge_retention(db_session, days):
    now = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
    settings = SystemSettings(
        backup_reports_include_restore_checks=True,
        cleanup_retention_days=days,
    )
    db_session.add(settings)
    db_session.commit()

    body = build_backup_report(db_session, settings, now).body

    assert "Restore checks" in body
    assert "job history is kept" not in body
