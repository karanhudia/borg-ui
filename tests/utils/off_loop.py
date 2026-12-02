"""Lay out the waits of a job's periodic database work, for the tests that
check it waits off the event loop.

The test holds the write lock, the job's rows or every pooled connection and
gives them back itself once it has seen the loop run meanwhile. With the work
back on the loop the test's coroutine cannot take its turn: a timer gives back
what is held, and the test fails. No test depends on how long anything takes.

`database` runs on SQLite and, with BORG_TEST_POSTGRES_URL set, on
PostgreSQL, each with a pool as in production and connections of the test's
own beside it.
"""

import asyncio
import os
import threading
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, QueuePool

import app.database.database as database_module
from app.database.database import Base, register_utc_session_timezone, run_off_loop

POSTGRES_URL = os.getenv("BORG_TEST_POSTGRES_URL")
# After this a timer gives back what the test holds: a wait on the loop ends
# and the test fails instead of hanging.
HOLD_SECONDS = 5
# Ends a test that hangs; nothing waits this long when the code is right.
DEADLINE_SECONDS = 20
# Connections in the app's pool: one per job of the largest test and two to
# spare.
POOL_SIZE = database_module._OFF_LOOP_WORKERS + 4
# How long the app's connections wait for a lock where a test wants a
# progress write to fail.
IMPATIENT_SECONDS = 1

KINDS = [
    "sqlite",
    pytest.param(
        "postgresql",
        marks=pytest.mark.skipif(
            not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set"
        ),
    ),
]

# The tables whose rows a job's progress write locks on PostgreSQL.
_PROGRESS_TABLES = (
    ("operations", "id"),
    ("operation_backup_details", "operation_id"),
    ("operation_restore_details", "operation_id"),
)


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
    url = f"sqlite:///{tmp_path / 'off-loop.db'}"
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
    schema = f"off_loop_{uuid.uuid4().hex}"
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
    """What the test holds and the job waits for. The test gives it back;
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
        self._under_way = {}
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
                self._under_way[thread] = statement

    def _after(self, conn, cursor, statement, parameters, context, executemany):
        with self._lock:
            self._under_way.pop(threading.get_ident(), None)

    def _failed(self, context) -> None:
        with self._lock:
            self._under_way.pop(threading.get_ident(), None)

    def under_way_in_threads(self) -> int:
        """Statements a thread has sent and not got back: waiting ones."""
        with self._lock:
            return len(self._under_way)

    def writes_under_way(self) -> int:
        """Of those, the ones that write: a read of a heartbeat at the same
        time does not count."""
        with self._lock:
            return sum(
                not statement.lstrip().upper().startswith("SELECT")
                for statement in self._under_way.values()
            )


class Database:
    """The app's sessions on a pool as in production, and the test's own
    connections beside that pool."""

    def __init__(self, kind: str, engine, side) -> None:
        self.kind = kind
        self.engine = engine
        self.side = side
        self.sessions = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        self.statements = Statements(engine)

    def hold_writes(self, *job_ids: int) -> Held:
        """What a progress write of these jobs waits for: SQLite's one write
        lock, on PostgreSQL the locks of their rows."""
        holder = self.side.connect()
        if self.kind == "sqlite":
            holder.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            ids = {"ids": list(job_ids)}
            for table, key in _PROGRESS_TABLES:
                holder.execute(
                    text(
                        f"SELECT {key} FROM {table} WHERE {key} = ANY(:ids) FOR UPDATE"
                    ),
                    ids,
                )

        def give_back() -> None:
            holder.rollback()
            holder.close()

        return Held(give_back)

    async def hold_every_connection(self) -> Held:
        # taken in a thread: what holds one now may need the loop to give it back
        def take_all() -> list:
            taken = []
            try:
                for _ in range(POOL_SIZE):
                    taken.append(self.engine.connect())
            except BaseException:
                for connection in taken:
                    connection.close()
                raise
            return taken

        held = await asyncio.to_thread(take_all)

        def give_back() -> None:
            for connection in held:
                connection.close()

        return Held(give_back)


def databases(kind, tmp_path, lock_wait_seconds=DEADLINE_SECONDS, *, cls=Database):
    """A `cls` on SQLite or PostgreSQL, for a fixture to yield from."""
    engines = (
        _postgres_engines(lock_wait_seconds)
        if kind == "postgresql"
        else _sqlite_engines(tmp_path, lock_wait_seconds)
    )
    with engines as (engine, side):
        yield cls(kind, engine, side)


async def until(condition, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"never: {what}"
        await asyncio.sleep(0.005)


async def ended(task, what: str):
    """What `task` returns or raises, once it has ended; a task that never
    ends fails the test and is left to the fixture that ends it."""
    done, _ = await asyncio.wait({task}, timeout=DEADLINE_SECONDS)
    assert done, f"never: {what}"
    return task.result()


async def a_while() -> None:
    """Time for something that must not happen to happen."""
    await asyncio.sleep(0.05)


async def every_thread_is_free() -> None:
    """Every thread of `run_off_loop` takes work at the same time: none is
    still at work for a job."""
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


def warnings(logs) -> list:
    return [entry for entry in logs if entry["log_level"] == "warning"]


class Output:
    """One output stream of a process the test drives: the lines it is told
    to print, read line by line (`async for`, `readline`) or in chunks
    (`read`, one line each)."""

    def __init__(self) -> None:
        self.asked = 0
        self.printed = 0
        self._lines = asyncio.Queue()
        self._ended = False

    def prints(self, line: bytes) -> None:
        self.printed += 1
        self._lines.put_nowait(line + b"\n")

    def ends(self) -> None:
        self._lines.put_nowait(None)

    def breaks(self, error: Exception) -> None:
        """The next read of it raises `error`, as a line over the stream's
        limit does."""
        self._lines.put_nowait(error)

    def has_read(self, lines: int) -> bool:
        """The job has taken that many lines and asks for the next."""
        return self.asked > lines

    async def readline(self) -> bytes:
        self.asked += 1
        if self._ended:
            return b""
        line = await self._lines.get()
        if line is None:
            self._ended = True
            return b""
        if isinstance(line, Exception):
            raise line
        return line

    async def read(self, size: int = -1) -> bytes:
        return await self.readline()

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line

    def rest(self) -> bytes:
        """What it printed and nobody read, once it has ended."""
        lines = []
        while not self._lines.empty():
            line = self._lines.get_nowait()
            if isinstance(line, bytes):
                lines.append(line)
        self._ended = True
        return b"".join(lines)


class Process:
    """A job's process: it prints what the test tells it to and runs until
    the test ends it, or the job terminates it."""

    pid = 4321

    def __init__(self) -> None:
        self.returncode = None
        self.stdin = None
        self.stdout = Output()
        self.stderr = Output()
        self.terminated = False
        self._exited = asyncio.Event()

    def exits(self, returncode: int = 0) -> None:
        if self.returncode is None:
            self.returncode = returncode
            self.stdout.ends()
            self.stderr.ends()
            self._exited.set()

    async def wait(self):
        await self._exited.wait()
        return self.returncode

    async def communicate(self, input=None):
        await self._exited.wait()
        return self.stdout.rest(), self.stderr.rest()

    def terminate(self) -> None:
        self.terminated = True
        self.exits(143)

    def kill(self) -> None:
        self.exits(137)
