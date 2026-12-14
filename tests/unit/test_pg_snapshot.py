"""Borg UI's PostgreSQL database dumped with COPY and restored in one
transaction (This machine self-backup). Needs a real server: skipped unless
BORG_TEST_POSTGRES_URL is set."""

import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.database import pg_snapshot
from app.database.db_upgrade import _engine, _upgrade_to

POSTGRES_URL = os.getenv("BORG_TEST_POSTGRES_URL")
pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set"),
]


@contextmanager
def postgres_schema(prefix="snapshot"):
    """A URL whose connections work in a schema of their own: the other
    PostgreSQL tests drop `public`."""
    schema = f"{prefix}_{uuid.uuid4().hex[:12]}"
    admin = create_engine(POSTGRES_URL)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    url = (
        make_url(POSTGRES_URL)
        .update_query_dict({"options": f"-c search_path={schema}"})
        .render_as_string(hide_password=False)
    )
    try:
        yield url
    finally:
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def build_at_head(url):
    engine = _engine(url)
    try:
        _upgrade_to(url, "head", engine)
    finally:
        engine.dispose()


def add_rows(url):
    """Settings, a user, a repository and a job that depends on an earlier one."""
    from sqlalchemy.orm import Session

    from app.database.models import Operation, Repository, SystemSettings, User

    engine = _engine(url)
    with Session(engine) as db:
        db.add(SystemSettings())
        db.add(User(username="alice", password_hash="x", role="admin"))
        repo = Repository(name="repo", path="/r", encryption="none")
        db.add(repo)
        db.flush()
        first = Operation(
            kind="backup", category="repository", run_id="r1", repository_id=repo.id
        )
        db.add(first)
        db.flush()
        db.add(
            Operation(
                kind="prune",
                category="repository",
                run_id="r1",
                repository_id=repo.id,
                depends_on_id=first.id,
                params={"keep": {"daily": 7}},
            )
        )
        db.commit()
    engine.dispose()


def fingerprint(url) -> dict:
    """Rows of every table, hashed, and where each sequence stands."""
    engine = _engine(url)
    out = {}
    with engine.connect() as conn:
        for name in conn.execute(text(pg_snapshot._TABLES)).scalars().all():
            rows = conn.execute(
                text(
                    f"SELECT md5(string_agg(t::text, '|' ORDER BY t::text)) FROM \"{name}\" t"
                )
            ).scalar()
            out[name] = rows
        for seq, value in conn.execute(
            text(
                # An unused sequence reads NULL; reset, it reads 1. Both hand out
                # an id no row has.
                "SELECT sequencename, COALESCE(last_value, 1) FROM pg_sequences "
                "WHERE schemaname = current_schema()"
            )
        ):
            out[f"seq:{seq}"] = value
    engine.dispose()
    return out


def test_round_trip_restores_every_table_and_sequence(tmp_path):
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        before = fingerprint(url)
        manifest = pg_snapshot.dump(url, tmp_path / "db.pg")
        assert "alembic_version" not in manifest["tables"]
        assert "users" in manifest["tables"]
        assert oct((tmp_path / "db.pg").stat().st_mode & 0o777) == "0o700"
        assert oct((tmp_path / "db.pg/users.copy").stat().st_mode & 0o777) == "0o600"

        engine = _engine(url)
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM users"))
            conn.execute(text("UPDATE repositories SET name = 'changed'"))
        engine.dispose()
        pg_snapshot.restore(url, tmp_path / "db.pg")

        assert fingerprint(url) == before
        # The next row gets a fresh id, not one the restored rows hold.
        from sqlalchemy.orm import Session

        from app.database.models import Repository

        engine = _engine(url)
        with Session(engine) as db:
            max_old = db.query(Repository.id).order_by(Repository.id.desc()).first()[0]
            other = Repository(name="other", path="/o", encryption="none")
            db.add(other)
            db.commit()
            assert other.id > max_old
        engine.dispose()


def test_failure_inside_copy_leaves_the_database_unchanged(tmp_path):
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        # A row the table refuses, after the tables were dropped and rebuilt.
        (tmp_path / "db.pg/users.copy").write_text("not-a-row\n")
        engine = _engine(url)
        with engine.begin() as conn:
            conn.execute(text("UPDATE repositories SET name = 'current'"))
        engine.dispose()
        before = fingerprint(url)

        with pytest.raises(Exception):
            pg_snapshot.restore(url, tmp_path / "db.pg")

        assert fingerprint(url) == before


