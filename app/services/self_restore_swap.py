"""Swap a staged Borg UI restore in, before the database opens.

Runs from `python -m app.database.db_upgrade` in the start scripts, before the
application is imported, so it uses the standard library only.

Spec: docs/engineering/specs/2026-11-20-this-machine.md, section 4 (step 6).
"""

import contextlib
import errno
import json
import logging
import os
import shutil
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Optional

log = logging.getLogger("borg_ui.self_restore_swap")

PENDING = "restore-pending"
ROLLBACK = "restore-rollback"
APPLIED_REPORT = "restore-applied.json"
FAILED_REPORT = "restore-failed.json"
# Set while a restore has paused background work and has not staged yet.
PAUSE_RECORD = "restore-pause.json"
# Rollback payloads sit apart from the journal, whatever the files are named.
PAYLOAD = "payload"
# A staged or kept copy of a server database: a folder, not a file.
SERVER_DATABASE = "db.pg"
# Filesystems that cannot sync a directory say so with these.
UNSUPPORTED = {errno.EINVAL, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)}


@dataclass
class SwapResult:
    # incomplete: the restore failed and not every original could be put
    # back; they wait in rollback_dir, and start-up must stop.
    status: Literal["none", "applied", "rolled_back", "incomplete"]
    error: Optional[str] = None
    recovery_error: Optional[str] = None
    rollback_dir: Optional[str] = None


@dataclass
class ServerDatabase:
    """A database on a server instead of in a file (PostgreSQL). It cannot be
    moved aside: the current one is saved to a folder first, and an undo loads
    that folder back. `restore` changes everything or, when it raises,
    nothing; an exception with a true `outcome_unknown` says it cannot
    tell (the commit failed on the way)."""

    dump: Callable[[Path], object]
    restore: Callable[[Path], object]
    set_paused: Callable[[list], object]


def pending_dir(data_dir: Path) -> Path:
    return Path(data_dir) / PENDING


def _sqlite_files(db_path: Path) -> list[Path]:
    return [
        db_path,
        *(db_path.with_name(f"{db_path.name}{s}") for s in ("-wal", "-shm")),
    ]


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _mode_not_set(path: Path, mode: int, exc: OSError) -> None:
    """Never stops start-up; a filesystem without modes is no news."""
    if exc.errno not in UNSUPPORTED:
        log.warning(
            "Could not make %s owner-only (%s); set mode %o by hand.",
            path,
            exc,
            mode,
        )


def write_private(path: Path, text: str) -> None:
    """Owner-only, also when the file was already there."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        try:
            os.fchmod(handle.fileno(), 0o600)
        except OSError as exc:
            _mode_not_set(path, 0o600, exc)
        handle.write(text)


def _report(data_dir: Path, name: str, body: dict) -> None:
    for old in (APPLIED_REPORT, FAILED_REPORT):
        (data_dir / old).unlink(missing_ok=True)
    write_private(data_dir / name, json.dumps(body))


def tighten_existing(data_dir: Path) -> None:
    """Reports, staged restores and rollbacks written before they were
    owner-only. Symlinks and unexpected file types are left alone."""
    data_dir = Path(data_dir)
    targets = [
        (data_dir / name, 0o600, stat.S_ISREG)
        for name in (APPLIED_REPORT, FAILED_REPORT)
    ]
    folders = [data_dir / PENDING, data_dir / f"{PENDING}.tmp"]
    root = data_dir / ROLLBACK
    try:
        if stat.S_ISDIR(os.lstat(root).st_mode):
            folders += list(root.iterdir())
    except OSError:
        pass
    targets += [(folder, 0o700, stat.S_ISDIR) for folder in folders]
    for path, mode, expected in targets:
        try:
            if not expected(os.lstat(path).st_mode):
                continue
            os.chmod(path, mode)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _mode_not_set(path, mode, exc)


def _move(src: Path, dest: Path) -> None:
    # shutil.move, not os.replace: the SSH keys folder can sit on another
    # filesystem than the data folder.
    shutil.move(str(src), str(dest))


JOURNAL = "JOURNAL.json"


def _fsync_dir(path: Path) -> None:
    """Make a rename or creation in the folder durable. Only a filesystem
    that cannot sync directories is let off; any other failure is real."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        if exc.errno in UNSUPPORTED:
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def _fsync_tree(path: Path) -> None:
    """A placed file's data, or every file in a placed folder, on disk."""
    if path.is_symlink():
        return
    files = (
        [path]
        if path.is_file()
        else [p for p in path.rglob("*") if p.is_file() and not p.is_symlink()]
    )
    for file in files:
        with open(file, "rb") as handle:
            os.fsync(handle.fileno())
    if path.is_dir():
        _fsync_dir(path)


