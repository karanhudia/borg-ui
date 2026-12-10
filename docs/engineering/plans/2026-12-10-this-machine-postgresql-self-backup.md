# This machine: self-backup and restore on PostgreSQL

**Goal:** The This machine plan protects Borg UI's own state on PostgreSQL
installs the way it does on SQLite installs: every run stages a consistent copy
of the database, and **Restore from a Borg UI backup** brings it back.

**Spec:** `docs/engineering/specs/2026-11-20-this-machine.md`, sections 2
(self-backup step) and 4 (restore). PostgreSQL was listed there as a non-goal
to revisit if cheap.

## Why not pg_dump

- The runtime image has no PostgreSQL client.
- A client must be at least the server's major version, and `pg_restore` of a
  newer major sends settings an older server refuses. One client per server
  major would have to ship.
- The password would have to reach a child process.

## Design

`app/database/pg_snapshot.py`, over the app's own connection (psycopg `COPY`):

- **dump**: one `REPEATABLE READ READ ONLY` transaction, so all tables are read
  at the same moment. One `<table>.copy` file per table of the current schema
  except `alembic_version`, rows in primary key order, and a `manifest.json`
  with the Alembic revision and each table's column list. The filename search
  index state (`path_search_index`) is left out: it describes the trigram
  index of one server, and a restore drops that index with its table. The row
  the migrations write stays, and the index is built again in the background.
- **restore**: one transaction with a `lock_timeout`. Drop Borg UI's tables,
  build the archived revision with the migrations on the same connection, empty
  the rows the migrations seed, `COPY` every table back in foreign key order
  with explicit column lists, reset the sequences, upgrade to head. PostgreSQL
  DDL is transactional: the restore applies completely or leaves the database
  as it was.

Errors that leave the module name the table and the SQLSTATE, with a hint
where the user can act (a lock, a dependent object, ownership). The server's
own text can quote rows and goes to the log only. The folder is created 0700
and its files 0600, whatever the umask.

No superuser, no extension, no client/server version coupling. The dump only
reads. The restore needs a role that owns Borg UI's tables and may create
tables in their schema, which it does and may when the migrations created them.
Sequence positions are recorded for the dumped tables' own sequences only. The
restore sets `synchronous_commit` on for its transaction where it is off: the
swap moves the key on once the commit returns.

Wiring:

- `self_backup.write_staging` writes `staging/borg-ui-db.pg/` on PostgreSQL.
  The archive comment gains `"database": "sqlite" | "postgresql"`; archives
  without the key are SQLite.
- `self_restore`: an archive of the other database kind is listed as not
  restorable (`restoreOtherDatabase`) and refused. On PostgreSQL the folder is
  staged as `restore-pending/db.pg/`; it must be plain files with a manifest.
- `self_restore_swap`: a `ServerDatabase` (dump, restore, set_paused) replaces
  the file moves for the database. The key and key folders keep using the
  journal. Before anything moves, the current database is dumped to
  `restore-rollback/<ts>/payload/db.pg/`. A restore that raises changed nothing,
  except when the commit itself fails: the server may have applied it without
  the answer arriving (`CommitOutcomeUnknown`), and the swap then loads the
  dump back before it reports the previous state.
  A process that dies after the restore committed and before the journal says
  so is undone at the next start: the files go back and the dump is loaded
  back, so the old key never meets the restored rows.
- `this_machine_status.self_backup_supported` and the restore route accept
  SQLite and PostgreSQL. The UI follows that flag; no UI change.
- No migration.

## Tests

Real PostgreSQL through `BORG_TEST_POSTGRES_URL` (skipped without it), each in
a schema of its own: `tests/unit/test_pg_snapshot.py`. Round trip (per-table
fingerprint, sequences), a failure inside `COPY`, a held lock, a snapshot from
an older revision, one consistent snapshot, staging and comment, the start-up
restore, its rollback, and the crash after the database commit. The swap's
journal logic with a fake server database: `tests/unit/test_self_restore_swap.py`.
Staging, listing and the route: `tests/unit/test_self_restore.py`.

## Limits

- One copy of the database is written to the data folder per run (as on
  SQLite), and one more during a restore.
- Tables owned by another role make the restore fail before it changes
  anything. So does anything of someone else's that depends on Borg UI's
  tables (a view, a foreign key): the tables are dropped without `CASCADE`.
- Other tables in the same schema are neither dumped nor touched.
