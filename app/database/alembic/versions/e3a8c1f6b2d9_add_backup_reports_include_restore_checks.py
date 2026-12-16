"""add system_settings backup_reports_include_restore_checks

Revision ID: e3a8c1f6b2d9
Revises: d4f7b2a9c6e1
Create Date: 2026-12-15

The scheduled backup report gains a restore-check section (spec
2026-12-15-restore-check-evidence, phase 1). On by default, existing installs
included.
"""

from alembic import op
import sqlalchemy as sa

revision = "e3a8c1f6b2d9"
down_revision = "d4f7b2a9c6e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Re-runnable: SQLite DDL is not transactional under Alembic.
    existing = {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("system_settings")
    }
    if "backup_reports_include_restore_checks" in existing:
        return
    with op.batch_alter_table("system_settings") as batch:
        batch.add_column(
            sa.Column(
                "backup_reports_include_restore_checks",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("system_settings") as batch:
        batch.drop_column("backup_reports_include_restore_checks")
