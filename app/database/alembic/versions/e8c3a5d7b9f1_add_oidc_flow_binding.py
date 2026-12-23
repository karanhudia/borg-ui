"""add OIDC flow binding columns

A login state remembers the browser that started the flow, and an exchange
grant says what it is for: a login, or linking an identity to one account.

Revision ID: e8c3a5d7b9f1
Revises: e3a9c4f1b7d2
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "e8c3a5d7b9f1"
down_revision = "e3a9c4f1b7d2"
branch_labels = None
depends_on = None


def _columns():
    # fresh Column objects per run: one bound to a table cannot be reused
    return (
        (
            "oidc_login_states",
            sa.Column("browser_binding_hash", sa.String(64), nullable=True),
        ),
        (
            "oidc_exchange_grants",
            sa.Column("purpose", sa.String(), nullable=False, server_default="login"),
        ),
        ("oidc_exchange_grants", sa.Column("user_id", sa.Integer(), nullable=True)),
    )


def upgrade() -> None:
    # Re-runnable step by step: SQLite DDL is not transactional under Alembic.
    inspector = sa.inspect(op.get_bind())
    for table, column in _columns():
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column.name not in existing:
            op.add_column(table, column)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, column in reversed(_columns()):
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column.name in existing:
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_column(column.name)
