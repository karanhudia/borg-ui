"""The trigram index behind filename search (spec 2026-09-16-pro-roadmap-
search-space-source-guard, 6.4a).

SQLite: an external-content FTS5 table with the trigram tokenizer over
archive_changes.path, kept in step by triggers. PostgreSQL: a GIN index on
lower(path) with gin_trgm_ops. The migration creates only the cheap parts;
the index is filled in the background so an upgrade never blocks on it.

While a SQLite backfill runs, a row is in the FTS table exactly when its id
is at or below `backfill_to` (the backfill put it there) or above
`target_id` (a trigger put it there, it was written after the migration).
The triggers act only on such rows: an FTS5 'delete' for a row the index
never held corrupts an external-content index.
"""

FTS_TABLE = "archive_changes_path_fts"
PG_INDEX = "ix_archive_changes_path_trgm"
STATE_TABLE = "path_search_index"

_HELD = (
    "{row}.id <= (SELECT COALESCE(backfill_to, 0) FROM path_search_index WHERE id = 1)"
    " OR {row}.id > (SELECT COALESCE(target_id, 0) FROM path_search_index WHERE id = 1)"
)

_SQLITE_OBJECTS = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
    "path, content='archive_changes', content_rowid='id', tokenize='trigram')",
    f"CREATE TRIGGER IF NOT EXISTS {FTS_TABLE}_ai AFTER INSERT ON archive_changes"
    f" WHEN {_HELD.format(row='new')} BEGIN"
    f" INSERT INTO {FTS_TABLE}(rowid, path) VALUES (new.id, new.path); END",
    f"CREATE TRIGGER IF NOT EXISTS {FTS_TABLE}_ad AFTER DELETE ON archive_changes"
    f" WHEN {_HELD.format(row='old')} BEGIN"
    f" INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, path)"
    " VALUES ('delete', old.id, old.path); END",
    f"CREATE TRIGGER IF NOT EXISTS {FTS_TABLE}_au AFTER UPDATE OF path ON archive_changes"
    f" WHEN {_HELD.format(row='old')} BEGIN"
    f" INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, path)"
    " VALUES ('delete', old.id, old.path);"
    f" INSERT INTO {FTS_TABLE}(rowid, path) VALUES (new.id, new.path); END",
)


def create_sqlite_objects(connection) -> None:
    """The FTS5 table and its triggers. Raises sqlite3.OperationalError
    (wrapped by SQLAlchemy) where FTS5 or the trigram tokenizer is missing.
    The state row must exist first: the triggers read it."""
    for statement in _SQLITE_OBJECTS:
        connection.exec_driver_sql(statement)


def drop_sqlite_objects(connection) -> None:
    for suffix in ("ai", "ad", "au"):
        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {FTS_TABLE}_{suffix}")
    connection.exec_driver_sql(f"DROP TABLE IF EXISTS {FTS_TABLE}")
