"""Keep agent restore hook assignment identity and effective policy.

Revision ID: e5c9a7b2d4f1
Revises: d4b8e2f6a1c3
"""

from alembic import op
import sqlalchemy as sa

revision = "e5c9a7b2d4f1"
down_revision = "d4b8e2f6a1c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "script_executions",
        sa.Column("repository_script_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "script_executions", sa.Column("hook_policy", sa.JSON(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("script_executions", "hook_policy")
    op.drop_column("script_executions", "repository_script_id")
