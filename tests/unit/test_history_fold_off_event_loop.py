"""archive_sync folds a removed archive's history, and history_index looks up
sizes and writes its rows, while the event loop runs (#1789).

Laid out as `tests/utils/off_loop.py` describes: the test holds the lock or
the rows and gives them back itself once it has seen the loop run."""

import asyncio
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text

from app.api import archive_index
from app.database.models import (
    Archive,
    ArchiveChange,
    Operation,
    Repository,
    SystemSettings,
    User,
)
from app.services import path_search_index
from app.services.operations.executors import history
from app.services.operations.executors import index as index_exec
from tests.utils.off_loop import (
    DEADLINE_SECONDS,
    HOLD_SECONDS,
    KINDS,
    Database,
    Held,
    databases,
    ended,
    until,
)


class ArchiveDatabase(Database):
    def hold_archives(self) -> Held:
        """What a write to the archives waits for."""
        holder = self.side.connect()
        if self.kind == "sqlite":
            holder.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            holder.execute(text("SELECT id FROM archives FOR UPDATE"))

        def give_back() -> None:
            holder.rollback()
            holder.close()

        return Held(give_back)

    def write_waits(self) -> bool:
        """A thread has sent a write, or the lock that comes before it."""
        with self.statements._lock:
            sent = list(self.statements._under_way.values())
        return any(
            "FOR UPDATE" in statement or not statement.lstrip().startswith("SELECT")
            for statement in sent
        )

    def change_rows_on_loop(self) -> list:
        return [s for s in self.statements.on_loop if "archive_changes" in s]


@pytest.fixture(params=KINDS)
def database(request, tmp_path):
    yield from databases(request.param, tmp_path, cls=ArchiveDatabase)


@pytest.fixture()
def seeded(database):
    """A repository with three indexed archives of one series, a row each and
    one path in all of them."""
    with database.sessions() as db:
        repo = Repository(
            name="r",
            path="/tmp/r",
            encryption="none",
            compression="lz4",
            borg_version=1,
        )
        db.add_all([repo, SystemSettings()])
        db.commit()
        ids = []
        for day in (1, 2, 3):
            archive = Archive(
                repository_id=repo.id,
                borg_id=f"id-{day}",
                name=f"nas-2026-09-{day:02d}T02:00:00",
                series="nas",
                start=datetime(2026, 9, day, 2),
                history_state="indexed",
                history_rows=2,
            )
            db.add(archive)
            db.commit()
            for path, before in ((f"only/{day}", None), ("shared", day)):
                db.add(
                    ArchiveChange(
                        archive_id=archive.id,
                        path=path,
                        change="added" if before is None else "modified",
                        size_before=before,
                        size_after=day + 1,
                    )
                )
            db.commit()
            ids.append(archive.id)
        return SimpleNamespace(repo=repo.id, archives=ids)


def _ctx(db, seeded, cancelled=lambda: False):
    return SimpleNamespace(
        db=db,
        repository_id=seeded.repo,
        operation_id=1,
        params={},
        operation=SimpleNamespace(depends_on_id=None),
        progress=AsyncMock(),
        log=lambda line: None,
        cancelled=cancelled,
    )


@pytest.fixture()
def listing(monkeypatch, seeded):
    """The listing Borg returns: the archives of `days`."""
    days = [3]

    async def listed(*args):
        entries = [
            {
                "id": f"id-{day}",
                "name": f"nas-2026-09-{day:02d}T02:00:00",
                "start": f"2026-09-{day:02d}T02:00:00",
            }
            for day in days
        ]
        return True, entries, "UTC"

    monkeypatch.setattr(index_exec, "list_archives_for_repository", listed)
    monkeypatch.setattr(index_exec, "fill_archive_info", AsyncMock(return_value=0))
    for module in (index_exec, history):
        monkeypatch.setattr(
            module, "_prepare_repository_borg_env", lambda repository, db: ({}, None)
        )
    monkeypatch.setattr(index_exec, "_publish_mqtt_state", lambda *args: None)
    return days


def _before(monkeypatch, name, action):
    """Run `action` each time before `history.<name>` does its work."""
    real = getattr(history, name)

    def wrapper(*args, **kwargs):
        action()
        return real(*args, **kwargs)

    monkeypatch.setattr(history, name, wrapper)


def _rows(database, archive_id) -> dict:
    with database.sessions() as db:
        return {
            row.path: (row.change, row.size_before, row.size_after)
            for row in db.query(ArchiveChange).filter_by(archive_id=archive_id)
        }


