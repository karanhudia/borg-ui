"""A running job's periodic database work takes its turns in threads.

`JobSessionTurns` runs each periodic use of a job's session (progress write,
cancellation heartbeat, state sync) in a thread of `run_off_loop`, one at a
time per job, best effort, and the jobs together never in every one of those
threads at once. `follow` awaits what follows the job's process and keeps the
order of its end: the process is stopped first, the turns are settled, the
last one is made.

The waits are laid out with work that stays in its thread until the test lets
it go. No test depends on how long anything takes: a deadline only ends a
test that would otherwise hang.
"""

import asyncio
import gc
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool
from structlog.testing import capture_logs

import app.database.database as database
from app.database.database import (
    TURN_MISSED,
    JobLiveValues,
    JobSessionTurns,
    run_off_loop,
)

# Ends a test that hangs; nothing waits this long when the code is right.
DEADLINE_SECONDS = 10


@pytest.fixture
def sessions(tmp_path):
    """Sessions on a pool whose checkouts can wait, as in production: only
    there a turn goes to a thread."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'turns.db'}",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
    )
    try:
        yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    finally:
        engine.dispose()


class Gate:
    """Work that stays in its thread until the test opens the gate."""

    def __init__(self) -> None:
        self._open = threading.Event()
        self._count = threading.Lock()
        self.entered = 0

    def work(self, value=None):
        with self._count:
            self.entered += 1
        assert self._open.wait(DEADLINE_SECONDS), "the gate was never opened"
        return value

    def open(self) -> None:
        self._open.set()


@pytest.fixture
def gate():
    gate = Gate()
    yield gate
    gate.open()  # a failed test leaves no thread waiting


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
    still at work for a turn."""
    together = threading.Barrier(database._OFF_LOOP_WORKERS)
    await asyncio.wait_for(
        asyncio.gather(
            *[
                run_off_loop(together.wait, DEADLINE_SECONDS)
                for _ in range(database._OFF_LOOP_WORKERS)
            ]
        ),
        DEADLINE_SECONDS * 2,
    )


async def test_a_turn_runs_in_a_thread_and_gives_the_connection_back(sessions):
    loop_thread = threading.get_ident()
    with sessions() as db:
        turns = JobSessionTurns(db)

        def work(value):
            return threading.get_ident(), db.execute(text("SELECT :v"), {"v": value})

        thread, rows = await turns.attempt(work, 7)

        assert thread != loop_thread
        assert not db.in_transaction()
        assert db.get_bind().pool.checkedout() == 0


async def test_the_turns_of_one_job_run_one_at_a_time(sessions, gate):
    with sessions() as db:
        turns = JobSessionTurns(db)
        order = []

        def second():
            order.append("second")

        first = asyncio.ensure_future(turns.attempt(gate.work, "first"))
        await _until(lambda: gate.entered == 1, "the first turn is in its thread")
        waiting = asyncio.ensure_future(turns.attempt(second))
        await _a_while()

        assert order == [] and not waiting.done()

        gate.open()
        assert await first == "first"
        await waiting
        assert order == ["second"]


