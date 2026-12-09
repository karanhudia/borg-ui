"""take MQTT out of beta

Revision ID: d4f7b2a9c6e1
Revises: a8c1d5e9f3b7
Create Date: 2026-12-09

MQTT publishing used to need both mqtt_enabled and mqtt_beta_enabled. Only
mqtt_enabled counts now, so an install that left it on with the beta off
would start publishing after the upgrade. Turn it off there instead.
mqtt_beta_enabled stays, unused, so the schema does not change.
"""

from alembic import op
import sqlalchemy as sa

revision = "d4f7b2a9c6e1"
down_revision = "a8c1d5e9f3b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE system_settings SET mqtt_enabled = :off "
            "WHERE mqtt_beta_enabled = :off"
        ).bindparams(off=False)
    )


def downgrade() -> None:
    pass