def test_a_file_cut_short_between_rows_is_refused(tmp_path):
    """It would load without an error, with rows missing."""
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        manifest = pg_snapshot.dump(url, tmp_path / "db.pg")
        assert manifest["rows"]["operations"] == 2
        path = tmp_path / "db.pg/operations.copy"
        first, _second = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(first)
        before = fingerprint(url)

        with pytest.raises(pg_snapshot.SnapshotInvalid, match="number of rows"):
            pg_snapshot.restore(url, tmp_path / "db.pg")

        assert fingerprint(url) == before


def test_a_held_lock_ends_the_restore_with_nothing_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(pg_snapshot, "LOCK_TIMEOUT", "500ms")
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        before = fingerprint(url)
        holder = _engine(url)
        conn = holder.connect()
        conn.execute(text("SELECT 1 FROM users"))  # holds a lock until rollback
        try:
            with pytest.raises(Exception, match="lock timeout"):
                pg_snapshot.restore(url, tmp_path / "db.pg")
        finally:
            conn.rollback()
            conn.close()
            holder.dispose()

        assert fingerprint(url) == before


def test_a_snapshot_with_a_table_the_revision_lacks_is_refused(tmp_path):
    with postgres_schema() as url:
        build_at_head(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        manifest = pg_snapshot.read_manifest(tmp_path / "db.pg")
        manifest["tables"]['x"; DROP TABLE users; --'] = ["id"]
        (tmp_path / "db.pg/manifest.json").write_text(json.dumps(manifest))
        before = fingerprint(url)

        with pytest.raises(pg_snapshot.SnapshotInvalid):
            pg_snapshot.restore(url, tmp_path / "db.pg")

        assert fingerprint(url) == before


def test_a_snapshot_that_lacks_a_column_is_refused(tmp_path):
    """COPY would fill it with the default and report nothing."""
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        folder = tmp_path / "db.pg"
        pg_snapshot.dump(url, folder)
        manifest = json.loads((folder / "manifest.json").read_text())
        manifest["tables"]["system_settings"].remove("paused_stages")
        (folder / "manifest.json").write_text(json.dumps(manifest))
        before = fingerprint(url)

        with pytest.raises(pg_snapshot.SnapshotInvalid, match="columns"):
            pg_snapshot.restore(url, folder)

        assert fingerprint(url) == before


def test_the_restore_commits_to_disk_whatever_the_role_default(tmp_path):
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        parsed = make_url(url)
        lazy = parsed.update_query_dict(
            {"options": parsed.query["options"] + " -c synchronous_commit=off"}
        ).render_as_string(hide_password=False)
        engine = _engine(lazy)
        with engine.connect() as conn:
            assert conn.execute(text("SHOW synchronous_commit")).scalar() == "off"
        engine.dispose()
        seen = []
        real_upgrade = pg_snapshot.command.upgrade

        def upgrade(config, revision):
            connection = config.attributes["connection"]
            seen.append(connection.execute(text("SHOW synchronous_commit")).scalar())
            real_upgrade(config, revision)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pg_snapshot.command, "upgrade", upgrade)
            pg_snapshot.restore(lazy, tmp_path / "db.pg")

        assert seen == ["on", "on"]


def test_a_snapshot_that_lacks_a_table_is_refused(tmp_path):
    """It would restore as an empty table and look like a success."""
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        manifest = pg_snapshot.read_manifest(tmp_path / "db.pg")
        del manifest["tables"]["users"]
        (tmp_path / "db.pg/manifest.json").write_text(json.dumps(manifest))
        before = fingerprint(url)

        with pytest.raises(pg_snapshot.SnapshotInvalid):
            pg_snapshot.restore(url, tmp_path / "db.pg")

        assert fingerprint(url) == before


