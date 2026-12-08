"""The runner's session while a server-side Borg job runs: it holds no pooled
connection, its reads and writes wait in threads, and a cancel that arrives
while the job finishes is refused (`OperationRunner.run_operation`).

Laid out as `tests/utils/off_loop.py` describes: the test holds the lock,
the rows or the connections and gives them back itself."""

import asyncio
import threading

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

import app.services.operations.runner as runner_module
from app.core.borg_router import BorgRouter
from app.database.models import Operation, Repository, RepositoryScript, User, utc_now
from app.services.operations import events as operation_events
from app.services.operations.enqueue import enqueue
from app.services.operations.executors import backup as backup_executor
from app.services.operations.executors import maintenance as maintenance_executor
from app.services.operations.executors import restore as restore_executor
from app.services.operations.runner import OperationRunner, Outcome
from app.services.restore_hooks import RestoreHookResult
from tests.utils.off_loop import (
    DEADLINE_SECONDS,
    KINDS,
    a_while,
    databases,
    ended,
    until,
)
from tests.utils.operations import seed_job_operation

BUSY = HTTPException(
    status_code=409, detail={"key": "backend.errors.jobs.repositoryOperationActive"}
)


@pytest.fixture(params=KINDS)
def database(request, tmp_path):
    yield from databases(request.param, tmp_path)


@pytest.fixture(autouse=True)
def quiet(monkeypatch, tmp_path):
    monkeypatch.setattr("app.config.settings.data_dir", str(tmp_path))
    monkeypatch.setattr(runner_module, "_report_failed_operation", lambda *args: None)


def _repository(seed, tmp_path, *, borg_version=1, on_agent=False) -> int:
    repository = Repository(
        name="runner-off-loop",
        path=str(tmp_path / "repository"),
        encryption="none",
        compression="lz4",
        borg_version=borg_version,
    )
    if on_agent:
        repository.executor_type = "agent"
        repository.execution_target = "agent"
    seed.add(repository)
    seed.flush()
    return repository.id


def _running(database, tmp_path, kind="check", *, params=None, **repository) -> int:
    """A row as the tick's claim leaves it."""
    with Session(database.side) as seed:
        operation = enqueue(
            seed,
            kind,
            repository_id=_repository(seed, tmp_path, **repository),
            params=params,
        )
        operation.status = "running"
        operation.started_at = utc_now()
        seed.commit()
        return operation.id


def _running_job(database, tmp_path, kind, **repository) -> int:
    """A running backup or restore, with its details row."""
    with Session(database.side) as seed:
        values = dict(
            repository_id=_repository(seed, tmp_path, **repository),
            status="running",
            started_at=utc_now(),
        )
        if kind == "backup":
            values["params"] = {
                "executor": "agent" if repository.get("on_agent") else "server",
                "archive_name": "archive",
                "skip_hooks": True,
            }
        else:
            values.update(
                params={"paths": []},
                archive="archive",
                destination=str(tmp_path / "restored"),
                destination_type="local",
                repository_type="local",
            )
        return seed_job_operation(seed, kind, **values).id


def _runner(database, monkeypatch, tmp_path, executor, *, kind="check", ends_reads):
    """A runner whose registry has `executor` for `kind`. `ends_reads` says
    whether it is one that ends its reads in threads, as the shells of the
    server-side Borg jobs are."""
    if ends_reads:
        executor.ends_its_reads = True
    return OperationRunner(session_factory=database.sessions, registry={kind: executor})


def _start(runner, operation_id) -> asyncio.Task:
    task = asyncio.create_task(runner.run_operation(operation_id))
    runner.running_tasks[operation_id] = task
    return task


def _row(database, operation_id) -> Operation:
    with Session(database.side) as check:
        return check.get(Operation, operation_id)