def _archive_ids(database) -> list:
    with database.sessions() as db:
        return [i for (i,) in db.query(Archive.id).order_by(Archive.id)]


async def _write_waits(database, held) -> None:
    """The write is sent and waits, and the loop runs meanwhile."""
    await until(
        lambda: held and database.write_waits(),
        "the write waits in a thread",
    )
    assert held[0].still_held()


@pytest.mark.unit
async def test_the_loop_runs_while_a_fold_waits_for_the_database(
    database, seeded, listing, monkeypatch
):
    listing[:] = [1, 3]
    held = []
    _before(
        monkeypatch,
        "merge_removed_archive",
        lambda: held.append(database.hold_archives()),
    )
    with database.sessions() as db:
        database.statements.watch_from_the_loop()
        task = asyncio.create_task(index_exec.run_archive_sync(_ctx(db, seeded)))
        await _write_waits(database, held)
        held[0].release()
        outcome = await ended(task, "the listing")

    assert outcome.status == "completed"
    assert outcome.result["folded"] == 1
    assert database.change_rows_on_loop() == []
    first, _, last = seeded.archives
    assert _archive_ids(database) == [first, last]
    assert _rows(database, last) == {
        "only/2": ("added", None, 3),
        "only/3": ("added", None, 4),
        "shared": ("modified", 2, 4),
    }


@pytest.mark.unit
async def test_a_fold_holds_no_lock_while_it_works_and_sees_a_rebuild(
    database, seeded, listing, monkeypatch
):
    """The rows a fold was worked out from are deleted by a rebuild before it
    writes: it writes none of them back."""
    listing[:] = [1, 3]
    folds = []

    def rebuild():
        folds.append(1)
        with database.side.begin() as connection:
            connection.execute(text("DELETE FROM archive_changes"))
            connection.execute(
                text(
                    "UPDATE archives SET history_state = 'pending', history_rows = NULL"
                )
            )

    _before(monkeypatch, "fold_pair", rebuild)
    with database.sessions() as db:
        outcome = await index_exec.run_archive_sync(_ctx(db, seeded))

    assert folds == [1]
    assert outcome.status == "completed"
    assert outcome.result["dropped"] == 1
    first, _, last = seeded.archives
    assert _archive_ids(database) == [first, last]
    assert _rows(database, last) == {}


@pytest.mark.unit
async def test_a_fold_whose_archives_keep_changing_is_left_to_the_next_listing(
    database, seeded, listing, monkeypatch
):
    listing[:] = [1, 3]

    def write():
        with database.side.begin() as connection:
            connection.execute(
                text("UPDATE archives SET history_rows = history_rows + 1")
            )

    _before(monkeypatch, "fold_pair", write)
    before = [_rows(database, i) for i in seeded.archives]
    with database.sessions() as db:
        outcome = await index_exec.run_archive_sync(_ctx(db, seeded))

    assert outcome.status == "completed_with_warnings"
    assert outcome.result["fold_failed"] == [seeded.archives[1]]
    assert _archive_ids(database) == seeded.archives
    assert [_rows(database, i) for i in seeded.archives] == before


@pytest.mark.unit
async def test_a_fold_at_work_ends_before_its_cancelled_task(
    database, seeded, listing, monkeypatch
):
    """The archive at work is folded whole; the next one is not begun."""
    held = []
    _before(
        monkeypatch,
        "merge_removed_archive",
        lambda: held.append(database.hold_archives()),
    )
    with database.sessions() as db:
        task = asyncio.create_task(index_exec.run_archive_sync(_ctx(db, seeded)))
        await _write_waits(database, held)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        held[0].release()
        with pytest.raises(asyncio.CancelledError):
            await ended(task, "the cancelled listing")

    assert len(held) == 1
    _, second, last = seeded.archives
    assert _archive_ids(database) == [second, last]
    assert set(_rows(database, second)) == {"only/1", "only/2", "shared"}


@pytest.mark.unit
async def test_no_fold_begins_once_the_operation_is_cancelled(
    database, seeded, listing, monkeypatch
):
    cancelled = []
    _before(monkeypatch, "merge_removed_archive", lambda: cancelled.append(1))
    with database.sessions() as db:
        outcome = await index_exec.run_archive_sync(
            _ctx(db, seeded, cancelled=lambda: bool(cancelled))
        )

    assert outcome.result["folded"] == 1
    assert _archive_ids(database) == seeded.archives[1:]
    with database.sessions() as db:
        # the row left for the next listing is not counted
        assert db.get(Repository, seeded.repo).archive_count == 1


