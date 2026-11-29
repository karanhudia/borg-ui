"""add execution_target to backup_plan_scripts

Revision ID: c3e9a1f5b7d2
Revises: b4d8f2a6c1e9
Create Date: 2026-11-29

Where a plan-level script runs: "server" (the Borg UI container) or "source"
(the plan's single remote SSH source host).

Before this column, a plan script followed the plan's first database (else
container) source when that source ran its scripts on a remote host. Those
hooks are backfilled to "source" when that host is the plan's single remote
host, so they keep running where they did. A plan spanning several hosts has
no single host to name; its hooks stay on the server.
"""

import json

from alembic import op
import sqlalchemy as sa

revision = "c3e9a1f5b7d2"
down_revision = "b4d8f2a6c1e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {c["name"] for c in inspector.get_columns("backup_plan_scripts")}
    if "execution_target" not in columns:
        with op.batch_alter_table("backup_plan_scripts") as batch:
            batch.add_column(
                sa.Column(
                    "execution_target",
                    sa.String(20),
                    nullable=False,
                    server_default="server",
                )
            )
    _backfill_inherited_source_hooks(op.get_bind())


def _inherited_connection_id(locations):
    for kind in ("database", "container"):
        location = next(
            (loc for loc in locations if isinstance(loc.get(kind), dict)), None
        )
        if not location:
            continue
        if (
            location[kind].get("script_execution_target") == "source"
            and location.get("source_type") == "remote"
            and location.get("source_ssh_connection_id") not in (None, "")
        ):
            return int(location["source_ssh_connection_id"])
    return None


def _single_remote_connection_id(locations):
    ids = {
        int(loc["source_ssh_connection_id"])
        for loc in locations
        if loc.get("source_type") == "remote"
        and loc.get("source_ssh_connection_id") not in (None, "")
    }
    return ids.pop() if len(ids) == 1 else None


def _backfill_inherited_source_hooks(bind) -> None:
    plans = bind.execute(
        sa.text(
            "SELECT DISTINCT p.id, p.source_locations FROM backup_plans p "
            "JOIN backup_plan_scripts s ON s.backup_plan_id = p.id "
            "WHERE s.script_id IS NOT NULL"
        )
    ).fetchall()
    for plan_id, raw in plans:
        try:
            locations = json.loads(raw or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(locations, list):
            continue
        locations = [loc for loc in locations if isinstance(loc, dict)]
        inherited = _inherited_connection_id(locations)
        if inherited is None or inherited != _single_remote_connection_id(locations):
            continue
        bind.execute(
            sa.text(
                "UPDATE backup_plan_scripts SET execution_target = 'source' "
                "WHERE backup_plan_id = :plan_id AND script_id IS NOT NULL"
            ),
            {"plan_id": plan_id},
        )


def downgrade() -> None:
    with op.batch_alter_table("backup_plan_scripts") as batch:
        batch.drop_column("execution_target")
