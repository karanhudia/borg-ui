"""Borg UI's PostgreSQL database as a folder of COPY files, and back.

No pg_dump: the image has no PostgreSQL client, and a client must be at least
the server's major version. COPY over the app's own connection works with any
server version and needs no rights beyond owning the tables.

dump: one REPEATABLE READ snapshot, so every table is read at the same moment,
as pg_dump does. One `<table>.copy` file per table, plus a manifest with the
Alembic revision and the column lists. Derived tables are left out (`_skipped`).

restore: one transaction, so it applies completely or not at all (PostgreSQL
DDL is transactional). Drop Borg UI's tables, build the archived revision with
the migrations, load the rows, reset the sequences, upgrade to head.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path

import psycopg
from alembic import command
from psycopg import sql
from sqlalchemy import MetaData, text
from sqlalchemy.engine import Connection

log = logging.getLogger("borg_ui.pg_snapshot")

MANIFEST = "manifest.json"
FORMAT = 1
_BLOCK = 1 << 20
# A session still holding one of Borg UI's tables makes the restore give up
# rather than wait: nothing has changed then.
LOCK_TIMEOUT = "10s"
_TABLES = (
    "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() "
    "ORDER BY tablename"
)
_SEQUENCES = (
    "SELECT sequencename, last_value FROM pg_sequences "
    "WHERE schemaname = current_schema()"
)
# Each sequence of a column (serial or identity) with the column's table.
_COLUMN_SEQUENCES = (
    "SELECT s.relname, t.relname FROM pg_class s "
    "JOIN pg_depend d ON d.objid = s.oid AND d.deptype IN ('a', 'i') "
    "AND d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass "
    "JOIN pg_class t ON t.oid = d.refobjid "
    "WHERE s.relkind = 'S' AND s.relnamespace = current_schema()::regnamespace"
)
# COPY writes and reads text by these session settings: the same on both
# sides, whatever the server, database or role defaults to (as pg_dump does).
_TEXT_FORMAT = (
    "SET LOCAL DateStyle = 'ISO, YMD'",
    "SET LOCAL IntervalStyle = 'postgres'",
    "SET LOCAL extra_float_digits = 3",
    "SET LOCAL client_encoding = 'UTF8'",
)


def _owned(table: str) -> bool:
    """One of Borg UI's tables. Anything else in the schema is someone
    else's: never dumped, never dropped."""
    from app.database.database import Base
    import app.database.models  # noqa: F401  (registers every table on Base)

    return table in Base.metadata.tables or _skipped(table)


def _skipped(table: str) -> bool:
    """Not in a snapshot. The filename search index state says whether this
    server has a trigram index, and a restore drops that index with its table:
    the row the migrations write is the true one, and the index is built
    again in the background."""
    from app.services.path_search_index import STATE_TABLE

    return table in ("alembic_version", STATE_TABLE)


class SnapshotInvalid(RuntimeError):
    """The folder does not match the schema its revision builds."""


class SnapshotFailed(RuntimeError):
    """The database refused a dump or restore. The message is safe to show;
    the server's own text is in the log."""


# What the user can act on, by SQLSTATE.
_HINTS = {
    "55P03": "lock timeout: another session holds one of Borg UI's tables",
    "2BP01": "something else in the database depends on Borg UI's tables",
    "42501": "the database role does not own Borg UI's tables",
}


def _describe(exc: BaseException) -> str:
    """An error without the server's text, which can repeat rows."""
    cause = getattr(exc, "orig", None) or exc
    state = getattr(cause, "sqlstate", None)
    if state in _HINTS:
        return f"{_HINTS[state]} (SQLSTATE {state})"
    if state:
        return f"{type(cause).__name__} (SQLSTATE {state})"
    return type(cause).__name__


@contextlib.contextmanager
def _safe_errors(action: str):
    """Errors that leave this module are shown to users (the run's warning,
    the restore outcome on the dashboard). Its own and the filesystem's say
    nothing about rows; anything else is logged and replaced."""
    try:
        yield
    except (SnapshotInvalid, SnapshotFailed, OSError):
        raise
    except Exception as exc:
        log.error("%s failed: %s: %s", action, type(exc).__name__, exc)
        raise SnapshotFailed(_describe(exc)) from None


class CommitOutcomeUnknown(SnapshotFailed):
    """The restore's commit failed: the server may have applied it anyway
    (a connection lost before the answer). self_restore_swap then loads the
    saved copy back instead of taking the database as unchanged."""

    outcome_unknown = True


def _engine(url: str):
    from app.database.db_upgrade import _engine

    return _engine(url)


