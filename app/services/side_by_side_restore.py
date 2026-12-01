"""Restore root-owned files of This machine next to the originals.

Borg UI runs as the app user, so restoring a snapshot of this machine to its
original place cannot overwrite files that belong to root. Those subtrees are
extracted again beside the originals (or under a snapshot folder when the
parent is not writable either), and the user gets a `sudo cp -a` line for
each. Spec: docs/engineering/specs/2026-11-20-this-machine.md.
"""

import json
import os
import re
import shlex
import shutil
import tempfile
from datetime import date
from pathlib import Path
from typing import Awaitable, Callable, Optional

import structlog
from sqlalchemy.orm import Session

from app.core.borg_errors import is_borg_warning_exit_code
from app.database.models import BackupPlan, BackupPlanRepository, Repository

# Borg 1: "<path>: <syscall>: [Errno 13] Permission denied: '<name>'"
DENIED = re.compile(r"^(?P<path>.+?): [\w.]+: \[Errno 13\] Permission denied")
FALLBACK_DIR = "var/backups/borg-ui-restored"
# Paths per chown line: far below ARG_MAX (about 2 MiB on Linux).
CHOWN_BATCH_BYTES = 32 * 1024

logger = structlog.get_logger()

Extract = Callable[[str, Path], Awaitable[int]]
# Archive items under one member, as (archive path, uid, gid).
Owners = Callable[[str], Awaitable[list[tuple[str, int, int]]]]


def eligible(
    db: Session,
    repository: Optional[Repository],
    destination: str,
    strip_components: int,
) -> bool:
    """An original-location restore from a repository of the This machine
    plan. Every other restore keeps today's behaviour."""
    if repository is None or strip_components or os.path.normpath(destination) != "/":
        return False
    if repository.system_role:
        return True
    return (
        db.query(BackupPlanRepository.id)
        .join(BackupPlan, BackupPlan.id == BackupPlanRepository.backup_plan_id)
        .filter(
            BackupPlanRepository.repository_id == repository.id,
            BackupPlan.system_role.isnot(None),
        )
        .first()
        is not None
    )


def denied_paths(lines: list[str]) -> list[str]:
    """Archive member paths Borg could not write, in order, once each."""
    found: list[str] = []
    for line in lines:
        text = line.strip()
        if text.startswith("{"):
            try:
                text = str(json.loads(text).get("message", ""))
            except ValueError:
                continue
        match = DENIED.match(text)
        if match and match.group("path") not in found:
            found.append(match.group("path"))
    return found


def collapse(members: list[str]) -> list[str]:
    """Drop members inside another one: the outer extract brings them along."""
    kept: list[str] = []
    for member in sorted(set(members), key=lambda m: (m.count("/"), m)):
        if not any(member == k or member.startswith(k + "/") for k in kept):
            kept.append(member)
    return sorted(kept)


def _free(path: Path) -> Path:
    candidate, n = path, 1
    # lexists: an earlier recovery may have left a dangling symlink.
    while os.path.lexists(candidate):
        n += 1
        candidate = path.with_name(f"{path.name}-{n}")
    return candidate


def _move_no_replace(src: Path, wanted: Path) -> Path:
    """Move src to a free name next to `wanted`, never over something another
    restore or process put there meanwhile. The name is claimed atomically:
    mkdir for a folder (then renamed onto that empty folder), a hard link for
    a file or symlink. A clash just tries the next name."""
    while True:
        target = _free(wanted)
        try:
            if src.is_dir() and not src.is_symlink():
                os.mkdir(target)
                try:
                    os.rename(src, target)
                except OSError:
                    os.rmdir(target)
                    raise
            else:
                os.link(src, target, follow_symlinks=False)
                os.unlink(src)
            return target
        except FileExistsError:
            continue


def _wanted(container: Path, host_rel: Path, fallback_root: Path, today: date) -> Path:
    """The name a recovery would like; `_free` makes it unique at rename time."""
    day = today.isoformat()
    if os.access(container.parent, os.W_OK):
        return container.with_name(f"{container.name}.restored-{day}")
    return fallback_root / day / host_rel


def _host_path(path: Path, host_root: Optional[Path]) -> str:
    if host_root is not None:
        try:
            return "/" + str(path.relative_to(host_root))
        except ValueError:
            pass
    return str(path)


def owners_from_json_lines(lines: list[str]) -> list[tuple[str, int, int]]:
    """(path, uid, gid) from `borg list --json-lines`, Borg 1 or 2. A line
    that cannot be read raises: a partial list would hide owners."""
    items = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            items.append((str(item["path"]), int(item["uid"]), int(item["gid"])))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"unreadable borg list line: {line[:200]}") from exc
    return items


class RestoreStopped(RuntimeError):
    """A Borg child was killed by a signal: the restore was cancelled."""


def owners_from_list_output(returncode: int, stdout: str) -> list[tuple[str, int, int]]:
    """Owners from a finished `borg list --json-lines`. Anything but a clean
    exit raises: a warning may mean items are missing, and the job card must
    then say the owners are unknown."""
    if returncode < 0 or returncode >= 128:
        raise RestoreStopped(f"borg list killed ({returncode})")
    if returncode != 0:
        raise RuntimeError(f"borg list exited {returncode}")
    return owners_from_json_lines(stdout.splitlines())


