"""Sends backend analytics events to Borg UI's ingest (`t.borgui.com/e`).

The one choke point for every event the server sends: error reports
(`error_reporter.py`) and MCP usage events (`app/mcp/usage.py`). It owns the
consent check, the queue and the single daemon thread that posts.

Nothing here may raise into a caller or block it: `send` only builds the
envelope and enqueues it; the database read and the HTTP post happen on the
worker thread. `settings.error_reporting_enabled` is the switch for every
backend event, not only error reports (off outside production and in CI).
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Optional

import requests

from app.config import get_runtime_app_version, settings
from app.database.database import SessionLocal
from app.database.models import LicensingState, User

ENDPOINT = "https://t.borgui.com/e"
CONSENT_TTL = 60.0

_SESSION_KEY = uuid.uuid4().hex

_lock = threading.Lock()
_sent_by_name: dict[str, deque[float]] = {}


def _now() -> float:
    return time.monotonic()


def _within_cap(name: str, hourly_cap: Optional[int]) -> bool:
    if hourly_cap is None:
        return True
    with _lock:
        now = _now()
        times = _sent_by_name.setdefault(name, deque())
        while times and now - times[0] >= 3600:
            times.popleft()
        if len(times) >= hourly_cap:
            return False
        times.append(now)
        return True


# -- consent, instance key and plan --------------------------------------------

_consent_cache: Optional[tuple[float, bool, Optional[str], Optional[str]]] = None
# bumped on every invalidation: a read that started before one must not
# cache what it saw. The lock never covers the database read, so the
# preferences request that invalidates never waits on the sender.
_consent_generation = 0
_consent_lock = threading.Lock()


def invalidate_consent_cache() -> None:
    """An analytics preference changed: the next event reads it again."""
    global _consent_cache, _consent_generation
    with _consent_lock:
        _consent_cache = None
        _consent_generation += 1


def _plan(state: LicensingState) -> str:
    # Read only, unlike licensing_service.get_effective_plan_value, which
    # creates the row and commits.
    expires_at = state.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if state.status != "active" or (
        expires_at is not None and expires_at <= datetime.now(timezone.utc)
    ):
        return "community"
    return state.plan or "community"


def _consent() -> tuple[bool, Optional[str], Optional[str]]:
    """(allowed, instance_key, plan). An unreadable database is not a no."""
    global _consent_cache
    now = time.monotonic()
    with _consent_lock:
        if _consent_cache is not None and _consent_cache[0] > now:
            return _consent_cache[1], _consent_cache[2], _consent_cache[3]
        generation = _consent_generation
    allowed, key, plan = True, None, None
    read_ok = False
    try:
        db = SessionLocal()
        try:
            said_no = (
                db.query(User.id).filter(User.analytics_enabled.is_(False)).first()
            )
            allowed = said_no is None
            # read only: never create the licensing row from here
            state = db.query(LicensingState).first()
            if state is not None:
                if state.instance_id:
                    key = hashlib.sha256(state.instance_id.encode()).hexdigest()
                plan = _plan(state)
            else:
                plan = "community"
        finally:
            db.close()
        read_ok = True
    except Exception:
        pass
    # Only a real answer is cached: after a failed read, the next post asks
    # again, so an opt-out applies as soon as the database is back.
    with _consent_lock:
        if read_ok and generation == _consent_generation:
            _consent_cache = (now + CONSENT_TTL, allowed, key, plan)
    return allowed, key, plan


# -- sending -------------------------------------------------------------------

_queue: "queue.Queue[Optional[dict]]" = queue.Queue(maxsize=100)
_worker: Optional[threading.Thread] = None


def _drain(q: "queue.Queue[Optional[dict]]") -> None:
    while True:
        event = q.get()
        try:
            if event is None:
                return
            _post(event)
        except Exception:
            pass
        finally:
            q.task_done()


def _post(event: dict) -> None:
    allowed, key, plan = _consent()
    if not allowed:
        return
    if key:
        event["instance_key"] = key
    if plan:
        event["plan"] = plan
    requests.post(
        ENDPOINT,
        data=json.dumps({"events": [event]}),
        headers={
            "Content-Type": "text/plain",
            "User-Agent": f"borg-ui-backend/{get_runtime_app_version()}",
        },
        timeout=3,
    )


def _enqueue(event: dict) -> None:
    global _worker
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(
                target=_drain, args=(_queue,), name="analytics-sender", daemon=True
            )
            _worker.start()
    try:
        _queue.put_nowait(event)
    except queue.Full:
        pass


def send(name: str, props: dict, *, hourly_cap: Optional[int] = None) -> None:
    """Queue one app event. With `hourly_cap`, at most that many events of
    this name are queued per rolling hour. The cap is charged on admission so
    a busy name cannot fill the shared queue. It does not cap posts per
    rolling hour: delivery lags while the worker drains the queue."""
    try:
        if not settings.error_reporting_enabled:
            return
        if not _within_cap(name, hourly_cap):
            return
        _enqueue(
            {
                "event_id": str(uuid.uuid4()),
                "occurred_at": datetime.now(timezone.utc).isoformat(),
                "source": "app",
                "name": name,
                "session_key": _SESSION_KEY,
                "app_version": get_runtime_app_version()[:32],
                "props": props,
            }
        )
    except Exception:
        pass


def flush(timeout: float = 3.0) -> None:
    """Wait until queued events are sent, or `timeout` seconds pass."""
    try:
        deadline = time.monotonic() + timeout
        with _queue.all_tasks_done:
            while _queue.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                _queue.all_tasks_done.wait(remaining)
    except Exception:
        pass


def _reset_for_tests() -> None:
    """Clears caps, the consent cache and the queue (tests only).

    A worker stuck in a slow post keeps the old queue, emptied, and exits after
    it, so nothing it held reaches a later test.
    """
    global _queue, _worker, _consent_cache
    with _lock:
        _sent_by_name.clear()
        _consent_cache = None
        old, _queue, _worker = _queue, queue.Queue(maxsize=100), None
    while True:
        try:
            old.get_nowait()
            old.task_done()
        except queue.Empty:
            break
    try:
        old.put_nowait(None)
    except queue.Full:
        pass
