"""A running backup's periodic database work waits off the event loop.

While Borg runs, a backup writes its progress every few seconds and reads its
status for a cancel request. That ran on the loop with the job's own session:
a write lock held elsewhere, a locked row or a pool with no free connection
then held every request of the process until it was free, and a progress
write that failed failed the backup. So did its MQTT state sync: it reads
in a thread now and still publishes on the loop, in the order of the other
state syncs.

The waits are laid out with the write lock, the job's rows or every pooled
connection held by the test. The test gives them back itself once it has seen
the loop run meanwhile. With the work back on the loop the test's coroutine
cannot take its turn: a timer gives back what is held, and the test fails. No
test depends on how long anything takes.

The tests run on SQLite and, with BORG_TEST_POSTGRES_URL set, on PostgreSQL.
"""

import asyncio
import json
import os
import threading
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, QueuePool
from structlog.testing import capture_logs

import app.database.database as database_module
import app.services.backup_service as backup_module
from app.database.database import Base, register_utc_session_timezone, run_off_loop
from app.database.models import Repository
from app.services.backup_service import BackupService
from app.services.mqtt_service import MQTTService
from app.services.operations.backup_facade import resolve_backup_job
from tests.utils.operations import seed_job_operation

POSTGRES_URL = os.getenv("BORG_TEST_POSTGRES_URL")
# After this a timer gives back what the test holds: a wait on the loop ends
# and the test fails instead of hanging.
HOLD_SECONDS = 5
# Ends a test that hangs; nothing waits this long when the code is right.
DEADLINE_SECONDS = 20
# Connections in the app's pool: one per backup of the largest test and two
# to spare.
POOL_SIZE = database_module._OFF_LOOP_WORKERS + 4
# How long the app's connections wait for a lock where a test wants a
# progress write to fail.
IMPATIENT_SECONDS = 1


def _sqlite_engine(url, *, pool=QueuePool, busy_seconds):
    pooled = (
        {
            "pool_size": POOL_SIZE,
            "max_overflow": 0,
            "pool_timeout": DEADLINE_SECONDS,
        }
        if pool is QueuePool
        else {}
    )
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": busy_seconds},
        poolclass=pool,
        **pooled,
    )

    @event.listens_for(engine, "connect")
    def pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


@contextmanager
def _sqlite_engines(tmp_path, lock_wait_seconds):
    url = f"sqlite:///{tmp_path / 'backup-progress.db'}"
    engine = _sqlite_engine(url, busy_seconds=lock_wait_seconds)
    # The test's own connections: a write gives up after a second.
    side = _sqlite_engine(url, pool=NullPool, busy_seconds=1)
    try:
        Base.metadata.create_all(engine)
        yield engine, side
    finally:
        engine.dispose()
        side.dispose()


@contextmanager
def _postgres_engines(lock_wait_seconds):
    """The app's pooled engine and one for the test's own connections, on a
    schema of their own: the other PostgreSQL tests drop `public`."""
    schema = f"backup_progress_{uuid.uuid4().hex}"
    admin = create_engine(POSTGRES_URL)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    in_schema = f"-c search_path={schema}"
    engine = create_engine(
        POSTGRES_URL,
        connect_args={
            "options": f"{in_schema} -c lock_timeout={lock_wait_seconds * 1000}"
        },
        poolclass=QueuePool,
        pool_size=POOL_SIZE,
        max_overflow=0,
        pool_timeout=DEADLINE_SECONDS,
    )
    side = create_engine(
        POSTGRES_URL, connect_args={"options": in_schema}, poolclass=NullPool
    )
    register_utc_session_timezone(engine)
    register_utc_session_timezone(side)
    try:
        Base.metadata.create_all(engine)
        yield engine, side
    finally:
        engine.dispose()
        side.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


class Held:
    """What the test holds and the backup waits for. The test gives it back;
    when the loop stands and the test cannot, the timer does."""

    def __init__(self, give_back) -> None:
        self._give_back = give_back
        self._once = threading.Lock()
        self._given_back = False
        self.by_timer = False
        self._timer = threading.Timer(HOLD_SECONDS, self._on_time)
        self._timer.start()

    def _on_time(self) -> None:
        with self._once:
            if self._given_back:
                return
            self.by_timer = True
        self.release()

    def release(self) -> None:
        self._timer.cancel()
        with self._once:
            if self._given_back:
                return
            self._given_back = True
            self._give_back()

    def still_held(self) -> bool:
        """Checked before the test goes on: the loop ran while it was held."""
        with self._once:
            return not self._given_back and not self.by_timer


