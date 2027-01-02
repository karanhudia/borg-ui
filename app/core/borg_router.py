"""BorgRouter — version-aware routing for repository operations.

This is the single place in the backend where borg_version is checked and
operations are dispatched to the correct implementation.

v1 repos  →  app/core/borg.py  + existing v1 services
v2 repos  →  app/core/borg2.py + app/services/v2/

Never add borg_version checks directly inside v1 service code.
Use BorgRouter instead so the routing stays in one place.
"""

import asyncio
import tempfile
import time
from typing import Any, Callable, List, Mapping, Optional

import structlog
from sqlalchemy.orm import Session

from app.core.borg_major import is_borg2
from app.core.borg_errors import ArchiveListingError
from app.utils.borg_env import effective_repository_remote_path
from app.utils.borg_flags import parse_borg_flags
from app.utils.borg_arguments import validate_operand, validate_repository_location

logger = structlog.get_logger()


# `borg list --json-lines` adds the keys its format names: Borg 1 and 2 alike.
ARCHIVE_ITEM_HASH_FORMAT = "{size}{sha256}{isoctime}"


def _queue_failure_message(error: BaseException) -> str:
    """The cause of a refused dispatch, for the row it leaves behind."""
    from app.services.operations.maintenance_start import failure_text

    return f"agent job could not be queued: {failure_text(error)}"


async def _fail_orphaned_maintenance_job(
    db: Session,
    maintenance_kind: str,
    maintenance_job_id: int,
    error: BaseException,
) -> None:
    """Fail the maintenance job whose agent job could not be queued.

    The caller created the row before dispatch; left alone it stays active
    with no work behind it and blocks the repository via admission control.
    The lookup goes through the facade, which is the shape the rest of the
    maintenance path drives the operation through.
    """
    from app.database.models import utc_now
    from app.services.operations.events import broadcast_operation_updated
    from app.services.operations.job_facade import (
        MaintenanceJobFacade,
        resolve_maintenance_job,
    )

    try:
        # The failed queue attempt (e.g. "database is locked") may have left this
        # session's transaction unusable, which would make the query below raise
        # and skip the update. Reset it first; the row was committed by the caller
        # before dispatch, so the rollback cannot lose it.
        db.rollback()
        job = resolve_maintenance_job(db, maintenance_job_id, maintenance_kind)
        # The facade speaks the legacy vocabulary, so `queued` reads as
        # `pending` here.
        if job is not None and job.status in ("pending", "running"):
            job.status = "failed"
            job.error_message = job.error_message or _queue_failure_message(error)
            job.completed_at = job.completed_at or utc_now()
            db.commit()
            if isinstance(job, MaintenanceJobFacade):
                await broadcast_operation_updated(job.operation, db)
    except Exception:
        db.rollback()


class _MaintenanceWaitCancelled(Exception):
    """The caller's run was cancelled while its maintenance job waited for
    read work; the job was never queued."""


def _cancel_unqueued_maintenance_job(
    db: Session, maintenance_kind: str, maintenance_job_id: int
) -> None:
    """Close a maintenance job as cancelled when its run was cancelled
    before the agent job was queued, so the row ends the way the run did
    rather than as a failure or a `running` orphan.

    A failure to close it is logged and re-raised: returning normally would
    tell the caller the step ended while the row is still active and blocks
    the repository. The caller's failure path then gets its turn at the row
    and the run ends with the cause.
    """
    from datetime import datetime

    from app.services.operations.job_facade import resolve_maintenance_job

    try:
        db.rollback()
        job = resolve_maintenance_job(db, maintenance_job_id, maintenance_kind)
        if job is not None and job.status in ("pending", "running"):
            job.status = "cancelled"
            if hasattr(job, "error_message"):
                job.error_message = (
                    job.error_message or "cancelled before the agent job was queued"
                )
            if hasattr(job, "completed_at"):
                job.completed_at = job.completed_at or datetime.utcnow()
            db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "Could not close the cancelled maintenance job",
            maintenance_kind=maintenance_kind,
            maintenance_job_id=maintenance_job_id,
        )
        raise


class ServerBorgRefused(RuntimeError):
    """A server-side Borg run asked for a repository a managed agent runs.

    The agent's machine holds the repository's credentials and reaches it;
    the server must not run Borg on it, not even when it happens to reach
    the repository too. Raised by the `BorgRouter` methods that have no
    agent path (yet); a caller that offers the operation for an agent
    repository routes it to the agent before it gets here."""

    def __init__(self, operation: str, repository_id: Any = None):
        self.operation = operation
        self.repository_id = repository_id
        super().__init__(
            f"{operation} runs Borg on the server, and repository "
            f"{repository_id} is run by an agent"
        )


