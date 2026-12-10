import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from types import SimpleNamespace
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from app.config import settings
from app.database.models import (
    AgentMachine,
    BackupPlan,
    BackupPlanRepository,
    BackupPlanRun,
    BackupPlanRunRepository,
    BackupPlanScript,
    LicensingState,
    Operation,
    OperationBackupDetails,
    Repository,
    Script,
    ScriptExecution,
    ScheduledJob,
    ScheduledJobRepository,
    SSHConnection,
    SystemSettings,
    UserRepositoryPermission,
)
from app.core.borg_router import BorgRouter
from app.core.security import get_password_hash
from app.services.backup_plan_execution_service import backup_plan_execution_service
from app.services.notification_service import notification_service
from app.services.this_machine import APP_STATE_EXCLUDES
from app.services.operations.backup_facade import (
    SERVICE_PARAMS,
    BackupJobFacade,
    resolve_backup_job,
)


def _locked_database() -> OperationalError:
    """The error SQLAlchemy raises for a locked SQLite database."""
    return OperationalError("SELECT operations.id", {}, Exception("database is locked"))


def _plan_backup_seam(fake_execute_backup):
    """Phase 8: the plan runner enqueues a backup operation and waits for the
    runner instead of calling `execute_backup` itself. These tests keep their
    fakes; this hands one the operation id, the repository path, and the
    inputs that used to arrive as keyword arguments and now live in the
    operation's params."""

    async def _wait(db, operation_id, **_ignored):
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        # The runner gives the backup its slot and the executor enters the
        # plan's pre-backup gate before anything else runs.
        if operation.backup_plan_run_id is not None:
            from app.services.backup_plan_execution_service import (
                backup_plan_execution_service,
            )

            operation.status = "running"
            operation.started_at = datetime.utcnow()
            db.commit()
            run_id = operation.backup_plan_run_id
            verdict = await backup_plan_execution_service.enter_backup_slot(run_id)
            if backup_plan_execution_service._is_run_cancelled(run_id):
                # the runner's cancel flag, raised by `cancel_run`
                verdict = SimpleNamespace(status="cancelled", message=None)
            if verdict.status is not None:
                db.expire_all()
                operation = db.get(Operation, operation_id)
                operation.status = verdict.status
                operation.error_message = verdict.message
                operation.completed_at = datetime.utcnow()
                db.commit()
                return verdict.status
        # `create_backup_operation` drops None so a service default is not
        # shadowed; the fakes were written against `execute_backup`, which
        # received every keyword, so fill the gaps back in.
        stored = operation.params or {}
        params = {key: stored.get(key) for key in SERVICE_PARAMS}
        params.update(
            {key: value for key, value in stored.items() if key != "executor"}
        )
        await fake_execute_backup(operation_id, repository.path, db, **params)
        db.expire_all()
        return db.get(Operation, operation_id).status

    return _wait


async def _unexpected_backup(job_id, *args, **kwargs):
    raise AssertionError(f"backup {job_id} was not expected to start")


@pytest.fixture(autouse=True)
def _plan_backups_get_a_slot():
    """No runner runs here: a plan backup a test does not fake would wait
    for one forever. This one gets its slot at once, so the plan's
    pre-backup scripts run, and fails the test if the backup itself starts."""
    with patch(
        "app.services.operations.backup_facade.wait_for_backup_operation",
        new=_plan_backup_seam(_unexpected_backup),
    ):
        yield


from app.services.schedule_availability import AvailabilityDecision
from tests.utils.operations import seed_job_operation


def _json_snapshot(value):
    if isinstance(value, dict):
        return value
    return json.loads(value)


def _create_repo(test_db, name: str, path: str, **kwargs) -> Repository:
    repo = Repository(
        name=name,
        path=path,
        encryption="none",
        repository_type="local",
        mode="full",
        **kwargs,
    )
    test_db.add(repo)
    test_db.commit()
    test_db.refresh(repo)
    return repo


def _create_ssh_connection(test_db, **kwargs) -> SSHConnection:
    connection = SSHConnection(
        host=kwargs.pop("host", "remote.example"),
        username=kwargs.pop("username", "tester"),
        port=kwargs.pop("port", 22),
        status=kwargs.pop("status", "connected"),
        **kwargs,
    )
    test_db.add(connection)
    test_db.commit()
    test_db.refresh(connection)
    return connection


def _create_script(test_db, name: str, **kwargs) -> Script:
    script = Script(
        name=name,
        file_path=kwargs.pop(
            "file_path", f"library/{name.lower().replace(' ', '-')}.sh"
        ),
        category=kwargs.pop("category", "custom"),
        timeout=kwargs.pop("timeout", 300),
        run_on=kwargs.pop("run_on", "always"),
        parameters=kwargs.pop("parameters", None),
        **kwargs,
    )
    test_db.add(script)
    test_db.commit()
    test_db.refresh(script)
    return script


def _set_log_save_policy(test_db, policy: str) -> None:
    settings_row = test_db.query(SystemSettings).first()
    if settings_row is None:
        settings_row = SystemSettings()
        test_db.add(settings_row)
    settings_row.log_save_policy = policy
    test_db.commit()


def _set_plan(test_db, plan: str) -> None:
    state = test_db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="test-instance-backup-plans")
        test_db.add(state)
    state.plan = plan
    state.status = "active"
    test_db.commit()


def _payload(repo_ids: list[int], **overrides):
    payload = {
        "name": "Nightly project plan",
        "description": "Main project backup",
        "enabled": True,
        "source_type": "local",
        "source_ssh_connection_id": None,
        "source_directories": ["/srv/project"],
        "exclude_patterns": ["*.tmp"],
        "archive_name_template": "{plan_name}-{repo_name}-{now}",
        "compression": "lz4",
        "custom_flags": None,
        "upload_ratelimit_kib": None,
        "repository_run_mode": "series",
        "max_parallel_repositories": 1,
        "failure_behavior": "continue",
        "schedule_enabled": False,
        "cron_expression": None,
        "timezone": "UTC",
        "run_repository_scripts": False,
        "run_prune_after": False,
        "run_compact_after": False,
        "run_check_after": False,
        "check_max_duration": 3600,
        "check_extra_flags": None,
        "prune_keep_hourly": 0,
        "prune_keep_daily": 7,
        "prune_keep_weekly": 4,
        "prune_keep_monthly": 6,
        "prune_keep_quarterly": 0,
        "prune_keep_yearly": 1,
        "repositories": [
            {
                "repository_id": repo_id,
                "enabled": True,
                "execution_order": index + 1,
                "compression_source": "plan",
                "compression_override": None,
                "custom_flags_override": None,
                "upload_ratelimit_kib_override": None,
                "failure_behavior_override": None,
            }
            for index, repo_id in enumerate(repo_ids)
        ],
    }
    payload.update(overrides)
    return payload


def _create_execution_plan(test_db, repos: list[Repository], **overrides):
    plan_values = {
        "name": "Plan execution",
        "enabled": True,
        "source_type": "local",
        "source_directories": json.dumps(["/srv/project"]),
        "exclude_patterns": json.dumps([]),
        "archive_name_template": "{plan_name}-{repo_name}-{now}",
        "compression": "lz4",
        "repository_run_mode": "series",
        "max_parallel_repositories": 1,
        "failure_behavior": "continue",
        "schedule_enabled": False,
        "timezone": "UTC",
        "run_repository_scripts": False,
        "run_prune_after": False,
        "run_compact_after": False,
        "run_check_after": False,
        "check_max_duration": 3600,
        "check_extra_flags": None,
        "prune_keep_hourly": 0,
        "prune_keep_daily": 7,
        "prune_keep_weekly": 4,
        "prune_keep_monthly": 6,
        "prune_keep_quarterly": 0,
        "prune_keep_yearly": 1,
        "created_at": datetime.utcnow(),
    }
    plan_values.update(overrides)
    plan = BackupPlan(**plan_values)
    test_db.add(plan)
    test_db.flush()
    for index, repo in enumerate(repos):
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id,
                repository_id=repo.id,
                enabled=True,
                execution_order=index + 1,
                created_at=datetime.utcnow(),
            )
        )
    run = BackupPlanRun(
        backup_plan_id=plan.id,
        trigger="manual",
        status="pending",
        created_at=datetime.utcnow(),
    )
    test_db.add(run)
    test_db.flush()
    for repo in repos:
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=repo.id,
                status="pending",
            )
        )
    test_db.commit()
    return plan, run


def _create_scheduled_plan(test_db, repos: list[Repository], **overrides):
    plan_values = {
        "name": "Scheduled plan",
        "enabled": True,
        "source_type": "local",
        "source_directories": json.dumps(["/srv/project"]),
        "exclude_patterns": json.dumps([]),
        "archive_name_template": "{plan_name}-{repo_name}-{now}",
        "compression": "lz4",
        "repository_run_mode": "series",
        "max_parallel_repositories": 1,
        "failure_behavior": "continue",
        "schedule_enabled": True,
        "cron_expression": "0 3 * * *",
        "timezone": "UTC",
        "next_run": datetime(2026, 1, 1, 1, 59),
        "run_repository_scripts": False,
        "run_prune_after": False,
        "run_compact_after": False,
        "run_check_after": False,
        "check_max_duration": 3600,
        "prune_keep_hourly": 0,
        "prune_keep_daily": 7,
        "prune_keep_weekly": 4,
        "prune_keep_monthly": 6,
        "prune_keep_quarterly": 0,
        "prune_keep_yearly": 1,
        "created_at": datetime.utcnow(),
    }
    plan_values.update(overrides)
    plan = BackupPlan(**plan_values)
    test_db.add(plan)
    test_db.flush()
    for index, repo in enumerate(repos):
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id,
                repository_id=repo.id,
                enabled=True,
                execution_order=index + 1,
                created_at=datetime.utcnow(),
            )
        )
    test_db.commit()
    test_db.refresh(plan)
    return plan


