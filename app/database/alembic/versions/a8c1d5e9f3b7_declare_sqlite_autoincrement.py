"""declare AUTOINCREMENT on the SQLite tables that lost it

Revision ID: a8c1d5e9f3b7
Revises: b6e1c4f9a2d7
Create Date: 2026-12-08

Without AUTOINCREMENT SQLite hands the id of a deleted newest row to the next
insert. The models declare it on every table with an integer primary key, but
tables created by a revision and tables rebuilt in batch mode came out without
it, so on SQLite a new operation could take the id of one just deleted and
with it what is kept by that id outside the database: its run log is opened
for appending and still held the deleted operation's output.

Each affected table is rebuilt with the declaration. Reflection does not see
expression indexes, so an index the rebuild lost is created again from its
stored definition. archive_changes is left as it is: it is by far the largest
table and nothing refers to its ids. PostgreSQL never reuses an id and is
not touched.

The downgrade does nothing: the declaration changes no column, and older
code runs unchanged on tables that have it.
"""

from alembic import op

revision = "a8c1d5e9f3b7"
down_revision = "b6e1c4f9a2d7"
branch_labels = None
depends_on = None

TABLES = (
    "agent_jobs",
    "api_tokens",
    "archives",
    "availability_schedule_skips",
    "backup_plan_run_repositories",
    "backup_plans",
    "mcp_activity",
    "mcp_confirmations",
    "operation_backup_retry_lineage",
    "operations",
    "operations_runner_lease",
    "prune_comparisons",
    "repository_size_samples",
    "repository_storage",
    "scheduled_jobs",
    "script_executions",
    "system_settings",
)


def _indexes(bind, table) -> dict[str, str]:
    rows = bind.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master "
        "WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
        (table,),
    )
    return {name: sql for name, sql in rows}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    for table in TABLES:
        definition = bind.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).scalar()
        if definition is None or "AUTOINCREMENT" in definition.upper():
            continue
        before = _indexes(bind, table)
        with op.batch_alter_table(
            table, recreate="always", table_kwargs={"sqlite_autoincrement": True}
        ):
            pass
        kept = _indexes(bind, table)
        for name, sql in before.items():
            if name not in kept:
                op.execute(sql)


def downgrade() -> None:
    pass
