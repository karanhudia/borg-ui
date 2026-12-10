"""Bring Borg UI back from its own backups.

Inspect: open a repository from a recovery kit (or typed in by hand) and list
the archives that carry Borg UI's state. Stage: extract that state into
`restore-pending/` and write READY last; the swap happens at the next start,
before the database opens (apply_pending_restore, phase 4.2).

Spec: docs/engineering/specs/2026-11-20-this-machine.md, section 4.
"""

import base64
import contextlib
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Awaitable, Callable, Iterator, Optional

from pydantic import BaseModel

from app.config import settings
from app.services.recovery_kit import KitRepository
from app.services.self_backup import (
    COMMENT_KEY,
    SECRET_KEY_NAME,
    database_kind,
    snapshot_name,
)
from app.services.self_restore_swap import (  # noqa: F401  (re-exported)
    SERVER_DATABASE,
    SwapResult,
    apply_pending_restore,
    clear_pause_record,
    record_pause,
    last_restore,
    pending_dir,
    unfinished_rollback,
    write_private,
)

MAX_ARCHIVES = 50
# Modern exit codes: 100-127 are warnings, e.g. an include path that never
# matched (no borg_keys in that instance). Legacy 1 means the same.
WARNING_CODES = {1, *range(100, 128)}

Runner = Callable[[list[str], dict, Optional[str]], Awaitable[dict]]


class RestoreUnreachable(Exception):
    """None of the repositories could be opened."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class RestoreIncompatible(Exception):
    """The archive was made by a newer Borg UI."""

    def __init__(self, version: str):
        super().__init__(version)
        self.version = version


class RestoreIncomplete(Exception):
    """The archive does not hold Borg UI's database and key."""


class RestoreOtherDatabase(Exception):
    """The archive holds a copy of another kind of database than this install
    runs on."""

    def __init__(self, database: str):
        super().__init__(database)
        self.database = database


class RestoreSecretKeyOverride(Exception):
    """SECRET_KEY in the environment differs from the restored key; it would
    win, and the restored secrets could not be read."""


class RestorableArchive(BaseModel):
    repository_index: int
    # Which repository it was listed from; a restore checks it is the same.
    repository_path: str = ""
    archive: str
    created_at: str
    borg_ui_version: str
    alembic_revision: str
    compatible: bool
    reason_key: Optional[str] = None
    reason_params: dict[str, str] = {}
    manifest: dict = {}


DATABASE_LABELS = {"sqlite": "SQLite", "postgresql": "PostgreSQL"}


def _archived_database(manifest: dict) -> str:
    """The kind of database an archive's copy came from. Archives from before
    the comment said so are SQLite."""
    return str(manifest.get("database") or "sqlite")


def known_revision(revision: str) -> bool:
    """Whether this app's migrations know the revision (older or equal)."""
    if not revision:
        return False
    from alembic.script import ScriptDirectory

    from app.database.db_upgrade import _alembic_config

    script = ScriptDirectory.from_config(_alembic_config(settings.database_url))
    try:
        return script.get_revision(revision) is not None
    except Exception:
        return False


async def _default_runner(cmd: list[str], env: dict, cwd: Optional[str]) -> dict:
    from app.core.borg import borg

    return await borg._execute_command(cmd, timeout=3600, cwd=cwd, env=env)


@contextlib.contextmanager
def _secret_file(data: bytes) -> Iterator[str]:
    fd, path = tempfile.mkstemp(prefix="borg-ui-restore-")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


@contextlib.contextmanager
def _repository_env(repo: KitRepository) -> Iterator[dict]:
    """Borg's environment for a repository that has no database record yet."""
    from app.utils.borg_arguments import validate_repository_location
    from app.utils.ssh_host_keys import host_key_ssh_opts
    from app.utils.ssh_utils import public_key_only_ssh_args

    # Borg prints archive times in local time without an offset.
    env = {"BORG_PASSPHRASE": repo.passphrase or "", "TZ": "UTC"}
    try:
        validate_repository_location(repo.path)
    except ValueError as exc:
        raise RestoreUnreachable([f"{repo.name}: {exc}"]) from exc
    if repo.remote_path:
        # Borg is not always on the remote user's PATH (the repository's
        # own remote_path setting, as backups use it).
        env["BORG_REMOTE_PATH"] = repo.remote_path

    def decode(value: str) -> bytes:
        try:
            return base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise RestoreUnreachable(
                [f"{repo.name}: the kit holds an unreadable key"]
            ) from exc

    with contextlib.ExitStack() as stack:
        if repo.keyfile_b64:
            env["BORG_KEY_FILE"] = stack.enter_context(
                _secret_file(decode(repo.keyfile_b64))
            )
        if repo.ssh and repo.ssh.private_key_b64:
            key = decode(repo.ssh.private_key_b64)
            if not key.endswith(b"\n"):
                key += b"\n"
            key_file = stack.enter_context(_secret_file(key))
            options = [
                *public_key_only_ssh_args(),
                *host_key_ssh_opts(None),
                "-o",
                "LogLevel=ERROR",
            ]
            env["BORG_RSH"] = f"ssh -i {key_file} -o IdentitiesOnly=yes " + " ".join(
                options
            )
        yield env


