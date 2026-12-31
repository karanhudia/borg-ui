from pathlib import Path

import pytest
from datetime import datetime, timezone
from types import SimpleNamespace

from app.database.models import (
    AgentMachine,
    Repository,
    RepositoryStorage,
    RcloneRemote,
)
from app.services.rclone_repository_service import (
    RcloneRepositoryService,
    normalize_extra_flags,
    normalize_rclone_relative_path,
)
from app.services.rclone_service import RcloneCommandResult


@pytest.mark.unit
def test_normalize_rclone_relative_path_accepts_safe_relative_paths():
    assert normalize_rclone_relative_path("borg-ui/repositories/app") == (
        "borg-ui/repositories/app"
    )
    assert normalize_rclone_relative_path(" team/repo// ") == "team/repo"


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    ["", "/absolute", "../escape", "team/../../escape", "prod:bucket/path"],
)
def test_normalize_rclone_relative_path_rejects_unsafe_paths(value):
    with pytest.raises(ValueError):
        normalize_rclone_relative_path(value)


@pytest.mark.unit
def test_normalize_extra_flags_preserves_quoted_values():
    assert normalize_extra_flags('--exclude "dir with spaces/**" --fast-list') == [
        "--exclude",
        "dir with spaces/**",
        "--fast-list",
    ]


@pytest.mark.unit
def test_cache_path_is_derived_from_repository_identity(tmp_path):
    service = RcloneRepositoryService(cache_root=str(tmp_path / "cache"))

    assert service.derive_cache_path(42) == str(
        tmp_path / "cache" / "repositories" / "42"
    )


@pytest.mark.unit
def test_compose_target_uses_remote_name_not_database_id():
    service = RcloneRepositoryService(cache_root="/cache")
    remote = RcloneRemote(id=17, name="prod-s3", provider="s3")

    assert service.compose_target(remote, "borg-ui/repositories/app") == (
        "prod-s3:borg-ui/repositories/app"
    )


@pytest.mark.unit
def test_status_serializes_failure_state():
    service = RcloneRepositoryService(cache_root="/cache")
    repository = Repository(id=9, name="App", path="/cache/repositories/9")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/cache/repositories/9",
        sync_policy="after_success",
        sync_status="failed",
        last_sync_error="rclone sync failed",
    )

    status = service.serialize_status(repository, storage, remote)

    assert status["repository_id"] == 9
    assert status["backend"] == "rclone"
    assert status["sync_status"] == "failed"
    assert status["last_sync_error"] == "rclone sync failed"
    assert status["rclone_target"] == "prod-s3:borg-ui/repositories/app"
    assert status["cache_present"] is False


@pytest.mark.unit
def test_status_detects_cache_presence(tmp_path):
    cache_path = tmp_path / "repositories" / "9"
    cache_path.mkdir(parents=True)
    service = RcloneRepositoryService(cache_root=str(tmp_path))
    repository = Repository(id=9, name="App", path=str(cache_path))
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="current",
    )

    assert (
        service.serialize_status(repository, storage, remote)["cache_present"] is True
    )


class _ExplodingRcloneService:
    async def sync(self, *args, **kwargs):
        raise RuntimeError("rclone timed out")


class _SuccessfulRcloneService:
    async def sync(self, *args, **kwargs):
        return RcloneCommandResult(
            success=True,
            return_code=0,
            stdout="",
            stderr="",
            command=["rclone", "sync"],
            redacted_command="rclone sync <path> <path>",
        )


class _RecordingRcloneService:
    def __init__(self):
        self.sync_calls = []

    async def sync(self, source, destination, **kwargs):
        self.sync_calls.append((source, destination, kwargs))
        return RcloneCommandResult(
            success=True,
            return_code=0,
            stdout="",
            stderr="",
            command=["rclone", "sync", source, destination],
            redacted_command="rclone sync <path> <path>",
        )


class _MarkerWritingRcloneService(_RecordingRcloneService):
    async def sync(self, source, destination, **kwargs):
        (Path(destination) / "restored").write_text("from remote")
        return await super().sync(source, destination, **kwargs)


class _VerboseRecordingRcloneService:
    def __init__(self):
        self.sync_calls = []

    async def sync(self, source, destination, **kwargs):
        self.sync_calls.append((source, destination, kwargs))
        return RcloneCommandResult(
            success=True,
            return_code=0,
            stdout="copied 2 files",
            stderr="",
            command=["rclone", "sync", source, destination],
            redacted_command="rclone sync <path> <path>",
        )


