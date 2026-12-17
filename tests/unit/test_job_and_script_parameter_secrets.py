"""Secrets in agent job payloads and in the older script parameter fields
(GHSA-2hqc I3 + I4): stored encrypted, sent in plain text only to the agent
or the script that needs them, never returned by the API."""

import json
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.core.security import decrypt_secret, encrypt_secret, get_password_hash
from app.database.db_upgrade import _alembic_config, _engine
from app.database.models import (
    AgentJob,
    AgentMachine,
    BackupPlan,
    Repository,
    ScheduledJob,
)
from app.services import agent_job_dispatcher
from app.services.agent_job_secrets import (
    redact_job_payload,
    seal_job_payload,
    strip_job_secrets,
    unseal_job_payload,
)
from app.services.job_history_retention import strip_finished_agent_job_secrets
from app.utils.script_param_secrets import (
    MASKED_VALUE,
    reveal_parameter_value,
    seal_parameter_values,
)
from tests.unit.test_api_backup_plans import (
    _create_repo,
    _create_script,
    _payload,
    _set_plan,
)

PASSPHRASE = "correct horse battery staple"
SCRIPT_PASSWORD = "hunter2-db-password"
PASSWORD_PARAMS = json.dumps(
    [
        {"name": "DB_PASSWORD", "type": "password", "default": "", "required": False},
        {"name": "TARGET", "type": "text", "default": "", "required": False},
    ]
)


def _backup_payload(passphrase=PASSPHRASE):
    return {
        "schema_version": 1,
        "job_kind": "backup.create",
        "repository": {"path": "/backups/r", "borg_version": 1},
        "backup": {"archive_name": "a", "source_paths": ["/srv"]},
        "secrets": {"BORG_PASSPHRASE": {"value": passphrase}},
    }


def _agent(db):
    agent = AgentMachine(
        name="secrets-agent",
        agent_id="agt_secrets",
        token_hash=get_password_hash("secret"),
        token_prefix="secret",
        status="online",
        capabilities=[],
    )
    db.add(agent)
    db.commit()
    return agent


def _job(db, agent, status="queued", payload=None, updated_at=None):
    now = updated_at or datetime.utcnow()
    job = AgentJob(
        agent_machine_id=agent.id,
        job_type="backup",
        status=status,
        payload=payload if payload is not None else _backup_payload(),
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    db.commit()
    return job


def _raw_payload(db, job_id):
    raw = db.execute(
        text("SELECT payload FROM agent_jobs WHERE id = :id"), {"id": job_id}
    ).scalar()
    return raw if isinstance(raw, str) else json.dumps(raw)


# --- agent job payloads (I3) ------------------------------------------------


@pytest.mark.unit
def test_payload_helpers_round_trip():
    sealed = seal_job_payload(_backup_payload())
    entry = sealed["secrets"]["BORG_PASSPHRASE"]
    assert "value" not in entry
    assert decrypt_secret(entry["encrypted"]) == PASSPHRASE
    assert seal_job_payload(sealed) == sealed
    assert unseal_job_payload(sealed) == _backup_payload()
    assert redact_job_payload(sealed)["secrets"] == {
        "BORG_PASSPHRASE": {"redacted": True}
    }
    assert "secrets" not in strip_job_secrets(sealed)
    assert seal_job_payload({"job_kind": "x"}) == {"job_kind": "x"}


@pytest.mark.unit
def test_a_stored_job_holds_no_plain_passphrase(test_db):
    job = _job(test_db, _agent(test_db))

    assert PASSPHRASE not in _raw_payload(test_db, job.id)
    assert unseal_job_payload(job.payload) == _backup_payload()


@pytest.mark.unit
def test_admin_job_routes_show_secret_names_only(
    test_client: TestClient, test_db, admin_headers
):
    job = _job(test_db, _agent(test_db))

    listed = test_client.get("/api/managed-machines/agent-jobs", headers=admin_headers)
    single = test_client.post(
        f"/api/managed-machines/agent-jobs/{job.id}/cancel", headers=admin_headers
    )

    assert listed.status_code == 200 and single.status_code == 200
    for body in (listed.text, single.text):
        assert PASSPHRASE not in body
        assert "encrypted" not in body
    assert single.json()["payload"]["secrets"] == {
        "BORG_PASSPHRASE": {"redacted": True}
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_agent_is_sent_the_plain_passphrase(test_db, monkeypatch):
    job = _job(test_db, _agent(test_db))
    send = AsyncMock()
    manager = agent_job_dispatcher.agent_connection_manager
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "send_command", send)

    assert await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)

    sent = send.await_args.kwargs["payload"]
    assert sent["secrets"] == {"BORG_PASSPHRASE": {"value": PASSPHRASE}}


