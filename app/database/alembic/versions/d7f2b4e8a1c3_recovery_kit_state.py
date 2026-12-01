"""add recovery kit state to system_settings

Revision ID: d7f2b4e8a1c3
Revises: c6e1a9d3f7b2
Create Date: 2026-12-01

Remembers which "This machine" state the last downloaded recovery kit
covers, so the card can ask for a new one when it goes stale.
"""

from alembic import op
import sqlalchemy as sa

revision = "d7f2b4e8a1c3"
down_revision = "c6e1a9d3f7b2"
branch_labels = None
depends_on = None

COLUMNS = (
    ("recovery_kit_fingerprint", sa.String()),
    ("recovery_kit_downloaded_at", sa.DateTime()),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    present = {c["name"] for c in inspector.get_columns("system_settings")}
    missing = [(name, kind) for name, kind in COLUMNS if name not in present]
    if missing:
        with op.batch_alter_table("system_settings") as batch:
            for name, kind in missing:
                batch.add_column(sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("system_settings") as batch:
        for name, _ in reversed(COLUMNS):
            batch.drop_column(name)
