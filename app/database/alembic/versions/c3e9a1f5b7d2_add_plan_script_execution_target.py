"""add execution_target to backup_plan_scripts

Revision ID: c3e9a1f5b7d2
Revises: b4d8f2a6c1e9
Create Date: 2026-11-29

Where a plan-level script runs: "server" (the Borg UI container, the old
behaviour) or "source" (the plan's single remote SSH source host).
"""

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


def downgrade() -> None:
    with op.batch_alter_table("backup_plan_scripts") as batch:
        batch.drop_column("execution_target")
