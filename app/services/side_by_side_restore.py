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

from app.database.models import BackupPlan, BackupPlanRepository, Repository

# Borg 1: "<path>: <syscall>: [Errno 13] Permission denied: '<name>'"
DENIED = re.compile(r"^(?P<path>.+?): [\w.]+: \[Errno 13\] Permission denied")
FALLBACK_DIR = "var/backups/borg-ui-restored"

logger = structlog.get_logger()

Extract = Callable[[str, Path], Awaitable[int]]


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
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}-{n}")
    return candidate


def _target(container: Path, host_rel: Path, fallback_root: Path, today: date) -> Path:
    day = today.isoformat()
    if os.access(container.parent, os.W_OK):
        return _free(container.with_name(f"{container.name}.restored-{day}"))
    return _free(fallback_root / day / host_rel)


def _host_path(path: Path, host_root: Optional[Path]) -> str:
    if host_root is not None:
        try:
            return "/" + str(path.relative_to(host_root))
        except ValueError:
            pass
    return str(path)


async def restore_side_by_side(
    denied: list[str],
    *,
    destination: Path,
    host_root: Optional[Path],
    fallback_root: Path,
    today: date,
    extract: Extract,
) -> list[dict]:
    """Extract each denied subtree beside its original. Returns one entry per
    subtree that made it, with the host paths and the command to put it back."""
    restored: list[dict] = []
    for member in collapse(denied):
        container = destination / member
        host_rel = Path(_host_path(container, host_root).lstrip("/"))
        target = _target(container, host_rel, fallback_root, today)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Same filesystem as the target, so the move is a rename.
            scratch = Path(
                tempfile.mkdtemp(prefix=".borg-ui-restore-", dir=target.parent)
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
            if code not in (0, 1) or not os.path.lexists(extracted):
                logger.warning("Side-by-side extract failed", member=member, code=code)
                continue
            extracted.rename(target)
        except OSError as exc:
            logger.warning("Side-by-side restore failed", member=member, error=str(exc))
            continue
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        original = _host_path(container, host_root)
        shown = _host_path(target, host_root)
        # A symlink to a folder is put back as the link, not its contents.
        if target.is_dir() and not target.is_symlink():
            source, dest = f"{shown}/.", f"{original}/"
        else:
            source, dest = shown, original
        command = f"sudo cp -a {shlex.quote(source)} {shlex.quote(dest)}"
        restored.append({"original": original, "restored": shown, "command": command})
    return restored
