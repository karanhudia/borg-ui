"""The trigram index behind filename search: triggers keep it in step, the
background build fills it in batches (spec 6.4a)."""

from datetime import datetime

import pytest
from sqlalchemy import text

from app.database.models import (
    Archive,
    ArchiveChange,
    PathSearchIndex,
    Repository,
    SystemSettings,
)
from app.services import path_search_index
from app.services.path_search_index import FTS_TABLE, build_step


def _state(test_db, **kw):
    """The state row the migration writes, then the FTS objects. `test_db`
    is built with create_all, which has the table but not the FTS objects."""
    values = dict(engine="fts5", backfill_to=0, target_id=0, ready=True)
    values.update(kw)
    test_db.add(PathSearchIndex(id=1, **values))
    test_db.commit()
    path_search_index.create_sqlite_objects(test_db.connection())
    test_db.commit()


def _archive(test_db):
    repo = Repository(name="r", path="/tmp/r", encryption="none", compression="lz4")
    test_db.add(repo)
    if test_db.query(SystemSettings).first() is None:
        test_db.add(SystemSettings())
    test_db.flush()
    archive = Archive(
        repository_id=repo.id,
        borg_id="b",
        name="a",
        series="daily",
        start=datetime(2026, 9, 4),
        history_state="indexed",
    )
    test_db.add(archive)
    test_db.commit()
    return archive


def _change(test_db, archive, path):
    row = ArchiveChange(archive_id=archive.id, path=path, change="added")
    test_db.add(row)
    test_db.commit()
    return row


def _found(test_db, term):
    return [
        r[0]
        for r in test_db.execute(
            text(f"SELECT rowid FROM {FTS_TABLE} WHERE path LIKE :p ORDER BY rowid"),
            {"p": f"%{term}%"},
        )
    ]