def _same_device(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _put_back(kept: Path, live: Path) -> None:
    """Return an original. Across filesystems it is copied in under a
    temporary name and renamed into place; the rollback copy stays until the
    caller has recorded the put-back."""
    if _same_device(kept, live.parent):
        _move(kept, live)
        return
    temporary = live.with_name(f".{live.name}.restoring")
    _remove(temporary)
    if kept.is_dir() and not kept.is_symlink():
        shutil.copytree(kept, temporary, symlinks=True)
    else:
        shutil.copy2(kept, temporary, follow_symlinks=False)
    _fsync_tree(temporary)
    os.rename(temporary, live)
    _fsync_dir(live.parent)


def _write_journal(
    rollback: Path, archive, entries: list[dict], committed: bool = False
) -> None:
    """On disk before the step it describes, power loss included."""
    tmp = rollback / f"{JOURNAL}.tmp"
    with open(tmp, "w") as handle:
        json.dump(
            {"archive": archive, "entries": entries, "committed": committed}, handle
        )
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, rollback / JOURNAL)
    _fsync_dir(rollback)


def _move_aside(live: Path, dest: Path) -> None:
    """Atomic on one filesystem. Across filesystems the copy is finished under
    a temporary name first, so a crash never leaves a half copy that looks
    complete; the caller removes the original only after recording it."""
    try:
        os.rename(live, dest)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    partial = dest.with_name(f"{dest.name}.partial")
    _remove(partial)
    if live.is_dir() and not live.is_symlink():
        shutil.copytree(live, partial, symlinks=True)
    else:
        shutil.copy2(live, partial, follow_symlinks=False)
    # The copy is the only original once the live one goes: durable first.
    _fsync_tree(partial)
    os.rename(partial, dest)
    _fsync_dir(dest.parent)


def _undo(
    rollback: Path, server_database: Optional[ServerDatabase] = None
) -> Optional[str]:
    """Put back what the journal says moved. Each step is recorded, so an
    undo that is itself interrupted resumes without touching what it already
    put back. Returns what could not be put back; the rollback folder is then
    kept for a person to finish."""
    journal = json.loads((rollback / JOURNAL).read_text())
    entries = journal["entries"]

    def save() -> None:
        _write_journal(rollback, journal.get("archive"), entries)

    problems = []
    for entry in entries:
        # A server database whose restore began and is not known to have
        # failed (the process died): it may hold the restored rows, which
        # belong to the restored key. The saved copy goes back in.
        if not entry.get("restoring") or entry.get("restored"):
            continue
        try:
            if server_database is None:
                raise RuntimeError("the database is no longer a server database")
            server_database.restore(rollback / entry["database_dump"])
        except Exception as exc:
            problems.append(f"database: {type(exc).__name__}: {exc}")
            continue
        entry["restored"] = True
        save()
    # A restored item that would not go: its original stays in the rollback
    # folder rather than being mistaken for the original itself.
    stuck: set[str] = set()
    for entry in entries:
        if not entry.get("placed") or entry.get("removed"):
            continue
        live = Path(entry["live"])
        # Restored database: also what SQLite wrote beside it since.
        targets = _sqlite_files(live) if entry.get("database") else [live]
        try:
            for target in targets:
                _remove(target)
        except OSError as exc:
            problems.append(f"{live}: {exc}")
            stuck.add(entry["live"])
            continue
        entry["removed"] = True
        save()
    for entry in reversed(entries):
        aside = entry.get("aside")
        if not aside or entry.get("restored") or entry["live"] in stuck:
            continue
        live, kept = Path(entry["live"]), rollback / aside
        present = live.exists() or live.is_symlink()
        try:
            if present and not (entry.get("removing") or entry.get("returning")):
                # The original never left (the move aside had not happened,
                # or a cross-filesystem copy was still running): the copy,
                # finished or not, is the spare.
                _remove(kept.with_name(f"{kept.name}.partial"))
                _remove(kept)
            elif kept.exists() or kept.is_symlink():
                # Moved, or its removal had begun: the copy is the original.
                # Recorded first, so a put-back cut off half way (a copy
                # across filesystems) is redone from the copy next time.
                entry["returning"] = True
                save()
                _remove(live)
                _put_back(kept, live)
        except OSError as exc:
            problems.append(f"{live}: {exc}")
            continue
        entry["restored"] = True
        save()
        # Only now may a rollback copy left by a cross-filesystem put-back go.
        _remove(kept)
    if problems:
        return "; ".join(problems)
    shutil.rmtree(rollback, ignore_errors=True)
    return None