def test_tables_of_others_in_the_schema_are_left_alone(tmp_path):
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        engine = _engine(url)
        with engine.begin() as conn:
            conn.execute(
                text("CREATE TABLE someone_elses (id serial PRIMARY KEY, x integer)")
            )
            conn.execute(text("INSERT INTO someone_elses (x) VALUES (7)"))
        manifest = pg_snapshot.dump(url, tmp_path / "db.pg")
        assert "someone_elses" not in manifest["tables"]
        assert "someone_elses_id_seq" not in manifest["sequences"]
        assert "users_id_seq" in manifest["sequences"]
        assert not (tmp_path / "db.pg/someone_elses.copy").exists()
        with engine.begin() as conn:
            conn.execute(text("SELECT setval('someone_elses_id_seq', 100)"))

        pg_snapshot.restore(url, tmp_path / "db.pg")

        with engine.connect() as conn:
            assert conn.execute(text("SELECT x FROM someone_elses")).scalar() == 7
            # Its sequence is its own business too.
            assert (
                conn.execute(text("SELECT last_value FROM someone_elses_id_seq"))
            ).scalar() == 100
        engine.dispose()


def test_tables_in_another_schema_on_the_search_path_are_not_borg_uis(tmp_path):
    with postgres_schema() as url, postgres_schema("other") as other:
        build_at_head(url)
        add_rows(url)
        engine = _engine(other)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE audit_log (x integer)"))
            conn.execute(text("INSERT INTO audit_log VALUES (7)"))
        second = make_url(other).query["options"].split("=")[-1]
        both = (
            make_url(url)
            .update_query_dict(
                {"options": f"{make_url(url).query['options']},{second}"}
            )
            .render_as_string(hide_password=False)
        )
        before = fingerprint(url)
        manifest = pg_snapshot.dump(both, tmp_path / "db.pg")
        assert "audit_log" not in manifest["tables"]

        pg_snapshot.restore(both, tmp_path / "db.pg")

        assert fingerprint(url) == before
        with engine.connect() as conn:
            assert conn.execute(text("SELECT x FROM audit_log")).scalar() == 7
        engine.dispose()


def test_a_locked_table_ends_the_dump_instead_of_holding_it(tmp_path, monkeypatch):
    monkeypatch.setattr(pg_snapshot, "LOCK_TIMEOUT", "500ms")
    with postgres_schema() as url:
        build_at_head(url)
        holder = _engine(url)
        conn = holder.connect()
        conn.execute(text("LOCK TABLE users IN ACCESS EXCLUSIVE MODE"))
        try:
            with pytest.raises(Exception, match="lock timeout"):
                pg_snapshot.dump(url, tmp_path / "db.pg")
        finally:
            conn.rollback()
            conn.close()
            holder.dispose()
        assert not (tmp_path / "db.pg/manifest.json").exists()


def test_something_of_others_that_hangs_on_the_tables_stops_the_restore(
    tmp_path, caplog
):
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        engine = _engine(url)
        with engine.begin() as conn:
            conn.execute(text("CREATE VIEW report AS SELECT name FROM repositories"))
        before = fingerprint(url)

        with caplog.at_level("ERROR", logger="borg_ui.pg_snapshot"):
            with pytest.raises(pg_snapshot.SnapshotFailed, match="depend") as caught:
                pg_snapshot.restore(url, tmp_path / "db.pg")
        # What is shown says what to do; the server's own text, which can
        # name anything in the database, is in the log only.
        assert "2BP01" in str(caught.value)
        assert "report" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert "view report depends on" in caplog.text

        with engine.connect() as conn:
            assert conn.execute(text("SELECT name FROM report")).scalar() == "repo"
        engine.dispose()
        assert fingerprint(url) == before


def test_ids_of_deleted_rows_are_not_handed_out_again(tmp_path):
    from sqlalchemy.orm import Session

    from app.database.models import Repository

    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        engine = _engine(url)
        with Session(engine) as db:
            gone = Repository(name="gone", path="/g", encryption="none")
            db.add(gone)
            db.commit()
            gone_id = gone.id
            db.delete(gone)
            db.commit()
        pg_snapshot.dump(url, tmp_path / "db.pg")
        pg_snapshot.restore(url, tmp_path / "db.pg")
        with Session(engine) as db:
            new = Repository(name="new", path="/n", encryption="none")
            db.add(new)
            db.commit()
            assert new.id > gone_id
        engine.dispose()