@pytest.mark.unit
class TestBackupPlanRoutes:
    def test_crud_single_repository_plan(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                run_check_after=True,
                run_restore_check_after=True,
                prune_scope_to_plan=True,
                check_max_duration=0,
                check_extra_flags=" --verify-data ",
            ),
            headers=admin_headers,
        )

        assert create_response.status_code == 201
        created = create_response.json()
        assert created["run_restore_check_after"] is True
        assert created["prune_scope_to_plan"] is True
        assert created["name"] == "Nightly project plan"
        assert created["source_directories"] == ["/srv/project"]
        assert created["repository_count"] == 1
        assert created["check_extra_flags"] == "--verify-data"
        assert created["repositories"][0]["repository_id"] == repo.id

        # an update that leaves the field out keeps it (an older client)
        omitted = _payload([repo.id])
        omitted.pop("prune_scope_to_plan", None)
        kept = test_client.put(
            f"/api/backup-plans/{created['id']}", json=omitted, headers=admin_headers
        )
        assert kept.status_code == 200
        assert kept.json()["prune_scope_to_plan"] is True

        list_response = test_client.get("/api/backup-plans/", headers=admin_headers)
        assert list_response.status_code == 200
        assert [plan["id"] for plan in list_response.json()["backup_plans"]] == [
            created["id"]
        ]

        update_payload = _payload(
            [repo.id],
            name="Updated project plan",
            run_check_after=True,
            check_max_duration=0,
            check_extra_flags=" --repair --save-space ",
        )
        update_response = test_client.put(
            f"/api/backup-plans/{created['id']}",
            json=update_payload,
            headers=admin_headers,
        )

        assert update_response.status_code == 200
        assert update_response.json()["name"] == "Updated project plan"
        assert update_response.json()["check_extra_flags"] == "--repair --save-space"

        delete_response = test_client.delete(
            f"/api/backup-plans/{created['id']}", headers=admin_headers
        )
        assert delete_response.status_code == 200

        get_response = test_client.get(
            f"/api/backup-plans/{created['id']}", headers=admin_headers
        )
        assert get_response.status_code == 404

    def test_create_plan_with_availability_trigger_persists_policy(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=15,
                min_success_interval_minutes=20 * 60,
                cron_expression="not a valid cron expression",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        created = response.json()
        assert created["schedule_mode"] == "availability"
        assert created["availability_check_interval_minutes"] == 15
        assert created["min_success_interval_minutes"] == 20 * 60
        assert created["cron_expression"] is None
        assert created["next_run"] is not None

    def test_create_plan_rejects_invalid_availability_interval(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=0,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.schedule.invalidAvailabilityInterval"
        )

    def test_create_plan_accepts_monthly_availability_interval(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=30 * 24 * 60,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        assert response.json()["availability_check_interval_minutes"] == 30 * 24 * 60

    def test_create_plan_rejects_availability_interval_over_a_year(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=365 * 24 * 60 + 1,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.schedule.invalidAvailabilityInterval"
        )

    def test_create_plan_persists_upload_ratelimit_schedule_policies(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        policies = [
            {
                "label": " Daytime cap ",
                "start_time": "08:00",
                "end_time": "18:00",
                "upload_ratelimit_kib": 512,
            },
            {
                "label": "Overnight unlimited",
                "start_time": "18:00",
                "end_time": "08:00",
                "upload_ratelimit_kib": None,
            },
        ]

        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                upload_ratelimit_kib=2048,
                upload_ratelimit_schedule_policies=policies,
            ),
            headers=admin_headers,
        )

        assert create_response.status_code == 201
        created = create_response.json()
        assert created["upload_ratelimit_schedule_policies"] == [
            {
                "label": "Daytime cap",
                "start_time": "08:00",
                "end_time": "18:00",
                "upload_ratelimit_kib": 512,
            },
            {
                "label": "Overnight unlimited",
                "start_time": "18:00",
                "end_time": "08:00",
                "upload_ratelimit_kib": None,
            },
        ]

        plan = test_db.query(BackupPlan).filter_by(id=created["id"]).one()
        assert json.loads(plan.upload_ratelimit_schedule_policies) == [
            {
                "label": "Daytime cap",
                "start_time": "08:00",
                "end_time": "18:00",
                "upload_ratelimit_kib": 512,
            },
            {
                "label": "Overnight unlimited",
                "start_time": "18:00",
                "end_time": "08:00",
                "upload_ratelimit_kib": None,
            },
        ]

        detail_response = test_client.get(
            f"/api/backup-plans/{created['id']}",
            headers=admin_headers,
        )

        assert detail_response.status_code == 200
        assert (
            detail_response.json()["upload_ratelimit_schedule_policies"]
            == created["upload_ratelimit_schedule_policies"]
        )

    def test_create_plan_persists_prune_keep_within(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                run_prune_after=True,
                prune_keep_within="1d",
            ),
            headers=admin_headers,
        )

        assert create_response.status_code == 201
        created = create_response.json()
        assert created["prune_keep_within"] == "1d"

        plan = test_db.query(BackupPlan).filter_by(id=created["id"]).one()
        assert plan.prune_keep_within == "1d"

    def test_update_plan_replaces_upload_ratelimit_schedule_policies(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                upload_ratelimit_schedule_policies=[
                    {
                        "label": "Daytime cap",
                        "start_time": "08:00",
                        "end_time": "18:00",
                        "upload_ratelimit_kib": 512,
                    }
                ],
            ),
            headers=admin_headers,
        )
        assert create_response.status_code == 201

        update_response = test_client.put(
            f"/api/backup-plans/{create_response.json()['id']}",
            json=_payload(
                [repo.id],
                name="Updated upload policy plan",
                upload_ratelimit_schedule_policies=[
                    {
                        "label": "Overnight unlimited",
                        "start_time": "18:00",
                        "end_time": "08:00",
                        "upload_ratelimit_kib": None,
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert update_response.status_code == 200
        assert update_response.json()["upload_ratelimit_schedule_policies"] == [
            {
                "label": "Overnight unlimited",
                "start_time": "18:00",
                "end_time": "08:00",
                "upload_ratelimit_kib": None,
            }
        ]

    def test_create_plan_rejects_invalid_upload_ratelimit_policy_time(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                upload_ratelimit_schedule_policies=[
                    {
                        "label": "Invalid time",
                        "start_time": "25:00",
                        "end_time": "18:00",
                        "upload_ratelimit_kib": 512,
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == (
            "backend.errors.backupPlans.invalidUploadLimitPolicy"
        )

    def test_create_plan_rejects_non_positive_upload_ratelimit_policy_cap(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                upload_ratelimit_schedule_policies=[
                    {
                        "label": "Invalid cap",
                        "start_time": "08:00",
                        "end_time": "18:00",
                        "upload_ratelimit_kib": 0,
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == (
            "backend.errors.backupPlans.invalidUploadLimitPolicy"
        )

    def test_list_filters_plans_by_linked_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        primary_repo = _create_repo(test_db, "Primary", "/repos/primary")
        archive_repo = _create_repo(test_db, "Archive", "/repos/archive")

        primary_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([primary_repo.id], name="Primary plan"),
            headers=admin_headers,
        )
        archive_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([archive_repo.id], name="Archive plan"),
            headers=admin_headers,
        )

        assert primary_response.status_code == 201
        assert archive_response.status_code == 201

        list_response = test_client.get(
            f"/api/backup-plans/?repository_id={archive_repo.id}",
            headers=admin_headers,
        )

        assert list_response.status_code == 200
        assert [plan["name"] for plan in list_response.json()["backup_plans"]] == [
            "Archive plan"
        ]

    def test_create_plan_rejects_full_check_flags_with_partial_duration(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                run_check_after=True,
                check_max_duration=3600,
                check_extra_flags=" --repair ",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == (
            "backend.errors.repo.checkFlagsRequireUnlimitedDuration"
        )
        assert response.json()["detail"]["params"]["flags"] == "--repair"

    @pytest.mark.parametrize(
        "field,value",
        [
            ("custom_flags", "--rsh='sh -c id'"),
            ("custom_flags", "--stats; id"),
            ("custom_flags", "--content-from-command -- id"),
            ("custom_flags_override", "--remote-path=/tmp/evil"),
            ("custom_flags_override", "--paths-from-command -- id"),
            ("check_extra_flags", "--verify-data --rsh=id"),
            ("check_extra_flags", "--repair\nid"),
        ],
    )
    def test_create_plan_rejects_disallowed_borg_flags(
        self, test_client: TestClient, admin_headers, test_db, field, value
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        payload = _payload([repo.id], run_check_after=True, check_max_duration=0)
        if field == "custom_flags_override":
            payload["repositories"][0][field] = value
        else:
            payload[field] = value

        response = test_client.post(
            "/api/backup-plans/", json=payload, headers=admin_headers
        )

        assert response.status_code == 422
        assert test_db.query(BackupPlan).count() == 0

    def test_create_plan_defaults_to_repository_scripts_enabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        payload = _payload([repo.id])
        payload.pop("run_repository_scripts")

        response = test_client.post(
            "/api/backup-plans/",
            json=payload,
            headers=admin_headers,
        )

        assert response.status_code == 201
        assert response.json()["run_repository_scripts"] is True

    def test_create_plan_stores_plan_level_scripts(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Source")
        post_script = _create_script(test_db, "Cleanup Source")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                pre_backup_script_id=pre_script.id,
                post_backup_script_id=post_script.id,
                pre_backup_script_parameters={"TARGET": "database"},
                post_backup_script_parameters={"STATUS_FILE": "/tmp/status"},
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["pre_backup_script_id"] == pre_script.id
        assert body["post_backup_script_id"] == post_script.id
        assert body["pre_backup_script_parameters"] == {"TARGET": "database"}
        assert body["post_backup_script_parameters"] == {"STATUS_FILE": "/tmp/status"}

    def test_create_plan_stores_ordered_script_hooks(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(
            test_db,
            "Prepare Source",
            parameters=json.dumps(
                [
                    {
                        "name": "TARGET",
                        "type": "text",
                        "default": "",
                        "description": "Target name",
                        "required": False,
                    }
                ]
            ),
        )
        post_script = _create_script(test_db, "Cleanup Source", run_on="success")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": pre_script.id,
                        "hook_type": "pre-backup",
                        "execution_order": 2,
                        "enabled": True,
                        "continue_on_error": True,
                        "skip_on_failure": False,
                        "parameter_values": {"TARGET": "database"},
                    },
                    {
                        "script_id": post_script.id,
                        "hook_type": "post-backup",
                        "execution_order": 1,
                        "enabled": True,
                        "custom_run_on": "failure",
                    },
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert [
            (hook["hook_type"], hook["script_id"], hook["execution_order"])
            for hook in body["script_hooks"]
        ] == [
            ("pre-backup", pre_script.id, 2),
            ("post-backup", post_script.id, 1),
        ]
        pre_hook = next(
            hook for hook in body["script_hooks"] if hook["script_id"] == pre_script.id
        )
        assert pre_hook["script_name"] == "Prepare Source"
        assert pre_hook["parameter_values"] == {"TARGET": "database"}
        assert pre_hook["continue_on_error"] is True
        post_hook = next(
            hook for hook in body["script_hooks"] if hook["script_id"] == post_script.id
        )
        assert post_hook["custom_run_on"] == "failure"

        plan = test_db.query(BackupPlan).filter(BackupPlan.id == body["id"]).one()
        assert plan.pre_backup_script_id == pre_script.id
        assert plan.post_backup_script_id == post_script.id
        assert (
            test_db.query(BackupPlanScript)
            .filter(BackupPlanScript.backup_plan_id == plan.id)
            .count()
            == 2
        )

    def test_create_plan_stores_agent_script_hook(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # An agent-script hook is stored regardless of the repo executor type;
        # the agent binding is resolved (and enforced) at run time, not save time.
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "agent_script_name": "pre-db-dump.sh",
                        "hook_type": "pre-backup",
                        "execution_order": 1,
                        "enabled": True,
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201, response.text
        body = response.json()
        [hook] = body["script_hooks"]
        assert hook["is_agent_script"] is True
        assert hook["agent_script_name"] == "pre-db-dump.sh"
        assert hook["script_id"] is None
        assert hook["script_name"] == "pre-db-dump.sh"

        plan = test_db.query(BackupPlan).filter(BackupPlan.id == body["id"]).one()
        # Agent hooks never populate the library-only legacy columns.
        assert plan.pre_backup_script_id is None
        stored = (
            test_db.query(BackupPlanScript)
            .filter(BackupPlanScript.backup_plan_id == plan.id)
            .one()
        )
        assert stored.agent_script_name == "pre-db-dump.sh"
        assert stored.script_id is None

    def test_create_plan_rejects_hook_without_any_script(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[{"hook_type": "pre-backup", "execution_order": 1}],
            ),
            headers=admin_headers,
        )
        assert response.status_code == 422

    def test_create_plan_rejects_malformed_agent_script_name(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        for bad in ("../escape", "sub/dir.sh", "x" * 256):
            response = test_client.post(
                "/api/backup-plans/",
                json=_payload(
                    [repo.id],
                    script_hooks=[
                        {
                            "agent_script_name": bad,
                            "hook_type": "pre-backup",
                            "execution_order": 1,
                        }
                    ],
                ),
                headers=admin_headers,
            )
            assert response.status_code == 422, f"{bad!r} should be rejected"

    def test_create_plan_rejects_hook_with_both_scripts(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Lib Script")
        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": script.id,
                        "agent_script_name": "x.sh",
                        "hook_type": "pre-backup",
                        "execution_order": 1,
                    }
                ],
            ),
            headers=admin_headers,
        )
        assert response.status_code == 422

    def test_create_plan_returns_disabled_script_hooks(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Optional Prepare")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": script.id,
                        "hook_type": "pre-backup",
                        "execution_order": 1,
                        "enabled": False,
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert [
            (hook["script_id"], hook["hook_type"], hook["enabled"])
            for hook in body["script_hooks"]
        ] == [(script.id, "pre-backup", False)]

    def test_create_plan_rejects_missing_required_script_hook_parameter(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(
            test_db,
            "Prepare Source",
            parameters=json.dumps(
                [
                    {
                        "name": "TARGET",
                        "type": "text",
                        "default": "",
                        "description": "Target name",
                        "required": True,
                    }
                ]
            ),
        )

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                name="Missing hook parameter plan",
                script_hooks=[
                    {
                        "script_id": script.id,
                        "hook_type": "pre-backup",
                        "execution_order": 1,
                        "enabled": True,
                        "parameter_values": {},
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "Missing required script parameter: TARGET"
        assert (
            test_db.query(BackupPlan)
            .filter(BackupPlan.name == "Missing hook parameter plan")
            .count()
            == 0
        )

    def test_create_plan_keeps_hook_parameters_out_of_legacy_columns(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(
            test_db,
            "Prepare Source",
            parameters=json.dumps(
                [
                    {
                        "name": "TOKEN",
                        "type": "password",
                        "default": "",
                        "description": "Secret token",
                        "required": True,
                    }
                ]
            ),
        )

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": script.id,
                        "hook_type": "pre-backup",
                        "execution_order": 1,
                        "enabled": True,
                        "parameter_values": {"TOKEN": "topsecret"},
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        plan = (
            test_db.query(BackupPlan)
            .filter(BackupPlan.id == response.json()["id"])
            .one()
        )
        assignment = (
            test_db.query(BackupPlanScript)
            .filter(BackupPlanScript.backup_plan_id == plan.id)
            .one()
        )
        assert plan.pre_backup_script_id == script.id
        assert plan.pre_backup_script_parameters is None
        assert assignment.parameter_values is not None
        assert "topsecret" not in json.dumps(assignment.parameter_values)

    def test_legacy_plan_level_scripts_serialize_as_script_hooks(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Source")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                pre_backup_script_id=pre_script.id,
                pre_backup_script_parameters={"TARGET": "database"},
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["script_hooks"] == [
            {
                "id": None,
                "script_id": pre_script.id,
                "script_name": "Prepare Source",
                "script_description": None,
                "hook_type": "pre-backup",
                "execution_order": 1,
                "enabled": True,
                "custom_timeout": None,
                "custom_run_on": None,
                "execution_target": "server",
                "continue_on_error": False,
                "skip_on_failure": False,
                "default_timeout": 300,
                "default_run_on": "always",
                "parameters": [],
                "parameter_values": {"TARGET": "database"},
            }
        ]

    def test_create_plan_rejects_missing_plan_level_script(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo.id], pre_backup_script_id=99999),
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert response.json()["detail"] == {
            "key": "backend.errors.scripts.scriptNotFound"
        }

    def test_create_plan_rejects_missing_script_hook(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": 99999,
                        "hook_type": "pre-backup",
                        "execution_order": 1,
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 404
        assert response.json()["detail"] == {
            "key": "backend.errors.scripts.scriptNotFound"
        }

    def test_run_response_includes_plan_script_executions(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Prepare Source")
        plan, run = _create_execution_plan(test_db, [repo])
        execution = ScriptExecution(
            script_id=script.id,
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            hook_type="pre-backup",
            status="failed",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            execution_time=1.25,
            exit_code=42,
            stdout="hello",
            stderr="boom",
            error_message="failed loudly",
            triggered_by="backup_plan",
        )
        test_db.add(execution)
        test_db.commit()

        response = test_client.get(
            f"/api/backup-plans/runs/{run.id}", headers=admin_headers
        )

        assert response.status_code == 200
        script_executions = response.json()["script_executions"]
        assert len(script_executions) == 1
        row = script_executions[0]
        assert row["id"] == execution.id
        assert row["script_id"] == script.id
        assert row["script_name"] == "Prepare Source"
        assert row["hook_type"] == "pre-backup"
        assert row["status"] == "failed"
        assert row["execution_time"] == 1.25
        assert row["exit_code"] == 42
        assert row["error_message"] == "failed loudly"
        assert row["has_logs"] is True
        assert row["started_at"]
        assert row["completed_at"]
        # A completed/failed hook has no live current line.
        assert row["current_line"] is None

    def test_run_response_exposes_running_agent_hook_current_line(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # A still-running agent hook exposes its latest streamed line so the live
        # run card can ticker it like a borg job's current file.
        from app.database.models import AgentJob, AgentJobLog

        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan, run = _create_execution_plan(test_db, [repo])
        agent = AgentMachine(
            agent_id="agent-hook",
            name="agent-hook",
            token_hash="hash",
            token_prefix="prefix",
        )
        test_db.add(agent)
        test_db.flush()
        agent_job = AgentJob(
            agent_machine_id=agent.id,
            job_type="script.run",
            status="running",
            payload={},
        )
        test_db.add(agent_job)
        test_db.flush()
        for seq, message in enumerate(
            ["Dumping database: ccnet_db", "Dumping database: seafile_db"]
        ):
            test_db.add(
                AgentJobLog(
                    agent_job_id=agent_job.id,
                    sequence=seq,
                    stream="stdout",
                    message=message,
                    created_at=datetime.utcnow(),
                )
            )
        execution = ScriptExecution(
            script_id=None,
            agent_script_name="backup-cluster-mariadb",
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            hook_type="pre-backup",
            status="running",
            started_at=datetime.utcnow(),
            agent_job_id=agent_job.id,
            triggered_by="backup_plan",
        )
        test_db.add(execution)
        test_db.commit()

        response = test_client.get(
            f"/api/backup-plans/runs/{run.id}", headers=admin_headers
        )

        assert response.status_code == 200
        row = response.json()["script_executions"][0]
        assert row["status"] == "running"
        assert row["current_line"] == "Dumping database: seafile_db"

    def test_run_response_hides_quiet_backup_logs_under_failed_only(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_log_save_policy(test_db, "failed_only")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(test_db, [repo])
        backup_job = seed_job_operation(
            test_db,
            "backup",
            repository=repo.path,
            repository_id=repo.id,
            backup_plan_run_id=run.id,
            status="completed",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            logs="quiet successful transcript",
        )
        test_db.flush()
        run_repo = (
            test_db.query(BackupPlanRunRepository)
            .filter_by(backup_plan_run_id=run.id, repository_id=repo.id)
            .one()
        )
        run_repo.status = "completed"
        run_repo.backup_operation_id = backup_job.id
        test_db.commit()

        response = test_client.get(
            f"/api/backup-plans/runs/{run.id}", headers=admin_headers
        )

        assert response.status_code == 200
        backup_row = response.json()["repositories"][0]["backup_job"]
        assert backup_row["id"] == backup_job.id
        assert backup_row["has_logs"] is False

    def test_run_response_applies_log_policy_to_quiet_script_execution(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_log_save_policy(test_db, "failed_and_warnings")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Quiet Source Prepare")
        plan, run = _create_execution_plan(test_db, [repo])
        execution = ScriptExecution(
            script_id=script.id,
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            hook_type="pre-backup",
            status="completed",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            execution_time=1.25,
            exit_code=0,
            stdout="completed successfully",
            stderr="",
            triggered_by="backup_plan",
        )
        test_db.add(execution)
        test_db.commit()

        response = test_client.get(
            f"/api/backup-plans/runs/{run.id}", headers=admin_headers
        )

        assert response.status_code == 200
        row = response.json()["script_executions"][0]
        assert row["id"] == execution.id
        assert row["has_logs"] is False

    def test_run_response_uses_log_policy_for_quiet_script_executions(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_log_save_policy(test_db, "failed_only")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Clean Docker export")
        plan, run = _create_execution_plan(test_db, [repo])
        execution = ScriptExecution(
            script_id=script.id,
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            hook_type="source-post-backup",
            status="completed",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            execution_time=0.1,
            exit_code=0,
            stdout="",
            stderr="",
            triggered_by="backup_plan",
        )
        test_db.add(execution)
        test_db.commit()

        response = test_client.get(
            f"/api/backup-plans/runs/{run.id}", headers=admin_headers
        )

        assert response.status_code == 200
        script_executions = response.json()["script_executions"]
        assert len(script_executions) == 1
        assert script_executions[0]["id"] == execution.id
        assert script_executions[0]["has_logs"] is False

    def test_create_plan_supports_remote_source(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_connection = _create_ssh_connection(test_db)

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="remote",
                source_ssh_connection_id=source_connection.id,
                source_directories=["/home/tester/project"],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["source_type"] == "remote"
        assert body["source_ssh_connection_id"] == source_connection.id
        assert body["source_directories"] == ["/home/tester/project"]

    def test_create_plan_supports_multiple_source_locations(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_a = _create_ssh_connection(
            test_db, host="server-a.example", username="backup-a", port=22
        )
        source_b = _create_ssh_connection(
            test_db, host="server-b.example", username="backup-b", port=2222
        )
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_a.id,
                "agent_machine_id": None,
                "paths": ["/home/app/data"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_b.id,
                "agent_machine_id": None,
                "paths": ["/var/lib/service"],
            },
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="mixed",
                source_ssh_connection_id=None,
                source_directories=[
                    "/srv/app",
                    "/home/app/data",
                    "/var/lib/service",
                ],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["source_type"] == "mixed"
        assert body["source_ssh_connection_id"] is None
        assert body["source_directories"] == [
            "/srv/app",
            "/home/app/data",
            "/var/lib/service",
        ]
        assert body["source_locations"] == source_locations

        plan = test_db.query(BackupPlan).filter(BackupPlan.id == body["id"]).one()
        assert json.loads(plan.source_locations) == source_locations

    def test_create_plan_preserves_container_source_metadata(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Export Docker container")
        post_script = _create_script(test_db, "Clean Docker export")
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": [" /var/tmp/borg-ui/container-exports/postgres "],
                "container": {
                    "container_name": " postgres ",
                    "display_name": " Postgres service ",
                    "image": " postgres:16 ",
                    "backup_mode": "export",
                    "export_path": " /var/tmp/borg-ui/container-exports/postgres ",
                    "script_execution_target": "source",
                    "pre_backup_script_id": pre_script.id,
                    "post_backup_script_id": post_script.id,
                    "pre_backup_script_parameters": {
                        "BORG_UI_CONTAINER_NAME": " postgres ",
                        "EMPTY_VALUE": "   ",
                    },
                    "post_backup_script_parameters": {
                        "BORG_UI_CONTAINER_EXPORT_DIR": " /var/tmp/borg-ui/container-exports/postgres ",
                    },
                    "script_execution_order": 4,
                },
            }
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_directories=["/var/tmp/borg-ui/container-exports/postgres"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["source_directories"] == [
            "/var/tmp/borg-ui/container-exports/postgres"
        ]
        assert body["source_locations"] == [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/tmp/borg-ui/container-exports/postgres"],
                "container": {
                    "container_name": "postgres",
                    "display_name": "Postgres service",
                    "image": "postgres:16",
                    "backup_mode": "export",
                    "export_path": "/var/tmp/borg-ui/container-exports/postgres",
                    "script_execution_target": "source",
                    "pre_backup_script_id": pre_script.id,
                    "post_backup_script_id": post_script.id,
                    "pre_backup_script_parameters": {
                        "BORG_UI_CONTAINER_NAME": "postgres",
                        "EMPTY_VALUE": "",
                    },
                    "post_backup_script_parameters": {
                        "BORG_UI_CONTAINER_EXPORT_DIR": "/var/tmp/borg-ui/container-exports/postgres",
                    },
                    "script_execution_order": 4,
                },
            }
        ]

        plan = test_db.query(BackupPlan).filter(BackupPlan.id == body["id"]).one()
        assert json.loads(plan.source_locations) == body["source_locations"]

    def test_community_plan_rejects_database_source_metadata(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/tmp/borg-ui/database-dumps/postgresql"],
                "database": {
                    "template_id": "postgresql",
                    "engine": "PostgreSQL",
                    "display_name": "PostgreSQL database",
                    "backup_strategy": "logical_dump",
                    "dump_path": "/var/tmp/borg-ui/database-dumps/postgresql",
                },
            }
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_directories=["/var/tmp/borg-ui/database-dumps/postgresql"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"] == {
            "key": "backend.errors.plan.featureNotAvailable",
            "feature": "database_discovery",
            "required": "pro",
            "current": "community",
        }

    def test_community_plan_rejects_container_source_metadata(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/tmp/borg-ui/container-exports/postgres"],
                "container": {
                    "container_name": "postgres",
                    "display_name": "Postgres service",
                    "image": "postgres:16",
                    "backup_mode": "export",
                    "export_path": "/var/tmp/borg-ui/container-exports/postgres",
                },
            }
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_directories=["/var/tmp/borg-ui/container-exports/postgres"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"] == {
            "key": "backend.errors.plan.featureNotAvailable",
            "feature": "container_backups",
            "required": "pro",
            "current": "community",
        }

    def test_create_plan_supports_agent_source_for_same_agent_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        agent = AgentMachine(
            name="Pi Agent",
            agent_id="agt_plan_pi",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        repo = _create_repo(
            test_db,
            "Agent Repo",
            "/repos/agent",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )
        source_locations = [
            {
                "source_type": "agent",
                "source_ssh_connection_id": None,
                "agent_machine_id": agent.id,
                "paths": ["/home/pi"],
            }
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="agent",
                source_ssh_connection_id=None,
                source_directories=["/home/pi"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["source_type"] == "agent"
        assert body["source_locations"] == source_locations

    def test_community_plan_rejects_mixed_source_types(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_connection = _create_ssh_connection(test_db)
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_connection.id,
                "agent_machine_id": None,
                "paths": ["/home/app/data"],
            },
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="mixed",
                source_ssh_connection_id=None,
                source_directories=["/srv/app", "/home/app/data"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_mixed_sources"

    def test_community_plan_allows_multiple_locations_of_same_source_type(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/lib/service"],
            },
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="mixed",
                source_ssh_connection_id=None,
                source_directories=["/srv/app", "/var/lib/service"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        assert response.json()["source_locations"] == source_locations

    def test_community_plan_allows_agent_source(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "community")
        agent = AgentMachine(
            name="Pi Agent",
            agent_id="agt_plan_community_pi",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        repo = _create_repo(
            test_db,
            "Agent Repo",
            "/repos/agent",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )
        source_locations = [
            {
                "source_type": "agent",
                "source_ssh_connection_id": None,
                "agent_machine_id": agent.id,
                "paths": ["/home/pi"],
            }
        ]

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="agent",
                source_ssh_connection_id=None,
                source_directories=["/home/pi"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201

    def test_create_plan_rejects_server_source_to_agent_repo(
        self, test_client: TestClient, admin_headers, test_db
    ):
        agent = AgentMachine(
            name="Pi Agent",
            agent_id="agt_plan_reject",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        repo = _create_repo(
            test_db,
            "Agent Repo",
            "/repos/agent",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo.id], source_directories=["/srv/project"]),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"]["key"] == (
            "backend.errors.backupPlans.serverSourceToAgentRepoUnsupported"
        )

    def test_remote_source_requires_connection(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="remote",
                source_ssh_connection_id=None,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"] == {
            "key": "backend.errors.backupPlans.sourceConnectionRequired"
        }

    def test_create_plan_from_repository_rejects_stored_disallowed_flags(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            source_directories=json.dumps(["/srv/project"]),
            custom_flags="--rsh='sh -c id'",
        )

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={"copy_schedule": False, "move_source_settings": False},
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"] == "backend.errors.repo.invalidBorgFlags"
        )
        assert test_db.query(BackupPlan).count() == 0

    def test_create_plan_from_repository_copies_backup_settings(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            compression="zstd,5",
            source_directories=json.dumps(["/srv/project", "/srv/shared"]),
            exclude_patterns=json.dumps(["*.tmp", "cache/"]),
            custom_flags="--one-file-system",
        )

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={
                "copy_schedule": True,
                "disable_repository_schedule": False,
                "move_source_settings": False,
            },
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        plan = body["backup_plan"]
        assert plan["name"] == "Primary Backup Plan"
        assert plan["source_directories"] == ["/srv/project", "/srv/shared"]
        assert plan["exclude_patterns"] == ["*.tmp", "cache/"]
        assert plan["compression"] == "zstd,5"
        assert plan["custom_flags"] == "--one-file-system"
        assert plan["run_repository_scripts"] is True
        assert plan["repositories"][0]["repository_id"] == repo.id
        assert body["copied_schedule_id"] is None
        assert body["source_settings_moved"] is False

    def test_create_plan_from_repository_copies_schedule_and_disables_original(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            source_directories=json.dumps(["/srv/project"]),
            exclude_patterns=json.dumps(["*.tmp"]),
        )
        schedule = ScheduledJob(
            name="Primary nightly",
            cron_expression="0 2 * * *",
            timezone="UTC",
            repository_id=repo.id,
            enabled=True,
            next_run=datetime.utcnow(),
            archive_name_template="{job_name}-{repo_name}-{now}",
            run_prune_after=True,
            run_compact_after=True,
            prune_keep_daily=14,
            prune_keep_weekly=8,
        )
        test_db.add(schedule)
        test_db.commit()
        test_db.refresh(schedule)

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={"copy_schedule": True, "disable_repository_schedule": True},
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        plan = body["backup_plan"]
        assert body["copied_schedule_id"] == schedule.id
        assert body["repository_schedule_disabled"] is True
        assert plan["schedule_enabled"] is True
        assert plan["schedule_mode"] == "cron"
        assert plan["cron_expression"] == "0 2 * * *"
        assert plan["archive_name_template"] == "{job_name}-{repo_name}-{now}"
        assert plan["run_prune_after"] is True
        assert plan["run_compact_after"] is True
        assert plan["prune_keep_daily"] == 14
        assert plan["prune_keep_weekly"] == 8

        test_db.refresh(schedule)
        assert schedule.enabled is False
        assert schedule.next_run is None
        test_db.refresh(repo)
        assert repo.source_directories is None
        assert repo.exclude_patterns is None
        assert repo.source_ssh_connection_id is None

    def test_create_plan_from_repository_copies_availability_trigger(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(
            test_db,
            "Laptop",
            "/repos/laptop",
            source_directories=json.dumps(["/srv/project"]),
        )
        schedule = ScheduledJob(
            name="Laptop when online",
            cron_expression=None,
            schedule_mode="availability",
            availability_check_interval_minutes=15,
            min_success_interval_minutes=720,
            timezone="UTC",
            repository_id=repo.id,
            enabled=True,
            next_run=datetime.utcnow(),
        )
        test_db.add(schedule)
        test_db.commit()
        test_db.refresh(schedule)

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={"copy_schedule": True, "disable_repository_schedule": True},
            headers=admin_headers,
        )

        assert response.status_code == 201, response.text
        body = response.json()
        plan = body["backup_plan"]
        assert body["copied_schedule_id"] == schedule.id
        assert body["repository_schedule_disabled"] is True
        assert plan["schedule_enabled"] is True
        assert plan["schedule_mode"] == "availability"
        assert plan["availability_check_interval_minutes"] == 15
        assert plan["min_success_interval_minutes"] == 720
        assert plan["cron_expression"] is None
        stored = test_db.query(BackupPlan).filter_by(id=plan["id"]).one()
        assert stored.next_run is not None

    def test_create_plan_from_repository_keeps_trigger_of_disabled_automation(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(
            test_db,
            "Laptop",
            "/repos/laptop",
            source_directories=json.dumps(["/srv/project"]),
        )
        schedule = ScheduledJob(
            name="Laptop when online",
            cron_expression=None,
            schedule_mode="availability",
            availability_check_interval_minutes=15,
            min_success_interval_minutes=720,
            timezone="UTC",
            repository_id=repo.id,
            enabled=False,
        )
        test_db.add(schedule)
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={"copy_schedule": True},
            headers=admin_headers,
        )

        assert response.status_code == 201, response.text
        plan = response.json()["backup_plan"]
        assert plan["schedule_enabled"] is False
        assert plan["schedule_mode"] == "availability"
        assert plan["availability_check_interval_minutes"] == 15
        assert plan["min_success_interval_minutes"] == 720
        stored = test_db.query(BackupPlan).filter_by(id=plan["id"]).one()
        assert stored.next_run is None

    def test_create_plan_from_repository_without_schedule_copy_stays_cron(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(
            test_db,
            "Laptop",
            "/repos/laptop",
            source_directories=json.dumps(["/srv/project"]),
        )
        test_db.add(
            ScheduledJob(
                name="Laptop when online",
                cron_expression=None,
                schedule_mode="availability",
                availability_check_interval_minutes=15,
                min_success_interval_minutes=720,
                timezone="UTC",
                repository_id=repo.id,
                enabled=True,
            )
        )
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={"copy_schedule": False},
            headers=admin_headers,
        )

        assert response.status_code == 201, response.text
        body = response.json()
        plan = body["backup_plan"]
        assert body["copied_schedule_id"] is None
        assert plan["schedule_enabled"] is False
        assert plan["schedule_mode"] == "cron"
        assert plan["availability_check_interval_minutes"] == 30
        assert plan["min_success_interval_minutes"] == 0

    def test_create_plan_from_repository_reads_legacy_string_script_parameters(
        self, test_client: TestClient, admin_headers, test_db
    ):
        # Older installs stored these as JSON-encoded strings (#1330).
        repo = _create_repo(
            test_db,
            "Legacy",
            "/repos/legacy",
            source_directories=json.dumps(["/srv/project"]),
        )
        schedule = ScheduledJob(
            name="Legacy nightly",
            cron_expression="0 2 * * *",
            timezone="UTC",
            repository_id=repo.id,
            enabled=True,
            pre_backup_script_parameters="{}",
            post_backup_script_parameters='{"TARGET": "db"}',
        )
        test_db.add(schedule)
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={"copy_schedule": True},
            headers=admin_headers,
        )

        assert response.status_code == 201, response.text
        plan = response.json()["backup_plan"]
        assert plan["pre_backup_script_parameters"] in ({}, None)
        assert plan["post_backup_script_parameters"] == {"TARGET": "db"}

    def test_create_plan_from_repository_keeps_shared_schedule_enabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo_a = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            source_directories=json.dumps(["/srv/project"]),
        )
        repo_b = _create_repo(
            test_db,
            "Secondary",
            "/repos/secondary",
            source_directories=json.dumps(["/srv/project"]),
        )
        schedule = ScheduledJob(
            name="Shared nightly",
            cron_expression="0 2 * * *",
            timezone="UTC",
            enabled=True,
            next_run=datetime.utcnow(),
        )
        test_db.add(schedule)
        test_db.flush()
        test_db.add_all(
            [
                ScheduledJobRepository(
                    scheduled_job_id=schedule.id,
                    repository_id=repo_a.id,
                    execution_order=1,
                ),
                ScheduledJobRepository(
                    scheduled_job_id=schedule.id,
                    repository_id=repo_b.id,
                    execution_order=2,
                ),
            ]
        )
        test_db.commit()
        test_db.refresh(schedule)

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo_a.id}",
            json={"copy_schedule": True, "disable_repository_schedule": True},
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["copied_schedule_id"] == schedule.id
        assert body["repository_schedule_disabled"] is False
        assert body["repository_schedule_disable_reason"] == "shared_schedule"
        test_db.refresh(schedule)
        assert schedule.enabled is True

    def test_create_plan_from_repository_requires_source_directories(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            f"/api/backup-plans/from-repository/{repo.id}",
            json={},
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.backupPlans.sourceRequired"
        )

    def test_multi_repository_plan_requires_pro(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo_a.id, repo_b.id]),
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_multi_repository"

    def test_parallel_plan_requires_pro_even_for_one_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                repository_run_mode="parallel",
                max_parallel_repositories=2,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_multi_repository"

    def test_backup_plan_policy_allows_community_single_repository_series(
        self, test_db
    ):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=1,
            repository_run_mode="series",
        )

        assert decision.allowed is True
        assert decision.feature == "backup_plan_multi_repository"
        assert decision.reason is None

    def test_backup_plan_policy_denies_community_multi_repository(self, test_db):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=2,
            repository_run_mode="series",
        )

        assert decision.allowed is False
        assert decision.feature == "backup_plan_multi_repository"
        assert decision.reason == "multi_repository"

    def test_backup_plan_policy_denies_community_parallel(self, test_db):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=1,
            repository_run_mode="parallel",
        )

        assert decision.allowed is False
        assert decision.feature == "backup_plan_multi_repository"
        assert decision.reason == "parallel"

    def test_backup_plan_policy_denies_community_mixed_source_types(self, test_db):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=1,
            repository_run_mode="series",
            source_locations=[
                {
                    "source_type": "local",
                    "source_ssh_connection_id": None,
                    "agent_machine_id": None,
                    "paths": ["/srv/app"],
                },
                {
                    "source_type": "remote",
                    "source_ssh_connection_id": 1,
                    "agent_machine_id": None,
                    "paths": ["/home/app/data"],
                },
            ],
        )

        assert decision.allowed is False
        assert decision.feature == "backup_plan_mixed_sources"
        assert decision.reason == "mixed_source_types"

    def test_backup_plan_policy_denies_community_database_source_metadata(
        self, test_db
    ):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=1,
            repository_run_mode="series",
            source_locations=[
                {
                    "source_type": "local",
                    "source_ssh_connection_id": None,
                    "agent_machine_id": None,
                    "paths": ["/var/tmp/borg-ui/database-dumps/postgresql"],
                    "database": {"template_id": "postgresql"},
                }
            ],
        )

        assert decision.allowed is False
        assert decision.feature == "database_discovery"
        assert decision.reason == "database_source"

    def test_backup_plan_policy_denies_community_container_source_metadata(
        self, test_db
    ):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=1,
            repository_run_mode="series",
            source_locations=[
                {
                    "source_type": "local",
                    "source_ssh_connection_id": None,
                    "agent_machine_id": None,
                    "paths": ["/var/tmp/borg-ui/container-exports/postgres"],
                    "container": {"container_name": "postgres"},
                }
            ],
        )

        assert decision.allowed is False
        assert decision.feature == "container_backups"
        assert decision.reason == "container_source"

    def test_backup_plan_policy_allows_community_same_source_type_locations(
        self, test_db
    ):
        from app.services.backup_plan_policy import (
            evaluate_backup_plan_feature_access,
        )

        _set_plan(test_db, "community")

        decision = evaluate_backup_plan_feature_access(
            test_db,
            enabled_repository_count=1,
            repository_run_mode="series",
            source_locations=[
                {
                    "source_type": "local",
                    "source_ssh_connection_id": None,
                    "agent_machine_id": None,
                    "paths": ["/srv/app"],
                },
                {
                    "source_type": "local",
                    "source_ssh_connection_id": None,
                    "agent_machine_id": None,
                    "paths": ["/var/lib/service"],
                },
            ],
        )

        assert decision.allowed is True
        assert decision.reason is None

    def test_create_plan_can_clear_legacy_source_settings_for_selected_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        connection = _create_ssh_connection(test_db)
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            source_directories=json.dumps(["/legacy/source"]),
            exclude_patterns=json.dumps(["legacy.tmp"]),
            source_ssh_connection_id=connection.id,
        )

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                clear_legacy_source_repository_ids=[repo.id],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["source_directories"] == ["/srv/project"]

        test_db.refresh(repo)
        assert repo.source_directories is None
        assert repo.exclude_patterns is None
        assert repo.source_ssh_connection_id is None

    def test_update_plan_can_clear_legacy_source_settings_for_added_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(
            test_db,
            "Secondary",
            "/repos/secondary",
            source_directories=json.dumps(["/legacy/secondary"]),
            exclude_patterns=json.dumps(["secondary.tmp"]),
        )
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo_a.id]),
            headers=admin_headers,
        )
        assert create_response.status_code == 201
        plan_id = create_response.json()["id"]

        response = test_client.put(
            f"/api/backup-plans/{plan_id}",
            json=_payload(
                [repo_a.id, repo_b.id],
                clear_legacy_source_repository_ids=[repo_b.id],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(repo_b)
        assert repo_b.source_directories is None
        assert repo_b.exclude_patterns is None

    def test_plan_save_rejects_clearing_unselected_repository_source_settings(
        self, test_client: TestClient, admin_headers, test_db
    ):
        selected_repo = _create_repo(test_db, "Primary", "/repos/primary")
        unselected_repo = _create_repo(
            test_db,
            "Secondary",
            "/repos/secondary",
            source_directories=json.dumps(["/legacy/secondary"]),
            exclude_patterns=json.dumps(["secondary.tmp"]),
        )

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [selected_repo.id],
                clear_legacy_source_repository_ids=[unselected_repo.id],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.backupPlans.clearLegacyRepositoryNotSelected"
        )
        test_db.refresh(unselected_repo)
        assert unselected_repo.source_directories == json.dumps(["/legacy/secondary"])
        assert unselected_repo.exclude_patterns == json.dumps(["secondary.tmp"])

    def test_pro_plan_can_target_multiple_repositories(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo_a.id, repo_b.id],
                repository_run_mode="parallel",
                max_parallel_repositories=2,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["repository_count"] == 2
        assert body["repository_run_mode"] == "parallel"

    def test_community_cannot_run_existing_multi_repository_plan_after_downgrade(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo_a.id, repo_b.id]),
            headers=admin_headers,
        )
        assert create_response.status_code == 201
        plan_id = create_response.json()["id"]
        _set_plan(test_db, "community")

        response = test_client.post(
            f"/api/backup-plans/{plan_id}/run", headers=admin_headers
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_multi_repository"

    def test_community_cannot_run_existing_parallel_plan_after_downgrade(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                repository_run_mode="parallel",
                max_parallel_repositories=2,
            ),
            headers=admin_headers,
        )
        assert create_response.status_code == 201
        plan_id = create_response.json()["id"]
        _set_plan(test_db, "community")

        response = test_client.post(
            f"/api/backup-plans/{plan_id}/run", headers=admin_headers
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_multi_repository"

    def test_community_cannot_run_existing_mixed_source_plan_after_downgrade(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_connection = _create_ssh_connection(test_db)
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_connection.id,
                "agent_machine_id": None,
                "paths": ["/home/app/data"],
            },
        ]
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="mixed",
                source_ssh_connection_id=None,
                source_directories=["/srv/app", "/home/app/data"],
                source_locations=source_locations,
            ),
            headers=admin_headers,
        )
        assert create_response.status_code == 201
        plan_id = create_response.json()["id"]
        _set_plan(test_db, "community")

        response = test_client.post(
            f"/api/backup-plans/{plan_id}/run", headers=admin_headers
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_mixed_sources"

    def test_community_can_update_existing_pro_plan_back_to_single_series(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo_a.id, repo_b.id],
                repository_run_mode="parallel",
                max_parallel_repositories=2,
            ),
            headers=admin_headers,
        )
        assert create_response.status_code == 201
        plan_id = create_response.json()["id"]
        _set_plan(test_db, "community")

        update_response = test_client.put(
            f"/api/backup-plans/{plan_id}",
            json=_payload(
                [repo_a.id],
                name="Community-safe plan",
                repository_run_mode="series",
                max_parallel_repositories=1,
            ),
            headers=admin_headers,
        )

        assert update_response.status_code == 200
        body = update_response.json()
        assert body["name"] == "Community-safe plan"
        assert body["repository_count"] == 1
        assert body["repository_run_mode"] == "series"

    def test_viewer_must_have_access_to_all_plan_repositories(
        self, test_client: TestClient, admin_headers, auth_headers, test_db, test_user
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        permission = UserRepositoryPermission(
            user_id=test_user.id, repository_id=repo_a.id, role="viewer"
        )
        test_db.add(permission)
        test_db.commit()

        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo_a.id, repo_b.id]),
            headers=admin_headers,
        )
        plan_id = create_response.json()["id"]

        list_response = test_client.get("/api/backup-plans/", headers=auth_headers)
        assert list_response.status_code == 200
        assert list_response.json()["backup_plans"] == []

        get_response = test_client.get(
            f"/api/backup-plans/{plan_id}", headers=auth_headers
        )
        assert get_response.status_code == 403

    def test_run_backup_plan_creates_plan_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo.id]),
            headers=admin_headers,
        )
        plan_id = create_response.json()["id"]

        def close_background_task(coro):
            coro.close()
            return None

        with patch(
            "app.services.backup_plan_execution_service.asyncio.create_task",
            side_effect=close_background_task,
        ):
            response = test_client.post(
                f"/api/backup-plans/{plan_id}/run", headers=admin_headers
            )

        assert response.status_code == 202
        body = response.json()
        assert body["backup_plan_id"] == plan_id
        assert body["status"] == "pending"
        assert len(body["repositories"]) == 1
        assert body["repositories"][0]["repository_id"] == repo.id

        run = test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan_id).one()
        assert run.trigger == "manual"

    def test_activity_and_backup_jobs_include_plan_context(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan, run = _create_execution_plan(test_db, [repo])
        backup_job = seed_job_operation(
            test_db,
            "backup",
            repository=repo.path,
            repository_id=repo.id,
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            status="completed",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            created_at=datetime.utcnow(),
        )
        test_db.commit()

        activity_response = test_client.get(
            "/api/activity/recent?job_type=backup", headers=admin_headers
        )
        jobs_response = test_client.get(
            f"/api/backup/jobs?repository={repo.path}",
            headers=admin_headers,
        )
        manual_jobs_response = test_client.get(
            f"/api/backup/jobs?manual_only=true&repository={repo.path}",
            headers=admin_headers,
        )

        assert activity_response.status_code == 200
        activity = next(
            item for item in activity_response.json() if item["id"] == backup_job.id
        )
        assert activity["triggered_by"] == "backup_plan"
        assert activity["backup_plan_id"] == plan.id
        assert activity["backup_plan_run_id"] == run.id
        assert activity["backup_plan_name"] == plan.name

        assert jobs_response.status_code == 200
        job = next(
            item for item in jobs_response.json()["jobs"] if item["id"] == backup_job.id
        )
        assert job["triggered_by"] == "backup_plan"
        assert job["backup_plan_id"] == plan.id
        assert job["backup_plan_run_id"] == run.id
        assert job["backup_plan_name"] == plan.name
        assert manual_jobs_response.status_code == 200
        assert all(
            item["id"] != backup_job.id for item in manual_jobs_response.json()["jobs"]
        )

    def test_run_backup_plan_rejects_active_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo.id]),
            headers=admin_headers,
        )
        plan_id = create_response.json()["id"]
        test_db.add(
            BackupPlanRun(backup_plan_id=plan_id, trigger="manual", status="running")
        )
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/{plan_id}/run", headers=admin_headers
        )

        assert response.status_code == 409

    def test_toggle_enabled_scheduled_plan_disables_and_clears_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan = _create_scheduled_plan(test_db, [repo])

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/toggle", headers=admin_headers
        )

        assert response.status_code == 200
        body = response.json()
        assert body["enabled"] is False
        assert body["next_run"] is None
        test_db.refresh(plan)
        assert plan.enabled is False
        assert plan.next_run is None

    def test_toggle_disabled_scheduled_plan_enables_and_sets_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            enabled=False,
            next_run=None,
        )

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/toggle", headers=admin_headers
        )

        assert response.status_code == 200
        body = response.json()
        assert body["enabled"] is True
        assert body["next_run"] is not None
        test_db.refresh(plan)
        assert plan.enabled is True
        assert plan.next_run is not None

    def test_toggle_disabled_availability_plan_enables_and_sets_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            enabled=False,
            schedule_mode="availability",
            cron_expression=None,
            availability_check_interval_minutes=30,
            next_run=None,
        )

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/toggle", headers=admin_headers
        )

        assert response.status_code == 200
        assert response.json()["next_run"] is not None
        test_db.refresh(plan)
        assert plan.enabled is True
        assert plan.next_run <= datetime.utcnow()

    def test_update_with_unchanged_schedule_keeps_a_due_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        due_at = datetime.utcnow().replace(microsecond=0) - timedelta(seconds=30)
        plan = _create_scheduled_plan(test_db, [repo], next_run=due_at)

        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                description="Edited",
                schedule_enabled=True,
                cron_expression="0 3 * * *",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.description == "Edited"
        assert plan.next_run == due_at

    def test_update_with_changed_cron_recomputes_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        due_at = datetime.utcnow().replace(microsecond=0) - timedelta(seconds=30)
        plan = _create_scheduled_plan(test_db, [repo], next_run=due_at)

        requested_at = datetime.utcnow()
        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                schedule_enabled=True,
                cron_expression="30 4 * * *",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.next_run > requested_at
        assert (plan.next_run.hour, plan.next_run.minute) == (4, 30)

    def test_update_enabling_a_disabled_plan_recomputes_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        stale_at = datetime.utcnow().replace(microsecond=0) - timedelta(days=3)
        plan = _create_scheduled_plan(test_db, [repo], enabled=False, next_run=stale_at)

        requested_at = datetime.utcnow()
        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                schedule_enabled=True,
                cron_expression="0 3 * * *",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.enabled is True
        assert plan.next_run > requested_at

    def test_update_with_unchanged_availability_schedule_keeps_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        next_check = datetime.utcnow().replace(microsecond=0) + timedelta(minutes=20)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            schedule_mode="availability",
            cron_expression=None,
            availability_check_interval_minutes=30,
            next_run=next_check,
        )

        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=30,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.next_run == next_check

    def test_update_availability_plan_timezone_only_keeps_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        next_check = datetime.utcnow().replace(microsecond=0) + timedelta(minutes=20)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            schedule_mode="availability",
            cron_expression=None,
            availability_check_interval_minutes=30,
            next_run=next_check,
        )

        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=30,
                timezone="Europe/Paris",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.timezone == "Europe/Paris"
        assert plan.next_run == next_check

    def test_update_with_changed_minimum_success_interval_recomputes_next_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        deferred_until = datetime.utcnow().replace(microsecond=0) + timedelta(hours=20)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            schedule_mode="availability",
            cron_expression=None,
            availability_check_interval_minutes=1440,
            min_success_interval_minutes=1440,
            next_run=deferred_until,
        )

        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                schedule_enabled=True,
                schedule_mode="availability",
                availability_check_interval_minutes=1440,
                min_success_interval_minutes=60,
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.min_success_interval_minutes == 60
        assert plan.next_run <= datetime.utcnow()

    def test_update_scheduled_plan_without_next_run_computes_one(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan = _create_scheduled_plan(test_db, [repo], next_run=None)

        requested_at = datetime.utcnow()
        response = test_client.put(
            f"/api/backup-plans/{plan.id}",
            json=_payload(
                [repo.id],
                name="Scheduled plan",
                schedule_enabled=True,
                cron_expression="0 3 * * *",
            ),
            headers=admin_headers,
        )

        assert response.status_code == 200
        test_db.refresh(plan)
        assert plan.next_run > requested_at

    def test_toggle_plan_repository_disables_link_and_list_reports_it(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Offsite", "/repos/offsite")
        plan = _create_scheduled_plan(test_db, [repo_a, repo_b])

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/repositories/{repo_b.id}/toggle",
            headers=admin_headers,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["repository_count"] == 1
        assert {
            link["repository_id"]: link["enabled"] for link in body["repositories"]
        } == {repo_a.id: True, repo_b.id: False}

        listed = test_client.get("/api/backup-plans/", headers=admin_headers).json()
        listed_plan = next(p for p in listed["backup_plans"] if p["id"] == plan.id)
        assert listed_plan["repository_count"] == 1
        assert [
            (link["repository_id"], link["enabled"], link["repository"]["name"])
            for link in listed_plan["repositories"]
        ] == [(repo_a.id, True, "Primary"), (repo_b.id, False, "Offsite")]

        # Toggle again re-enables in one action.
        response = test_client.post(
            f"/api/backup-plans/{plan.id}/repositories/{repo_b.id}/toggle",
            headers=admin_headers,
        )
        assert response.status_code == 200
        assert response.json()["repository_count"] == 2

    def test_toggle_plan_repository_refuses_to_disable_last_enabled_link(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan = _create_scheduled_plan(test_db, [repo])

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/repositories/{repo.id}/toggle",
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"] == {
            "key": "backend.errors.backupPlans.repositoriesRequired"
        }
        test_db.refresh(plan)
        assert plan.repositories[0].enabled is True

    def test_create_plan_rejects_all_repositories_disabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        payload = _payload([repo.id])
        payload["repositories"][0]["enabled"] = False

        response = test_client.post(
            "/api/backup-plans/", json=payload, headers=admin_headers
        )

        assert response.status_code == 422
        assert response.json()["detail"] == {
            "key": "backend.errors.backupPlans.repositoriesRequired"
        }

    def test_toggle_plan_repository_refuses_to_resume_observe_repository(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Watch only", "/repos/watch")
        plan = _create_scheduled_plan(test_db, [repo_a, repo_b])
        plan.repositories[1].enabled = False
        repo_b.mode = "observe"
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/repositories/{repo_b.id}/toggle",
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert response.json()["detail"] == {
            "key": "backend.errors.backupPlans.observeRepositorySelected"
        }

    def test_toggle_plan_repository_unknown_link_returns_404(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        other = _create_repo(test_db, "Other", "/repos/other")
        plan = _create_scheduled_plan(test_db, [repo])

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/repositories/{other.id}/toggle",
            headers=admin_headers,
        )

        assert response.status_code == 404

    def test_community_cannot_enable_existing_multi_repository_plan_after_downgrade(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        plan = _create_scheduled_plan(
            test_db,
            [repo_a, repo_b],
            enabled=False,
            next_run=None,
        )
        _set_plan(test_db, "community")

        response = test_client.post(
            f"/api/backup-plans/{plan.id}/toggle", headers=admin_headers
        )

        assert response.status_code == 403
        assert response.json()["detail"]["feature"] == "backup_plan_multi_repository"
        test_db.refresh(plan)
        assert plan.enabled is False
        assert plan.next_run is None

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_starts_scheduled_plan_and_advances_next_run(
        self, test_db
    ):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 1, 2, 0)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            next_run=now - timedelta(minutes=1),
        )

        def close_background_task(coro):
            coro.close()
            return None

        with patch(
            "app.services.backup_plan_execution_service.asyncio.create_task",
            side_effect=close_background_task,
        ) as mock_create_task:
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 1
        mock_create_task.assert_called_once()
        test_db.refresh(plan)
        assert plan.last_run == now
        assert plan.next_run > now

        run = test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).one()
        assert run.trigger == "schedule"
        assert run.status == "pending"

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_records_refusal_when_no_repository_is_enabled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        from app.api.dashboard import SystemMetrics

        repo = _create_repo(test_db, "Primary", "/repos/primary")
        # The overview only lists failures started inside its 14-day window,
        # so this dispatch has to happen at the server's current time.
        now = datetime.utcnow().replace(microsecond=0)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            name="Nightly project plan",
            next_run=now - timedelta(minutes=1),
        )
        plan.repositories[0].enabled = False
        test_db.commit()

        with patch.object(
            notification_service, "send_backup_failure", new=AsyncMock()
        ) as notify:
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )
            again = await backup_plan_execution_service.dispatch_due_runs(test_db, now)

        assert dispatched == 0
        assert again == 0
        notify.assert_awaited_once()
        assert notify.await_args.args[1] == repo.path
        assert notify.await_args.args[2] == "Backup plan has no enabled repositories"
        assert notify.await_args.kwargs["job_name"] == plan.name

        test_db.refresh(plan)
        assert plan.next_run > now
        run = test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).one()
        assert run.trigger == "schedule"
        assert run.status == "failed"
        assert run.error_message == "Backup plan has no enabled repositories"
        assert run.started_at == now
        assert run.completed_at == now
        assert run.repositories == []

        activity = test_client.get("/api/activity/recent", headers=admin_headers)
        assert activity.status_code == 200
        plan_rows = [
            item for item in activity.json() if item["type"] == "backup_plan_run"
        ]
        assert len(plan_rows) == 1
        assert (
            plan_rows[0]["error_message"] == "Backup plan has no enabled repositories"
        )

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
            overview = test_client.get("/api/dashboard/overview", headers=admin_headers)
        assert overview.status_code == 200
        body = overview.json()
        assert [
            (item["type"], item["repository"], item["error"], item["message"])
            for item in body["current_failures"]
        ] == [
            (
                "backup_plan_run",
                plan.name,
                "Backup plan has no enabled repositories",
                "Backup plan failed",
            )
        ]
        assert body["activity_feed"] == body["current_failures"]

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_continues_when_recording_a_refusal_fails(
        self, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        now = datetime(2026, 1, 1, 2, 0)
        due_at = now - timedelta(minutes=1)
        first = _create_scheduled_plan(
            test_db,
            [repo_a],
            name="First plan",
            next_run=due_at,
        )
        second = _create_scheduled_plan(
            test_db,
            [repo_b],
            name="Second plan",
            next_run=due_at,
        )
        first.repositories[0].enabled = False
        second.repositories[0].enabled = False
        test_db.commit()

        original = backup_plan_execution_service._record_dispatch_refusal

        def fail_first(db, plan, when, error_message):
            if plan.id == first.id:
                raise _locked_database()
            return original(db, plan, when, error_message)

        with (
            patch.object(
                backup_plan_execution_service,
                "_record_dispatch_refusal",
                side_effect=fail_first,
            ),
            patch.object(
                backup_plan_execution_service,
                "_notify_dispatch_refusal",
                new=AsyncMock(),
            ) as notify,
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        assert [call.args[1].id for call in notify.await_args_list] == [second.id]
        assert (
            test_db.query(BackupPlanRun).filter_by(backup_plan_id=first.id).count() == 0
        )
        test_db.refresh(first)
        assert first.next_run == due_at
        test_db.refresh(second)
        assert second.next_run > now
        run = test_db.query(BackupPlanRun).filter_by(backup_plan_id=second.id).one()
        assert run.status == "failed"
        assert run.error_message == "Backup plan has no enabled repositories"

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_records_refusal_when_plan_has_no_repositories(
        self, test_client: TestClient, admin_headers, test_db
    ):
        now = datetime(2026, 1, 1, 2, 0)
        plan = _create_scheduled_plan(
            test_db,
            [],
            name="Unlinked plan",
            next_run=now - timedelta(minutes=1),
        )

        with patch.object(
            notification_service, "send_backup_failure", new=AsyncMock()
        ) as notify:
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        notify.assert_awaited_once()
        assert notify.await_args.args[1] == plan.name
        assert notify.await_args.kwargs["job_name"] == plan.name
        test_db.refresh(plan)
        assert plan.next_run > now
        run = test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).one()
        assert run.status == "failed"
        assert run.error_message == "Backup plan has no enabled repositories"

        activity = test_client.get("/api/activity/recent", headers=admin_headers)
        assert activity.status_code == 200
        plan_rows = [
            item for item in activity.json() if item["type"] == "backup_plan_run"
        ]
        assert len(plan_rows) == 1
        assert (
            plan_rows[0]["error_message"] == "Backup plan has no enabled repositories"
        )
        assert plan_rows[0]["repository"] == plan.name

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_unexpected_error_leaves_schedule_due(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 1, 2, 0)
        due_at = now - timedelta(minutes=1)
        plan = _create_scheduled_plan(test_db, [repo], next_run=due_at)

        with (
            patch.object(
                backup_plan_execution_service,
                "create_run",
                side_effect=RuntimeError("database blip"),
            ),
            patch.object(
                notification_service, "send_backup_failure", new=AsyncMock()
            ) as notify,
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        notify.assert_not_awaited()
        assert (
            test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).count() == 0
        )
        test_db.refresh(plan)
        assert plan.next_run == due_at

    @pytest.mark.asyncio
    async def test_availability_plan_success_advances_next_check(self, test_db):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 1, 2, 0)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            next_run=now - timedelta(minutes=1),
        )
        plan.schedule_mode = "availability"
        plan.cron_expression = None
        plan.availability_check_interval_minutes = 30
        test_db.commit()

        def close_background_task(coro):
            coro.close()
            return None

        with (
            patch(
                "app.services.backup_plan_execution_service.source_locations_available",
                new=AsyncMock(return_value=AvailabilityDecision(True)),
            ),
            patch(
                "app.services.backup_plan_execution_service.asyncio.create_task",
                side_effect=close_background_task,
            ),
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 1
        test_db.refresh(plan)
        assert plan.next_run == now + timedelta(minutes=30)

    @pytest.mark.asyncio
    async def test_availability_plan_records_minimum_interval_skip(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 2, 12, 0)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            next_run=now - timedelta(minutes=1),
        )
        plan.schedule_mode = "availability"
        plan.availability_check_interval_minutes = 30
        plan.min_success_interval_minutes = 20 * 60
        test_db.add(
            BackupPlanRun(
                backup_plan_id=plan.id,
                trigger="schedule",
                status="completed",
                started_at=now - timedelta(hours=1, minutes=5),
                completed_at=now - timedelta(hours=1),
                created_at=now - timedelta(hours=1, minutes=5),
                repositories=[
                    BackupPlanRunRepository(repository_id=repo.id, status="completed")
                ],
            )
        )
        test_db.commit()

        dispatched = await backup_plan_execution_service.dispatch_due_runs(test_db, now)

        assert dispatched == 0
        skipped = (
            test_db.query(BackupPlanRun)
            .filter_by(backup_plan_id=plan.id, status="skipped")
            .one()
        )
        assert skipped.trigger == "availability"
        assert skipped.skip_reason == "minimum_interval_not_elapsed"
        assert len(skipped.repositories) == 1
        assert skipped.repositories[0].status == "skipped"

    @pytest.mark.asyncio
    async def test_availability_plan_asks_for_the_minimum_interval_again_after_the_probe(
        self, test_db
    ):
        """A run started by hand that succeeds while the source probe is
        awaited counts: the scheduled run does not start, and the plan stays
        due, so the next minute records the skip as usual (#1543)."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 2, 12, 0)
        due_at = now - timedelta(minutes=1)
        plan = _create_scheduled_plan(test_db, [repo], next_run=due_at)
        plan.schedule_mode = "availability"
        plan.cron_expression = None
        plan.availability_check_interval_minutes = 30
        plan.min_success_interval_minutes = 20 * 60
        test_db.commit()

        async def probe_while_a_manual_run_succeeds(*_args, **_kwargs):
            test_db.add(
                BackupPlanRun(
                    backup_plan_id=plan.id,
                    trigger="manual",
                    status="completed",
                    started_at=now - timedelta(minutes=5),
                    completed_at=now,
                    created_at=now - timedelta(minutes=5),
                    repositories=[
                        BackupPlanRunRepository(
                            repository_id=repo.id, status="completed"
                        )
                    ],
                )
            )
            test_db.commit()
            return AvailabilityDecision(True)

        with (
            patch(
                "app.services.backup_plan_execution_service.source_locations_available",
                new=AsyncMock(side_effect=probe_while_a_manual_run_succeeds),
            ),
            patch(
                "app.services.backup_plan_execution_service.asyncio.create_task",
                side_effect=lambda coro: coro.close(),
            ) as mock_create_task,
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        mock_create_task.assert_not_called()
        runs = test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).all()
        assert [(run.trigger, run.status) for run in runs] == [("manual", "completed")]
        test_db.refresh(plan)
        assert plan.next_run == due_at
        assert plan.last_run is None

        # the next minute takes the usual way: a skip, and the next check
        later = now + timedelta(minutes=1)
        assert (
            await backup_plan_execution_service.dispatch_due_runs(test_db, later) == 0
        )
        skipped = (
            test_db.query(BackupPlanRun)
            .filter_by(backup_plan_id=plan.id, status="skipped")
            .one()
        )
        assert skipped.skip_reason == "minimum_interval_not_elapsed"
        test_db.refresh(plan)
        assert plan.next_run == later + timedelta(minutes=30)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "schedule_mode, status, hours_ago",
        [
            ("availability", "failed", 0),
            ("cron", "completed", 0),
            ("availability", "completed", 21),
        ],
    )
    async def test_only_a_recent_success_of_an_availability_plan_holds_the_scheduled_run_back(
        self, test_db, schedule_mode, status, hours_ago
    ):
        _set_plan(test_db, "community")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 2, 12, 0)
        plan = _create_scheduled_plan(
            test_db, [repo], next_run=now - timedelta(minutes=1)
        )
        plan.schedule_mode = schedule_mode
        plan.availability_check_interval_minutes = 30
        plan.min_success_interval_minutes = 20 * 60
        test_db.add(
            BackupPlanRun(
                backup_plan_id=plan.id,
                trigger="manual",
                status=status,
                started_at=now - timedelta(hours=hours_ago, minutes=5),
                completed_at=now - timedelta(hours=hours_ago),
                created_at=now - timedelta(hours=hours_ago, minutes=5),
                repositories=[
                    BackupPlanRunRepository(repository_id=repo.id, status=status)
                ],
            )
        )
        test_db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.source_locations_available",
                new=AsyncMock(return_value=AvailabilityDecision(True)),
            ),
            patch(
                "app.services.backup_plan_execution_service.asyncio.create_task",
                side_effect=lambda coro: coro.close(),
            ),
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 1

    @pytest.mark.asyncio
    async def test_a_run_that_skipped_every_repository_does_not_hold_the_availability_plan_back(
        self, test_db
    ):
        """A failing pre-backup script marked to skip the backup ends the run
        `completed_with_warnings` with every repository skipped. Nothing was
        backed up, so the minimum interval does not count the run, and the
        next availability check starts one."""
        _set_plan(test_db, "pro")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        skip_script = _create_script(test_db, "Optional Prepare")
        # the run ends at the real time, so the next check is after that
        now = datetime.utcnow() + timedelta(minutes=1)
        plan, run = _create_execution_plan(
            test_db,
            [repo_a, repo_b],
            schedule_enabled=True,
            next_run=now - timedelta(minutes=1),
        )
        plan.schedule_mode = "availability"
        plan.availability_check_interval_minutes = 30
        plan.min_success_interval_minutes = 20 * 60
        test_db.add(
            BackupPlanScript(
                backup_plan_id=plan.id,
                script_id=skip_script.id,
                hook_type="pre-backup",
                execution_order=1,
                enabled=True,
                skip_on_failure=True,
            )
        )
        test_db.commit()

        async def failing_plan_script(run_id, context, *, hook_type, **kwargs):
            return False, "optional prepare skipped backup"

        with patch.object(
            backup_plan_execution_service,
            "_execute_plan_script",
            side_effect=failing_plan_script,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert run.status == "completed_with_warnings"
        assert [child.status for child in run.repositories] == ["skipped", "skipped"]

        with (
            patch(
                "app.services.backup_plan_execution_service.source_locations_available",
                new=AsyncMock(return_value=AvailabilityDecision(True)),
            ),
            patch(
                "app.services.backup_plan_execution_service.asyncio.create_task",
                side_effect=lambda coro: coro.close(),
            ),
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 1
        assert (
            test_db.query(BackupPlanRun)
            .filter_by(
                backup_plan_id=plan.id, skip_reason="minimum_interval_not_elapsed"
            )
            .count()
            == 0
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "run_status, repository_statuses, held_back",
        [
            ("completed_with_warnings", ["skipped", "skipped"], False),
            ("completed_with_warnings", ["completed", "skipped"], True),
            ("completed_with_warnings", ["skipped", "completed_with_warnings"], True),
            ("completed", ["completed", "completed"], True),
            # no run ends this way; it pins that a repository has to have
            # succeeded, not merely to have run
            ("completed_with_warnings", ["failed", "cancelled"], False),
        ],
    )
    async def test_minimum_interval_counts_a_run_only_with_a_repository_that_succeeded(
        self, test_db, run_status, repository_statuses, held_back
    ):
        _set_plan(test_db, "pro")
        repos = [
            _create_repo(test_db, "Primary", "/repos/primary"),
            _create_repo(test_db, "Secondary", "/repos/secondary"),
        ]
        now = datetime(2026, 1, 2, 12, 0)
        plan = _create_scheduled_plan(
            test_db, repos, next_run=now - timedelta(minutes=1)
        )
        plan.schedule_mode = "availability"
        plan.availability_check_interval_minutes = 30
        plan.min_success_interval_minutes = 20 * 60
        test_db.add(
            BackupPlanRun(
                backup_plan_id=plan.id,
                trigger="schedule",
                status=run_status,
                started_at=now - timedelta(hours=1, minutes=5),
                completed_at=now - timedelta(hours=1),
                created_at=now - timedelta(hours=1, minutes=5),
                repositories=[
                    BackupPlanRunRepository(repository_id=repo.id, status=status)
                    for repo, status in zip(repos, repository_statuses)
                ],
            )
        )
        test_db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.source_locations_available",
                new=AsyncMock(return_value=AvailabilityDecision(True)),
            ),
            patch(
                "app.services.backup_plan_execution_service.asyncio.create_task",
                side_effect=lambda coro: coro.close(),
            ),
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == (0 if held_back else 1)
        skips = (
            test_db.query(BackupPlanRun)
            .filter_by(
                backup_plan_id=plan.id, skip_reason="minimum_interval_not_elapsed"
            )
            .count()
        )
        assert skips == (1 if held_back else 0)

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_skips_and_advances_paid_only_plan_after_downgrade(
        self, test_db
    ):
        _set_plan(test_db, "community")
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        now = datetime(2026, 1, 1, 2, 0)
        plan = _create_scheduled_plan(
            test_db,
            [repo_a, repo_b],
            next_run=now - timedelta(minutes=1),
        )

        with (
            patch(
                "app.services.backup_plan_execution_service._send_plan_required_notice",
                new_callable=AsyncMock,
            ),
            patch(
                "app.services.backup_plan_execution_service.asyncio.create_task",
                side_effect=lambda coro: coro.close(),
            ) as mock_create_task,
        ):
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        # no run starts: the only task is the one-time notice about the pause
        mock_create_task.assert_called_once()
        runs = test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).all()
        assert [(run.status, run.skip_reason) for run in runs] == [
            ("skipped", "plan_required")
        ]
        test_db.refresh(plan)
        assert plan.last_run is None
        assert plan.next_run > now

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_skips_plan_with_active_run(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 1, 2, 0)
        plan = _create_scheduled_plan(
            test_db,
            [repo],
            next_run=now - timedelta(minutes=1),
        )
        active_run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="manual",
            status="running",
            created_at=datetime.utcnow(),
        )
        test_db.add(active_run)
        test_db.commit()

        with patch(
            "app.services.backup_plan_execution_service.asyncio.create_task"
        ) as mock_create_task:
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        mock_create_task.assert_not_called()
        assert (
            test_db.query(BackupPlanRun).filter_by(backup_plan_id=plan.id).count() == 1
        )

    @pytest.mark.asyncio
    async def test_dispatch_due_runs_ignores_disabled_plan_schedule(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        now = datetime(2026, 1, 1, 2, 0)
        _create_scheduled_plan(
            test_db,
            [repo],
            schedule_enabled=False,
            next_run=now - timedelta(minutes=1),
        )

        with patch(
            "app.services.backup_plan_execution_service.asyncio.create_task"
        ) as mock_create_task:
            dispatched = await backup_plan_execution_service.dispatch_due_runs(
                test_db, now
            )

        assert dispatched == 0
        mock_create_task.assert_not_called()
        assert test_db.query(BackupPlanRun).count() == 0

    def test_cancel_backup_plan_run_marks_pending_children_cancelled(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo.id]),
            headers=admin_headers,
        )
        plan_id = create_response.json()["id"]
        run = BackupPlanRun(
            backup_plan_id=plan_id,
            trigger="manual",
            status="running",
            created_at=datetime.utcnow(),
        )
        test_db.add(run)
        test_db.flush()
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=repo.id,
                status="pending",
            )
        )
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/runs/{run.id}/cancel", headers=admin_headers
        )

        assert response.status_code == 200
        body = response.json()
        assert body["run"]["status"] == "cancelled"
        assert body["run"]["repositories"][0]["status"] == "cancelled"
        assert body["cancelled_repositories"] == 1

    def test_cancel_backup_plan_run_cancels_an_operation_backed_child(
        self, test_client: TestClient, admin_headers, test_db
    ):
        """Phase 8 children are operations, so the cancel has to reach the
        runner rather than the legacy backup_jobs row."""
        from app.database.models import Operation, OperationBackupDetails

        repo = _create_repo(test_db, "Primary", "/repos/primary")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo.id]),
            headers=admin_headers,
        )
        plan_id = create_response.json()["id"]
        run = BackupPlanRun(
            backup_plan_id=plan_id,
            trigger="manual",
            status="running",
            created_at=datetime.utcnow(),
        )
        test_db.add(run)
        test_db.flush()
        operation = Operation(
            repository_id=repo.id,
            kind="backup",
            category="backup",
            status="running",
            trigger="plan",
            priority=0,
            run_id="plan-run-1",
            backup_plan_run_id=run.id,
            params={"executor": "server"},
            started_at=datetime.utcnow(),
            created_at=datetime.utcnow(),
        )
        test_db.add(operation)
        test_db.flush()
        test_db.add(OperationBackupDetails(operation_id=operation.id))
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=repo.id,
                backup_operation_id=operation.id,
                status="running",
            )
        )
        test_db.commit()

        with patch(
            "app.services.backup_plan_execution_service.operation_runner.request_cancel",
            new=AsyncMock(return_value=True),
        ) as request_cancel:
            response = test_client.post(
                f"/api/backup-plans/runs/{run.id}/cancel", headers=admin_headers
            )

        assert response.status_code == 200
        request_cancel.assert_awaited_once_with(operation.id)
        body = response.json()
        assert body["run"]["status"] == "cancelled"
        assert body["run"]["repositories"][0]["status"] == "cancelled"
        assert body["cancelled_backup_jobs"] == 1
        assert body["processes_terminated"] == 1

    def test_cancel_backup_plan_run_preserves_completed_children(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        repo_c = _create_repo(test_db, "Tertiary", "/repos/tertiary")
        _set_plan(test_db, "pro")
        create_response = test_client.post(
            "/api/backup-plans/",
            json=_payload([repo_a.id, repo_b.id, repo_c.id]),
            headers=admin_headers,
        )
        assert create_response.status_code == 201
        plan_id = create_response.json()["id"]
        run = BackupPlanRun(
            backup_plan_id=plan_id,
            trigger="manual",
            status="running",
            created_at=datetime.utcnow(),
        )
        test_db.add(run)
        test_db.flush()
        completed_job = seed_job_operation(
            test_db,
            "backup",
            repository=repo_a.path,
            repository_id=repo_a.id,
            backup_plan_id=plan_id,
            backup_plan_run_id=run.id,
            status="completed",
            completed_at=datetime.utcnow(),
            created_at=datetime.utcnow(),
        )
        running_job = seed_job_operation(
            test_db,
            "backup",
            repository=repo_b.path,
            repository_id=repo_b.id,
            backup_plan_id=plan_id,
            backup_plan_run_id=run.id,
            status="running",
            created_at=datetime.utcnow(),
        )
        test_db.add_all(
            [
                BackupPlanRunRepository(
                    backup_plan_run_id=run.id,
                    repository_id=repo_a.id,
                    backup_operation_id=completed_job.id,
                    status="completed",
                    completed_at=datetime.utcnow(),
                ),
                BackupPlanRunRepository(
                    backup_plan_run_id=run.id,
                    repository_id=repo_b.id,
                    backup_operation_id=running_job.id,
                    status="running",
                ),
                BackupPlanRunRepository(
                    backup_plan_run_id=run.id,
                    repository_id=repo_c.id,
                    status="pending",
                ),
            ]
        )
        test_db.commit()

        # The runner owns the kill; the route only raises its flag.
        with patch(
            "app.services.operations.runner.operation_runner.request_cancel",
            new_callable=AsyncMock,
        ):
            response = test_client.post(
                f"/api/backup-plans/runs/{run.id}/cancel", headers=admin_headers
            )

        assert response.status_code == 200
        body = response.json()
        statuses = {
            child["repository_id"]: child["status"]
            for child in body["run"]["repositories"]
        }
        assert statuses[repo_a.id] == "completed"
        assert statuses[repo_b.id] == "cancelled"
        assert statuses[repo_c.id] == "cancelled"
        assert body["cancelled_repositories"] == 2
        test_db.refresh(completed_job)
        assert completed_job.status == "completed"
        # The running child's own operation is left to the runner, which owns
        # the kill and writes the terminal status (spec 7.7).

    def test_retry_failed_backup_plan_run_creates_failed_only_run_with_lineage(
        self, test_client: TestClient, admin_headers, test_db, admin_user
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/retry-primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/retry-secondary")
        plan, run = _create_execution_plan(test_db, [repo_a, repo_b])
        run.status = "failed"
        run.completed_at = datetime.utcnow()
        failed_job = seed_job_operation(
            test_db,
            "backup",
            repository=repo_a.path,
            repository_id=repo_a.id,
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            status="failed",
            completed_at=datetime.utcnow(),
            created_at=datetime.utcnow(),
        )
        completed_job = seed_job_operation(
            test_db,
            "backup",
            repository=repo_b.path,
            repository_id=repo_b.id,
            backup_plan_id=plan.id,
            backup_plan_run_id=run.id,
            status="completed",
            completed_at=datetime.utcnow(),
            created_at=datetime.utcnow(),
        )
        test_db.add_all([failed_job, completed_job])
        test_db.flush()
        failed_child = (
            test_db.query(BackupPlanRunRepository)
            .filter_by(backup_plan_run_id=run.id, repository_id=repo_a.id)
            .one()
        )
        failed_child.status = "failed"
        failed_child.completed_at = datetime.utcnow()
        failed_child.error_message = "repo failed"
        failed_child.backup_job_id = failed_job.id
        completed_child = (
            test_db.query(BackupPlanRunRepository)
            .filter_by(backup_plan_run_id=run.id, repository_id=repo_b.id)
            .one()
        )
        completed_child.status = "completed"
        completed_child.completed_at = datetime.utcnow()
        completed_child.backup_job_id = completed_job.id
        test_db.commit()

        def close_background_task(coro):
            coro.close()
            return None

        with patch(
            "app.services.backup_plan_execution_service.asyncio.create_task",
            side_effect=close_background_task,
        ) as create_task:
            response = test_client.post(
                f"/api/backup-plans/runs/{run.id}/retry",
                headers=admin_headers,
            )

        assert response.status_code == 202
        body = response.json()
        assert body["id"] != run.id
        assert body["backup_plan_id"] == plan.id
        assert body["trigger"] == "retry"
        assert body["status"] == "pending"
        assert body["retry_attempt"] == 2
        assert body["retry_original_run_id"] == run.id
        assert body["retry_source_run_id"] == run.id
        assert body["retry_requested_by_user_id"] == admin_user.id
        assert body["retry_requested_at"] is not None
        assert [child["repository_id"] for child in body["repositories"]] == [repo_a.id]

        test_db.refresh(run)
        assert run.status == "failed"
        retry_run = test_db.query(BackupPlanRun).filter_by(id=body["id"]).one()
        assert retry_run.trigger == "retry"
        assert retry_run.status == "pending"
        assert retry_run.retry_attempt == 2
        assert retry_run.retry_original_run_id == run.id
        assert retry_run.retry_source_run_id == run.id
        retry_children = (
            test_db.query(BackupPlanRunRepository)
            .filter_by(backup_plan_run_id=retry_run.id)
            .all()
        )
        assert [child.repository_id for child in retry_children] == [repo_a.id]

        lineage = (
            test_db.execute(text("SELECT * FROM backup_plan_run_retry_lineage"))
            .mappings()
            .one()
        )
        assert lineage["original_run_id"] == run.id
        assert lineage["retry_source_run_id"] == run.id
        assert lineage["attempt_number"] == 2
        assert lineage["requested_by_user_id"] == admin_user.id
        assert lineage["requested_at"] is not None
        assert lineage["created_run_id"] == retry_run.id
        snapshot = _json_snapshot(lineage["request_snapshot"])
        assert snapshot["kind"] == "backup_plan_run_retry"
        assert snapshot["mode"] == "failed_only"
        assert snapshot["source_run_status"] == "failed"
        assert snapshot["selected_repository_ids"] == [repo_a.id]
        assert snapshot["skipped_repository_ids"] == []
        assert snapshot["uses_current_plan_configuration"] is True
        create_task.assert_called_once()

    def test_retry_backup_plan_run_rejects_active_source_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Active Source", "/repos/retry-active-source")
        _plan, run = _create_execution_plan(test_db, [repo])
        run.status = "running"
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/runs/{run.id}/retry", headers=admin_headers
        )

        assert response.status_code == 400
        assert test_db.query(BackupPlanRun).count() == 1

    def test_retry_backup_plan_run_rejects_when_plan_has_active_run(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Active Plan", "/repos/retry-active-plan")
        plan, run = _create_execution_plan(test_db, [repo])
        run.status = "failed"
        run.completed_at = datetime.utcnow()
        child = (
            test_db.query(BackupPlanRunRepository)
            .filter_by(backup_plan_run_id=run.id, repository_id=repo.id)
            .one()
        )
        child.status = "failed"
        active_run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="manual",
            status="running",
            created_at=datetime.utcnow(),
        )
        test_db.add(active_run)
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/runs/{run.id}/retry", headers=admin_headers
        )

        assert response.status_code == 409
        assert test_db.query(BackupPlanRun).count() == 2

    def test_retry_backup_plan_run_requires_operator_access(
        self, test_client: TestClient, auth_headers, test_db
    ):
        repo = _create_repo(test_db, "Plan Permission", "/repos/retry-permission")
        _plan, run = _create_execution_plan(test_db, [repo])
        run.status = "failed"
        run.completed_at = datetime.utcnow()
        child = (
            test_db.query(BackupPlanRunRepository)
            .filter_by(backup_plan_run_id=run.id, repository_id=repo.id)
            .one()
        )
        child.status = "failed"
        test_db.commit()

        response = test_client.post(
            f"/api/backup-plans/runs/{run.id}/retry", headers=auth_headers
        )

        assert response.status_code == 403
        assert test_db.query(BackupPlanRun).count() == 1

    @pytest.mark.asyncio
    async def test_execute_plan_run_uses_plan_source_settings(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        plan = BackupPlan(
            name="Plan execution",
            enabled=True,
            source_type="local",
            source_directories=json.dumps(["/srv/project"]),
            exclude_patterns=json.dumps(["*.tmp"]),
            archive_name_template="{plan_name}-{repo_name}-{now}",
            compression="zstd,3",
            repository_run_mode="series",
            max_parallel_repositories=1,
            failure_behavior="continue",
            schedule_enabled=False,
            timezone="UTC",
            run_repository_scripts=False,
            run_prune_after=False,
            run_compact_after=False,
            run_check_after=False,
            check_max_duration=3600,
            prune_keep_hourly=0,
            prune_keep_daily=7,
            prune_keep_weekly=4,
            prune_keep_monthly=6,
            prune_keep_quarterly=0,
            prune_keep_yearly=1,
            created_at=datetime.utcnow(),
        )
        test_db.add(plan)
        test_db.flush()
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id,
                repository_id=repo.id,
                enabled=True,
                execution_order=1,
                created_at=datetime.utcnow(),
            )
        )
        run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="manual",
            status="pending",
            created_at=datetime.utcnow(),
        )
        test_db.add(run)
        test_db.flush()
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=repo.id,
                status="pending",
            )
        )
        test_db.commit()

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert repository == repo.path
            assert kwargs["source_directories"] == ["/srv/project"]
            assert kwargs["exclude_patterns_override"] == ["*.tmp", *APP_STATE_EXCLUDES]
            assert kwargs["compression_override"] == "zstd,3"
            assert kwargs["skip_hooks"] is True
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_uses_stable_archive_name_for_borg2_repo(
        self, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(
            test_db,
            "Primary Repo",
            "/repos/primary-borg2",
            borg_version=2,
        )
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            name="Monthly Plan",
            archive_name_template="{plan_name}-{repo_name}-{now}",
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert repository == repo.path
            assert kwargs["archive_name"] == "Monthly-Plan-Primary-Repo"
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_routes_agent_repository_through_agent_job(
        self, test_db
    ):
        agent = AgentMachine(
            name="Pi Agent",
            agent_id="agt_pi",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        repo = _create_repo(
            test_db,
            "Agent Repo",
            "/repos/agent",
            executor_type="agent",
            execution_target="local",
            agent_machine_id=agent.id,
            compression="zstd",
        )
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            name="Agent Plan",
            source_type="agent",
            source_directories=json.dumps(["/srv/project"]),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "agent",
                        "source_ssh_connection_id": None,
                        "agent_machine_id": agent.id,
                        "paths": ["/srv/project"],
                    }
                ]
            ),
            exclude_patterns=json.dumps(["*.tmp"]),
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["source_directories"] == ["/srv/project"]
            assert kwargs["exclude_patterns_override"] == ["*.tmp", *APP_STATE_EXCLUDES]
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            job.progress = 100
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        # Phase 8: the plan runner enqueues an agent backup; the runner's
        # executor owns the agent job and its payload.
        operation = (
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
                Operation.repository_id == repo.id,
            )
            .one()
        )
        details = test_db.get(OperationBackupDetails, operation.id)
        assert operation.params["executor"] == "agent"
        assert operation.execution_mode == "agent"
        assert details.route_strategy == "agent_direct"
        assert repo.source_directories is None
        link = (
            test_db.query(BackupPlanRunRepository)
            .filter(BackupPlanRunRepository.backup_plan_run_id == run.id)
            .one()
        )
        assert link.backup_operation_id == operation.id
        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_rejects_unsupported_route_before_backup_job(
        self, test_db
    ):
        agent = AgentMachine(
            name="Pi Agent",
            agent_id="agt_plan_runtime_reject",
            token_hash=get_password_hash("borgui_agent_secret"),
            token_prefix="borgui_agent_secret"[:20],
            status="online",
        )
        test_db.add(agent)
        test_db.commit()
        test_db.refresh(agent)
        repo = _create_repo(
            test_db,
            "Agent Repo",
            "/repos/agent",
            executor_type="agent",
            execution_target="agent",
            agent_machine_id=agent.id,
        )
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            name="Unsupported Agent Plan",
            source_type="local",
            source_directories=json.dumps(["/srv/project"]),
        )

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new_callable=AsyncMock,
            ) as wait_for_backup,
            patch.object(
                notification_service, "send_backup_failure", new=AsyncMock()
            ) as notify,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        # The backup never runs; the operation exists only to report that.
        wait_for_backup.assert_not_awaited()
        operation = (
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one()
        )
        assert operation.status == "failed"
        assert operation.started_at is not None
        assert (
            "backend.errors.backupPlans.serverSourceToAgentRepoUnsupported"
            in operation.error_message
        )
        notify.assert_awaited_once()
        child = (
            test_db.query(BackupPlanRunRepository)
            .filter(BackupPlanRunRepository.backup_plan_run_id == run.id)
            .one()
        )
        assert child.status == "failed"
        assert child.backup_operation_id == operation.id
        assert (
            "backend.errors.backupPlans.serverSourceToAgentRepoUnsupported"
            in child.error_message
        )

    @pytest.mark.asyncio
    async def test_execute_plan_run_uses_remote_plan_source_settings(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_connection = _create_ssh_connection(test_db)
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_type="remote",
            source_ssh_connection_id=source_connection.id,
            source_directories=json.dumps(["/home/tester/project"]),
            exclude_patterns=json.dumps(["node_modules"]),
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert repository == repo.path
            assert kwargs["source_directories"] == ["/home/tester/project"]
            assert kwargs["source_ssh_connection_id"] == source_connection.id
            assert kwargs["exclude_patterns_override"] == [
                "node_modules",
                *APP_STATE_EXCLUDES,
            ]
            job = resolve_backup_job(db, job_id)
            assert job.source_ssh_connection_id == source_connection.id
            assert job.backup_plan_id is not None
            assert job.backup_plan_run_id == run.id
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        backup_job = BackupJobFacade(
            test_db,
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one(),
        )
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert run.status == "completed"
        assert backup_job.source_ssh_connection_id == source_connection.id

    @pytest.mark.asyncio
    async def test_execute_plan_run_uses_remote_direct_for_same_ssh_source_and_repo(
        self, test_db
    ):
        source_connection = _create_ssh_connection(
            test_db,
            is_backup_source=True,
            borg_binary_path="/usr/local/bin/borg-wrapper",
        )
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        repo.repository_type = "ssh"
        repo.connection_id = source_connection.id
        test_db.commit()
        test_db.refresh(repo)
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_type="remote",
            source_ssh_connection_id=source_connection.id,
            source_directories=json.dumps(["/var/lib/docker/volumes/app"]),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "remote",
                        "source_ssh_connection_id": source_connection.id,
                        "agent_machine_id": None,
                        "paths": ["/var/lib/docker/volumes/app"],
                    }
                ]
            ),
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            assert job.route_strategy == "remote_direct"
            assert job.execution_mode == "remote_ssh"
            assert job.source_ssh_connection_id == source_connection.id
            assert kwargs["source_ssh_connection_id"] == source_connection.id
            assert kwargs["source_directories"] == ["/var/lib/docker/volumes/app"]
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        backup_job = BackupJobFacade(
            test_db,
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one(),
        )
        assert backup_job.route_strategy == "remote_direct"
        assert backup_job.execution_mode == "remote_ssh"

    @pytest.mark.parametrize("with_source_scripts", [False, True])
    @pytest.mark.asyncio
    async def test_execute_plan_run_passes_the_shared_connection_to_remote_direct_for_several_locations(
        self, test_db, with_source_scripts
    ):
        # Several locations on the repository's host make the plan "mixed"
        # with no plan-level connection; remote execution still needs the host.
        source_connection = _create_ssh_connection(test_db, is_backup_source=True)
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        repo.repository_type = "ssh"
        repo.connection_id = source_connection.id
        test_db.commit()
        test_db.refresh(repo)
        database_location = {
            "source_type": "remote",
            "source_ssh_connection_id": source_connection.id,
            "agent_machine_id": None,
            "paths": ["/var/backups/db"],
        }
        if with_source_scripts:
            pre_script = _create_script(test_db, "Dump database")
            script_path = Path(settings.data_dir) / "scripts" / pre_script.file_path
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("echo dump\n")
            database_location["database"] = {
                "template_id": "postgresql",
                "engine": "PostgreSQL",
                "display_name": "App database",
                "capture_mode": "dump",
                "dump_path": "/var/backups/db",
                "backup_paths": ["/var/backups/db"],
                "script_execution_target": "source",
                "pre_backup_script_id": pre_script.id,
                "pre_backup_script_parameters": {},
            }
        source_locations = [
            database_location,
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_connection.id,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
        ]
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_type="mixed",
            source_ssh_connection_id=None,
            source_directories=json.dumps(["/var/backups/db", "/srv/app"]),
            source_locations=json.dumps(source_locations),
        )
        calls = []

        async def fake_remote_source_script(*, source_connection, context, **kwargs):
            calls.append(("script", source_connection.id))
            return {
                "success": True,
                "exit_code": 0,
                "stdout": "dump",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            calls.append(
                (
                    "backup",
                    job.route_strategy,
                    job.source_ssh_connection_id,
                    kwargs["source_ssh_connection_id"],
                    kwargs["source_directories"],
                )
            )
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_remote_source_script",
                side_effect=fake_remote_source_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        backup_call = (
            "backup",
            "remote_direct",
            source_connection.id,
            source_connection.id,
            ["/var/backups/db", "/srv/app"],
        )
        if with_source_scripts:
            assert calls == [("script", source_connection.id), backup_call]
        else:
            assert calls == [backup_call]

    @pytest.mark.asyncio
    async def test_execute_multi_repository_plan_routes_each_repository(self, test_db):
        source_connection = _create_ssh_connection(
            test_db,
            host="source.example",
            is_backup_source=True,
            borg_binary_path="/usr/local/bin/borg-wrapper",
        )
        other_connection = _create_ssh_connection(
            test_db,
            host="other.example",
            is_backup_source=True,
        )
        direct_repo = _create_repo(
            test_db,
            "Direct",
            "/repos/direct",
            connection_id=source_connection.id,
        )
        direct_repo.repository_type = "ssh"
        fallback_repo = _create_repo(
            test_db,
            "Fallback",
            "ssh://borg@other.example/repos/fallback",
            connection_id=other_connection.id,
        )
        fallback_repo.repository_type = "ssh"
        test_db.commit()
        _plan, run = _create_execution_plan(
            test_db,
            [direct_repo, fallback_repo],
            source_type="remote",
            source_ssh_connection_id=source_connection.id,
            source_directories=json.dumps(["/srv/app"]),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "remote",
                        "source_ssh_connection_id": source_connection.id,
                        "agent_machine_id": None,
                        "paths": ["/srv/app"],
                    }
                ]
            ),
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            assert job.source_ssh_connection_id == source_connection.id
            assert kwargs["source_ssh_connection_id"] == source_connection.id
            assert kwargs["source_locations"] == [
                {
                    "source_type": "remote",
                    "source_ssh_connection_id": source_connection.id,
                    "agent_machine_id": None,
                    "paths": ["/srv/app"],
                }
            ]
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        jobs = {
            operation.repository_id: BackupJobFacade(test_db, operation)
            for operation in test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .all()
        }
        assert jobs[direct_repo.id].route_strategy == "remote_direct"
        assert jobs[direct_repo.id].execution_mode == "remote_ssh"
        assert (
            jobs[fallback_repo.id].route_strategy == "server_sshfs_pull_then_borg_ssh"
        )
        assert jobs[fallback_repo.id].execution_mode == "local"

    @pytest.mark.asyncio
    async def test_execute_plan_run_wraps_repositories_with_plan_scripts(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Source")
        post_script = _create_script(test_db, "Cleanup Source")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            pre_backup_script_id=pre_script.id,
            post_backup_script_id=post_script.id,
        )
        calls = []

        async def fake_plan_script(run_id, context, *, hook_type, backup_result=None):
            calls.append((hook_type, backup_result))
            return True, None

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository))
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert calls == [
            ("pre-backup", None),
            ("backup", repo.path),
            ("post-backup", "success"),
        ]
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_runs_plan_script_hooks_in_order(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        first_pre = _create_script(test_db, "Prepare One")
        second_pre = _create_script(test_db, "Prepare Two")
        success_post = _create_script(test_db, "Success Cleanup", run_on="success")
        failure_post = _create_script(test_db, "Failure Cleanup", run_on="failure")
        plan, run = _create_execution_plan(test_db, [repo])
        test_db.add_all(
            [
                BackupPlanScript(
                    backup_plan_id=plan.id,
                    script_id=second_pre.id,
                    hook_type="pre-backup",
                    execution_order=2,
                    enabled=True,
                ),
                BackupPlanScript(
                    backup_plan_id=plan.id,
                    script_id=first_pre.id,
                    hook_type="pre-backup",
                    execution_order=1,
                    enabled=True,
                ),
                BackupPlanScript(
                    backup_plan_id=plan.id,
                    script_id=failure_post.id,
                    hook_type="post-backup",
                    execution_order=1,
                    enabled=True,
                    custom_run_on="failure",
                ),
                BackupPlanScript(
                    backup_plan_id=plan.id,
                    script_id=success_post.id,
                    hook_type="post-backup",
                    execution_order=2,
                    enabled=True,
                    custom_run_on="success",
                ),
            ]
        )
        test_db.commit()
        calls = []

        async def fake_plan_script(
            run_id,
            context,
            *,
            hook_type,
            backup_result=None,
            script_id=None,
            **kwargs,
        ):
            calls.append((hook_type, script_id, backup_result))
            return True, None

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository, None))
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        assert calls == [
            ("pre-backup", first_pre.id, None),
            ("pre-backup", second_pre.id, None),
            ("backup", repo.path, None),
            ("post-backup", success_post.id, "success"),
        ]

    @pytest.mark.asyncio
    async def test_execute_plan_run_explicit_hooks_all_disabled(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        legacy_pre = _create_script(test_db, "Legacy Prepare")
        disabled_pre = _create_script(test_db, "Disabled Prepare")
        plan, run = _create_execution_plan(
            test_db,
            [repo],
            pre_backup_script_id=legacy_pre.id,
        )
        test_db.add(
            BackupPlanScript(
                backup_plan_id=plan.id,
                script_id=disabled_pre.id,
                hook_type="pre-backup",
                execution_order=1,
                enabled=False,
            )
        )
        test_db.commit()
        calls = []

        async def fake_plan_script(
            run_id,
            context,
            *,
            hook_type,
            backup_result=None,
            script_id=None,
            **kwargs,
        ):
            calls.append((hook_type, script_id, backup_result))
            return True, None

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository, None))
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert calls == [("backup", repo.path, None)]
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_continues_after_allowed_pre_script_failure(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        allowed_failure = _create_script(test_db, "Optional Prepare")
        required_prepare = _create_script(test_db, "Required Prepare")
        plan, run = _create_execution_plan(test_db, [repo])
        test_db.add_all(
            [
                BackupPlanScript(
                    backup_plan_id=plan.id,
                    script_id=allowed_failure.id,
                    hook_type="pre-backup",
                    execution_order=1,
                    enabled=True,
                    continue_on_error=True,
                ),
                BackupPlanScript(
                    backup_plan_id=plan.id,
                    script_id=required_prepare.id,
                    hook_type="pre-backup",
                    execution_order=2,
                    enabled=True,
                    continue_on_error=False,
                ),
            ]
        )
        test_db.commit()
        calls = []

        async def fake_plan_script(
            run_id,
            context,
            *,
            hook_type,
            backup_result=None,
            script_id=None,
            **kwargs,
        ):
            calls.append((hook_type, script_id, backup_result))
            if script_id == allowed_failure.id:
                return False, "optional prepare failed"
            return True, None

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository, None))
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert calls == [
            ("pre-backup", allowed_failure.id, None),
            ("pre-backup", required_prepare.id, None),
            ("backup", repo.path, None),
        ]
        # The backup still runs, but the tolerated pre-script failure is surfaced
        # as a warning on the run instead of being silently swallowed.
        assert run.status == "completed_with_warnings"
        assert run.error_message == "optional prepare failed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_skips_repositories_after_pre_script_skip_failure(
        self, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        skip_script = _create_script(test_db, "Optional Prepare")
        plan, run = _create_execution_plan(test_db, [repo_a, repo_b])
        test_db.add(
            BackupPlanScript(
                backup_plan_id=plan.id,
                script_id=skip_script.id,
                hook_type="pre-backup",
                execution_order=1,
                enabled=True,
                skip_on_failure=True,
            )
        )
        test_db.commit()
        calls = []

        async def fake_plan_script(
            run_id,
            context,
            *,
            hook_type,
            backup_result=None,
            script_id=None,
            **kwargs,
        ):
            calls.append((hook_type, script_id, backup_result))
            return False, "optional prepare skipped backup"

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository, None))

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        statuses = {child.repository_id: child.status for child in run.repositories}
        assert calls == [("pre-backup", skip_script.id, None)]
        assert statuses == {repo_a.id: "skipped", repo_b.id: "skipped"}
        assert run.status == "completed_with_warnings"
        assert run.error_message == "optional prepare skipped backup"

    @staticmethod
    def _record_broadcasts():
        """Patch the operation.updated broadcast of the plan service and
        return the patcher and the (id, kind, status) of each broadcast."""
        broadcast = []

        async def record(operation, db=None):
            broadcast.append((operation.id, operation.kind, operation.status))

        patcher = patch(
            "app.services.backup_plan_execution_service.broadcast_operation_updated",
            new=record,
        )
        return patcher, broadcast

    async def _run_with_failing_pre_script(self, test_db, run, error, **patches):
        """Execute `run` with a plan pre-backup script that fails with `error`
        and return the backup-failure notification mock."""

        async def fake_plan_script(run_id, context, *, hook_type, **kwargs):
            return False, error

        async def no_backup(*args, **kwargs):
            raise AssertionError("the failed pre-backup script stops the backup")

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=patches.get("plan_script", fake_plan_script),
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(no_backup),
            ),
            patch.object(
                notification_service,
                "send_backup_failure",
                new=patches.get("notify", AsyncMock()),
            ) as notify,
        ):
            await backup_plan_execution_service.execute_run(run.id)
        test_db.expire_all()
        return notify

    @pytest.mark.asyncio
    async def test_pre_script_failure_leaves_a_failed_backup_operation(self, test_db):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo_a, repo_b], pre_backup_script_id=script.id
        )

        patcher, broadcast = self._record_broadcasts()
        with patcher:
            notify = await self._run_with_failing_pre_script(
                test_db, run, "dump exited with 2"
            )

        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert run.status == "failed"
        assert run.error_message == "dump exited with 2"
        operations = test_db.query(Operation).order_by(Operation.id).all()
        assert [op.repository_id for op in operations] == [repo_a.id, repo_b.id]
        for op in operations:
            assert (op.kind, op.status, op.trigger) == ("backup", "failed", "plan")
            assert op.backup_plan_run_id == run.id
            assert op.error_message == "dump exited with 2"
            assert op.started_at is not None
            assert op.completed_at is not None
        links = {
            child.repository_id: (child.status, child.backup_operation_id)
            for child in run.repositories
        }
        assert links == {
            repo_a.id: ("failed", operations[0].id),
            repo_b.id: ("failed", operations[1].id),
        }
        assert [call.args[1:] for call in notify.await_args_list] == [
            (repo_a.path, "dump exited with 2", operations[0].id, "Plan execution"),
            (repo_b.path, "dump exited with 2", operations[1].id, "Plan execution"),
        ]
        # the runner never saw these rows, so the plan announces them itself
        assert broadcast == [
            (operations[0].id, "backup", "failed"),
            (operations[1].id, "backup", "failed"),
        ]

    @pytest.mark.asyncio
    async def test_a_failed_broadcast_still_sends_every_notification(self, test_db):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo_a, repo_b], pre_backup_script_id=script.id
        )

        async def broken_broadcast(operation, db=None):
            raise RuntimeError("event manager gone")

        with patch(
            "app.services.backup_plan_execution_service.broadcast_operation_updated",
            new=broken_broadcast,
        ):
            notify = await self._run_with_failing_pre_script(
                test_db, run, "dump exited with 2"
            )

        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert (run.status, run.error_message) == ("failed", "dump exited with 2")
        assert [call.args[1] for call in notify.await_args_list] == [
            repo_a.path,
            repo_b.path,
        ]

    @pytest.mark.asyncio
    async def test_a_broadcast_that_aborts_the_session_still_sends_every_notification(
        self, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo_a, repo_b], pre_backup_script_id=script.id
        )
        delivered = []

        async def aborting_broadcast(operation, db=None):
            # the broadcaster swallows its own failures, so the session it
            # was handed comes back with the failed flush still pending
            assert db is not None
            with pytest.raises(IntegrityError):
                db.add(Operation())
                db.flush()

        async def notify(db, repository_path, *args):
            delivered.append(
                db.query(Repository).filter_by(path=repository_path).one().id
            )

        with patch(
            "app.services.backup_plan_execution_service.broadcast_operation_updated",
            new=aborting_broadcast,
        ):
            await self._run_with_failing_pre_script(
                test_db, run, "dump exited with 2", notify=notify
            )

        assert delivered == [repo_a.id, repo_b.id]

    @pytest.mark.asyncio
    async def test_source_pre_script_failure_leaves_a_failed_backup_operation(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(test_db, [repo])

        async def fake_source_scripts(run_id, context, *, hook_type, **kwargs):
            return False, "database dump failed"

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_source_scripts",
                side_effect=fake_source_scripts,
            ),
            patch.object(
                notification_service, "send_backup_failure", new=AsyncMock()
            ) as notify,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        operation = test_db.query(Operation).one()
        child = test_db.query(BackupPlanRunRepository).one()
        assert (operation.kind, operation.status) == ("backup", "failed")
        assert operation.error_message == "database dump failed"
        assert operation.backup_plan_run_id == run.id
        assert operation.started_at is not None
        assert (child.status, child.backup_operation_id) == ("failed", operation.id)
        notify.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pre_script_failure_of_a_cancelled_run_leaves_it_cancelled(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo], pre_backup_script_id=script.id
        )

        async def cancelled_plan_script(run_id, context, *, hook_type, **kwargs):
            # A cancellation reaches the plan runner as a failed script.
            await backup_plan_execution_service.cancel_run(test_db, run_id)
            return False, "script was cancelled"

        notify = await self._run_with_failing_pre_script(
            test_db, run, "unused", plan_script=cancelled_plan_script
        )

        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert run.status == "cancelled"
        assert [child.status for child in run.repositories] == ["cancelled"]
        # the backup whose slot the script ran in is cancelled, not failed
        assert [op.status for op in test_db.query(Operation)] == ["cancelled"]
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_pre_script_failure_survives_a_failing_notification(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo], pre_backup_script_id=script.id
        )

        await self._run_with_failing_pre_script(
            test_db,
            run,
            "dump exited with 2",
            notify=AsyncMock(side_effect=RuntimeError("smtp down")),
        )

        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert run.status == "failed"
        assert run.error_message == "dump exited with 2"
        assert test_db.query(Operation).one().status == "failed"

    @pytest.mark.asyncio
    async def test_pre_script_failure_notifies_after_a_notification_broke_the_session(
        self, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo_a, repo_b], pre_backup_script_id=script.id
        )
        delivered = []

        async def notify(db, repository_path, *args):
            if not delivered:
                delivered.append(None)
                # a failed flush leaves the session unusable until a rollback
                db.add(Operation())
                db.flush()
            delivered.append(db.query(Repository).filter_by(path=repository_path).one())

        await self._run_with_failing_pre_script(
            test_db, run, "dump exited with 2", notify=notify
        )

        assert [repo and repo.id for repo in delivered] == [None, repo_b.id]

    @pytest.mark.asyncio
    async def test_refused_admission_leaves_a_failed_backup_operation(self, test_db):
        broadcast_patcher, broadcast = self._record_broadcasts()
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        _plan, run = _create_execution_plan(test_db, [repo_a, repo_b])

        async def refuse_primary(db, repo, *args, **kwargs):
            if repo.id == repo_a.id:
                raise RuntimeError("check is active on the repository")

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service"
                ".admit_repository_with_read_work_wait",
                side_effect=refuse_primary,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(
                notification_service, "send_backup_failure", new=AsyncMock()
            ) as notify,
            broadcast_patcher,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        operations = {
            op.repository_id: op
            for op in test_db.query(Operation).filter_by(kind="backup")
        }
        refused = operations[repo_a.id]
        assert refused.status == "failed"
        assert refused.error_message == "check is active on the repository"
        assert refused.started_at is not None
        assert refused.backup_plan_run_id == run.id
        assert operations[repo_b.id].status == "completed"
        links = {
            child.repository_id: (child.status, child.backup_operation_id)
            for child in test_db.query(BackupPlanRunRepository).all()
        }
        assert links == {
            repo_a.id: ("failed", refused.id),
            repo_b.id: ("completed", operations[repo_b.id].id),
        }
        assert [call.args[1:4] for call in notify.await_args_list] == [
            (repo_a.path, "check is active on the repository", refused.id)
        ]
        assert broadcast == [(refused.id, "backup", "failed")]

    @pytest.mark.asyncio
    async def test_failure_after_the_backup_was_created_adds_no_second_operation(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(test_db, [repo])

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch(
                "app.services.backup_plan_execution_service.refresh_backup_job",
                side_effect=RuntimeError("lost the runner"),
            ),
            patch.object(
                notification_service, "send_backup_failure", new=AsyncMock()
            ) as notify,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        operation = test_db.query(Operation).filter_by(kind="backup").one()
        child = test_db.query(BackupPlanRunRepository).one()
        assert (child.status, child.backup_operation_id) == ("failed", operation.id)
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_wait_that_fails_waits_again_for_the_backup(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(test_db, [repo])
        waits = []

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        completing_wait = _plan_backup_seam(fake_execute_backup)

        sessions = []
        log_run_ids = []

        async def flaky_wait(db, operation_id, **kwargs):
            # The callback of each wait reads the run's current state.
            waits.append(kwargs["is_cancelled"]())
            sessions.append(db)
            log_run_ids.append(structlog.contextvars.get_contextvars().get("run_id"))
            if len(waits) < 3:
                raise _locked_database()
            return await completing_wait(db, operation_id, **kwargs)

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=flaky_wait,
            ),
            patch(
                "app.services.operations.backup_facade.asyncio.sleep",
                new=AsyncMock(),
            ) as sleep,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        operation = test_db.query(Operation).filter_by(kind="backup").one()
        child = test_db.query(BackupPlanRunRepository).one()
        test_db.refresh(run)
        # Every wait still honours a cancelled run, and each one polls on a
        # session of its own, so a failed read taints none of the others.
        assert waits == [False, False, False]
        # Every line logged while waiting names the run.
        assert log_run_ids == [run.id, run.id, run.id]
        assert "run_id" not in structlog.contextvars.get_contextvars()
        assert len({id(session) for session in sessions}) == 3
        # Each one was closed when its wait ended.
        assert all(not session.in_transaction() for session in sessions)
        assert all(len(session.identity_map) == 0 for session in sessions)
        assert [call.args for call in sleep.await_args_list] == [(2.0,), (4.0,)]
        assert (child.status, child.backup_operation_id) == (
            "completed",
            operation.id,
        )
        assert (run.status, operation.status) == ("completed", "completed")

    @pytest.mark.asyncio
    async def test_a_failed_wait_leaves_the_repository_to_its_backup_outcome(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(test_db, [repo])
        waits = []

        async def wait(db, operation_id, **kwargs):
            waits.append(operation_id)
            if len(waits) < 7:
                raise _locked_database()
            operation = db.get(Operation, operation_id)
            operation.status = "failed"
            operation.error_message = "borg exited with 2"
            operation.completed_at = datetime.utcnow()
            db.commit()
            return "failed"

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=wait,
            ),
            patch(
                "app.services.operations.backup_facade.asyncio.sleep",
                new=AsyncMock(),
            ) as sleep,
            patch.object(
                notification_service, "send_backup_failure", new=AsyncMock()
            ) as notify,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        operation = test_db.query(Operation).filter_by(kind="backup").one()
        child = test_db.query(BackupPlanRunRepository).one()
        test_db.refresh(run)
        # The backoff doubles up to its cap.
        assert [call.args[0] for call in sleep.await_args_list] == [
            2.0,
            4.0,
            8.0,
            16.0,
            30.0,
            30.0,
        ]
        # The repository fails with its backup's reason, not the read error;
        # the backup's own failure path reports it.
        assert (child.status, child.error_message) == ("failed", "borg exited with 2")
        assert (run.status, operation.status) == ("failed", "failed")
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_error_that_is_not_the_database_fails_the_repository_at_once(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(test_db, [repo])
        waits = []

        async def broken_wait(db, operation_id, **kwargs):
            waits.append(operation_id)
            raise TypeError("is_cancelled() takes 0 positional arguments")

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=broken_wait,
            ),
            patch(
                "app.services.operations.backup_facade.asyncio.sleep",
                new=AsyncMock(),
            ) as sleep,
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        child = test_db.query(BackupPlanRunRepository).one()
        test_db.refresh(run)
        # Waiting cannot cure a programming error; retrying it would keep
        # the run active and every later run of the plan skipped.
        assert len(waits) == 1
        sleep.assert_not_awaited()
        assert child.status == "failed"
        assert "is_cancelled() takes 0 positional arguments" in child.error_message
        assert run.status == "failed"

    @pytest.mark.asyncio
    async def test_pre_script_failure_shows_on_the_dashboard_until_a_backup_completes(
        self, test_client: TestClient, admin_headers, test_db
    ):
        from app.api.dashboard import SystemMetrics

        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Dump Database")
        _plan, run = _create_execution_plan(
            test_db, [repo], pre_backup_script_id=script.id
        )
        await self._run_with_failing_pre_script(test_db, run, "dump exited with 2")
        failed = test_db.query(Operation).one()

        def overview() -> dict:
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
                response = test_client.get(
                    "/api/dashboard/overview", headers=admin_headers
                )
            assert response.status_code == 200, response.text
            return response.json()

        data = overview()
        assert [
            (item["id"], item["type"], item["repository"], item["error"])
            for item in data["current_failures"]
        ] == [(failed.id, "backup", "Primary", "dump exited with 2")]
        assert [
            (cell["type"], cell["total"], cell["failed"])
            for cell in data["activity_timeline"]
        ] == [("backup", 1, 1)]

        # after the failure, but not after the server's now: the window
        # ends there
        later = datetime.utcnow()
        seed_job_operation(
            test_db,
            "backup",
            repository_id=repo.id,
            status="completed",
            started_at=later,
            completed_at=later,
        )
        test_db.commit()

        assert overview()["current_failures"] == []

    @pytest.mark.asyncio
    async def test_execute_plan_run_records_plan_script_executions(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Source")
        post_script = _create_script(test_db, "Cleanup Source")
        plan, run = _create_execution_plan(
            test_db,
            [repo],
            pre_backup_script_id=pre_script.id,
            post_backup_script_id=post_script.id,
        )
        for script in (pre_script, post_script):
            script_path = Path(settings.data_dir) / "scripts" / script.file_path
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("echo plan script\n")

        async def fake_execute_script(script, timeout, env, context):
            hook_type = "pre-backup" if ":pre-backup:" in context else "post-backup"
            assert env["BORG_UI_BACKUP_PLAN_ID"] == str(plan.id)
            assert env["BORG_UI_BACKUP_PLAN_RUN_ID"] == str(run.id)
            return {
                "success": True,
                "exit_code": 0,
                "stdout": f"{hook_type} stdout",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.execute_script",
                side_effect=fake_execute_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        executions = (
            test_db.query(ScriptExecution)
            .filter(ScriptExecution.backup_plan_run_id == run.id)
            .order_by(ScriptExecution.id.asc())
            .all()
        )
        assert [execution.hook_type for execution in executions] == [
            "pre-backup",
            "post-backup",
        ]
        assert {execution.backup_plan_id for execution in executions} == {plan.id}
        assert [execution.status for execution in executions] == [
            "completed",
            "completed",
        ]
        assert executions[0].stdout == "pre-backup stdout"
        assert executions[1].stdout == "post-backup stdout"

    @pytest.mark.asyncio
    async def test_plan_script_env_includes_database_source_metadata(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Database")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            pre_backup_script_id=pre_script.id,
            source_directories=json.dumps(
                ["/var/tmp/borg-ui/database-dumps/postgresql"]
            ),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "local",
                        "source_ssh_connection_id": None,
                        "agent_machine_id": None,
                        "paths": ["/var/tmp/borg-ui/database-dumps/postgresql"],
                        "database": {
                            "template_id": "postgresql",
                            "engine": "PostgreSQL",
                            "display_name": "PostgreSQL database",
                            "backup_strategy": "logical_dump",
                            "detected_source_path": "/var/lib/postgresql/16/main",
                            "detection_label": "This Borg UI server",
                            "capture_mode": "dump",
                            "dump_path": "/var/tmp/borg-ui/database-dumps/postgresql",
                            "backup_paths": [
                                "/var/tmp/borg-ui/database-dumps/postgresql"
                            ],
                            "script_execution_target": "source",
                        },
                    }
                ]
            ),
        )
        script_path = Path(settings.data_dir) / "scripts" / pre_script.file_path
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("echo prepare database\n")

        async def fake_execute_script(script, timeout, env, context):
            assert env["BORG_UI_DB_TEMPLATE_ID"] == "postgresql"
            assert env["BORG_UI_DB_ENGINE"] == "PostgreSQL"
            assert env["BORG_UI_DB_CAPTURE_MODE"] == "dump"
            assert env["BORG_UI_DB_SOURCE_PATH"] == "/var/lib/postgresql/16/main"
            assert (
                env["BORG_UI_DB_DUMP_DIR"]
                == "/var/tmp/borg-ui/database-dumps/postgresql"
            )
            assert json.loads(env["BORG_UI_DB_BACKUP_PATHS"]) == [
                "/var/tmp/borg-ui/database-dumps/postgresql"
            ]
            assert env["BORG_UI_DB_SCRIPT_EXECUTION_TARGET"] == "source"
            return {
                "success": True,
                "exit_code": 0,
                "stdout": "prepared",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.execute_script",
                side_effect=fake_execute_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        execution = (
            test_db.query(ScriptExecution)
            .filter(ScriptExecution.backup_plan_run_id == run.id)
            .one()
        )
        assert execution.status == "completed"

    @pytest.mark.asyncio
    async def test_database_source_scripts_run_per_source_with_parameters(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(
            test_db,
            "Prepare SQLite backup",
            parameters=json.dumps(
                [
                    {
                        "name": "SQLITE_DATABASE_PATH",
                        "type": "text",
                        "default": "",
                        "description": "",
                        "required": True,
                    },
                    {
                        "name": "SQLITE_DUMP_DIR",
                        "type": "text",
                        "default": "",
                        "description": "",
                        "required": True,
                    },
                ]
            ),
        )
        post_script = _create_script(
            test_db,
            "Clean SQLite backup",
            parameters=json.dumps(
                [
                    {
                        "name": "SQLITE_DUMP_DIR",
                        "type": "text",
                        "default": "",
                        "description": "",
                        "required": True,
                    }
                ]
            ),
        )
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/tmp/borg-ui/database-dumps/sqlite/app-a"],
                "database": {
                    "template_id": "sqlite",
                    "engine": "SQLite",
                    "display_name": "App A SQLite",
                    "backup_strategy": "online_backup",
                    "detected_source_path": "/srv/app-a/app.db",
                    "capture_mode": "dump",
                    "dump_path": "/var/tmp/borg-ui/database-dumps/sqlite/app-a",
                    "backup_paths": ["/var/tmp/borg-ui/database-dumps/sqlite/app-a"],
                    "script_execution_target": "source",
                    "pre_backup_script_id": pre_script.id,
                    "post_backup_script_id": post_script.id,
                    "pre_backup_script_parameters": {
                        "SQLITE_DATABASE_PATH": "/srv/app-a/app.db",
                        "SQLITE_DUMP_DIR": "/var/tmp/borg-ui/database-dumps/sqlite/app-a",
                    },
                    "post_backup_script_parameters": {
                        "SQLITE_DUMP_DIR": "/var/tmp/borg-ui/database-dumps/sqlite/app-a"
                    },
                    "script_execution_order": 2,
                },
            },
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/tmp/borg-ui/database-dumps/sqlite/app-b"],
                "database": {
                    "template_id": "sqlite",
                    "engine": "SQLite",
                    "display_name": "App B SQLite",
                    "backup_strategy": "online_backup",
                    "detected_source_path": "/srv/app-b/app.db",
                    "capture_mode": "dump",
                    "dump_path": "/var/tmp/borg-ui/database-dumps/sqlite/app-b",
                    "backup_paths": ["/var/tmp/borg-ui/database-dumps/sqlite/app-b"],
                    "script_execution_target": "source",
                    "pre_backup_script_id": pre_script.id,
                    "pre_backup_script_parameters": {
                        "SQLITE_DATABASE_PATH": "/srv/app-b/app.db",
                        "SQLITE_DUMP_DIR": "/var/tmp/borg-ui/database-dumps/sqlite/app-b",
                    },
                    "script_execution_order": 1,
                },
            },
        ]
        plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_directories=json.dumps(
                [
                    "/var/tmp/borg-ui/database-dumps/sqlite/app-a",
                    "/var/tmp/borg-ui/database-dumps/sqlite/app-b",
                ]
            ),
            source_locations=json.dumps(source_locations),
        )
        for script in (pre_script, post_script):
            script_path = Path(settings.data_dir) / "scripts" / script.file_path
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("echo source script\n")
        calls = []

        async def fake_execute_script(script, timeout, env, context):
            calls.append(
                (
                    "script",
                    context,
                    env.get("BORG_UI_DB_DISPLAY_NAME"),
                    env.get("SQLITE_DATABASE_PATH"),
                    env.get("SQLITE_DUMP_DIR"),
                )
            )
            return {
                "success": True,
                "exit_code": 0,
                "stdout": "source script",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository))
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.execute_script",
                side_effect=fake_execute_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        assert calls == [
            (
                "script",
                f"backup-plan:{plan.id}:source-pre-backup:script:{pre_script.id}:source:1",
                "App B SQLite",
                "/srv/app-b/app.db",
                "/var/tmp/borg-ui/database-dumps/sqlite/app-b",
            ),
            (
                "script",
                f"backup-plan:{plan.id}:source-pre-backup:script:{pre_script.id}:source:2",
                "App A SQLite",
                "/srv/app-a/app.db",
                "/var/tmp/borg-ui/database-dumps/sqlite/app-a",
            ),
            ("backup", repo.path),
            (
                "script",
                f"backup-plan:{plan.id}:source-post-backup:script:{post_script.id}:source:2",
                "App A SQLite",
                None,
                "/var/tmp/borg-ui/database-dumps/sqlite/app-a",
            ),
        ]
        test_db.expire_all()
        executions = (
            test_db.query(ScriptExecution)
            .filter(ScriptExecution.backup_plan_run_id == run.id)
            .order_by(ScriptExecution.id.asc())
            .all()
        )
        assert [execution.hook_type for execution in executions] == [
            "source-pre-backup",
            "source-pre-backup",
            "source-post-backup",
        ]

    @pytest.mark.asyncio
    async def test_container_source_scripts_run_per_source_with_parameters(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(
            test_db,
            "Export Docker container",
            parameters=json.dumps(
                [
                    {
                        "name": "CONTAINER_EXPORT_FORMAT",
                        "type": "text",
                        "default": "",
                        "description": "",
                        "required": True,
                    }
                ]
            ),
        )
        post_script = _create_script(
            test_db,
            "Clean Docker export",
            parameters=json.dumps(
                [
                    {
                        "name": "CLEAN_EXPORT",
                        "type": "text",
                        "default": "",
                        "description": "",
                        "required": True,
                    }
                ]
            ),
        )
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/var/tmp/borg-ui/container-exports/postgres"],
                "container": {
                    "container_name": "postgres",
                    "display_name": "Postgres service",
                    "image": "postgres:16",
                    "backup_mode": "export",
                    "export_path": "/var/tmp/borg-ui/container-exports/postgres",
                    "script_execution_target": "source",
                    "pre_backup_script_id": pre_script.id,
                    "post_backup_script_id": post_script.id,
                    "pre_backup_script_parameters": {
                        "CONTAINER_EXPORT_FORMAT": "tar",
                    },
                    "post_backup_script_parameters": {
                        "CLEAN_EXPORT": "yes",
                    },
                    "script_execution_order": 1,
                },
            }
        ]
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_directories=json.dumps(
                ["/var/tmp/borg-ui/container-exports/postgres"]
            ),
            source_locations=json.dumps(source_locations),
        )
        for script in (pre_script, post_script):
            script_path = Path(settings.data_dir) / "scripts" / script.file_path
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("echo container source script\n")
        calls = []

        async def fake_execute_script(script, timeout, env, context):
            calls.append(
                (
                    "script",
                    context,
                    env.get("BORG_UI_CONTAINER_NAME"),
                    env.get("BORG_UI_CONTAINER_DISPLAY_NAME"),
                    env.get("BORG_UI_CONTAINER_IMAGE"),
                    env.get("BORG_UI_CONTAINER_EXPORT_DIR"),
                    env.get("BORG_UI_CONTAINER_BACKUP_MODE"),
                    env.get("BORG_UI_CONTAINER_BACKUP_PATHS"),
                    env.get("BORG_UI_CONTAINER_SCRIPT_EXECUTION_TARGET"),
                    env.get("BORG_UI_CONTAINER_SOURCE_INDEX"),
                    env.get("CONTAINER_EXPORT_FORMAT"),
                    env.get("CLEAN_EXPORT"),
                )
            )
            return {
                "success": True,
                "exit_code": 0,
                "stdout": "container source script",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            calls.append(("backup", repository))
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.execute_script",
                side_effect=fake_execute_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        assert calls == [
            (
                "script",
                f"backup-plan:{_plan.id}:source-pre-backup:script:{pre_script.id}:source:1",
                "postgres",
                "Postgres service",
                "postgres:16",
                "/var/tmp/borg-ui/container-exports/postgres",
                "export",
                json.dumps(["/var/tmp/borg-ui/container-exports/postgres"]),
                "source",
                "1",
                "tar",
                None,
            ),
            ("backup", repo.path),
            (
                "script",
                f"backup-plan:{_plan.id}:source-post-backup:script:{post_script.id}:source:1",
                "postgres",
                "Postgres service",
                "postgres:16",
                "/var/tmp/borg-ui/container-exports/postgres",
                "export",
                json.dumps(["/var/tmp/borg-ui/container-exports/postgres"]),
                "source",
                "1",
                None,
                "yes",
            ),
        ]
        test_db.expire_all()
        executions = (
            test_db.query(ScriptExecution)
            .filter(ScriptExecution.backup_plan_run_id == run.id)
            .order_by(ScriptExecution.id.asc())
            .all()
        )
        assert [execution.hook_type for execution in executions] == [
            "source-pre-backup",
            "source-post-backup",
        ]

    @pytest.mark.asyncio
    async def test_remote_database_plan_script_runs_on_source_connection(self, test_db):
        source_connection = _create_ssh_connection(
            test_db,
            host="db.example",
            username="backup",
            is_backup_source=True,
        )
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Remote Database")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_type="remote",
            source_ssh_connection_id=source_connection.id,
            pre_backup_script_id=pre_script.id,
            source_directories=json.dumps(
                ["/var/tmp/borg-ui/database-dumps/postgresql"]
            ),
            source_locations=json.dumps(
                [
                    {
                        "source_type": "remote",
                        "source_ssh_connection_id": source_connection.id,
                        "agent_machine_id": None,
                        "paths": ["/var/tmp/borg-ui/database-dumps/postgresql"],
                        "database": {
                            "template_id": "postgresql",
                            "engine": "PostgreSQL",
                            "display_name": "PostgreSQL database",
                            "backup_strategy": "logical_dump",
                            "detected_source_path": "/var/lib/postgresql/16/main",
                            "capture_mode": "dump",
                            "dump_path": "/var/tmp/borg-ui/database-dumps/postgresql",
                            "backup_paths": [
                                "/var/tmp/borg-ui/database-dumps/postgresql"
                            ],
                            "script_execution_target": "source",
                        },
                    }
                ]
            ),
        )
        script_path = Path(settings.data_dir) / "scripts" / pre_script.file_path
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("echo remote prepare database\n")

        remote_calls = []
        local_script_mock = AsyncMock()

        async def fake_remote_source_script(**kwargs):
            remote_calls.append(
                {
                    "source_connection_id": kwargs["source_connection"].id,
                    "env": kwargs["env"],
                }
            )
            return {
                "success": True,
                "exit_code": 0,
                "stdout": "remote prepared",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.execute_script",
                local_script_mock,
            ),
            patch.object(
                backup_plan_execution_service,
                "_execute_remote_source_script",
                side_effect=fake_remote_source_script,
                create=True,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        local_script_mock.assert_not_called()
        assert len(remote_calls) == 1
        assert remote_calls[0]["source_connection_id"] == source_connection.id
        assert (
            remote_calls[0]["env"]["BORG_UI_DB_DUMP_DIR"]
            == "/var/tmp/borg-ui/database-dumps/postgresql"
        )

    @pytest.mark.asyncio
    async def test_pre_plan_script_failure_aborts_plan_before_backups(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Source")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            pre_backup_script_id=pre_script.id,
        )
        backup_mock = AsyncMock()

        async def fake_plan_script(run_id, context, *, hook_type, backup_result=None):
            assert hook_type == "pre-backup"
            return False, "prepare failed"

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(backup_mock),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        backup_mock.assert_not_called()
        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        child = run.repositories[0]
        assert run.status == "failed"
        assert run.error_message == "prepare failed"
        assert child.status == "failed"
        assert child.error_message == "prepare failed"

    @pytest.mark.asyncio
    async def test_post_plan_script_failure_marks_successful_run_warning(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre_script = _create_script(test_db, "Prepare Source")
        post_script = _create_script(test_db, "Cleanup Source")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            pre_backup_script_id=pre_script.id,
            post_backup_script_id=post_script.id,
        )

        async def fake_plan_script(run_id, context, *, hook_type, backup_result=None):
            if hook_type == "post-backup":
                assert backup_result == "success"
                return False, "cleanup failed"
            return True, None

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch.object(
                backup_plan_execution_service,
                "_execute_plan_script",
                side_effect=fake_plan_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        child = run.repositories[0]
        assert child.status == "completed"
        assert run.status == "completed_with_warnings"
        assert run.error_message == "cleanup failed"

    @pytest.mark.asyncio
    async def test_series_stop_skips_remaining_repositories_after_failure(
        self, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo_a, repo_b],
            failure_behavior="stop",
        )
        executed_repositories = []

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            executed_repositories.append(repository)
            job = resolve_backup_job(db, job_id)
            job.status = "failed"
            job.error_message = "backup failed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        statuses = {child.repository_id: child.status for child in run.repositories}
        assert executed_repositories == [repo_a.path]
        assert statuses[repo_a.id] == "failed"
        assert statuses[repo_b.id] == "skipped"
        assert run.status == "failed"

    @pytest.mark.asyncio
    async def test_series_continue_runs_remaining_repositories_after_failure(
        self, test_db
    ):
        repo_a = _create_repo(test_db, "Primary", "/repos/primary")
        repo_b = _create_repo(test_db, "Secondary", "/repos/secondary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo_a, repo_b],
            failure_behavior="continue",
        )
        executed_repositories = []

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            executed_repositories.append(repository)
            job = resolve_backup_job(db, job_id)
            if repository == repo_a.path:
                job.status = "failed"
                job.error_message = "backup failed"
            else:
                job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        statuses = {child.repository_id: child.status for child in run.repositories}
        assert executed_repositories == [repo_a.path, repo_b.path]
        assert statuses[repo_a.id] == "failed"
        assert statuses[repo_b.id] == "completed"
        assert run.status == "partial"

    @pytest.mark.asyncio
    async def test_parallel_plan_respects_max_parallel_repositories(self, test_db):
        repos = [
            _create_repo(test_db, "Primary", "/repos/primary"),
            _create_repo(test_db, "Secondary", "/repos/secondary"),
            _create_repo(test_db, "Tertiary", "/repos/tertiary"),
        ]
        _plan, run = _create_execution_plan(
            test_db,
            repos,
            repository_run_mode="parallel",
            max_parallel_repositories=2,
        )
        active_count = 0
        max_seen = 0
        execution_order = []

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            nonlocal active_count, max_seen
            active_count += 1
            max_seen = max(max_seen, active_count)
            execution_order.append(repository)
            await asyncio.sleep(0.01)
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()
            active_count -= 1

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert max_seen == 2
        assert sorted(execution_order) == sorted(repo.path for repo in repos)
        assert {child.status for child in run.repositories} == {"completed"}
        assert run.status == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raising_step, steps_before",
        [("prune", []), ("compact", ["prune"]), ("check", ["prune", "compact"])],
    )
    async def test_maintenance_step_that_raises_fails_its_operation(
        self, test_db, raising_step, steps_before
    ):
        """A step whose agent job is refused raises out of the router. The
        operation the plan created `running` must end `failed` with the
        cause and the repository's run must end failed with that cause -
        not leave the operation `running` (which blocks every later backup
        of the repository) while the run reports a generic execution
        failure. The steps after it do not run on a repository in unknown
        state; the steps before it completed normally."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            run_prune_after=True,
            run_compact_after=True,
            run_check_after=True,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        calls = []

        def step(kind):
            async def run(self, job_id, *args, **kwargs):
                calls.append(kind)
                if kind == raising_step:
                    raise RuntimeError(
                        f"agent {kind} failed: list_archives is active on the "
                        "repository"
                    )
                operation = test_db.get(Operation, job_id)
                operation.status = "completed"
                operation.completed_at = datetime.utcnow()
                test_db.commit()

            return run

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(BorgRouter, "prune", new=step("prune")),
            patch.object(BorgRouter, "compact", new=step("compact")),
            patch.object(BorgRouter, "check", new=step("check")),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        cause = (
            f"agent {raising_step} failed: list_archives is active on the repository"
        )
        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        child = run.repositories[0]
        assert child.status == "failed"
        assert child.error_message == cause
        assert run.status == "failed"
        assert calls == steps_before + [raising_step]
        by_kind = {
            operation.kind: operation
            for operation in test_db.query(Operation)
            .filter(Operation.repository_id == repo.id)
            .all()
        }
        assert by_kind[raising_step].status == "failed"
        assert by_kind[raising_step].error_message == cause
        assert by_kind[raising_step].completed_at is not None
        for kind in steps_before:
            assert by_kind[kind].status == "completed"
        # A completed step enqueues its follow-up chain; the maintenance
        # kinds themselves stop at the one that raised.
        assert set(by_kind) & {"prune", "compact", "check"} == {
            *steps_before,
            raising_step,
        }
        backup_job = BackupJobFacade(test_db, by_kind["backup"])
        assert backup_job.maintenance_status == f"{raising_step}_failed"
        assert (
            test_db.query(Operation).filter(Operation.status == "running").count() == 0
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "check_status, restore_status, run_status",
        [
            ("completed", "completed", "completed"),
            ("completed", "completed_with_warnings", "completed_with_warnings"),
            ("completed", "failed", "completed_with_warnings"),
            ("failed", None, "completed_with_warnings"),
        ],
    )
    async def test_restore_check_after_targets_the_new_archive(
        self, test_db, check_status, restore_status, run_status
    ):
        """The restore check runs last, against the archive this run wrote,
        with the repository's restore check settings. A failed check skips
        it, and the run ends with warnings rather than failing."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        repo.restore_check_paths = json.dumps(["/srv/project/probe"])
        test_db.commit()
        _plan, run = _create_execution_plan(
            test_db, [repo], run_check_after=True, run_restore_check_after=True
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.archive_id = "ab12cd34ef56ab12"
            job.completed_at = datetime.utcnow()
            db.commit()

        async def fake_check(self, job_id, *args, **kwargs):
            operation = test_db.get(Operation, job_id)
            operation.status = check_status
            operation.completed_at = datetime.utcnow()
            test_db.commit()

        restore_checked = []

        async def fake_restore_check(job_id, repository_id):
            restore_checked.append(repository_id)
            operation = test_db.get(Operation, job_id)
            operation.status = restore_status
            operation.completed_at = datetime.utcnow()
            test_db.commit()

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(BorgRouter, "check", new=fake_check),
            patch(
                "app.services.backup_plan_execution_service.restore_check_service"
                ".execute_restore_check",
                new=fake_restore_check,
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        by_kind = {
            operation.kind: operation
            for operation in test_db.query(Operation)
            .filter(Operation.repository_id == repo.id)
            .all()
        }
        backup_job = BackupJobFacade(test_db, by_kind["backup"])
        if check_status == "failed":
            assert restore_checked == []
            assert "restore_check" not in by_kind
            assert backup_job.maintenance_status == "check_failed"
            assert run.status == run_status
            return
        assert restore_checked == [repo.id]
        restore_check = by_kind["restore_check"]
        assert restore_check.depends_on_id == backup_job.id
        assert (
            restore_check.params["archive_name"]
            == by_kind["backup"].params["archive_name"]
        )
        assert restore_check.params["archive_name"].startswith(
            "Plan-execution-Primary-"
        )
        # The id the backup recorded, so a Borg 2 series name shared with
        # another plan cannot make the check verify that plan's archive.
        assert restore_check.params["archive_id"] == "ab12cd34ef56ab12"
        assert restore_check.params["probe_paths"] == repo.restore_check_paths
        assert restore_check.params["full_archive"] is False
        assert backup_job.maintenance_status == (
            "restore_check_failed"
            if restore_status == "failed"
            else "maintenance_completed"
        )
        assert run.status == run_status

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent", [False, True])
    async def test_cancelled_run_stops_its_restore_check(self, test_db, agent):
        """`cancel_run` only reaches the backup, which has finished by the
        time the restore check runs, so the step itself must stop the check:
        the server's extract process, or the agent's job."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        stop = asyncio.Event()
        cancelled = []

        async def fake_restore_check(job_id, repository_id):
            await stop.wait()

        async def fake_cancel(*args):
            cancelled.append(args[-1])
            stop.set()
            return True

        service = "app.services.backup_plan_execution_service"
        with (
            patch(f"{service}.RESTORE_CHECK_CANCEL_POLL_SECONDS", 0.01),
            patch.object(
                backup_plan_execution_service, "_is_run_cancelled", return_value=True
            ),
            patch(
                f"{service}.restore_check_service.execute_restore_check",
                new=fake_restore_check,
            ),
            patch(
                f"{service}.restore_check_service.cancel_restore_check",
                new=fake_cancel,
            ),
            patch(
                "app.services.operations.executors.maintenance"
                ".cancel_agent_operation_job",
                new=fake_cancel,
            ),
            patch(
                "app.services.repository_executor.is_agent_executor",
                return_value=agent,
            ),
        ):
            await asyncio.wait_for(
                backup_plan_execution_service._restore_check_until_cancelled(
                    test_db, repo, 42, run_id=1
                ),
                timeout=5,
            )

        assert cancelled == [42]

    @pytest.mark.asyncio
    async def test_maintenance_step_left_to_its_agent_still_fails_the_run(
        self, test_db
    ):
        """When the close is declined (a live agent job still carries the
        operation), the step is still recorded as failed on the backup and
        the run ends failed with the cause; the row stays for the agent."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db, [repo], run_prune_after=True, run_compact_after=True
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(
                BorgRouter,
                "prune",
                new=AsyncMock(
                    side_effect=RuntimeError(
                        "agent prune failed: repositoryOperationTimeout"
                    )
                ),
            ),
            patch(
                "app.services.backup_plan_execution_service.fail_inline_maintenance",
                new=AsyncMock(return_value=False),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert run.repositories[0].status == "failed"
        assert (
            run.repositories[0].error_message
            == "agent prune failed: repositoryOperationTimeout"
        )
        by_kind = {
            operation.kind: operation
            for operation in test_db.query(Operation)
            .filter(Operation.repository_id == repo.id)
            .all()
        }
        assert by_kind["prune"].status == "running"
        assert "compact" not in by_kind
        backup_job = BackupJobFacade(test_db, by_kind["backup"])
        assert backup_job.maintenance_status == "prune_failed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scoped", [False, True])
    async def test_plan_prune_filters_to_its_archives_only_when_asked(
        self, test_db, scoped
    ):
        """Issue #1549: with the toggle on the prune gets the plan's glob,
        with it off the prune covers the repository as before."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db, [repo], run_prune_after=True, prune_scope_to_plan=scoped
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        prune = AsyncMock()
        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(BorgRouter, "prune", new=prune),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        expected = "Plan-execution-Primary-[0-9]*" if scoped else None
        assert prune.await_args.kwargs["match_archives"] == expected

    @pytest.mark.asyncio
    async def test_plan_prune_refuses_when_another_plan_shares_its_names(self, test_db):
        """Another plan writing names the filter matches would be pruned under
        this plan's retention: the prune fails with the reason, Borg never
        runs (issue #1549)."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            run_prune_after=True,
            prune_scope_to_plan=True,
            archive_name_template="shared-{now}",
        )
        _create_execution_plan(
            test_db, [repo], name="Other plan", archive_name_template="shared-{now}"
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        prune = AsyncMock()
        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(BorgRouter, "prune", new=prune),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        prune.assert_not_awaited()
        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        assert "Other plan" in run.repositories[0].error_message
        prune_op = (
            test_db.query(Operation)
            .filter(Operation.repository_id == repo.id, Operation.kind == "prune")
            .one()
        )
        assert prune_op.status == "failed"

    @pytest.mark.asyncio
    async def test_maintenance_failure_marks_repository_warning(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            run_prune_after=True,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        async def fake_run_maintenance(db, backup_job, repo, context, run_id):
            backup_job.maintenance_status = "prune_failed"
            db.commit()
            return "completed_with_warnings"

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(
                backup_plan_execution_service,
                "_run_maintenance",
                side_effect=fake_run_maintenance,
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        child = run.repositories[0]
        backup_job = BackupJobFacade(
            test_db,
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one(),
        )
        assert child.status == "completed_with_warnings"
        assert backup_job.maintenance_status == "prune_failed"
        assert run.status == "completed_with_warnings"

    @pytest.mark.asyncio
    async def test_plan_maintenance_jobs_are_attributed_to_repository(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            run_check_after=True,
            check_extra_flags="--verify-data",
            run_prune_after=True,
            prune_keep_within="1d",
            run_compact_after=True,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        maintenance_calls = []

        class FakeBorgRouter:
            def __init__(self, repository):
                self.repository = repository

            async def check(self, job_id):
                maintenance_calls.append("check")
                op = test_db.query(Operation).filter_by(id=job_id, kind="check").one()
                assert op.repository_id == repo.id
                assert op.params["extra_flags"] == "--verify-data"
                op.status = "completed"
                op.completed_at = datetime.utcnow()
                test_db.commit()

            async def prune(self, job_id, **kwargs):
                maintenance_calls.append("prune")
                assert kwargs["keep_within"] == "1d"
                # the plan's step waits out a listing and hands in its
                # run's cancel check
                assert kwargs["wait_for_read_work"] is True
                assert kwargs["is_cancelled"]() is False
                op = test_db.query(Operation).filter_by(id=job_id, kind="prune").one()
                assert op.repository_id == repo.id
                op.status = "completed"
                op.completed_at = datetime.utcnow()
                test_db.commit()

            async def compact(self, job_id, **kwargs):
                maintenance_calls.append("compact")
                assert kwargs["wait_for_read_work"] is True
                assert kwargs["is_cancelled"]() is False
                op = test_db.query(Operation).filter_by(id=job_id, kind="compact").one()
                assert op.repository_id == repo.id
                op.status = "completed"
                op.completed_at = datetime.utcnow()
                test_db.commit()

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch(
                "app.services.backup_plan_execution_service.BorgRouter",
                FakeBorgRouter,
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        backup_job = BackupJobFacade(
            test_db,
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one(),
        )
        check_job = (
            test_db.query(Operation)
            .filter_by(repository_id=repo.id, kind="check")
            .one()
        )
        prune_job = (
            test_db.query(Operation)
            .filter_by(repository_id=repo.id, kind="prune")
            .one()
        )
        compact_job = (
            test_db.query(Operation)
            .filter_by(repository_id=repo.id, kind="compact")
            .one()
        )
        assert run.status == "completed"
        assert backup_job.maintenance_status == "maintenance_completed"
        assert maintenance_calls == ["prune", "compact", "check"]
        assert check_job.status == "completed"
        assert prune_job.status == "completed"
        assert compact_job.status == "completed"
        assert check_job.params["scheduled_check"] is False
        assert prune_job.params["scheduled_prune"] is False
        assert compact_job.params["scheduled_compact"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("check_status", ["completed", "failed"])
    async def test_earlier_maintenance_failure_survives_later_steps(
        self, test_db, check_status
    ):
        """A failed prune keeps its label through later steps, and a failed
        check still skips the restore check under that earlier label."""
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            run_prune_after=True,
            run_compact_after=True,
            run_check_after=True,
            run_restore_check_after=True,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        restore_checked = []

        async def fake_restore_check(job_id, repository_id):
            restore_checked.append(repository_id)
            finish(job_id, "restore_check", "completed")

        def finish(job_id, kind, status):
            op = test_db.query(Operation).filter_by(id=job_id, kind=kind).one()
            op.status = status
            op.completed_at = datetime.utcnow()
            test_db.commit()

        class FakeBorgRouter:
            def __init__(self, repository):
                self.repository = repository

            async def prune(self, job_id, **kwargs):
                finish(job_id, "prune", "failed")

            async def compact(self, job_id, **kwargs):
                finish(job_id, "compact", "completed")

            async def check(self, job_id):
                finish(job_id, "check", check_status)

        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch(
                "app.services.backup_plan_execution_service.BorgRouter",
                FakeBorgRouter,
            ),
            patch(
                "app.services.backup_plan_execution_service.restore_check_service"
                ".execute_restore_check",
                new=fake_restore_check,
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        backup_job = BackupJobFacade(
            test_db,
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one(),
        )
        assert run.status == "completed_with_warnings"
        assert backup_job.maintenance_status == "prune_failed"
        assert restore_checked == ([repo.id] if check_status == "completed" else [])

    @pytest.mark.asyncio
    async def test_cancel_after_backup_completion_does_not_start_maintenance(
        self, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            run_prune_after=True,
            run_compact_after=True,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            plan_run = db.query(BackupPlanRun).filter_by(id=run.id).one()
            plan_run.status = "cancelled"
            plan_run.completed_at = datetime.utcnow()
            child = (
                db.query(BackupPlanRunRepository)
                .filter_by(backup_plan_run_id=run.id, repository_id=repo.id)
                .one()
            )
            child.status = "cancelled"
            child.completed_at = datetime.utcnow()
            db.commit()

        maintenance_mock = AsyncMock(return_value="completed")
        with (
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
            patch.object(
                backup_plan_execution_service,
                "_run_maintenance",
                maintenance_mock,
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        maintenance_mock.assert_not_called()
        test_db.expire_all()
        run = test_db.query(BackupPlanRun).filter_by(id=run.id).one()
        child = run.repositories[0]
        backup_job = BackupJobFacade(
            test_db,
            test_db.query(Operation)
            .filter(
                Operation.kind == "backup",
                Operation.backup_plan_run_id == run.id,
            )
            .one(),
        )
        assert run.status == "cancelled"
        assert child.status == "cancelled"
        assert backup_job.maintenance_status is None

    @pytest.mark.asyncio
    async def test_execute_plan_run_can_use_repository_compression_default(
        self, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            compression="zstd,19",
        )
        plan = BackupPlan(
            name="Plan execution",
            enabled=True,
            source_type="local",
            source_directories=json.dumps(["/srv/project"]),
            exclude_patterns=json.dumps([]),
            archive_name_template="{plan_name}-{repo_name}-{now}",
            compression="lz4",
            repository_run_mode="series",
            max_parallel_repositories=1,
            failure_behavior="continue",
            schedule_enabled=False,
            timezone="UTC",
            run_repository_scripts=False,
            run_prune_after=False,
            run_compact_after=False,
            run_check_after=False,
            check_max_duration=3600,
            prune_keep_hourly=0,
            prune_keep_daily=7,
            prune_keep_weekly=4,
            prune_keep_monthly=6,
            prune_keep_quarterly=0,
            prune_keep_yearly=1,
            created_at=datetime.utcnow(),
        )
        test_db.add(plan)
        test_db.flush()
        test_db.add(
            BackupPlanRepository(
                backup_plan_id=plan.id,
                repository_id=repo.id,
                enabled=True,
                execution_order=1,
                compression_source="repository",
                created_at=datetime.utcnow(),
            )
        )
        run = BackupPlanRun(
            backup_plan_id=plan.id,
            trigger="manual",
            status="pending",
            created_at=datetime.utcnow(),
        )
        test_db.add(run)
        test_db.flush()
        test_db.add(
            BackupPlanRunRepository(
                backup_plan_run_id=run.id,
                repository_id=repo.id,
                status="pending",
            )
        )
        test_db.commit()

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["compression_override"] == "zstd,19"
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_uses_repository_upload_ratelimit_default(
        self, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            upload_ratelimit_kib=768,
        )
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            upload_ratelimit_kib=None,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["upload_ratelimit_kib"] == 768
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_prefers_plan_upload_ratelimit_over_repository_default(
        self, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            upload_ratelimit_kib=768,
        )
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            upload_ratelimit_kib=1024,
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["upload_ratelimit_kib"] == 1024
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_prefers_link_upload_ratelimit_override(
        self, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            upload_ratelimit_kib=768,
        )
        plan, run = _create_execution_plan(
            test_db,
            [repo],
            upload_ratelimit_kib=1024,
        )
        link = (
            test_db.query(BackupPlanRepository)
            .filter_by(backup_plan_id=plan.id, repository_id=repo.id)
            .one()
        )
        link.upload_ratelimit_kib_override = 2048
        test_db.commit()

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["upload_ratelimit_kib"] == 2048
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_prefers_active_upload_ratelimit_policy(
        self, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            upload_ratelimit_kib=768,
        )
        plan, run = _create_execution_plan(
            test_db,
            [repo],
            upload_ratelimit_kib=1024,
            timezone="UTC",
            upload_ratelimit_schedule_policies=json.dumps(
                [
                    {
                        "label": "Daytime cap",
                        "start_time": "08:00",
                        "end_time": "18:00",
                        "upload_ratelimit_kib": 512,
                    }
                ]
            ),
        )
        link = (
            test_db.query(BackupPlanRepository)
            .filter_by(backup_plan_id=plan.id, repository_id=repo.id)
            .one()
        )
        link.upload_ratelimit_kib_override = 2048
        test_db.commit()

        class FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                fixed = datetime(2026, 6, 10, 12, 30)
                if tz is not None:
                    return fixed.replace(tzinfo=timezone.utc).astimezone(tz)
                return fixed

            @classmethod
            def utcnow(cls):
                return datetime(2026, 6, 10, 12, 30)

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["upload_ratelimit_kib"] == 512
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.datetime",
                FixedDateTime,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_active_unlimited_policy_clears_constant_limit(
        self, test_db
    ):
        repo = _create_repo(
            test_db,
            "Primary",
            "/repos/primary",
            upload_ratelimit_kib=768,
        )
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            upload_ratelimit_kib=1024,
            timezone="UTC",
            upload_ratelimit_schedule_policies=json.dumps(
                [
                    {
                        "label": "Overnight unlimited",
                        "start_time": "18:00",
                        "end_time": "08:00",
                        "upload_ratelimit_kib": None,
                    }
                ]
            ),
        )

        class FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                fixed = datetime(2026, 6, 10, 23, 15)
                if tz is not None:
                    return fixed.replace(tzinfo=timezone.utc).astimezone(tz)
                return fixed

            @classmethod
            def utcnow(cls):
                return datetime(2026, 6, 10, 23, 15)

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert kwargs["upload_ratelimit_kib"] is None
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.datetime",
                FixedDateTime,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_plan_run_passes_grouped_source_locations(self, test_db):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        source_a = _create_ssh_connection(
            test_db, host="server-a.example", username="backup-a", port=22
        )
        source_b = _create_ssh_connection(
            test_db, host="server-b.example", username="backup-b", port=2222
        )
        source_locations = [
            {
                "source_type": "local",
                "source_ssh_connection_id": None,
                "agent_machine_id": None,
                "paths": ["/srv/app"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_a.id,
                "agent_machine_id": None,
                "paths": ["/home/app/data"],
            },
            {
                "source_type": "remote",
                "source_ssh_connection_id": source_b.id,
                "agent_machine_id": None,
                "paths": ["/var/lib/service"],
            },
        ]
        _plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_type="mixed",
            source_ssh_connection_id=None,
            source_directories=json.dumps(
                ["/srv/app", "/home/app/data", "/var/lib/service"]
            ),
            source_locations=json.dumps(source_locations),
        )

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            assert repository == repo.path
            assert kwargs["source_directories"] == [
                "/srv/app",
                "/home/app/data",
                "/var/lib/service",
            ]
            assert kwargs["source_ssh_connection_id"] is None
            assert kwargs["source_locations"] == source_locations
            job = resolve_backup_job(db, job_id)
            assert job.source_ssh_connection_id is None
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with patch(
            "app.services.operations.backup_facade.wait_for_backup_operation",
            new=_plan_backup_seam(fake_execute_backup),
        ):
            await backup_plan_execution_service.execute_run(run.id)

        test_db.refresh(run)
        assert run.status == "completed"

    def test_mark_run_failed_preserves_cancelled_status(self, test_db):
        # A cancellation surfaces through the pre-backup hook path as a generic
        # failure (the agent script outcome classifies "canceled" as failed and
        # raises). _mark_run_failed must not overwrite the run's "cancelled"
        # status with "failed".
        run = BackupPlanRun(
            backup_plan_id=None,
            trigger="manual",
            status="cancelled",
            created_at=datetime.utcnow(),
        )
        test_db.add(run)
        test_db.commit()  # visible to _mark_run_failed's separate SessionLocal

        backup_plan_execution_service._mark_run_failed(run.id, "boom")

        test_db.expire_all()
        assert test_db.get(BackupPlanRun, run.id).status == "cancelled"


class TestUniquePlanName:
    """Plan names are unique case-sensitively (`name = Column(String, unique=True)`),
    and `_unique_backup_plan_name` exists to produce a name that will not collide.

    The prefix query uses `ilike` so both dialects behave alike — SQLite's LIKE
    is already case-insensitive, Postgres' is not. Because the comparison that
    follows is exact, widening the query cannot change the answer; these tests
    pin that, so the difference stays a dialect detail rather than a behaviour.
    """

    @staticmethod
    def _plan(test_db, name: str) -> None:
        test_db.add(
            BackupPlan(
                name=name,
                enabled=True,
                source_type="local",
                source_directories=json.dumps(["/srv/project"]),
                created_at=datetime.utcnow(),
            )
        )
        test_db.commit()

    def test_a_name_differing_only_in_case_is_free(self, test_db):
        from app.api.backup_plans import _unique_backup_plan_name

        self._plan(test_db, "Nightly")

        # Not "nightly (2)": the unique constraint is case-sensitive, so this
        # name is available and suffixing it would be wrong.
        assert _unique_backup_plan_name(test_db, "nightly") == "nightly"

    def test_an_exact_collision_is_suffixed(self, test_db):
        from app.api.backup_plans import _unique_backup_plan_name

        self._plan(test_db, "Nightly")

        assert _unique_backup_plan_name(test_db, "Nightly") == "Nightly (2)"

    def test_suffixes_skip_over_what_already_exists(self, test_db):
        from app.api.backup_plans import _unique_backup_plan_name

        self._plan(test_db, "Nightly")
        self._plan(test_db, "Nightly (2)")

        assert _unique_backup_plan_name(test_db, "Nightly") == "Nightly (3)"

    def test_a_case_variant_does_not_consume_a_suffix(self, test_db):
        """The widened query returns "NIGHTLY (2)", but it does not collide with
        "Nightly (2)" under a case-sensitive constraint, so the suffix stays free."""
        from app.api.backup_plans import _unique_backup_plan_name

        self._plan(test_db, "Nightly")
        self._plan(test_db, "NIGHTLY (2)")

        assert _unique_backup_plan_name(test_db, "Nightly") == "Nightly (2)"


@pytest.mark.unit
def test_serialize_backup_job_reports_a_pruned_archive(test_db):
    from datetime import datetime

    from app.api.backup_plans import _serialize_backup_job
    from app.services.operations.backup_facade import resolve_backup_job

    pruned = seed_job_operation(
        test_db,
        "backup",
        repository="/srv/repo",
        status="completed",
        archive_name="host-old",
        archive_pruned_at=datetime(2026, 9, 7, 12, 30),
    )
    payload = _serialize_backup_job(resolve_backup_job(test_db, pruned.id), None)
    assert payload["archive_name"] == "host-old"
    assert payload["archive_pruned_at"] == "2026-09-07T12:30:00+00:00"
    kept = seed_job_operation(
        test_db, "backup", repository="/srv/repo", status="completed"
    )
    assert (
        _serialize_backup_job(resolve_backup_job(test_db, kept.id), None)[
            "archive_pruned_at"
        ]
        is None
    )


def _remote_location(connection_id: int, path: str) -> dict:
    return {
        "source_type": "remote",
        "source_ssh_connection_id": connection_id,
        "agent_machine_id": None,
        "paths": [path],
    }


class TestPlanScriptExecutionTarget:
    def _create(self, test_client, admin_headers, repo_id, locations, hooks):
        return test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo_id],
                source_type="mixed" if len(locations) > 1 else "remote",
                source_ssh_connection_id=None,
                source_directories=[p for loc in locations for p in loc["paths"]],
                source_locations=locations,
                script_hooks=hooks,
            ),
            headers=admin_headers,
        )

    def test_script_hook_execution_target_round_trips(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        conn = _create_ssh_connection(test_db, host="web.example")
        pre = _create_script(test_db, "Stop Service")
        post = _create_script(test_db, "Start Service")

        response = self._create(
            test_client,
            admin_headers,
            repo.id,
            [_remote_location(conn.id, "/srv/data")],
            [
                {
                    "script_id": pre.id,
                    "hook_type": "pre-backup",
                    "execution_target": "source",
                },
                {"script_id": post.id, "hook_type": "post-backup"},
            ],
        )

        assert response.status_code == 201, response.text
        targets = {
            hook["script_id"]: hook["execution_target"]
            for hook in response.json()["script_hooks"]
        }
        assert targets == {pre.id: "source", post.id: "server"}

    def test_script_hook_source_target_rejected_for_two_hosts(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        a = _create_ssh_connection(test_db, host="a.example")
        b = _create_ssh_connection(test_db, host="b.example")
        pre = _create_script(test_db, "Stop Service")

        response = self._create(
            test_client,
            admin_headers,
            repo.id,
            [_remote_location(a.id, "/srv/a"), _remote_location(b.id, "/srv/b")],
            [
                {
                    "script_id": pre.id,
                    "hook_type": "pre-backup",
                    "execution_target": "source",
                }
            ],
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.scripts.sourceTargetNeedsSingleHost"
        )

    def test_source_target_accepted_across_hosts_with_a_remote_database(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        a = _create_ssh_connection(test_db, host="a.example")
        b = _create_ssh_connection(test_db, host="b.example")
        pre = _create_script(test_db, "Flush cache")
        database = _remote_location(b.id, "/srv/db-dumps")
        database["database"] = {
            "template_id": "sqlite",
            "script_execution_target": "source",
        }

        response = self._create(
            test_client,
            admin_headers,
            repo.id,
            [_remote_location(a.id, "/srv/a"), database],
            [
                {
                    "script_id": pre.id,
                    "hook_type": "pre-backup",
                    "execution_target": "source",
                }
            ],
        )

        assert response.status_code == 201, response.text
        assert response.json()["script_hooks"][0]["execution_target"] == "source"

    def test_script_hook_source_target_rejected_for_local_plan(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre = _create_script(test_db, "Stop Service")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": pre.id,
                        "hook_type": "pre-backup",
                        "execution_target": "source",
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.scripts.sourceTargetNeedsSingleHost"
        )

    def test_script_hook_source_target_rejected_for_agent_hook(
        self, test_client: TestClient, admin_headers, test_db
    ):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        conn = _create_ssh_connection(test_db, host="web.example")

        response = self._create(
            test_client,
            admin_headers,
            repo.id,
            [_remote_location(conn.id, "/srv/data")],
            [
                {
                    "agent_script_name": "stop-db",
                    "hook_type": "pre-backup",
                    "execution_target": "source",
                }
            ],
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.scripts.sourceTargetNotForAgentScripts"
        )

    def test_script_hook_invalid_execution_target(
        self, test_client: TestClient, admin_headers, test_db
    ):
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        pre = _create_script(test_db, "Stop Service")

        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                script_hooks=[
                    {
                        "script_id": pre.id,
                        "hook_type": "pre-backup",
                        "execution_target": "elsewhere",
                    }
                ],
            ),
            headers=admin_headers,
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.scripts.invalidExecutionTarget"
        )


class TestPlanScriptRunsOnSourceHost:
    def _plan_with_hook(self, test_db, *, locations, execution_target):
        connection = _create_ssh_connection(
            test_db, host="web.example", username="backup", is_backup_source=True
        )
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Stop Web Service")
        script_path = Path(settings.data_dir) / "scripts" / script.file_path
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("systemctl stop web\n")
        resolved = locations(connection)
        plan, run = _create_execution_plan(
            test_db,
            [repo],
            source_type="remote" if len(resolved) == 1 else "mixed",
            source_ssh_connection_id=connection.id if len(resolved) == 1 else None,
            source_directories=json.dumps(
                [path for loc in resolved for path in loc["paths"]]
            ),
            source_locations=json.dumps(resolved),
        )
        test_db.add(
            BackupPlanScript(
                backup_plan_id=plan.id,
                script_id=script.id,
                hook_type="pre-backup",
                execution_order=1,
                enabled=True,
                execution_target=execution_target,
                created_at=datetime.utcnow(),
            )
        )
        test_db.commit()
        return connection, run

    async def _execute(self, run):
        remote_calls = []
        local_script_mock = AsyncMock(
            return_value={
                "success": True,
                "exit_code": 0,
                "stdout": "",
                "stderr": "",
                "execution_time": 0.01,
            }
        )
        backup_calls = []

        async def fake_remote_source_script(**kwargs):
            remote_calls.append(
                {"connection_id": kwargs["source_connection"].id, "env": kwargs["env"]}
            )
            return {
                "success": True,
                "exit_code": 0,
                "stdout": "stopped",
                "stderr": "",
                "execution_time": 0.01,
            }

        async def fake_execute_backup(job_id, repository, db, **kwargs):
            backup_calls.append(job_id)
            job = resolve_backup_job(db, job_id)
            job.status = "completed"
            job.completed_at = datetime.utcnow()
            db.commit()

        with (
            patch(
                "app.services.backup_plan_execution_service.execute_script",
                local_script_mock,
            ),
            patch.object(
                backup_plan_execution_service,
                "_execute_remote_source_script",
                side_effect=fake_remote_source_script,
            ),
            patch(
                "app.services.operations.backup_facade.wait_for_backup_operation",
                new=_plan_backup_seam(fake_execute_backup),
            ),
        ):
            await backup_plan_execution_service.execute_run(run.id)
        return remote_calls, local_script_mock, backup_calls

    @pytest.mark.asyncio
    async def test_plan_script_with_source_target_runs_on_source_host(self, test_db):
        connection, run = self._plan_with_hook(
            test_db,
            locations=lambda c: [_remote_location(c.id, "/srv/web")],
            execution_target="source",
        )

        remote_calls, local_script_mock, backup_calls = await self._execute(run)

        assert local_script_mock.call_count == 0
        assert len(remote_calls) == 1
        assert remote_calls[0]["connection_id"] == connection.id
        assert remote_calls[0]["env"]["BORG_UI_SOURCE_HOST"] == "web.example"
        assert len(backup_calls) == 1

    @pytest.mark.asyncio
    async def test_plan_script_with_server_target_stays_local_for_remote_source(
        self, test_db
    ):
        _connection, run = self._plan_with_hook(
            test_db,
            locations=lambda c: [_remote_location(c.id, "/srv/web")],
            execution_target="server",
        )

        remote_calls, local_script_mock, _backup_calls = await self._execute(run)

        assert remote_calls == []
        assert local_script_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_plan_script_source_target_fails_when_host_unresolvable(
        self, test_db
    ):
        other = _create_ssh_connection(test_db, host="other.example")
        _connection, run = self._plan_with_hook(
            test_db,
            locations=lambda c: [
                _remote_location(c.id, "/srv/web"),
                _remote_location(other.id, "/srv/other"),
            ],
            execution_target="source",
        )

        remote_calls, local_script_mock, backup_calls = await self._execute(run)

        assert remote_calls == []
        assert local_script_mock.call_count == 0
        assert backup_calls == []
        test_db.expire_all()
        execution = (
            test_db.query(ScriptExecution)
            .filter(ScriptExecution.backup_plan_run_id == run.id)
            .one()
        )
        assert execution.status == "failed"
        assert "source host" in (execution.error_message or "")

    @pytest.mark.asyncio
    async def test_source_target_follows_the_database_host_across_hosts(self, test_db):
        other = _create_ssh_connection(test_db, host="files.example")

        def locations(connection):
            database = _remote_location(connection.id, "/srv/db-dumps")
            database["database"] = {
                "template_id": "sqlite",
                "script_execution_target": "source",
            }
            return [_remote_location(other.id, "/srv/files"), database]

        connection, run = self._plan_with_hook(
            test_db, locations=locations, execution_target="source"
        )

        remote_calls, local_script_mock, _backup_calls = await self._execute(run)

        assert local_script_mock.call_count == 0
        assert [call["connection_id"] for call in remote_calls] == [connection.id]

    @pytest.mark.asyncio
    async def test_server_target_stays_local_for_remote_database_source(self, test_db):
        def database_location(connection):
            location = _remote_location(connection.id, "/srv/db-dumps")
            location["database"] = {
                "template_id": "sqlite",
                "script_execution_target": "source",
            }
            return [location]

        _connection, run = self._plan_with_hook(
            test_db, locations=database_location, execution_target="server"
        )

        remote_calls, local_script_mock, _backup_calls = await self._execute(run)

        assert remote_calls == []
        assert local_script_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_source_host_gets_no_server_environment(self, test_db, monkeypatch):
        monkeypatch.setenv("BORG_UI_TEST_SERVER_ONLY", "server-secret")
        _connection, run = self._plan_with_hook(
            test_db,
            locations=lambda c: [_remote_location(c.id, "/srv/web")],
            execution_target="source",
        )

        remote_calls, _local_script_mock, _backup_calls = await self._execute(run)

        env = remote_calls[0]["env"]
        assert "BORG_UI_TEST_SERVER_ONLY" not in env
        assert "PATH" not in env
        assert env["BORG_UI_BACKUP_PLAN_RUN_ID"] == str(run.id)

    @pytest.mark.asyncio
    async def test_local_script_still_gets_server_environment(
        self, test_db, monkeypatch
    ):
        monkeypatch.setenv("BORG_UI_TEST_SERVER_ONLY", "server-secret")
        _connection, run = self._plan_with_hook(
            test_db,
            locations=lambda c: [_remote_location(c.id, "/srv/web")],
            execution_target="server",
        )

        _remote_calls, local_script_mock, _backup_calls = await self._execute(run)

        env = local_script_mock.call_args.kwargs["env"]
        assert env["BORG_UI_TEST_SERVER_ONLY"] == "server-secret"


class TestLegacyPlanScriptTarget:
    """Plan-column scripts follow a remote database source onto its host; the
    API has to say so, or a wizard save pins them to the server."""

    def _legacy_plan(self, test_db, database_target, *, other_host=False):
        conn = _create_ssh_connection(test_db, host="db.example")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        script = _create_script(test_db, "Flush cache")
        location = _remote_location(conn.id, "/srv/db-dumps")
        location["database"] = {
            "template_id": "sqlite",
            "script_execution_target": database_target,
        }
        locations = [location]
        if other_host:
            other = _create_ssh_connection(test_db, host="files.example")
            locations.insert(0, _remote_location(other.id, "/srv/files"))
        plan, _run = _create_execution_plan(
            test_db,
            [repo],
            source_type="mixed" if other_host else "remote",
            source_ssh_connection_id=None if other_host else conn.id,
            source_directories=json.dumps(
                [path for loc in locations for path in loc["paths"]]
            ),
            source_locations=json.dumps(locations),
            pre_backup_script_id=script.id,
        )
        return plan

    def _target(self, test_client, admin_headers, plan):
        response = test_client.get(
            f"/api/backup-plans/{plan.id}", headers=admin_headers
        )
        assert response.status_code == 200
        body = response.json()
        plan_body = body.get("plan", body)
        return plan_body["script_hooks"][0]["execution_target"]

    def test_follows_a_remote_database_source_onto_its_host(
        self, test_client, admin_headers, test_db
    ):
        plan = self._legacy_plan(test_db, "source")
        assert self._target(test_client, admin_headers, plan) == "source"

    def test_follows_the_database_host_on_a_plan_with_two_hosts(
        self, test_client, admin_headers, test_db
    ):
        plan = self._legacy_plan(test_db, "source", other_host=True)
        assert self._target(test_client, admin_headers, plan) == "source"

    def test_stays_on_the_server_otherwise(self, test_client, admin_headers, test_db):
        plan = self._legacy_plan(test_db, "server")
        assert self._target(test_client, admin_headers, plan) == "server"


class TestSourceTargetSurvivesSourceOnlyUpdates:
    """An update that leaves script_hooks out (MCP update_plan does) still has
    to keep stored "source" hooks valid."""

    def _plan_with_source_hook(self, test_client, admin_headers, test_db):
        _set_plan(test_db, "pro")
        repo = _create_repo(test_db, "Primary", "/repos/primary")
        conn = _create_ssh_connection(test_db, host="web.example")
        pre = _create_script(test_db, "Stop Service")
        locations = [_remote_location(conn.id, "/srv/data")]
        response = test_client.post(
            "/api/backup-plans/",
            json=_payload(
                [repo.id],
                source_type="remote",
                source_directories=["/srv/data"],
                source_locations=locations,
                script_hooks=[
                    {
                        "script_id": pre.id,
                        "hook_type": "pre-backup",
                        "execution_target": "source",
                    }
                ],
            ),
            headers=admin_headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["id"], repo, conn

    def _update_sources(self, test_client, admin_headers, plan_id, repo, locations):
        return test_client.put(
            f"/api/backup-plans/{plan_id}",
            json=_payload(
                [repo.id],
                source_type="mixed" if len(locations) > 1 else "remote",
                source_directories=[p for loc in locations for p in loc["paths"]],
                source_locations=locations,
            ),
            headers=admin_headers,
        )

    def test_rejects_update_that_spans_two_hosts(
        self, test_client: TestClient, admin_headers, test_db
    ):
        plan_id, repo, conn = self._plan_with_source_hook(
            test_client, admin_headers, test_db
        )
        other = _create_ssh_connection(test_db, host="other.example")

        response = self._update_sources(
            test_client,
            admin_headers,
            plan_id,
            repo,
            [
                _remote_location(conn.id, "/srv/data"),
                _remote_location(other.id, "/srv/other"),
            ],
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.scripts.sourceTargetNeedsSingleHost"
        )

    def test_rejects_update_that_moves_to_another_host(
        self, test_client: TestClient, admin_headers, test_db
    ):
        plan_id, repo, _conn = self._plan_with_source_hook(
            test_client, admin_headers, test_db
        )
        other = _create_ssh_connection(test_db, host="other.example")

        response = self._update_sources(
            test_client,
            admin_headers,
            plan_id,
            repo,
            [_remote_location(other.id, "/srv/other")],
        )

        assert response.status_code == 422
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.scripts.sourceTargetHostChanged"
        )

    def test_allows_update_on_the_same_host(
        self, test_client: TestClient, admin_headers, test_db
    ):
        plan_id, repo, conn = self._plan_with_source_hook(
            test_client, admin_headers, test_db
        )

        response = self._update_sources(
            test_client,
            admin_headers,
            plan_id,
            repo,
            [
                _remote_location(conn.id, "/srv/data"),
                _remote_location(conn.id, "/srv/logs"),
            ],
        )

        assert response.status_code == 200, response.text
        hooks = response.json()["script_hooks"]
        assert [hook["execution_target"] for hook in hooks] == ["source"]