class _RecordingMountService:
    def __init__(self):
        self.mount_calls = []
        self.unmount_calls = []
        self.active_mounts = {}

    async def mount_ssh_directory(
        self, connection_id, remote_path, job_id=None, read_only=False, ssh_key_id=None
    ):
        self.mount_calls.append(
            (connection_id, remote_path, job_id, read_only, ssh_key_id)
        )
        mount_id = "mount-ssh-repo"
        self.active_mounts[mount_id] = SimpleNamespace(
            mount_point="/tmp/sshfs_mount_9/backups/app"
        )
        return "/tmp/sshfs_mount_9", mount_id

    async def unmount(self, mount_id, force=False):
        self.unmount_calls.append((mount_id, force))
        self.active_mounts.pop(mount_id, None)
        return True


class _ListingRcloneService:
    def __init__(self, entries):
        self.entries = entries

    async def lsjson(self, target, *, timeout=60):
        return self.entries


@pytest.mark.unit
def test_build_mirror_storage_uses_primary_repository_path_as_source():
    service = RcloneRepositoryService(cache_root="/cache")

    storage = service.build_mirror_storage(
        repository_id=9,
        source_path="/srv/borg/app",
        remote_id=3,
        remote_path="borg-ui/repositories/app",
        sync_policy="manual",
        extra_flags=["--fast-list"],
    )

    assert storage.backend == "rclone"
    assert storage.cache_path == "/srv/borg/app"
    assert storage.sync_direction == "primary_to_remote"
    assert storage.sync_status == "pending"
    assert storage.extra_flags == ["--fast-list"]


@pytest.mark.unit
def test_build_ssh_mirror_storage_records_server_owned_mount_strategy():
    service = RcloneRepositoryService(cache_root="/cache")

    storage = service.build_mirror_storage(
        repository_id=9,
        source_path="ssh://borg@storage.example:22/backups/app",
        source_backend="ssh",
        remote_id=3,
        remote_path="borg-ui/repositories/app",
        sync_policy="manual",
    )

    assert storage.backend == "rclone"
    assert storage.cache_path is None
    assert storage.sync_direction == "sshfs_mount_to_remote"
    assert storage.sync_status == "pending"


@pytest.mark.unit
def test_build_agent_mirror_storage_records_agent_owned_sync_strategy():
    service = RcloneRepositoryService(cache_root="/cache")

    storage = service.build_mirror_storage(
        repository_id=9,
        source_path="/agent/repositories/app",
        source_backend="agent",
        remote_id=3,
        remote_path="borg-ui/repositories/app",
        sync_policy="manual",
    )

    assert storage.backend == "rclone"
    assert storage.cache_path is None
    assert storage.sync_direction == "agent_to_remote"
    assert storage.sync_status == "pending"