def test_dates_survive_another_date_style(tmp_path):
    """A role or database may default to a style that reads 10/12 as a
    different day than the one that wrote it."""
    from sqlalchemy.orm import Session

    from app.database.models import Repository

    when = datetime(2026, 12, 10, 8, 30)
    with postgres_schema() as url:
        build_at_head(url)
        engine = _engine(url)
        with Session(engine) as db:
            db.add(Repository(name="r", path="/r", encryption="none", last_backup=when))
            db.commit()
        engine.dispose()

        def styled(style):
            options = f"{make_url(url).query['options']} -c datestyle={style}"
            return (
                make_url(url)
                .update_query_dict({"options": options})
                .render_as_string(hide_password=False)
            )

        engine = _engine(styled("SQL,DMY"))
        with engine.connect() as conn:
            assert conn.execute(text("SHOW DateStyle")).scalar() == "SQL, DMY"
        engine.dispose()
        pg_snapshot.dump(styled("SQL,DMY"), tmp_path / "db.pg")
        assert b"2026-12-10" in (tmp_path / "db.pg/repositories.copy").read_bytes()
        pg_snapshot.restore(styled("SQL,MDY"), tmp_path / "db.pg")
        engine = _engine(url)
        with Session(engine) as db:
            assert db.query(Repository).one().last_backup == when
        engine.dispose()


def test_a_commit_that_fails_does_not_claim_the_database_unchanged(
    tmp_path, monkeypatch
):
    from sqlalchemy.engine import RootTransaction

    with postgres_schema() as url:
        build_at_head(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")

        def commit(self):
            raise ConnectionError("lost")

        with monkeypatch.context() as broken:
            broken.setattr(RootTransaction, "commit", commit)
            with pytest.raises(pg_snapshot.CommitOutcomeUnknown) as caught:
                pg_snapshot.restore(url, tmp_path / "db.pg")
        assert caught.value.outcome_unknown


def test_tables_outside_the_current_schema_are_not_dumped_as_nothing(tmp_path):
    """The revision is found through the search path, the tables are listed
    from the current schema: an empty copy must not pass for a backup."""
    with postgres_schema() as url, postgres_schema("empty") as empty:
        build_at_head(url)
        ours = make_url(url).query["options"].split("=")[-1]
        first = make_url(empty).query["options"]
        both = (
            make_url(url)
            .update_query_dict({"options": f"{first},{ours}"})
            .render_as_string(hide_password=False)
        )
        with pytest.raises(pg_snapshot.SnapshotInvalid):
            pg_snapshot.dump(both, tmp_path / "db.pg")
        assert not (tmp_path / "db.pg/manifest.json").exists()


def test_a_failing_migration_does_not_show_the_rows_it_failed_on(tmp_path, caplog):
    """An upgrade of restored rows can fail on their content; the server
    then quotes the offending values."""
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        real_upgrade = pg_snapshot.command.upgrade

        def upgrade(config, revision):
            real_upgrade(config, revision)
            if revision == "head":
                config.attributes["connection"].execute(
                    text("CREATE UNIQUE INDEX one_kind ON operations (run_id)")
                )

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pg_snapshot.command, "upgrade", upgrade)
            with caplog.at_level("ERROR", logger="borg_ui.pg_snapshot"):
                with pytest.raises(pg_snapshot.SnapshotFailed) as caught:
                    pg_snapshot.restore(url, tmp_path / "db.pg")
        assert "SQLSTATE 23505" in str(caught.value)
        assert "r1" not in str(caught.value)
        assert "(run_id)=(r1)" in caplog.text


def test_snapshot_files_are_owner_only_whatever_the_umask(tmp_path):
    with postgres_schema() as url:
        build_at_head(url)
        folder = tmp_path / "db.pg"
        folder.mkdir(mode=0o755)
        (folder / "manifest.json").touch(mode=0o644)
        old = os.umask(0)
        try:
            pg_snapshot.dump(url, folder)
        finally:
            os.umask(old)
        assert folder.stat().st_mode & 0o777 == 0o700
        modes = {p.name: p.stat().st_mode & 0o777 for p in folder.iterdir()}
        assert "users.copy" in modes and "manifest.json" in modes
        assert set(modes.values()) == {0o600}