async def test_a_failed_turn_is_missed_and_leaves_the_session_usable(sessions):
    with sessions() as db:
        db.execute(text("CREATE TABLE written (id INTEGER)"))
        db.commit()
        turns = JobSessionTurns(db, job_id=7)

        def failing():
            db.execute(text("INSERT INTO written VALUES (1)"))
            db.execute(text("SELECT * FROM no_such_table"))

        with capture_logs() as logs:
            assert await turns.attempt(failing) is TURN_MISSED

        [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
        assert warning["job_id"] == 7
        assert "no_such_table" in warning["reason"]
        assert not db.in_transaction()
        with sessions() as other:
            # what the turn wrote before it failed is rolled back
            assert other.execute(text("SELECT count(*) FROM written")).scalar() == 0
        assert await turns.attempt(lambda: db.execute(text("SELECT 1")).scalar()) == 1


async def test_a_started_turn_is_not_waited_for_and_the_last_one_follows_it(
    sessions, gate
):
    with sessions() as db:
        turns = JobSessionTurns(db)
        written = []

        def write(value):
            async def turn():
                written.append(await turns.attempt(gate.work, value))

            return turn

        turns.start(write("first"))
        await _until(lambda: gate.entered == 1, "the started turn is in its thread")

        # still under way: none of these is begun, and each takes the place
        # of the one before
        for value in ("second", "third", "last"):
            turns.start(write(value))
        await _a_while()
        assert gate.entered == 1 and written == []

        gate.open()
        await turns.settle()
        assert written == ["first", "last"]

        # all have ended: the next one is begun at once again
        turns.start(write("next"))
        await turns.settle()
        assert written == ["first", "last", "next"]


async def test_settle_waits_for_the_turn_that_follows(sessions, gate):
    with sessions() as db:
        turns = JobSessionTurns(db)
        events = []

        def write(value):
            async def turn():
                await turns.attempt(gate.work)
                events.append(value)

            return turn

        async def job():
            await turns.settle()
            events.append("job went on")

        turns.start(write("first"))
        turns.start(write("follows"))
        settling = asyncio.ensure_future(job())
        await _until(lambda: gate.entered == 1, "the started turn is in its thread")
        await _a_while()
        assert events == []

        gate.open()
        await settling
        assert events == ["first", "follows", "job went on"]


async def test_settle_waits_for_the_started_turn_when_its_caller_is_cancelled(
    sessions, gate
):
    with sessions() as db:
        turns = JobSessionTurns(db)
        events = []

        def work():
            gate.work()
            events.append("turn ended")

        async def write():
            await turns.attempt(work)

        async def job():
            try:
                await turns.settle()
            finally:
                events.append("job went on")

        turns.start(write)
        await _until(lambda: gate.entered == 1, "the started turn is in its thread")
        settling = asyncio.ensure_future(job())
        await _a_while()
        settling.cancel()
        await _a_while()

        assert not settling.done() and events == []

        gate.open()
        with pytest.raises(asyncio.CancelledError):
            await settling
        assert events == ["turn ended", "job went on"]


async def test_a_cancelled_caller_waits_for_its_turn(sessions, gate):
    with sessions() as db:
        turns = JobSessionTurns(db)
        caller = asyncio.ensure_future(turns.attempt(gate.work))
        await _until(lambda: gate.entered == 1, "the turn is in its thread")

        caller.cancel()
        await _a_while()
        assert not caller.done()

        gate.open()
        with pytest.raises(asyncio.CancelledError):
            await caller

        # and the turn counts as ended: the session takes the next one
        assert await turns.attempt(lambda: "next") == "next"


async def test_settle_without_a_started_turn_returns(sessions):
    with sessions() as db:
        await JobSessionTurns(db).settle()


async def test_a_started_turn_that_fails_outside_its_thread_is_logged(sessions):
    with sessions() as db:
        turns = JobSessionTurns(db, job_id=7)

        async def write():
            raise ValueError("not a database error")

        ran = []

        async def next_write():
            ran.append("next")

        with capture_logs() as logs:
            turns.start(write)
            turns.start(next_write)
            await turns.settle()

        [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
        assert warning["job_id"] == 7
        assert "not a database error" in warning["reason"]
        # and the one that follows is made all the same
        assert ran == ["next"]


async def test_job_turns_never_take_every_thread(sessions, gate):
    """More jobs than threads, each with a turn that waits in its thread:
    one thread stays free for other work, and the turns beyond the bound
    wait for their place on the loop."""
    jobs = database._OFF_LOOP_WORKERS + 2
    open_sessions = [sessions() for _ in range(jobs)]
    try:
        turns = [JobSessionTurns(db, job_id=n) for n, db in enumerate(open_sessions)]
        attempts = [
            asyncio.ensure_future(job.attempt(gate.work, n))
            for n, job in enumerate(turns)
        ]
        await _until(
            lambda: gate.entered == database._JOB_TURN_WORKERS,
            "the turns within the bound are in their threads",
        )
        await _a_while()

        assert gate.entered == database._JOB_TURN_WORKERS
        assert not any(attempt.done() for attempt in attempts)
        # other work gets a thread while they wait
        assert (
            await asyncio.wait_for(run_off_loop(lambda: "other work"), DEADLINE_SECONDS)
            == "other work"
        )

        gate.open()
        # none is left out: each takes its turn when a place is free
        assert await asyncio.gather(*attempts) == list(range(jobs))
    finally:
        gate.open()
        for db in open_sessions:
            db.close()


async def test_the_bound_counts_a_turn_until_its_thread_has_ended(sessions, gate):
    """A cancelled caller's turn still has its thread."""
    bound = database._JOB_TURN_WORKERS
    open_sessions = [sessions() for _ in range(bound + 1)]
    try:
        turns = [JobSessionTurns(db) for db in open_sessions]
        held = [asyncio.ensure_future(job.attempt(gate.work)) for job in turns[:bound]]
        await _until(lambda: gate.entered == bound, "the turns are in their threads")
        ran = []
        next_one = asyncio.ensure_future(turns[bound].attempt(ran.append, "ran"))

        for attempt in held:
            attempt.cancel()
        await _a_while()
        assert ran == [] and not next_one.done()

        gate.open()
        await asyncio.gather(*held, return_exceptions=True)
        await next_one
        assert ran == ["ran"]
        await _every_thread_is_free()
    finally:
        gate.open()
        for db in open_sessions:
            db.close()


async def test_a_turn_cancelled_while_it_waits_for_a_place_never_runs(sessions, gate):
    bound = database._JOB_TURN_WORKERS
    open_sessions = [sessions() for _ in range(bound + 1)]
    try:
        turns = [JobSessionTurns(db) for db in open_sessions]
        held = [asyncio.ensure_future(job.attempt(gate.work)) for job in turns[:bound]]
        await _until(lambda: gate.entered == bound, "the turns are in their threads")
        ran = []
        waiting = asyncio.ensure_future(turns[bound].attempt(ran.append, "ran"))
        await _a_while()

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        gate.open()
        await asyncio.gather(*held)
        await _every_thread_is_free()
        assert ran == []
        # and it gave up no place it did not have
        assert await asyncio.gather(*[job.attempt(lambda: "ran") for job in turns]) == [
            "ran"
        ] * (bound + 1)
    finally:
        gate.open()
        for db in open_sessions:
            db.close()


async def test_the_heartbeat_warns_once_for_a_run_of_misses(sessions):
    with sessions() as db:
        turns = JobSessionTurns(db, job_id=7, job_type="backup")

        def failing():
            db.execute(text("SELECT * FROM no_such_table"))

        def reading():
            return db.execute(text("SELECT 'running'")).scalar()

        with capture_logs() as logs:
            for _ in range(5):
                assert await turns.heartbeat(failing) is TURN_MISSED
            assert await turns.heartbeat(reading) == "running"
            for _ in range(JobSessionTurns.HEARTBEAT_MISSES_BEFORE_WARNING):
                assert await turns.heartbeat(failing) is TURN_MISSED

        warnings = [entry for entry in logs if entry["log_level"] == "warning"]
        assert [entry["misses"] for entry in warnings] == [
            JobSessionTurns.HEARTBEAT_MISSES_BEFORE_WARNING
        ] * 2
        assert all(
            entry["job_id"] == 7
            and entry["job_type"] == "backup"
            and "no_such_table" in entry["reason"]
            for entry in warnings
        )


async def test_a_heartbeat_that_reads_again_in_time_is_not_a_warning(sessions):
    with sessions() as db:
        turns = JobSessionTurns(db)

        def failing():
            db.execute(text("SELECT * FROM no_such_table"))

        with capture_logs() as logs:
            for _ in range(4):
                for _ in range(JobSessionTurns.HEARTBEAT_MISSES_BEFORE_WARNING - 1):
                    assert await turns.heartbeat(failing) is TURN_MISSED
                assert await turns.heartbeat(lambda: "running") == "running"

        assert [entry for entry in logs if entry["log_level"] == "warning"] == []


async def test_a_pool_that_cannot_wait_takes_the_turn_where_it_is(tmp_path):
    """The pools of the tests keep their connection in its thread."""
    engine = create_engine(f"sqlite:///{tmp_path / 'inline.db'}", poolclass=StaticPool)
    loop_thread = threading.get_ident()
    try:
        with sessionmaker(bind=engine)() as db:
            turns = JobSessionTurns(db)

            def work():
                db.execute(text("SELECT 1"))
                return threading.get_ident()

            assert await turns.attempt(work) == loop_thread
            assert not db.in_transaction()
    finally:
        engine.dispose()


# --- following the job's process ---------------------------------------------


class Row:
    """In place of a job's row: what was put on it, and in which thread."""

    def __init__(self) -> None:
        self.progress = 0
        self.message = None
        self.set_in = []

    def __setattr__(self, name, value):
        if name in ("progress", "message") and "set_in" in self.__dict__:
            self.set_in.append(threading.get_ident())
        object.__setattr__(self, name, value)


async def test_live_values_are_copied_from_the_job_and_put_back():
    row = Row()
    row.progress, row.message = 10, "ten"

    live = JobLiveValues(row, "progress", "message")
    snapshot = live.copy()
    live.progress, live.message = 20, "twenty"

    assert (row.progress, row.message) == (10, "ten")
    assert (snapshot.progress, snapshot.message) == (10, "ten")
    live.apply_to(row)
    assert (row.progress, row.message) == (20, "twenty")


async def test_live_values_put_back_only_what_was_set():
    """A value the loop never set stays as the row has it: what another
    session wrote meanwhile is not overwritten with what was read at the
    start, and a facade that reads an empty value as 0 does not store 0."""
    row = Row()
    row.progress, row.message = 10, "ten"
    live = JobLiveValues(row, "progress", "message")
    untouched = live.copy()
    live.progress = 20
    with_progress = live.copy()
    live.message = "later"

    row.progress, row.message = 11, "set elsewhere"
    untouched.apply_to(row)
    assert (row.progress, row.message) == (11, "set elsewhere")
    with_progress.apply_to(row)
    assert (row.progress, row.message) == (20, "set elsewhere")
    live.apply_to(row)
    assert (row.progress, row.message) == (20, "later")


async def test_a_write_puts_the_values_on_the_job_in_a_thread(sessions):
    loop_thread = threading.get_ident()
    row = Row()
    with sessions() as db:
        turns = JobSessionTurns(db)
        live = JobLiveValues(row, "progress", "message")
        live.progress = 30

        assert await turns.write(row, live.copy()) is not TURN_MISSED

        assert row.progress == 30
        assert row.set_in and loop_thread not in row.set_in
        assert not db.in_transaction()


async def test_a_started_write_carries_what_was_current_when_it_was_started(
    sessions, gate
):
    row = Row()
    with sessions() as db:
        turns = JobSessionTurns(db)
        live = JobLiveValues(row, "progress", "message")
        under_way = asyncio.ensure_future(turns.attempt(gate.work))
        await _until(lambda: gate.entered == 1, "a turn is in its thread")

        live.progress = 40
        turns.start_write(row, live)
        live.progress = 50
        gate.open()
        await under_way
        await turns.settle()

        assert row.progress == 40


async def test_follow_returns_what_the_coroutines_return_or_raise(sessions):
    async def returns():
        return "read"

    async def raises():
        raise RuntimeError("the stream broke")

    with sessions() as db:
        results = await JobSessionTurns(db).follow(returns(), raises())

    assert results[0] == "read"
    assert isinstance(results[1], RuntimeError)


async def test_follow_makes_the_last_turn_after_the_started_ones(sessions, gate):
    order = []

    async def stream(turns):
        turns.start(lambda: turns.attempt(lambda: order.append(gate.work("started"))))

    async def last():
        order.append("last")

    with sessions() as db:
        turns = JobSessionTurns(db)
        following = asyncio.ensure_future(turns.follow(stream(turns), last=last))
        await _until(lambda: gate.entered == 1, "the started turn is in its thread")
        await _a_while()
        assert not following.done()
        assert order == []

        gate.open()
        await following

    assert order == ["started", "last"]


async def test_a_cancelled_follow_stops_the_process_before_it_waits_for_a_turn(
    sessions, gate
):
    """One of the coroutines is in a turn, which ends with its thread. The
    process is stopped at once; the caller is cancelled only when the turn
    has ended, the started ones are settled and the last one is made."""
    order = []

    async def heartbeat(turns):
        await turns.attempt(gate.work)
        order.append("turn ended")

    async def stop():
        order.append("stopped")

    async def last():
        order.append("last")

    with sessions() as db:
        turns = JobSessionTurns(db)
        following = asyncio.ensure_future(
            turns.follow(heartbeat(turns), stop=stop, last=last)
        )
        await _until(lambda: gate.entered == 1, "the heartbeat is in its thread")

        following.cancel()
        await _until(lambda: order == ["stopped"], "the process is stopped")
        await _a_while()
        assert not following.done()

        # cancelled once more while it waits: it still waits
        following.cancel()
        await _a_while()
        assert not following.done()

        gate.open()
        with pytest.raises(asyncio.CancelledError):
            await following

    # the heartbeat was cancelled in its turn: it did not go on after it
    assert order == ["stopped", "last"]
    await _every_thread_is_free()


async def test_a_cancelled_follow_waits_for_the_turn_when_stopping_fails(
    sessions, gate
):
    async def heartbeat(turns):
        await turns.attempt(gate.work)

    async def stop():
        raise RuntimeError("the process is gone")

    made = []

    async def last():
        made.append("last")

    with sessions() as db:
        turns = JobSessionTurns(db)
        following = asyncio.ensure_future(
            turns.follow(heartbeat(turns), stop=stop, last=last)
        )
        await _until(lambda: gate.entered == 1, "the heartbeat is in its thread")

        following.cancel()
        await _a_while()
        assert not following.done()

        gate.open()
        with pytest.raises(RuntimeError, match="the process is gone"):
            await following

    assert made == ["last"]
    await _every_thread_is_free()


async def test_a_strict_follow_raises_the_first_failure_and_ends_the_turns(
    sessions, gate
):
    """One of the coroutines fails while another reads on, in a turn of its
    own just then. The failure is raised without waiting for the other
    coroutine, as from a plain `gather`, but not before that turn has left
    its thread: the caller handles the failure with the session to itself.
    The other coroutine runs on and finds its further turns missed."""
    order = []
    in_turn = asyncio.Event()
    read_on = asyncio.Event()

    def in_its_thread():
        gate.work()
        order.append("the turn left its thread")

    async def fails():
        await in_turn.wait()
        raise ValueError("the stream broke")

    async def reads_on(turns):
        in_turn.set()
        await turns.attempt(in_its_thread)
        await read_on.wait()
        missed = await turns.attempt(lambda: order.append("a turn after the end"))
        turns.start(lambda: turns.attempt(lambda: order.append("started")))
        await turns.settle()
        return missed

    with sessions() as db:
        turns = JobSessionTurns(db)
        other = asyncio.ensure_future(reads_on(turns))
        with capture_logs() as logs:
            following = asyncio.ensure_future(
                turns.follow(
                    fails(),
                    other,
                    last=lambda: turns.attempt(lambda: order.append("last")),
                    strict=True,
                )
            )
            await _until(lambda: gate.entered == 1, "the other one is in its turn")
            await _a_while()
            assert not following.done()

            gate.open()
            with pytest.raises(ValueError, match="the stream broke"):
                await following
            assert order == ["the turn left its thread", "last"]
            assert not other.done()

            read_on.set()
            assert await other is TURN_MISSED

    assert order == ["the turn left its thread", "last"]
    assert logs == []
    await _every_thread_is_free()


async def test_no_turn_is_made_after_follow(sessions):
    made = []

    async def stream(turns):
        made.append(await turns.attempt(lambda: "while followed"))

    with sessions() as db:
        turns = JobSessionTurns(db)
        await turns.follow(stream(turns))

        with capture_logs() as logs:
            made.append(await turns.attempt(lambda: "after"))
            made.append(await turns.heartbeat(lambda: "after"))
            turns.start(lambda: turns.attempt(lambda: made.append("started")))
            await turns.settle()

    assert made == ["while followed", TURN_MISSED, TURN_MISSED]
    assert logs == []


@pytest.mark.parametrize("turns_of_the_loop", range(6))
async def test_a_cancelled_follow_leaves_no_coroutine_running(
    sessions, turns_of_the_loop
):
    """A coroutine has failed and the caller is cancelled around the moment
    it would see that, before or after: when the cancellation is what it
    raises, it has ended the other coroutines too, also the ones the
    failure alone would have left running."""
    ended = []

    async def fails():
        raise ValueError("the stream broke")

    async def reads_on():
        try:
            await asyncio.Event().wait()
        finally:
            ended.append("the other one")

    with sessions() as db:
        failing = asyncio.ensure_future(fails())
        other = asyncio.ensure_future(reads_on())
        following = asyncio.ensure_future(
            JobSessionTurns(db).follow(failing, other, strict=True)
        )
        while not failing.done():
            await asyncio.sleep(0)
        for _ in range(turns_of_the_loop):
            await asyncio.sleep(0)
        following.cancel()
        await asyncio.wait({following}, timeout=DEADLINE_SECONDS)

        assert following.done()
        if following.cancelled():
            assert ended == ["the other one"]
        else:
            # it had raised the failure already: as from a plain gather
            assert isinstance(following.exception(), ValueError)
            assert not other.done()
            other.cancel()
            await asyncio.wait({other})


async def test_a_failure_is_raised_though_the_other_coroutine_keeps_starting_turns(
    sessions, gate
):
    """A coroutine fails while the other one goes on starting writes, faster
    than they are made. The one under way and the one that follows it are
    made, and no more: the failure does not wait for the stream to go
    quiet."""
    made = []
    failing = asyncio.Event()

    async def fails():
        await failing.wait()
        raise ValueError("the stream broke")

    async def keeps_starting(turns):
        turns.start(lambda: turns.attempt(lambda: made.append(gate.work("first"))))
        while True:
            turns.start(lambda: turns.attempt(lambda: made.append("later")))
            await asyncio.sleep(0)

    with sessions() as db:
        turns = JobSessionTurns(db)
        other = asyncio.ensure_future(keeps_starting(turns))
        following = asyncio.ensure_future(turns.follow(fails(), other, strict=True))
        await _until(lambda: gate.entered == 1, "the first write is in its thread")
        failing.set()
        await _a_while()
        assert not following.done()

        gate.open()
        done, _ = await asyncio.wait({following}, timeout=DEADLINE_SECONDS)
        assert done, "the failure waits for a stream that keeps writing"
        assert isinstance(following.exception(), ValueError)
        assert made == ["first", "later"]

        await _a_while()
        assert made == ["first", "later"]
        other.cancel()
        await asyncio.wait({other})
    await _every_thread_is_free()


async def test_a_follow_cancelled_at_its_end_ends_what_a_failure_left_running(
    sessions, gate
):
    """A coroutine has failed while a started write is in its thread, and
    the caller is cancelled while it waits for that write: the other
    coroutine, which the failure alone leaves running, is ended too, and
    the caller is cancelled only when the write has left its thread."""
    order = []
    in_turn = asyncio.Event()

    def in_its_thread():
        gate.work()
        order.append("the write left its thread")

    async def fails():
        await in_turn.wait()
        raise ValueError("the stream broke")

    async def reads_on(turns):
        turns.start(lambda: turns.attempt(in_its_thread))
        in_turn.set()
        try:
            await asyncio.Event().wait()
        finally:
            order.append("the other one ended")

    with sessions() as db:
        turns = JobSessionTurns(db)
        other = asyncio.ensure_future(reads_on(turns))
        following = asyncio.ensure_future(turns.follow(fails(), other, strict=True))
        await _until(lambda: gate.entered == 1, "the write is in its thread")
        await _until(lambda: turns._closing, "it has seen the failure")
        assert not following.done()

        following.cancel()
        await _a_while()
        assert not following.done()
        assert order == []

        gate.open()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(following, DEADLINE_SECONDS)

    assert order == ["the write left its thread", "the other one ended"]
    await _every_thread_is_free()


@pytest.mark.parametrize("strict", [False, True])
async def test_a_cancelled_follow_leaves_the_loop_nothing_to_report(sessions, strict):
    """The coroutines it cancels end cancelled; that is not left behind as
    an exception nobody retrieved."""
    reported = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: reported.append(context["message"])
    )

    async def reads():
        await asyncio.Event().wait()

    with sessions() as db:
        following = asyncio.ensure_future(
            JobSessionTurns(db).follow(reads(), reads(), strict=strict)
        )
        await _a_while()
        following.cancel()
        with pytest.raises(asyncio.CancelledError):
            await following
    del following
    for _ in range(3):
        gc.collect()
        await asyncio.sleep(0)

    assert reported == []


async def test_a_cancelled_coroutine_is_not_a_cancelled_caller(sessions):
    """One of the coroutines of a strict follow is cancelled by somebody
    else. That is raised as from a plain `gather`, like a failure of it:
    the process is not stopped and the other coroutine runs on."""
    stopped = []
    waiting = asyncio.Event()

    async def reads():
        waiting.set()
        await asyncio.Event().wait()

    async def stop():
        stopped.append("stopped")

    with sessions() as db:
        one = asyncio.ensure_future(reads())
        other = asyncio.ensure_future(reads())
        following = asyncio.ensure_future(
            JobSessionTurns(db).follow(one, other, stop=stop, strict=True)
        )
        await waiting.wait()
        await asyncio.sleep(0)

        one.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(following, DEADLINE_SECONDS)

        assert stopped == []
        assert not other.done()
        other.cancel()
        await asyncio.wait({other})


async def test_a_follow_that_is_not_strict_waits_for_every_coroutine(sessions):
    ended = []

    async def fails():
        raise ValueError("the heartbeat broke")

    async def reads_on():
        await asyncio.sleep(0.05)
        ended.append("read to the end")

    with sessions() as db:
        results = await JobSessionTurns(db).follow(fails(), reads_on())

    assert isinstance(results[0], ValueError)
    assert ended == ["read to the end"]
