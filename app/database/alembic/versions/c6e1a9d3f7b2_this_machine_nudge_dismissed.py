"""add this_machine_nudge_dismissed_until to system_settings

Revision ID: c6e1a9d3f7b2
Revises: c6e1f9a3b7d2
Create Date: 2026-11-28

Hides the "This machine" off-machine nudge for 30 days after a dismiss.
"""

from alembic import op
import sqlalchemy as sa

revision = "c6e1a9d3f7b2"
down_revision = "c6e1f9a3b7d2"
branch_labels = None
depends_on = None

COLUMN = "this_machine_nudge_dismissed_until"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if COLUMN not in {c["name"] for c in inspector.get_columns("system_settings")}:
        with op.batch_alter_table("system_settings") as batch:
            batch.add_column(sa.Column(COLUMN, sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("system_settings") as batch:
        batch.drop_column(COLUMN)
