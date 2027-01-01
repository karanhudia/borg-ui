from __future__ import annotations

import configparser
import os
import shlex
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.core.borg_router import BorgRouter
from app.services.operations.enqueue import enqueue
from app.services.operations.rclone_facade import (
    LEGACY_TO_TRIGGER,
    RcloneSyncFacade,
    resolve_rclone_job,
)
from app.database.models import (
    Repository,
    RepositoryStorage,
    RcloneRemote,
)
from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
from app.services.repository_executor import (
    queue_agent_repository_operation_job,
    wait_for_agent_repository_operation_job,
)
from app.services.rclone_service import RcloneService, rclone_service
from app.utils import fs
from app.utils.schedule_time import (
    DEFAULT_SCHEDULE_TIMEZONE,
    calculate_next_cron_run,
    normalize_schedule_timezone,
    to_utc_naive,
)


VALID_SYNC_POLICIES = {"after_success", "manual", "scheduled"}
SYNC_DIRECTION_CACHE_TO_REMOTE = "cache_to_remote"
SYNC_DIRECTION_PRIMARY_TO_REMOTE = "primary_to_remote"
SYNC_DIRECTION_SSHFS_TO_REMOTE = "sshfs_mount_to_remote"
SYNC_DIRECTION_AGENT_TO_REMOTE = "agent_to_remote"


def normalize_rclone_relative_path(value: str) -> str:
    normalized = "/".join(part for part in value.strip().split("/") if part)
    if not normalized:
        raise ValueError("rclone remote path is required")
    if value.strip().startswith("/") or normalized.startswith("../"):
        raise ValueError("rclone remote path must be relative")
    if any(part == ".." for part in normalized.split("/")):
        raise ValueError("rclone remote path cannot traverse directories")
    if ":" in normalized.split("/", 1)[0]:
        raise ValueError("rclone remote path must not include a remote prefix")
    return normalized


def normalize_extra_flags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part for part in shlex.split(value) if part]
    if isinstance(value, list):
        return [str(part) for part in value if str(part).strip()]
    raise ValueError("rclone extra flags must be a list or string")


