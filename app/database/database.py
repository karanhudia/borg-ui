import asyncio
import concurrent.futures
import functools
import inspect
import weakref

from sqlalchemy import create_engine, event, inspect as sa_inspect, Integer, MetaData
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool
from app.config import settings
import os
from pathlib import Path

import structlog

logger = structlog.get_logger()

# Ensure database directory exists before creating engine
if settings.database_url.startswith("sqlite:///"):
    # Extract database file path from URL
    # Format: sqlite:////absolute/path/to/db.db
    db_path = settings.database_url.replace("sqlite:///", "")
    db_dir = os.path.dirname(db_path)

    # Create directory if it doesn't exist
    if db_dir and not os.path.exists(db_dir):
        Path(db_dir).mkdir(parents=True, exist_ok=True)
        print(f"Created database directory: {db_dir}")

# Create database engine with connection pooling
# Note: echo=False disables SQL query logging for performance
# Use LOG_LEVEL=DEBUG environment variable if you need to debug SQL queries
engine = create_engine(
    settings.database_url,
    poolclass=QueuePool,
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,
    echo=False,  # Always disable SQL logging for performance (creates massive log spam)
    # A failed statement's error text is logged; it must not carry the values,
    # secrets among them.
    hide_parameters=True,
)

# Enable foreign key constraints for SQLite
# This is required for CASCADE deletes to work properly
if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_conn, connection_record):
        """Configure each SQLite connection for integrity and lock tolerance."""
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        # WAL lets readers proceed without blocking the single writer, and
        # busy_timeout retries a transiently-locked write instead of raising
        # "database is locked" -- both matter under the concurrent multi-repo
        # maintenance load that a plan run creates. 5s was not enough: an
        # index run writing an archive list holds the lock for longer than
        # that, and the plan run beside it died recording why a repository
        # was busy.
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()


def _set_utc_session_timezone(dbapi_conn, connection_record):
    # SET TIME ZONE is transactional: run outside a transaction, otherwise the
    # pool's reset-on-return rollback reverts it and only the connection's
    # first checkout is UTC (every reuse falls back to the server default).
    # The SQLAlchemy recipe for SET-on-connect: flip the DBAPI connection to
    # autocommit around the statement, then restore.
    previous_autocommit = dbapi_conn.autocommit
    dbapi_conn.autocommit = True
    try:
        cursor = dbapi_conn.cursor()
        cursor.execute("SET TIME ZONE 'UTC'")
        cursor.close()
    finally:
        dbapi_conn.autocommit = previous_autocommit


def register_utc_session_timezone(target_engine) -> None:
    """Pin the session timezone to UTC on PostgreSQL connections.

    Datetime columns store naive UTC. An aware value written to
    `timestamp without time zone` is converted through the SESSION zone
    before the offset is stripped - correct only while that zone is UTC.
    Pinning it here makes the convention hold by construction instead of
    by the server's or environment's default. No-op on SQLite, whose
    storage never consults a session zone.
    """
    if target_engine.dialect.name != "postgresql":
        return
    event.listen(target_engine, "connect", _set_utc_session_timezone)


# not_null_violation and check_violation: the refusals whose detail repeats
# the row ("Failing row contains (...)", in the server's message language)
_ROW_REPEATING_SQLSTATES = frozenset({"23502", "23514"})


def _withhold_failing_row(context) -> None:
    # PostgreSQL repeats a refused row in its message, values included, and
    # the message is logged.
    orig = context.original_exception
    if getattr(orig, "sqlstate", None) not in _ROW_REPEATING_SQLSTATES:
        return
    detail = getattr(getattr(orig, "diag", None), "message_detail", None)
    if not detail:
        return
    for exc in (orig, context.sqlalchemy_exception):
        if exc is not None and exc.args and isinstance(exc.args[0], str):
            exc.args = (
                exc.args[0].replace(detail, "Failing row withheld."),
                *exc.args[1:],
            )


def register_failing_row_withholding(target_engine) -> None:
    """Keep the values of a row PostgreSQL refuses out of the error text, as
    `hide_parameters` keeps a statement's parameters out. No-op on SQLite,
    whose messages name the constraint only."""
    if target_engine.dialect.name != "postgresql":
        return
    event.listen(target_engine, "handle_error", _withhold_failing_row)


register_utc_session_timezone(engine)
register_failing_row_withholding(engine)


# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Every constraint needs a name it was given deliberately, not one the database
# happened to invent: SQLite cannot ALTER a constraint, so changing one means
# rebuilding the table and recreating the constraint by name. An unnamed
# constraint cannot be recreated, and the rebuild fails.
# "ix" reproduces the names SQLAlchemy already generates, so no index is renamed.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Create base class for models
Base = declarative_base(metadata=MetaData(naming_convention=NAMING_CONVENTION))