@pytest.mark.unit
def test_retention_removes_the_secrets_of_finished_jobs_only(test_db):
    agent = _agent(test_db)
    old = datetime.utcnow() - timedelta(hours=2)
    finished = _job(test_db, agent, status="completed", updated_at=old)
    young = _job(test_db, agent, status="failed")
    queued = _job(test_db, agent, status="queued", updated_at=old)

    removed = strip_finished_agent_job_secrets(
        test_db, datetime.utcnow() - timedelta(hours=1)
    )

    test_db.expire_all()
    assert removed == 1
    assert "secrets" not in test_db.get(AgentJob, finished.id).payload
    assert "secrets" in test_db.get(AgentJob, young.id).payload
    assert "secrets" in test_db.get(AgentJob, queued.id).payload


# --- older script parameter fields (I4) -------------------------------------


@pytest.mark.unit
def test_parameter_helpers_keep_a_masked_value():
    names = {"DB_PASSWORD"}
    sealed = seal_parameter_values(
        {"DB_PASSWORD": SCRIPT_PASSWORD, "TARGET": "db"}, names
    )
    assert sealed["TARGET"] == "db"
    assert reveal_parameter_value(sealed["DB_PASSWORD"]) == SCRIPT_PASSWORD
    assert seal_parameter_values(sealed, names) == sealed
    kept = seal_parameter_values({"DB_PASSWORD": MASKED_VALUE}, names, sealed)
    assert kept["DB_PASSWORD"] == sealed["DB_PASSWORD"]
    assert seal_parameter_values({"DB_PASSWORD": MASKED_VALUE}, names) == {}


