"""The retention comparison that follows a backup (`prune_compare`): its dry
runs check out no connection on the event loop, and hold none while Borg
runs.

Laid out as `tests/utils/off_loop.py` describes: the test holds the
connections and gives them back itself."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.orm import Session

import app.services.operations.runner as runner_module
import app.services.prune_service as prune_v1
import app.services.v2.prune_service as prune_v2
from app.database.models import Archive, Operation, Repository, utc_now
from app.services.operations.enqueue import enqueue
from app.services.operations.executors.prune_compare import run_prune_compare
from app.services.operations.runner import OperationRunner
from tests.utils.off_loop import (
    KINDS,
    POOL_SIZE,
    Held,
    Process,
    a_while,
    databases,
    ended,
    until,
)


@pytest.fixture(params=KINDS)
def database(request, tmp_path, monkeypatch):
    for database in databases(request.param, tmp_path):
        for module in (prune_v1, prune_v2):
            monkeypatch.setattr(module, "SessionLocal", database.sessions)
        yield database


class Borg:
    """The dry runs' processes. Each exits at once unless the test holds
    them; a held one runs until the test ends it."""

    def __init__(self) -> None:
        self.processes = []
        self.held = False

    def start(self, *command, **kwargs) -> Process:
        process = Process()
        self.processes.append(process)
        if not self.held:
            process.exits(0)
        return process

    def let_go(self) -> None:
        self.held = False
        for process in self.processes:
            process.exits(0)


@pytest.fixture
def borg(database, tmp_path, monkeypatch) -> Borg:
    borg = Borg()
    monkeypatch.setattr("app.config.settings.data_dir", str(tmp_path))
    monkeypatch.setattr(runner_module, "_report_failed_operation", lambda *a: None)
    for module in (prune_v1, prune_v2):
        settings = MagicMock()
        settings.data_dir = str(tmp_path)
        monkeypatch.setattr(module, "settings", settings)
        monkeypatch.setattr(
            module, "build_repository_borg_env", lambda *a, **k: ({}, None)
        )
        monkeypatch.setattr(
            module.asyncio,
            "create_subprocess_exec",
            AsyncMock(side_effect=borg.start),
        )
    # Borg 2's binary is looked up in a session of its own
    monkeypatch.setattr("app.database.database.SessionLocal", database.sessions)
    monkeypatch.setattr(prune_v2, "ensure_borg2_repository_url", lambda path: None)
    return borg


def _comparison(database, tmp_path, borg_version) -> int:
    """A `prune_compare` row as the tick's claim leaves it, for a repository
    with three archives and no policy of its own: three dry runs, one per
    preset."""
    with Session(database.side) as seed:
        repository = Repository(
            name="prune-compare-off-loop",
            path=str(tmp_path / "repository"),
            encryption="none",
            compression="lz4",
            borg_version=borg_version,
        )
        seed.add(repository)
        seed.flush()
        now = utc_now()
        for day in range(3):
            seed.add(
                Archive(
                    repository_id=repository.id,
                    borg_id=f"{day:064x}",
                    name=f"archive-{day}",
                    series="archive",
                    start=now - timedelta(days=day),
                    first_seen_at=now,
                )
            )
        operation = enqueue(seed, "prune_compare", repository_id=repository.id)
        operation.status = "running"
        operation.started_at = utc_now()
        seed.commit()
        return operation.id


def _start(database, operation_id) -> asyncio.Task:
    runner = OperationRunner(
        session_factory=database.sessions,
        registry={"prune_compare": run_prune_compare},
    )
    task = asyncio.create_task(runner.run_operation(operation_id))
    runner.running_tasks[operation_id] = task
    return task


def _dry_runs(database, operation_id) -> list:
    with Session(database.side) as check:
        return [
            (row.kind, row.status, (row.params or {}).get("dry_run"))
            for row in check.query(Operation).filter(Operation.id != operation_id)
        ]


async def _take_every_free_connection(database) -> Held:
    # taken in a thread: what holds one now may need the loop to give it back
    def take():
        free = POOL_SIZE - database.engine.pool.checkedout()
        return [database.engine.connect() for _ in range(free)]

    taken = await asyncio.to_thread(take)
    return Held(lambda: [connection.close() for connection in taken])


@pytest.mark.unit
@pytest.mark.parametrize("borg_version", [1, 2])
async def test_the_comparison_checks_out_no_connection_on_the_loop(
    database, borg, tmp_path, borg_version
):
    operation_id = _comparison(database, tmp_path, borg_version)
    database.statements.watch_from_the_loop()
    await ended(_start(database, operation_id), "the comparison ends")
    database.statements.stop_watching()

    assert database.statements.checkouts_on_loop == 0
    with Session(database.side) as check:
        row = check.get(Operation, operation_id)
        assert row.status == "completed"
        assert row.result == {"candidates": 4}
    assert _dry_runs(database, operation_id) == [("prune", "completed", True)] * 3


@pytest.mark.unit
@pytest.mark.parametrize("borg_version", [1, 2])
async def test_no_connection_is_held_while_a_dry_run_runs(
    database, borg, tmp_path, borg_version
):
    operation_id = _comparison(database, tmp_path, borg_version)
    borg.held = True
    task = _start(database, operation_id)
    try:
        await until(lambda: borg.processes or task.done(), "the dry run's Borg runs")
        assert not task.done()
        assert database.engine.pool.checkedout() == 0
    finally:
        borg.let_go()
    await ended(task, "the comparison ends")


@pytest.mark.unit
@pytest.mark.parametrize("borg_version", [1, 2])
async def test_the_loop_runs_while_a_dry_run_waits_for_a_connection(
    database, borg, tmp_path, borg_version
):
    """The reads after Borg wait for the pool in a thread (the stall seen
    with the pool exhausted after a backup)."""
    operation_id = _comparison(database, tmp_path, borg_version)
    borg.held = True
    task = _start(database, operation_id)
    try:
        await until(lambda: borg.processes or task.done(), "the dry run's Borg runs")
        assert not task.done()
        held = await _take_every_free_connection(database)
        try:
            borg.processes[0].exits(0)
            await a_while()
            assert held.still_held()
            assert not task.done()
        finally:
            held.release()
    finally:
        # the next dry runs exit at once
        borg.let_go()
    await ended(task, "the comparison ends")
    assert _dry_runs(database, operation_id) == [("prune", "completed", True)] * 3