@pytest.mark.unit
class TestTriggers:
    def test_trigger_indexes_new_rows(self, test_db):
        _state(test_db)
        row = _change(test_db, _archive(test_db), "docs/report-x.pdf")

        assert _found(test_db, "report-x") == [row.id]

    def test_trigger_removes_deleted_rows(self, test_db):
        _state(test_db)
        row = _change(test_db, _archive(test_db), "docs/report-x.pdf")
        test_db.delete(row)
        test_db.commit()

        assert _found(test_db, "report-x") == []

    def test_cascade_delete_leaves_fts(self, test_db):
        _state(test_db)
        archive = _archive(test_db)
        _change(test_db, archive, "docs/report-x.pdf")
        test_db.execute(text("DELETE FROM archives WHERE id = :id"), {"id": archive.id})
        test_db.commit()

        assert _found(test_db, "report-x") == []
        test_db.execute(
            text(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES ('integrity-check')")
        )

    def test_rows_waiting_for_the_backfill_are_left_to_it(self, test_db):
        """A row between backfill_to and target_id is not in the index yet:
        deleting it must not send FTS5 a delete it cannot match."""
        archive = _archive(test_db)
        old = _change(test_db, archive, "docs/old-file.pdf")
        _state(test_db, target_id=old.id, ready=False)
        test_db.delete(old)
        test_db.commit()

        test_db.execute(
            text(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES ('integrity-check')")
        )
        assert _found(test_db, "old-file") == []


@pytest.mark.unit
class TestBuildStep:
    def test_build_step_backfills_in_batches(self, test_db):
        archive = _archive(test_db)
        rows = [_change(test_db, archive, f"docs/file-{i}.txt") for i in range(5)]
        _state(test_db, target_id=rows[-1].id, ready=False)

        done = [build_step(test_db, batch=2) for _ in range(3)]

        assert done == [False, False, True]
        assert _found(test_db, "file-") == [r.id for r in rows]
        state = test_db.get(PathSearchIndex, 1)
        assert state.ready and state.ready_at is not None
        test_db.execute(
            text(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES ('integrity-check')")
        )

    def test_rows_written_during_the_backfill_are_found_once(self, test_db):
        archive = _archive(test_db)
        old = [_change(test_db, archive, f"docs/old-{i}.txt") for i in range(3)]
        _state(test_db, target_id=old[-1].id, ready=False)
        build_step(test_db, batch=1)
        new = _change(test_db, archive, "docs/new-1.txt")
        while not build_step(test_db, batch=1):
            pass

        assert _found(test_db, "docs/") == [r.id for r in old] + [new.id]

    def test_a_builder_with_stale_progress_indexes_nothing_twice(self, test_db):
        """Two builders (a rolling deploy): one that read the progress before
        the other advanced it indexes a batch again. FTS5 replaces an existing
        rowid, so that costs a batch of work and leaves the index whole."""
        from sqlalchemy.orm import Session

        archive = _archive(test_db)
        rows = [_change(test_db, archive, f"docs/f-{i}.txt") for i in range(4)]
        _state(test_db, target_id=rows[-1].id, ready=False)
        stale = Session(bind=test_db.get_bind())
        held = stale.get(PathSearchIndex, 1)  # a reference keeps it cached
        assert held.backfill_to == 0
        try:
            build_step(test_db, batch=2)
            build_step(stale, batch=2)
        finally:
            stale.close()
        while not build_step(test_db, batch=2):
            pass

        assert _found(test_db, "docs/") == [r.id for r in rows]
        docs = test_db.execute(text(f"SELECT count(*) FROM {FTS_TABLE}_docsize"))
        assert docs.scalar() == len(rows)
        test_db.execute(
            text(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES ('integrity-check')")
        )

    def test_a_builder_behind_another_never_moves_progress_back(self, test_db):
        """Progress is read under the write lock: a builder that read it
        before another advanced it continues from the newer point."""
        from sqlalchemy.orm import Session

        archive = _archive(test_db)
        rows = [_change(test_db, archive, f"docs/g-{i}.txt") for i in range(4)]
        _state(test_db, target_id=rows[-1].id, ready=False)
        stale = Session(bind=test_db.get_bind())
        held = stale.get(PathSearchIndex, 1)  # a reference keeps it cached
        try:
            build_step(test_db, batch=1)
            build_step(test_db, batch=1)
            build_step(stale, batch=1)
            assert held.backfill_to == rows[2].id
        finally:
            stale.close()

    def test_build_step_none_engine_is_noop(self, test_db):
        test_db.add(PathSearchIndex(id=1, engine="none", ready=False))
        test_db.commit()

        assert build_step(test_db) is True
        assert test_db.get(PathSearchIndex, 1).ready is False

    def test_build_step_without_state_row_is_noop(self, test_db):
        assert build_step(test_db) is True


POSTGRES_URL = __import__("os").getenv("BORG_TEST_POSTGRES_URL")


@pytest.mark.unit
class TestEngineCheck:
    def test_missing_trigram_support_falls_back_without_breaking_writes(
        self, test_db, monkeypatch
    ):
        """A database moved to a SQLite without the trigram tokenizer: the
        triggers would fail every write, so they go and search uses LIKE."""
        _state(test_db)
        monkeypatch.setattr(path_search_index, "_trigram_available", lambda c: False)

        assert path_search_index.disable_if_unsupported(test_db) is True

        triggers = test_db.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        ).scalars()
        assert not [t for t in triggers if t.startswith(FTS_TABLE)]
        assert test_db.get(PathSearchIndex, 1).engine == "none"
        assert not path_search_index.index_serves(test_db, "notes")

    def test_probe_errors_other_than_a_missing_tokenizer_change_nothing(
        self, test_db, monkeypatch
    ):
        """A locked database is not a missing tokenizer: raise, so the loop
        logs and retries, and keep the index."""
        _state(test_db)
        connection = test_db.connection()

        def locked(*_a, **_k):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(connection, "exec_driver_sql", locked)
        with pytest.raises(RuntimeError):
            path_search_index._trigram_available(connection)

    def test_supported_engine_is_left_alone(self, test_db):
        _state(test_db)

        assert path_search_index.disable_if_unsupported(test_db) is False
        assert test_db.get(PathSearchIndex, 1).engine == "fts5"


@pytest.mark.skipif(not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set")
@pytest.mark.unit
def test_postgres_build_creates_valid_gin_index(tmp_path):
    import random
    import string

    from sqlalchemy.orm import sessionmaker

    from app.database.db_upgrade import _engine, _upgrade_to_head

    engine = _engine(POSTGRES_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    _upgrade_to_head(POSTGRES_URL, engine)
    db = sessionmaker(bind=engine)()
    archive = _archive(db)
    _change(db, archive, "docs/report-x.pdf")

    assert build_step(db) is True

    with engine.connect() as conn:
        assert conn.execute(
            text(
                "SELECT i.indisvalid FROM pg_index i JOIN pg_class c"
                " ON c.oid = i.indexrelid WHERE c.relname = :n"
            ),
            {"n": path_search_index.PG_INDEX},
        ).scalar()
        conn.execute(text("SET enable_seqscan = off"))
        plan = "\n".join(
            r[0]
            for r in conn.execute(
                text(
                    "EXPLAIN SELECT id FROM archive_changes"
                    " WHERE lower(path) LIKE '%report%'"
                )
            )
        )
    assert path_search_index.PG_INDEX in plan
    long_path = "/" + "".join(
        random.Random(2026).choices(string.ascii_letters + string.digits, k=4096)
    )
    _change(db, archive, long_path)
    db.close()
    engine.dispose()


@pytest.mark.unit
def test_a_failed_engine_check_is_retried_before_the_build(monkeypatch):
    """A transient lock during the startup check must not let a ready index
    skip it: the check runs again until it completes."""
    import asyncio

    calls = []
    sleeps = []

    def check(db):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return False

    async def no_sleep(_seconds):
        # The build retries for ever; without the pauses that would hang here.
        sleeps.append(1)
        assert len(sleeps) < 10, "the loop keeps failing"

    monkeypatch.setattr(path_search_index, "disable_if_unsupported", check)
    monkeypatch.setattr(path_search_index, "build_step", lambda db: True)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    asyncio.run(path_search_index.start_path_search_index(0, 0))

    assert len(calls) == 2
