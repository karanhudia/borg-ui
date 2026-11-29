"""Tests for revision c3e9a1f5b7d2 (backup_plan_scripts.execution_target)."""

import pytest
from alembic import command
from sqlalchemy import inspect

from app.database.db_upgrade import _alembic_config, _engine

REVISION = "c3e9a1f5b7d2"
PREVIOUS = "b4d8f2a6c1e9"


def _migrate(url, target, *, down=False):
    engine = _engine(url)
    config = _alembic_config(url)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, target)
        connection.commit()
    engine.dispose()


def _columns(url):
    engine = _engine(url)
    try:
        return {
            c["name"]: c for c in inspect(engine).get_columns("backup_plan_scripts")
        }
    finally:
        engine.dispose()


@pytest.mark.unit
def test_upgrade_adds_and_downgrade_drops_execution_target(tmp_path):
    url = f"sqlite:///{tmp_path / 'borg.db'}"
    _migrate(url, PREVIOUS)
    assert "execution_target" not in _columns(url)

    _migrate(url, REVISION)
    column = _columns(url)["execution_target"]
    assert column["nullable"] is False
    assert "server" in str(column["default"])

    _migrate(url, PREVIOUS, down=True)
    assert "execution_target" not in _columns(url)


@pytest.mark.unit
def test_revision_chains_on_the_previous_head_and_leaves_one_head():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic_config("sqlite://"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    assert len(script.get_heads()) == 1