class Statements:
    """What the app's engine executes, and in which thread."""

    def __init__(self, engine) -> None:
        self._lock = threading.Lock()
        self._loop_thread = None
        self._under_way = set()
        self.on_loop = []
        self.checkouts_on_loop = 0
        self.count = 0
        event.listen(engine, "checkout", self._checkout)
        event.listen(engine, "before_cursor_execute", self._before)
        event.listen(engine, "after_cursor_execute", self._after)
        event.listen(engine, "handle_error", self._failed)

    def watch_from_the_loop(self) -> None:
        """From here on, a statement in this thread is one on the loop."""
        with self._lock:
            self._loop_thread = threading.get_ident()
            self.on_loop = []
            self.checkouts_on_loop = 0

    def stop_watching(self) -> list:
        with self._lock:
            self._loop_thread = None
            return list(self.on_loop)

    def _checkout(self, dbapi_connection, connection_record, connection_proxy):
        with self._lock:
            if threading.get_ident() == self._loop_thread:
                self.checkouts_on_loop += 1

    def _before(self, conn, cursor, statement, parameters, context, executemany):
        thread = threading.get_ident()
        with self._lock:
            self.count += 1
            if thread == self._loop_thread:
                self.on_loop.append(statement)
            else:
                self._under_way.add(thread)

    def _after(self, conn, cursor, statement, parameters, context, executemany):
        with self._lock:
            self._under_way.discard(threading.get_ident())

    def _failed(self, context) -> None:
        with self._lock:
            self._under_way.discard(threading.get_ident())

    def under_way_in_threads(self) -> int:
        """Statements a thread has sent and not got back: waiting ones."""
        with self._lock:
            return len(self._under_way)


class Database:
    """The app's sessions on a pool as in production, and the test's own
    connections beside that pool."""

    def __init__(self, kind: str, engine, side) -> None:
        self.kind = kind
        self.engine = engine
        self.side = side
        self.sessions = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        self.statements = Statements(engine)

    def job(self, job_id: int) -> dict:
        """The backup as another connection sees it."""
        with Session(self.side) as session:
            job = resolve_backup_job(session, job_id)
            return {
                "status": job.status,
                "nfiles": job.nfiles,
                "original_size": job.original_size,
                "progress_percent": job.progress_percent,
            }

    def set_status(self, job_id: int, status: str) -> None:
        with Session(self.side) as session:
            resolve_backup_job(session, job_id).status = status
            session.commit()

    def hold_writes(self, *job_ids: int) -> Held:
        """What a progress write of these backups waits for: SQLite's one
        write lock, on PostgreSQL the locks of their rows."""
        holder = self.side.connect()
        if self.kind == "sqlite":
            holder.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            ids = {"ids": list(job_ids)}
            holder.execute(
                text("SELECT id FROM operations WHERE id = ANY(:ids) FOR UPDATE"), ids
            )
            holder.execute(
                text(
                    "SELECT operation_id FROM operation_backup_details "
                    "WHERE operation_id = ANY(:ids) FOR UPDATE"
                ),
                ids,
            )

        def give_back() -> None:
            holder.rollback()
            holder.close()

        return Held(give_back)

    async def hold_every_connection(self) -> Held:
        # taken in a thread: what holds one now may need the loop to give it back
        held = await asyncio.to_thread(
            lambda: [self.engine.connect() for _ in range(POOL_SIZE)]
        )

        def give_back() -> None:
            for connection in held:
                connection.close()

        return Held(give_back)


def _database(kind, tmp_path, monkeypatch, lock_wait_seconds=DEADLINE_SECONDS):
    engines = (
        _postgres_engines(lock_wait_seconds)
        if kind == "postgresql"
        else _sqlite_engines(tmp_path, lock_wait_seconds)
    )
    with engines as (engine, side):
        db = Database(kind, engine, side)
        monkeypatch.setattr(backup_module, "SessionLocal", db.sessions)
        yield db


_KINDS = [
    "sqlite",
    pytest.param(
        "postgresql",
        marks=pytest.mark.skipif(
            not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set"
        ),
    ),
]


@pytest.fixture(params=_KINDS)
def database(request, tmp_path, monkeypatch):
    yield from _database(request.param, tmp_path, monkeypatch)


