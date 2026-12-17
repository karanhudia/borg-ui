"""Tests for revision e8c3a5d7b9f1 (OIDC flow binding columns)."""

import pytest
from alembic import command
from sqlalchemy import inspect, text

from app.database.db_upgrade import _alembic_config, _engine

REVISION = "e8c3a5d7b9f1"
PREVIOUS = "e3a9c4f1b7d2"
COLUMNS = {
    "oidc_login_states": {"browser_binding_hash"},
    "oidc_exchange_grants": {"purpose", "user_id"},
}


def _migrate(url, target, *, down=False):
    engine = _engine(url)
    config = _alembic_config(url)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, target)
        connection.commit()
    engine.dispose()


def _columns(url, table):
    engine = _engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


@pytest.mark.unit
def test_upgrade_adds_and_downgrade_drops_the_columns(tmp_path):
    url = f"sqlite:///{tmp_path / 'borg.db'}"
    _migrate(url, PREVIOUS)
    for table, columns in COLUMNS.items():
        assert not columns & _columns(url, table)

    _migrate(url, REVISION)
    for table, columns in COLUMNS.items():
        assert columns <= _columns(url, table)

    _migrate(url, PREVIOUS, down=True)
    for table, columns in COLUMNS.items():
        assert not columns & _columns(url, table)


@pytest.mark.unit
def test_upgrade_finishes_a_partly_applied_revision(tmp_path):
    # SQLite DDL is not transactional: an interrupted upgrade may have added
    # one column and not recorded the revision.
    url = f"sqlite:///{tmp_path / 'borg.db'}"
    _migrate(url, PREVIOUS)
    engine = _engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE oidc_login_states ADD COLUMN browser_binding_hash VARCHAR(64)"
            )
        )
    engine.dispose()

    _migrate(url, REVISION)

    for table, columns in COLUMNS.items():
        assert columns <= _columns(url, table)


@pytest.mark.unit
def test_a_grant_pending_at_upgrade_stays_a_login_grant(tmp_path):
    url = f"sqlite:///{tmp_path / 'borg.db'}"
    _migrate(url, PREVIOUS)
    engine = _engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO oidc_exchange_grants "
                "(grant_id, username, expires_at, created_at) "
                "VALUES ('g', 'u', '2030-01-01', '2026-01-01')"
            )
        )
    engine.dispose()

    _migrate(url, REVISION)

    engine = _engine(url)
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT purpose, user_id FROM oidc_exchange_grants")
        ).one()
    engine.dispose()
    assert tuple(row) == ("login", None)


@pytest.mark.unit
def test_revision_chains_on_the_previous_head_and_leaves_one_head():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic_config("sqlite://"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    assert len(script.get_heads()) == 1