def test_restore_into_an_empty_database(tmp_path):
    with postgres_schema() as source, postgres_schema() as target:
        build_at_head(source)
        add_rows(source)
        pg_snapshot.dump(source, tmp_path / "db.pg")
        pg_snapshot.restore(target, tmp_path / "db.pg")
        assert fingerprint(target) == fingerprint(source)


def test_the_search_index_state_is_this_servers_not_the_snapshots(tmp_path):
    """A restore drops the trigram index with its table. A snapshot that said
    "ready" would keep the index from ever being built again."""
    with postgres_schema() as url:
        build_at_head(url)
        engine = _engine(url)
        with engine.begin() as conn:
            conn.execute(text("UPDATE path_search_index SET ready = true"))
        manifest = pg_snapshot.dump(url, tmp_path / "db.pg")
        assert "path_search_index" not in manifest["tables"]

        pg_snapshot.restore(url, tmp_path / "db.pg")

        with engine.connect() as conn:
            state = conn.execute(
                text("SELECT engine, ready FROM path_search_index")
            ).one()
        engine.dispose()
        assert state.engine in ("pg_trgm", "none") and state.ready is False


def test_a_snapshot_from_an_older_revision_is_upgraded(tmp_path):
    from alembic.script import ScriptDirectory

    from app.database.db_upgrade import _alembic_config

    script = ScriptDirectory.from_config(_alembic_config(POSTGRES_URL))
    head = script.get_current_head()
    older = script.get_revision(head).down_revision
    assert isinstance(older, str)
    with postgres_schema() as source, postgres_schema() as target:
        engine = _engine(source)
        try:
            _upgrade_to(source, older, engine)
        finally:
            engine.dispose()
        manifest = pg_snapshot.dump(source, tmp_path / "db.pg")
        assert manifest["alembic_revision"] == older
        build_at_head(target)
        add_rows(target)

        pg_snapshot.restore(target, tmp_path / "db.pg")

        engine = _engine(target)
        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
                == head
            )
            # The rows are the snapshot's, not what the database held.
            assert conn.execute(text("SELECT count(*) FROM users")).scalar() == 0
        engine.dispose()


def test_dump_reads_one_snapshot(tmp_path, monkeypatch):
    """Rows written while the dump runs are not in it."""
    with postgres_schema() as url:
        build_at_head(url)
        add_rows(url)
        real_copy = pg_snapshot._table_file
        written = threading.Event()

        def write_meanwhile(folder, table):
            if not written.is_set():
                engine = _engine(url)
                with engine.begin() as conn:
                    conn.execute(text("UPDATE repositories SET name = 'later'"))
                engine.dispose()
                written.set()
            return real_copy(folder, table)

        monkeypatch.setattr(pg_snapshot, "_table_file", write_meanwhile)
        pg_snapshot.dump(url, tmp_path / "db.pg")
        assert written.is_set()
        assert b"later" not in (tmp_path / "db.pg/repositories.copy").read_bytes()