def _location(repo: KitRepository) -> str:
    """A local path typed in by hand may be relative; extraction runs in
    another folder, so make it absolute. Remote locations stay as they are."""
    path = repo.path
    if "://" in path or path.startswith("rclone:") or ":" in path.split("/", 1)[0]:
        return path
    return os.path.abspath(os.path.expanduser(path))


def _archive(index: int, entry: dict, path: str = "") -> Optional[RestorableArchive]:
    try:
        manifest = json.loads(entry.get("comment") or "")
    except ValueError:
        return None
    if not isinstance(manifest, dict) or COMMENT_KEY not in manifest:
        return None
    version = str(manifest.get("borg_ui_version") or "")
    revision = str(manifest.get("alembic_revision") or "")
    database = _archived_database(manifest)
    reason_key, reason_params = None, {}
    if database != database_kind():
        reason_key = "backend.errors.thisMachine.restoreOtherDatabase"
        reason_params = {"database": DATABASE_LABELS.get(database, database)}
    elif not known_revision(revision):
        reason_key = "backend.errors.thisMachine.newerBackup"
        reason_params = {"version": version}
    return RestorableArchive(
        repository_index=index,
        repository_path=path,
        archive=entry["archive"],
        created_at=entry.get("start") or entry.get("time") or "",
        borg_ui_version=version,
        alembic_revision=revision,
        compatible=reason_key is None,
        reason_key=reason_key,
        reason_params=reason_params,
        manifest=manifest,
    )


async def _run(runner: Runner, repo: KitRepository, cmd, env, cwd=None) -> dict:
    """A runner that raises (timeout, missing binary) is a repository that
    did not open, so the next one can still be tried."""
    try:
        return await runner(cmd, env, cwd)
    except Exception as exc:
        raise RestoreUnreachable([f"{repo.name}: {exc}"]) from exc


async def _list(
    index: int, repo: KitRepository, runner: Runner, cap: bool = True
) -> list:
    with _repository_env(repo) as env:
        result = await _run(
            runner,
            repo,
            [
                "borg",
                "list",
                "--json",
                "--format",
                "{comment}",
                _location(repo),
            ],
            env,
            None,
        )
    if result["return_code"] != 0:
        raise RestoreUnreachable([f"{repo.name}: {result['stderr'].strip()}"])
    entries = json.loads(result["stdout"] or "{}").get("archives", [])
    found = [
        a for a in (_archive(index, e, repo.path) for e in entries) if a is not None
    ]
    # Capped after filtering: ordinary archives must not crowd them out.
    found.sort(key=lambda a: a.created_at, reverse=True)
    # The cap is for the list shown; a chosen snapshot is looked up in all.
    return found[:MAX_ARCHIVES] if cap else found


async def list_restorable(
    repositories: list[KitRepository], runner: Runner = _default_runner
) -> list[RestorableArchive]:
    """Archives with Borg UI's state, newest first, from the first repository
    that opens. Off-machine copies come first in a kit."""
    errors: list[str] = []
    opened = False
    # ponytail: a repository whose only off-machine copy is an rclone mirror
    # is tried at its local path; hydrating it from the cloud first is the
    # upgrade when kits with cloud-only copies show up.
    for index, repo in enumerate(repositories):
        if repo.borg_version == 2:
            # ponytail: the runner speaks Borg 1 (`borg list`, `borg extract
            # repo::archive`); the This machine repository is Borg 1. Borg 2
            # copies need `repo-list` / `-r` when someone adds one.
            errors.append(f"{repo.name}: Borg 2 repositories are not restored yet")
            continue
        try:
            found = await _list(index, repo, runner)
        except RestoreUnreachable as exc:
            errors += exc.errors
            continue
        # A copy added recently may hold no snapshot yet: try the next.
        if found:
            return found
        opened = True
    if opened:
        return []
    raise RestoreUnreachable(errors)


