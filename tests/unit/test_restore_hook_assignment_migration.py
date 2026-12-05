"""The hook execution identity migration preserves existing history."""

import pytest
from alembic import command
from sqlalchemy import inspect, text

from app.database.db_upgrade import _alembic_config, _engine


@pytest.mark.unit
def test_upgrade_preserves_legacy_execution_and_accepts_assignment_snapshot(tmp_path):
    url = f"sqlite:///{tmp_path / 'borg.db'}"
    config = _alembic_config(url)
    command.upgrade(config, "d4b8e2f6a1c3")
    engine = _engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO script_executions (id, hook_type, status, "
                "agent_script_name) VALUES (1646, 'post-restore', 'completed', 'resume')"
            )
        )
    engine.dispose()

    command.upgrade(config, "e5c9a7b2d4f1")
    engine = _engine(url)
    try:
        columns = {
            column["name"]
            for column in inspect(engine).get_columns("script_executions")
        }
        assert {"repository_script_id", "hook_policy"} <= columns
        with engine.begin() as connection:
            row = connection.execute(
                text(
                    "SELECT agent_script_name, repository_script_id, hook_policy "
                    "FROM script_executions WHERE id = 1646"
                )
            ).one()
            assert tuple(row) == ("resume", None, None)
            connection.execute(
                text(
                    "UPDATE script_executions SET repository_script_id = 7, "
                    "hook_policy = :policy WHERE id = 1646"
                ),
                {"policy": '{"continue_on_error": false}'},
            )
    finally:
        engine.dispose()

    command.downgrade(config, "d4b8e2f6a1c3")
    engine = _engine(url)
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(
                        "SELECT agent_script_name FROM script_executions WHERE id = 1646"
                    )
                ).scalar_one()
                == "resume"
            )
        columns = {
            column["name"]
            for column in inspect(engine).get_columns("script_executions")
        }
        assert "repository_script_id" not in columns
        assert "hook_policy" not in columns
    finally:
        engine.dispose()
