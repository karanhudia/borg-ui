"""Repository pre-backup hooks must run before local repository access is validated (#1761).

A repository pre-backup script may mount the volume containing the Borg
repository (e.g. a removable USB drive or NAS share). Checking that the
repository directory exists before running the repository's pre-backup hooks
prevents such scripts from ever executing.
"""

import json
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.database.models import Repository
from app.services.backup_service import BackupService
from tests.unit.test_backup_service_mocks import _mock_backup_job


PRE_OK = {
    "success": True,
    "scripts_executed": 1,
    "scripts_failed": 0,
    "using_library": True,
    "execution_logs": ["pre: mounted usb drive"],
}

PRE_SKIP = {
    "success": False,
    "should_skip": True,
    "skip_script_name": "mount-usb",
    "scripts_executed": 1,
    "scripts_failed": 0,
    "using_library": True,
    "execution_logs": ["pre: usb drive absent, skipping"],
}

POST_OK = {
    "success": True,
    "scripts_executed": 1,
    "scripts_failed": 0,
    "using_library": True,
    "execution_logs": ["post: unmounted usb drive"],
}


def _session(job, repo):
    session = MagicMock()

    def query(model):
        q = MagicMock()
        if model is Repository:
            q.filter.return_value.first.return_value = repo
        else:
            q.filter.return_value.first.return_value = job
        return q

    session.query.side_effect = query
    return session


def _notification_service_mock():
    mock = MagicMock()
    mock.send_backup_failure = AsyncMock()
    mock.send_backup_success = AsyncMock()
    return mock


async def _run_backup(service, job, repo, hooks, *patches, **kwargs):
    session = _session(job, repo)
    notifications = _notification_service_mock()
    with ExitStack() as stack:
        stack.enter_context(
            patch("app.services.backup_service.SessionLocal", return_value=session)
        )
        stack.enter_context(
            patch("app.services.backup_service.resolve_backup_job", return_value=job)
        )
        stack.enter_context(
            patch("app.services.backup_service.notification_service", notifications)
        )
        stack.enter_context(patch("app.services.backup_service.mqtt_service"))
        stack.enter_context(
            patch.object(
                service, "_calculate_and_update_size_background", new=AsyncMock()
            )
        )
        stack.enter_context(patch.object(service, "_execute_hooks", hooks))
        for item in patches:
            stack.enter_context(item)
        await service.execute_backup(job.id, repo.path, db=session, **kwargs)
    return notifications


@pytest.mark.asyncio
async def test_pre_backup_hook_can_mount_repository_directory(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    repo_dir = tmp_path / "usb" / "DiskStation_A"

    job = _mock_backup_job(id=1761, status="pending", logs=None, scheduled_job_id=None)
    repo = Repository(
        id=1761,
        path=str(repo_dir),
        name="usb-repo",
        source_directories=json.dumps([str(source_dir)]),
        continue_on_hook_failure=False,
    )

    events = []

    async def execute_hooks(**kwargs):
        hook_type = kwargs["hook_type"]
        events.append(hook_type)
        if hook_type == "pre-backup":
            # Simulate the repository pre-backup script mounting the USB drive
            repo_dir.mkdir(parents=True)
            (repo_dir / "config").write_text("[repository]\nversion = 1\n")
            return PRE_OK
        return POST_OK

    hooks = AsyncMock(side_effect=execute_hooks)
    borg_proc = AsyncMock()
    borg_proc.returncode = 0
    borg_proc.stdout = AsyncMock()
    borg_proc.stdout.__aiter__.return_value = iter([])
    borg_exec = AsyncMock(return_value=borg_proc)

    service = BackupService()
    await _run_backup(
        service,
        job,
        repo,
        hooks,
        patch(
            "app.services.backup_service.acquire_repository_command_lock",
            AsyncMock(return_value=MagicMock()),
        ),
        patch(
            "app.services.backup_service.asyncio.create_subprocess_exec",
            borg_exec,
        ),
    )

    assert events == ["pre-backup", "post-backup"]
    assert any("create" in call.args for call in borg_exec.await_args_list)
    assert job.status == "completed"


@pytest.mark.asyncio
async def test_missing_repository_after_pre_hook_fails_and_runs_post_hooks(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    repo_dir = tmp_path / "unmounted" / "repo"

    job = _mock_backup_job(id=1762, status="pending", logs=None, scheduled_job_id=None)
    repo = Repository(
        id=1762,
        path=str(repo_dir),
        name="usb-repo",
        source_directories=json.dumps([str(source_dir)]),
        continue_on_hook_failure=False,
    )

    async def execute_hooks(**kwargs):
        return PRE_OK if kwargs["hook_type"] == "pre-backup" else POST_OK

    hooks = AsyncMock(side_effect=execute_hooks)
    service = BackupService()
    notifications = await _run_backup(service, job, repo, hooks)

    hook_types = [c.kwargs["hook_type"] for c in hooks.await_args_list]
    assert hook_types == ["pre-backup", "post-backup"]
    post_call = hooks.await_args_list[1]
    assert post_call.kwargs["backup_result"] == "failure"
    assert job.status == "failed"
    assert (
        json.loads(job.error_message)["key"]
        == "backend.errors.repo.repositoryDirNotExist"
    )
    notifications.send_backup_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_pre_backup_hook_can_skip_when_repository_is_unmounted(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    repo_dir = tmp_path / "unmounted" / "repo"

    job = _mock_backup_job(id=1763, status="pending", logs=None, scheduled_job_id=None)
    repo = Repository(
        id=1763,
        path=str(repo_dir),
        name="usb-repo",
        source_directories=json.dumps([str(source_dir)]),
        continue_on_hook_failure=False,
    )

    async def execute_hooks(**kwargs):
        return PRE_SKIP if kwargs["hook_type"] == "pre-backup" else POST_OK

    hooks = AsyncMock(side_effect=execute_hooks)
    service = BackupService()
    await _run_backup(service, job, repo, hooks)

    assert job.status == "skipped"
    assert "mount-usb" in (job.error_message or "")


@pytest.mark.asyncio
async def test_skip_hooks_still_fails_with_repository_dir_not_exist(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    repo_dir = tmp_path / "unmounted" / "repo"

    job = _mock_backup_job(id=1764, status="pending", logs=None, scheduled_job_id=None)
    repo = Repository(
        id=1764,
        path=str(repo_dir),
        name="usb-repo",
        source_directories=json.dumps([str(source_dir)]),
        continue_on_hook_failure=False,
    )

    hooks = AsyncMock()
    service = BackupService()
    await _run_backup(service, job, repo, hooks, skip_hooks=True)

    hooks.assert_not_awaited()
    assert job.status == "failed"
    assert (
        json.loads(job.error_message)["key"]
        == "backend.errors.repo.repositoryDirNotExist"
    )