@pytest.fixture(params=_KINDS)
def impatient_database(request, tmp_path, monkeypatch):
    """The app's connections give up on a lock after a second."""
    yield from _database(request.param, tmp_path, monkeypatch, IMPATIENT_SECONDS)


class Borg:
    """The Borg process of one backup: it prints what the test tells it to
    and runs until the test ends it."""

    pid = 4321

    def __init__(self) -> None:
        self.returncode = None
        self.stdout = self
        self.terminated = False
        self.printed = 0
        self.asked = 0
        self._lines = asyncio.Queue()
        self._exited = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.asked += 1
        line = await self._lines.get()
        if line is None:
            raise StopAsyncIteration
        return line

    def prints_progress(self, files: int) -> None:
        self.printed += 1
        self._lines.put_nowait(
            json.dumps(
                {
                    "type": "archive_progress",
                    "original_size": files * 1000,
                    "compressed_size": files * 500,
                    "deduplicated_size": files * 250,
                    "nfiles": files,
                    "path": f"data/file-{files}",
                }
            ).encode()
        )

    def prints_finished(self) -> None:
        self.printed += 1
        self._lines.put_nowait(
            json.dumps({"type": "archive_progress", "finished": True}).encode()
        )

    def has_read(self, lines: int) -> bool:
        """The backup has taken that many lines and asks for the next."""
        return self.asked > lines

    def exits(self, returncode: int = 0) -> None:
        if self.returncode is None:
            self.returncode = returncode
            self._lines.put_nowait(None)
            self._exited.set()

    async def wait(self):
        await self._exited.wait()
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.exits(143)

    def kill(self) -> None:
        self.exits(137)


class Backups:
    """Backups run by the real service against `database`, each with a Borg
    the test drives."""

    def __init__(self, database: Database, service: BackupService, tmp_path) -> None:
        self.database = database
        self.service = service
        self.tmp_path = tmp_path
        self.borgs = {}
        self.tasks = []
        # connections the app held when it started each Borg
        self.checked_out_at_start = []

    def borg_for(self, *command, **kwargs) -> Borg:
        self.checked_out_at_start.append(self.database.engine.pool.checkedout())
        [borg] = [
            borg
            for path, borg in self.borgs.items()
            if any(str(argument).startswith(f"{path}::") for argument in command)
        ]
        return borg

    async def start(self, name: str = "repo"):
        """A backup up to the point where its Borg runs."""
        repo_path = self.tmp_path / name
        (repo_path / "data").mkdir(parents=True)
        (repo_path / "config").write_text("[repository]\nversion = 1\n")
        source = self.tmp_path / f"{name}-source"
        source.mkdir()
        with self.database.sessions() as session:
            session.add(
                Repository(
                    name=name,
                    path=str(repo_path),
                    encryption="none",
                    repository_type="local",
                    source_directories=json.dumps([str(source)]),
                    compression="lz4",
                )
            )
            session.flush()
            job_id = seed_job_operation(
                session, "backup", repository=str(repo_path), status="pending"
            ).id
            session.commit()
        borg = self.borgs[str(repo_path)] = Borg()
        task = asyncio.ensure_future(
            self.service.execute_backup(job_id, str(repo_path), None)
        )
        self.tasks.append(task)
        await _until(
            lambda: borg.asked == 1 or task.done(), "the backup reads Borg's output"
        )
        assert not task.done(), task
        return job_id, borg, task

    async def end(self) -> None:
        for borg in self.borgs.values():
            borg.exits()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class Broker:
    """In place of the MQTT client: what was sent, and from which thread."""

    def __init__(self) -> None:
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, threading.get_ident()))
        return SimpleNamespace(rc=0)

    def state_syncs(self) -> int:
        """Every state sync sends the availability first."""
        return sum(topic == "borg/status" for topic, _, _ in self.sent)

    def last(self, topic: str) -> dict:
        return json.loads([sent for at, sent, _ in self.sent if at == topic][-1])


@pytest.fixture
def mqtt(monkeypatch):
    """The MQTT service of the backups, not connected."""
    service = MQTTService()
    monkeypatch.setattr(backup_module, "mqtt_service", service)
    return service


@pytest.fixture
def broker(mqtt):
    """`mqtt` connected, to a broker that keeps what it is sent."""
    mqtt.config.update({"enabled": True, "broker_url": "broker", "base_topic": "borg"})
    mqtt.connected = True
    mqtt.client = Broker()
    return mqtt.client