@pytest.mark.unit
def test_build_scheduled_mirror_storage_records_schedule_metadata():
    service = RcloneRepositoryService(cache_root="/cache")
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    storage = service.build_mirror_storage(
        repository_id=9,
        source_path="/srv/borg/app",
        remote_id=3,
        remote_path="borg-ui/repositories/app",
        sync_policy="scheduled",
        sync_cron_expression="0 */6 * * *",
        sync_timezone="UTC",
        now=now,
    )

    assert storage.sync_policy == "scheduled"
    assert storage.sync_cron_expression == "0 */6 * * *"
    assert storage.sync_timezone == "UTC"
    assert storage.next_scheduled_sync_at is not None
    assert storage.next_scheduled_sync_at > now.replace(tzinfo=None)
    assert storage.last_scheduled_sync_at is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_mirror_uses_primary_repository_path_source(db_session):
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path="/srv/borg/app", encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/srv/borg/app",
        sync_policy="manual",
        sync_status="pending",
        sync_direction="primary_to_remote",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    await service.sync_repository(db_session, repository)

    assert rclone.sync_calls[0][0] == "/srv/borg/app"
    assert rclone.sync_calls[0][1] == "prod-s3:borg-ui/repositories/app"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_records_manual_job_without_advancing_schedule(
    db_session,
):
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path="/srv/borg/app", encryption="none")
    original_next_run = datetime(2026, 1, 1, 18, 0)
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/srv/borg/app",
        sync_policy="scheduled",
        sync_status="pending",
        sync_direction="primary_to_remote",
        sync_cron_expression="0 */6 * * *",
        sync_timezone="UTC",
        next_scheduled_sync_at=original_next_run,
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    service = RcloneRepositoryService(
        cache_root="/cache", service=_VerboseRecordingRcloneService()
    )

    status = await service.sync_repository(
        db_session,
        repository,
        triggered_by="manual",
    )

    db_session.refresh(storage)
    from app.database.models import Operation
    from app.services.operations.rclone_facade import RcloneSyncFacade

    sync_job = RcloneSyncFacade(
        db_session,
        db_session.query(Operation)
        .filter(
            Operation.kind == "rclone_sync",
            Operation.repository_id == repository.id,
            Operation.trigger == "manual",
        )
        .one(),
    )
    assert status["sync_status"] == "current"
    assert storage.next_scheduled_sync_at == original_next_run
    assert storage.last_scheduled_sync_at is None
    assert sync_job.repository_id == repository.id
    assert sync_job.status == "completed"
    assert sync_job.triggered_by == "manual"
    assert sync_job.scheduled_for is None
    assert sync_job.log_text == "copied 2 files"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_agent_mirror_queues_agent_owned_rclone_job(
    db_session, monkeypatch
):
    remote = RcloneRemote(
        id=3,
        name="prod-s3",
        provider="s3",
        config_source="managed",
        redacted_config={"type": "s3", "provider": "AWS"},
    )
    agent = AgentMachine(
        id=7,
        name="Laptop",
        agent_id="agt_laptop",
        token_hash="hash",
        token_prefix="token",
        status="online",
        capabilities=["repository.rclone_sync"],
    )
    repository = Repository(
        id=9,
        name="Agent App",
        path="/agent/repositories/app",
        encryption="none",
        execution_target="agent",
        executor_type="agent",
        agent_machine_id=7,
    )
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=None,
        sync_policy="manual",
        sync_status="pending",
        sync_direction="agent_to_remote",
        extra_flags=["--fast-list"],
    )
    db_session.add_all([remote, agent, repository, storage])
    db_session.commit()
    queued_jobs = []

    def fake_queue(db, repo, *, job_kind, operation=None, **_kwargs):
        queued_jobs.append({"repo": repo, "job_kind": job_kind, "operation": operation})
        return SimpleNamespace(id=42)

    async def fake_wait(db, agent_job_id, *, timeout_seconds, **_kwargs):
        return {"return_code": 0, "stdout": "synced", "stderr": ""}

    monkeypatch.setattr(
        "app.services.rclone_repository_service.queue_agent_repository_operation_job",
        fake_queue,
        raising=False,
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.wait_for_agent_repository_operation_job",
        fake_wait,
        raising=False,
    )
    service = RcloneRepositoryService(cache_root="/cache")

    status = await service.sync_repository(db_session, repository)

    assert queued_jobs[0]["job_kind"] == "repository.rclone_sync"
    assert queued_jobs[0]["operation"]["rclone"]["remote_name"] == "prod-s3"
    assert queued_jobs[0]["operation"]["rclone"]["remote_path"] == (
        "borg-ui/repositories/app"
    )
    assert queued_jobs[0]["operation"]["rclone"]["source_path"] == (
        "/agent/repositories/app"
    )
    assert queued_jobs[0]["operation"]["rclone"]["config"] == {
        "type": "s3",
        "provider": "AWS",
    }
    assert status["sync_status"] == "current"
    assert status["sync_direction"] == "agent_to_remote"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_agent_mirror_records_failed_agent_result(
    db_session, monkeypatch
):
    remote = RcloneRemote(
        id=4,
        name="prod-s3",
        provider="s3",
        config_source="managed",
        redacted_config={"type": "s3", "provider": "AWS"},
    )
    agent = AgentMachine(
        id=8,
        name="Laptop",
        agent_id="agt_laptop_failed_sync",
        token_hash="hash",
        token_prefix="token",
        status="online",
        capabilities=["repository.rclone_sync"],
    )
    repository = Repository(
        id=10,
        name="Agent App Failed",
        path="/agent/repositories/app",
        encryption="none",
        execution_target="agent",
        executor_type="agent",
        agent_machine_id=8,
    )
    storage = RepositoryStorage(
        repository_id=10,
        backend="rclone",
        rclone_remote_id=4,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=None,
        sync_policy="manual",
        sync_status="pending",
        sync_direction="agent_to_remote",
    )
    db_session.add_all([remote, agent, repository, storage])
    db_session.commit()

    def fake_queue(db, repo, *, job_kind, operation=None, **_kwargs):
        return SimpleNamespace(id=43)

    async def fake_wait(db, agent_job_id, *, timeout_seconds, **_kwargs):
        return {"return_code": 2, "stdout": "", "stderr": "remote denied"}

    monkeypatch.setattr(
        "app.services.rclone_repository_service.queue_agent_repository_operation_job",
        fake_queue,
        raising=False,
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.wait_for_agent_repository_operation_job",
        fake_wait,
        raising=False,
    )
    service = RcloneRepositoryService(cache_root="/cache")

    status = await service.sync_repository(db_session, repository)

    assert status["sync_status"] == "failed"
    assert status["last_sync_error"] == "remote denied"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_ssh_mirror_mounts_server_owned_source(db_session):
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(
        id=9,
        name="SSH App",
        path="ssh://borg@storage.example:22/backups/app",
        connection_id=7,
        encryption="none",
        repository_type="ssh",
    )
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=None,
        sync_policy="manual",
        sync_status="pending",
        sync_direction="sshfs_mount_to_remote",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    rclone = _RecordingRcloneService()
    mount_service = _RecordingMountService()
    service = RcloneRepositoryService(
        cache_root="/cache", service=rclone, ssh_mount_service=mount_service
    )

    await service.sync_repository(db_session, repository)

    assert mount_service.mount_calls == [(7, "/backups/app", None, True, None)]
    assert rclone.sync_calls[0][0] == "/tmp/sshfs_mount_9/backups/app"
    assert rclone.sync_calls[0][1] == "prod-s3:borg-ui/repositories/app"
    assert mount_service.unmount_calls == [("mount-ssh-repo", True)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_ssh_mirror_mounts_with_sftp_key(db_session):
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(
        id=9,
        name="SSH App",
        path="ssh://borg@storage.example:22/backups/app",
        connection_id=7,
        encryption="none",
        repository_type="ssh",
    )
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        sftp_ssh_key_id=11,
        cache_path=None,
        sync_policy="manual",
        sync_status="pending",
        sync_direction="sshfs_mount_to_remote",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    mount_service = _RecordingMountService()
    service = RcloneRepositoryService(
        cache_root="/cache",
        service=_RecordingRcloneService(),
        ssh_mount_service=mount_service,
    )

    status = await service.sync_repository(db_session, repository)

    assert mount_service.mount_calls == [(7, "/backups/app", None, True, 11)]
    assert status["sftp_ssh_key_id"] == 11


@pytest.mark.unit
@pytest.mark.asyncio
async def test_preflight_remote_path_blocks_unverified_non_empty_target():
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    service = RcloneRepositoryService(
        cache_root="/cache",
        service=_ListingRcloneService([{"Name": "existing-repo", "IsDir": True}]),
    )

    with pytest.raises(ValueError, match="not empty"):
        await service.preflight_remote_path(
            remote,
            "borg-ui/repositories/app",
            verified_non_empty=False,
        )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_preflight_remote_path_allows_verified_non_empty_target():
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    service = RcloneRepositoryService(
        cache_root="/cache",
        service=_ListingRcloneService([{"Name": "existing-repo", "IsDir": True}]),
    )

    await service.preflight_remote_path(
        remote,
        "borg-ui/repositories/app",
        verified_non_empty=True,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_persists_failure_when_rclone_raises(
    db_session, tmp_path
):
    cache_path = tmp_path / "cache" / "repositories" / "9"
    cache_path.mkdir(parents=True)
    (cache_path / "config").write_text("[repository]")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="pending",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()

    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=_ExplodingRcloneService()
    )

    status = await service.sync_repository(db_session, repository)

    db_session.refresh(storage)
    assert status["sync_status"] == "failed"
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "rclone timed out"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_repository_persists_failure_when_cache_swap_fails(
    db_session, tmp_path, monkeypatch
):
    cache_path = tmp_path / "cache" / "repositories" / "9"
    cache_path.mkdir(parents=True)
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="pending",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()

    def raise_swap_error(*args, **kwargs):
        raise RuntimeError("cache swap failed")

    monkeypatch.setattr(
        "app.services.rclone_repository_service.os.replace", raise_swap_error
    )
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=_SuccessfulRcloneService()
    )

    status = await service.hydrate_repository(db_session, repository)

    db_session.refresh(storage)
    assert status["sync_status"] == "failed"
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "cache swap failed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_repository_records_completed_hydrate_job(db_session, tmp_path):
    cache_path = tmp_path / "cache" / "repositories" / "9"
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="pending",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"),
        service=_VerboseRecordingRcloneService(),
    )

    status = await service.hydrate_repository(db_session, repository)

    db_session.refresh(storage)
    from app.database.models import Operation, OperationRcloneDetails
    from app.services.operations.rclone_facade import RcloneSyncFacade

    hydrate_details = (
        db_session.query(OperationRcloneDetails)
        .filter(OperationRcloneDetails.operation == "hydrate")
        .one()
    )
    hydrate_job = RcloneSyncFacade(
        db_session, db_session.get(Operation, hydrate_details.operation_id)
    )
    assert status["sync_status"] == "current"
    assert storage.last_hydrated_at is not None
    assert hydrate_job.direction == "remote_to_cache"
    assert hydrate_job.status == "completed"
    assert hydrate_job.triggered_by == "manual"
    assert hydrate_job.log_text == "copied 2 files"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_repository_persists_failure_when_rclone_raises(
    db_session, tmp_path
):
    cache_path = tmp_path / "cache" / "repositories" / "9"
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="pending",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()

    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=_ExplodingRcloneService()
    )

    status = await service.hydrate_repository(db_session, repository)

    db_session.refresh(storage)
    assert status["sync_status"] == "failed"
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "rclone timed out"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("failure_step", ["parent", "staging"])
async def test_hydrate_repository_records_staging_failure_without_touching_cache(
    db_session, tmp_path, monkeypatch, failure_step
):
    from app.database.models import Operation, OperationRcloneDetails
    from app.services.operations.rclone_facade import RcloneSyncFacade

    cache_path = tmp_path / "cache" / "repositories" / "9"
    cache_path.mkdir(parents=True)
    sentinel = cache_path / "keep"
    sentinel.write_text("existing repository")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="current",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()

    def refuse_directory(*args, **kwargs):
        raise PermissionError("cache parent is not writable")

    if failure_step == "parent":
        monkeypatch.setattr("pathlib.Path.mkdir", refuse_directory)
    else:
        monkeypatch.setattr(
            "app.services.rclone_repository_service.tempfile.mkdtemp", refuse_directory
        )
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=rclone
    )

    status = await service.hydrate_repository(db_session, repository)

    db_session.expire_all()
    details = db_session.query(OperationRcloneDetails).one()
    job = RcloneSyncFacade(db_session, db_session.get(Operation, details.operation_id))
    assert status["sync_status"] == "failed"
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "cache parent is not writable"
    assert job.status == "failed"
    assert job.error_text == "cache parent is not writable"
    assert job.log_text == "cache parent is not writable"
    assert job.started_at is not None
    assert job.completed_at is not None
    assert storage.last_hydrated_at is None
    assert sentinel.read_text() == "existing repository"
    assert list(cache_path.parent.glob(".hydrate-*")) == []
    assert rclone.sync_calls == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mount_table", ["root", "nested", "unavailable"])
