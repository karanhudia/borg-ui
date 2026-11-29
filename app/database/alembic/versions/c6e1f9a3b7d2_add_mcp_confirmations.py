"""add MCP confirmations

Revision ID: c6e1f9a3b7d2
Revises: c3e9a1f5b7d2
Create Date: 2026-11-28

Destructive MCP tools answer first with a preview and a code; the code is
stored hashed here and confirms one call (spec 2026-11-14-mcp-server, 5.6).
"""

import sqlalchemy as sa
from alembic import op

revision = "c6e1f9a3b7d2"
down_revision = "c3e9a1f5b7d2"
branch_labels = None
depends_on = None

TABLE = "mcp_confirmations"


INDEXES = {
    "ix_mcp_confirmations_id": ["id"],
    "ix_mcp_confirmations_code_hash": ["code_hash"],
    "ix_mcp_confirmations_expires_at": ["expires_at"],
}


def upgrade() -> None:
    # Re-runnable step by step: SQLite DDL is not transactional under
    # Alembic, so an interrupted upgrade may have made the table only.
    inspector = sa.inspect(op.get_bind())
    if TABLE not in inspector.get_table_names():
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("code_hash", sa.String(64), nullable=False),
            sa.Column(
                "connection_id",
                sa.Integer(),
                sa.ForeignKey("api_tokens.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("tool", sa.String(64), nullable=False),
            sa.Column("args_hash", sa.String(64), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("used_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        inspector = sa.inspect(op.get_bind())
    existing = {index["name"] for index in inspector.get_indexes(TABLE)}
    for name, columns in INDEXES.items():
        if name not in existing:
            op.create_index(name, TABLE, columns)


def downgrade() -> None:
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(TABLE)
