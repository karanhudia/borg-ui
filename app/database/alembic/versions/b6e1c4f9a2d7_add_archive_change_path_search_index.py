"""add the path search index (universal search, spec 6.4a)

Creates only what is cheap: the SQLite FTS5 trigram table and its triggers,
or the PostgreSQL pg_trgm extension, plus the one-row state table. The index
is filled by a background task after startup, never here, so an upgrade
does not block on a large archive_changes table. Where the platform lacks
support the upgrade still succeeds and search keeps the LIKE scan.

Revision ID: b6e1c4f9a2d7
Revises: d4b8e2f6a1c3
Create Date: 2026-12-08 20:00:00.000000

"""

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b6e1c4f9a2d7"
down_revision: Union[str, Sequence[str], None] = "d4b8e2f6a1c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)


def upgrade() -> None:
    from app.services import path_search_index

    op.create_table(
        "path_search_index",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("engine", sa.String(16), nullable=False),
        sa.Column("backfill_to", sa.BigInteger(), nullable=True),
        sa.Column("target_id", sa.BigInteger(), nullable=True),
        sa.Column("ready", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ready_at", sa.DateTime(), nullable=True),
    )
    bind = op.get_bind()
    dialect = bind.dialect.name
    existing = bind.execute(
        sa.text("SELECT engine FROM path_search_index WHERE id = 1")
    ).scalar()
    if existing == "none":
        # A rerun of this revision over a schema it already finished.
        return
    if existing is None:
        target = bind.execute(sa.text("SELECT MAX(id) FROM archive_changes")).scalar()
        engine = {"sqlite": "fts5", "postgresql": "pg_trgm"}.get(dialect, "none")
        # The state row comes first: the SQLite triggers read it.
        bind.execute(
            sa.text(
                "INSERT INTO path_search_index"
                " (id, engine, backfill_to, target_id, ready)"
                " VALUES (1, :engine, 0, :target, :ready)"
            ),
            {
                "engine": engine,
                "target": target or 0,
                "ready": engine == "fts5" and not target,
            },
        )
    try:
        if dialect == "sqlite":
            path_search_index.create_sqlite_objects(bind)
        elif dialect == "postgresql":
            with bind.begin_nested():
                bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    except Exception as exc:
        # Missing FTS5 trigram tokenizer, or a PostgreSQL role that may not
        # create extensions: search works without the index, only slower.
        logger.warning("Path search index unavailable, search uses LIKE: %s", exc)
        if dialect == "sqlite":
            path_search_index.drop_sqlite_objects(bind)
        bind.execute(
            sa.text(
                "UPDATE path_search_index SET engine = 'none', ready = :f WHERE id = 1"
            ),
            {"f": False},
        )


def downgrade() -> None:
    from app.services import path_search_index

    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        path_search_index.drop_sqlite_objects(bind)
    elif bind.dialect.name == "postgresql":
        bind.execute(sa.text(f"DROP INDEX IF EXISTS {path_search_index.PG_INDEX}"))
    op.drop_table("path_search_index")
