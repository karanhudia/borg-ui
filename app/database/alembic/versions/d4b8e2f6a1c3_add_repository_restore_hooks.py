"""add repository restore hooks (#1518)

Revision ID: d4b8e2f6a1c3
Revises: d7f2b4e8a1c3
Create Date: 2026-12-01 20:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4b8e2f6a1c3"
down_revision: Union[str, Sequence[str], None] = "d7f2b4e8a1c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns():
    # fresh Column objects per run: one bound to a table cannot be reused
    return (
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
    for column in _columns():
        op.add_column("repositories", column)


def downgrade() -> None:
    for column in reversed(_columns()):
        op.drop_column("repositories", column.name)
