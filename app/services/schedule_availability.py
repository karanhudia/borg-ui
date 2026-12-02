"""Availability gates shared by availability-triggered backup schedules.

The gate is deliberately side-effect free: an unavailable source is a neutral
skip, never a failed backup job or notification-worthy scheduler exception.
"""

from __future__ import annotations

import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Iterable
from sqlalchemy.orm import Session

from app.database.database import run_transaction_off_loop
from app.database.models import Repository, SSHConnection
from app.services.agent_connection_manager import agent_connection_manager
from app.utils.source_locations import decode_source_locations

DEFAULT_AVAILABILITY_CHECK_INTERVAL_MINUTES = 30
MIN_AVAILABILITY_CHECK_INTERVAL_MINUTES = 1
MAX_MIN_SUCCESS_INTERVAL_MINUTES = 365 * 24 * 60
MAX_AVAILABILITY_CHECK_INTERVAL_MINUTES = MAX_MIN_SUCCESS_INTERVAL_MINUTES


@dataclass(frozen=True)
class AvailabilityDecision:
    available: bool
    reason: str | None = None
    # The sources the decision is about, as `repository_probe_targets` and
    # `location_probe_targets` give them: a start compares them with the
    # sources it would use by then, which may have changed during the probe.
    targets: tuple = ()


def validate_availability_intervals(
    check_minutes: int, min_success_minutes: int
) -> None:
    if (
        not MIN_AVAILABILITY_CHECK_INTERVAL_MINUTES
        <= check_minutes
        <= MAX_AVAILABILITY_CHECK_INTERVAL_MINUTES
    ):
        raise ValueError(
            "availability_check_interval_minutes must be between 1 and 525600"
        )
    if not 0 <= min_success_minutes <= MAX_MIN_SUCCESS_INTERVAL_MINUTES:
        raise ValueError("min_success_interval_minutes must be between 0 and 525600")


@dataclass(frozen=True)
class SSHAddress:
    """Where an SSH source listens, read from its connection before the
    probe: the probe holds no database session."""

    host: str | None
    port: int | None


def _ssh_reachable(connection: SSHAddress) -> bool:
    if not connection.host:
        return False
    try:
        with socket.create_connection(
            (connection.host, connection.port or 22), timeout=3
        ):
            return True
    except OSError:
        return False


# A probe is ("agent", agent machine id, reason) or ("ssh", address, reason),
# with the reason it gives when the source is unavailable. The connections are
# read in a thread, and the read ends before any probe runs: an SSH probe
# takes seconds, and the session would hold its pooled connection meanwhile.


# The rows are read with `populate_existing`: a caller comparing the targets
# within a transaction that loaded them before (under a lock it took since)
# must see what is committed now, not what its session loaded.


def _ssh_address(db: Session, connection_id) -> SSHAddress | None:
    connection = (
        db.get(SSHConnection, int(connection_id), populate_existing=True)
        if connection_id
        else None
    )
    if connection is None:
        return None
    # Connections that differ only in naming the default port are one address.
    return SSHAddress(connection.host, connection.port or 22)


def _source_connection_ids(repository: Repository) -> list:
    """The SSH connections of the repository's sources, each once: those of
    its grouped source locations when it has any, else its one source
    connection. A repository with several locations names no single source
    connection. Locations that cannot be read leave the one connection: the
    backup reports them."""
    try:
        locations = (
            decode_source_locations(repository.source_locations)
            if repository.source_locations
            else []
        )
    except (AttributeError, TypeError, ValueError):
        locations = []
    if locations:
        connection_ids = [
            location.get("source_ssh_connection_id")
            for location in locations
            if location.get("source_type") == "remote"
        ]
    else:
        connection_ids = [repository.source_ssh_connection_id]
    return list(dict.fromkeys(i for i in connection_ids if i is not None))


def _repository_probes(db: Session, repository_ids: list[int]) -> list[tuple]:
    probes = []
    for repository_id in repository_ids:
        repository = db.get(Repository, repository_id, populate_existing=True)
        if repository is None:
            continue  # deleted since it was selected: nothing to probe
        if repository.agent_machine_id is not None:
            probes.append(
                (
                    "agent",
                    repository.agent_machine_id,
                    f"managed agent unavailable for {repository.name}",
                )
            )
            continue
        for connection_id in _source_connection_ids(repository):
            probes.append(
                (
                    "ssh",
                    _ssh_address(db, connection_id),
                    f"SSH source unavailable for {repository.name}",
                )
            )
    return probes