def _archive_path(value, default: str) -> str:
    """A folder named in the archive comment, as a path inside the archive.
    The comment comes with the repository, so it is checked like input."""
    if value is None:
        value = default
    if not isinstance(value, str):
        raise RestoreIncomplete("bad path in the archive comment")
    parts = [p for p in PurePosixPath(value).parts if p not in ("/", ".")]
    if not parts or ".." in parts:
        raise RestoreIncomplete("bad path in the archive comment")
    return "/".join(parts)


def _inside(root: Path, path: Path) -> bool:
    """Under root, with no symlink anywhere on the way or inside it."""
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    for current in (path, *path.parents):
        if current == root:
            break
        if current.is_symlink():
            return False
    if path.is_dir():
        for folder, dirs, files in os.walk(path):
            for name in (*dirs, *files):
                if (Path(folder) / name).is_symlink():
                    return False
    return True


def _is_database_copy(path: Path, kind: str) -> bool:
    """A SQLite file, or a PostgreSQL copy: a folder of plain files with a
    manifest."""
    if kind != "postgresql":
        return path.is_file()
    return (
        path.is_dir()
        and (path / "manifest.json").is_file()
        and all(item.is_file() for item in path.iterdir())
    )


async def stage_restore(
    repositories: list[KitRepository],
    repository_index: int,
    archive: str,
    data_dir: Path = Path(settings.data_dir),
    runner: Runner = _default_runner,
    paused_before: Optional[list] = None,
) -> RestorableArchive:
    """Extract Borg UI's database, secret key and keys into restore-pending/,
    READY last. Nothing is left behind when it fails."""
    repo = repositories[repository_index]
    listed = await _list(repository_index, repo, runner, cap=False)
    chosen = next((a for a in listed if a.archive == archive), None)
    if chosen is None:
        raise RestoreIncomplete(archive)
    kind = _archived_database(chosen.manifest)
    if kind != database_kind():
        raise RestoreOtherDatabase(DATABASE_LABELS.get(kind, kind))
    if not chosen.compatible:
        raise RestoreIncompatible(chosen.borg_ui_version)
    snapshot = snapshot_name(kind)

    old_data = _archive_path(chosen.manifest.get("data_dir"), "/data")
    old_keys = _archive_path(
        chosen.manifest.get("ssh_keys_dir"), f"/{old_data}/ssh_keys"
    )
    staging = f"{old_data}/self-backup/staging"
    pending = pending_dir(data_dir)
    work = Path(data_dir) / "restore-pending.tmp"
    for leftover in (pending, work):
        shutil.rmtree(leftover, ignore_errors=True)
    # Owner-only: it holds a database and secret key until the restart.
    work.mkdir(parents=True, mode=0o700)
    try:
        extract = work / "extract"
        extract.mkdir()
        with _repository_env(repo) as env:
            result = await _run(
                runner,
                repo,
                [
                    "borg",
                    "extract",
                    f"{_location(repo)}::{archive}",
                    f"{staging}/{snapshot}",
                    f"{staging}/{SECRET_KEY_NAME}",
                    old_keys,
                    f"{old_data}/borg_keys",
                ],
                env,
                str(extract),
            )
        database = extract / staging / snapshot
        secret = extract / staging / SECRET_KEY_NAME
        if result["return_code"] not in (0, *WARNING_CODES) or not (
            _inside(extract, database)
            and _inside(extract, secret)
            and _is_database_copy(database, kind)
            and secret.is_file()
        ):
            raise RestoreIncomplete(result.get("stderr", "").strip() or archive)
        # The key Borg UI will run with after the restart, by the start-up
        # rules (app/config.py): SECRET_KEY verbatim, else the file stripped.
        restored = secret.read_text()
        override = os.environ.get("SECRET_KEY")
        after_restart = override if override else restored.strip()
        if after_restart != restored.rstrip("\n"):
            raise RestoreSecretKeyOverride()
        out = work / "pending"
        out.mkdir(mode=0o700)
        os.replace(
            database, out / (SERVER_DATABASE if kind == "postgresql" else "borg.db")
        )
        os.replace(secret, out / ".secret_key")
        for source, name in (
            (extract / old_keys, "ssh_keys"),
            (extract / old_data / "borg_keys", "borg_keys"),
        ):
            if source.exists() or source.is_symlink():
                if not (_inside(extract, source) and source.is_dir()):
                    raise RestoreIncomplete(
                        f"{name} in the archive is not a plain folder"
                    )
                os.replace(source, out / name)
        (out / "READY").write_text(
            json.dumps(
                {
                    "archive": archive,
                    # As Borg used it: a typed ~ or relative path resolved,
                    # so start-up matches it to the restored repository.
                    "repository_path": _location(repo),
                    # When the archive was made: the restored database still
                    # has the run that made it in progress (settle_restored_run).
                    "archive_created_at": chosen.created_at,
                    "manifest": chosen.manifest,
                    "requested_at": datetime.now(timezone.utc).isoformat(),
                    # Put back if the swap does not take (self_restore_swap).
                    "paused_before": paused_before,
                }
            )
        )
        os.replace(out, pending)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return chosen


