"""
Comprehensive unit tests for dashboard API endpoints
"""

import pytest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
from tests.utils.operations import seed_job_operation

from app.api.dashboard import (
    DashboardHealthThresholds,
    ScheduledJobInfo,
    SystemMetrics,
    build_full_repository_health,
    build_observe_repository_health,
    build_restore_check_health,
    format_bytes,
    get_recent_jobs,
)
from app.database.models import (
    Operation,
    BackupPlan,
    BackupPlanRepository,
    BackupPlanRun,
    Repository,
    ScheduledJob,
    SSHConnection,
    SystemSettings,
)


@pytest.mark.unit
class TestDashboardStatus:
    """Test dashboard status endpoints"""

    def _mock_dashboard_status(self):
        return patch(
            "app.api.dashboard.get_system_metrics",
            return_value=SystemMetrics(
                cpu_usage=12.5,
                cpu_count=8,
                memory_usage=43.0,
                memory_total=1024,
                memory_available=512,
                disk_usage=55.0,
                disk_total=2048,
                disk_free=1024,
                uptime=123456,
            ),
        )

    def test_dashboard_status(self, test_client: TestClient, admin_headers):
        """Test dashboard status endpoint"""
        with self._mock_dashboard_status():
            response = test_client.get("/api/dashboard/status", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert "system_metrics" in data
        assert "scheduled_jobs" in data
        assert "recent_jobs" in data
        assert "alerts" in data
        assert "last_updated" in data

    def test_dashboard_status_structure(self, test_client: TestClient, admin_headers):
        """Test dashboard status returns proper structure"""
        with self._mock_dashboard_status():
            response = test_client.get("/api/dashboard/status", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert set(data.keys()) == {
            "system_metrics",
            "scheduled_jobs",
            "recent_jobs",
            "alerts",
            "last_updated",
        }

    def test_dashboard_status_contains_repositories(
        self, test_client: TestClient, admin_headers
    ):
        """Test that dashboard status includes repository count"""
        with self._mock_dashboard_status():
            response = test_client.get("/api/dashboard/status", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert isinstance(data["scheduled_jobs"], list)

    def test_dashboard_status_caching(self, test_client: TestClient, admin_headers):
        """Test that dashboard status can be called multiple times"""
        with self._mock_dashboard_status():
            response1 = test_client.get("/api/dashboard/status", headers=admin_headers)
            response2 = test_client.get("/api/dashboard/status", headers=admin_headers)

        assert response1.status_code == response2.status_code
        assert response1.status_code == 200

    def test_dashboard_status_contract(self, test_client: TestClient, admin_headers):
        """Test that dashboard status returns the documented aggregate shape."""
        metrics = SystemMetrics(
            cpu_usage=12.5,
            cpu_count=8,
            memory_usage=43.0,
            memory_total=1024,
            memory_available=512,
            disk_usage=55.0,
            disk_total=2048,
            disk_free=1024,
            uptime=123456,
        )
        scheduled_job = ScheduledJobInfo(
            id=7,
            name="Nightly backup",
            cron_expression="0 2 * * *",
            repository="/srv/backups/repo",
            enabled=True,
            last_run="2026-04-03T20:00:00+00:00",
            next_run="2026-04-04T02:00:00+00:00",
        )
        recent_job = {
            "id": 11,
            "repository": "/srv/backups/repo",
            "status": "completed",
            "started_at": "2026-04-04T00:00:00+00:00",
            "completed_at": "2026-04-04T00:10:00+00:00",
            "progress": 100,
            "error_message": None,
            "triggered_by": "manual",
            "schedule_id": None,
            "has_logs": True,
        }

        with patch("app.api.dashboard.get_system_metrics", return_value=metrics):
            with patch(
                "app.api.dashboard.get_scheduled_jobs", return_value=[scheduled_job]
            ):
                with patch(
                    "app.api.dashboard.get_recent_jobs", return_value=[recent_job]
                ):
                    with patch(
                        "app.api.dashboard.get_alerts",
                        return_value=[{"type": "info", "message": "ok"}],
                    ):
                        response = test_client.get(
                            "/api/dashboard/status", headers=admin_headers
                        )

        assert response.status_code == 200
        data = response.json()
        assert set(data.keys()) == {
            "system_metrics",
            "scheduled_jobs",
            "recent_jobs",
            "alerts",
            "last_updated",
        }
        assert data["system_metrics"]["cpu_usage"] == 12.5
        assert data["scheduled_jobs"][0]["name"] == "Nightly backup"
        assert data["recent_jobs"][0]["triggered_by"] == "manual"
        assert data["alerts"] == [{"type": "info", "message": "ok"}]
        assert data["last_updated"].endswith("+00:00")


@pytest.mark.unit
class TestDashboardMetrics:
    """Test dashboard metrics endpoints"""

    def test_dashboard_metrics(self, test_client: TestClient, admin_headers):
        """Test dashboard metrics endpoint"""
        response = test_client.get("/api/dashboard/metrics", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert set(data.keys()) == {
            "cpu_usage",
            "memory_usage",
            "disk_usage",
            "network_io",
            "load_average",
        }

    def test_metrics_basic(self, test_client: TestClient, admin_headers):
        """Test basic metrics endpoint"""
        response = test_client.get("/api/dashboard/metrics", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert "cpu_usage" in data
        assert "network_io" in data

    def test_metrics_backup_statistics(self, test_client: TestClient, admin_headers):
        """Test metrics includes backup statistics"""
        response = test_client.get("/api/dashboard/metrics", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert isinstance(data["network_io"], dict)
        assert isinstance(data["load_average"], list)

    def test_metrics_time_range(self, test_client: TestClient, admin_headers):
        """Test metrics with time range parameters"""
        response = test_client.get(
            "/api/dashboard/metrics", params={"days": 7}, headers=admin_headers
        )

        assert response.status_code == 200

    def test_metrics_repository_specific(self, test_client: TestClient, admin_headers):
        """Test metrics for specific repository"""
        response = test_client.get(
            "/api/dashboard/metrics", params={"repository_id": 1}, headers=admin_headers
        )

        assert response.status_code == 200

    def test_metrics_returns_network_and_load_fields(
        self, test_client: TestClient, admin_headers
    ):
        """Test metrics contract includes the expected hardware summary fields."""
        response = test_client.get("/api/dashboard/metrics", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert set(data.keys()) == {
            "cpu_usage",
            "memory_usage",
            "disk_usage",
            "network_io",
            "load_average",
        }
        assert set(data["network_io"].keys()) == {
            "bytes_sent",
            "bytes_recv",
            "packets_sent",
            "packets_recv",
        }
        assert len(data["load_average"]) == 3


@pytest.mark.unit
class TestDashboardAuthentication:
    """Test authentication for dashboard endpoints"""

    def test_dashboard_unauthorized(self, test_client: TestClient):
        """Test dashboard endpoints without authentication"""
        endpoints = ["/api/dashboard/status", "/api/dashboard/metrics"]

        for endpoint in endpoints:
            response = test_client.get(endpoint)
            assert response.status_code == 401, f"Expected 401 for {endpoint}"


@pytest.mark.unit
class TestDashboardSummary:
    """Test dashboard summary information"""

    def test_get_dashboard_summary(self, test_client: TestClient, admin_headers):
        """Test getting dashboard summary"""
        response = test_client.get("/api/dashboard/summary", headers=admin_headers)

        assert response.status_code == 404

    def test_dashboard_activity_feed(self, test_client: TestClient, admin_headers):
        """Test getting recent activity"""
        response = test_client.get("/api/dashboard/activity", headers=admin_headers)

        assert response.status_code == 404

    def test_dashboard_recent_backups(self, test_client: TestClient, admin_headers):
        """Test getting recent backups"""
        response = test_client.get(
            "/api/dashboard/recent-backups", headers=admin_headers
        )

        assert response.status_code == 404

    def test_dashboard_alerts(self, test_client: TestClient, admin_headers):
        """Test getting dashboard alerts"""
        response = test_client.get("/api/dashboard/alerts", headers=admin_headers)

        assert response.status_code == 404


@pytest.mark.unit
class TestDashboardHelpers:
    """Test dashboard helper functions directly."""

    def test_repository_name_falls_back_from_id_to_path(self):
        from app.api.dashboard import _repository_name

        names = {"/srv/backups/full": "Full Repo"}
        ids = {7: "Full Repo"}

        def name(repository_id, path):
            return _repository_name(repository_id, path, ids, names)

        assert name(7, "/elsewhere") == "Full Repo"
        assert name(None, "/srv/backups/full") == "Full Repo"
        assert name(99, "/srv/backups/full/") == "Full Repo"
        assert name(None, "/mnt/orphan/") == "orphan"
        assert name(None, None) == "Unknown"

    @pytest.mark.parametrize(
        "size_value, expected",
        [
            (0, "0.00 B"),
            (512, "512.00 B"),
            (1024, "1.00 KB"),
            (1024 * 1024, "1.00 MB"),
            (1024 * 1024 * 1024, "1.00 GB"),
        ],
    )
    def test_format_bytes(self, size_value, expected):
        """The dashboard formats its totals with the one formatter
        (`storage_usage.format_bytes`), so a total reads the way every other
        size on the page does."""
        assert format_bytes(size_value) == expected

    def test_full_repository_health_keeps_unconfigured_restore_check_unknown(self):
        now = datetime.utcnow()
        repo = Repository(
            name="Healthy Repo",
            path="/srv/backups/healthy",
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_compact=now - timedelta(hours=1),
            last_restore_check=None,
            restore_check_cron_expression=None,
        )

        health = build_full_repository_health(repo, now)

        assert health["health_status"] == "healthy"
        assert health["dimension_health"]["restore"] == "unknown"
        assert health["restore_check_configured"] is False
        assert not any("Restore check" in warning for warning in health["warnings"])

    def test_full_repository_health_uses_configurable_backup_thresholds(self):
        now = datetime.utcnow()
        repo = Repository(
            name="Monthly Repo",
            path="/srv/backups/monthly",
            last_backup=now - timedelta(days=20),
            last_check=now - timedelta(hours=1),
            last_compact=now - timedelta(hours=1),
            last_restore_check=None,
            restore_check_cron_expression=None,
        )

        health = build_full_repository_health(
            repo,
            now,
            thresholds=DashboardHealthThresholds(
                backup_warning_days=14,
                backup_critical_days=31,
            ),
        )

        assert health["health_status"] == "warning"
        assert health["dimension_health"]["backup"] == "warning"
        assert "Last backup 20 days ago" in health["warnings"]
        assert not any("No backup in" in warning for warning in health["warnings"])

    def test_full_repository_health_warns_when_restore_check_configured_never_ran(
        self,
    ):
        now = datetime.utcnow()
        repo = Repository(
            name="Restore Pending Repo",
            path="/srv/backups/restore-pending",
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_compact=now - timedelta(hours=1),
            last_restore_check=None,
            restore_check_cron_expression="0 4 * * *",
        )

        health = build_full_repository_health(repo, now)

        assert health["health_status"] == "warning"
        assert health["dimension_health"]["restore"] == "warning"
        assert health["restore_check_configured"] is True
        assert "Restore check configured but never completed" in health["warnings"]

    def test_full_repository_health_marks_latest_restore_check_failure_critical(self):
        now = datetime.utcnow()
        repo = Repository(
            id=7,
            name="Restore Failed Repo",
            path="/srv/backups/restore-failed",
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_compact=now - timedelta(hours=1),
            last_restore_check=now - timedelta(days=1),
            restore_check_cron_expression="0 4 * * *",
        )
        job = SimpleNamespace(
            id=1,
            status="failed",
            error_message="Canary manifest not found",
            started_at=now - timedelta(minutes=30),
            completed_at=None,
        )

        health = build_full_repository_health(repo, now, job)

        assert health["health_status"] == "critical"
        assert health["dimension_health"]["restore"] == "critical"
        assert health["latest_restore_check_status"] == "failed"
        assert health["latest_restore_check_error"] == "Canary manifest not found"
        assert "Restore check failed: Canary manifest not found" in health["warnings"]

    def test_full_repository_health_marks_canary_needs_backup_as_warning(self):
        now = datetime.utcnow()
        repo = Repository(
            id=8,
            name="Restore Needs Backup Repo",
            path="/srv/backups/restore-needs-backup",
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_compact=now - timedelta(hours=1),
            last_restore_check=None,
            restore_check_cron_expression="0 4 * * *",
        )
        job = SimpleNamespace(
            id=1,
            status="needs_backup",
            error_message="Run a backup, then run this restore check again.",
            started_at=now - timedelta(minutes=30),
            completed_at=None,
        )

        health = build_full_repository_health(repo, now, job)

        assert health["health_status"] == "warning"
        assert health["dimension_health"]["restore"] == "warning"
        assert health["latest_restore_check_status"] == "needs_backup"
        assert any("Run a backup" in warning for warning in health["warnings"])

    def test_full_repository_health_keeps_the_verdict_while_a_run_is_live(self):
        now = datetime.utcnow()
        repo = Repository(
            id=7,
            name="Restore Running Repo",
            path="/srv/backups/restore-running",
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_compact=now - timedelta(hours=1),
            last_restore_check=now - timedelta(days=5),
            restore_check_cron_expression="0 4 * * *",
        )
        failed = SimpleNamespace(
            id=1,
            status="failed",
            error_message="Canary manifest not found",
            started_at=now - timedelta(days=1),
            completed_at=now - timedelta(days=1),
        )
        running = SimpleNamespace(
            id=2,
            status="running",
            error_message=None,
            started_at=now - timedelta(minutes=10),
            completed_at=None,
        )

        health = build_full_repository_health(repo, now, running, last_verdict=failed)

        assert health["latest_restore_check_status"] == "running"
        assert health["dimension_health"]["restore"] == "critical"
        assert health["health_status"] == "critical"
        assert "Restore check failed: Canary manifest not found" in health["warnings"]

    def test_restore_check_health_takes_the_newer_of_column_and_verdict(self):
        now = datetime.utcnow()
        repo = Repository(
            id=7,
            name="Stale Column Repo",
            path="/srv/backups/stale-column",
            last_restore_check=now - timedelta(days=40),
            restore_check_cron_expression="0 4 * * *",
        )
        completed = SimpleNamespace(
            id=1,
            status="completed",
            error_message=None,
            started_at=now - timedelta(days=1),
            completed_at=now - timedelta(days=1),
        )

        health = build_restore_check_health(repo, now, completed)

        assert health["dimension"] == "healthy"
        assert health["warning"] is None

    def test_restore_check_health_names_the_reason_of_another_skip(self):
        from types import SimpleNamespace

        now = datetime.utcnow()
        repo = Repository(
            id=7,
            name="Dependent Repo",
            path="/srv/backups/dependent",
            last_restore_check=now - timedelta(days=1),
            restore_check_cron_expression="0 4 * * *",
        )
        verdict = SimpleNamespace(
            status="skipped",
            skip_reason="dependency_failed",
            error_message=None,
            completed_at=now - timedelta(hours=1),
        )

        health = build_restore_check_health(repo, now, verdict)

        assert health["dimension"] == "warning"
        assert health["warning"] == "Restore check skipped: dependency failed"

    def test_restore_check_health_ignores_a_live_run_behind_a_completed_verdict(
        self,
    ):
        now = datetime.utcnow()
        repo = Repository(
            id=7,
            name="Quiet Repo",
            path="/srv/backups/quiet",
            last_restore_check=None,
            restore_check_cron_expression="0 4 * * *",
        )
        completed = SimpleNamespace(
            id=1,
            status="completed",
            error_message=None,
            started_at=now - timedelta(days=2),
            completed_at=now - timedelta(days=2),
        )
        running = SimpleNamespace(
            id=2,
            status="running",
            error_message=None,
            started_at=now,
            completed_at=None,
        )

        health = build_restore_check_health(repo, now, running, last_verdict=completed)

        assert health["dimension"] == "healthy"
        assert health["latest_status"] == "running"

    def test_observe_repository_health_keeps_the_verdict_while_a_run_is_live(self):
        now = datetime.utcnow()
        repo = Repository(
            id=9,
            name="Observe Running Repo",
            path="/srv/backups/observe-running",
            mode="observe",
            archive_count=4,
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_restore_check=now - timedelta(days=3),
            restore_check_cron_expression="0 4 * * *",
        )
        failed = SimpleNamespace(
            id=1,
            status="failed",
            error_message="Probe path missing",
            started_at=now - timedelta(days=1),
            completed_at=now - timedelta(days=1),
        )
        pending = SimpleNamespace(
            id=2,
            status="pending",
            error_message=None,
            started_at=None,
            completed_at=None,
        )

        health = build_observe_repository_health(
            repo, now, pending, last_verdict=failed
        )

        assert health["health_status"] == "critical"
        assert health["latest_restore_check_status"] == "pending"
        assert health["latest_restore_check_error"] == "Probe path missing"
        assert "Restore check failed: Probe path missing" in health["warnings"]

    def test_observe_repository_health_includes_restore_check_signal(self):
        now = datetime.utcnow()
        repo = Repository(
            id=9,
            name="Observe Restore Repo",
            path="/srv/backups/observe-restore",
            mode="observe",
            archive_count=4,
            last_backup=now - timedelta(hours=1),
            last_check=now - timedelta(hours=1),
            last_restore_check=None,
            restore_check_cron_expression="0 4 * * *",
        )
        job = SimpleNamespace(
            id=1,
            status="failed",
            error_message="Probe path missing",
            started_at=now - timedelta(minutes=30),
            completed_at=None,
        )

        health = build_observe_repository_health(repo, now, job)

        assert health["health_status"] == "critical"
        assert health["dimension_health"]["restore"] == "critical"
        assert health["restore_check_configured"] is True
        assert health["latest_restore_check_status"] == "failed"
        assert "Restore check failed: Probe path missing" in health["warnings"]

    def test_get_recent_jobs_normalizes_trigger_state_and_logs(self):
        now = datetime.now(timezone.utc)
        settings_query = MagicMock()
        settings_query.first.return_value = SystemSettings(log_save_policy="all_jobs")
        jobs = [
            SimpleNamespace(
                id=1,
                repository="/srv/backups/full",
                repository_id=None,
                status="completed",
                started_at=now - timedelta(hours=1),
                completed_at=now - timedelta(minutes=30),
                progress=100,
                scheduled_job_id=9,
                backup_plan_run_id=None,
                log_file_path="/tmp/job.log",
                logs="",
                error_message=None,
                archive_name=None,
                archive_pruned_at=None,
                execution_mode="server",
            ),
            SimpleNamespace(
                id=2,
                repository="/srv/backups/manual",
                repository_id=None,
                status="failed",
                started_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2, minutes=5),
                progress=42,
                scheduled_job_id=None,
                backup_plan_run_id=None,
                log_file_path=None,
                logs="borg output",
                error_message="boom",
                archive_name=None,
                archive_pruned_at=None,
                execution_mode="server",
            ),
        ]

        db = MagicMock()
        db.query.side_effect = [settings_query]

        # The recent list comes from the facade helper; this test covers the
        # item shape.
        with patch("app.api.dashboard.recent_backup_jobs", return_value=jobs):
            result = get_recent_jobs(db, limit=2)

        assert [job["id"] for job in result] == [1, 2]
        assert result[0]["triggered_by"] == "schedule"
        assert result[0]["has_logs"] is True
        assert result[1]["triggered_by"] == "manual"
        assert result[1]["error_message"] == "boom"

    def test_get_recent_jobs_applies_log_save_policy(self, test_db):
        settings = test_db.query(SystemSettings).first()
        if settings is None:
            settings = SystemSettings()
            test_db.add(settings)
        settings.log_save_policy = "failed_only"
        now = datetime.now(timezone.utc)
        success_job = seed_job_operation(
            test_db,
            "backup",
            repository="/srv/backups/success",
            status="completed",
            started_at=now,
            completed_at=now,
            progress=100,
            logs="successful log",
        )
        failed_job = seed_job_operation(
            test_db,
            "backup",
            repository="/srv/backups/failed",
            status="failed",
            started_at=now - timedelta(minutes=5),
            completed_at=now - timedelta(minutes=1),
            progress=10,
            error_message="failed",
            logs="failed log",
        )
        test_db.add_all([success_job, failed_job])
        test_db.commit()

        result = get_recent_jobs(test_db, limit=2)

        by_id = {job["id"]: job for job in result}
        assert by_id[success_job.id]["has_logs"] is False
        assert by_id[failed_job.id]["has_logs"] is True

    def test_get_recent_jobs_returns_empty_on_query_error(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("boom")

        assert get_recent_jobs(db) == []

    def test_get_system_metrics_falls_back_when_component_reads_fail(self):
        from app.api.dashboard import CpuSampler, get_system_metrics

        sampler = CpuSampler()
        with (
            patch("app.api.dashboard._cpu_sampler", sampler),
            patch(
                "app.api.dashboard.psutil.cpu_times", side_effect=RuntimeError("cpu")
            ),
        ):
            with patch(
                "app.api.dashboard.psutil.virtual_memory",
                side_effect=RuntimeError("memory"),
            ):
                with patch(
                    "app.api.dashboard.psutil.disk_usage",
                    side_effect=RuntimeError("disk"),
                ):
                    with patch(
                        "app.api.dashboard.psutil.boot_time",
                        side_effect=RuntimeError("uptime"),
                    ):
                        metrics = get_system_metrics()

        assert metrics.cpu_usage == 0.0
        assert metrics.cpu_count == 1
        assert metrics.memory_usage == 0.0
        assert metrics.memory_total == 0
        assert metrics.memory_available == 0
        assert metrics.disk_usage == 0.0
        assert metrics.disk_total == 0
        assert metrics.disk_free == 0
        assert metrics.uptime == 0


@pytest.mark.unit
class TestDashboardStatistics:
    """Test dashboard statistics calculations"""

    def test_storage_statistics(self, test_client: TestClient, admin_headers):
        """Test storage usage statistics"""
        response = test_client.get(
            "/api/dashboard/storage-stats", headers=admin_headers
        )

        assert response.status_code == 404

    def test_backup_success_rate(self, test_client: TestClient, admin_headers):
        """Test backup success rate statistics"""
        response = test_client.get("/api/dashboard/success-rate", headers=admin_headers)

        assert response.status_code == 404

    def test_repository_health_summary(self, test_client: TestClient, admin_headers):
        """Test repository health summary"""
        response = test_client.get(
            "/api/dashboard/repository-health", headers=admin_headers
        )

        assert response.status_code == 404


@pytest.mark.unit
class TestDashboardCharts:
    """Test dashboard chart data endpoints"""

    def test_backup_trends(self, test_client: TestClient, admin_headers):
        """Test getting backup trends over time"""
        response = test_client.get("/api/dashboard/trends", headers=admin_headers)

        assert response.status_code == 404

    def test_storage_growth(self, test_client: TestClient, admin_headers):
        """Test getting storage growth data"""
        response = test_client.get(
            "/api/dashboard/storage-growth", headers=admin_headers
        )

        assert response.status_code == 404

    def test_performance_metrics(self, test_client: TestClient, admin_headers):
        """Test getting performance metrics"""
        response = test_client.get("/api/dashboard/performance", headers=admin_headers)

        assert response.status_code == 404


@pytest.mark.unit
class TestDashboardScheduleAndOverview:
    """Test the live dashboard schedule and overview contracts."""

    def test_dashboard_schedule_without_jobs_returns_null_next_execution(
        self, test_client: TestClient, admin_headers
    ):
        with patch("app.api.dashboard.get_scheduled_jobs", return_value=[]):
            response = test_client.get("/api/dashboard/schedule", headers=admin_headers)

        assert response.status_code == 200
        assert response.json() == {"jobs": [], "next_execution": None}

    def test_dashboard_schedule_uses_scheduled_jobs_contract(
        self, test_client: TestClient, admin_headers
    ):
        job = ScheduledJobInfo(
            id=12,
            name="Weekly maintenance",
            cron_expression="0 3 * * 0",
            repository="/srv/backups/repo",
            enabled=True,
            last_run="2026-04-04T03:00:00+00:00",
            next_run="2026-04-05T03:00:00+00:00",
        )

        with patch("app.api.dashboard.get_scheduled_jobs", return_value=[job]):
            response = test_client.get("/api/dashboard/schedule", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["jobs"][0]["name"] == "Weekly maintenance"
        assert data["next_execution"] is not None

    def test_dashboard_status_returns_500_when_system_metrics_fail(
        self, test_client: TestClient, admin_headers
    ):
        with patch(
            "app.api.dashboard.get_system_metrics", side_effect=RuntimeError("boom")
        ):
            response = test_client.get("/api/dashboard/status", headers=admin_headers)

        assert response.status_code == 500
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.dashboard.failedGetDashboardStatus"
        )

    def test_dashboard_metrics_returns_500_when_psutil_fails(
        self, test_client: TestClient, admin_headers
    ):
        from app.api.dashboard import CpuSampler

        sampler = CpuSampler()
        with (
            patch("app.api.dashboard._cpu_sampler", sampler),
            patch(
                "app.api.dashboard.psutil.cpu_times", side_effect=RuntimeError("boom")
            ),
        ):
            response = test_client.get("/api/dashboard/metrics", headers=admin_headers)

        assert response.status_code == 500
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.dashboard.failedGetMetrics"
        )

    def test_dashboard_overview_aggregates_real_database_state(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        now = datetime.now(timezone.utc)
        full_repo = Repository(
            name="Full Repo",
            path="/srv/backups/full",
            repository_type="local",
            mode="full",
            archive_count=2,
            total_size="1.5 TB",
            last_backup=now - timedelta(days=8),
            last_check=now - timedelta(days=45),
            last_compact=now - timedelta(days=75),
        )
        observe_repo = Repository(
            name="Observe Repo",
            path="/srv/backups/observe",
            repository_type="ssh",
            mode="observe",
            archive_count=5,
            total_size="2 GB",
            last_backup=datetime.utcnow() - timedelta(hours=12),
        )
        test_db.add_all([full_repo, observe_repo])
        test_db.commit()
        test_db.refresh(full_repo)
        test_db.refresh(observe_repo)

        schedule = ScheduledJob(
            name="Nightly Full Repo",
            cron_expression="0 2 * * *",
            repository_id=full_repo.id,
            enabled=True,
            next_run=now + timedelta(hours=2),
        )
        far_schedule = ScheduledJob(
            name="Far Future Repo",
            cron_expression="0 2 * * *",
            repository_id=full_repo.id,
            enabled=True,
            next_run=now + timedelta(hours=30),
        )
        ssh_connection = SSHConnection(
            host="backup.example.com",
            username="borg",
            port=22,
            status="connected",
        )
        test_db.add_all([schedule, far_schedule, ssh_connection])
        test_db.commit()
        test_db.refresh(schedule)
        test_db.refresh(far_schedule)
        test_db.refresh(ssh_connection)

        stale_plan_next_run = now - timedelta(hours=1)
        enabled_plan = BackupPlan(
            name="Z Scheduled Documents",
            enabled=True,
            source_directories='["/srv/data"]',
            schedule_enabled=True,
            cron_expression="0 3 * * *",
            next_run=stale_plan_next_run,
        )
        disabled_plan = BackupPlan(
            name="A Paused Media",
            enabled=False,
            source_directories='["/srv/media"]',
            schedule_enabled=False,
        )
        test_db.add_all([enabled_plan, disabled_plan])
        test_db.commit()
        test_db.refresh(enabled_plan)
        test_db.refresh(disabled_plan)

        test_db.add_all(
            [
                BackupPlanRepository(
                    backup_plan_id=enabled_plan.id,
                    repository_id=full_repo.id,
                    enabled=True,
                    execution_order=1,
                ),
                BackupPlanRepository(
                    backup_plan_id=disabled_plan.id,
                    repository_id=full_repo.id,
                    enabled=True,
                    execution_order=2,
                ),
            ]
        )
        test_db.commit()

        test_db.add_all(
            [
                seed_job_operation(
                    test_db,
                    "backup",
                    repository=full_repo.path,
                    status="completed",
                    started_at=now - timedelta(days=2),
                    completed_at=now - timedelta(days=2, minutes=10),
                    progress=100,
                    scheduled_job_id=schedule.id,
                    # its archive was pruned since: the run still counts
                    archive_pruned_at=now - timedelta(days=1),
                ),
                seed_job_operation(
                    test_db,
                    "backup",
                    repository=full_repo.path,
                    status="failed",
                    started_at=now - timedelta(days=1),
                    completed_at=now - timedelta(days=1, minutes=5),
                    progress=80,
                    error_message="backup failed",
                ),
                seed_job_operation(
                    test_db,
                    "check",
                    repository_id=full_repo.id,
                    repository_path=full_repo.path,
                    status="completed",
                    started_at=now - timedelta(days=3),
                    completed_at=now - timedelta(days=3, minutes=15),
                ),
                seed_job_operation(
                    test_db,
                    "compact",
                    repository_id=full_repo.id,
                    repository_path=full_repo.path,
                    status="completed",
                    started_at=now - timedelta(days=4),
                    completed_at=now - timedelta(days=4, minutes=20),
                ),
                seed_job_operation(
                    test_db,
                    "prune",
                    repository_id=full_repo.id,
                    repository_path=full_repo.path,
                    status="completed",
                    started_at=now - timedelta(days=5),
                    completed_at=now - timedelta(days=5, minutes=5),
                ),
                seed_job_operation(
                    test_db,
                    "restore_check",
                    repository_id=full_repo.id,
                    repository_path=full_repo.path,
                    status="failed",
                    started_at=now - timedelta(hours=1),
                    completed_at=now - timedelta(minutes=55),
                    error_message="Canary manifest not found",
                ),
            ]
        )
        test_db.commit()

        metrics = SystemMetrics(
            cpu_usage=12.5,
            cpu_count=8,
            memory_usage=43.0,
            memory_total=1024,
            memory_available=512,
            disk_usage=55.0,
            disk_total=2048,
            disk_free=1024,
            uptime=123456,
        )

        with patch("app.api.dashboard.get_system_metrics", return_value=metrics):
            response = test_client.get("/api/dashboard/overview", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()

        assert data["summary"] == {
            "total_repositories": 2,
            "local_repositories": 1,
            "ssh_repositories": 1,
            "active_schedules": 2,
            "total_schedules": 2,
            "active_backup_plans": 1,
            "total_backup_plans": 2,
            "active_automations": 3,
            "total_automations": 4,
            "ssh_connections_active": 1,
            "ssh_connections_total": 1,
            "success_rate_30d": 50.0,
            "successful_jobs_30d": 1,
            "failed_jobs_30d": 1,
            "total_jobs_30d": 2,
        }

        assert data["storage"]["total_archives"] == 7
        assert data["storage"]["total_size"] == "1.50 TB"
        repo_health = {item["name"]: item for item in data["repository_health"]}
        assert repo_health["Full Repo"]["health_status"] == "critical"
        assert repo_health["Full Repo"]["schedule_name"] == "Nightly Full Repo"
        assert repo_health["Full Repo"]["backup_plan_count"] == 2
        assert repo_health["Full Repo"]["backup_plan_scheduled_count"] == 1
        assert repo_health["Full Repo"]["backup_plan_names"] == [
            "Z Scheduled Documents",
            "A Paused Media",
        ]
        backup_plan_next_run = datetime.fromisoformat(
            repo_health["Full Repo"]["backup_plan_next_run"]
        )
        assert backup_plan_next_run > now
        assert backup_plan_next_run != stale_plan_next_run
        assert repo_health["Full Repo"]["dimension_health"]["restore"] == "critical"
        assert repo_health["Full Repo"]["latest_restore_check_status"] == "failed"
        assert (
            repo_health["Full Repo"]["latest_restore_check_error"]
            == "Canary manifest not found"
        )
        assert repo_health["Observe Repo"]["mode"] == "observe"
        assert repo_health["Observe Repo"]["dimension_health"] == {
            "backup": "healthy",
            "check": "unknown",
            "compact": "healthy",
            "restore": "unknown",
        }
        assert len(data["repository_health"]) == 2
        # one cell per day and kind, the pruned run still counted
        assert sorted(
            (cell["type"], cell["total"], cell["failed"])
            for cell in data["activity_timeline"]
        ) == [
            ("backup", 1, 0),
            ("backup", 1, 1),
            ("check", 1, 0),
            ("compact", 1, 0),
            ("prune", 1, 0),
            ("restore_check", 1, 1),
        ]
        assert all(
            len(cell["date"]) == 10 and cell["date"][4] == "-"
            for cell in data["activity_timeline"]
        )
        # both failures stand: nothing of their kind completed after them
        assert [
            (item["type"], item["repository"], item["error"])
            for item in data["current_failures"]
        ] == [
            ("restore_check", "Full Repo", "Canary manifest not found"),
            ("backup", "Full Repo", "backup failed"),
        ]
        assert data["current_failures"][1]["message"] == "Backup failed"
        assert data["current_failures"][1]["status"] == "failed"
        # kept for one release, for an older page on a remote backend: the
        # failures in the feed's shape
        assert data["activity_feed"] == data["current_failures"]
        assert [item["name"] for item in data["upcoming_tasks"]] == [
            "Nightly Full Repo"
        ]
        assert data["upcoming_tasks"][0]["next_run"].startswith(
            schedule.next_run.isoformat()
        )
        assert data["system_metrics"]["cpu_usage"] == 12.5
        assert data["last_updated"].endswith("+00:00")

    def test_dashboard_overview_reports_space_savings(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        from app.database.models import PruneComparison

        repo = Repository(
            name="Savings Repo",
            path="/srv/backups/savings",
            repository_type="local",
            mode="full",
        )
        test_db.add(repo)
        test_db.commit()
        test_db.refresh(repo)
        test_db.add(
            PruneComparison(
                repository_id=repo.id,
                candidate="standard",
                label="Standard",
                retention={"keep_daily": 7},
                kept_count=2,
                deleted_count=1,
                freed_at_least=40,
                archive_count_at=0,
                computed_at=datetime.now(timezone.utc),
            )
        )
        test_db.commit()

        metrics = SystemMetrics(
            cpu_usage=1.0,
            cpu_count=1,
            memory_usage=1.0,
            memory_total=1,
            memory_available=1,
            disk_usage=1.0,
            disk_total=1,
            disk_free=1,
            uptime=1,
        )
        with patch("app.api.dashboard.get_system_metrics", return_value=metrics):
            res = test_client.get("/api/dashboard/overview", headers=admin_headers)
        assert res.status_code == 200
        savings = res.json()["space_savings"]
        assert len(savings) == 1
        assert savings[0]["candidate"] == "standard"
        assert savings[0]["freed_at_least"] == 40
        assert set(savings[0]) >= {
            "repository_id",
            "repository_name",
            "label",
            "retention",
            "computed_at",
            "stale",
        }

    def test_dashboard_overview_reads_maintenance_operations(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        """Check, prune, compact and restore check are `operations` rows; the
        timeline and the restore health signal read them from there."""
        now = datetime.now(timezone.utc)
        repo = Repository(
            name="Ops Repo",
            path="/srv/backups/ops",
            repository_type="local",
            mode="full",
        )
        empty = Repository(
            name="Empty Repo",
            path="/srv/backups/empty",
            repository_type="local",
            mode="full",
            restore_check_cron_expression="0 4 * * *",
        )
        test_db.add_all([repo, empty])
        test_db.commit()

        def operation(kind, *, status, started, error=None):
            return Operation(
                repository_id=repo.id,
                kind=kind,
                category="restore" if kind == "restore_check" else "maintenance",
                status=status,
                trigger="manual",
                priority=0,
                run_id="run-ops",
                created_at=started,
                started_at=started,
                completed_at=started + timedelta(minutes=5),
                error_message=error,
            )

        test_db.add_all(
            [
                operation("check", status="completed", started=now - timedelta(days=1)),
                operation(
                    "compact", status="completed", started=now - timedelta(days=2)
                ),
                operation(
                    "prune",
                    status="failed",
                    started=now - timedelta(days=3),
                    error="prune failed",
                ),
                operation(
                    "restore_check",
                    status="failed",
                    started=now - timedelta(hours=1),
                    error="Canary manifest not found",
                ),
                # newer, but still waiting for a slot (shown as the legacy word
                # "pending"): in the feed, not the latest verdict
                operation(
                    "restore_check", status="queued", started=now - timedelta(minutes=5)
                ),
                # outside the timeline window
                operation(
                    "prune", status="completed", started=now - timedelta(days=20)
                ),
                # the restore check's "run a backup first" verdict, as the
                # facade writes it (spec 6.3)
                Operation(
                    repository_id=empty.id,
                    kind="restore_check",
                    category="restore",
                    status="skipped",
                    skip_reason="needs_backup",
                    trigger="manual",
                    priority=0,
                    run_id="run-empty",
                    created_at=now - timedelta(days=13),
                    started_at=now - timedelta(days=13),
                    completed_at=now - timedelta(days=13) + timedelta(minutes=1),
                    error_message="Run a backup, then run this restore check again",
                ),
                # no repository left to name it after
                Operation(
                    repository_id=None,
                    kind="check",
                    category="maintenance",
                    status="completed",
                    trigger="manual",
                    priority=0,
                    run_id="run-orphan",
                    created_at=now - timedelta(days=6),
                    started_at=now - timedelta(days=6),
                    completed_at=now - timedelta(days=6) + timedelta(minutes=5),
                ),
                # older than the failed restore check, so it is not the verdict
                operation(
                    "restore_check",
                    status="completed",
                    started=now - timedelta(days=2, hours=6),
                ),
            ]
        )
        test_db.commit()

        metrics = SystemMetrics(
            cpu_usage=1.0,
            cpu_count=1,
            memory_usage=1.0,
            memory_total=1,
            memory_available=1,
            disk_usage=1.0,
            disk_total=1,
            disk_free=1,
            uptime=1,
        )
        with patch("app.api.dashboard.get_system_metrics", return_value=metrics):
            response = test_client.get("/api/dashboard/overview", headers=admin_headers)

        assert response.status_code == 200
        data = response.json()
        # every row inside the window counts, the queued and the skipped one
        # too; only a failure counts as failed
        totals = {}
        for cell in data["activity_timeline"]:
            kind_totals = totals.setdefault(cell["type"], [0, 0])
            kind_totals[0] += cell["total"]
            kind_totals[1] += cell["failed"]
        assert totals == {
            "check": [2, 0],
            "compact": [1, 0],
            "prune": [1, 1],
            "restore_check": [4, 1],
        }
        # the failed prune has no completed prune after it inside the window,
        # the queued restore check does not resolve the failed one, and the
        # "needs backup" verdict is not a failure
        assert [
            (item["type"], item["repository"], item["message"], item["error"])
            for item in data["current_failures"]
        ] == [
            (
                "restore_check",
                "Ops Repo",
                "Restore check failed",
                "Canary manifest not found",
            ),
            ("prune", "Ops Repo", "Prune failed", "prune failed"),
        ]
        health = {item["name"]: item for item in data["repository_health"]}["Ops Repo"]
        # the queued run is the live status, the failed one the verdict
        assert health["latest_restore_check_status"] == "pending"
        assert health["latest_restore_check_error"] == "Canary manifest not found"
        assert health["dimension_health"]["restore"] == "critical"
        assert "Restore check failed: Canary manifest not found" in health["warnings"]
        empty_health = {item["name"]: item for item in data["repository_health"]}[
            "Empty Repo"
        ]
        assert empty_health["latest_restore_check_status"] == "needs_backup"
        assert empty_health["dimension_health"]["restore"] == "warning"
        assert (
            "Run a backup, then run this restore check again"
            in empty_health["warnings"]
        )

    def test_dashboard_overview_uses_configured_backup_health_thresholds(
        self,
        test_client: TestClient,
        admin_headers,
        test_db,
    ):
        now = datetime.now(timezone.utc)
        test_db.add(
            SystemSettings(
                dashboard_backup_warning_days=14,
                dashboard_backup_critical_days=31,
            )
        )
        test_db.add(
            Repository(
                name="Monthly Repo",
                path="/srv/backups/monthly",
                repository_type="local",
                mode="full",
                archive_count=1,
                total_size="1 GB",
                last_backup=now - timedelta(days=20),
                last_check=now - timedelta(hours=1),
                last_compact=now - timedelta(hours=1),
            )
        )
        test_db.commit()

        metrics = SystemMetrics(
            cpu_usage=12.5,
            cpu_count=8,
            memory_usage=43.0,
            memory_total=1024,
            memory_available=512,
            disk_usage=55.0,
            disk_total=2048,
            disk_free=1024,
            uptime=123456,
        )

        with patch("app.api.dashboard.get_system_metrics", return_value=metrics):
            response = test_client.get("/api/dashboard/overview", headers=admin_headers)

        assert response.status_code == 200
        repo_health = response.json()["repository_health"][0]
        assert repo_health["health_status"] == "warning"
        assert repo_health["dimension_health"]["backup"] == "warning"
        assert repo_health["warnings"] == ["Last backup 20 days ago"]


@pytest.mark.unit
def test_repository_size_bytes_prefers_the_stored_number():
    from types import SimpleNamespace

    from app.api.dashboard import repository_size_bytes

    measured = SimpleNamespace(total_size="2.19 GB", total_size_bytes=2_350_000_000)
    assert repository_size_bytes(measured) == 2_350_000_000
    # a row from before the column: the string, rounded to its two decimals
    legacy = SimpleNamespace(total_size="1.00 KB", total_size_bytes=None)
    assert repository_size_bytes(legacy) == 1024
    empty = SimpleNamespace(total_size=None, total_size_bytes=None)
    assert repository_size_bytes(empty) == 0


def _metrics() -> SystemMetrics:
    return SystemMetrics(
        cpu_usage=1.0,
        cpu_count=1,
        memory_usage=1.0,
        memory_total=1,
        memory_available=1,
        disk_usage=1.0,
        disk_total=1,
        disk_free=1,
        uptime=1,
    )


def _overview(test_client: TestClient, admin_headers, **params) -> dict:
    with patch("app.api.dashboard.get_system_metrics", return_value=_metrics()):
        response = test_client.get(
            "/api/dashboard/overview", headers=admin_headers, params=params
        )
    assert response.status_code == 200, response.text
    return response.json()


def _repository(test_db, name: str) -> Repository:
    repository = Repository(
        name=name,
        path=f"/srv/backups/{name.lower()}",
        repository_type="local",
        mode="full",
    )
    test_db.add(repository)
    test_db.commit()
    return repository


@pytest.mark.unit
class TestDashboardOverviewAggregates:
    """The overview reads its window in a fixed number of statements and
    aggregates on the server (#1082)."""

    def test_repository_health_type_follows_connection(
        self, test_client: TestClient, admin_headers, test_db
    ):
        connection = SSHConnection(
            host="storagebox.example", username="backup", port=22
        )
        test_db.add(connection)
        test_db.commit()

        # the v1 create path stores connection_id only; repository_type keeps
        # its "local" default, so the linked connection must decide the type
        via_connection = Repository(
            name="Repo Key",
            path="/home/backup/repo-key",
            repository_type="local",
            connection_id=connection.id,
            mode="full",
        )
        explicit_ssh = Repository(
            name="Key File",
            path="/home/backup/key-file",
            repository_type="ssh",
            connection_id=connection.id,
            mode="full",
        )
        local = Repository(
            name="Local Repo",
            path="/srv/backups/local-repo",
            repository_type="local",
            mode="full",
        )
        test_db.add_all([via_connection, explicit_ssh, local])
        test_db.commit()

        data = _overview(test_client, admin_headers)

        types = {item["name"]: item["type"] for item in data["repository_health"]}
        assert types == {"Repo Key": "ssh", "Key File": "ssh", "Local Repo": "local"}
        assert data["summary"]["ssh_repositories"] == 2
        assert data["summary"]["local_repositories"] == 1

    def test_statement_count_does_not_grow_with_the_operations(
        self, test_client: TestClient, admin_headers, test_db
    ):
        from sqlalchemy import event

        now = datetime.now(timezone.utc)
        repo = _repository(test_db, "Busy")

        def seed(count: int, offset: int) -> None:
            for i in range(count):
                started = now - timedelta(hours=offset + i + 1)
                seed_job_operation(
                    test_db,
                    "backup",
                    repository_id=repo.id,
                    status="failed" if i % 3 == 0 else "completed",
                    started_at=started,
                    completed_at=started + timedelta(minutes=5),
                    error_message="disk full" if i % 3 == 0 else None,
                )
                # rows no repository row knows: their params are read too,
                # in the same fixed number of statements
                test_db.add(
                    Operation(
                        repository_id=None,
                        kind="check",
                        category="maintenance",
                        status="failed" if i % 2 == 0 else "completed",
                        trigger="manual",
                        priority=0,
                        run_id=f"run-orphan-{offset}-{i}",
                        params={"repository_path": f"/gone/{i}"},
                        created_at=started,
                        started_at=started,
                        completed_at=started + timedelta(minutes=1),
                        error_message="gone" if i % 2 == 0 else None,
                    )
                )
                seed_job_operation(
                    test_db,
                    "prune",
                    repository_id=repo.id,
                    repository_path=repo.path,
                    status="completed",
                    started_at=started + timedelta(minutes=10),
                    completed_at=started + timedelta(minutes=12),
                )
            test_db.commit()

        statements: list[str] = []

        def record(orm_execute_state):
            statements.append(str(orm_execute_state.statement))

        # Count on the request's session, not the engine: a background task
        # an earlier test left running opens its sessions on this test's
        # engine, and its statements would land in the count.
        def count_request() -> int:
            statements.clear()
            event.listen(test_db, "do_orm_execute", record)
            try:
                _overview(test_client, admin_headers)
            finally:
                event.remove(test_db, "do_orm_execute", record)
            return len(statements)

        seed(3, 0)
        small = count_request()
        seed(60, 10)
        large = count_request()

        assert small > 0
        assert large == small
        assert small <= 25

    def test_a_later_completed_run_resolves_a_failure(
        self, test_client: TestClient, admin_headers, test_db
    ):
        now = datetime.now(timezone.utc)
        alpha = _repository(test_db, "Alpha")
        beta = _repository(test_db, "Beta")

        def seed(kind, repository, status, hours_ago, error=None):
            started = now - timedelta(hours=hours_ago)
            seed_job_operation(
                test_db,
                kind,
                repository_id=repository.id,
                repository_path=repository.path,
                status=status,
                started_at=started,
                completed_at=started + timedelta(minutes=5),
                error_message=error,
            )

        # resolved: a backup with warnings completed after the failure
        seed("backup", alpha, "failed", 3, "disk full")
        seed("backup", alpha, "completed_with_warnings", 2)
        # not resolved: nothing of its kind ran after it on Alpha
        seed("check", alpha, "failed", 4, "corrupt segment")
        # not resolved: Alpha's later backup does not speak for Beta
        seed("backup", beta, "failed", 1, "unreachable")
        # a queued run is no verdict either
        seed("check", beta, "failed", 5, "still corrupt")
        seed("check", beta, "queued", 0)
        test_db.commit()

        data = _overview(test_client, admin_headers)

        assert [
            (item["type"], item["repository"], item["error"])
            for item in data["current_failures"]
        ] == [
            ("backup", "Beta", "unreachable"),
            ("check", "Alpha", "corrupt segment"),
            ("check", "Beta", "still corrupt"),
        ]
        assert all(item["status"] == "failed" for item in data["current_failures"])
        # the resolved failure is still counted where it happened
        backups = {
            (cell["date"], cell["total"], cell["failed"])
            for cell in data["activity_timeline"]
            if cell["type"] == "backup"
        }
        assert sum(total for _, total, _ in backups) == 3
        assert sum(failed for _, _, failed in backups) == 2

    def test_unresolved_dispatch_failures_join_recent_failures(
        self, test_client: TestClient, admin_headers, test_db
    ):
        now = datetime.now(timezone.utc)
        other = _repository(test_db, "Other")
        settled = BackupPlan(
            name="Settled plan",
            enabled=True,
            source_directories='["/srv/settled"]',
        )
        open_plan = BackupPlan(
            name="Open plan",
            enabled=True,
            source_directories='["/srv/open"]',
        )
        test_db.add_all([settled, open_plan])
        test_db.commit()

        def failed_dispatch(plan, hours_ago):
            started = now - timedelta(hours=hours_ago)
            test_db.add(
                BackupPlanRun(
                    backup_plan_id=plan.id,
                    trigger="schedule",
                    status="failed",
                    error_message="Backup plan has no enabled repositories",
                    started_at=started,
                    completed_at=started,
                    created_at=started,
                )
            )

        failed_dispatch(settled, 5)
        test_db.add(
            BackupPlanRun(
                backup_plan_id=settled.id,
                trigger="schedule",
                status="completed",
                started_at=now - timedelta(hours=4),
                completed_at=now - timedelta(hours=4),
                created_at=now - timedelta(hours=4),
            )
        )
        failed_dispatch(open_plan, 3)
        failed_dispatch(open_plan, 2)
        seed_job_operation(
            test_db,
            "backup",
            repository_id=other.id,
            repository_path=other.path,
            status="failed",
            started_at=now - timedelta(hours=1),
            completed_at=now - timedelta(minutes=50),
            error_message="backup failed",
        )
        test_db.commit()

        data = _overview(test_client, admin_headers)

        assert [
            (item["type"], item["repository"], item["error"], item["message"])
            for item in data["current_failures"]
        ] == [
            ("backup", "Other", "backup failed", "Backup failed"),
            (
                "backup_plan_run",
                "Open plan",
                "Backup plan has no enabled repositories",
                "Backup plan failed",
            ),
            (
                "backup_plan_run",
                "Open plan",
                "Backup plan has no enabled repositories",
                "Backup plan failed",
            ),
        ]
        assert data["activity_feed"] == data["current_failures"]

    def test_unresolved_dispatch_failure_ignores_operations_the_feed_hides(
        self, test_db
    ):
        from app.api.dashboard import unresolved_dispatch_failures

        now = datetime.utcnow().replace(microsecond=0)
        since = now - timedelta(days=14)
        repo = _repository(test_db, "Linked")

        def plan(name):
            row = BackupPlan(
                name=name,
                enabled=True,
                source_directories='["/srv/data"]',
            )
            test_db.add(row)
            test_db.flush()
            return row

        def failed_run(owner, hours_ago):
            started = now - timedelta(hours=hours_ago)
            run = BackupPlanRun(
                backup_plan_id=owner.id,
                trigger="schedule",
                status="failed",
                error_message="Backup plan has no enabled repositories",
                started_at=started,
                completed_at=started,
                created_at=started,
            )
            test_db.add(run)
            test_db.flush()
            return run

        def failed_operation(kind, run, started):
            test_db.add(
                Operation(
                    repository_id=repo.id,
                    kind=kind,
                    category="index" if kind == "archive_sync" else "backup",
                    status="failed",
                    trigger="plan",
                    priority=0,
                    run_id=f"{kind}-{run.id}",
                    backup_plan_run_id=run.id,
                    created_at=started,
                    started_at=started,
                    completed_at=started,
                    error_message=f"{kind} failed",
                )
            )

        follow_up = failed_run(plan("Follow-up only"), 3)
        failed_operation("archive_sync", follow_up, follow_up.started_at)
        stale = failed_run(plan("Stale operation"), 2)
        failed_operation("backup", stale, now - timedelta(days=20))
        covered = failed_run(plan("Covered by the feed"), 1)
        failed_operation("backup", covered, covered.started_at)
        test_db.commit()

        failures = unresolved_dispatch_failures(test_db, since, now)

        assert {item["repository"] for item in failures} == {
            "Follow-up only",
            "Stale operation",
        }
        assert all(item["type"] == "backup_plan_run" for item in failures)
        assert all(item["status"] == "failed" for item in failures)
        assert all(
            item["error"] == "Backup plan has no enabled repositories"
            for item in failures
        )

    def test_a_run_dated_after_now_is_in_neither_panel(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """The window ends now: a run whose start lies ahead of the server
        clock (a skewed clock) is neither listed as a failure, nor counted
        in the timeline, nor taken as the run that resolves one (#1088). The
        server clock stands at noon, so a run an hour ahead falls on the
        same calendar day."""
        now = datetime.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)

        class ServerClock(datetime):
            @classmethod
            def utcnow(cls):
                return now

        alpha = _repository(test_db, "Alpha")
        beta = _repository(test_db, "Beta")

        def seed(repository, status, hours, error=None):
            started = now + timedelta(hours=hours)
            seed_job_operation(
                test_db,
                "backup",
                repository_id=repository.id,
                repository_path=repository.path,
                status=status,
                started_at=started,
                completed_at=started + timedelta(minutes=5),
                error_message=error,
            )

        seed(alpha, "failed", -3, "disk full")
        seed(alpha, "completed", 1)
        seed(beta, "failed", 1, "clock ahead")
        future = now + timedelta(hours=48)
        test_db.add(
            Operation(
                repository_id=None,
                kind="check",
                category="maintenance",
                status="failed",
                trigger="manual",
                priority=0,
                run_id="run-orphan-future",
                params={"repository_path": "/gone/future"},
                created_at=future,
                started_at=future,
                completed_at=future + timedelta(minutes=1),
                error_message="clock ahead",
            )
        )
        test_db.commit()

        with patch("app.api.dashboard.datetime", ServerClock):
            data = _overview(test_client, admin_headers)

        assert [
            (item["type"], item["repository"], item["error"])
            for item in data["current_failures"]
        ] == [("backup", "Alpha", "disk full")]
        assert [
            (cell["total"], cell["failed"]) for cell in data["activity_timeline"]
        ] == [(1, 1)]

    def test_timeline_days_follow_the_viewer_time_zone(
        self, test_client: TestClient, admin_headers, test_db
    ):
        from zoneinfo import ZoneInfo

        now = datetime.now(timezone.utc)
        repo = _repository(test_db, "Nightly")
        # last night, half an hour before UTC midnight: the same run is
        # "yesterday" in UTC and "today" in a zone nine hours ahead
        started = (now - timedelta(days=1)).replace(
            hour=23, minute=30, second=0, microsecond=0
        )
        seed_job_operation(
            test_db,
            "backup",
            repository_id=repo.id,
            status="completed",
            started_at=started,
            completed_at=started + timedelta(minutes=5),
        )
        test_db.commit()

        tokyo = _overview(test_client, admin_headers, timezone="Asia/Tokyo")
        utc = _overview(test_client, admin_headers)
        unknown = _overview(test_client, admin_headers, timezone="Mars/Olympus")
        # a key naming a directory of the zone database, not a zone
        directory = _overview(test_client, admin_headers, timezone="America")

        assert [cell["date"] for cell in tokyo["activity_timeline"]] == [
            started.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()
        ]
        assert [cell["date"] for cell in utc["activity_timeline"]] == [
            started.date().isoformat()
        ]
        assert unknown["activity_timeline"] == utc["activity_timeline"]
        assert directory["activity_timeline"] == utc["activity_timeline"]

    def test_success_rate_and_trend_weeks_are_counted_in_the_database(
        self, test_client: TestClient, admin_headers, test_db
    ):
        now = datetime.now(timezone.utc)
        repo = _repository(test_db, "Trend")

        def seed(status, days_ago, hours_ago=0):
            started = now - timedelta(days=days_ago, hours=hours_ago)
            seed_job_operation(
                test_db,
                "backup",
                repository_id=repo.id,
                status=status,
                started_at=started,
                completed_at=started + timedelta(minutes=5),
            )

        seed("completed", 3)  # week 4 (the last seven days)
        seed("failed", 3, 2)  # week 4
        seed("completed", 10)  # week 3
        seed("completed", 25)  # week 1
        seed("failed", 29)  # inside 30 days, outside the four weeks
        seed("running", 1)  # not terminal: no part of the rate
        seed("completed", 40)  # outside the window
        test_db.commit()

        data = _overview(test_client, admin_headers)

        assert data["summary"]["successful_jobs_30d"] == 3
        assert data["summary"]["failed_jobs_30d"] == 2
        assert data["summary"]["total_jobs_30d"] == 5
        assert data["summary"]["success_rate_30d"] == 60.0
        assert data["backup_trends"] == [
            {
                "week": "Week 1",
                "success_rate": 100.0,
                "successful": 1,
                "failed": 0,
                "total": 1,
            },
            {
                "week": "Week 2",
                "success_rate": 0,
                "successful": 0,
                "failed": 0,
                "total": 0,
            },
            {
                "week": "Week 3",
                "success_rate": 100.0,
                "successful": 1,
                "failed": 0,
                "total": 1,
            },
            # the running backup is in the week's total, as it always was
            {
                "week": "Week 4",
                "success_rate": 33.3,
                "successful": 1,
                "failed": 1,
                "total": 3,
            },
        ]

    def test_a_row_without_a_repository_id_is_named_from_its_params(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """A row written before operations carried a repository id names its
        repository in `params`, as the facades read it; the failure list
        resolves and names it the same way."""
        now = datetime.now(timezone.utc)
        repo = _repository(test_db, "Named")

        def row(kind, status, hours_ago, params, error=None):
            started = now - timedelta(hours=hours_ago)
            return Operation(
                repository_id=None,
                kind=kind,
                category="backup" if kind == "backup" else "maintenance",
                status=status,
                trigger="manual",
                priority=0,
                run_id=f"run-{kind}-{hours_ago}",
                params=params,
                created_at=started,
                started_at=started,
                completed_at=started + timedelta(minutes=5),
                error_message=error,
            )

        test_db.add_all(
            [
                # a failed prune named by the captured path, resolved by a
                # later prune that captured the same path
                row("prune", "failed", 6, {"repository_path": repo.path}, "old"),
                row("prune", "completed", 5, {"repository_path": repo.path + "/"}),
                # a failed check on that path with nothing after it
                row("check", "failed", 4, {"repository_path": repo.path}, "bad"),
                # a backup of a repository no row knows: the path's last segment
                row("backup", "failed", 3, {"repository": "/mnt/orphan/"}, "gone"),
                row("backup", "completed", 2, {"repository": "/mnt/other"}),
                # two rows nothing can tell apart: the later success does not
                # speak for the failure
                row("check", "failed", 8, {}, "lost"),
                row("check", "completed", 7, {}),
                # a failure that captured the path, resolved by a run that
                # carries the repository's id
                row("compact", "failed", 10, {"repository_path": repo.path}, "x"),
            ]
        )
        seed_job_operation(
            test_db,
            "compact",
            repository_id=repo.id,
            repository_path=repo.path,
            status="completed",
            started_at=now - timedelta(hours=9),
            completed_at=now - timedelta(hours=9, minutes=-5),
        )
        test_db.commit()

        data = _overview(test_client, admin_headers)

        assert [
            (item["type"], item["repository"], item["error"])
            for item in data["current_failures"]
        ] == [
            ("backup", "orphan", "gone"),
            ("check", "Named", "bad"),
            ("check", "Unknown", "lost"),
        ]

    def test_rows_of_a_deleted_repository_match_by_id_and_keep_the_path_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Where foreign keys were not enforced (older SQLite installs), a
        deleted repository left its operations behind: the failure is named
        by the path a row captured, and a later run with the same id
        resolves it whatever it captured."""
        now = datetime.now(timezone.utc)

        def row(kind, status, hours_ago, params, error=None):
            started = now - timedelta(hours=hours_ago)
            return Operation(
                repository_id=999,
                kind=kind,
                category="maintenance",
                status=status,
                trigger="manual",
                priority=0,
                run_id=f"run-{kind}-{hours_ago}",
                params=params,
                created_at=started,
                started_at=started,
                completed_at=started + timedelta(minutes=5),
                error_message=error,
            )

        # The dangling rows are the thing under test, so foreign keys come
        # off for the seed, on a connection of its own, and back on after it.
        # The pragma has to run outside a transaction.
        with test_db.get_bind().connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            with Session(bind=connection) as seed:
                seed.add_all(
                    [
                        row(
                            "check", "failed", 6, {"repository_path": "/gone/x"}, "old"
                        ),
                        row("check", "completed", 5, {}),
                        row(
                            "prune", "failed", 4, {"repository_path": "/gone/x/"}, "bad"
                        ),
                    ]
                )
                seed.flush()
            connection.commit()
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")

        data = _overview(test_client, admin_headers)

        assert [
            (item["type"], item["repository"], item["error"])
            for item in data["current_failures"]
        ] == [("prune", "x", "bad")]


@pytest.mark.unit
class TestCpuSampler:
    Times = __import__("collections").namedtuple("Times", "user system idle iowait")

    def test_load_is_the_busy_share_between_two_snapshots(self):
        from app.api.dashboard import CpuSampler

        # busy 15 of 100, then busy 50 of 160: 35 busy of 60 elapsed
        snapshots = [self.Times(10, 5, 85, 0), self.Times(40, 10, 100, 10)]
        with patch("app.api.dashboard.psutil.cpu_times", side_effect=snapshots):
            sampler = CpuSampler()
            with patch("app.api.dashboard.time.monotonic", return_value=100.0):
                assert sampler.read() == 58.3

    def test_one_reading_is_shared_within_the_window(self):
        from app.api.dashboard import CpuSampler

        snapshots = [
            self.Times(10, 5, 85, 0),
            self.Times(40, 10, 100, 10),
            self.Times(40, 10, 160, 10),
        ]
        clock = iter([100.0, 100.5, 101.9, 103.0])
        with (
            patch(
                "app.api.dashboard.psutil.cpu_times", side_effect=snapshots
            ) as cpu_times,
            patch("app.api.dashboard.time.monotonic", side_effect=clock),
        ):
            sampler = CpuSampler()
            assert sampler.read() == 58.3
            assert sampler.read() == 58.3
            assert sampler.read() == 58.3
            # the window has passed: the idle stretch since the last snapshot
            assert sampler.read() == 0.0
        assert cpu_times.call_count == 3

    def test_get_system_metrics_reads_the_sampler(self):
        from app.api.dashboard import get_system_metrics

        with patch("app.api.dashboard._cpu_sampler") as sampler:
            sampler.read.return_value = 42.0
            assert get_system_metrics().cpu_usage == 42.0


def test_authorization_overview_scopes_repository_data(
    test_client, test_db, test_user, auth_headers, admin_headers
):
    from app.database.models import UserRepositoryPermission

    visible = Repository(name="visible", path="/visible", archive_count=2)
    hidden = Repository(name="hidden-secret", path="/hidden-secret", archive_count=13)
    test_db.add_all([visible, hidden])
    test_db.flush()
    test_user.all_repositories_role = None
    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=visible.id, role="viewer"
        )
    )
    test_db.commit()
    response = test_client.get("/api/dashboard/overview", headers=auth_headers)
    assert response.status_code == 200
    assert "hidden-secret" not in response.text
    assert "visible" in response.text
    assert (
        "hidden-secret"
        in test_client.get("/api/dashboard/overview", headers=admin_headers).text
    )


def test_authorization_status_scopes_jobs_before_limit(
    test_client, test_db, test_user, auth_headers, admin_headers
):
    from app.database.models import UserRepositoryPermission

    visible = Repository(name="visible-status", path="/visible-status")
    hidden = Repository(name="hidden-status", path="/hidden-status")
    test_db.add_all([visible, hidden])
    test_db.flush()
    test_user.all_repositories_role = None
    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=visible.id, role="viewer"
        )
    )
    now = datetime.utcnow()
    seed_job_operation(
        test_db,
        "backup",
        repository_id=visible.id,
        repository=visible.path,
        status="failed",
        started_at=now - timedelta(hours=2),
        error_message="visible-error",
    )
    seed_job_operation(
        test_db,
        "backup",
        repository_id=None,
        params={"repository": "/system-row"},
        status="failed",
        started_at=now - timedelta(hours=1),
        error_message="system-error",
    )
    for index in range(12):
        seed_job_operation(
            test_db,
            "backup",
            repository_id=hidden.id,
            repository=hidden.path,
            status="failed",
            started_at=now - timedelta(minutes=index),
            error_message="hidden-error",
        )
    test_db.commit()
    response = test_client.get("/api/dashboard/status", headers=auth_headers)
    assert response.status_code == 200
    assert {job["error_message"] for job in response.json()["recent_jobs"]} == {
        "visible-error",
        "system-error",
    }
    assert (
        "hidden-error"
        in test_client.get("/api/dashboard/status", headers=admin_headers).text
    )
    overview = test_client.get("/api/dashboard/overview", headers=auth_headers)
    assert overview.status_code == 200
    assert "hidden-error" not in overview.text
    assert overview.json()["summary"]["failed_jobs_30d"] == 2


def test_authorization_overview_hides_mixed_automations_keeps_system_rows(
    test_client, test_db, test_user, auth_headers, admin_headers
):
    from app.database.models import UserRepositoryPermission, ScheduledJobRepository

    visible = Repository(
        name="allowed-automation-repo", path="/allowed-automation-repo", archive_count=2
    )
    hidden = Repository(
        name="secret-automation-repo", path="/secret-automation-repo", archive_count=19
    )
    test_db.add_all([visible, hidden])
    test_db.flush()
    test_user.all_repositories_role = None
    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=visible.id, role="viewer"
        )
    )
    schedules = [
        ScheduledJob(
            name=name,
            enabled=True,
            cron_expression="0 * * * *",
            next_run=datetime.utcnow() + timedelta(minutes=30),
        )
        for name in [
            "visible-schedule",
            "secret-schedule",
            "mixed-secret-schedule",
            "system-schedule",
        ]
    ]
    plans = [
        BackupPlan(name=name, enabled=True, source_directories='["/data"]')
        for name in ["visible-plan", "secret-plan", "mixed-secret-plan", "system-plan"]
    ]
    test_db.add_all(schedules + plans)
    test_db.flush()
    for index, repo_ids in enumerate(
        [[visible.id], [hidden.id], [visible.id, hidden.id]]
    ):
        for repo_id in repo_ids:
            test_db.add(
                ScheduledJobRepository(
                    scheduled_job_id=schedules[index].id,
                    repository_id=repo_id,
                    execution_order=repo_id,
                )
            )
            test_db.add(
                BackupPlanRepository(
                    backup_plan_id=plans[index].id,
                    repository_id=repo_id,
                    enabled=True,
                    execution_order=repo_id,
                )
            )
    test_db.commit()
    response = test_client.get("/api/dashboard/overview", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert "secret" not in response.text
    assert data["summary"]["total_repositories"] == 1
    assert data["summary"]["total_schedules"] == 2
    assert data["summary"]["active_schedules"] == 2
    assert data["summary"]["total_backup_plans"] == 2
    assert data["summary"]["active_backup_plans"] == 2
    assert data["storage"]["total_archives"] == 2
    assert {row["name"] for row in data["upcoming_tasks"]} == {
        "visible-schedule",
        "system-schedule",
    }
    assert {row["id"] for row in data["repository_health"]} == {visible.id}
    admin = test_client.get("/api/dashboard/overview", headers=admin_headers).json()
    assert admin["summary"]["total_schedules"] == 4
    assert admin["summary"]["total_backup_plans"] == 4
    assert admin["storage"]["total_archives"] == 21


@pytest.mark.parametrize(
    "repository_access, expected_viewer_errors",
    [
        ("hidden", set()),
        ("mixed", set()),
        ("visible", {"dispatch-failure-sentinel"}),
    ],
)
def test_authorization_dispatch_failures_require_complete_plan_visibility(
    test_client,
    test_db,
    test_user,
    auth_headers,
    admin_headers,
    repository_access,
    expected_viewer_errors,
):
    """A plan failure must not disclose a hidden or partly hidden plan."""
    from app.database.models import UserRepositoryPermission

    visible = Repository(name="dispatch-visible", path="/dispatch-visible")
    hidden = Repository(name="dispatch-hidden", path="/dispatch-hidden")
    plan = BackupPlan(name="dispatch-plan", source_directories='["/data"]')
    test_db.add_all([visible, hidden, plan])
    test_db.flush()
    test_user.all_repositories_role = None
    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=visible.id, role="viewer"
        )
    )
    repositories = {
        "hidden": [hidden],
        "mixed": [visible, hidden],
        "visible": [visible],
    }[repository_access]
    for index, repository in enumerate(repositories):
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id,
                repository_id=repository.id,
                enabled=True,
                execution_order=index,
            )
        )
    test_db.add(
        BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="scheduled",
            status="failed",
            started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            error_message="dispatch-failure-sentinel",
        )
    )
    test_db.commit()

    viewer = test_client.get("/api/dashboard/overview", headers=auth_headers)
    assert viewer.status_code == 200
    assert {row["error"] for row in viewer.json()["current_failures"]} == (
        expected_viewer_errors
    )
    admin = test_client.get("/api/dashboard/overview", headers=admin_headers)
    assert admin.status_code == 200
    assert {row["error"] for row in admin.json()["current_failures"]} == {
        "dispatch-failure-sentinel"
    }


def test_authorization_overview_scopes_failed_plan_dispatches(
    test_client, test_db, test_user, auth_headers, admin_headers
):
    from app.database.models import UserRepositoryPermission

    visible = Repository(name="dispatch-visible", path="/dispatch-visible")
    hidden = Repository(name="dispatch-hidden", path="/dispatch-hidden")
    test_db.add_all([visible, hidden])
    test_db.flush()
    test_user.all_repositories_role = None
    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=visible.id, role="viewer"
        )
    )
    plans = {
        name: BackupPlan(name=name, enabled=True, source_directories='["/data"]')
        for name in ["visible-dispatch", "secret-dispatch", "mixed-secret-dispatch"]
    }
    test_db.add_all(plans.values())
    test_db.flush()
    for plan, repo_ids in [
        (plans["visible-dispatch"], [visible.id]),
        (plans["secret-dispatch"], [hidden.id]),
        (plans["mixed-secret-dispatch"], [visible.id, hidden.id]),
    ]:
        for repo_id in repo_ids:
            test_db.add(
                BackupPlanRepository(
                    backup_plan_id=plan.id,
                    repository_id=repo_id,
                    enabled=True,
                    execution_order=repo_id,
                )
            )
    now = datetime.now(timezone.utc)
    for index, plan in enumerate(plans.values()):
        started = now - timedelta(hours=index + 1)
        test_db.add(
            BackupPlanRun(
                backup_plan_id=plan.id,
                trigger="schedule",
                status="failed",
                error_message=f"{plan.name} refused",
                started_at=started,
                completed_at=started,
                created_at=started,
            )
        )
    test_db.commit()

    response = test_client.get("/api/dashboard/overview", headers=auth_headers)
    assert response.status_code == 200
    assert "secret" not in response.text
    assert [
        item["repository"]
        for item in response.json()["current_failures"]
        if item["type"] == "backup_plan_run"
    ] == ["visible-dispatch"]
    admin = test_client.get("/api/dashboard/overview", headers=admin_headers).json()
    assert {
        item["repository"]
        for item in admin["current_failures"]
        if item["type"] == "backup_plan_run"
    } == set(plans)