def _location_probes(db: Session, locations: list[dict]) -> list[tuple]:
    probes = []
    for location in locations:
        source_type = location.get("source_type", "local")
        if source_type == "agent":
            probes.append(
                ("agent", location.get("agent_machine_id"), "managed agent unavailable")
            )
        elif source_type == "remote":
            probes.append(
                (
                    "ssh",
                    _ssh_address(db, location.get("source_ssh_connection_id")),
                    "SSH source unavailable",
                )
            )
    return probes


def _targets(probes: list[tuple]) -> tuple:
    return tuple((kind, target) for kind, target, _reason in probes)


def repository_probe_targets(db: Session, repository_ids: Iterable[int]) -> tuple:
    """What `repositories_available` probes for these repositories, read now
    in the caller's transaction."""
    return _targets(_repository_probes(db, list(repository_ids)))


def _with_fallback(
    locations: Iterable[dict],
    fallback_source_type: str,
    fallback_ssh_connection_id: int | None,
) -> list[dict]:
    locations = list(locations)
    if locations:
        return locations
    return [
        {
            "source_type": fallback_source_type,
            "source_ssh_connection_id": fallback_ssh_connection_id,
        }
    ]


def location_probe_targets(
    db: Session,
    locations: Iterable[dict],
    *,
    fallback_source_type: str = "local",
    fallback_ssh_connection_id: int | None = None,
) -> tuple:
    """What `source_locations_available` probes for these locations, read
    now in the caller's transaction."""
    return _targets(
        _location_probes(
            db,
            _with_fallback(locations, fallback_source_type, fallback_ssh_connection_id),
        )
    )


# The scheduler pass waits for a decision. One probe after the other, a
# schedule with several SSH sources would hold it for a connect timeout each.
# The probes have threads of their own: one that a decision no longer waits
# for keeps its thread until its connection attempt ends.
_SSH_PROBE_THREADS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ssh-probe")


def _known_unavailable(kind: str, target) -> bool:
    """Unavailable without a connection attempt."""
    return target is None or (
        kind == "agent" and not agent_connection_manager.is_connected(int(target))
    )


async def _probes_available(probes: list[tuple]) -> AvailabilityDecision:
    """The first unavailable source decides, in the order given and as it is
    when its turn comes, and the decision does not wait for the sources
    after it. The SSH sources are probed several at a time, an address once.
    None is probed behind a source that is unavailable without a connection
    attempt, unless that one has become available by its turn."""
    targets = _targets(probes)
    under_way: dict = {}
    try:
        start = 0
        while start < len(probes):
            stop = next(
                (
                    index
                    for index in range(start, len(probes))
                    if _known_unavailable(*probes[index][:2])
                ),
                len(probes),
            )
            if stop == start:
                return AvailabilityDecision(False, probes[start][2], targets)
            for kind, target, _reason in probes[start:stop]:
                if kind == "ssh" and target not in under_way:
                    under_way[target] = _SSH_PROBE_THREADS.submit(
                        _ssh_reachable, target
                    )
            for kind, target, reason in probes[start:stop]:
                if _known_unavailable(kind, target) or (
                    kind == "ssh" and not await asyncio.wrap_future(under_way[target])
                ):
                    return AvailabilityDecision(False, reason, targets)
            start = stop
        return AvailabilityDecision(True, targets=targets)
    finally:
        # A probe not begun is not made; one under way ends with its thread.
        for probe in under_way.values():
            probe.cancel()


async def repositories_available(
    db: Session, repository_ids: Iterable[int]
) -> AvailabilityDecision:
    """Require every selected source to be available; local sources are
    available. The repositories are read by id, in the probe's own step: a
    row read in an earlier transaction may be gone by now."""
    probes = await run_transaction_off_loop(
        db, _repository_probes, db, list(repository_ids)
    )
    return await _probes_available(probes)


async def source_locations_available(
    db: Session,
    locations: Iterable[dict],
    *,
    fallback_source_type: str = "local",
    fallback_ssh_connection_id: int | None = None,
) -> AvailabilityDecision:
    """Check plan source locations, falling back to the plan's legacy source fields."""
    locations = _with_fallback(
        locations, fallback_source_type, fallback_ssh_connection_id
    )
    probes = await run_transaction_off_loop(db, _location_probes, db, locations)
    return await _probes_available(probes)