# Gunicorn reads a worker exiting 3 as "failed to boot" and stops with 3;
# Docker (restart: unless-stopped) and the native unit (Restart=on-failure)
# start it again, and the start script swaps the staged state in first.
RESTART_EXIT_CODE = 3
RESTART_DELAY_SECONDS = 1.0


# One restore at a time: set once a restore is staged, until the restart.
_restart_scheduled = False
_stage_lock = None


def stage_lock():
    import asyncio

    global _stage_lock
    if _stage_lock is None:
        _stage_lock = asyncio.Lock()
    return _stage_lock


def restart_pending() -> bool:
    return _restart_scheduled


def mark_restarting() -> None:
    """A restore is staged: refuse another until the restart."""
    global _restart_scheduled
    _restart_scheduled = True


def schedule_restart() -> None:
    """Exit shortly after the response is sent. Background work stops first
    so nothing new starts against the database being replaced."""
    import asyncio

    from app.services.operations.runner import operation_runner

    operation_runner.stop()
    asyncio.get_running_loop().call_later(
        RESTART_DELAY_SECONDS, os._exit, RESTART_EXIT_CODE
    )


def settle_restored_run(db, data_dir: Path) -> int:
    """The restored database was copied while the This machine run that made
    the archive was still going, so it holds that run as in progress, and the
    start-up clean-up would mark it failed ("restarted during backup"). The
    archive exists (Borg UI just came back from it), so that backup finished.
    Marks the backup operation that made it, and its plan run when nothing
    else of the run is left, completed. Once per restore. Returns how many
    backups it settled."""
    from app.database.models import (
        BackupPlanRun,
        BackupPlanRunRepository,
        Operation,
        Repository,
    )
    from app.services.operations.vocab import TERMINAL_STATUSES

    path = Path(data_dir) / "restore-applied.json"
    try:
        report = json.loads(path.read_text())
    except (OSError, ValueError):
        return 0
    if report.get("settled"):
        return 0
    archive = report.get("archive")
    repository_path = report.get("repository_path")
    from app.utils.datetime_utils import parse_borg_archive_time

    # Borg rendered it; the listing ran with TZ=UTC (_repository_env).
    finished = parse_borg_archive_time(
        report.get("archive_created_at"), timezone_name="UTC"
    ) or datetime.now(timezone.utc).replace(tzinfo=None)

    settled = 0

    def same_place(location) -> bool:
        if not location or not repository_path:
            return False
        if "://" in location or "://" in repository_path:
            return location == repository_path
        return os.path.normpath(location) == os.path.normpath(repository_path)

    backups = (
        db.query(Operation, Repository.path)
        .join(Repository, Repository.id == Operation.repository_id)
        .filter(
            Operation.kind == "backup",
            Operation.status.notin_(TERMINAL_STATUSES),
        )
        .all()
    )
    for operation, location in backups:
        if (operation.params or {}).get("archive_name") != archive or not same_place(
            location
        ):
            continue
        operation.status = "completed"
        operation.completed_at = finished
        repository = db.get(Repository, operation.repository_id)
        if repository.last_backup is None or repository.last_backup < finished:
            repository.last_backup = finished
        for row in db.query(BackupPlanRunRepository).filter(
            BackupPlanRunRepository.backup_operation_id == operation.id
        ):
            row.status = "completed"
            row.completed_at = finished
        run = operation.backup_plan_run_id and db.get(
            BackupPlanRun, operation.backup_plan_run_id
        )
        if run is not None:
            db.flush()
            others = db.query(BackupPlanRunRepository).filter(
                BackupPlanRunRepository.backup_plan_run_id == run.id,
                BackupPlanRunRepository.status != "completed",
            )
            # Other copies of the run are not known to have finished; the
            # usual recovery settles the run from them.
            if others.first() is None:
                run.status = "completed"
                run.completed_at = finished
        settled += 1
    db.commit()
    report["settled"] = True
    write_private(path, json.dumps(report))
    return settled


def settle_restored_run_at_startup() -> None:
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        settle_restored_run(db, Path(settings.data_dir))
    finally:
        db.close()