async def _backups(database, tmp_path, monkeypatch):
    data_dir = tmp_path / "data-dir"
    data_dir.mkdir()
    settings = MagicMock()
    settings.data_dir = str(data_dir)
    settings.borg_info_timeout = 60
    settings.borg_list_timeout = 60
    settings.backup_timeout = 3600
    settings.source_size_timeout = 120
    monkeypatch.setattr(backup_module, "settings", settings)
    service = BackupService()
    backups = Backups(database, service, tmp_path)

    async def prepared_source_paths(source_paths, job_id, **kwargs):
        return source_paths, []

    monkeypatch.setattr(
        service,
        "_execute_hooks",
        AsyncMock(
            return_value={
                "success": True,
                "execution_logs": [],
                "scripts_executed": 0,
                "scripts_failed": 0,
                "using_library": False,
            }
        ),
    )
    monkeypatch.setattr(service, "_prepare_source_paths", prepared_source_paths)
    monkeypatch.setattr(service, "_calculate_and_update_size_background", AsyncMock())
    monkeypatch.setattr(service, "_update_archive_stats", AsyncMock())
    monkeypatch.setattr(
        backup_module, "resolve_repo_ssh_key_file", lambda *a, **k: None
    )
    monkeypatch.setattr(
        backup_module.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=backups.borg_for),
    )
    notifications = MagicMock()
    for name in ("start", "success", "warning", "failure"):
        setattr(notifications, f"send_backup_{name}", AsyncMock())
    monkeypatch.setattr(backup_module, "notification_service", notifications)
    try:
        yield backups
    finally:
        await backups.end()


@pytest.fixture
async def backups(database, mqtt, tmp_path, monkeypatch):
    async for backups in _backups(database, tmp_path, monkeypatch):
        yield backups


@pytest.fixture
async def impatient_backups(impatient_database, mqtt, tmp_path, monkeypatch):
    async for backups in _backups(impatient_database, tmp_path, monkeypatch):
        yield backups


async def _until(condition, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"never: {what}"
        await asyncio.sleep(0.005)


async def _a_while() -> None:
    """Time for something that must not happen to happen."""
    await asyncio.sleep(0.05)


async def _every_thread_is_free() -> None:
    """Every thread of `run_off_loop` takes work at the same time: none is
    still at work for a backup."""
    together = threading.Barrier(database_module._OFF_LOOP_WORKERS)
    await asyncio.wait_for(
        asyncio.gather(
            *[
                run_off_loop(together.wait, DEADLINE_SECONDS)
                for _ in range(database_module._OFF_LOOP_WORKERS)
            ]
        ),
        DEADLINE_SECONDS * 2,
    )


async def _prints_until_written(borg, database, job_id, at_least: int) -> int:
    """Borg prints progress, `at_least` files and then more, until a write
    of the backup has carried `at_least` files; what it printed last is
    returned. A line that comes while the backup's previous write is still
    under way is not written by itself: the next one carries the newer
    values."""
    deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
    files = at_least
    while True:
        borg.prints_progress(files=files)
        await _until(lambda: borg.has_read(borg.printed), "the backup reads the line")
        if (database.job(job_id)["nfiles"] or 0) >= at_least:
            return files
        assert asyncio.get_running_loop().time() < deadline, "never written"
        await asyncio.sleep(0.005)
        files += 1


def _warnings(logs) -> list:
    return [entry for entry in logs if entry["log_level"] == "warning"]


def _write_at_every_line(monkeypatch) -> None:
    monkeypatch.setattr(backup_module, "PROGRESS_WRITE_INTERVAL", 0)


# --- the loop runs while the backup waits ------------------------------------


@pytest.mark.unit
async def test_the_loop_runs_while_a_progress_write_waits_for_a_lock(database, backups):
    """Another writer holds SQLite's write lock, or on PostgreSQL the locks
    of the backup's rows: the write waits in a thread and the backup goes on
    reading Borg's output."""
    job_id, borg, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        borg.prints_progress(files=1)
        await _until(
            lambda: database.statements.under_way_in_threads() or not held.still_held(),
            "the progress write waits for the lock",
        )
        assert held.still_held(), "the progress write waited on the loop"

        borg.prints_progress(files=2)
        await _until(lambda: borg.has_read(2), "the backup reads on meanwhile")
        assert held.still_held()
        assert database.job(job_id)["nfiles"] in (None, 0)
    finally:
        held.release()

    borg.exits(0)
    await task
    assert database.job(job_id) == {
        "status": "completed",
        "nfiles": 2,
        "original_size": 2000,
        "progress_percent": 100.0,
    }


@pytest.mark.unit
async def test_the_loop_runs_while_a_backup_waits_for_a_connection(
    database, backups, monkeypatch
):
    """Every connection of the pool is held. Between two turns the backup
    holds none itself, so its next write and its heartbeat wait for one, in
    their threads."""
    _write_at_every_line(monkeypatch)
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)
    job_id, borg, task = await backups.start()
    borg.prints_progress(files=1)
    await _until(
        lambda: database.job(job_id)["nfiles"] == 1, "the first progress is written"
    )
    await _until(
        lambda: database.engine.pool.checkedout() == 0,
        "the backup holds no connection between two turns",
    )

    held = await database.hold_every_connection()
    try:
        borg.prints_progress(files=2)
        await _until(
            lambda: borg.has_read(2) or not held.still_held(),
            "the backup reads on while it has no connection",
        )
        await _a_while()
        assert held.still_held(), "the backup waited for a connection on the loop"
        assert database.job(job_id)["nfiles"] == 1
    finally:
        held.release()

    written = await _prints_until_written(borg, database, job_id, at_least=3)
    borg.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"
    assert database.job(job_id)["nfiles"] == written


