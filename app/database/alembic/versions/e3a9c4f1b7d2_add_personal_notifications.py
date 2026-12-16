"""add personal notification services

Revision ID: e3a9c4f1b7d2
Revises: e3a8c1f6b2d9
Create Date: 2026-12-15

A notification service may belong to a user (owner_user_id), and an admin
switch decides whether users may have them (spec
2026-12-15-user-notification-channels).
"""

from alembic import op
import sqlalchemy as sa

revision = "e3a9c4f1b7d2"
down_revision = "e3a8c1f6b2d9"
branch_labels = None
depends_on = None


def _columns(table: str) -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # Re-runnable: SQLite DDL is not transactional under Alembic.
    if "owner_user_id" not in _columns("notification_settings"):
        with op.batch_alter_table("notification_settings") as batch:
            batch.add_column(
                sa.Column(
                    "owner_user_id",
                    sa.Integer(),
                    sa.ForeignKey(
                        "users.id",
                        name="fk_notification_settings_owner_user_id",
                        ondelete="CASCADE",
                    ),
                    nullable=True,
                )
            )
            batch.create_index(
                "ix_notification_settings_owner_user_id", ["owner_user_id"]
            )
    if "personal_notifications_enabled" not in _columns("system_settings"):
        with op.batch_alter_table("system_settings") as batch:
            batch.add_column(
                sa.Column(
                    "personal_notifications_enabled",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )
            )


def downgrade() -> None:
    # Without owner_user_id a personal service would read as an instance one:
    # listed to admins with its URL and sent every event. Drop them first.
    personal = "SELECT id FROM notification_settings WHERE owner_user_id IS NOT NULL"
    op.execute(
        f"DELETE FROM repository_notifications WHERE notification_setting_id IN ({personal})"
    )
    op.execute("DELETE FROM notification_settings WHERE owner_user_id IS NOT NULL")
    with op.batch_alter_table("system_settings") as batch:
        batch.drop_column("personal_notifications_enabled")
    with op.batch_alter_table("notification_settings") as batch:
        batch.drop_index("ix_notification_settings_owner_user_id")
        batch.drop_column("owner_user_id")