class RcloneRepositoryService:
    def __init__(
        self,
        *,
        cache_root: str | None = None,
        service: RcloneService | None = None,
        ssh_mount_service: Any | None = None,
    ):
        self.cache_root = cache_root or settings.rclone_cache_root
        self.service = service or rclone_service
        self.ssh_mount_service = ssh_mount_service

    def derive_cache_path(self, repository_id: int) -> str:
        return str(Path(self.cache_root) / "repositories" / str(repository_id))

    def compose_target(self, remote: RcloneRemote, relative_path: str) -> str:
        return f"{remote.name}:{normalize_rclone_relative_path(relative_path)}"

    def serialize_status(
        self,
        repository: Repository,
        storage: RepositoryStorage,
        remote: RcloneRemote | None,
    ) -> dict[str, Any]:
        return {
            "repository_id": repository.id,
            "backend": storage.backend,
            "rclone_remote_id": storage.rclone_remote_id,
            "rclone_remote_name": remote.name if remote else None,
            "rclone_remote_path": storage.rclone_remote_path,
            "sftp_ssh_key_id": storage.sftp_ssh_key_id,
            "rclone_target": self.compose_target(remote, storage.rclone_remote_path)
            if remote and storage.rclone_remote_path
            else None,
            "cache_path": storage.cache_path,
            "cache_present": self._cache_present(storage),
            "sync_policy": storage.sync_policy,
            "sync_direction": storage.sync_direction,
            "sync_status": storage.sync_status,
            "sync_cron_expression": storage.sync_cron_expression,
            "sync_timezone": storage.sync_timezone or DEFAULT_SCHEDULE_TIMEZONE,
            "last_scheduled_sync_at": _iso(storage.last_scheduled_sync_at),
            "next_scheduled_sync_at": _iso(storage.next_scheduled_sync_at),
            "last_synced_at": _iso(storage.last_synced_at),
            "last_hydrated_at": _iso(storage.last_hydrated_at),
            "last_remote_check_at": _iso(storage.last_remote_check_at),
            "last_sync_error": storage.last_sync_error,
            "extra_flags": storage.extra_flags or [],
        }

    def get_storage(self, db: Session, repository_id: int) -> RepositoryStorage:
        storage = (
            db.query(RepositoryStorage)
            .filter(RepositoryStorage.repository_id == repository_id)
            .first()
        )
        if not storage or storage.backend != "rclone":
            raise ValueError("repository is not rclone-backed")
        return storage

    def get_remote(self, db: Session, storage: RepositoryStorage) -> RcloneRemote:
        remote = (
            db.query(RcloneRemote)
            .filter(RcloneRemote.id == storage.rclone_remote_id)
            .first()
        )
        if not remote:
            raise ValueError("rclone remote not found")
        return remote

    def build_storage(
        self,
        *,
        repository_id: int,
        remote_id: int,
        remote_path: str,
        sync_policy: str = "after_success",
        extra_flags: Any = None,
        sync_cron_expression: str | None = None,
        sync_timezone: str | None = None,
        now: datetime | None = None,
    ) -> RepositoryStorage:
        if sync_policy not in VALID_SYNC_POLICIES:
            raise ValueError("invalid rclone sync policy")
        storage = RepositoryStorage(
            repository_id=repository_id,
            backend="rclone",
            rclone_remote_id=remote_id,
            rclone_remote_path=normalize_rclone_relative_path(remote_path),
            cache_path=self.derive_cache_path(repository_id),
            sync_policy=sync_policy,
            sync_status="pending",
            extra_flags=normalize_extra_flags(extra_flags),
        )
        self.configure_schedule(
            storage,
            sync_policy=sync_policy,
            sync_cron_expression=sync_cron_expression,
            sync_timezone=sync_timezone,
            now=now,
        )
        return storage

    def build_mirror_storage(
        self,
        *,
        repository_id: int,
        source_path: str,
        source_backend: str = "local",
        remote_id: int,
        remote_path: str,
        sync_policy: str = "after_success",
        extra_flags: Any = None,
        sync_cron_expression: str | None = None,
        sync_timezone: str | None = None,
        sftp_ssh_key_id: int | None = None,
        now: datetime | None = None,
    ) -> RepositoryStorage:
        if sync_policy not in VALID_SYNC_POLICIES:
            raise ValueError("invalid rclone sync policy")
        normalized_source = str(source_path).strip()
        if not normalized_source:
            raise ValueError("repository path is required for cloud mirror")
        source_backend = (source_backend or "local").strip().lower()
        if source_backend == "ssh":
            cache_path = None
            sync_direction = SYNC_DIRECTION_SSHFS_TO_REMOTE
        elif source_backend == "agent":
            cache_path = None
            sync_direction = SYNC_DIRECTION_AGENT_TO_REMOTE
        else:
            cache_path = normalized_source
            sync_direction = SYNC_DIRECTION_PRIMARY_TO_REMOTE
        storage = RepositoryStorage(
            repository_id=repository_id,
            backend="rclone",
            rclone_remote_id=remote_id,
            rclone_remote_path=normalize_rclone_relative_path(remote_path),
            cache_path=cache_path,
            sftp_ssh_key_id=sftp_ssh_key_id if source_backend == "ssh" else None,
            sync_policy=sync_policy,
            sync_direction=sync_direction,
            sync_status="pending",
            extra_flags=normalize_extra_flags(extra_flags),
        )
        self.configure_schedule(
            storage,
            sync_policy=sync_policy,
            sync_cron_expression=sync_cron_expression,
            sync_timezone=sync_timezone,
            now=now,
        )
        return storage

    def configure_schedule(
        self,
        storage: RepositoryStorage,
        *,
        sync_policy: str | None = None,
        sync_cron_expression: str | None = None,
        sync_timezone: str | None = None,
        now: datetime | None = None,
    ) -> None:
        policy = sync_policy or storage.sync_policy or "after_success"
        if policy not in VALID_SYNC_POLICIES:
            raise ValueError("invalid rclone sync policy")

        storage.sync_policy = policy
        if policy != "scheduled":
            storage.sync_cron_expression = None
            storage.sync_timezone = normalize_schedule_timezone(sync_timezone)
            storage.next_scheduled_sync_at = None
            return

        cron_expression = (
            sync_cron_expression
            if sync_cron_expression is not None
            else storage.sync_cron_expression
        )
        cron_expression = (cron_expression or "").strip()
        if not cron_expression:
            raise ValueError("rclone schedule cron expression is required")

        timezone_name = normalize_schedule_timezone(
            sync_timezone if sync_timezone is not None else storage.sync_timezone
        )
        storage.sync_cron_expression = cron_expression
        storage.sync_timezone = timezone_name
        storage.next_scheduled_sync_at = calculate_next_cron_run(
            cron_expression,
            now,
            timezone_name,
        )

    def _cache_present(self, storage: RepositoryStorage) -> bool:
        if storage.sync_direction in {
            SYNC_DIRECTION_SSHFS_TO_REMOTE,
            SYNC_DIRECTION_AGENT_TO_REMOTE,
        }:
            return True
        if not storage.cache_path:
            return False
        return os.path.isdir(storage.cache_path)

    def _get_ssh_mount_service(self):
        if self.ssh_mount_service is not None:
            return self.ssh_mount_service
        from app.services.mount_service import mount_service

        return mount_service

    def _ssh_repository_remote_path(self, repository: Repository) -> str:
        source = (repository.path or "").strip()
        if not source:
            raise ValueError("SSH repository path is required for cloud mirror")
        if source.startswith("ssh://"):
            # raises for a URL that names no directory to mount
            return BorgRouter(repository).ssh_repository_directory()
        return source

    async def _mount_ssh_repository_source(
        self, repository: Repository, storage: RepositoryStorage
    ) -> tuple[str, str, Any]:
        if not repository.connection_id:
            raise ValueError("SSH cloud mirror requires a stored SSH connection")
        remote_path = self._ssh_repository_remote_path(repository)
        mount_service = self._get_ssh_mount_service()
        # rclone only reads the source, so never mount it writable.
        _temp_root, mount_id = await mount_service.mount_ssh_directory(
            repository.connection_id,
            remote_path,
            read_only=True,
            ssh_key_id=storage.sftp_ssh_key_id,
        )
        mount_info = mount_service.active_mounts.get(mount_id)
        mount_point = getattr(mount_info, "mount_point", None)
        if not mount_point:
            await mount_service.unmount(mount_id, force=True)
            raise ValueError("SSH cloud mirror mount did not return a mount point")
        return mount_point, mount_id, mount_service

    def _rclone_config_section(self, remote: RcloneRemote) -> dict[str, str]:
        """Read a remote's real values from the server's rclone.conf.

        redacted_config stores secrets as "***" for display, so it cannot be
        used to build a working config for an agent.
        """
        config_path = remote.config_path or str(
            Path(settings.rclone_config_root) / "rclone.conf"
        )
        parser = configparser.RawConfigParser()
        try:
            with open(config_path, encoding="utf-8") as handle:
                parser.read_file(handle)
        # UnicodeError too: a config with non-UTF-8 bytes raises
        # UnicodeDecodeError, which is a ValueError rather than an OSError and
        # would otherwise escape and fail the whole stats refresh.
        except (OSError, UnicodeError, configparser.Error):
            return {}
        if not parser.has_section(remote.name):
            return {}
        return dict(parser.items(remote.name))

    def _agent_rclone_config(
        self, remote: RcloneRemote, values: dict[str, str] | None = None
    ) -> dict[str, str]:
        # The agent writes these into its own rclone.conf and runs rclone
        # against it, so the values have to be the real ones. Building this
        # from redacted_config sent "***" as token, client_id and
        # client_secret, and rclone failed before touching the network with
        # "invalid character '*' looking for beginning of value" -- which
        # surfaces only as "exited with code 1".
        # values: a section the caller already read (the recovery kit checks
        # it first and must not read a different one).
        if values is None:
            values = self._rclone_config_section(remote)
        values = dict(values)
        if not values:
            # No readable section: fall back to what is known rather than
            # sending nothing, so a misconfigured path fails in rclone with
            # a message about the remote instead of a missing type.
            values = dict(remote.redacted_config or {})
        values["type"] = str(values.get("type") or remote.provider).strip()
        return {
            str(key): _stringify_config_value(value)
            for key, value in values.items()
            if value is not None and str(key).strip()
        }

    async def _sync_agent_repository_source(
        self,
        db: Session,
        repository: Repository,
        storage: RepositoryStorage,
        remote: RcloneRemote,
        *,
        timeout: int,
    ):
        agent_job = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.rclone_sync",
            operation={
                "rclone": {
                    "source_path": repository.path,
                    "remote_name": remote.name,
                    "remote_path": storage.rclone_remote_path,
                    "config": self._agent_rclone_config(remote),
                    "extra_flags": storage.extra_flags or [],
                }
            },
        )
        await dispatch_agent_job_best_effort(
            db,
            agent_job,
            repository_id=repository.id,
        )
        result = await wait_for_agent_repository_operation_job(
            db,
            agent_job.id,
            timeout_seconds=timeout,
        )
        result_payload = result if isinstance(result, dict) else {}
        success = result_payload.get("success")
        if success is None:
            return_code = result_payload.get(
                "return_code",
                result_payload.get("exit_code", result_payload.get("code", 1)),
            )
            success = return_code == 0
        return SimpleNamespace(
            success=bool(success),
            stdout=str(result_payload.get("stdout", "")),
            stderr=str(result_payload.get("stderr", "")),
        )

    async def preflight_remote_path(
        self,
        remote: RcloneRemote,
        relative_path: str,
        *,
        verified_non_empty: bool = False,
        timeout: int = 60,
    ) -> None:
        target = self.compose_target(remote, relative_path)
        try:
            entries = await self.service.lsjson(target, timeout=timeout)
        except Exception as exc:
            message = _exception_message(exc)
            lowered = message.lower()
            not_found_markers = (
                "not found",
                "not exist",
                "doesn't exist",
                "directory not found",
                "object not found",
            )
            if any(marker in lowered for marker in not_found_markers):
                return
            raise ValueError(f"unable to verify rclone remote path: {message}") from exc

        if entries and not verified_non_empty:
            raise ValueError(
                "rclone remote path is not empty; browse the target path before syncing"
            )

    async def sync_repository(
        self,
        db: Session,
        repository: Repository,
        *,
        timeout: int | None = None,
        triggered_by: str = "manual",
        scheduled_for: datetime | None = None,
        job_id: int | None = None,
    ) -> dict[str, Any]:
        storage = self.get_storage(db, repository.id)
        remote = self.get_remote(db, storage)
        target = self.compose_target(remote, storage.rclone_remote_path)
        started_at = datetime.now(timezone.utc)
        if job_id is not None:
            # The runner dispatched this one and passed its own operation id.
            sync_job = resolve_rclone_job(db, job_id)
            if sync_job is None or sync_job.repository_id != repository.id:
                raise ValueError(f"rclone sync job {job_id} was not found")
        else:
            operation = enqueue(
                db,
                "rclone_sync",
                repository_id=repository.id,
                trigger=LEGACY_TO_TRIGGER.get(triggered_by, "manual"),
                commit=False,
            )
            sync_job = RcloneSyncFacade(db, operation)
        sync_job.direction = storage.sync_direction
        sync_job.operation = "sync"
        sync_job.status = "running"
        sync_job.triggered_by = triggered_by
        sync_job.scheduled_for = to_utc_naive(scheduled_for) if scheduled_for else None
        sync_job.started_at = started_at
        sync_job.completed_at = None
        sync_job.error_text = None
        storage.sync_status = "syncing"
        storage.last_sync_error = None
        # No db.refresh(sync_job): a facade is not a mapped instance, its
        # mapped object is the operation it wraps.
        db.commit()
        mount_id = None
        mount_service = None
        try:
            source = storage.cache_path
            if storage.sync_direction == SYNC_DIRECTION_AGENT_TO_REMOTE:
                result = await self._sync_agent_repository_source(
                    db,
                    repository,
                    storage,
                    remote,
                    timeout=timeout or settings.rclone_sync_timeout,
                )
            elif storage.sync_direction == SYNC_DIRECTION_SSHFS_TO_REMOTE:
                (
                    source,
                    mount_id,
                    mount_service,
                ) = await self._mount_ssh_repository_source(repository, storage)
                if not source:
                    raise ValueError("rclone sync source path is not available")
                _require_repository_in(source)
                result = await self.service.sync(
                    source,
                    target,
                    timeout=timeout or settings.rclone_sync_timeout,
                    extra_flags=storage.extra_flags or [],
                )
            else:
                if not source:
                    raise ValueError("rclone sync source path is not available")
                _require_own_folder(db, repository, source)
                _require_repository_in(source)
                result = await self.service.sync(
                    source,
                    target,
                    timeout=timeout or settings.rclone_sync_timeout,
                    extra_flags=storage.extra_flags or [],
                )
        except Exception as exc:
            message = _exception_message(exc)
            storage.sync_status = "failed"
            storage.last_sync_error = message
            sync_job.status = "failed"
            sync_job.completed_at = datetime.now(timezone.utc)
            sync_job.error_text = message
            sync_job.log_text = message
            db.commit()
            return self.serialize_status(repository, storage, remote)
        finally:
            if mount_id and mount_service:
                try:
                    await mount_service.unmount(mount_id, force=True)
                except Exception:
                    pass
        now = datetime.now(timezone.utc)
        log_text = _sync_result_log_text(result)
        if result.success:
            storage.sync_status = "current"
            storage.last_synced_at = now
            storage.last_sync_error = None
            sync_job.status = "completed"
            sync_job.error_text = None
        else:
            storage.sync_status = "failed"
            storage.last_sync_error = result.stderr or "rclone sync failed"
            sync_job.status = "failed"
            sync_job.error_text = storage.last_sync_error
        sync_job.completed_at = now
        sync_job.log_text = log_text
        db.commit()
        return self.serialize_status(repository, storage, remote)

    async def hydrate_repository(
        self,
        db: Session,
        repository: Repository,
        *,
        timeout: int | None = None,
        job_id: int | None = None,
    ) -> dict[str, Any]:
        storage = self.get_storage(db, repository.id)
        if not storage.cache_path:
            # A mirror of an SSH or agent repository keeps no local copy on
            # this server to restore into (dashboard 9732c2c8907a30eb).
            raise ValueError(
                "this cloud mirror has no local copy on this server to restore into"
            )
        remote = self.get_remote(db, storage)
        target = self.compose_target(remote, storage.rclone_remote_path)
        # Resolve the job before creating the temp directory: a bad id raises
        # here, and every later failure path removes the directory itself.
        if job_id is not None:
            hydrate_job = resolve_rclone_job(db, job_id)
            if hydrate_job is None or hydrate_job.repository_id != repository.id:
                raise ValueError(f"rclone hydrate job {job_id} was not found")
        else:
            operation = enqueue(
                db,
                "rclone_sync",
                repository_id=repository.id,
                trigger="manual",
                commit=False,
            )
            hydrate_job = RcloneSyncFacade(db, operation)
        hydrate_job.direction = "remote_to_cache"
        hydrate_job.operation = "hydrate"
        hydrate_job.status = "running"
        hydrate_job.triggered_by = "manual"
        hydrate_job.started_at = datetime.now(timezone.utc)
        hydrate_job.completed_at = None
        hydrate_job.error_text = None
        storage.sync_status = "hydrating"
        storage.last_sync_error = None
        db.commit()
        temp_dir = None
        try:
            # One path for every step below: the checks, the staging parent,
            # the removal and the swap must all mean the same directory,
            # whatever symlinks or ".." the stored path holds. The parents are
            # resolved; the last component is not, so a symlink there is seen
            # and refused rather than followed.
            _require_own_folder(db, repository, storage.cache_path)
            local_path = _resolve_hydrate_target(storage.cache_path)
            _require_replaceable_directory(local_path)
            parent = Path(local_path).parent
            parent.mkdir(parents=True, exist_ok=True)
            temp_dir = tempfile.mkdtemp(
                prefix=f".hydrate-{repository.id}-", dir=str(parent)
            )
            result = await self.service.sync(
                target,
                temp_dir,
                timeout=timeout or settings.rclone_hydrate_timeout,
                extra_flags=storage.extra_flags or [],
            )
        except Exception as exc:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
            storage.sync_status = "failed"
            storage.last_sync_error = _exception_message(exc)
            hydrate_job.status = "failed"
            hydrate_job.completed_at = datetime.now(timezone.utc)
            hydrate_job.error_text = storage.last_sync_error
            hydrate_job.log_text = storage.last_sync_error
            db.commit()
            return self.serialize_status(repository, storage, remote)
        now = datetime.now(timezone.utc)
        log_text = _sync_result_log_text(result)
        if result.success:
            try:
                # Re-checked: the download can take hours, and a parent
                # symlink may now point elsewhere. Narrows the race, does not
                # close it.
                if _resolve_hydrate_target(storage.cache_path) != local_path:
                    raise OSError(
                        f"{storage.cache_path} no longer leads to {local_path}; "
                        "the restored copy was not swapped in."
                    )
                _require_own_folder(db, repository, storage.cache_path)
                _require_replaceable_directory(local_path)
                if os.path.lexists(
                    local_path
                ) and not fs.remove_tree_without_crossing_mounts(local_path):
                    raise OSError(f"Could not remove the old copy at {local_path}")
                os.replace(temp_dir, local_path)
                repository.path = storage.cache_path
                storage.sync_status = "current"
                storage.last_hydrated_at = now
                storage.last_sync_error = None
                hydrate_job.status = "completed"
                hydrate_job.error_text = None
            except Exception as exc:
                shutil.rmtree(temp_dir, ignore_errors=True)
                storage.sync_status = "failed"
                storage.last_sync_error = _exception_message(exc)
                hydrate_job.status = "failed"
                hydrate_job.error_text = storage.last_sync_error
        else:
            shutil.rmtree(temp_dir, ignore_errors=True)
            storage.sync_status = "failed"
            storage.last_sync_error = result.stderr or "rclone hydrate failed"
            hydrate_job.status = "failed"
            hydrate_job.error_text = storage.last_sync_error
        hydrate_job.completed_at = now
        hydrate_job.log_text = log_text or hydrate_job.error_text
        db.commit()
        return self.serialize_status(repository, storage, remote)


