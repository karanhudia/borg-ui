"""Upgrade test for revision a8c1d5e9f3b7 (SQLite AUTOINCREMENT).

SQLite hands the id of a deleted newest row to the next insert unless the
table is AUTOINCREMENT. The models declare it, but tables a revision created
and tables a batch rebuilt came out without it. From every release, the
upgrade gives the tables the declaration the models have, keeps their rows
and indexes, and a fresh install matches the models as well.
"""

import pytest
from sqlalchemy import create_engine, text

from app.database.database import Base
from app.database.db_upgrade import _upgrade_to_head
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "a8c1d5e9f3b7"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
# Left as it is: by far the largest table, and nothing refers to its ids.
NOT_REBUILT = {"archive_changes"}


def _autoincrement(engine) -> dict[str, bool]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        return {name: "AUTOINCREMENT" in sql.upper() for name, sql in rows}


def _indexes(engine) -> dict[str, str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'index' AND sql IS NOT NULL"
            )
        )
        return {name: " ".join(sql.replace('"', "").split()) for name, sql in rows}


def _columns(engine, table) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(f'PRAGMA table_info("{table}")').all()
    # name, type, notnull, default, pk; a rebuild appends nothing and may not
    # reorder, so the position is part of the comparison
    return [tuple(row[1:]) for row in rows]


@pytest.fixture
def from_models(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'models.db'}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def fresh(tmp_path):
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    _upgrade_to_head(url)
    engine = create_engine(url)
    yield engine
    engine.dispose()


def test_a_fresh_install_declares_autoincrement_like_the_models(fresh, from_models):
    expected = _autoincrement(from_models)
    built = _autoincrement(fresh)

    assert {table: built[table] for table in expected} == expected


@pytest.mark.parametrize("release", RELEASES)
def test_the_upgrade_declares_autoincrement_like_the_models(
    release, upgraded_from, fresh, from_models
):
    require_releases()
    db = upgraded_from(release)

    expected = _autoincrement(from_models)
    upgraded = _autoincrement(db.engine)
    assert {
        table: upgraded[table] for table in expected if table not in NOT_REBUILT
    } == {table: flag for table, flag in expected.items() if table not in NOT_REBUILT}
    # the rebuild loses neither an index nor a column's definition
    assert _indexes(db.engine) == _indexes(fresh)
    for table in expected:
        assert _columns(db.engine, table) == _columns(fresh, table), table
    upgrade_paths.assert_upgrade_kept_the_data(db.source, db.url)

    # what the declaration is for: a deleted newest id is not handed out again
    insert = text(
        "INSERT INTO operations "
        "(kind, category, status, trigger, priority, run_id, created_at) "
        "VALUES ('backup', 'backup', 'completed', 'manual', 10, 'r', "
        "CURRENT_TIMESTAMP)"
    )
    with db.engine.begin() as conn:
        newest = conn.execute(insert).lastrowid
        conn.execute(text("DELETE FROM operations WHERE id = :id"), {"id": newest})
        assert conn.execute(insert).lastrowid > newest


@pytest.mark.parametrize("release", RELEASES)
def test_postgresql_is_left_alone(release, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=DIALECTS[1])

    upgrade_paths.assert_upgrade_kept_the_data(db.source, db.url)