@pytest.mark.unit
async def test_a_backup_holds_no_connection_once_borg_runs(database, backups):
    """Not even the one of its start, before its first turn: what waits for
    a connection in a thread meanwhile takes a place the backup's own turns
    need, and they could not give back what the backup still held. It is
    given back before Borg is started: if that fails, no Borg runs that
    nothing follows."""
    job_id, borg, task = await backups.start()
    assert backups.checked_out_at_start == [0]
    await _until(
        lambda: database.engine.pool.checkedout() == 0,
        "the backup has given its connection back",
    )
    await _a_while()
    assert database.engine.pool.checkedout() == 0

    borg.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"


@pytest.mark.unit
async def test_no_statement_runs_on_the_loop_while_borg_runs(
    database, backups, broker, monkeypatch
):
    """Not the progress writes', not the heartbeat's, not the MQTT state
    sync's: that one reads in a thread and sends from the loop."""
    _write_at_every_line(monkeypatch)
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)
    monkeypatch.setattr(backup_module, "PROGRESS_SYNC_INTERVAL", 0.01)
    refresh_backup_job, heartbeats = backup_module.refresh_backup_job, []

    def heartbeat_read(db, job):
        refresh_backup_job(db, job)
        heartbeats.append(threading.get_ident())

    monkeypatch.setattr(backup_module, "refresh_backup_job", heartbeat_read)
    job_id, borg, task = await backups.start()
    database.statements.watch_from_the_loop()
    loop_thread = threading.get_ident()
    sent_before, synced = len(broker.sent), broker.state_syncs()
    read_before = len(heartbeats)

    written = await _prints_until_written(borg, database, job_id, at_least=1)
    await _prints_until_written(borg, database, job_id, at_least=written + 1)
    await _until(
        lambda: len(heartbeats) >= read_before + 3, "heartbeats have read meanwhile"
    )
    await _until(
        lambda: broker.state_syncs() >= synced + 3, "progress syncs have published"
    )
    on_loop = database.statements.stop_watching()

    assert on_loop == []
    assert database.statements.checkouts_on_loop == 0
    assert loop_thread not in heartbeats[read_before:]
    assert {thread for _, _, thread in broker.sent[sent_before:]} == {loop_thread}
    assert broker.last("borg/backup/progress")["status"] == "running"

    borg.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"
    assert broker.last("borg/backup/progress")["status"] == "idle"


@pytest.mark.unit
async def test_the_loop_runs_while_the_progress_sync_waits_for_a_connection(
    database, backups, mqtt, broker, monkeypatch
):
    monkeypatch.setattr(backup_module, "PROGRESS_SYNC_INTERVAL", 0.01)
    # the sync's turn is the one that waits, not one of the heartbeat before it
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 3600)
    read_state, begun, ended = mqtt.read_state, [], []

    def read_state_seen(pending, db):
        begun.append(pending)
        try:
            read_state(pending, db)
        finally:
            ended.append(pending)

    monkeypatch.setattr(mqtt, "read_state", read_state_seen)
    job_id, borg, task = await backups.start()
    synced = broker.state_syncs()
    await _until(lambda: broker.state_syncs() > synced, "a progress sync published")

    held = await database.hold_every_connection()
    try:
        # Every connection is the test's now: a read that has begun and not
        # ended has none to query with. It may have begun while the test
        # was still taking them.
        await _until(
            lambda: len(begun) > len(ended) or not held.still_held(),
            "a progress sync reads while no connection is free",
        )
        assert held.still_held(), "the sync waited for a connection on the loop"
        waiting = begun[-1]
        synced = broker.state_syncs()
        borg.prints_progress(files=1)
        await _until(
            lambda: borg.has_read(1) or not held.still_held(),
            "the backup reads on while the sync has no connection",
        )
        await _a_while()
        assert held.still_held(), "the sync waited for a connection on the loop"
        assert waiting not in ended
        assert broker.state_syncs() == synced
    finally:
        held.release()

    await _until(lambda: waiting in ended, "the waiting sync has read")
    await _until(lambda: broker.state_syncs() > synced, "the waiting sync published")
    borg.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"