class BorgRouter:
    def __init__(self, repo):
        self.repo = repo
        self.is_v2 = is_borg2(repo)
        self._remote_path: Optional[str] = None
        self._remote_path_resolved = False

    def remote_path(self) -> Optional[str]:
        """The repository's effective remote path, looked up once: the lookup
        queries the repository's session. A caller that ends its read before
        a long Borg call asks for it first, and the call makes no query."""
        if not self._remote_path_resolved:
            self._remote_path = effective_repository_remote_path(self.repo)
            self._remote_path_resolved = True
        return self._remote_path

    def _refuse_agent_repository(self, operation: str) -> None:
        """Raise `ServerBorgRefused` for an agent repository: the method that
        calls this runs Borg on the server and has no agent path."""
        if self._is_agent():
            raise ServerBorgRefused(operation, getattr(self.repo, "id", None))

    def validate_local_repository_access(self) -> None:
        """Fail fast for clearly invalid local repository paths.

        For Borg 1, this preserves the historical `<repo>/config` file check.
        For Borg 2, avoid Borg 1 layout assumptions and only assert that the
        repository path exists as a directory.
        """
        self._refuse_agent_repository("validate_local_repository_access")
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            backup_v2_service.validate_local_repository_access(self.repo)
            return

        import json
        import os

        if not self.repo or self.repo.path.startswith("ssh://"):
            return

        if not os.path.isdir(self.repo.path):
            raise ValueError(
                json.dumps(
                    {
                        "key": "backend.errors.repo.repositoryDirNotExist",
                        "params": {"path": self.repo.path},
                    }
                )
            )

        if self.is_v2:
            return

        config_path = os.path.join(self.repo.path, "config")
        if not os.path.isfile(config_path):
            raise ValueError(
                json.dumps(
                    {
                        "key": "backend.errors.repo.notValidBorgRepository",
                        "params": {"path": self.repo.path},
                    }
                )
            )

    def build_backup_create_command(
        self,
        repository_path: str,
        archive_name: str,
        compression: str,
        exclude_patterns: List[str],
        custom_flags: List[str],
        upload_ratelimit_kib: Optional[int] = None,
    ) -> List[str]:
        """Build the version-aware archive creation command."""
        validate_operand(archive_name, "archive name")
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.build_backup_create_command(
                repository_path=repository_path,
                archive_name=archive_name,
                compression=compression,
                exclude_patterns=exclude_patterns,
                custom_flags=custom_flags,
                upload_ratelimit_kib=upload_ratelimit_kib,
            )

        cmd = [
            "borg",
            "create",
            "--progress",
            "--stats",
            "--show-rc",
            "--log-json",
            "--compression",
            compression,
        ]
        if upload_ratelimit_kib:
            cmd.extend(["--upload-ratelimit", str(upload_ratelimit_kib)])
        for pattern in exclude_patterns:
            cmd.extend(["--exclude", pattern])
        cmd.extend(parse_borg_flags(custom_flags, "create", 1))
        cmd.extend(["--", f"{repository_path}::{archive_name}"])
        return cmd

    def upload_ratelimit(self, kib: Optional[int]) -> Optional[int]:
        """The upload limit a backup of this repository can apply. Borg 2
        removed --upload-ratelimit in 2.0.0b22; only a Borg 2 repository
        behind rclone keeps one, as rclone's bandwidth limit (#1307)."""
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.upload_ratelimit(self.repo, kib)
        return kib

    def backup_environment(self, kib: Optional[int]) -> dict[str, str]:
        """Extra environment for this repository's create command. Borg 1
        takes the limit as --upload-ratelimit on the command instead."""
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.backup_environment(self.repo, kib)
        return {}

    def build_archive_info_command(
        self, repository_path: str, archive_name: str
    ) -> List[str]:
        validate_operand(archive_name, "archive selector")
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.build_archive_info_command(
                repository_path, archive_name
            )
        return ["borg", "info", "--json", "--", f"{repository_path}::{archive_name}"]

    def build_repo_list_command(self, repository_path: str) -> List[str]:
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.build_repo_list_command(repository_path)
        return ["borg", "list", "--json", "--", repository_path]

    def build_repo_info_command(self, repository_path: str) -> List[str]:
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.build_repo_info_command(repository_path)
        return ["borg", "info", "--json", repository_path]

    def build_archive_items_command(
        self,
        repository_path: str,
        archive_name: str,
        paths: List[str],
        remote_path: str = None,
        bypass_lock: bool = False,
        content_hashes: bool = False,
    ) -> List[str]:
        """`list --json-lines` for some members of one archive: each line
        carries the item's path, uid and gid, and with `content_hashes` its
        size and SHA-256 (a key the format names is added to each line)."""
        validate_operand(archive_name, "archive selector")
        for path in paths:
            validate_operand(path, "restore path", archive_path=True)
        if self.is_v2:
            from app.services.v2.backup_service import backup_v2_service

            return backup_v2_service.build_archive_items_command(
                repository_path, archive_name, paths, content_hashes=content_hashes
            )
        cmd = ["borg", "list", "--json-lines"]
        if content_hashes:
            cmd.extend(["--format", ARCHIVE_ITEM_HASH_FORMAT])
        if remote_path:
            cmd.extend(["--remote-path", remote_path])
        if bypass_lock:
            cmd.append("--bypass-lock")
        cmd.extend(["--", f"{repository_path}::{archive_name}", *paths])
        return cmd

    def build_restore_extract_command(
        self,
        repository_path: str,
        archive_name: str,
        paths: List[str],
        remote_path: str = None,
        bypass_lock: bool = False,
        strip_components: Optional[int] = None,
        destination: Optional[str] = None,
        existing_files: Optional[str] = "refuse",
    ) -> List[str]:
        """`destination`: the directory the command will run in. Borg 2
        does not extract into one that holds anything, and the restore is
        refused with RestoreRefused unless `existing_files` is "continue";
        Borg 1 writes into such a directory and has no use for either."""
        validate_repository_location(repository_path)
        validate_operand(archive_name, "archive selector")
        for path in paths or []:
            validate_operand(path, "restore path", archive_path=True)
        if self.is_v2:
            from app.services.v2.restore_service import restore_v2_service

            return restore_v2_service.build_extract_command(
                repository_path=repository_path,
                archive_name=archive_name,
                paths=paths,
                remote_path=remote_path,
                bypass_lock=bypass_lock,
                strip_components=strip_components,
                destination=destination,
                existing_files=existing_files,
            )

        cmd = ["borg", "extract", "--progress", "--log-json", "--umask", "0022"]
        if remote_path:
            cmd.extend(["--remote-path", remote_path])
        if bypass_lock:
            cmd.append("--bypass-lock")
        if strip_components:
            cmd.extend(["--strip-components", str(strip_components)])
        cmd.extend(["--", f"{repository_path}::{archive_name}"])
        if paths:
            cmd.extend(paths)
        return cmd

    def remote_command_options(
        self, remote_path: Optional[str], *, bypass_lock: bool = False
    ) -> List[str]:
        """The options a caller adds to a command it got from a builder here,
        before the command's `--` when it has one: Borg reads everything after
        `--` as an operand. Borg 1 takes both on the command line. Borg 2 has
        neither: no `--remote-path` (see `remote_path_env`) and no
        `--bypass-lock`."""
        if self.is_v2:
            return []
        options: List[str] = []
        if remote_path:
            options.extend(["--remote-path", remote_path])
        if bypass_lock:
            options.append("--bypass-lock")
        return options

    def prepare_env(self, env: dict) -> dict:
        """What the repository's Borg major needs in a prepared environment,
        in place. Borg 2 does not add the port of an ssh:// URL to a remote
        shell it was given; Borg 1 does.

        Refuses a stored location that ssh could read as an option: rows
        from before the path was checked on input still reach this."""
        validate_repository_location(getattr(self.repo, "path", None))
        if self.is_v2:
            from app.core.borg2 import borg2_env_with_repository_port

            borg2_env_with_repository_port(env, getattr(self.repo, "path", None))
        return env

    def ssh_repository_url(
        self,
        raw_path: str,
        connection_details: Mapping[str, Any],
        *,
        borg1_url: Optional[str] = None,
    ) -> str:
        """The ssh:// URL of this repository on a connection, in the syntax
        of its Borg major. `borg1_url`: the URL a caller has already built
        the Borg 1 way, returned as it is for Borg 1."""
        if self.is_v2:
            from app.core.borg2 import borg2_ssh_repository_url

            return borg2_ssh_repository_url(
                raw_path,
                connection_details,
                stored_path=getattr(self.repo, "path", None),
            )
        if borg1_url is not None:
            return borg1_url
        from app.utils.repository_paths import build_ssh_repository_path

        return build_ssh_repository_path(raw_path, connection_details)

    def ssh_repository_directory(self) -> str:
        """The directory on the host that this repository's ssh:// URL
        names. Raises ValueError for a Borg 2 URL relative to the login
        directory, which names none."""
        path = (getattr(self.repo, "path", None) or "").strip()
        if self.is_v2:
            from app.core.borg2 import borg2_ssh_repository_directory

            return borg2_ssh_repository_directory(path)
        from urllib.parse import urlparse

        return urlparse(path).path or "/"

    def remote_path_env(self, remote_path: Optional[str]) -> dict:
        """What a caller that builds its own environment adds for the remote
        Borg command. Borg 2 reads it from BORG_REMOTE_PATH only (it has no
        such option); Borg 1 gets it on the command line."""
        if self.is_v2 and remote_path:
            return {"BORG_REMOTE_PATH": remote_path}
        return {}

    def build_break_lock_command(
        self, repository_path: str, remote_path: str = None
    ) -> List[str]:
        """Build the version-aware break-lock command."""
        if self.is_v2:
            from app.core.borg2 import borg2

            from app.core.borg2 import ensure_borg2_repository_url

            ensure_borg2_repository_url(repository_path)
            # no --remote-path on Borg 2: see `remote_path_env`
            return [borg2.borg_cmd, "-r", repository_path, "break-lock"]

        cmd = ["borg", "break-lock"]
        if remote_path:
            cmd.extend(["--remote-path", remote_path])
        cmd.append(repository_path)
        return cmd

    def build_wipe_delete_command(self, *, dry_run: bool) -> List[str]:
        """Build a repository-contents wipe delete command.

        This intentionally selects all archives and never uses Borg repository
        deletion commands.
        """
        if self.is_v2:
            from app.core.borg2 import borg2

            cmd = [borg2.borg_cmd, "-r", self.repo.path, "delete", "--list"]
            if dry_run:
                cmd.append("--dry-run")
            cmd.extend(["-a", "sh:*"])
            return cmd

        from app.core.borg import borg

        cmd = [borg.borg_cmd, "delete", "--list"]
        if dry_run:
            cmd.append("--dry-run")
        else:
            cmd.append("--stats")
        if remote_path := self.remote_path():
            cmd.extend(["--remote-path", remote_path])
        cmd.extend(["--glob-archives", "*", self.repo.path])
        return cmd

    def build_wipe_compact_command(self) -> List[str]:
        """Build the matching compact command for a contents wipe."""
        if self.is_v2:
            from app.core.borg2 import borg2

            return [borg2.borg_cmd, "-r", self.repo.path, "compact"]

        from app.core.borg import borg

        cmd = [borg.borg_cmd, "compact", "--progress", "--verbose"]
        if remote_path := self.remote_path():
            cmd.extend(["--remote-path", remote_path])
        cmd.append(self.repo.path)
        return cmd

    def build_mount_command(
        self,
        repository_path: str,
        archive_name: str = None,
        mount_point: str = None,
        remote_path: str = None,
        bypass_lock: bool = False,
    ) -> List[str]:
        """Build the version-aware archive mount command."""
        if archive_name:
            validate_operand(archive_name, "archive selector")
        if self.is_v2:
            from app.services.v2.mount_service import mount_v2_service

            return mount_v2_service.build_mount_command(
                repository_path=repository_path,
                archive_name=archive_name,
                mount_point=mount_point,
                remote_path=remote_path,
                bypass_lock=bypass_lock,
            )

        cmd = ["borg", "mount"]
        if remote_path:
            cmd.extend(["--remote-path", remote_path])
        cmd.extend(["-o", "allow_other", "-f"])
        if bypass_lock:
            cmd.append("--bypass-lock")
        cmd.append("--")
        cmd.append(
            f"{repository_path}::{archive_name}" if archive_name else repository_path
        )
        if mount_point:
            cmd.append(mount_point)
        return cmd

    def build_unmount_command(self, mount_point: str) -> List[str]:
        """Build the version-aware archive unmount command."""
        if self.is_v2:
            from app.core.borg2 import borg2

            return [borg2.borg_cmd, "umount", mount_point]
        return ["borg", "umount", mount_point]

    async def break_lock(self, env: dict = None) -> dict:
        """Break a repository lock via the version-appropriate implementation.

        agent: delegates to the managed agent (repository.break_lock); the node
        holds the credentials and reaches the repo. ``env`` is server-side only
        and ignored on the agent path.
        """
        if self._is_agent():
            return await self._run_agent_break_lock()
        if self.is_v2:
            from app.core.borg2 import borg2

            kwargs = {
                "passphrase": self.repo.passphrase,
                "remote_path": self.remote_path(),
            }
            if env is not None:
                kwargs["env"] = env
            return await borg2.break_lock(self.repo.path, **kwargs)

        from app.core.borg import borg

        kwargs = {
            "remote_path": self.remote_path(),
            "passphrase": self.repo.passphrase,
        }
        if env is not None:
            kwargs["env"] = env
        return await borg.break_lock(self.repo.path, **kwargs)

    async def run_wipe_delete(self, *, dry_run: bool, env: dict = None) -> dict:
        """Run the version-aware repository contents wipe delete command.

        Server-side only: an agent repository's wipe deletes its archives
        on the agent (`repository_wipe_service`)."""
        self._refuse_agent_repository("run_wipe_delete")
        cmd = self.build_wipe_delete_command(dry_run=dry_run)
        if self.is_v2:
            from app.core.borg2 import borg2

            return await borg2._run(cmd, env=env)

        from app.core.borg import borg

        return await borg._execute_command(cmd, env=env)

    async def run_wipe_compact(self, *, env: dict = None) -> dict:
        """Run the version-aware compact command used after wipe delete.

        Server-side only, like `run_wipe_delete`."""
        self._refuse_agent_repository("run_wipe_compact")
        cmd = self.build_wipe_compact_command()
        if self.is_v2:
            from app.core.borg2 import borg2

            return await borg2._run(cmd, env=env)

        from app.core.borg import borg

        return await borg._execute_command(cmd, env=env)

    async def preview_restore(
        self, archive: str, paths: List[str], env: dict = None
    ) -> dict:
        """Server-side only: the preview route runs an agent repository's
        dry run on its agent (`repository.restore_dry_run`).

        The dry run writes nothing, so it runs in a temporary directory of
        its own rather than in the restore's destination, which need not
        exist yet."""
        self._refuse_agent_repository("preview_restore")
        with tempfile.TemporaryDirectory(prefix="borg-ui-restore-preview-") as workdir:
            if self.is_v2:
                from app.services.v2.restore_service import restore_v2_service

                kwargs = {
                    "repo": self.repo,
                    "archive": archive,
                    "paths": paths,
                    "destination": workdir,
                    "remote_path": self.remote_path(),
                }
                if env is not None:
                    kwargs["env"] = env
                return await restore_v2_service.preview_restore(**kwargs)

            from app.core.borg import borg

            kwargs = {
                "dry_run": True,
                "remote_path": self.remote_path(),
                "passphrase": self.repo.passphrase,
                "bypass_lock": self.repo.bypass_lock,
            }
            if env is not None:
                kwargs["env"] = env
            return await borg.extract_archive(
                self.repo.path, archive, paths, workdir, **kwargs
            )

    async def list_archive_contents(
        self,
        archive: str,
        path: str = "",
        max_lines: int = 1_000_000,
        browse_depth: Optional[int] = None,
        env: dict = None,
    ) -> dict:
        """Server-side only: the browse routes list an agent repository's
        archive with `repository.list_archive_contents`."""
        self._refuse_agent_repository("list_archive_contents")
        if self.is_v2:
            from app.services.v2.restore_service import restore_v2_service

            kwargs = {
                "repo": self.repo,
                "archive": archive,
                "path": path,
                "max_lines": max_lines,
                "remote_path": self.remote_path(),
            }
            if browse_depth is not None:
                kwargs["browse_depth"] = browse_depth
            if env is not None:
                kwargs["env"] = env
            return await restore_v2_service.list_archive_contents(**kwargs)

        from app.core.borg import borg

        return await borg.list_archive_contents(
            self.repo.path,
            archive,
            path,
            remote_path=self.remote_path(),
            passphrase=self.repo.passphrase,
            max_lines=max_lines,
            bypass_lock=self.repo.bypass_lock,
            env=env,
        )

    def diff_archives(
        self, archive_a: str, archive_b: str, *, env: dict = None, timeout: int = 3600
    ):
        """Stream diff lines. Pass `aid:<id>` references for Borg 2 and
        archive names for Borg 1. Server-side only: the history index reads
        an agent repository through `AgentChangeStream`."""
        self._refuse_agent_repository("diff_archives")
        if self.is_v2:
            from app.core.borg2 import borg2

            return borg2.diff_archives(
                self.repo.path,
                archive_a,
                archive_b,
                passphrase=self.repo.passphrase,
                remote_path=self.remote_path(),
                env=env,
                timeout=timeout,
            )
        from app.core.borg import borg

        return borg.diff_archives(
            self.repo.path,
            archive_a,
            archive_b,
            remote_path=self.remote_path(),
            passphrase=self.repo.passphrase,
            bypass_lock=self.repo.bypass_lock,
            env=env,
            timeout=timeout,
        )

    def list_archive_lines(
        self, archive: str, *, env: dict = None, timeout: int = 3600
    ):
        """Server-side only, like `diff_archives`."""
        self._refuse_agent_repository("list_archive_lines")
        if self.is_v2:
            from app.core.borg2 import borg2

            return borg2.list_archive_lines(
                self.repo.path,
                archive,
                passphrase=self.repo.passphrase,
                remote_path=self.remote_path(),
                env=env,
                timeout=timeout,
            )
        from app.core.borg import borg

        return borg.list_archive_lines(
            self.repo.path,
            archive,
            remote_path=self.remote_path(),
            passphrase=self.repo.passphrase,
            bypass_lock=self.repo.bypass_lock,
            env=env,
            timeout=timeout,
        )

    def _is_agent(self) -> bool:
        """Whether this repository is executed by a managed agent.

        Agent-executed repos must never run borg on the server: the server
        typically cannot even reach the repo (no credentials/backend), and it
        would defeat the managed-agent model. BorgRouter is the single choke
        point for this decision, so callers do not each need their own gate.
        """
        from app.services.repository_executor import is_agent_executor

        return is_agent_executor(self.repo)

    def _require_agent_capability(self, capability: str, message: str) -> None:
        """Raise `message` unless the repository's agent advertises it."""
        from app.database.database import SessionLocal
        from app.database.models import AgentMachine

        db = SessionLocal()
        try:
            agent = db.get(AgentMachine, getattr(self.repo, "agent_machine_id", None))
            if agent is None or capability not in (agent.capabilities or []):
                raise RuntimeError(message)
        finally:
            db.close()

    async def _run_agent_maintenance(
        self,
        *,
        job_kind: str,
        maintenance_kind: str,
        maintenance_job_id: int,
        operation: Optional[dict] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        wait_for_read_work: bool = False,
        retry_pause_seconds: float = 1.0,
        raise_busy: bool = False,
    ) -> None:
        """Delegate a maintenance op to the managed agent and wait for it.

        Mirrors the agent branch of the v1 maintenance endpoints, but runs
        synchronously so callers that expect BorgRouter to run to completion
        (schedulers, post-backup maintenance) still observe a finished job.
        The agent updates the linked maintenance job (``maintenance_job_id``)
        when it reports completion, so the caller can refresh + read its status
        exactly as with the server-side path.

        `raise_busy` is for a caller the operations runner started through
        the repository lane. The admission's refusal of the agent job
        (another job holds the repository) is raised as it is and the
        maintenance job is left for the caller to close: the runner defers
        the operation on that refusal and runs it again later. Other queued
        operations of the repository do not refuse it: they hold no lock and
        wait for the lane this caller holds, and counting them would let two
        queued maintenance operations refuse each other. Every other error
        takes the path every caller gets.
        """
        from fastapi import HTTPException

        from app.config import settings
        from app.database.database import SessionLocal
        from app.database.models import Repository, SystemSettings
        from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
        from app.services.operations.runner import repository_busy
        from app.services.repository_executor import (
            wait_for_agent_repository_operation_job,
        )

        db = SessionLocal()
        try:
            repository = db.query(Repository).get(self.repo.id)
            if repository is None:
                raise ValueError(f"Repository {self.repo.id} not found")
            # Maintenance can run for many minutes; wait with the backup-scale
            # timeout, not the 15s default (which would 504 mid-op while the
            # agent keeps running and later marks the job completed).
            system_settings = db.query(SystemSettings).first()
            timeout_seconds = (
                system_settings.backup_timeout
                if system_settings and system_settings.backup_timeout
                else settings.backup_timeout
            )
            try:
                agent_job = await self._queue_agent_maintenance_job(
                    db,
                    repository,
                    job_kind=job_kind,
                    operation=operation,
                    maintenance_kind=maintenance_kind,
                    maintenance_job_id=maintenance_job_id,
                    is_cancelled=is_cancelled,
                    wait_for_read_work=wait_for_read_work,
                    retry_pause_seconds=retry_pause_seconds,
                    ignore_queued_operations=raise_busy,
                )
            except _MaintenanceWaitCancelled:
                # The run was cancelled while the job waited for read work:
                # close the row as cancelled and return, the caller reads
                # the row and reports the cancellation itself. If the row
                # cannot be closed, that error propagates instead, so the
                # caller's failure path gets the row and the run ends with
                # the cause rather than reporting a clean cancellation over
                # a row that is still active.
                _cancel_unqueued_maintenance_job(
                    db, maintenance_kind, maintenance_job_id
                )
                return
            except BaseException as exc:
                if raise_busy and repository_busy(exc):
                    # The caller closes the row itself and asks again later.
                    raise
                # The maintenance job row was created by the caller before this
                # runs. If we cannot even queue the agent job (a refused
                # admission, a locked database), no agent job will ever update
                # it -> it would stay active forever and block the repo via
                # admission. Fail it closed so it never orphans, then propagate
                # the error. Base: a cancellation arriving during the wait for
                # read work must close the row too, and CancelledError is not
                # an Exception.
                await _fail_orphaned_maintenance_job(
                    db, maintenance_kind, maintenance_job_id, exc
                )
                raise
            await dispatch_agent_job_best_effort(
                db, agent_job, repository_id=repository.id
            )
            await wait_for_agent_repository_operation_job(
                db, agent_job.id, timeout_seconds=timeout_seconds
            )
        except HTTPException as exc:
            if raise_busy and repository_busy(exc):
                # Kept an HTTPException: that is how the runner recognises it.
                raise
            # queue_/wait_for_ raise HTTPException, but this runs in scheduler and
            # post-backup flows that have no HTTP context. Translate to a plain
            # error so background maintenance doesn't surface an HTTP-specific
            # exception; the linked maintenance job already records the detail.
            from app.utils.http_detail import detail_text

            raise RuntimeError(
                f"agent {maintenance_kind} failed: {detail_text(exc.detail)}"
            ) from exc
        finally:
            db.close()

    async def _queue_agent_maintenance_job(
        self,
        db: Session,
        repository,
        *,
        job_kind: str,
        operation: Optional[dict],
        maintenance_kind: str,
        maintenance_job_id: int,
        is_cancelled: Optional[Callable[[], bool]] = None,
        wait_for_read_work: bool = False,
        retry_pause_seconds: float = 1.0,
        cancel_check_interval_seconds: float = 5.0,
        ignore_queued_operations: bool = False,
    ):
        """Queue the agent job for a maintenance operation; with
        `wait_for_read_work`, wait out transient read work instead of
        failing on it.

        A completed backup enqueues its index follow-up at once, and the
        runner has a listing on the agent within a second; a plan's prune
        or compact asks for the repository in the same second. Admission is
        right to refuse a write beside a listing, but the listing is over in
        seconds, and the runner already defers its own operations behind
        such work. This is the plan side's equivalent: while admission
        refuses the job for transient read work (a listing, a repository
        info), wait for that work to finish and ask again, for at most
        `TRANSIENT_READ_WAIT_SECONDS` after the first refusal. A refusal for
        anything else and every other error propagate unchanged; so does the
        latest refusal once the budget is spent or the wait reports work
        that will not clear. A cancelled run raises
        `_MaintenanceWaitCancelled` instead of a refusal, and is never
        queued. Without `wait_for_read_work` (the runner, the routes, the
        schedulers) the first refusal is the answer, as before.
        """
        from fastapi import HTTPException

        from app.services.job_admission import (
            READ_WORK_CANCELLED,
            READ_WORK_CLEARED,
            TRANSIENT_READ_WAIT_SECONDS,
            refused_by_read_work,
            wait_for_read_work_to_clear,
        )
        from app.services.agent_job_dispatcher import (
            dispatch_agent_cancel_if_connected,
        )
        from app.services.repository_executor import (
            abandon_agent_repository_operation_job,
            queue_agent_repository_operation_job,
        )

        def _queue():
            return queue_agent_repository_operation_job(
                db,
                repository,
                job_kind=job_kind,
                operation=operation,
                maintenance_job_kind=maintenance_kind,
                maintenance_job_id=maintenance_job_id,
                ignore_queued_operations=ignore_queued_operations,
            )

        if not wait_for_read_work:
            return _queue()

        # The caller's check may cost a query of its own (the plan opens a
        # session for it). The polls share one answer for a few seconds;
        # the decision to queue always asks afresh.
        cached = {"at": float("-inf"), "value": False}

        def _cancelled(*, fresh: bool = False) -> bool:
            if is_cancelled is None:
                return False
            now = time.monotonic()
            if fresh or now - cached["at"] >= cancel_check_interval_seconds:
                cached["value"] = bool(is_cancelled())
                cached["at"] = now
            return cached["value"]

        log = logger.bind(
            repository_id=repository.id,
            maintenance_kind=maintenance_kind,
            maintenance_job_id=maintenance_job_id,
        )
        deadline: Optional[float] = None
        attempts = 0
        while True:
            # never queue a write for a run that has been cancelled, whether
            # the cancel arrived before the first attempt or during a pause
            if _cancelled(fresh=True):
                raise _MaintenanceWaitCancelled()
            attempts += 1
            try:
                job = _queue()
            except HTTPException as exc:
                if not refused_by_read_work(exc):
                    raise
                refusal = exc
            else:
                # The cancel may have landed between the check above and the
                # commit inside `_queue()`. Nothing has been dispatched yet:
                # take the job back before it can be, and report the cancel.
                # An agent that polls for queued work can still claim it in
                # these milliseconds; it then receives the cancel request.
                if _cancelled(fresh=True):
                    abandoned = abandon_agent_repository_operation_job(db, job.id)
                    if abandoned is not None and abandoned.status == "cancel_requested":
                        await dispatch_agent_cancel_if_connected(abandoned)
                    raise _MaintenanceWaitCancelled()
                return job
            params = (
                refusal.detail.get("params")
                if isinstance(refusal.detail, dict)
                else None
            )
            active_operation = (params or {}).get("active_operation")
            if deadline is None:
                deadline = time.monotonic() + TRANSIENT_READ_WAIT_SECONDS
                log.info(
                    "Maintenance waits for read work on the repository",
                    active_operation=active_operation,
                    timeout_seconds=TRANSIENT_READ_WAIT_SECONDS,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning(
                    "Maintenance gave up waiting for read work on the repository",
                    reason="budget spent",
                    attempts=attempts,
                    active_operation=active_operation,
                    timeout_seconds=TRANSIENT_READ_WAIT_SECONDS,
                )
                raise refusal
            # The wait ends this session's transaction around each poll,
            # which also releases the row lock the refused admission took.
            outcome = await wait_for_read_work_to_clear(
                db,
                repository,
                timeout_seconds=remaining,
                is_cancelled=lambda: _cancelled(),
            )
            if outcome == READ_WORK_CANCELLED or _cancelled(fresh=True):
                raise _MaintenanceWaitCancelled()
            if outcome != READ_WORK_CLEARED:
                log.warning(
                    "Maintenance gave up waiting for read work on the repository",
                    reason=outcome,
                    attempts=attempts,
                    active_operation=active_operation,
                    waited_seconds=round(
                        TRANSIENT_READ_WAIT_SECONDS - (deadline - time.monotonic())
                    ),
                )
                raise refusal
            # A short pause before asking again: the follow-up chain queues
            # one archive info after another, and a retry that lands in the
            # gap between two of them must not spin against admission.
            await asyncio.sleep(
                min(retry_pause_seconds, max(0.0, deadline - time.monotonic()))
            )

    async def _run_agent_break_lock(self) -> dict:
        """Break the repository lock on the managed agent and wait for it.

        Unlike the maintenance ops, break-lock has no linked *_jobs record and
        returns a result dict synchronously, so it does not go through
        ``_run_agent_maintenance``. ``wait_for_...`` raises on a failed agent
        job, so reaching the return means success.
        """
        from app.config import settings
        from app.database.database import SessionLocal
        from app.database.models import Repository, SystemSettings
        from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
        from app.services.repository_executor import (
            queue_agent_repository_operation_job,
            wait_for_agent_repository_operation_job,
        )

        db = SessionLocal()
        try:
            repository = db.query(Repository).get(self.repo.id)
            if repository is None:
                raise ValueError(f"Repository {self.repo.id} not found")
            system_settings = db.query(SystemSettings).first()
            timeout_seconds = (
                system_settings.backup_timeout
                if system_settings and system_settings.backup_timeout
                else settings.backup_timeout
            )
            agent_job = queue_agent_repository_operation_job(
                db, repository, job_kind="repository.break_lock"
            )
            await dispatch_agent_job_best_effort(
                db, agent_job, repository_id=repository.id
            )
            await wait_for_agent_repository_operation_job(
                db, agent_job.id, timeout_seconds=timeout_seconds
            )
            return {"success": True}
        finally:
            db.close()

    async def _run_agent_repository_probe(
        self, *, job_kind: str, timeout: int, operation: Optional[dict] = None
    ) -> dict:
        """Run a repository job on the managed agent and answer like the
        server's verify and init: ``success``, and borg's reason as ``error``.

        Queued through a session of its own: queueing commits, and a caller
        in the middle of an update must not have its pending changes stored
        with it. An agent without a session gets no job (a queued one would
        hold the caller until the timeout); one the dispatch could not hand
        over is cancelled again, and so is an init the caller stopped waiting
        for.
        """
        from fastapi import HTTPException

        from app.database.database import SessionLocal
        from app.services.agent_connection_manager import agent_connection_manager
        from app.services.agent_job_dispatcher import (
            dispatch_agent_cancel_if_connected,
            dispatch_agent_job_best_effort,
        )
        from app.services.repository_executor import (
            abandon_agent_repository_operation_job,
            cancel_unclaimed_agent_repository_job,
            queue_agent_repository_operation_job,
            wait_for_agent_repository_operation_job,
        )

        offline = {"success": False, "agent_offline": True}
        agent_machine_id = getattr(self.repo, "agent_machine_id", None)
        if agent_machine_id is None or not agent_connection_manager.is_connected(
            agent_machine_id
        ):
            return offline

        db = SessionLocal()
        try:
            # The location is the new path, not the one the repository's
            # active work holds, so no admission: the server's check of a
            # changed path had none either.
            agent_job = queue_agent_repository_operation_job(
                db,
                self.repo,
                job_kind=job_kind,
                operation=operation,
                check_admission=False,
            )

            async def _abandon():
                # Also a job the agent already runs: the caller no longer
                # waits for it, and an init would create a repository at a
                # location nothing names.
                abandoned = abandon_agent_repository_operation_job(db, agent_job.id)
                if abandoned is not None and abandoned.status == "cancel_requested":
                    await dispatch_agent_cancel_if_connected(abandoned)

            try:
                if not await dispatch_agent_job_best_effort(
                    db, agent_job, repository_id=self.repo.id
                ):
                    # A report of the agent may have moved it past `queued`
                    # before the send failed.
                    await _abandon()
                    return offline
                await wait_for_agent_repository_operation_job(
                    db, agent_job.id, timeout_seconds=timeout
                )
            except asyncio.CancelledError:
                # not an Exception: a cancelled request ends the send or the wait
                if job_kind == "repository.init":
                    await _abandon()
                raise
            except HTTPException as exc:
                if exc.status_code == 504 and job_kind == "repository.init":
                    await _abandon()
                elif exc.status_code == 504:
                    cancel_unclaimed_agent_repository_job(db, agent_job.id)
                if exc.status_code != 502:
                    raise
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                reason = (detail.get("params") or {}).get("reason") or ""
                return {"success": False, "error": reason}
            return {"success": True}
        finally:
            db.close()

    async def check(self, job_id: int, *, raise_busy: bool = False) -> None:
        """Run a repository integrity check.

        agent: delegates to the managed agent (repository.check).
        v2: delegates to the Borg 2 check service.
        v1: delegates to the existing check service.

        `raise_busy`: see `_run_agent_maintenance`.
        """
        if self._is_agent():
            await self._run_agent_maintenance(
                job_kind="repository.check",
                maintenance_kind="check",
                maintenance_job_id=job_id,
                raise_busy=raise_busy,
            )
            return
        if self.is_v2:
            from app.services.v2.check_service import check_v2_service

            await check_v2_service.execute_check(job_id, self.repo.id)
        else:
            from app.services.check_service import check_service

            await check_service.execute_check(job_id, self.repo.id)

    async def compact(
        self,
        job_id: int,
        *,
        is_cancelled: Optional[Callable[[], bool]] = None,
        wait_for_read_work: bool = False,
        raise_busy: bool = False,
    ) -> None:
        """Run repository compaction through the version-aware service layer.

        `wait_for_read_work` lets an agent compact wait out a listing that
        is refusing it (a plan's post-backup step, see
        `_queue_agent_maintenance_job`); `is_cancelled` ends that wait when
        the caller's run has been cancelled meanwhile. Every other caller
        keeps the immediate refusal. `raise_busy`: see
        `_run_agent_maintenance`.
        """
        if self._is_agent():
            await self._run_agent_maintenance(
                job_kind="repository.compact",
                maintenance_kind="compact",
                maintenance_job_id=job_id,
                is_cancelled=is_cancelled,
                wait_for_read_work=wait_for_read_work,
                raise_busy=raise_busy,
            )
            return
        if self.is_v2:
            from app.services.v2.compact_service import compact_v2_service

            await compact_v2_service.execute_compact(job_id, self.repo.id)
        else:
            from app.services.compact_service import compact_service

            await compact_service.execute_compact(job_id, self.repo.id)

    async def prune(
        self,
        job_id: int,
        keep_hourly: int,
        keep_daily: int,
        keep_weekly: int,
        keep_monthly: int,
        keep_quarterly: int,
        keep_yearly: int,
        dry_run: bool = False,
        keep_within: str | None = None,
        *,
        match_archives: str | None = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        wait_for_read_work: bool = False,
        raise_busy: bool = False,
    ) -> None:
        """Run repository pruning through the version-aware service layer.

        `match_archives` limits the prune to matching archives: a Borg 1
        `--glob-archives` pattern or a Borg 2 `-a` pattern (issue #1549).
        An agent that does not advertise PRUNE_MATCH_CAPABILITY would drop
        it and prune every archive, so it is refused instead.

        `wait_for_read_work` lets an agent prune wait out a listing that is
        refusing it (a plan's post-backup step, see
        `_queue_agent_maintenance_job`); `is_cancelled` ends that wait when
        the caller's run has been cancelled meanwhile. Every other caller
        keeps the immediate refusal. `raise_busy`: see
        `_run_agent_maintenance`.
        """
        if self._is_agent():
            operation = {
                "keep_hourly": keep_hourly,
                "keep_daily": keep_daily,
                "keep_weekly": keep_weekly,
                "keep_monthly": keep_monthly,
                "keep_quarterly": keep_quarterly,
                "keep_yearly": keep_yearly,
                "keep_within": keep_within,
                "dry_run": dry_run,
            }
            if match_archives:
                from app.services.repository_executor import PRUNE_MATCH_CAPABILITY

                self._require_agent_capability(
                    PRUNE_MATCH_CAPABILITY,
                    "Prune limited to this plan needs a newer agent on "
                    "this machine. Update the agent and run the plan again.",
                )
                operation["match_archives"] = match_archives
            await self._run_agent_maintenance(
                job_kind="repository.prune",
                maintenance_kind="prune",
                maintenance_job_id=job_id,
                is_cancelled=is_cancelled,
                wait_for_read_work=wait_for_read_work,
                raise_busy=raise_busy,
                operation=operation,
            )
            return

        kwargs = {
            "job_id": job_id,
            "repository_id": self.repo.id,
            "keep_hourly": keep_hourly,
            "keep_daily": keep_daily,
            "keep_weekly": keep_weekly,
            "keep_monthly": keep_monthly,
            "keep_quarterly": keep_quarterly,
            "keep_yearly": keep_yearly,
            "dry_run": dry_run,
        }
        if keep_within is not None:
            kwargs["keep_within"] = keep_within
        if match_archives:
            kwargs["match_archives"] = match_archives

        if self.is_v2:
            from app.services.v2.prune_service import prune_v2_service

            await prune_v2_service.execute_prune(**kwargs)
        else:
            from app.services.prune_service import prune_service

            await prune_service.execute_prune(**kwargs)

    async def delete_archive(
        self, job_id: int, archive_name: str, *, raise_busy: bool = False
    ) -> None:
        """Delete an archive through the version-aware service layer.

        agent: delegates to the managed agent (repository.delete_archive). The
        caller has already resolved ``archive_name`` to the exact selector
        (``aid:<hex>`` for a Borg 2 series, a unique name for Borg 1), so the
        agent removes only the intended archive. `raise_busy`: see
        `_run_agent_maintenance`.
        """
        if self._is_agent():
            await self._run_agent_maintenance(
                job_kind="repository.delete_archive",
                maintenance_kind="delete_archive",
                maintenance_job_id=job_id,
                operation={"archive": archive_name},
                raise_busy=raise_busy,
            )
            return
        if self.is_v2:
            from app.services.v2.delete_archive_service import delete_archive_v2_service

            await delete_archive_v2_service.execute_delete(
                job_id, self.repo.id, archive_name
            )
        else:
            from app.services.delete_archive_service import delete_archive_service

            await delete_archive_service.execute_delete(
                job_id, self.repo.id, archive_name
            )

    async def list_archives_checked(
        self,
        env: dict = None,
        *,
        raise_on_error: bool = False,
        bypass_lock: Optional[bool] = None,
    ) -> tuple:
        """Return (ok, archives) for this repository.

        `ok` is False when borg itself failed - a held lock, a wrong
        passphrase, an unreachable remote. Callers that write derived state
        must not treat that as "the repository has no archives": see
        `list_archives`, which collapses both cases into an empty list and is
        only safe for callers that just need a best-effort listing.

        `raise_on_error` preserves the failed command's diagnostics in an
        ArchiveListingError for callers that record a failed operation.
        `bypass_lock` overrides the repository default when the caller has
        resolved a global setting; None keeps the repository default.

        Server-side only: the archive index and the wipe list an agent
        repository with `repository.list_archives`.
        """
        self._refuse_agent_repository("list_archives")
        use_bypass_lock = self.repo.bypass_lock if bypass_lock is None else bypass_lock
        import json

        def _parse_archives_payload(payload) -> list:
            if isinstance(payload, list):
                return payload
            if isinstance(payload, dict):
                archives = payload.get("archives")
                return archives if isinstance(archives, list) else []
            if isinstance(payload, str):
                try:
                    parsed = json.loads(payload)
                except Exception:
                    return []
                return _parse_archives_payload(parsed)
            return []

        if self.is_v2:
            from app.core.borg2 import borg2

            result = await borg2.list_archives(
                self.repo.path,
                passphrase=self.repo.passphrase,
                remote_path=self.remote_path(),
                bypass_lock=use_bypass_lock,
                env=env,
            )
            if not result["success"]:
                if raise_on_error:
                    raise ArchiveListingError(result)
                return False, []
            return True, _parse_archives_payload(result.get("stdout", "{}"))
        else:
            from app.core.borg import borg

            result = await borg.list_archives(
                self.repo.path,
                remote_path=self.remote_path(),
                passphrase=self.repo.passphrase,
                bypass_lock=use_bypass_lock,
                env=env,
            )
            if not result["success"]:
                if raise_on_error:
                    raise ArchiveListingError(result)
                return False, []
            return True, _parse_archives_payload(result.get("stdout", ""))

    async def list_archives(self, env: dict = None) -> list:
        """Return the list of archives for this repository, [] on failure.

        Used as a version-aware guard before repository deletion.
        v2: calls borg2 list and parses the JSON archives array.
        v1: calls borg list and returns the archives list.
        """
        _ok, archives = await self.list_archives_checked(env=env)
        return archives

    async def verify_repository(
        self, ssh_key_id: int = None, timeout: int = 60
    ) -> dict:
        """Verify repository accessibility through the version-aware service layer.

        agent: runs `repository.info` on the managed agent, the machine that
        reaches the repository; ``ssh_key_id`` is server-side only. An agent
        without a session answers ``{"success": False, "agent_offline": True}``
        at once instead of leaving the caller waiting for it.
        """
        if self._is_agent():
            return await self._run_agent_repository_probe(
                job_kind="repository.info", timeout=timeout
            )
        if self.is_v2:
            from app.services.v2.repository_service import repository_v2_service

            return await repository_v2_service.verify_repository(
                path=self.repo.path,
                passphrase=self.repo.passphrase,
                ssh_key_id=ssh_key_id,
                remote_path=self.remote_path(),
                timeout=timeout,
                bypass_lock=getattr(self.repo, "bypass_lock", False),
            )

        from app.services.repository_service import repository_service

        return await repository_service.verify_repository(
            path=self.repo.path,
            passphrase=self.repo.passphrase,
            ssh_key_id=ssh_key_id,
            remote_path=self.remote_path(),
            timeout=timeout,
            bypass_lock=getattr(self.repo, "bypass_lock", False),
        )

    async def initialize_repository(
        self, ssh_key_id: int = None, init_timeout: int = 300
    ) -> dict:
        """Initialize repository through the version-aware service layer.

        agent: runs `repository.init` on the managed agent, answering like
        ``verify_repository`` when the agent has no session.
        """
        if self._is_agent():
            return await self._run_agent_repository_probe(
                job_kind="repository.init",
                operation={"encryption": self.repo.encryption},
                timeout=init_timeout,
            )
        if self.is_v2:
            from app.services.v2.repository_service import repository_v2_service

            return await repository_v2_service.initialize_repository(
                path=self.repo.path,
                encryption=self.repo.encryption,
                passphrase=self.repo.passphrase,
                ssh_key_id=ssh_key_id,
                remote_path=self.remote_path(),
                init_timeout=init_timeout,
            )

        from app.services.repository_service import repository_service

        return await repository_service.initialize_repository(
            path=self.repo.path,
            encryption=self.repo.encryption,
            passphrase=self.repo.passphrase,
            ssh_key_id=ssh_key_id,
            remote_path=self.remote_path(),
        )

    async def export_keyfile(self, output_path: str) -> dict:
        """Export the repository keyfile through the version-aware service layer.

        Server-side only: the keyfile route exports an agent repository's
        key on its agent (`repository.key_export`)."""
        self._refuse_agent_repository("export_keyfile")
        if self.is_v2:
            from app.services.v2.repository_service import repository_v2_service

            return await repository_v2_service.export_keyfile(
                repository=self.repo,
                output_path=output_path,
            )

        from app.services.repository_service import repository_service

        return await repository_service.export_keyfile(
            repository=self.repo,
            output_path=output_path,
        )