def _waiting():
    """An executor that runs until the test lets it go, and its two events."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def executor(ctx):
        started.set()
        await release.wait()
        return Outcome(status="completed")

    return executor, started, release


async def _write_waits(database, task, held) -> None:
    """The task's write is under way in a thread and waits for what the
    test holds. With the write on the loop the timer has given it back."""
    await until(
        lambda: database.statements.writes_under_way() or task.done(),
        "the write waits",
    )
    await a_while()
    assert held.still_held()
    assert not task.done()


# -- the runner ---------------------------------------------------------------


@pytest.mark.unit
async def test_the_runner_holds_no_connection_while_its_executor_runs(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    database.statements.watch_from_the_loop()
    task = _start(runner, operation_id)
    try:
        await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
        assert database.engine.pool.checkedout() == 0
    finally:
        release.set()
    await ended(task, "the operation ends")

    assert database.statements.stop_watching() == []
    assert database.statements.checkouts_on_loop == 0
    assert _row(database, operation_id).status == "completed"


@pytest.mark.unit
async def test_the_loop_runs_while_the_first_read_waits_for_a_connection(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    release.set()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    held = await database.hold_every_connection()
    try:
        task = _start(runner, operation_id)
        await a_while()
        assert held.still_held()
        assert not started.is_set()
    finally:
        held.release()
    await ended(task, "the operation ends")
    assert started.is_set()


@pytest.mark.unit
async def test_another_kind_gets_its_connection_without_a_checkout_on_the_loop(
    database, monkeypatch, tmp_path
):
    """An executor that queries through `ctx.db` on the loop finds the
    connection there, as it did when the runner's first read left it."""
    operation_id = _running(database, tmp_path, kind="stats")
    held_by_the_job = []

    async def executor(ctx):
        assert ctx.db.get(Repository, ctx.repository_id) is not None
        held_by_the_job.append(database.engine.pool.checkedout())
        return Outcome(status="failed", error_message="test verdict")

    runner = _runner(
        database, monkeypatch, tmp_path, executor, kind="stats", ends_reads=False
    )
    database.statements.watch_from_the_loop()
    await ended(_start(runner, operation_id), "the operation ends")

    assert database.statements.checkouts_on_loop == 0
    assert held_by_the_job == [1]
    assert _row(database, operation_id).status == "failed"


