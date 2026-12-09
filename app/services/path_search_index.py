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


def _trigram_available(connection) -> bool:
    try:
        connection.exec_driver_sql(
            "CREATE VIRTUAL TABLE temp.trigram_probe USING fts5(p, tokenize='trigram')"
        )
        connection.exec_driver_sql("DROP TABLE temp.trigram_probe")
        return True
    except Exception as exc:
        message = str(exc).lower()
        if "no such tokenizer" in message or "no such module" in message:
            return False
        raise


def disable_if_unsupported(db) -> bool:
    """The migration checked for the trigram tokenizer once. A database later
    opened by a SQLite without it (an older host Python) would fail every
    archive_changes write in the triggers, so drop them and fall back to
    LIKE. The FTS table stays: it cannot be dropped without its module.
    True when it switched the index off."""
    state = index_state(db)
    if state is None or state.engine != "fts5":
        return False
    connection = db.connection()
    if _trigram_available(connection):
        return False
    for suffix in ("ai", "ad", "au"):
        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {FTS_TABLE}_{suffix}")
    state.engine = "none"
    state.ready = False
    db.commit()
    return True


def index_state(db):
    from app.database.models import PathSearchIndex

    return db.get(PathSearchIndex, 1)


def build_step(db, batch: int = 50_000) -> bool:
    """One unit of index building; True once the index is ready (or there is
    nothing to build). Each call is one short transaction, so writers wait
    for at most one batch."""
    from sqlalchemy import text

    from app.utils.datetime_utils import utc_now

    state = index_state(db)
    if state is None or state.engine == "none" or state.ready:
        return True
    if state.engine == "pg_trgm":
        # A concurrent build waits for every transaction older than itself,
        # this session's own included: end it first or the build never ends.
        db.commit()
        ready = _build_postgres_index(db)
        state = index_state(db)
    else:
        # Take the write lock first, then read progress under it: a second
        # builder (a rolling deploy) waits here instead of moving backfill_to
        # back, which would make the delete trigger skip indexed rows.
        db.execute(text(f"UPDATE {STATE_TABLE} SET id = id WHERE id = 1"))
        db.refresh(state)
        frm, to = state.backfill_to or 0, state.target_id or 0
        upto = db.execute(
            text(
                "SELECT MAX(id) FROM (SELECT id FROM archive_changes"
                " WHERE id > :frm AND id <= :to ORDER BY id LIMIT :n)"
            ),
            {"frm": frm, "to": to, "n": batch},
        ).scalar()
        upto = to if upto is None else upto
        # Same transaction as the new backfill_to, which the triggers read:
        # a row is indexed by exactly one of the two.
        db.execute(
            text(
                f"INSERT INTO {FTS_TABLE}(rowid, path) SELECT id, path"
                " FROM archive_changes WHERE id > :frm AND id <= :upto"
            ),
            {"frm": frm, "upto": upto},
        )
        state.backfill_to = upto
        ready = upto >= to
    if ready:
        state.ready = True
        state.ready_at = utc_now()
    db.commit()
    return ready


def _build_postgres_index(db) -> bool:
    """CREATE INDEX CONCURRENTLY, which writers do not wait for. It cannot
    run in a transaction, hence its own AUTOCOMMIT connection. An earlier
    build that was interrupted leaves an invalid index: drop and rebuild."""
    from sqlalchemy import text

    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    valid_sql = text(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
        " WHERE c.relname = :name"
    )
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        valid = conn.execute(valid_sql, {"name": PG_INDEX}).scalar()
        if valid is False:
            conn.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {PG_INDEX}"))
        if not valid:
            conn.execute(
                text(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {PG_INDEX}"
                    " ON archive_changes USING gin (lower(path) gin_trgm_ops)"
                )
            )
        return bool(conn.execute(valid_sql, {"name": PG_INDEX}).scalar())


async def start_path_search_index(
    initial_delay_seconds: float = 60.0, pause_seconds: float = 0.5
) -> None:
    """Background loop: build the index in short steps after startup, with a
    pause between them so backups and history indexing get the write lock."""
    import asyncio

    import structlog

    logger = structlog.get_logger()

    def step() -> tuple[bool, object, object]:
        from app.database.database import SessionLocal

        db = SessionLocal()
        try:
            done = build_step(db)
            state = index_state(db)
            return (
                done,
                getattr(state, "backfill_to", None),
                getattr(state, "target_id", None),
            )
        finally:
            db.close()

    def check() -> bool:
        from app.database.database import SessionLocal

        db = SessionLocal()
        try:
            return disable_if_unsupported(db)
        finally:
            db.close()

    # At once, not after the delay: until then every history write would
    # fail. Until it completes, since a ready index skips straight past it.
    while True:
        try:
            if await asyncio.to_thread(check):
                logger.warning(
                    "Path search index disabled: this SQLite lacks the FTS5"
                    " trigram tokenizer; filename search falls back to a scan"
                )
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Path search index check failed", error=str(exc))
            await asyncio.sleep(60)

    await asyncio.sleep(initial_delay_seconds)
    steps = 0
    while True:
        try:
            done, at, target = await asyncio.to_thread(step)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let the loop die on a transient error
            logger.warning("Path search index step failed", error=str(exc))
            await asyncio.sleep(60)
            continue
        if done:
            if steps:
                logger.info("Path search index ready", steps=steps)
            return
        steps += 1
        if steps == 1:
            logger.info("Path search index build started", target=target)
        elif steps % 10 == 0:
            logger.info("Path search index build progress", at=at, target=target)
        await asyncio.sleep(pause_seconds)


def index_serves(db, q: str) -> bool:
    """Whether the trigram index may answer this term. Under 3 characters a
    trigram index has nothing to look up; on SQLite, FTS5 handles LIKE with
    an ESCAPE clause by scanning everything, so terms holding LIKE's special
    characters take the plain path, which matches them literally."""
    if len(q) < 3:
        return False
    state = index_state(db)
    if state is None or not state.ready or state.engine == "none":
        return False
    return not (state.engine == "fts5" and any(c in q for c in "%_\\"))


def fts_table():
    from sqlalchemy import column, table

    return table(FTS_TABLE, column("rowid"), column("path"))