@pytest.mark.unit
async def test_a_progress_sync_overtaken_by_a_later_state_sync_is_dropped(
    database, backups, mqtt, broker, monkeypatch
):
    """What a state sync read in a thread must not land on the broker after
    what a later one read: a backup that has ended meanwhile would show as
    running again. It reads once more instead: what it read may as well
    have been the newer state."""
    has_read, go_on, published = threading.Event(), threading.Event(), []
    read_state, publish_read_state = mqtt.read_state, mqtt.publish_read_state

    def read_and_wait(pending, db):
        read_state(pending, db)
        has_read.set()
        assert go_on.wait(DEADLINE_SECONDS)

    def publish(pending):
        published.append(publish_read_state(pending))
        return published[-1]

    monkeypatch.setattr(mqtt, "read_state", read_and_wait)
    monkeypatch.setattr(mqtt, "publish_read_state", publish)
    job_id, borg, task = await backups.start()
    try:
        await _until(has_read.is_set, "the progress sync has read")
        synced = broker.state_syncs()
        with database.sessions() as session:
            assert mqtt.sync_state_with_db(session, reason="something else changed")
        sent = len(broker.sent)
    finally:
        go_on.set()
    await _until(lambda: published, "the progress sync is back from its thread")

    assert published[0] is False
    # nothing of what it had read was sent; what it read then was
    await _until(lambda: len(published) == 2, "the progress sync read once more")
    assert published == [False, True]
    assert len(broker.sent) > sent
    assert broker.state_syncs() == synced + 2

    borg.exits(0)
    await task
    assert database.job(job_id)["status"] == "completed"
    assert broker.last("borg/backup/progress")["status"] == "idle"


@pytest.mark.unit
async def test_a_failed_progress_sync_does_not_end_the_syncs(
    database, backups, mqtt, broker, monkeypatch
):
    monkeypatch.setattr(backup_module, "PROGRESS_SYNC_INTERVAL", 0.01)
    read_state = mqtt.read_state
    failures = [RuntimeError("no state this time")]

    def read_state_failing_once(pending, db):
        if failures:
            raise failures.pop()
        read_state(pending, db)

    monkeypatch.setattr(mqtt, "read_state", read_state_failing_once)

    with capture_logs() as logs:
        job_id, borg, task = await backups.start()
        synced = broker.state_syncs()
        await _until(lambda: not failures, "a progress sync failed")
        await _until(
            lambda: broker.state_syncs() > synced, "a later progress sync published"
        )
        borg.exits(0)
        await task

    assert database.job(job_id)["status"] == "completed"
    assert [
        entry["reason"]
        for entry in _warnings(logs)
        if entry["event"] == "Job's periodic database turn failed"
    ] == ["RuntimeError: no state this time"]


# --- more backups than threads -----------------------------------------------


