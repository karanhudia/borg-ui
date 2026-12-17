"""add login sessions

An access token belongs to a login session on the server, so a logout or a
password or sign-in factor change can end it, and refreshing cannot extend it
past the session's absolute end.

Revision ID: a7c9e1f3b5d2
Revises: f2d4b6a8c0e1
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "a7c9e1f3b5d2"
down_revision = "f2d4b6a8c0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Re-runnable step by step: SQLite DDL is not transactional under Alembic.
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("login_sessions"):
        op.create_table(
            "login_sessions",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("refreshed_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )
    indexes = {index["name"] for index in inspector.get_indexes("login_sessions")}
    if "ix_login_sessions_user_id" not in indexes:
        op.create_index("ix_login_sessions_user_id", "login_sessions", ["user_id"])

    columns = {column["name"] for column in inspector.get_columns("users")}
    if "sessions_revoked_at" not in columns:
        op.add_column("users", sa.Column("sessions_revoked_at", sa.DateTime()))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("users")}
    if "sessions_revoked_at" in columns:
        with op.batch_alter_table("users") as batch_op:
            batch_op.drop_column("sessions_revoked_at")
    if inspector.has_table("login_sessions"):
        op.drop_table("login_sessions")