@pytest.mark.unit
async def test_the_loop_runs_while_the_terminal_write_waits(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    held = database.hold_writes(operation_id)
    try:
        release.set()
        await _write_waits(database, task, held)
    finally:
        held.release()
    await ended(task, "the operation ends")
    assert _row(database, operation_id).status == "completed"


@pytest.mark.unit
async def test_a_terminal_write_that_gets_no_connection_is_kept_for_the_tick(
    database, monkeypatch, tmp_path
):
    """With the pool exhausted the write waits in its thread for the pool's
    timeout, fails, and the outcome goes the way of any failed terminal
    write."""
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    held = await database.hold_every_connection()
    monkeypatch.setattr(database.engine.pool, "_timeout", 0.2)
    try:
        release.set()
        with pytest.raises(PoolTimeoutError):
            await ended(task, "the terminal write gives up")
        assert held.still_held()
    finally:
        held.release()

    assert runner.unrecorded_outcomes[operation_id].status == "completed"
    assert _row(database, operation_id).status == "running"
    with database.sessions() as db:
        assert await runner.record_unrecorded_outcomes(db) == 1
    assert _row(database, operation_id).status == "completed"


@pytest.mark.unit
async def test_a_task_cancelled_during_the_terminal_write_waits_for_it(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path, kind="compact")
    executor, started, release = _waiting()
    runner = _runner(
        database, monkeypatch, tmp_path, executor, kind="compact", ends_reads=True
    )
    runner._registry["stats"] = executor
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    held = database.hold_writes(operation_id)
    try:
        release.set()
        await _write_waits(database, task, held)
        task.cancel()
        await a_while()
        assert held.still_held()
        assert not task.done()
    finally:
        held.release()
    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the operation ends")

    assert runner.unrecorded_outcomes == {}
    with Session(database.side) as check:
        assert check.get(Operation, operation_id).status == "completed"
        chain = check.query(Operation).filter(Operation.depends_on_id == operation_id)
        assert [(row.kind, row.status) for row in chain] == [("stats", "queued")]


@pytest.mark.unit
async def test_a_cancel_before_the_last_look_wins(database, monkeypatch, tmp_path):
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    assert await runner.request_cancel(operation_id) is True
    release.set()
    await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "cancelled"
    assert runner.cancel_requested == set()


@pytest.mark.unit
async def test_a_cancel_during_the_terminal_write_is_refused(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    held = database.hold_writes(operation_id)
    try:
        release.set()
        await _write_waits(database, task, held)
        assert await runner.request_cancel(operation_id) is False
        assert held.still_held()
    finally:
        held.release()
    await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "completed"
    # the next run of the id is not finishing
    assert runner.finishing == set()


@pytest.mark.unit
async def test_a_cancel_during_the_deferral_write_is_refused_and_the_next_one_takes_the_queued_row(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)

    async def busy(ctx):
        raise BUSY

    runner = _runner(database, monkeypatch, tmp_path, busy, ends_reads=True)
    held = database.hold_writes(operation_id)
    try:
        task = _start(runner, operation_id)
        await _write_waits(database, task, held)
        assert await runner.request_cancel(operation_id) is False
        assert held.still_held()
    finally:
        held.release()
    await ended(task, "the operation is deferred")

    assert _row(database, operation_id).status == "queued"
    assert runner.unrecorded_outcomes == {}
    assert await runner.request_cancel(operation_id) is True
    assert _row(database, operation_id).status == "cancelled"


@pytest.mark.unit
async def test_a_cancel_during_the_write_of_a_cancelled_task_is_refused(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    held = database.hold_writes(operation_id)
    try:
        task.cancel()
        await _write_waits(database, task, held)
        assert await runner.request_cancel(operation_id) is False
        assert held.still_held()
    finally:
        held.release()
    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "cancelled"
    assert runner.unrecorded_outcomes == {}


@pytest.mark.unit
async def test_the_event_is_sent_without_a_query_on_the_loop(
    database, monkeypatch, tmp_path
):
    """Who may see the repository is read in the terminal write's turn."""
    operation_id = _running(database, tmp_path)
    with Session(database.side) as seed:
        admin = User(username="admin", password_hash="x", role="admin")
        viewer = User(username="viewer", password_hash="x", role="viewer")
        seed.add_all((admin, viewer))
        seed.commit()
        admin_id, viewer_id = str(admin.id), str(viewer.id)

    class Manager:
        connections = {admin_id: object(), viewer_id: object(), "anonymous": object()}
        sent = []

        async def broadcast_event(self, event_type, data, user_id=None):
            self.sent.append((event_type, data["id"], data["status"], user_id))

    monkeypatch.setattr(operation_events, "event_manager", Manager())
    executor, started, release = _waiting()
    release.set()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    database.statements.watch_from_the_loop()
    await ended(_start(runner, operation_id), "the operation ends")

    assert database.statements.stop_watching() == []
    assert Manager.sent == [("operation.updated", operation_id, "completed", admin_id)]


# -- the executor shells --------------------------------------------------------


async def _borg_runs(database, task, started, release) -> None:
    """While the service runs the job holds no connection; then let it end."""
    try:
        await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
        assert database.engine.pool.checkedout() == 0
    finally:
        release.set()
    await ended(task, "the operation ends")
    assert database.statements.stop_watching() == []
    assert database.statements.checkouts_on_loop == 0


@pytest.mark.unit
@pytest.mark.parametrize("borg_version", [1, 2])
@pytest.mark.parametrize(
    "kind", ["check", "prune", "compact", "delete_archive", "restore_check"]
)
async def test_a_maintenance_job_holds_no_connection_while_borg_runs(
    database, monkeypatch, tmp_path, borg_version, kind
):
    from app.services.restore_check_service import restore_check_service

    operation_id = _running(
        database,
        tmp_path,
        kind=kind,
        params={"archive_name": "archive"} if kind == "delete_archive" else None,
        borg_version=borg_version,
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def service(*args, **kwargs):
        started.set()
        await release.wait()

    if kind == "restore_check":
        monkeypatch.setattr(restore_check_service, "execute_restore_check", service)
    else:
        monkeypatch.setattr(BorgRouter, kind, service)
    runner = OperationRunner(session_factory=database.sessions)
    database.statements.watch_from_the_loop()
    await _borg_runs(database, _start(runner, operation_id), started, release)

    row = _row(database, operation_id)
    assert (row.status, row.error_message) == ("failed", "service returned no result")
    assert row.started_at is not None


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["backup", "restore"])
async def test_a_backup_or_restore_holds_no_connection_while_borg_runs(
    database, monkeypatch, tmp_path, kind
):
    from app.services.backup_service import backup_service
    from app.services.restore_service import restore_service

    operation_id = _running_job(database, tmp_path, kind)
    started = asyncio.Event()
    release = asyncio.Event()

    async def service(*args, **kwargs):
        started.set()
        await release.wait()

    async def no_hooks(*args, **kwargs):
        return RestoreHookResult()

    monkeypatch.setattr(backup_service, "execute_backup", service)
    monkeypatch.setattr(restore_service, "execute_restore", service)
    monkeypatch.setattr(restore_executor, "run_restore_hooks", no_hooks)
    runner = OperationRunner(session_factory=database.sessions)
    database.statements.watch_from_the_loop()
    await _borg_runs(database, _start(runner, operation_id), started, release)

    assert _row(database, operation_id).status == "failed"


@pytest.mark.unit
@pytest.mark.parametrize("path", ["agent_maintenance", "agent_backup", "restore_hooks"])
async def test_code_that_queries_on_the_loop_finds_its_connection_checked_out(
    database, monkeypatch, tmp_path, path
):
    """The agent paths and the restore hook service go on through `ctx.db`
    on the loop: the shell checks the connection out in a thread first."""
    from app.services.restore_service import restore_service

    sessions = []
    queried = []

    def query_on_the_loop(db) -> None:
        db.query(RepositoryScript).count()
        queried.append(database.engine.pool.checkedout())

    async def agent_check(router, job_id, **kwargs):
        query_on_the_loop(sessions[0])

    async def agent_backup(ctx, job, repository, params):
        query_on_the_loop(ctx.db)

    async def hooks(db, repository, hook_type, **kwargs):
        query_on_the_loop(db)
        return RestoreHookResult()

    async def no_service(*args, **kwargs):
        return None

    monkeypatch.setattr(BorgRouter, "check", agent_check)
    monkeypatch.setattr(backup_executor, "_run_agent_backup", agent_backup)
    monkeypatch.setattr(restore_executor, "run_restore_hooks", hooks)
    monkeypatch.setattr(restore_service, "execute_restore", no_service)
    if path == "agent_maintenance":
        operation_id = _running(database, tmp_path, on_agent=True)
    elif path == "agent_backup":
        operation_id = _running_job(database, tmp_path, "backup", on_agent=True)
    else:
        operation_id = _running_job(database, tmp_path, "restore")

    def sessions_seen(**options):
        sessions.append(database.sessions(**options))
        return sessions[-1]

    runner = OperationRunner(session_factory=sessions_seen)
    database.statements.watch_from_the_loop()
    await ended(_start(runner, operation_id), "the operation ends")

    assert database.statements.checkouts_on_loop == 0
    assert queried and set(queried) == {1}


@pytest.mark.unit
async def test_a_cancel_during_the_verdict_turn_is_refused(
    database, monkeypatch, tmp_path
):
    """The shell took its last look at the flag before the turn: the check
    the service completed stays completed. The service's commit is in before
    the runner's, which adds the result to it."""
    operation_id = _running(database, tmp_path)

    async def service(router, job_id, **kwargs):
        return None

    in_the_turn = threading.Event()
    go_on = threading.Event()
    verdict = maintenance_executor._verdict

    def verdict_when_told(*args):
        # The row still runs while the cancel is asked: what refuses it is
        # the shell's mark, not the row's status.
        in_the_turn.set()
        go_on.wait(DEADLINE_SECONDS)
        with Session(database.side) as own:
            own.get(Operation, operation_id).status = "completed"
            own.commit()
        return verdict(*args)

    monkeypatch.setattr(BorgRouter, "check", service)
    monkeypatch.setattr(maintenance_executor, "_verdict", verdict_when_told)
    runner = OperationRunner(session_factory=database.sessions)
    task = _start(runner, operation_id)
    try:
        await until(in_the_turn.is_set, "the verdict turn begins")
        assert await runner.request_cancel(operation_id) is False
    finally:
        go_on.set()
    await ended(task, "the operation ends")

    row = _row(database, operation_id)
    assert (row.status, row.result) == ("completed", {"logs": False})
    with Session(database.side) as check:
        assert check.get(Repository, row.repository_id).last_check is not None


@pytest.mark.unit
async def test_a_cancel_during_the_post_restore_hooks_still_cancels_the_restore(
    database, monkeypatch, tmp_path
):
    from app.services.restore_service import restore_service

    """The shell's look at the flag after the service is not its last: the
    door stays open until the hooks are through."""
    operation_id = _running_job(database, tmp_path, "restore")
    accepted = []

    async def service(*args, **kwargs):
        return None

    async def hooks(db, repository, hook_type, **kwargs):
        if hook_type == "post-restore":
            accepted.append(await runner.request_cancel(operation_id))
        return RestoreHookResult()

    monkeypatch.setattr(restore_service, "execute_restore", service)
    monkeypatch.setattr(restore_executor, "run_restore_hooks", hooks)
    runner = OperationRunner(session_factory=database.sessions)
    await ended(_start(runner, operation_id), "the operation ends")

    assert accepted == [True]
    assert _row(database, operation_id).status == "cancelled"


@pytest.mark.unit
async def test_a_borg1_archive_delete_is_cancelled_without_a_checkout_on_the_loop(
    database, monkeypatch, tmp_path
):
    """Its cancel writes through a session, on the loop: one of its own,
    with the connection checked out in a thread, not the shell's."""
    operation_id = _running(
        database, tmp_path, kind="delete_archive", params={"archive_name": "archive"}
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def service(*args, **kwargs):
        started.set()
        await release.wait()

    monkeypatch.setattr(BorgRouter, "delete_archive", service)
    monkeypatch.setattr(maintenance_executor, "_CANCEL_POLL_SECONDS", 0.01)
    monkeypatch.setattr("app.database.database.SessionLocal", database.sessions)
    runner = OperationRunner(session_factory=database.sessions)
    task = _start(runner, operation_id)
    try:
        await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
        assert await runner.request_cancel(operation_id) is True
        # from here: the request's own read is on the loop
        database.statements.watch_from_the_loop()
        await until(
            lambda: _row(database, operation_id).status == "cancelled",
            "the cancel is written",
        )
        assert database.engine.pool.checkedout() == 0
    finally:
        release.set()
    await ended(task, "the operation ends")

    assert database.statements.checkouts_on_loop == 0
    assert _row(database, operation_id).status == "cancelled"


@pytest.mark.unit
async def test_a_deferral_write_leaves_a_row_that_was_ended_meanwhile(
    database, monkeypatch, tmp_path
):
    """A cancel route that writes `cancelled` itself while the deferral
    waits for a connection: the operation is not put back on the queue."""
    operation_id = _running(database, tmp_path)

    async def busy(ctx):
        held_here.append(await database.hold_every_connection())
        raise BUSY

    held_here = []
    runner = _runner(database, monkeypatch, tmp_path, busy, ends_reads=True)
    task = _start(runner, operation_id)
    try:
        await until(lambda: held_here or task.done(), "the executor refuses")
        await a_while()
        assert not task.done()
        with Session(database.side) as route:
            route.get(Operation, operation_id).status = "cancelled"
            route.commit()
    finally:
        for held in held_here:
            held.release()
    await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "cancelled"
    assert runner.unrecorded_outcomes == {}


@pytest.mark.unit
async def test_a_borg1_archive_delete_cancel_that_gets_no_connection_is_tried_again(
    database, monkeypatch, tmp_path
):
    operation_id = _running(
        database, tmp_path, kind="delete_archive", params={"archive_name": "archive"}
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def service(*args, **kwargs):
        started.set()
        await release.wait()

    gave_up = asyncio.Event()
    check_out = maintenance_executor.check_out_off_loop

    async def check_out_seen(db):
        try:
            await check_out(db)
        except PoolTimeoutError:
            gave_up.set()
            raise

    monkeypatch.setattr(BorgRouter, "delete_archive", service)
    monkeypatch.setattr(maintenance_executor, "_CANCEL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(maintenance_executor, "check_out_off_loop", check_out_seen)
    monkeypatch.setattr("app.database.database.SessionLocal", database.sessions)
    runner = OperationRunner(session_factory=database.sessions)
    task = _start(runner, operation_id)
    try:
        await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
        held = await database.hold_every_connection()
        monkeypatch.setattr(database.engine.pool, "_timeout", 0.05)
        # only now: the watcher's first try must find the pool empty
        runner.cancel_requested.add(operation_id)
        try:
            await asyncio.wait_for(gave_up.wait(), DEADLINE_SECONDS)
        finally:
            held.release()
        await until(
            lambda: _row(database, operation_id).status == "cancelled",
            "the cancel is written",
        )
    finally:
        release.set()
    await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "cancelled"


@pytest.mark.unit
async def test_an_operation_left_to_its_agent_during_the_first_read_records_no_failure(
    database, monkeypatch, tmp_path
):
    """A shutdown that detaches the task while its first read waits for a
    connection: the row stays `running` for the next process."""
    operation_id = _running(database, tmp_path)
    executor, _started, _release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    held = await database.hold_every_connection()
    try:
        task = asyncio.create_task(
            runner.run_operation(operation_id, kind="check", run_id="run", resumed=True)
        )
        runner.running_tasks[operation_id] = task
        await a_while()
        assert not task.done()
        runner._detached.add(operation_id)
        task.cancel()
    finally:
        held.release()
    with pytest.raises(asyncio.CancelledError):
        await ended(task, "the task ends")

    assert runner.unrecorded_outcomes == {}
    assert _row(database, operation_id).status == "running"


@pytest.mark.unit
async def test_a_terminal_write_keeps_a_cancel_written_meanwhile(
    database, monkeypatch, tmp_path
):
    """A cancel route that writes `cancelled` itself while the terminal
    write waits for a connection."""
    operation_id = _running(database, tmp_path)
    held_here = []

    async def executor(ctx):
        held_here.append(await database.hold_every_connection())
        return Outcome(status="skipped")

    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    try:
        await until(lambda: held_here or task.done(), "the executor returns")
        await a_while()
        assert not task.done()
        with Session(database.side) as route:
            route.get(Operation, operation_id).status = "cancelled"
            route.commit()
    finally:
        for held in held_here:
            held.release()
    await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "cancelled"


@pytest.mark.unit
async def test_a_deferral_whose_event_cannot_be_prepared_stays_deferred(
    database, monkeypatch, tmp_path
):
    operation_id = _running(database, tmp_path)

    async def busy(ctx):
        monkeypatch.setattr(Session, "refresh", refuses)
        raise BUSY

    def refuses(*args, **kwargs):
        raise PoolTimeoutError("no connection")

    runner = _runner(database, monkeypatch, tmp_path, busy, ends_reads=True)
    task = _start(runner, operation_id)
    with pytest.raises(PoolTimeoutError):
        await ended(task, "the operation ends")
    monkeypatch.undo()

    assert _row(database, operation_id).status == "queued"
    assert runner.unrecorded_outcomes == {}


@pytest.mark.unit
async def test_a_terminal_write_waits_for_a_cancel_being_written(
    database, monkeypatch, tmp_path
):
    """The cancel route's write is under way, not yet committed, when the
    terminal write starts: it waits for it and keeps what it wrote."""
    operation_id = _running(database, tmp_path)
    executor, started, release = _waiting()
    runner = _runner(database, monkeypatch, tmp_path, executor, ends_reads=True)
    task = _start(runner, operation_id)
    await asyncio.wait_for(started.wait(), DEADLINE_SECONDS)
    with Session(database.side) as route:
        route.query(Operation).filter(Operation.id == operation_id).update(
            {Operation.status: "cancelled"}
        )
        release.set()
        await until(
            lambda: database.statements.writes_under_way() or task.done(),
            "the terminal write waits",
        )
        await a_while()
        assert not task.done()
        route.commit()
    await ended(task, "the operation ends")

    assert _row(database, operation_id).status == "cancelled"