@pytest.mark.unit
async def test_more_backups_than_threads_leave_a_thread_for_other_work(
    database, backups
):
    """Every backup's progress write waits for a lock. They take all but one
    of the threads the loop's database work shares; the writes beyond that
    wait on the loop for a place, and none is lost."""
    bound = database_module._JOB_TURN_WORKERS
    running = [
        await backups.start(f"repo-{n}")
        for n in range(database_module._OFF_LOOP_WORKERS + 2)
    ]
    job_ids = [job_id for job_id, _, _ in running]
    held = database.hold_writes(*job_ids)
    try:
        for _, borg, _ in running:
            borg.prints_progress(files=1)
        await _until(
            lambda: (
                database.statements.under_way_in_threads() == bound
                or not held.still_held()
            ),
            "the writes within the bound wait in their threads",
        )
        await _until(
            lambda: all(borg.has_read(1) for _, borg, _ in running),
            "every backup has read its line",
        )
        await _a_while()

        assert held.still_held(), "the progress writes waited on the loop"
        assert database.statements.under_way_in_threads() == bound
        # other work of the loop gets a thread while they wait
        assert (
            await asyncio.wait_for(run_off_loop(lambda: "other work"), HOLD_SECONDS)
            == "other work"
        )
        assert held.still_held()
    finally:
        held.release()

    for job_id in job_ids:
        await _until(
            lambda: database.job(job_id)["nfiles"] == 1,
            "every backup's progress is written",
        )
    for _, borg, _ in running:
        borg.exits(0)
    await asyncio.gather(*[task for _, _, task in running])
    assert [database.job(job_id)["status"] for job_id in job_ids] == [
        "completed"
    ] * len(job_ids)


@pytest.mark.unit
async def test_the_newest_progress_follows_the_write_under_way(
    database, backups, monkeypatch
):
    """Lines keep coming while a write waits: the backup has one write under
    way, not one per line. When that one has ended the newest values are
    written, also when Borg prints nothing more for a while."""
    _write_at_every_line(monkeypatch)
    job_id, borg, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        for files in range(1, 11):
            borg.prints_progress(files=files)
        await _until(
            lambda: database.statements.under_way_in_threads() or not held.still_held(),
            "the progress write waits for the lock",
        )
        await _until(
            lambda: borg.has_read(10) or not held.still_held(),
            "the backup has read every line",
        )
        await _a_while()

        assert held.still_held(), "the progress write waited on the loop"
        assert database.statements.under_way_in_threads() == 1
    finally:
        held.release()

    # Borg is silent now, and still runs
    await _until(
        lambda: database.job(job_id)["nfiles"] == 10,
        "the newest progress is written",
    )
    assert database.job(job_id)["status"] == "running"

    borg.exits(0)
    await task
    assert database.job(job_id) == {
        "status": "completed",
        "nfiles": 10,
        "original_size": 10000,
        "progress_percent": 100.0,
    }


@pytest.mark.unit
async def test_a_progress_write_carries_what_was_current_when_it_was_due(
    database, backups, monkeypatch
):
    """Borg's first progress and its last line arrive together, as from a
    pipe that held both: the backup reads the second without waiting. The
    first write still shows the running backup, as when it was begun."""
    written = []
    apply_to = backup_module._LiveProgress.apply_to

    def recorded(self, job):
        written.append((self.nfiles, self.progress_percent))
        apply_to(self, job)

    monkeypatch.setattr(backup_module._LiveProgress, "apply_to", recorded)
    job_id, borg, task = await backups.start()

    borg.prints_progress(files=1)
    borg.prints_finished()
    borg.exits(0)
    await task

    files, percent = written[0]
    assert (files, percent) == (1, 1.0)
    assert written[-1][1] == 100.0
    assert database.job(job_id)["status"] == "completed"


# --- best effort --------------------------------------------------------------


@pytest.mark.unit
async def test_a_failed_progress_write_does_not_fail_the_backup(
    impatient_database, impatient_backups, monkeypatch
):
    """The lock outlasts the wait of the backup's connection, so the write
    fails. The backup goes on, the next write carries the newer values, and
    the job ends as Borg ended."""
    database, backups = impatient_database, impatient_backups
    _write_at_every_line(monkeypatch)
    job_id, borg, task = await backups.start()
    with capture_logs() as logs:
        held = database.hold_writes(job_id)
        try:
            borg.prints_progress(files=1)
            await _until(
                lambda: _warnings(logs) or not held.still_held(),
                "the progress write gave up on the lock",
            )
            assert held.still_held(), "the progress write waited on the loop"
        finally:
            held.release()

        # the next write gets through while Borg still runs
        written = await _prints_until_written(borg, database, job_id, at_least=2)
        borg.exits(0)
        await task

    assert database.job(job_id) == {
        "status": "completed",
        "nfiles": written,
        "original_size": written * 1000,
        "progress_percent": 100.0,
    }
    [warning] = _warnings(logs)
    assert warning["event"] == "Job's periodic database turn failed"
    assert warning["job_id"] == job_id
    assert "OperationalError" in warning["reason"]


