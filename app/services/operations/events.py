"""Server-sent events for operations (spec section 9.4)."""

from datetime import datetime
from typing import Optional

import structlog
from sqlalchemy.orm import Session

from app.api.events import event_manager
from app.core.security import check_repo_access
from app.database.models import Operation, Repository, User
from app.services.operations.models import serialize_operation
from app.utils.datetime_utils import serialize_datetime

logger = structlog.get_logger()


def _jsonable(data: dict) -> dict:
    return {
        key: serialize_datetime(value) if isinstance(value, datetime) else value
        for key, value in data.items()
    }


# An `operation.updated` event ready to send: its payload and the users it
# goes to, None for every connection.
PreparedUpdate = tuple[dict, Optional[list]]


def prepare_operation_updated(op: Operation, db: Session) -> PreparedUpdate:
    """What `broadcast_operation_updated` would send for `op` and to whom,
    read now: a caller in a thread turn sends it from the event loop
    afterwards (`send_operation_updated`), which then needs no query there.
    The recipients are the users connected and permitted at this moment."""
    repository = None
    if op.repository_id is not None:
        repository = db.get(Repository, op.repository_id)
    data = _jsonable(
        serialize_operation(
            op,
            repository_name=repository.name if repository is not None else None,
            repository_path=repository.path if repository is not None else None,
        )
    )
    if op.repository_id is None:
        return data, None
    recipients = []
    try:
        for user_id in list(event_manager.connections.keys()) if repository else ():
            try:
                uid = int(user_id)
            except (TypeError, ValueError):
                continue
            user = db.get(User, uid)
            if user is None:
                continue
            try:
                check_repo_access(db, user, repository, "viewer")
            except Exception:
                continue
            recipients.append(user_id)
    except Exception as exc:
        # as a failed broadcast: the event is lost, not the caller's work
        logger.warning(
            "Failed to broadcast operation.updated",
            operation_id=op.id,
            error=str(exc),
        )
        return data, []
    return data, recipients


async def send_operation_updated(prepared: PreparedUpdate, operation_id: int) -> None:
    data, recipients = prepared
    try:
        if recipients is None:
            await event_manager.broadcast_event("operation.updated", data)
            return
        for user_id in recipients:
            await event_manager.broadcast_event(
                "operation.updated", data, user_id=user_id
            )
    except Exception as exc:
        logger.warning(
            "Failed to broadcast operation.updated",
            operation_id=operation_id,
            error=str(exc),
        )


async def _broadcast_scoped(
    event_type: str, data: dict, db: Optional[Session], repository_id: Optional[int]
) -> None:
    """Deliver to every connection when the row has no repository (system
    kinds), otherwise only to users with viewer access to that repository."""
    if db is None or repository_id is None:
        await event_manager.broadcast_event(event_type, data)
        return
    repository = db.get(Repository, repository_id)
    if repository is None:
        return
    for user_id in list(event_manager.connections.keys()):
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            continue
        user = db.get(User, uid)
        if user is None:
            continue
        try:
            check_repo_access(db, user, repository, "viewer")
        except Exception:
            continue
        await event_manager.broadcast_event(event_type, data, user_id=user_id)


async def broadcast_operation_updated(
    op: Operation, db: Optional[Session] = None
) -> None:
    repository_name = None
    repository_path = None
    if db is not None and op.repository_id is not None:
        repository = db.get(Repository, op.repository_id)
        if repository is not None:
            repository_name = repository.name
            repository_path = repository.path
    data = _jsonable(
        serialize_operation(
            op, repository_name=repository_name, repository_path=repository_path
        )
    )
    try:
        await _broadcast_scoped("operation.updated", data, db, op.repository_id)
    except Exception as exc:
        logger.warning(
            "Failed to broadcast operation.updated",
            operation_id=op.id,
            error=str(exc),
        )


async def broadcast_operation_progress(
    op: Operation, db: Optional[Session] = None
) -> None:
    data = {
        "id": op.id,
        "progress_percent": op.progress_percent,
        "progress_current": op.progress_current,
        "progress_total": op.progress_total,
        "progress_message": op.progress_message,
    }
    try:
        await _broadcast_scoped("operation.progress", data, db, op.repository_id)
    except Exception as exc:
        logger.warning(
            "Failed to broadcast operation.progress",
            operation_id=op.id,
            error=str(exc),
        )