async def test_hydrate_refuses_a_mounted_local_copy_before_downloading(
    db_session, tmp_path, monkeypatch, mount_table
):
    # Replacing a mount root empties it, then fails on the busy root; a
    # top-level volume also stages in "/" (dashboard 2cc76f103cf176a5).
    cache_path = tmp_path / "volume"
    (cache_path / "data").mkdir(parents=True)
    sentinel = cache_path / "data" / "keep"
    sentinel.write_text("existing repository")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="current",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    monkeypatch.setattr(
        "app.utils.fs.active_mount_points",
        lambda: {
            "root": {str(cache_path)},
            "nested": {str(cache_path / "data")},
            "unavailable": None,
        }[mount_table],
    )
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=rclone
    )

    status = await service.hydrate_repository(db_session, repository)

    assert status["sync_status"] == "failed"
    assert "mount" in storage.last_sync_error
    assert rclone.sync_calls == []
    assert sentinel.read_text() == "existing repository"
    assert list(tmp_path.glob(".hydrate-*")) == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_replaces_the_directory_the_kernel_resolves(db_session, tmp_path):
    # "link/../repo" with link -> real/sub is real/repo to the kernel but
    # tmp/repo lexically; removal and swap must agree on real/repo.
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real" / "sub")
    kernel_target = tmp_path / "real" / "repo"
    kernel_target.mkdir()
    (kernel_target / "old").write_text("old copy")
    lexical_target = tmp_path / "repo"
    lexical_target.mkdir()
    (lexical_target / "keep").write_text("unrelated")
    stored = str(tmp_path / "link" / ".." / "repo")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=stored, encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=stored,
        sync_policy="after_success",
        sync_status="current",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=_MarkerWritingRcloneService()
    )

    status = await service.hydrate_repository(db_session, repository)

    assert status["sync_status"] == "current"
    assert (lexical_target / "keep").read_text() == "unrelated"
    assert not (lexical_target / "restored").exists()
    assert not (kernel_target / "old").exists()
    assert (kernel_target / "restored").read_text() == "from remote"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_does_not_swap_when_a_parent_symlink_moved(db_session, tmp_path):
    # The stored path leads elsewhere by the time the download ends; the
    # directory resolved at the start must not be replaced.
    (tmp_path / "a" / "repo").mkdir(parents=True)
    (tmp_path / "a" / "repo" / "old").write_text("old copy")
    (tmp_path / "b").mkdir()
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "a")

    class RetargetingRcloneService(_RecordingRcloneService):
        async def sync(self, source, destination, **kwargs):
            link.unlink()
            link.symlink_to(tmp_path / "b")
            return await super().sync(source, destination, **kwargs)

    stored = str(link / "repo")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=stored, encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=stored,
        sync_policy="after_success",
        sync_status="current",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=RetargetingRcloneService()
    )

    status = await service.hydrate_repository(db_session, repository)

    assert status["sync_status"] == "failed"
    assert "no longer leads" in storage.last_sync_error
    assert (tmp_path / "a" / "repo" / "old").read_text() == "old copy"
    assert list((tmp_path / "a").glob(".hydrate-*")) == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("through", ["file", "missing"])
