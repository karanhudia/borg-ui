"""add repository restore hooks (#1518)

Revision ID: d4b8e2f6a1c3
Revises: c6e1a9d3f7b2
Create Date: 2026-12-01 20:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4b8e2f6a1c3"
down_revision: Union[str, Sequence[str], None] = "c6e1a9d3f7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    sa.Column("pre_restore_script", sa.Text(), nullable=True),
    sa.Column("post_restore_script", sa.Text(), nullable=True),
    sa.Column("pre_restore_hook_timeout", sa.Integer(), server_default="300"),
    sa.Column("post_restore_hook_timeout", sa.Integer(), server_default="300"),
    sa.Column(
        "continue_on_restore_hook_failure",
        sa.Boolean(),
        server_default=sa.false(),
    ),
)


def upgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        for column in _COLUMNS:
            batch.add_column(column)


def downgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        for column in reversed(_COLUMNS):
            batch.drop_column(column.name)
