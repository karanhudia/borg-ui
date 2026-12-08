"""Tests for revision b6e1c4f9a2d7 (path search index, spec 6.4a).

The migration creates only what is cheap: the SQLite FTS5 trigram table and
its triggers, the pg_trgm extension, and the one-row state table. Filling
the index happens in the background (app/services/path_search_index.py).
PostgreSQL tests are skipped unless BORG_TEST_POSTGRES_URL is set.
"""

import os
from datetime import datetime

import pytest
from alembic import command
from sqlalchemy import MetaData, Table, inspect, text

from app.database.db_upgrade import _alembic_config, _engine

REVISION = "b6e1c4f9a2d7"
PREVIOUS = "d4b8e2f6a1c3"
TRIGGERS = {
    "archive_changes_path_fts_ai",
    "archive_changes_path_fts_ad",
    "archive_changes_path_fts_au",
}

POSTGRES_URL = os.getenv("BORG_TEST_POSTGRES_URL")
requires_postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set"
)


def _migrate(url, target, *, down=False):
    engine = _engine(url)
    config = _alembic_config(url)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, target)
        connection.commit()
    engine.dispose()


def _required(table):
    """A value for every NOT NULL column without a server default, so the
    seed keeps working as later revisions add required columns."""
    from sqlalchemy import Boolean, DateTime, Integer

    values = {}
    for column in table.columns:
        if column.nullable or column.primary_key or column.server_default is not None:
            continue
        if isinstance(column.type, Boolean):
            values[column.name] = False
        elif isinstance(column.type, Integer):
            values[column.name] = 1
        elif isinstance(column.type, DateTime):
            values[column.name] = datetime(2026, 9, 4)
        else:
            values[column.name] = "local"
    return values


def _seed_changes(url, n):
    """n change rows at the previous revision, through reflected tables so
    the current ORM cannot insert columns this revision does not have."""
    engine = _engine(url)
    with engine.begin() as conn:
        meta = MetaData()
        repos = Table("repositories", meta, autoload_with=conn)
        archives = Table("archives", meta, autoload_with=conn)
        changes = Table("archive_changes", meta, autoload_with=conn)
        repo_id = conn.execute(
            repos.insert().values(**_required(repos), name="r", path="/srv/r")
        ).inserted_primary_key[0]
        archive_id = conn.execute(
            archives.insert().values(
                repository_id=repo_id,
                borg_id="b",
                name="a",
                series="s",
                start=datetime(2026, 9, 4),
                first_seen_at=datetime(2026, 9, 4),
                last_seen_at=datetime(2026, 9, 4),
            )
        ).inserted_primary_key[0]
        for i in range(n):
            conn.execute(
                changes.insert().values(
                    archive_id=archive_id, path=f"docs/file-{i}.txt", change="added"
                )
            )
    engine.dispose()


def _state(url):
    engine = _engine(url)
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT engine, backfill_to, target_id, ready "
                    "FROM path_search_index WHERE id = 1"
                )
            )
            .mappings()
            .first()
        )
    engine.dispose()
    return dict(row) if row else None


def _sqlite_objects(url):
    engine = _engine(url)
    with engine.connect() as conn:
        names = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
                )
            )
        }
    engine.dispose()
    return names


@pytest.fixture
def sqlite_url(tmp_path):
    return f"sqlite:///{tmp_path / 'migrate.db'}"


@pytest.mark.unit
def test_upgrade_creates_fts_and_state(sqlite_url):
    _migrate(sqlite_url, PREVIOUS)
    _seed_changes(sqlite_url, 3)

    _migrate(sqlite_url, REVISION)

    names = _sqlite_objects(sqlite_url)
    assert "archive_changes_path_fts" in names
    assert TRIGGERS <= names
    state = _state(sqlite_url)
    assert state["engine"] == "fts5"
    assert state["backfill_to"] == 0
    assert state["target_id"] == 3
    assert not state["ready"]


@pytest.mark.unit
def test_upgrade_on_empty_table_is_ready(sqlite_url):
    _migrate(sqlite_url, REVISION)

    assert _state(sqlite_url)["ready"]


@pytest.mark.unit
def test_downgrade_removes_everything(sqlite_url):
    _migrate(sqlite_url, REVISION)
    _migrate(sqlite_url, PREVIOUS, down=True)

    names = _sqlite_objects(sqlite_url)
    assert "archive_changes_path_fts" not in names
    assert not TRIGGERS & names
    assert "path_search_index" not in names


@pytest.mark.unit
def test_migration_survives_missing_trigram_support(sqlite_url, monkeypatch):
    import sqlite3

    from app.services import path_search_index

    def refuse(connection):
        raise sqlite3.OperationalError("no such tokenizer: trigram")

    monkeypatch.setattr(path_search_index, "create_sqlite_objects", refuse)
    _migrate(sqlite_url, PREVIOUS)
    _seed_changes(sqlite_url, 2)

    _migrate(sqlite_url, REVISION)

    assert _state(sqlite_url)["engine"] == "none"
    assert "archive_changes_path_fts" not in _sqlite_objects(sqlite_url)


def _reset_postgres():
    engine = _engine(POSTGRES_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@requires_postgres
@pytest.mark.unit
def test_postgres_upgrade_enables_pg_trgm():
    _reset_postgres()
    _migrate(POSTGRES_URL, PREVIOUS)
    _seed_changes(POSTGRES_URL, 2)

    _migrate(POSTGRES_URL, REVISION)

    engine = _engine(POSTGRES_URL)
    with engine.connect() as conn:
        extensions = {
            r[0] for r in conn.execute(text("SELECT extname FROM pg_extension"))
        }
    engine.dispose()
    assert "pg_trgm" in extensions
    state = _state(POSTGRES_URL)
    assert state["engine"] == "pg_trgm" and not state["ready"]
    assert "path_search_index" in inspect(_engine(POSTGRES_URL)).get_table_names()