async def test_hydrate_refuses_a_path_the_kernel_cannot_traverse(
    db_session, tmp_path, through
):
    # realpath collapses "x/.." lexically; the kernel refuses it when x is a
    # file (ENOTDIR) or missing, so tmp/repo is not what the path names.
    if through == "file":
        (tmp_path / "x").write_text("a file")
    lexical_target = tmp_path / "repo"
    lexical_target.mkdir()
    (lexical_target / "keep").write_text("unrelated")
    stored = str(tmp_path / "x" / ".." / "repo")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=stored, encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=stored,
        sync_policy="after_success",
        sync_status="current",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=rclone
    )

    status = await service.hydrate_repository(db_session, repository)

    assert status["sync_status"] == "failed"
    assert rclone.sync_calls == []
    assert (lexical_target / "keep").read_text() == "unrelated"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("occupant", ["symlink", "file"])
async def test_hydrate_refuses_a_symlink_or_file_at_the_local_path(
    db_session, tmp_path, occupant
):
    # The old rmtree refused both; following the symlink would delete its
    # target, unlinking the file would report a restore that replaced it.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep").write_text("not the repository")
    local = tmp_path / "repo"
    if occupant == "symlink":
        local.symlink_to(elsewhere)
    else:
        local.write_text("a file")
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(local), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(local),
        sync_policy="after_success",
        sync_status="current",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=rclone
    )

    status = await service.hydrate_repository(db_session, repository)

    assert status["sync_status"] == "failed"
    assert "not a directory" in storage.last_sync_error
    assert rclone.sync_calls == []
    assert (elsewhere / "keep").read_text() == "not the repository"
    if occupant == "symlink":
        assert local.is_symlink()
    else:
        assert local.read_text() == "a file"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_repository_leaves_no_temp_dir_for_an_unknown_job(
    db_session, tmp_path
):
    cache_path = tmp_path / "cache" / "repositories" / "9"
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=str(cache_path), encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=str(cache_path),
        sync_policy="after_success",
        sync_status="pending",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=_ExplodingRcloneService()
    )

    with pytest.raises(ValueError, match="was not found"):
        await service.hydrate_repository(db_session, repository, job_id=999)

    leftovers = list(cache_path.parent.glob(".hydrate-*"))
    assert leftovers == []