def declare_sqlite_autoincrement(table) -> None:
    """Declare `table` AUTOINCREMENT on SQLite if it can carry it.

    SQLite recycles the id of a deleted row unless the primary key is declared
    AUTOINCREMENT; Postgres never does. Derived from the primary key rather
    than declared per table, so ids mean the same thing on both dialects and
    neither a new model nor a migration can forget it. AUTOINCREMENT is
    invisible to reflection: a table that lacks it drifts silently, and a
    batch rebuild, which reflects the table, drops it.
    """
    pk_columns = list(table.primary_key.columns)
    if len(pk_columns) == 1 and isinstance(pk_columns[0].type, Integer):
        table.dialect_options["sqlite"]["autoincrement"] = True


def get_db():
    """Dependency to get database session"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# A request's session holds a pooled connection from its first query until it
# commits, rolls back or closes; FastAPI closes it after the response. The pool
# (10 + 20) and the worker threads (30) are both shared. A request that holds a
# connection while it waits for a worker thread, while the threads wait for
# connections, waits until the pool timeout. So does the event loop when it
# waits for a connection: most come back through request cleanup that runs on
# the loop. The helpers below keep requests and the loop out of those waits.


def queries_in_threads(handler):
    """For a coroutine handler that passes the request's session to
    `run_off_loop` and never queries on the event loop itself. Its request
    waits for one of those threads next, so it is treated as a plain `def`
    handler is: authentication gives the connection back first."""
    handler.queries_in_threads = True
    return handler


def handler_uses_session_on_loop(request) -> bool:
    """Whether the request's handler is a coroutine that takes the request's
    session itself. It queries on the event loop, after its dependencies:
    the connection the session holds saves it a checkout there. Every other
    handler runs in a worker thread, queries in threads only
    (`queries_in_threads`), or does not use that session."""
    route = request.scope.get("route")
    endpoint = getattr(route, "endpoint", None)
    if endpoint is None or not inspect.iscoroutinefunction(endpoint):
        return False
    if getattr(endpoint, "queries_in_threads", False):
        return False
    return any(dependency.call is get_db for dependency in route.dependant.dependencies)


def handler_runs_in_worker(request) -> bool:
    """Whether the request's handler queries in threads only: a plain `def`
    function, which FastAPI runs in a worker thread, or a coroutine marked
    with `queries_in_threads`. A query it makes after its dependencies never
    waits for a connection on the event loop. False when the route is not
    known."""
    route = request.scope.get("route")
    endpoint = getattr(route, "endpoint", None)
    if endpoint is None:
        return False
    return not inspect.iscoroutinefunction(endpoint) or getattr(
        endpoint, "queries_in_threads", False
    )


def end_read_keeping_loaded(db: Session, *instances) -> None:
    """End the session's read transaction and keep `instances` as loaded.

    The rollback gives the connection back to the pool until the session
    needs one again, as the repository waiter does. A plain rollback expires
    every loaded instance, and the next attribute read would query again.
    Taken out of the session for the rollback and added back, the instances
    keep their values, and the next commit still writes what is changed on
    them. An instance the session does not hold is left alone: the rollback
    does not touch it.
    """
    instances = [instance for instance in instances if instance in db]
    for instance in instances:
        db.expunge(instance)
    db.rollback()
    for instance in instances:
        db.add(instance)


def end_read_loaded(db: Session, *instances) -> None:
    """`end_read_keeping_loaded`, for instances the caller reads next where
    it must not query (on the event loop, with no connection held): one that
    a commit or a rollback before this has expired is loaded first, while
    the session still may query."""
    for instance in instances:
        if instance in db and sa_inspect(instance).expired:
            db.refresh(instance)
    end_read_keeping_loaded(db, *instances)


def ends_read_on_return(handler):
    """For a plain `def` handler: end its session's transaction when it
    returns. FastAPI validates the response of a `def` handler in another
    shared worker thread and closes the session only after that, so the
    request would wait for that thread while holding its connection. The
    handler returns values, not rows that still need the session.

    When it raises as well: a lock it took would stay until the session is
    closed, and the event loop has to take a turn for that."""

    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        finally:
            for value in kwargs.values():
                if isinstance(value, Session):
                    value.rollback()

    return wrapper


def checkout_can_wait(bind) -> bool:
    """Whether a checkout from `bind` can wait for a connection. Only a
    QueuePool makes it wait. The other pools (in tests) share one connection,
    keep one per thread or open a new one: they never wait, and some must not
    hand a connection to another thread."""
    return isinstance(getattr(bind, "pool", None), QueuePool)


# Threads of their own for `run_off_loop`; its callers wait for one at a time.
_OFF_LOOP_WORKERS = 4
_OFF_LOOP_THREADS = concurrent.futures.ThreadPoolExecutor(
    max_workers=_OFF_LOOP_WORKERS, thread_name_prefix="db-off-loop"
)


async def run_off_loop(function, *args):
    """Run `function` in a thread and return its result, for blocking database
    work of code on the event loop: on the loop, a wait for a pooled connection
    holds every request. The thread is not one of AnyIO's worker threads,
    which the requests holding the connections may wait for. A caller that is
    cancelled meanwhile still waits for the thread to finish before it goes
    on, so its cleanup never runs while the thread is still at work."""
    work = _OFF_LOOP_THREADS.submit(function, *args)
    try:
        return await asyncio.shield(asyncio.wrap_future(work))
    except asyncio.CancelledError:
        # `work` itself cannot be cancelled once it runs: wait for the thread.
        while not work.done():
            try:
                await asyncio.shield(asyncio.wrap_future(work))
            except (asyncio.CancelledError, Exception):
                pass
        raise


async def run_transaction_off_loop(db: Session, work, *args, keep=()):
    """Run `work(*args)`, which uses `db`, in a thread of `run_off_loop` and
    end `db`'s transaction there, whether `work` returns or raises: a lock it
    took is never kept across a turn of the loop (on SQLite the write lock is
    the database's only one, and a write on the loop would wait for a thread
    that waits for the loop), and no connection is held while the caller
    awaits something else. `work` commits what it wants kept and returns
    plain values: what it loaded expires with the transaction, and reading it
    on the loop would query there again.

    Unless the caller names it in `keep`: those instances stay loaded when
    `work` returns, also when it left them expired (a commit, or a rollback
    after a failed query it caught). When it raises they expire with the
    rest: a caller must not read them on the loop then.

    A pool of the tests keeps its connection in its thread; there `work`
    runs here, ended the same way."""

    def ended():
        try:
            result = work(*args)
            end_read_loaded(db, *keep)
        except BaseException:
            db.rollback()
            raise
        return result

    if checkout_can_wait(db.get_bind()):
        return await run_off_loop(ended)
    return ended()


async def check_out_off_loop(db: Session) -> None:
    """Give `db` its connection in a thread of `run_off_loop`, for code that
    goes on to query through `db` on the event loop: the loop does not wait
    for the checkout. The session then holds the connection until that
    code's first commit or rollback, as a session does whose first query ran
    on the loop; a query after that checks out where it runs."""
    if checkout_can_wait(db.get_bind()):
        await run_off_loop(db.connection)


# What running jobs report while their processes run must not take every
# thread of `run_off_loop` from the rest (the runner's tick, requests), each
# turn waiting for a lock of the database. So many job turns are in threads
# at a time; a further one waits for its place on the loop, where a wait
# takes no thread.
_JOB_TURN_WORKERS = _OFF_LOOP_WORKERS - 1
_job_turn_places = weakref.WeakKeyDictionary()


def _job_turn_place() -> asyncio.Semaphore:
    # One per event loop: an asyncio primitive belongs to the loop it waits
    # on. It lives while a turn holds or waits for a place. With none a new
    # one is as good, and one that stayed would keep its loop when that is
    # closed.
    loop = asyncio.get_running_loop()
    known = _job_turn_places.get(loop)
    places = known() if known is not None else None
    if places is None:
        places = asyncio.Semaphore(_JOB_TURN_WORKERS)
        _job_turn_places[loop] = weakref.ref(places)
    return places


class _TurnMissed:
    def __repr__(self) -> str:
        return "TURN_MISSED"

    def __bool__(self) -> bool:
        return False


# What a turn of `JobSessionTurns` returns when it failed.
TURN_MISSED = _TurnMissed()


class JobSessionTurns:
    """A job's periodic use of its own session while its process runs: the
    progress write, the cancellation heartbeat's read, the reads of its MQTT
    state sync. Each turn runs in a thread of `run_off_loop` and ends the
    session's transaction there, so the event loop waits neither for a
    pooled connection nor for a lock of the database, and the session holds
    no connection between two turns.

    The turns of one job run one at a time: its coroutines share the
    session, which must not be used from two threads at once. For the same
    reason nothing on the loop touches the session or its rows while turns
    may run: a turn is handed plain values and returns plain values.

    Every turn is best effort. One that fails has rolled back in its thread
    and leaves the session usable: it is logged, `TURN_MISSED` is returned,
    and the job goes on. What a turn could not write the next one writes,
    and the terminal state is written by the job itself, after the last
    turn.

    A turn has ended before whoever awaits it goes on, also when that
    caller is cancelled meanwhile (`run_off_loop` waits for its thread).
    `settle` gives a turn begun with `start` the same order: awaited before
    the job's next own write, nothing of a turn lands after that write.

    `log_context` names the job in what is logged."""

    HEARTBEAT_MISSES_BEFORE_WARNING = 3

    def __init__(self, db: Session, **log_context):
        self._db = db
        self._log_context = log_context
        self._one_at_a_time = asyncio.Lock()
        self._started = None
        self._to_follow = None
        self._heartbeat_misses = 0
        # `follow` is at its end: nothing more is begun with `start`, and
        # then no turn is made at all
        self._closing = False
        self._over = False

    async def _turn(self, work, args):
        """`(result, None)`, or `(TURN_MISSED, why)`; without a `why` for a
        turn that comes when `follow` has ended, which is not made."""
        if self._over:
            return TURN_MISSED, None
        # The place is given back when the thread has ended, also for a
        # caller that is cancelled meanwhile.
        async with self._one_at_a_time, _job_turn_place():
            if self._over:
                # it waited for its turn while `follow` ended
                return TURN_MISSED, None
            try:
                return await run_transaction_off_loop(self._db, work, *args), None
            except Exception as exc:
                return TURN_MISSED, f"{type(exc).__name__}: {exc}"

    async def attempt(self, work, *args):
        """One turn: `work(*args)` in a thread, and what it returns, or
        `TURN_MISSED`. `work` commits what it wants kept."""
        result, why = await self._turn(work, args)
        if result is TURN_MISSED and why is not None:
            logger.warning(
                "Job's periodic database turn failed",
                reason=why,
                **self._log_context,
            )
        return result

    async def heartbeat(self, work, *args):
        """`attempt` for the read that lets the job hear of a cancel
        request. A single miss costs nothing, the next read sees it. While
        the reads keep missing the job cannot hear of it, so the run of
        misses is logged as a warning, once."""
        result, why = await self._turn(work, args)
        if result is TURN_MISSED and why is None:
            return result
        if result is TURN_MISSED:
            self._heartbeat_misses += 1
            if self._heartbeat_misses == self.HEARTBEAT_MISSES_BEFORE_WARNING:
                logger.warning(
                    "Job's cancellation heartbeat keeps missing; a cancel "
                    "request it reads from the database is not seen until "
                    "it reads again",
                    misses=self._heartbeat_misses,
                    reason=why,
                    **self._log_context,
                )
            else:
                logger.debug(
                    "Job's cancellation heartbeat missed",
                    reason=why,
                    **self._log_context,
                )
            return result
        if self._heartbeat_misses >= self.HEARTBEAT_MISSES_BEFORE_WARNING:
            logger.info(
                "Job's cancellation heartbeat reads again",
                misses=self._heartbeat_misses,
                **self._log_context,
            )
        self._heartbeat_misses = 0
        return result

    def start(self, turn) -> None:
        """Begin `turn()`, a coroutine that makes a turn, without waiting
        for it. `turn` is called here, so what it takes along is what is
        current now. While one begun before has not ended, `turn` follows
        it instead, in place of one that was to follow, and is called when
        its time comes: the job has one such turn under way and one to
        follow at most, however often it starts one, and the last one
        started always is made."""
        if self._closing:
            return
        if self._started is not None and not self._started.done():
            self._to_follow = turn
            return
        self._to_follow = None
        self._started = asyncio.ensure_future(self._make_started(turn()))

    async def _make_started(self, begun) -> None:
        while begun is not None:
            try:
                await begun
            except Exception as exc:
                logger.warning(
                    "Job's periodic database turn failed outside its thread",
                    reason=f"{type(exc).__name__}: {exc}",
                    **self._log_context,
                )
            turn, self._to_follow = self._to_follow, None
            begun = turn() if turn is not None else None

    async def settle(self) -> None:
        """Wait until the turns begun with `start` have ended, the one to
        follow included. A caller that is cancelled meanwhile still waits
        for them before it goes on."""
        task = self._started
        if task is None:
            return
        try:
            # `wait` does not cancel the turn with its caller
            await asyncio.wait({task})
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    pass
            raise

    async def write(self, job, values: "JobLiveValues"):
        """One turn that puts `values` on `job`, a row (or a facade over
        rows) of this session, and commits them: `attempt`."""
        return await self.attempt(_put_and_commit, self._db, job, values)

    def start_write(self, job, values: "JobLiveValues") -> None:
        """`start` a `write` of `values` as they are now."""
        self.start(lambda: self.write(job, values.copy()))

    async def follow(self, *coroutines, stop=None, last=None, strict=False) -> list:
        """Await the coroutines that follow the job's process while it runs
        (its output, its heartbeat) and return what they returned, an
        exception one of them raised in its place. With `strict` the first
        such exception is raised instead, as from a plain `asyncio.gather`,
        which leaves the other coroutines running: they go on reading
        their streams.

        A caller that is cancelled meanwhile awaits `stop()` at once, which
        ends the process, and only then waits for the coroutines it cancels:
        one may be in a turn, which ends with its thread, and the process must
        not run on unread for as long as that waits for the database. It waits
        for them also when it is cancelled once more, and raises the
        cancellation. `stop()` itself is awaited as the services awaited the
        end of their process before: a further cancellation ends that wait.

        Either way the turns begun with `start` are settled before this
        returns or raises, and `last()` is awaited after them, the job's last
        turn (its final progress), also for a caller that is cancelled while
        it waits for them; what a failure left running is ended then too.
        No turn is made after that: the session is its caller's alone again,
        and a coroutine that outlives this finds its turns missed."""
        tasks = [asyncio.ensure_future(coroutine) for coroutine in coroutines]
        running = asyncio.gather(*tasks, return_exceptions=not strict)
        # What it raises is raised below, or the caller is cancelled and
        # raises that: the loop has nothing to report as never retrieved.
        running.add_done_callback(lambda done: done.cancelled() or done.exception())

        async def end_them() -> None:
            for task in tasks:
                task.cancel()
            try:
                if stop is not None:
                    await stop()
            finally:
                while not all(task.done() for task in tasks):
                    try:
                        await asyncio.wait(tasks)
                    except asyncio.CancelledError:
                        pass

        try:
            # Shielded: a cancellation is raised here at once, not when the
            # coroutines have ended.
            return await asyncio.shield(running)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                await end_them()
            # else one of the coroutines was cancelled, not this caller
            # (strict): raised as its failure would be
            raise
        finally:
            # A coroutine that still runs (strict, after a failure) begins
            # no further turn from here on: the wait below ends.
            self._closing = True
            try:
                try:
                    await self.settle()
                finally:
                    try:
                        if last is not None:
                            await last()
                    finally:
                        await self._end()
            except asyncio.CancelledError:
                # cancelled only now: what a failure left running ends too
                if not all(task.done() for task in tasks):
                    await end_them()
                raise

    async def _end(self) -> None:
        """No turn is made from here on. One that is in its thread still,
        of a coroutine that outlives `follow`, is waited for, also by a
        caller that is cancelled meanwhile."""
        self._over = True
        try:
            async with self._one_at_a_time:
                pass
        except asyncio.CancelledError:
            while self._one_at_a_time.locked():
                try:
                    async with self._one_at_a_time:
                        pass
                except asyncio.CancelledError:
                    pass
            raise


def _put_and_commit(db: Session, job, values: "JobLiveValues") -> None:
    values.apply_to(job)
    db.commit()


class JobLiveValues:
    """Plain copies of some of a job's values, which code on the event loop
    reads and sets while the job's process runs: its rows belong to the
    turns then (`JobSessionTurns`). A turn gets a `copy`, taken when it is
    begun, and puts it on the rows with `apply_to`; so does the job after
    its last turn. Only what was set here is put on the rows: a value the
    loop never set stays as the rows have it."""

    def __init__(self, job, *names: str):
        object.__setattr__(self, "_names", names)
        object.__setattr__(self, "_set", set())
        for name in names:
            object.__setattr__(self, name, getattr(job, name))

    def __setattr__(self, name: str, value) -> None:
        if name in self._names:
            self._set.add(name)
        object.__setattr__(self, name, value)

    def apply_to(self, job) -> None:
        for name in self._names:
            if name in self._set:
                setattr(job, name, getattr(self, name))

    def copy(self) -> "JobLiveValues":
        snapshot = object.__new__(type(self))
        snapshot.__dict__.update(self.__dict__)
        snapshot.__dict__["_set"] = set(self._set)
        return snapshot


async def connect_off_loop(engine):
    """A connection checked out from `engine` by `run_off_loop`. A session
    bound to it keeps it across its commits, so none of its statements waits
    for a checkout on the loop. Closed again if the caller is cancelled while
    it is checked out."""
    connection = None

    def connect():
        nonlocal connection
        connection = engine.connect()

    try:
        await run_off_loop(connect)
    except BaseException:
        if connection is not None:
            connection.close()
        raise
    return connection