@pytest.mark.unit
def test_schedule_script_passwords_are_encrypted_and_masked(
    test_client: TestClient, test_db, admin_headers
):
    repo = _create_repo(test_db, "Schedule repo", "/repos/schedule")
    script = _create_script(test_db, "Dump database", parameters=PASSWORD_PARAMS)

    created = test_client.post(
        "/api/schedule/",
        json={
            "name": "Nightly",
            "cron_expression": "0 2 * * *",
            "timezone": "UTC",
            "repository_id": repo.id,
            "enabled": False,
            "pre_backup_script_id": script.id,
            "pre_backup_script_parameters": {
                "DB_PASSWORD": SCRIPT_PASSWORD,
                "TARGET": "db",
            },
        },
        headers=admin_headers,
    )
    assert created.status_code == 200, created.text
    schedule = test_db.query(ScheduledJob).one()
    stored = schedule.pre_backup_script_parameters
    assert stored["TARGET"] == "db"
    assert decrypt_secret(stored["DB_PASSWORD"]) == SCRIPT_PASSWORD

    listed = test_client.get("/api/schedule/", headers=admin_headers)
    assert SCRIPT_PASSWORD not in listed.text
    entry = next(j for j in listed.json()["jobs"] if j["id"] == schedule.id)
    assert entry["pre_backup_script_parameters"] == {
        "DB_PASSWORD": MASKED_VALUE,
        "TARGET": "db",
    }

    # The edit form sends the mask back: the stored password stays.
    updated = test_client.put(
        f"/api/schedule/{schedule.id}",
        json={"pre_backup_script_parameters": entry["pre_backup_script_parameters"]},
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    test_db.expire_all()
    kept = test_db.get(ScheduledJob, schedule.id).pre_backup_script_parameters
    assert decrypt_secret(kept["DB_PASSWORD"]) == SCRIPT_PASSWORD


@pytest.mark.unit
def test_plan_script_passwords_are_encrypted_and_masked(
    test_client: TestClient, test_db, admin_headers
):
    _set_plan(test_db, "pro")
    repo = _create_repo(test_db, "Plan repo", "/repos/plan")
    script = _create_script(test_db, "Export container", parameters=PASSWORD_PARAMS)
    location = {
        "source_type": "local",
        "source_ssh_connection_id": None,
        "agent_machine_id": None,
        "paths": ["/var/tmp/borg-ui/container-exports/pg"],
        "container": {
            "container_name": "pg",
            "backup_mode": "export",
            "export_path": "/var/tmp/borg-ui/container-exports/pg",
            "script_execution_target": "source",
            "pre_backup_script_id": script.id,
            "pre_backup_script_parameters": {
                "DB_PASSWORD": SCRIPT_PASSWORD,
                "TARGET": "pg",
            },
        },
    }
    payload = _payload(
        [repo.id],
        source_directories=["/var/tmp/borg-ui/container-exports/pg"],
        source_locations=[location],
        pre_backup_script_id=script.id,
        pre_backup_script_parameters={"DB_PASSWORD": SCRIPT_PASSWORD},
    )

    created = test_client.post(
        "/api/backup-plans/", json=payload, headers=admin_headers
    )
    assert created.status_code == 201, created.text
    assert SCRIPT_PASSWORD not in created.text
    body = created.json()
    assert body["pre_backup_script_parameters"] == {"DB_PASSWORD": MASKED_VALUE}
    masked_hook = body["source_locations"][0]["container"]
    assert masked_hook["pre_backup_script_parameters"] == {
        "DB_PASSWORD": MASKED_VALUE,
        "TARGET": "pg",
    }

    plan = test_db.get(BackupPlan, body["id"])
    assert SCRIPT_PASSWORD not in plan.source_locations
    assert SCRIPT_PASSWORD not in json.dumps(plan.pre_backup_script_parameters)

    detail = test_client.get(f"/api/backup-plans/{plan.id}", headers=admin_headers)
    assert detail.status_code == 200
    assert SCRIPT_PASSWORD not in detail.text

    # Saving the form as shown keeps both stored passwords.
    resent = dict(payload)
    resent["source_locations"] = body["source_locations"]
    resent["pre_backup_script_parameters"] = body["pre_backup_script_parameters"]
    updated = test_client.put(
        f"/api/backup-plans/{plan.id}", json=resent, headers=admin_headers
    )
    assert updated.status_code == 200, updated.text
    test_db.expire_all()
    plan = test_db.get(BackupPlan, plan.id)
    stored_hook = json.loads(plan.source_locations)[0]["container"]
    assert (
        decrypt_secret(stored_hook["pre_backup_script_parameters"]["DB_PASSWORD"])
        == SCRIPT_PASSWORD
    )
    assert (
        decrypt_secret(plan.pre_backup_script_parameters["DB_PASSWORD"])
        == SCRIPT_PASSWORD
    )


@pytest.mark.unit
def test_repository_inline_script_passwords_are_encrypted_and_masked(
    test_client: TestClient, test_db, admin_headers
):
    repo = _create_repo(test_db, "Inline repo", "/repos/inline")

    updated = test_client.put(
        f"/api/repositories/{repo.id}",
        json={
            "pre_backup_script": 'pg_dump --password="${DB_PASSWORD}" ${TARGET}',
            "pre_backup_script_parameters": {
                "DB_PASSWORD": SCRIPT_PASSWORD,
                "TARGET": "db",
            },
        },
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    test_db.expire_all()
    stored = test_db.get(Repository, repo.id).pre_backup_script_parameters
    assert stored["TARGET"] == "db"
    assert decrypt_secret(stored["DB_PASSWORD"]) == SCRIPT_PASSWORD

    listed = test_client.get("/api/repositories/", headers=admin_headers)
    assert SCRIPT_PASSWORD not in listed.text
    repos = listed.json()["repositories"]
    entry = next(item for item in repos if item["id"] == repo.id)
    assert entry["pre_backup_script_parameters"] == {
        "DB_PASSWORD": MASKED_VALUE,
        "TARGET": "db",
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_inline_script_gets_the_plain_password(test_db, monkeypatch):
    from app.services import script_library_executor

    repo = _create_repo(
        test_db,
        "Inline run",
        "/repos/inline-run",
        pre_backup_script="echo ${DB_PASSWORD}",
        pre_backup_script_parameters={"DB_PASSWORD": encrypt_secret(SCRIPT_PASSWORD)},
    )
    seen = {}

    async def fake_execute_script(script, timeout, env, context):
        seen.update(env)
        return {"success": True, "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(script_library_executor, "execute_script", fake_execute_script)
    executor = script_library_executor.ScriptLibraryExecutor(test_db)

    await executor.execute_inline_script(
        repository=repo,
        script_content=repo.pre_backup_script,
        script_type="pre-backup",
        timeout=30,
    )

    assert seen["DB_PASSWORD"] == SCRIPT_PASSWORD


# --- migration -------------------------------------------------------------

POSTGRES_URL = os.getenv("BORG_TEST_POSTGRES_URL")
REVISION = "f2d4b6a8c0e1"
PREVIOUS = "e8c3a5d7b9f1"


def _migrate(url, target, *, down=False):
    engine = _engine(url)
    config = _alembic_config(url)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, target)
        connection.commit()
    engine.dispose()


def _filler(column_type):
    try:
        kind = column_type.python_type
    except NotImplementedError:
        return None
    if kind is bool:
        return False
    if kind is int:
        return 1
    if kind is float:
        return 0.0
    if kind is datetime:
        return datetime(2026, 1, 1)
    if kind in (dict, list):
        return {}
    return "x"


def _insert(connection, table, values):
    """Insert a row, filling required columns the test does not care about.
    JSON columns take the decoded value, so the dialect stores it its way."""
    reflected = sa.Table(table, sa.MetaData(), autoload_with=connection)
    row = {}
    for column in reflected.columns:
        if column.name in values:
            value = values[column.name]
            if isinstance(column.type, sa.JSON) and isinstance(value, str):
                value = json.loads(value)
            row[column.name] = value
        elif (
            not column.nullable
            and not column.primary_key
            and column.server_default is None
        ):
            row[column.name] = _filler(column.type)
    return connection.execute(
        reflected.insert().values(**row).returning(reflected.c.id)
    ).scalar()


def _reset_postgres(url):
    engine = _engine(url)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.mark.unit
def test_migration_encrypts_open_secrets_and_drops_finished_ones(tmp_path):
    _exercise_migration(f"sqlite:///{tmp_path / 'borg.db'}")


@pytest.mark.unit
@pytest.mark.skipif(not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set")
def test_migration_and_retention_on_postgresql():
    _reset_postgres(POSTGRES_URL)
    _exercise_migration(POSTGRES_URL)

    # The retention filter reads the JSON payload in SQL.
    _migrate(POSTGRES_URL, "head")
    engine = _engine(POSTGRES_URL)
    db = sessionmaker(bind=engine)()
    try:
        agent = _agent(db)
        old = datetime.utcnow() - timedelta(hours=2)
        finished = _job(db, agent, status="canceled", updated_at=old)
        queued = _job(db, agent, status="queued", updated_at=old)
        bare = _job(db, agent, status="completed", payload={"job_kind": "x"})
        assert PASSPHRASE not in _raw_payload(db, queued.id)

        removed = strip_finished_agent_job_secrets(
            db, datetime.utcnow() - timedelta(hours=1)
        )

        db.expire_all()
        assert removed == 1
        assert "secrets" not in db.get(AgentJob, finished.id).payload
        assert "secrets" in db.get(AgentJob, queued.id).payload
        assert db.get(AgentJob, bare.id).payload == {"job_kind": "x"}
    finally:
        db.close()
        engine.dispose()


def _text(value):
    """A JSON column as text: SQLite returns it so, PostgreSQL decodes it."""
    return value if value is None or isinstance(value, str) else json.dumps(value)


def _exercise_migration(url):
    _migrate(url, PREVIOUS)
    engine = _engine(url)
    plain = json.dumps(_backup_payload())
    location = [
        {
            "source_type": "local",
            "paths": ["/x"],
            "database": {
                "pre_backup_script_id": 0,
                "pre_backup_script_parameters": {"DB_PASSWORD": SCRIPT_PASSWORD},
            },
        }
    ]
    with engine.begin() as connection:
        agent_id = _insert(
            connection,
            "agent_machines",
            {"name": "m", "agent_id": "agt_m", "token_hash": "h", "status": "online"},
        )
        queued = _insert(
            connection,
            "agent_jobs",
            {
                "agent_machine_id": agent_id,
                "job_type": "backup",
                "status": "queued",
                "payload": plain,
            },
        )
        finished = _insert(
            connection,
            "agent_jobs",
            {
                "agent_machine_id": agent_id,
                "job_type": "backup",
                "status": "completed",
                "payload": plain,
            },
        )
        script_id = _insert(
            connection,
            "scripts",
            {"name": "dump", "file_path": "x.sh", "parameters": PASSWORD_PARAMS},
        )
        location[0]["database"]["pre_backup_script_id"] = script_id
        schedule_id = _insert(
            connection,
            "scheduled_jobs",
            {
                "name": "s",
                "pre_backup_script_id": script_id,
                "pre_backup_script_parameters": json.dumps(
                    {"DB_PASSWORD": SCRIPT_PASSWORD, "TARGET": "db"}
                ),
            },
        )
        plan_id = _insert(
            connection,
            "backup_plans",
            {
                "name": "p",
                "pre_backup_script_id": script_id,
                "pre_backup_script_parameters": json.dumps(
                    {"DB_PASSWORD": SCRIPT_PASSWORD}
                ),
                "source_locations": json.dumps(location),
            },
        )
        repo_id = _insert(
            connection,
            "repositories",
            {
                "name": "r",
                "path": "/r",
                "pre_backup_script": "echo ${DB_PASSWORD}",
                "pre_backup_script_parameters": json.dumps(
                    {"DB_PASSWORD": SCRIPT_PASSWORD}
                ),
            },
        )
    engine.dispose()

    _migrate(url, REVISION)

    engine = _engine(url)
    with engine.connect() as connection:

        def value(sql, row_id):
            return _text(connection.execute(text(sql), {"id": row_id}).scalar())

        queued_payload = json.loads(
            value("SELECT payload FROM agent_jobs WHERE id = :id", queued)
        )
        finished_payload = json.loads(
            value("SELECT payload FROM agent_jobs WHERE id = :id", finished)
        )
        schedule_params = value(
            "SELECT pre_backup_script_parameters FROM scheduled_jobs WHERE id = :id",
            schedule_id,
        )
        plan_params = value(
            "SELECT pre_backup_script_parameters FROM backup_plans WHERE id = :id",
            plan_id,
        )
        plan_locations = value(
            "SELECT source_locations FROM backup_plans WHERE id = :id", plan_id
        )
        repo_params = value(
            "SELECT pre_backup_script_parameters FROM repositories WHERE id = :id",
            repo_id,
        )
    engine.dispose()

    assert unseal_job_payload(queued_payload) == _backup_payload()
    assert PASSPHRASE not in json.dumps(queued_payload)
    assert "secrets" not in finished_payload
    for stored in (schedule_params, plan_params, plan_locations, repo_params):
        assert SCRIPT_PASSWORD not in stored
    assert json.loads(schedule_params)["TARGET"] == "db"
    assert decrypt_secret(json.loads(repo_params)["DB_PASSWORD"]) == SCRIPT_PASSWORD

    # The downgrade restores plain values.
    _migrate(url, PREVIOUS, down=True)
    engine = _engine(url)
    with engine.connect() as connection:
        restored = connection.execute(
            text("SELECT pre_backup_script_parameters FROM scheduled_jobs")
        ).scalar()
        restored = _text(restored)
        restored_job = connection.execute(
            text("SELECT payload FROM agent_jobs WHERE id = :id"), {"id": queued}
        ).scalar()
        restored_job = _text(restored_job)
    engine.dispose()
    assert json.loads(restored)["DB_PASSWORD"] == SCRIPT_PASSWORD
    assert json.loads(restored_job) == _backup_payload()