def _rclone_repository_and_storage(db_session, *, cache_path="/srv/borg/app"):
    """Phase 6 helper: a cloud repository ready to sync."""
    remote = RcloneRemote(id=3, name="prod-s3", provider="s3")
    repository = Repository(id=9, name="App", path=cache_path, encryption="none")
    storage = RepositoryStorage(
        repository_id=9,
        backend="rclone",
        rclone_remote_id=3,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=cache_path,
        sync_policy="manual",
        sync_status="pending",
        sync_direction="primary_to_remote",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    return repository, storage


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_writes_an_operation_and_its_details(db_session):
    from app.database.models import Operation, OperationRcloneDetails

    repository, storage = _rclone_repository_and_storage(db_session)
    service = RcloneRepositoryService(
        cache_root="/cache", service=_VerboseRecordingRcloneService()
    )

    await service.sync_repository(db_session, repository, triggered_by="manual")

    op = db_session.query(Operation).filter(Operation.kind == "rclone_sync").one()
    details = db_session.get(OperationRcloneDetails, op.id)
    assert op.category == "mirror"
    assert op.trigger == "manual"
    assert op.status == "completed"
    assert op.repository_id == repository.id
    assert details.operation == "sync"
    assert details.direction == "primary_to_remote"
    assert details.log_text == "copied 2 files"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_records_an_initial_sync_as_the_import_trigger(
    db_session,
):
    from app.database.models import Operation

    repository, storage = _rclone_repository_and_storage(db_session)
    service = RcloneRepositoryService(
        cache_root="/cache", service=_RecordingRcloneService()
    )

    await service.sync_repository(db_session, repository, triggered_by="initial")

    op = db_session.query(Operation).filter(Operation.kind == "rclone_sync").one()
    assert op.trigger == "import"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_reuses_the_operation_the_runner_dispatched(db_session):
    """The executor passes its own operation id; the service must drive that
    row rather than create a second one."""
    from app.database.models import Operation
    from app.services.operations.enqueue import enqueue

    repository, storage = _rclone_repository_and_storage(db_session)
    op = enqueue(
        db_session,
        "rclone_sync",
        repository_id=repository.id,
        trigger="schedule",
    )
    service = RcloneRepositoryService(
        cache_root="/cache", service=_RecordingRcloneService()
    )

    await service.sync_repository(
        db_session, repository, triggered_by="schedule", job_id=op.id
    )

    assert (
        db_session.query(Operation).filter(Operation.kind == "rclone_sync").count() == 1
    )
    db_session.refresh(op)
    assert op.status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_repository_records_a_failure_on_the_operation(db_session):
    from app.database.models import Operation, OperationRcloneDetails

    repository, storage = _rclone_repository_and_storage(db_session)

    class _FailingRcloneService:
        async def sync(self, source, destination, **kwargs):
            raise RuntimeError("remote refused the connection")

    service = RcloneRepositoryService(
        cache_root="/cache", service=_FailingRcloneService()
    )

    await service.sync_repository(db_session, repository, triggered_by="manual")

    op = db_session.query(Operation).filter(Operation.kind == "rclone_sync").one()
    details = db_session.get(OperationRcloneDetails, op.id)
    assert op.status == "failed"
    assert "remote refused" in (details.error_text or "")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_refuses_a_mirror_without_a_local_copy(db_session, tmp_path):
    # A mirror of an SSH or agent repository has no cache path on this server;
    # hydrating it crashed on Path(None) (dashboard 9732c2c8907a30eb).
    remote = RcloneRemote(id=4, name="smb", provider="smb")
    repository = Repository(id=10, name="Remote", path="ssh://h/r", encryption="none")
    storage = RepositoryStorage(
        repository_id=10,
        backend="rclone",
        rclone_remote_id=4,
        rclone_remote_path="borg/r",
        cache_path=None,
        sync_policy="after_success",
        sync_status="pending",
    )
    db_session.add_all([remote, repository, storage])
    db_session.commit()
    service = RcloneRepositoryService(
        cache_root=str(tmp_path / "cache"), service=_SuccessfulRcloneService()
    )

    with pytest.raises(ValueError, match="no local copy"):
        await service.hydrate_repository(db_session, repository)


@pytest.mark.unit
def test_hydrate_target_resolution(tmp_path):
    from app.services.rclone_repository_service import _resolve_hydrate_target

    (tmp_path / "live").mkdir()
    (tmp_path / "repo").mkdir()
    # A missing folder after a ".." through an existing one is created later.
    assert _resolve_hydrate_target(str(tmp_path / "live/../lost/repo")) == str(
        tmp_path.resolve() / "lost" / "repo"
    )
    # A trailing "." is the folder itself.
    assert _resolve_hydrate_target(str(tmp_path / "repo") + "/./.") == str(
        tmp_path.resolve() / "repo"
    )
    # ".." through a missing folder, or a trailing "..", is refused.
    with pytest.raises(FileNotFoundError):
        _resolve_hydrate_target(str(tmp_path / "missing/../repo"))
    with pytest.raises(OSError, match="does not name a repository folder"):
        _resolve_hydrate_target(str(tmp_path / "repo") + "/..")


def _mirrored(db_session, folder, **storage):
    repository = Repository(id=9, name="Old", path=str(folder), encryption="none")
    db_session.add_all(
        [
            RcloneRemote(id=3, name="prod-s3", provider="s3"),
            repository,
            RepositoryStorage(
                repository_id=9,
                backend="rclone",
                rclone_remote_id=3,
                rclone_remote_path="borg-ui/repositories/app",
                cache_path=str(folder),
                sync_policy="scheduled",
                sync_direction="primary_to_remote",
                **storage,
            ),
        ]
    )
    db_session.commit()
    return repository


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_leaves_the_cloud_copy_when_the_folder_is_empty(
    db_session, tmp_path
):
    """The mount point of an unplugged disk: rclone sync would delete the
    whole cloud copy to match it."""
    repository = _mirrored(db_session, tmp_path)
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    status = await service.sync_repository(db_session, repository)
    assert rclone.sync_calls == []
    assert status["sync_status"] == "failed"
    assert "no Borg repository was found" in status["last_sync_error"]

    # The disk is back.
    (tmp_path / "config").write_text("[repository]")
    await service.sync_repository(db_session, repository)
    assert len(rclone.sync_calls) == 1


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["sync_repository", "hydrate_repository"])
async def test_mirror_does_not_touch_a_folder_another_repository_took_over(
    db_session, tmp_path, action
):
    folder = tmp_path / "borg-ui"
    folder.mkdir()
    (folder / "config").write_text("[repository]")
    repository = _mirrored(db_session, folder)
    repository.path = f"{folder} (previous host 9)"
    db_session.flush()
    db_session.add(Repository(name="New", path=str(folder), encryption="none"))
    db_session.commit()
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    status = await getattr(service, action)(db_session, repository)
    assert rclone.sync_calls == []
    assert status["sync_status"] == "failed"
    assert "now belongs to the repository New" in status["last_sync_error"]
    assert (folder / "config").exists()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hydrate_fails_when_folder_is_taken_over_during_download(
    db_session, tmp_path
):
    folder = tmp_path / "borg-ui"
    folder.mkdir()
    (folder / "config").write_text("[repository]")
    repository = _mirrored(db_session, folder)

    async def takeover(*args, **kwargs):
        repository.path = f"{folder} (previous host 9)"
        db_session.flush()
        db_session.add(Repository(name="New", path=str(folder), encryption="none"))
        db_session.commit()
        return SimpleNamespace(success=True, stdout="", stderr="", return_code=0)

    rclone = _RecordingRcloneService()
    rclone.sync = takeover
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    status = await service.hydrate_repository(db_session, repository)
    assert status["sync_status"] == "failed"
    assert "now belongs to the repository New" in status["last_sync_error"]
    assert (folder / "config").exists()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_accepts_borg2_config_layout(db_session, tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    config = folder / "config"
    config.mkdir()
    for name in ("version", "id", "readme"):
        (config / name).write_text("x")
    repository = _mirrored(db_session, folder)
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    status = await service.sync_repository(db_session, repository)
    assert len(rclone.sync_calls) == 1
    assert status["sync_status"] == "current"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sync_refuses_invalid_config_directory(db_session, tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / "config").mkdir()  # not a Borg 1 file, not a valid Borg 2 dir
    repository = _mirrored(db_session, folder)
    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    status = await service.sync_repository(db_session, repository)
    assert rclone.sync_calls == []
    assert status["sync_status"] == "failed"
    assert "no Borg repository was found" in status["last_sync_error"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["sync_repository", "hydrate_repository"])
async def test_mirror_refuses_folder_owned_through_symlinked_parent(
    db_session, tmp_path, action
):
    real = tmp_path / "real"
    alias = tmp_path / "alias"
    real.mkdir()
    alias.symlink_to(real)
    folder = alias / "repo"
    folder.mkdir()
    (folder / "config").write_text("[repository]")

    repository = _mirrored(db_session, folder)
    db_session.add(Repository(name="Other", path=str(real / "repo"), encryption="none"))
    db_session.commit()

    rclone = _RecordingRcloneService()
    service = RcloneRepositoryService(cache_root="/cache", service=rclone)

    status = await getattr(service, action)(db_session, repository)
    assert rclone.sync_calls == []
    assert status["sync_status"] == "failed"
    assert "now belongs to the repository Other" in status["last_sync_error"]
