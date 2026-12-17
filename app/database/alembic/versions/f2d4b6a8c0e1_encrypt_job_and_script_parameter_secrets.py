"""encrypt agent job secrets and older script parameter passwords

Data only, no schema change:
- agent_jobs: a job that can still run keeps its secrets encrypted; a
  finished one loses them (it is never sent again).
- scheduled_jobs, backup_plans, repositories: password-type values of the
  older script parameter fields, and of the per-source hooks in
  `source_locations`, are encrypted like `backup_plan_scripts`.

Idempotent: a value that already decrypts is left as it is. The downgrade
decrypts what is left; the secrets removed from finished jobs do not come
back (those jobs never run again).

Revision ID: f2d4b6a8c0e1
Revises: e8c3a5d7b9f1
Create Date: 2026-12-05
"""

import json

import sqlalchemy as sa
from alembic import op

from app.services.agent_job_secrets import (
    seal_job_payload,
    strip_job_secrets,
    unseal_job_payload,
)
from app.utils.script_param_secrets import (
    HOOK_TYPES,
    inline_script_secret_names,
    reveal_parameter_values,
    reveal_source_location_parameters,
    seal_parameter_values,
    seal_source_location_parameters,
    secret_parameter_names,
)

revision = "f2d4b6a8c0e1"
down_revision = "e8c3a5d7b9f1"
branch_labels = None
depends_on = None

FINAL_AGENT_JOB_STATUSES = (
    "completed",
    "completed_with_warnings",
    "failed",
    "canceled",
)

agent_jobs = sa.table(
    "agent_jobs",
    sa.column("id", sa.Integer),
    sa.column("status", sa.String),
    sa.column("payload", sa.JSON),
)
scripts = sa.table(
    "scripts", sa.column("id", sa.Integer), sa.column("parameters", sa.Text)
)
scheduled_jobs = sa.table(
    "scheduled_jobs",
    sa.column("id", sa.Integer),
    sa.column("pre_backup_script_id", sa.Integer),
    sa.column("post_backup_script_id", sa.Integer),
    sa.column("pre_backup_script_parameters", sa.JSON),
    sa.column("post_backup_script_parameters", sa.JSON),
)
backup_plans = sa.table(
    "backup_plans",
    sa.column("id", sa.Integer),
    sa.column("pre_backup_script_id", sa.Integer),
    sa.column("post_backup_script_id", sa.Integer),
    sa.column("pre_backup_script_parameters", sa.JSON),
    sa.column("post_backup_script_parameters", sa.JSON),
    sa.column("source_locations", sa.Text),
)
repositories = sa.table(
    "repositories",
    sa.column("id", sa.Integer),
    sa.column("pre_backup_script", sa.Text),
    sa.column("post_backup_script", sa.Text),
    sa.column("pre_backup_script_parameters", sa.JSON),
    sa.column("post_backup_script_parameters", sa.JSON),
    sa.column("source_locations", sa.Text),
)


def _has_table(connection, name: str) -> bool:
    return sa.inspect(connection).has_table(name)


def _script_secret_names(connection):
    names = {}
    for script_id, parameters in connection.execute(
        sa.select(scripts.c.id, scripts.c.parameters)
    ):
        try:
            decoded = json.loads(parameters) if parameters else []
        except (TypeError, ValueError):
            decoded = []
        names[script_id] = secret_parameter_names(
            decoded if isinstance(decoded, list) else []
        )
    return lambda script_id: names.get(script_id, set())


def _decode_locations(raw):
    if not raw:
        return None
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, list) else None


def _update(connection, table, row_id, values):
    if values:
        connection.execute(table.update().where(table.c.id == row_id).values(**values))


def _migrate_agent_jobs(connection, upgrade: bool) -> None:
    rows = connection.execute(
        sa.select(agent_jobs.c.id, agent_jobs.c.status, agent_jobs.c.payload)
    ).fetchall()
    for row_id, status, payload in rows:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if not isinstance(payload, dict) or "secrets" not in payload:
            continue
        if upgrade:
            updated = (
                strip_job_secrets(payload)
                if status in FINAL_AGENT_JOB_STATUSES
                else seal_job_payload(payload)
            )
        else:
            try:
                updated = unseal_job_payload(payload)
            except Exception:
                continue
        if updated != payload:
            _update(connection, agent_jobs, row_id, {"payload": updated})


def _migrate_parameter_fields(connection, table, secret_names_for, upgrade: bool):
    columns = [table.c.id]
    for hook in HOOK_TYPES:
        columns.append(table.c[f"{hook}_backup_script_parameters"])
    has_locations = "source_locations" in table.c
    if has_locations:
        columns.append(table.c.source_locations)
    is_repository = table is repositories
    if is_repository:
        columns += [table.c.pre_backup_script, table.c.post_backup_script]
    else:
        columns += [table.c.pre_backup_script_id, table.c.post_backup_script_id]

    for row in connection.execute(sa.select(*columns)).mappings():
        changes = {}
        for hook in HOOK_TYPES:
            field = f"{hook}_backup_script_parameters"
            values = row[field]
            if isinstance(values, str):
                try:
                    values = json.loads(values)
                except ValueError:
                    continue
            if is_repository:
                names = inline_script_secret_names(row[f"{hook}_backup_script"])
            else:
                names = secret_names_for(row[f"{hook}_backup_script_id"])
            updated = (
                seal_parameter_values(values, names)
                if upgrade
                else reveal_parameter_values(values, names)
            )
            if updated != values:
                changes[field] = updated
        if has_locations:
            locations = _decode_locations(row["source_locations"])
            if locations:
                updated = (
                    seal_source_location_parameters(locations, secret_names_for)
                    if upgrade
                    else reveal_source_location_parameters(locations, secret_names_for)
                )
                if updated != locations:
                    changes["source_locations"] = json.dumps(updated)
        _update(connection, table, row["id"], changes)


def _run(upgrade: bool) -> None:
    connection = op.get_bind()
    if _has_table(connection, "agent_jobs"):
        _migrate_agent_jobs(connection, upgrade)
    if not _has_table(connection, "scripts"):
        return
    secret_names_for = _script_secret_names(connection)
    for name, table in (
        ("scheduled_jobs", scheduled_jobs),
        ("backup_plans", backup_plans),
        ("repositories", repositories),
    ):
        if _has_table(connection, name):
            _migrate_parameter_fields(connection, table, secret_names_for, upgrade)


def upgrade() -> None:
    _run(upgrade=True)


def downgrade() -> None:
    _run(upgrade=False)