def chown_commands(
    items: list[tuple[str, int, int]], destination: Path, host_root: Optional[Path]
) -> list[str]:
    """`sudo chown -h` lines giving every item not root's its archived owner
    back, one line per owner, split so no line nears the argument limit."""
    groups: dict[tuple[int, int], list[str]] = {}
    for path, uid, gid in items:
        if (uid, gid) != (0, 0):
            host = _host_path(destination / path, host_root)
            groups.setdefault((uid, gid), []).append(shlex.quote(host))
    commands = []
    for (uid, gid), paths in sorted(groups.items()):
        batch: list[str] = []
        size = 0
        for path in paths:
            if batch and size + len(path) + 1 > CHOWN_BATCH_BYTES:
                commands.append(f"sudo chown -h {uid}:{gid} {' '.join(batch)}")
                batch, size = [], 0
            batch.append(path)
            size += len(path) + 1
        commands.append(f"sudo chown -h {uid}:{gid} {' '.join(batch)}")
    return commands


def _copy_back(
    target: Path,
    shown: str,
    original: str,
    parent_missing: bool = False,
    chowns: tuple[str, ...] = (),
) -> str:
    """The command that puts a recovery back over the original.

    Borg ran as the app user, so the extracted files are the app user's, not
    root's. --no-preserve=ownership with --remove-destination makes the sudo
    copy create every file afresh, owned by root; `chowns` then give the
    items the archive says belong to someone else their owner back.
    """
    # --remove-destination: an overwritten file would keep its old owner.
    flags = "-a --no-preserve=ownership --remove-destination"
    if target.is_symlink():
        # -T replaces the original link instead of copying into the folder
        # it points at.
        copy = f"sudo cp {flags} -T {shlex.quote(shown)} {shlex.quote(original)}"
    elif target.is_dir():
        copy = (
            f"sudo cp {flags} {shlex.quote(shown + '/.')} {shlex.quote(original + '/')}"
        )
    else:
        copy = f"sudo cp {flags} {shlex.quote(shown)} {shlex.quote(original)}"
    steps = [copy, *chowns]
    if parent_missing:
        # cp makes no parent folders; the original's may be gone too.
        parent = os.path.dirname(original.rstrip("/")) or "/"
        steps.insert(0, f"sudo mkdir -p {shlex.quote(parent)}")
    return " && ".join(steps)


async def restore_side_by_side(
    denied: list[str],
    *,
    destination: Path,
    host_root: Optional[Path],
    fallback_root: Path,
    today: date,
    extract: Extract,
    owners: Optional[Owners] = None,
) -> list[dict]:
    """Extract each denied subtree beside its original. Returns one entry per
    subtree that made it, with the host paths and the command to put it back."""
    restored: list[dict] = []
    for member in collapse(denied):
        container = destination / member
        host_rel = Path(_host_path(container, host_root).lstrip("/"))
        wanted = _wanted(container, host_rel, fallback_root, today)
        try:
            wanted.parent.mkdir(parents=True, exist_ok=True)
            # Same filesystem as the target, so the move is a rename.
            scratch = Path(
                tempfile.mkdtemp(prefix=".borg-ui-restore-", dir=wanted.parent)
            )
        except OSError as exc:
            logger.warning(
                "Side-by-side restore skipped", member=member, error=str(exc)
            )
            continue
        try:
            code = await extract(member, scratch)
            if code < 0 or code >= 128:
                # Killed by a signal: the restore was cancelled.
                logger.info("Side-by-side restore stopped", member=member, code=code)
                break
            extracted = scratch / member
            # lexists: a symlink whose target is not in scratch still counts.
            if not (code == 0 or is_borg_warning_exit_code(code)) or not (
                os.path.lexists(extracted)
            ):
                logger.warning("Side-by-side extract failed", member=member, code=code)
                continue
            try:
                target = _move_no_replace(extracted, wanted)
            except OSError as exc:
                # No hard links here, say: the copy stays where Borg put it
                # rather than being thrown away with the scratch folder.
                logger.warning(
                    "Side-by-side copy kept in scratch", member=member, error=str(exc)
                )
                target, scratch = extracted, None
        except OSError as exc:
            logger.warning("Side-by-side restore failed", member=member, error=str(exc))
            continue
        finally:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
        original = _host_path(container, host_root)
        shown = _host_path(target, host_root)
        chowns: list[str] = []
        owners_unknown = stopped = False
        if owners is not None:
            try:
                chowns = chown_commands(await owners(member), destination, host_root)
            except RestoreStopped:
                # Cancelled during the lookup: keep this copy, start no more.
                owners_unknown = stopped = True
            except Exception as exc:  # the copy is still worth offering
                owners_unknown = True
                logger.warning(
                    "Side-by-side owners unknown", member=member, error=str(exc)
                )
        restored.append(
            {
                "original": original,
                "restored": shown,
                "command": _copy_back(
                    target,
                    shown,
                    original,
                    not container.parent.exists(),
                    tuple(chowns),
                ),
                # The job card then says to check owners by hand.
                "owners_unknown": owners_unknown,
            }
        )
        if stopped:
            logger.info("Side-by-side restore stopped", member=member)
            break
    return restored