def _failed(
    data_dir: Path, error: str, archive, at: datetime, rollback, recovery_error
) -> SwapResult:
    shutil.rmtree(pending_dir(data_dir), ignore_errors=True)
    body = {"error": error, "archive": archive, "at": at.isoformat()}
    if recovery_error:
        body.update(recovery_error=recovery_error, rollback_dir=str(rollback))
    _report(data_dir, FAILED_REPORT, body)
    if recovery_error:
        return SwapResult("incomplete", error, recovery_error, str(rollback))
    return SwapResult("rolled_back", error)


def _recover_interrupted(
    data_dir: Path, server_database: Optional[ServerDatabase] = None
) -> Optional[SwapResult]:
    """A swap that never finished (the process died mid-way): undo it before
    anything else touches the data folder."""
    root = data_dir / ROLLBACK
    if not root.is_dir():
        return None
    result = None
    # Oldest first, so the newest outcome is the one reported.
    for rollback in sorted(root.iterdir()):
        if not (rollback / JOURNAL).is_file():
            continue
        journal = json.loads((rollback / JOURNAL).read_text())
        archive = journal.get("archive")
        if journal.get("committed"):
            # Everything was in place; only the clean-up was left.
            result = _commit(data_dir, rollback, archive, datetime.now(timezone.utc))
            continue
        recovery_error = _undo(rollback, server_database)
        result = _failed(
            data_dir,
            "The last restore was interrupted; the previous state was put back.",
            archive,
            datetime.now(timezone.utc),
            rollback,
            recovery_error,
        )
    return result


def _restore_pause(db_path: Path, paused_before: Optional[list]) -> None:
    """The restore paused background work in the running instance's database
    before staging. When that database comes back, so does the user's own
    setting."""
    if paused_before is None or not Path(db_path).is_file():
        return
    import sqlite3

    try:
        db = sqlite3.connect(str(db_path))
        try:
            db.execute(
                "update system_settings set paused_stages = ?",
                [json.dumps(paused_before)],
            )
            db.commit()
        finally:
            db.close()
    except sqlite3.Error:
        pass  # Resume it from Activity; the restore outcome still stands.


def apply_pending_restore(
    data_dir: Path,
    db_path: Optional[Path],
    secret_key_file: Path,
    ssh_keys_dir: Path,
    upgrade: Callable[[], object],
    server_database: Optional[ServerDatabase] = None,
) -> SwapResult:
    """See _apply_pending_restore. Afterwards, a restore that did not take
    gives back the pause state it found, as does one that never got as far
    as staging (the process died while extracting).

    With `server_database` the database is not the file `db_path` (pass
    None) and `upgrade` is not called: its `restore` upgrades as well."""
    data_dir = Path(data_dir)
    tighten_existing(data_dir)
    record = data_dir / PAUSE_RECORD
    paused_before = None
    for source in (pending_dir(data_dir) / "READY", record):
        try:
            paused_before = json.loads(source.read_text()).get("paused_before")
            break
        except (OSError, ValueError):
            continue
    result = _apply_pending_restore(
        data_dir, db_path, secret_key_file, ssh_keys_dir, upgrade, server_database
    )
    if result.status in ("rolled_back", "none"):
        if server_database is None:
            _restore_pause(Path(db_path), paused_before)
        elif paused_before is not None:
            try:
                server_database.set_paused(paused_before)
            except Exception:
                # The restore outcome stands. Not tried again at a later
                # start: by then the setting may be the user's newer choice.
                log.warning(
                    "Background work is still paused from the restore; "
                    "resume it from Activity"
                )
    if result.status != "incomplete":
        record.unlink(missing_ok=True)
    return result