@pytest.mark.unit
def test_a_fold_goes_to_the_archive_it_was_worked_out_for(
    database, seeded, monkeypatch
):
    """An archive a listing adds before the successor, once the fold has
    checked it, gets none of the rows."""
    if database.kind == "sqlite":
        pytest.skip("the write lock keeps every other write out")
    _, removed, last = seeded.archives
    real = history._fold_basis
    looks = []

    def look(db, removed_id):
        basis = real(db, removed_id)
        looks.append(basis)
        if len(looks) == 2:
            with database.sessions() as other:
                other.add(
                    Archive(
                        repository_id=seeded.repo,
                        borg_id="between",
                        name="between",
                        series="nas",
                        start=datetime(2026, 9, 2, 12),
                    )
                )
                other.commit()
        return basis

    monkeypatch.setattr(history, "_fold_basis", look)
    with database.sessions() as db:
        assert history.merge_removed_archive(db, removed) == "folded"
    assert set(_rows(database, last)) == {"only/2", "only/3", "shared"}


@pytest.fixture()
def rebuild(database, seeded, monkeypatch):
    """The route, for a user who may use it."""
    monkeypatch.setattr(
        archive_index, "history_capability", lambda *a, **k: "available"
    )
    monkeypatch.setattr(archive_index, "require_feature_access", lambda *args: None)
    monkeypatch.setattr(archive_index, "enqueue_chain", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        archive_index, "_repo", lambda db, *a, **k: db.get(Repository, seeded.repo)
    )
    with database.sessions() as db:
        user = User(username="u", password_hash="x", role="admin")
        db.add(user)
        db.commit()
        user_id = user.id

    async def call(stage):
        body = archive_index.RebuildRequest(**{"from": stage})
        with database.sessions() as db:
            return await archive_index.rebuild(
                seeded.repo, body, db.get(User, user_id), db
            )

    return call


@pytest.mark.unit
@pytest.mark.parametrize("stage", ["history", "archives"])
async def test_a_rebuild_waits_for_the_fold_that_writes(
    database, seeded, rebuild, monkeypatch, stage
):
    """The loop runs meanwhile, and the rebuild then works on the archives
    the fold has left, not on the one it deleted."""
    first, removed, last = seeded.archives
    writes, go_on = threading.Event(), threading.Event()

    def hold():
        writes.set()
        go_on.wait(DEADLINE_SECONDS)

    _before(monkeypatch, "_write_folded_rows", hold)

    def fold():
        with database.sessions() as db:
            return history.merge_removed_archive(db, removed)

    folding = asyncio.create_task(asyncio.to_thread(fold))
    # with the wait on the loop, only this ends it
    timer = threading.Timer(HOLD_SECONDS, go_on.set)
    timer.start()
    try:
        await until(writes.is_set, "the fold writes")
        rebuilding = asyncio.create_task(rebuild(stage))
        await until(database.write_waits, "the rebuild waits in a thread")
        assert not go_on.is_set()
    finally:
        go_on.set()
        timer.cancel()
    assert await ended(folding, "the fold") == "folded"
    answer = await ended(rebuilding, "the rebuild")

    assert answer == {"run_id": None, "operations": []}
    assert _archive_ids(database) == [first, last]
    kept = {} if stage == "history" else {"only/2", "only/3", "shared"}
    assert set(_rows(database, last)) == set(kept)


@pytest.mark.unit
async def test_a_rebuild_stops_a_writer_that_starts_while_it_waits(
    database, seeded, rebuild, monkeypatch
):
    stops = []

    async def stop(db, repository_id):
        with database.sessions() as other:
            if not stops:
                other.add(
                    Operation(
                        kind="history_index",
                        category="index",
                        repository_id=repository_id,
                        status="running",
                        trigger="manual",
                        priority=0,
                        run_id="r",
                    )
                )
            else:
                other.query(Operation).update({"status": "cancelled"})
            other.commit()
        stops.append([len(_rows(database, i)) for i in seeded.archives])

    monkeypatch.setattr(archive_index, "_stop_history_writers", stop)
    await rebuild("history")

    # nothing was deleted before the second one had stopped it
    assert stops == [[2, 2, 2], [2, 2, 2]]
    assert [_rows(database, i) for i in seeded.archives] == [{}, {}, {}]