@pytest.mark.unit
async def test_heartbeat_reads_that_keep_failing_are_logged_once(
    database, backups, monkeypatch
):
    """And a cancel request is heard once the heartbeat reads again."""
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)
    read = backup_module.refresh_backup_job
    failing = threading.Event()
    failed = []

    def refresh(db, job):
        if failing.is_set():
            failed.append(job.id)
            raise OperationalError("SELECT", {}, Exception("the database is away"))
        read(db, job)

    monkeypatch.setattr(backup_module, "refresh_backup_job", refresh)
    with capture_logs() as logs:
        job_id, borg, task = await backups.start()
        failing.set()
        await _until(lambda: len(failed) >= 8, "the heartbeat has failed many times")
        database.set_status(job_id, "cancelled")
        await _a_while()
        assert not borg.terminated

        failing.clear()
        await _until(lambda: borg.terminated, "the heartbeat hears of the cancel")
        await task

    [warning] = _warnings(logs)
    assert warning["event"].startswith("Job's cancellation heartbeat keeps missing")
    assert (warning["job_id"], warning["misses"]) == (job_id, 3)
    assert "the database is away" in warning["reason"]
    assert database.job(job_id)["status"] == "cancelled"


# --- order against what the backup writes next -------------------------------


@pytest.mark.unit
async def test_a_cancelled_backup_ends_after_its_write_under_way(database, backups):
    """The backup's task is cancelled while a progress write waits for a
    lock. Borg is told to stop at once. The task ends only when that write
    has ended and the last progress is written after it, and nothing of the
    backup is written after the task has ended."""
    job_id, borg, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        borg.prints_progress(files=1)
        await _until(
            lambda: database.statements.under_way_in_threads() or not held.still_held(),
            "the progress write waits for the lock",
        )
        assert held.still_held(), "the progress write waited on the loop"
        # within the write interval: no write of its own is begun for it
        borg.prints_progress(files=2)
        await _until(lambda: borg.has_read(2), "the backup reads the second line")

        task.cancel()
        await _until(
            lambda: borg.terminated or not held.still_held(),
            "Borg is told to stop while the write still waits",
        )
        await _a_while()
        assert not task.done()
        assert held.still_held()
        assert database.job(job_id)["nfiles"] in (None, 0)
    finally:
        held.release()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count
    assert database.job(job_id)["nfiles"] == 2
    assert borg.terminated

    await _every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


@pytest.mark.unit
async def test_a_cancelled_backup_stops_borg_before_its_turn_in_a_thread_ends(
    database, backups, monkeypatch
):
    """The backup's task is cancelled while its heartbeat reads in a thread.
    That turn ends with its thread, and the task waits for it, but Borg is
    told to stop at once: it must not run on, with nobody reading its
    output, for as long as a read waits for the database."""
    monkeypatch.setattr(backup_module, "CANCELLATION_HEARTBEAT_INTERVAL", 0.01)
    refresh_backup_job = backup_module.refresh_backup_job
    reading, go_on = threading.Event(), threading.Event()

    def read_that_waits(db, job):
        if threading.current_thread() is not threading.main_thread():
            reading.set()
            assert go_on.wait(DEADLINE_SECONDS)
        refresh_backup_job(db, job)

    monkeypatch.setattr(backup_module, "refresh_backup_job", read_that_waits)
    job_id, borg, task = await backups.start()
    try:
        await _until(reading.is_set, "the heartbeat reads in its thread")

        task.cancel()
        await _until(lambda: borg.terminated, "Borg is told to stop")
        await _a_while()
        assert not task.done()
    finally:
        go_on.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    statements_when_it_ended = database.statements.count

    await _every_thread_is_free()
    assert database.statements.count == statements_when_it_ended


@pytest.mark.unit
async def test_the_final_progress_is_written_after_the_write_under_way(
    database, backups, monkeypatch
):
    """Borg ends while a progress write waits. The stream's last write comes
    after it, and the job's terminal state after both."""
    _write_at_every_line(monkeypatch)
    job_id, borg, task = await backups.start()
    held = database.hold_writes(job_id)
    try:
        borg.prints_progress(files=1)
        await _until(
            lambda: database.statements.under_way_in_threads() or not held.still_held(),
            "the progress write waits for the lock",
        )
        borg.prints_progress(files=2)
        borg.exits(0)
        await _a_while()

        assert held.still_held(), "the progress write waited on the loop"
        assert not task.done()
        assert database.job(job_id)["status"] == "running"
    finally:
        held.release()

    await task
    assert database.job(job_id) == {
        "status": "completed",
        "nfiles": 2,
        "original_size": 2000,
        "progress_percent": 100.0,
    }