def _require_own_folder(db: Session, repository: Repository, path: str) -> None:
    """A mirror whose folder another repository took over would copy that
    repository over its own cloud copy, or restore on top of it."""
    path_real = os.path.realpath(path)
    others = (
        db.query(Repository)
        .filter(
            Repository.id != repository.id,
            Repository.connection_id.is_(None),
            Repository.agent_machine_id.is_(None),
        )
        .all()
    )
    for other in others:
        if not other.path:
            continue
        if os.path.realpath(other.path) == path_real:
            raise ValueError(
                f"{path} now belongs to the repository {other.name}; the cloud copy "
                "was left as it is"
            )


def _require_repository_in(path: str) -> None:
    """`rclone sync` deletes what the source lacks, so the empty folder of a
    disk that is not connected would empty the cloud copy. A folder that does
    not exist is left to rclone, which stops without deleting."""
    if not os.path.isdir(path):
        return
    config = os.path.join(path, "config")
    borg1 = os.path.isfile(config)
    borg2 = os.path.isdir(config) and all(
        os.path.isfile(os.path.join(config, name))
        for name in ("version", "id", "readme")
    )
    if not (borg1 or borg2):
        raise ValueError(
            f"no Borg repository was found in {path}; the cloud copy was left as it is"
        )


def _resolve_hydrate_target(cache_path: str) -> str:
    """The directory a hydrate replaces: parents resolved, last component not,
    so a symlink there is seen and refused rather than followed."""
    stored = cache_path.rstrip("/") or "/"
    # A trailing "." names its own directory; a trailing ".." names the
    # parent, which a restore must never replace.
    while os.path.basename(stored) == ".":
        stored = os.path.dirname(stored).rstrip("/") or "/"
    if os.path.basename(stored) in ("", ".."):
        raise OSError(f"{cache_path} does not name a repository folder to restore into")
    stored_parent = os.path.dirname(stored)
    # realpath collapses "x/.." lexically; ask the kernel, which refuses it
    # when x is a file (ENOTDIR) or missing. Walk the parent: once a
    # component is missing (the rest is created), no ".." may follow it.
    parts = Path(stored_parent).parts
    for index in range(1, len(parts) + 1):
        try:
            os.stat(os.path.join(*parts[:index]))
        except FileNotFoundError:
            if ".." in parts[index:]:
                raise
            break
    return os.path.join(os.path.realpath(stored_parent), os.path.basename(stored))