class _Diff:
    return_code = None
    stderr = ""

    def __init__(self, repository) -> None:
        pass

    def diff_archives(self, older, newer, *, env):
        return self

    async def __aiter__(self):
        yield (
            '{"path": "shared", "changes": '
            '[{"type": "modified", "added": 5, "removed": 0}]}'
        )
        yield '{"path": "new", "changes": [{"type": "added", "size": 7}]}'
        self.return_code = 0


@pytest.mark.unit
async def test_the_loop_runs_while_an_archive_is_indexed(
    database, seeded, listing, monkeypatch
):
    """Both the lookup of the last known sizes and the write of the rows."""
    last = seeded.archives[-1]
    with database.sessions() as db:
        db.get(Archive, last).history_state = "pending"
        db.commit()
    monkeypatch.setattr(history, "BorgRouter", _Diff)
    held = []
    _before(
        monkeypatch, "write_archive_rows", lambda: held.append(database.hold_archives())
    )
    with database.sessions() as db:
        database.statements.watch_from_the_loop()
        task = asyncio.create_task(history.run_history_index(_ctx(db, seeded)))
        await _write_waits(database, held)
        held[0].release()
        outcome = await ended(task, "the indexing")

    assert outcome.result["indexed"] == 1
    assert database.change_rows_on_loop() == []
    assert _rows(database, last) == {
        "shared": ("modified", 3, 8),
        "new": ("added", None, 7),
    }


@pytest.mark.unit
async def test_a_diff_cancelled_in_a_size_lookup_is_closed_first(
    database, seeded, listing, monkeypatch
):
    """Its Borg would otherwise run on into the next command's turn."""
    with database.sessions() as db:
        db.get(Archive, seeded.archives[-1]).history_state = "pending"
        db.commit()
    closed = []

    class Diff(_Diff):
        async def close(self):
            closed.append(1)

    monkeypatch.setattr(history, "BorgRouter", Diff)
    looking, go_on = threading.Event(), threading.Event()

    def hold():
        looking.set()
        go_on.wait(HOLD_SECONDS)

    _before(monkeypatch, "known_sizes", hold)
    with database.sessions() as db:
        task = asyncio.create_task(history.run_history_index(_ctx(db, seeded)))
        await until(looking.is_set, "the lookup is at work")
        task.cancel()
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await ended(task, "the cancelled indexing")

    assert closed == [1]


@pytest.mark.unit
async def test_an_agents_stream_gets_its_connection_back_off_the_loop(
    database, seeded, listing, monkeypatch
):
    """It reads its job through the session the size lookup has used."""

    class Agent(_Diff):
        def __init__(self, db, repository, archive, predecessor, *, cancelled):
            self._db = db

        async def __aiter__(self):
            async for line in super().__aiter__():
                self._db.execute(text("SELECT 1"))
                if not database.statements.checkouts_on_loop:
                    # count from here: the session has its connection
                    database.statements.watch_from_the_loop()
                yield line
                self._db.execute(text("SELECT 1"))

    monkeypatch.setattr(history, "is_agent_executor", lambda repository: True)
    monkeypatch.setattr(history, "AgentChangeStream", Agent)
    monkeypatch.setattr(history, "SIZE_LOOKUP_CHUNK", 1)
    with database.sessions() as db:
        repository = db.get(Repository, seeded.repo)
        _, older, newer = (db.get(Archive, i) for i in seeded.archives)
        collector = await history.collect_changes(
            _ctx(db, seeded), db, repository, newer, older, {}, [], 100
        )
        assert database.statements.checkouts_on_loop == 0

    assert {row["path"] for row in collector.detail} == {"shared", "new"}


@pytest.mark.unit
async def test_the_log_line_after_an_archive_fetches_no_connection_on_the_loop(
    database, seeded, listing, monkeypatch
):
    with database.sessions() as db:
        db.get(Archive, seeded.archives[-1]).history_state = "pending"
        db.commit()
    monkeypatch.setattr(history, "BorgRouter", _Diff)
    checkouts = []

    with database.sessions() as db:
        ctx = _ctx(db, seeded)

        def log(line):
            # the runner's reads the operation, which a commit has expired
            database.statements.watch_from_the_loop()
            db.execute(text("SELECT 1"))
            checkouts.append(database.statements.checkouts_on_loop)

        ctx.log = log
        await history.run_history_index(ctx)

    assert checkouts == [0]


