"""store the ssh type on repositories with an SSH connection

Revision ID: c1f7a3d9e5b2
Revises: a7c9e1f3b5d2
Create Date: 2026-12-30

The v1 create and import saved an SSH repository with its connection_id but
left repository_type at its `local` default. Only those rows change: rclone,
sftp and agent-executed repositories keep their type.
"""

from alembic import op
import sqlalchemy as sa

revision = "c1f7a3d9e5b2"
down_revision = "a7c9e1f3b5d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE repositories SET repository_type = 'ssh' "
            "WHERE connection_id IS NOT NULL "
            "AND COALESCE(repository_type, 'local') = 'local' "
            "AND COALESCE(executor_type, 'server') != 'agent' "
            "AND COALESCE(execution_target, 'local') != 'agent'"
        )
    )


def downgrade() -> None:
    # The rows that were already `ssh` cannot be told from the changed ones.
    pass
