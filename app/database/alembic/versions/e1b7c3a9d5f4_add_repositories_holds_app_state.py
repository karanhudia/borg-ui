"""add repositories holds_app_state

Revision ID: e1b7c3a9d5f4
Revises: c1f7a3d9e5b2
Create Date: 2026-12-10

Marks the repositories whose archives carry Borg UI's own database and secret
key, so their contents stay with admins after the system plan is unlinked or
deleted. Set here for every repository a run of the system plan is known of.
A repository that is only linked needs no flag: the link itself counts.
"""

from alembic import op
import sqlalchemy as sa

revision = "e1b7c3a9d5f4"
down_revision = "c1f7a3d9e5b2"
branch_labels = None
depends_on = None

_USED_BY_THE_SYSTEM_PLAN = (
    "system_role IS NOT NULL",
    "id IN (SELECT target.repository_id FROM backup_plan_run_repositories target "
    "JOIN backup_plan_runs run ON run.id = target.backup_plan_run_id "
    "JOIN backup_plans plan ON plan.id = run.backup_plan_id "
    "WHERE plan.system_role IS NOT NULL)",
    # A system plan deleted since took its runs along; its backups remain, and
    # only they read everything.
    "id IN (SELECT repository_id FROM operations WHERE kind = 'backup' "
    "AND repository_id IS NOT NULL "
    "AND CAST(params AS TEXT) LIKE '%\"read_all\": true%')",
)


def upgrade() -> None:
    # Re-runnable: SQLite DDL is not transactional under Alembic.
    existing = {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("repositories")
    }
    if "holds_app_state" not in existing:
        # A plain ADD COLUMN, not batch mode: batch on SQLite rebuilds the
        # table for an expression server default, and a rebuild of
        # repositories with foreign keys on would cascade its DROP to the
        # tables pointing at it.
        op.add_column(
            "repositories",
            sa.Column(
                "holds_app_state",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
    for used in _USED_BY_THE_SYSTEM_PLAN:
        op.execute(
            sa.text(
                f"UPDATE repositories SET holds_app_state = :yes WHERE {used}"
            ).bindparams(yes=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("holds_app_state")