def _require_replaceable_directory(path: str) -> None:
    """Refuse a hydrate target that cannot be swapped for the restored copy.

    A mount root cannot be swapped: replacing it empties the mounted
    filesystem, then fails on its busy root, and a top-level volume also
    stages in "/" (dashboard 2cc76f103cf176a5). A symlink or a regular file
    at the path is not a repository copy to replace.
    """
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
        raise OSError(
            f"{path} is not a directory (a symlink or a file is there), so "
            "it is not replaced. Point the repository at a folder and restore again."
        )
    mounted = fs.mount_points_at_or_under(path)
    if mounted is None or mounted:
        raise OSError(
            f"{path} is a mount point or has a filesystem mounted inside it "
            "(or the mount table cannot be read), so it cannot be replaced "
            "safely. Point the repository at a folder inside the mount and "
            "restore again."
        )


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _exception_message(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("key")
        if message:
            return str(message)
    if isinstance(detail, str) and detail:
        return detail
    return str(exc) or exc.__class__.__name__


def _stringify_config_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        import json

        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _sync_result_log_text(result: Any) -> str | None:
    stdout = str(getattr(result, "stdout", "") or "").strip()
    stderr = str(getattr(result, "stderr", "") or "").strip()
    if stdout and stderr:
        return f"{stdout}\n{stderr}"
    return stdout or stderr or None


rclone_repository_service = RcloneRepositoryService()