def record_pause(data_dir: Path, paused_before: list) -> None:
    """Written before a restore pauses background work, so a start-up after a
    crash during staging can give the user's setting back."""
    path = Path(data_dir) / PAUSE_RECORD
    with open(path, "w") as handle:
        json.dump({"paused_before": paused_before}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    _fsync_dir(Path(data_dir))


def clear_pause_record(data_dir: Path) -> None:
    (Path(data_dir) / PAUSE_RECORD).unlink(missing_ok=True)


def _apply_pending_restore(
    data_dir: Path,
    db_path: Optional[Path],
    secret_key_file: Path,
    ssh_keys_dir: Path,
    upgrade: Callable[[], object],
    server_database: Optional[ServerDatabase] = None,
) -> SwapResult:
    """Put the staged database, secret key and keys in place and upgrade the
    database. On any failure, every original file is put back exactly and
    restore-failed.json says why. Each step is journaled, so a swap the
    process never finished is undone at the next start."""
    data_dir = Path(data_dir)
    recovered = _recover_interrupted(data_dir, server_database)
    pending = pending_dir(data_dir)
    ready = pending / "READY"
    if not ready.is_file():
        return recovered or SwapResult("none")
    try:
        archive = json.loads(ready.read_text()).get("archive")
    except (OSError, ValueError):
        archive = None

    now = datetime.now(timezone.utc)
    if server_database is None:
        database_staged = (pending / "borg.db").is_file()
    else:
        database_staged = (pending / SERVER_DATABASE).is_dir()
    if not (database_staged and (pending / ".secret_key").is_file()):
        return _failed(
            data_dir, "The staged restore is incomplete.", archive, now, None, None
        )

    rollback = data_dir / ROLLBACK / now.strftime("%Y%m%dT%H%M%S%fZ")
    entries: list[dict] = []
    try:
        # Owner-only: it holds the old database and secret key.
        rollback.mkdir(parents=True, mode=0o700)
        (rollback / PAYLOAD).mkdir()
        _fsync_dir(data_dir)
        _fsync_dir(rollback.parent)
        # Nothing has moved yet: without a journal there is nothing to undo.
        _write_journal(rollback, archive, entries)
        try:
            ready_body = json.loads(ready.read_text())
        except ValueError:
            ready_body = {}
        with open(rollback / SOURCE, "w") as handle:
            json.dump(
                {
                    key: ready_body.get(key)
                    for key in ("repository_path", "archive_created_at")
                },
                handle,
            )
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(rollback)
    except OSError as exc:
        shutil.rmtree(rollback, ignore_errors=True)
        return _failed(
            data_dir, f"{type(exc).__name__}: {exc}", archive, now, None, None
        )
    # (live location, name in the rollback folder, staged item)
    # Fixed slots under payload/: a live file named like the journal must
    # not land on it.
    aside = [
        (Path(secret_key_file), f"{PAYLOAD}/secret_key"),
        (Path(ssh_keys_dir), f"{PAYLOAD}/ssh_keys"),
        (data_dir / "borg_keys", f"{PAYLOAD}/borg_keys"),
    ]
    staged = [
        (Path(secret_key_file), pending / ".secret_key"),
        (Path(ssh_keys_dir), pending / "ssh_keys"),
        (data_dir / "borg_keys", pending / "borg_keys"),
    ]
    if server_database is None:
        db_path = Path(db_path)
        aside = [
            *(
                (f, f"{PAYLOAD}/db{suffix}")
                for f, suffix in zip(_sqlite_files(db_path), ("", "-wal", "-shm"))
            ),
            *aside,
        ]
        staged = [(db_path, pending / "borg.db"), *staged]
    database_entry: dict = {}
    try:
        if server_database is not None:
            # Before anything moves: what an undo loads back.
            database_entry["database_dump"] = f"{PAYLOAD}/{SERVER_DATABASE}"
            entries.append(database_entry)
            _write_journal(rollback, archive, entries)
            kept = rollback / PAYLOAD / SERVER_DATABASE
            server_database.dump(kept)
            _fsync_tree(kept)
            _fsync_dir(kept.parent)
        # Aside first, byte for byte: the app is not running, nothing holds
        # the database open, and an old write-ahead log must never sit beside
        # the restored database.
        for live, name in aside:
            if live.exists() or live.is_symlink():
                entry = {"live": str(live), "aside": name}
                entries.append(entry)
                _write_journal(rollback, archive, entries)
                _move_aside(live, rollback / name)
                if live.exists() or live.is_symlink():
                    # Across filesystems the original is still there.
                    entry["removing"] = True
                    _write_journal(rollback, archive, entries)
                    _remove(live)
                else:
                    _write_journal(rollback, archive, entries)
        for live, item in staged:
            if item.exists():
                live.parent.mkdir(parents=True, exist_ok=True)
                entries.append(
                    {"live": str(live), "placed": True, "database": live == db_path}
                )
                _write_journal(rollback, archive, entries)
                _move(item, live)
        if server_database is None:
            upgrade()
        else:
            database_entry["restoring"] = True
            _write_journal(rollback, archive, entries)
            try:
                server_database.restore(pending / SERVER_DATABASE)
            except Exception as exc:
                if not getattr(exc, "outcome_unknown", False):
                    # One transaction: it did not commit, nothing to load
                    # back. If this cannot be recorded, the undo loads the
                    # saved copy back, which is as good.
                    database_entry["restoring"] = False
                    with contextlib.suppress(OSError):
                        _write_journal(rollback, archive, entries)
                raise
        # What is now in place is on disk before the journal says committed.
        for live, _ in staged:
            if live.exists():
                _fsync_tree(live)
                _fsync_dir(live.parent)
    except BaseException as exc:
        try:
            recovery_error = _undo(rollback, server_database)
        except Exception as undo_exc:
            # The original failure stays the one reported.
            recovery_error = f"{type(undo_exc).__name__}: {undo_exc}"
        result = _failed(
            data_dir,
            f"{type(exc).__name__}: {exc}",
            archive,
            now,
            rollback,
            recovery_error,
        )
        if not isinstance(exc, Exception):
            raise
        return result

    _write_journal(rollback, archive, entries, committed=True)
    return _commit(data_dir, rollback, archive, now)


SOURCE = "SOURCE.json"


def _commit(data_dir: Path, rollback: Path, archive, at: datetime) -> SwapResult:
    """Finish an applied restore. Safe to run again after a crash."""
    shutil.rmtree(pending_dir(data_dir), ignore_errors=True)
    # One rollback is kept, the newest; never one whose originals could not
    # be put back (its journal stays until they are).
    for older in (data_dir / ROLLBACK).iterdir():
        if older != rollback and not (older / JOURNAL).exists():
            shutil.rmtree(older, ignore_errors=True)
    body = {"archive": archive, "at": at.isoformat()}
    try:
        # Where the archive came from and when it was made (settle_restored_run).
        body.update(json.loads((rollback / SOURCE).read_text()))
    except (OSError, ValueError):
        pass
    _report(data_dir, APPLIED_REPORT, body)
    (rollback / JOURNAL).unlink(missing_ok=True)
    return SwapResult("applied")


def unfinished_rollback(data_dir: Path) -> bool:
    """A swap whose journal is still there: not finished, or its originals
    could not all be put back yet."""
    root = Path(data_dir) / ROLLBACK
    return root.is_dir() and any((d / JOURNAL).is_file() for d in root.iterdir())


def last_restore(data_dir: Path) -> Optional[dict]:
    """The outcome of the last restore, for the dashboard to show."""
    for name, status in ((APPLIED_REPORT, "applied"), (FAILED_REPORT, "rolled_back")):
        try:
            body = json.loads((Path(data_dir) / name).read_text())
        except (OSError, ValueError):
            continue
        return {
            "status": status,
            "error": body.get("error"),
            "at": body.get("at"),
            # Set when not everything could be put back.
            "recovery_error": body.get("recovery_error"),
            "rollback_dir": body.get("rollback_dir"),
        }
    return None