def _driver(conn: Connection):
    return conn.connection.driver_connection


def _owner_only(path: Path):
    """Open for writing, readable by the owner alone whatever the umask."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "wb")


def _table_file(folder: Path, table: str) -> Path:
    return folder / f"{table}.copy"


def dump(url: str, dest: Path) -> dict:
    """Write the database into `dest` (created, owner-only). Returns the
    manifest."""
    dest = Path(dest)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Whatever the umask, or the mode of a folder that was there already.
    dest.chmod(0o700)
    engine = _engine(url)
    try:
        with _safe_errors("dump"), engine.connect() as conn, conn.begin():
            conn.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            # A table someone holds locked: give up, as the restore does.
            conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            for setting in _TEXT_FORMAT:
                conn.execute(text(setting))
            revision = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
            metadata = MetaData()
            metadata.reflect(bind=conn)
            tables, rows = {}, {}
            cursor = _driver(conn).cursor()
            existing = conn.execute(text(_TABLES)).scalars().all()
            if "alembic_version" not in existing:
                # Found through the search path, in another schema than the
                # one the tables are listed from: the copy would be empty.
                raise SnapshotInvalid(
                    "Borg UI's tables are not in the connection's current schema"
                )
            for name in existing:
                if _skipped(name) or not _owned(name):
                    continue
                table = metadata.tables[name]
                columns = [c.name for c in table.columns]
                # Primary key order: a row that refers to another row of its
                # own table (a retry, a dependency) comes after it.
                order = [c.name for c in table.primary_key.columns]
                statement = sql.SQL(
                    "COPY (SELECT {cols} FROM {table}{order}) TO STDOUT"
                ).format(
                    cols=sql.SQL(", ").join(map(sql.Identifier, columns)),
                    table=sql.Identifier(name),
                    order=(
                        sql.SQL(" ORDER BY ")
                        + sql.SQL(", ").join(map(sql.Identifier, order))
                        if order
                        else sql.SQL("")
                    ),
                )
                with (
                    _owner_only(_table_file(dest, name)) as handle,
                    cursor.copy(statement) as copy,
                ):
                    for block in copy:
                        handle.write(block)
                tables[name] = columns
                rows[name] = cursor.rowcount
            # Where each sequence stands: ids of deleted rows are not reused.
            position = dict(conn.execute(text(_SEQUENCES)).all())
            sequences = {
                name: position.get(name)
                for name, table in conn.execute(text(_COLUMN_SEQUENCES))
                if table in tables
            }
    finally:
        engine.dispose()
    manifest = {
        "format": FORMAT,
        "alembic_revision": revision,
        "tables": tables,
        # A file cut short at a row boundary would load without an error.
        "rows": rows,
        "sequences": sequences,
    }
    with _owner_only(dest / MANIFEST) as handle:
        handle.write(json.dumps(manifest, indent=1).encode())
    return manifest


def read_manifest(folder: Path) -> dict:
    try:
        manifest = json.loads((Path(folder) / MANIFEST).read_text())
    except (OSError, ValueError) as exc:
        raise SnapshotInvalid(f"unreadable manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SnapshotInvalid("unexpected manifest")
    tables = manifest.get("tables")
    sequences = manifest.get("sequences")
    if (
        manifest.get("format") != FORMAT
        or not isinstance(manifest.get("alembic_revision"), str)
        or not isinstance(tables, dict)
        or not all(
            isinstance(cols, list) and all(isinstance(c, str) for c in cols)
            for cols in tables.values()
        )
        or not isinstance(manifest.get("rows"), dict)
        or not isinstance(sequences, dict)
        or not all(
            value is None or (isinstance(value, int) and not isinstance(value, bool))
            for value in sequences.values()
        )
    ):
        raise SnapshotInvalid("unexpected manifest")
    return manifest


def _reset_sequences(conn: Connection, tables, archived: dict) -> None:
    """Past every restored id (explicit ids do not move a sequence on), and
    no further back than where the sequence stood in the snapshot."""
    from app.database.db_upgrade import _reset_sequences_on

    _reset_sequences_on(conn, tables)
    current = dict(conn.execute(text(_SEQUENCES)).all())
    for name, value in archived.items():
        if value is None or name not in current or value <= (current[name] or 0):
            continue
        conn.execute(
            text(
                "SELECT setval(c.oid, :value) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind = 'S' AND c.relname = :name "
                "AND n.nspname = current_schema()"
            ),
            {"name": name, "value": value},
        )


def restore(url: str, src: Path) -> None:
    """Replace the database's contents with the folder's, in one transaction.
    Raises, with the database unchanged, when anything does not fit."""
    src = Path(src)
    manifest = read_manifest(src)
    engine = _engine(url)
    try:
        with _safe_errors("restore"), engine.connect() as conn:
            transaction = conn.begin()
            try:
                _restore(conn, url, src, manifest)
            except BaseException:
                # The error to report is the restore's, also when the
                # connection is gone and the rollback fails with it.
                with contextlib.suppress(Exception):
                    transaction.rollback()
                raise
            try:
                transaction.commit()
            except Exception as exc:
                log.error("restore commit failed: %s: %s", type(exc).__name__, exc)
                raise CommitOutcomeUnknown(
                    f"the commit failed: {_describe(exc)}"
                ) from None
    finally:
        engine.dispose()


def _restore(conn: Connection, url: str, src: Path, manifest: dict) -> None:
    from app.database.db_upgrade import _alembic_config

    conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for setting in _TEXT_FORMAT:
        conn.execute(text(setting))
    # The swap moves the key on once this commits: the commit has to be on
    # disk by then, also where the server or role answers before it is.
    if conn.execute(text("SHOW synchronous_commit")).scalar() == "off":
        conn.execute(text("SET LOCAL synchronous_commit = 'on'"))
    quote = conn.dialect.identifier_preparer.quote
    existing = conn.execute(text(_TABLES)).scalars().all()
    owned = [name for name in existing if _owned(name)]
    foreign = set(existing) - set(owned)
    if owned:
        # One statement and no CASCADE: something of someone else's that
        # hangs on these tables (a view, a foreign key) stops the restore
        # instead of going with them.
        conn.execute(text("DROP TABLE " + ", ".join(quote(name) for name in owned)))
    foreign_sequences = {name for name, _ in conn.execute(text(_SEQUENCES))}
    config = _alembic_config(url)
    config.attributes["connection"] = conn
    command.upgrade(config, manifest["alembic_revision"])
    metadata = MetaData()
    metadata.reflect(bind=conn)
    # Reflection sees every schema on the search path and follows foreign
    # keys into others; Borg UI's tables are the current schema's.
    here = set(conn.execute(text(_TABLES)).scalars()) - foreign
    built = {
        t.name: t
        for t in metadata.sorted_tables
        if t.schema is None and t.name in here and not _skipped(t.name)
    }
    # Exactly the revision's tables: a table too few would come back
    # empty, and look like a restore that worked.
    differing = set(manifest["tables"]) ^ set(built)
    if differing:
        raise SnapshotInvalid(
            "not the tables of its revision: " + ", ".join(sorted(differing)[:10])
        )
    # The migrations seed some rows; the snapshot's replace them.
    if built:
        conn.execute(text("TRUNCATE " + ", ".join(quote(name) for name in built)))
    cursor = _driver(conn).cursor()
    for name, table in built.items():
        columns = manifest["tables"][name]
        # All of them, in the snapshot's order: COPY would fill a column
        # the snapshot leaves out with its default.
        if sorted(columns) != sorted(c.name for c in table.columns):
            raise SnapshotInvalid(f"{name}: not the columns of its revision")
        statement = sql.SQL("COPY {table} ({cols}) FROM STDIN").format(
            table=sql.Identifier(name),
            cols=sql.SQL(", ").join(map(sql.Identifier, columns)),
        )
        try:
            with (
                open(_table_file(src, name), "rb") as handle,
                cursor.copy(statement) as copy,
            ):
                while block := handle.read(_BLOCK):
                    copy.write(block)
        except (psycopg.errors.DataError, psycopg.errors.IntegrityError) as exc:
            # The server's message repeats the row it refused, whole: not
            # for the log either.
            raise SnapshotInvalid(
                f"{name}: the rows do not fit the table (SQLSTATE {exc.sqlstate})"
            ) from None
        if cursor.rowcount != manifest["rows"].get(name):
            raise SnapshotInvalid(f"{name}: not the number of rows the snapshot had")
    _reset_sequences(
        conn,
        built.values(),
        {
            name: value
            for name, value in manifest["sequences"].items()
            if name not in foreign_sequences
        },
    )
    command.upgrade(config, "head")


def set_paused_stages(url: str, stages: list) -> None:
    """Give back the pause setting a restore that did not take had replaced."""
    engine = _engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            conn.execute(
                text("UPDATE system_settings SET paused_stages = CAST(:v AS json)"),
                {"v": json.dumps(stages)},
            )
    finally:
        engine.dispose()