# --- the self-backup and the start-up restore on a real server ---


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A Borg UI install on PostgreSQL: data folder, key and database."""
    from app.config import settings

    data = tmp_path / "data"
    (data / "ssh_keys").mkdir(parents=True)
    (data / "ssh_keys/id").write_text("OLD-KEY")
    (data / ".secret_key").write_text("OLD-SECRET")
    with postgres_schema("install") as url:
        build_at_head(url)
        add_rows(url)
        monkeypatch.setattr(settings, "data_dir", str(data))
        monkeypatch.setattr(settings, "database_url", url)
        monkeypatch.setattr(settings, "ssh_keys_dir", str(data / "ssh_keys"))
        monkeypatch.setattr(settings, "secret_key", "OLD-SECRET")
        yield data, url


def rename_repository(url, name):
    engine = _engine(url)
    with engine.begin() as conn:
        conn.execute(text("UPDATE repositories SET name = :n"), {"n": name})
    engine.dispose()


def repository_name(url):
    engine = _engine(url)
    with engine.connect() as conn:
        name = conn.execute(text("SELECT name FROM repositories")).scalar()
    engine.dispose()
    return name


def stage(data, url, ready=None):
    """What a restore stages: the database as it is now, and another key."""
    from app.services import self_restore as sr

    pending = sr.pending_dir(data)
    pending.mkdir()
    pg_snapshot.dump(url, pending / "db.pg")
    (pending / ".secret_key").write_text("NEW-SECRET")
    (pending / "READY").write_text(json.dumps({"archive": "a", **(ready or {})}))


def test_staging_holds_the_database_and_the_comment_names_it(test_db, install):
    from app.services import self_backup as sb

    data, _url = install
    sb.write_staging(
        test_db, data, app_version="2.5.0", alembic_revision="rev", hostname="box"
    )
    staging = sb.staging_dir(data)
    snapshot = staging / sb.PG_SNAPSHOT_NAME
    assert "users" in pg_snapshot.read_manifest(snapshot)["tables"]
    assert b"alice" in (snapshot / "users.copy").read_bytes()
    assert not (staging / sb.SNAPSHOT_NAME).exists()
    assert (staging / sb.SECRET_KEY_NAME).read_text() == "OLD-SECRET"
    assert json.loads((staging / "manifest.json").read_text())["hostname"] == "box"
    flags = sb.with_self_backup_comment([], test_db)
    comment = json.loads(flags[-1].replace("{{", "{").replace("}}", "}"))
    assert comment["database"] == "postgresql"
    assert sb.run_self_backup_step(test_db) is None


def test_start_up_restores_the_staged_database_and_key(install):
    from app.database import db_upgrade

    data, url = install
    rename_repository(url, "as-archived")
    archived = fingerprint(url)
    stage(data, url)
    rename_repository(url, "since-then")

    assert db_upgrade.apply_pending_restore_from_settings().status == "applied"

    assert fingerprint(url) == archived
    assert (data / ".secret_key").read_text() == "NEW-SECRET"
    (rollback,) = (data / "restore-rollback").iterdir()
    # The database as it was before the restore is kept, like the files.
    assert b"since-then" in (rollback / "payload/db.pg/repositories.copy").read_bytes()
    # Nothing is left to do for the normal upgrade.
    assert db_upgrade.upgrade_from_settings().action == "skipped"


def test_start_up_keeps_everything_when_the_restore_fails(install):
    from app.database import db_upgrade

    data, url = install
    stage(data, url, {"paused_before": ["backup"]})
    (data / "restore-pending/db.pg/users.copy").write_text("not-a-row\n")
    rename_repository(url, "since-then")
    engine = _engine(url)
    with engine.begin() as conn:
        # The restore request paused everything before it staged.
        conn.execute(
            text("UPDATE system_settings SET paused_stages = CAST(:v AS json)"),
            {"v": json.dumps(["backup", "check"])},
        )
    engine.dispose()
    before = fingerprint(url)

    result = db_upgrade.apply_pending_restore_from_settings()

    assert result.status == "rolled_back"
    # The refused row is not repeated in what is logged and shown.
    assert "not-a-row" not in result.error
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"
    engine = _engine(url)
    with engine.begin() as conn:
        paused = conn.execute(
            text("SELECT paused_stages FROM system_settings")
        ).scalar()
        conn.execute(
            text("UPDATE system_settings SET paused_stages = CAST(:v AS json)"),
            {"v": json.dumps(["backup", "check"])},
        )
    engine.dispose()
    assert paused == ["backup"]
    assert fingerprint(url) == before


def test_crash_after_the_database_commit_is_undone_at_the_next_start(
    install, monkeypatch
):
    """The restored database is committed, then the process dies before the
    swap is recorded as finished. The next start puts the old key back, so the
    old database has to come back with it."""
    from app.database import db_upgrade
    from app.services import self_restore_swap as swap

    data, url = install
    stage(data, url)
    rename_repository(url, "since-then")
    before = fingerprint(url)

    class Died(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Died()

    real_restore = pg_snapshot.restore

    def restore_then_die(database_url, src):
        real_restore(database_url, src)
        raise Died()

    with monkeypatch.context() as crash:
        crash.setattr(pg_snapshot, "restore", restore_then_die)
        crash.setattr(swap, "_undo", die)
        with pytest.raises(Died):
            db_upgrade.apply_pending_restore_from_settings()
    assert repository_name(url) != "since-then"
    assert (data / ".secret_key").read_text() == "NEW-SECRET"

    result = db_upgrade.apply_pending_restore_from_settings()

    assert result.status == "rolled_back"
    assert fingerprint(url) == before
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