@pytest.mark.unit
@pytest.mark.parametrize("gone", ["predecessor", "archive"])
async def test_a_diff_whose_archives_were_removed_is_not_written(
    database, seeded, listing, monkeypatch, gone
):
    """It lacks what changed since the archive that comes before it now."""
    first, removed, last = seeded.archives
    with database.sessions() as db:
        db.get(Archive, last).history_state = "pending"
        db.commit()
    monkeypatch.setattr(history, "BorgRouter", _Diff)

    def remove():
        with database.sessions() as other:
            history.merge_removed_archive(
                other, removed if gone == "predecessor" else last
            )

    _before(monkeypatch, "write_archive_rows", remove)
    with database.sessions() as db:
        outcome = await history.run_history_index(_ctx(db, seeded))

    assert outcome.status == "completed_with_warnings"
    assert (outcome.result["indexed"], outcome.result["failed"]) == (0, 0)
    assert outcome.result["left_pending"] == 1
    assert "new" not in _rows(database, last)
    if gone == "predecessor":
        with database.sessions() as db:
            assert db.get(Archive, last).history_state == "pending"


@pytest.mark.unit
async def test_a_diff_is_not_written_once_a_rebuild_reset_its_predecessor(
    database, seeded, listing, rebuild, monkeypatch
):
    """The sizes are looked up in the rows the rebuild deletes. The archive
    stays pending for the run the rebuild has queued."""
    last = seeded.archives[-1]
    with database.sessions() as db:
        db.get(Archive, last).history_state = "pending"
        db.commit()
    monkeypatch.setattr(history, "BorgRouter", _Diff)
    real = history.collect_changes

    async def collect(*args):
        # a writer that starts as the rebuild commits
        await rebuild("history")
        return await real(*args)

    monkeypatch.setattr(history, "collect_changes", collect)
    with database.sessions() as db:
        outcome = await history.run_history_index(_ctx(db, seeded))

    assert (outcome.result["indexed"], outcome.result["left_pending"]) == (0, 1)
    assert _rows(database, last) == {}
    with database.sessions() as db:
        assert db.get(Archive, last).history_state == "pending"


@pytest.mark.unit
def test_a_fold_writes_only_the_difference(database, seeded):
    """Rows that stay or move keep their id: the filename search index is
    fed per row written, and that is what a fold's write used to spend its
    time on."""
    _, removed, last = seeded.archives
    with database.sessions() as db:
        if database.kind == "sqlite":
            db.execute(
                text(
                    "INSERT INTO path_search_index"
                    " (id, engine, backfill_to, target_id, ready)"
                    " VALUES (1, 'fts5', 0, 0, 1)"
                )
            )
            path_search_index.create_sqlite_objects(db.connection())
            db.execute(
                text(
                    "INSERT INTO archive_changes_path_fts(rowid, path)"
                    " SELECT id, path FROM archive_changes"
                )
            )
            db.commit()
        ids = {
            (row.archive_id, row.path): row.id for row in db.query(ArchiveChange).all()
        }
        assert history.merge_removed_archive(db, removed) == "folded"
        assert {
            row.path: row.id
            for row in db.query(ArchiveChange).filter_by(archive_id=last)
        } == {
            "only/2": ids[removed, "only/2"],
            "only/3": ids[last, "only/3"],
            "shared": ids[last, "shared"],
        }
        if database.kind == "sqlite":
            # raises when the index and the rows disagree
            db.execute(
                text(
                    "INSERT INTO archive_changes_path_fts"
                    "(archive_changes_path_fts, rank) VALUES ('integrity-check', 1)"
                )
            )


@pytest.mark.unit
def test_rows_are_inserted_many_per_statement(database, seeded):
    rows_per_statement = []

    @event.listens_for(database.engine, "before_cursor_execute")
    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("INSERT"):
            rows_per_statement.append(statement.count("), (") + 1)

    collector = history.RowCollector(seeded.archives[-1], 10_000)
    for i in range(3000):
        collector.add(
            history.ChangeRecord(path=f"p/{i}", change="added", is_directory=False),
            None,
            i,
        )
    with database.sessions() as db:
        history.write_archive_rows(
            db, seeded.archives[-1], seeded.archives[-2], collector
        )
    assert rows_per_statement == [1000, 1000, 1000]
    assert len(_rows(database, seeded.archives[-1])) == 3000
