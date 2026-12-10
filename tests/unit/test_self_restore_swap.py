"""Swap a staged restore in at start-up, or put everything back (phase 4.2)."""

import dataclasses
import json
from pathlib import Path
from unittest.mock import Mock


import pytest

from app.services import self_restore as sr
from app.services import self_restore_swap as sr_swap


def _instance(root: Path):
    data = root / "data"
    (data / "ssh_keys").mkdir(parents=True)
    (data / "borg.db").write_bytes(b"OLD-DB")
    (data / "borg.db-wal").write_bytes(b"OLD-WAL")
    (data / ".secret_key").write_text("OLD-SECRET")
    (data / "ssh_keys/id").write_text("OLD-KEY")
    return data


def _stage(data: Path):
    pending = sr.pending_dir(data)
    (pending / "ssh_keys").mkdir(parents=True)
    (pending / "borg_keys").mkdir()
    (pending / "borg.db").write_bytes(b"NEW-DB")
    (pending / ".secret_key").write_text("NEW-SECRET")
    (pending / "ssh_keys/id").write_text("NEW-KEY")
    (pending / "borg_keys/k").write_text("NEW-BORG-KEY")
    (pending / "READY").write_text(json.dumps({"archive": "a"}))


def _apply(data: Path, upgrade=lambda: None):
    return sr.apply_pending_restore(
        data,
        db_path=data / "borg.db",
        secret_key_file=data / ".secret_key",
        ssh_keys_dir=data / "ssh_keys",
        upgrade=upgrade,
    )


def test_nothing_staged(tmp_path):
    data = _instance(tmp_path)
    assert _apply(data).status == "none"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"


def test_pending_without_ready_is_not_applied(tmp_path):
    data = _instance(tmp_path)
    _stage(data)
    (sr.pending_dir(data) / "READY").unlink()
    assert _apply(data).status == "none"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"


def test_applied(tmp_path):
    data = _instance(tmp_path)
    _stage(data)
    seen = []
    result = _apply(data, upgrade=lambda: seen.append((data / "borg.db").read_bytes()))
    assert result.status == "applied"
    assert seen == [b"NEW-DB"], "the upgrade runs on the restored database"
    assert (data / "borg.db").read_bytes() == b"NEW-DB"
    # The old write-ahead log never sits beside the restored database.
    assert not (data / "borg.db-wal").exists()
    assert (data / ".secret_key").read_text() == "NEW-SECRET"
    assert (data / "ssh_keys/id").read_text() == "NEW-KEY"
    assert (data / "borg_keys/k").read_text() == "NEW-BORG-KEY"
    assert not sr.pending_dir(data).exists()
    rollbacks = list((data / "restore-rollback").iterdir())
    assert len(rollbacks) == 1
    assert (rollbacks[0] / "payload/db").read_bytes() == b"OLD-DB"
    assert (rollbacks[0] / "payload/db-wal").read_bytes() == b"OLD-WAL"
    applied = json.loads((data / "restore-applied.json").read_text())
    assert applied["archive"] == "a"


def test_only_the_newest_rollback_is_kept(tmp_path):
    data = _instance(tmp_path)
    for _ in range(2):
        _stage(data)
        assert _apply(data).status == "applied"
    assert len(list((data / "restore-rollback").iterdir())) == 1


def test_failed_upgrade_puts_everything_back(tmp_path):
    data = _instance(tmp_path)
    _stage(data)

    def broken():
        (data / "borg.db-shm").write_bytes(b"NEW-SHM")
        raise RuntimeError("migration exploded")

    result = _apply(data, upgrade=broken)
    assert result.status == "rolled_back"
    assert "migration exploded" in result.error
    assert (data / "borg.db").read_bytes() == b"OLD-DB"
    assert (data / "borg.db-wal").read_bytes() == b"OLD-WAL"
    assert not (data / "borg.db-shm").exists()
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"
    assert not (data / "borg_keys").exists()
    assert not sr.pending_dir(data).exists()
    failed = json.loads((data / "restore-failed.json").read_text())
    assert failed["archive"] == "a" and "migration exploded" in failed["error"]


def test_fresh_install_has_nothing_to_move_aside(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _stage(data)
    assert _apply(data).status == "applied"
    assert (data / "borg.db").read_bytes() == b"NEW-DB"


def test_last_restore_reports_the_newest_outcome(tmp_path):
    data = _instance(tmp_path)
    assert sr.last_restore(data) is None
    _stage(data)
    _apply(data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert sr.last_restore(data)["status"] == "rolled_back"
    _stage(data)
    _apply(data)
    report = sr.last_restore(data)
    assert report["status"] == "applied" and report["error"] is None


def test_db_upgrade_swaps_with_the_configured_paths(tmp_path, monkeypatch):
    from app.config import settings
    from app.database import db_upgrade

    data = _instance(tmp_path)
    _stage(data)
    monkeypatch.setattr(settings, "data_dir", str(data))
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{data}/borg.db")
    monkeypatch.setattr(settings, "ssh_keys_dir", str(data / "ssh_keys"))
    upgraded = []
    monkeypatch.setattr(db_upgrade, "upgrade_from_settings", lambda: upgraded.append(1))
    assert db_upgrade.apply_pending_restore_from_settings().status == "applied"
    assert upgraded == [1]
    assert (data / ".secret_key").read_text() == "NEW-SECRET"


def test_status_reports_the_last_restore(
    test_client, admin_headers, tmp_path, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    (tmp_path / "restore-failed.json").write_text(
        json.dumps({"error": "boom", "archive": "a", "at": "2026-12-01T10:00:00+00:00"})
    )
    body = test_client.get("/api/this-machine", headers=admin_headers).json()
    assert body["last_restore"]["status"] == "rolled_back"
    assert body["last_restore"]["error"] == "boom"


def test_a_failing_move_never_deletes_the_live_database(tmp_path, monkeypatch):
    """The secret key's move fails before anything new is in place: the
    original database must survive untouched."""
    data = _instance(tmp_path)
    _stage(data)
    real_move = sr_swap._move_aside

    def flaky(src, dest):
        if Path(src).name == ".secret_key":
            raise OSError("permission denied")
        real_move(src, dest)

    monkeypatch.setattr(sr_swap, "_move_aside", flaky)
    result = _apply(data)
    assert result.status == "rolled_back"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"
    assert (data / "borg.db-wal").read_bytes() == b"OLD-WAL"
    assert (data / ".secret_key").read_text() == "OLD-SECRET"


def test_an_interrupted_swap_is_undone_at_the_next_start(tmp_path, monkeypatch):
    """Power lost after the originals moved aside, before the upgrade."""
    data = _instance(tmp_path)
    _stage(data)

    def power_cut():
        raise SystemExit("power cut")

    # A crash runs no clean-up: the undo never happens.
    monkeypatch.setattr(sr_swap, "_undo", lambda rollback: None)
    with pytest.raises(SystemExit):
        _apply(data, upgrade=power_cut)
    monkeypatch.undo()
    assert (data / "borg.db").read_bytes() == b"NEW-DB", "half-done state"

    # Next start: recover first, whether or not anything is staged.
    assert _apply(data).status == "rolled_back"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"
    assert (data / "borg.db-wal").read_bytes() == b"OLD-WAL"
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"
    assert not (data / "borg_keys").exists()
    assert (
        "interrupted" in json.loads((data / "restore-failed.json").read_text())["error"]
    )


def test_a_stage_without_the_database_is_refused_before_anything_moves(
    tmp_path, monkeypatch
):
    data = _instance(tmp_path)
    _stage(data)
    (sr.pending_dir(data) / "borg.db").unlink()
    moved = []
    monkeypatch.setattr(sr_swap, "_move_aside", lambda *a: moved.append(a))
    result = _apply(data)
    assert moved == [], "refused before anything moved"
    assert result.status == "rolled_back"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"
    assert not sr.pending_dir(data).exists()


def test_a_failed_put_back_is_reported_with_where_the_originals_are(
    tmp_path, monkeypatch
):
    data = _instance(tmp_path)
    _stage(data)
    real_move = sr_swap._move

    def broken_put_back(src, dest):
        if "restore-rollback" in str(src) and Path(dest).name == ".secret_key":
            raise OSError("disk full")
        real_move(src, dest)

    monkeypatch.setattr(sr_swap, "_move", broken_put_back)
    result = _apply(
        data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("migration"))
    )
    # Not everything went back: start-up must stop.
    assert result.status == "incomplete"
    report = json.loads((data / "restore-failed.json").read_text())
    assert "migration" in report["error"]
    assert "disk full" in report["recovery_error"]
    kept = Path(report["rollback_dir"])
    assert (kept / "payload/secret_key").read_text() == "OLD-SECRET"


def test_cross_filesystem_moves_copy_then_remove(tmp_path, monkeypatch):
    """SSH keys on another filesystem: rename fails with EXDEV."""
    import errno as errno_module
    import os

    data = _instance(tmp_path)
    _stage(data)
    real_rename = os.rename
    refused = []

    def no_cross_device(src, dest):
        # Out of the data folder's ssh_keys into the rollback folder only.
        if str(src) == str(data / "ssh_keys") and "restore-rollback" in str(dest):
            refused.append(src)
            raise OSError(errno_module.EXDEV, "Invalid cross-device link")
        real_rename(src, dest)

    monkeypatch.setattr(sr_swap.os, "rename", no_cross_device)
    assert _apply(data).status == "applied"
    assert refused, "the cross-device path ran"
    rollback = next((data / "restore-rollback").iterdir())
    assert (rollback / "payload/ssh_keys/id").read_text() == "OLD-KEY"
    assert not (rollback / "payload/ssh_keys.partial").exists()
    assert (data / "ssh_keys/id").read_text() == "NEW-KEY"


def test_an_interrupted_undo_resumes_without_losing_what_it_put_back(
    tmp_path, monkeypatch
):
    data = _instance(tmp_path)
    _stage(data)
    monkeypatch.setattr(sr_swap, "_undo", lambda rollback: None)
    with pytest.raises(SystemExit):
        _apply(data, upgrade=lambda: (_ for _ in ()).throw(SystemExit("crash")))
    monkeypatch.undo()
    rollback = next((data / "restore-rollback").iterdir())

    # The undo itself dies after putting the database back.
    real_move = sr_swap._move
    calls = []

    def dies_after_first(src, dest):
        real_move(src, dest)
        calls.append(dest)
        if len(calls) == 1:
            raise SystemExit("crash during undo")

    monkeypatch.setattr(sr_swap, "_move", dies_after_first)
    with pytest.raises(SystemExit):
        sr_swap._undo(rollback)
    monkeypatch.undo()

    assert sr_swap._undo(rollback) is None
    assert (data / "borg.db").read_bytes() == b"OLD-DB"
    assert (data / "borg.db-wal").read_bytes() == b"OLD-WAL"
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"


def _crashed_swap(data, monkeypatch, entries_patch):
    """Run a swap that crashes before its own undo, then edit the journal to
    the state a crash at another moment would leave."""
    _stage(data)
    monkeypatch.setattr(sr_swap, "_undo", lambda rollback: None)
    with pytest.raises(SystemExit):
        _apply(data, upgrade=lambda: (_ for _ in ()).throw(SystemExit("crash")))
    monkeypatch.undo()
    rollback = next((data / "restore-rollback").iterdir())
    journal = json.loads((rollback / "JOURNAL.json").read_text())
    entries_patch(journal["entries"], rollback)
    (rollback / "JOURNAL.json").write_text(json.dumps(journal))
    return rollback


def test_rename_done_but_not_yet_journaled_is_put_back(tmp_path, monkeypatch):
    data = _instance(tmp_path)

    def crash_between_rename_and_journal(entries, rollback):
        # Nothing was placed yet; the key's rename happened, its "done" didn't.
        entries[:] = [e for e in entries if not e.get("placed")]
        for entry in entries:
            if entry["aside"] == "payload/secret_key":
                entry["done"] = False
        for live in (
            data / "borg.db",
            data / ".secret_key",
            data / "ssh_keys",
            data / "borg_keys",
        ):
            if live.exists() and live.is_dir():
                import shutil

                shutil.rmtree(live)
            elif live.exists():
                live.unlink()

    _crashed_swap(data, monkeypatch, crash_between_rename_and_journal)
    assert _apply(data).status == "rolled_back"
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"


def test_removal_started_restores_from_the_complete_copy(tmp_path, monkeypatch):
    """Cross-filesystem: the copy finished, removing the original began."""
    data = _instance(tmp_path)

    def crash_mid_removal(entries, rollback):
        entries[:] = [e for e in entries if not e.get("placed")]
        for entry in entries:
            if entry["aside"] == "payload/ssh_keys":
                entry["removing"] = True
        # Half of the original is gone; nothing staged was placed yet.
        import shutil

        shutil.rmtree(data / "ssh_keys", ignore_errors=True)
        shutil.rmtree(data / "borg_keys", ignore_errors=True)
        (data / "ssh_keys").mkdir()
        for live in (data / "borg.db", data / ".secret_key"):
            if live.exists():
                live.unlink()

    _crashed_swap(data, monkeypatch, crash_mid_removal)
    assert _apply(data).status == "rolled_back"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"
    assert not (data / "borg_keys").exists()


def test_a_restored_file_that_will_not_go_keeps_its_original_copy(
    tmp_path, monkeypatch
):
    data = _instance(tmp_path)
    _stage(data)
    real_remove = sr_swap._remove

    def stuck(path):
        if Path(path) == data / ".secret_key":
            raise OSError("busy")
        real_remove(path)

    monkeypatch.setattr(sr_swap, "_remove", stuck)
    result = _apply(
        data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("migration"))
    )
    # Not everything went back: start-up must stop.
    assert result.status == "incomplete"
    report = json.loads((data / "restore-failed.json").read_text())
    kept = Path(report["rollback_dir"])
    assert (kept / "payload/secret_key").read_text() == "OLD-SECRET"
    assert sr.last_restore(data)["recovery_error"]
    assert sr.last_restore(data)["rollback_dir"] == str(kept)


def test_a_crash_after_the_commit_finishes_as_applied(tmp_path, monkeypatch):
    """Everything was in place and recorded as done; only clean-up was left."""
    data = _instance(tmp_path)
    _stage(data)
    real_report = sr_swap._report

    def dies_before_report(data_dir, name, body):
        if name == sr_swap.APPLIED_REPORT:
            raise SystemExit("power cut")
        real_report(data_dir, name, body)

    monkeypatch.setattr(sr_swap, "_report", dies_before_report)
    with pytest.raises(SystemExit):
        _apply(data)
    monkeypatch.undo()
    assert _apply(data).status == "applied"
    assert (data / "borg.db").read_bytes() == b"NEW-DB"
    assert not sr.pending_dir(data).exists()
    assert sr.last_restore(data)["status"] == "applied"


def test_a_put_back_interrupted_mid_copy_is_retried(tmp_path, monkeypatch):
    data = _instance(tmp_path)
    _stage(data)
    monkeypatch.setattr(sr_swap, "_undo", lambda rollback: None)
    with pytest.raises(SystemExit):
        _apply(data, upgrade=lambda: (_ for _ in ()).throw(SystemExit("crash")))
    monkeypatch.undo()
    rollback = next((data / "restore-rollback").iterdir())
    real_move = sr_swap._move

    def half_copy(src, dest):
        if Path(dest) == data / "ssh_keys":
            Path(dest).mkdir()  # a partial copy, then the crash
            raise SystemExit("crash mid copy")
        real_move(src, dest)

    monkeypatch.setattr(sr_swap, "_move", half_copy)
    with pytest.raises(SystemExit):
        sr_swap._undo(rollback)
    monkeypatch.undo()
    assert sr_swap._undo(rollback) is None
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"


def test_an_unwritable_rollback_folder_leaves_everything_as_it_was(
    tmp_path, monkeypatch
):
    data = _instance(tmp_path)
    _stage(data)

    def cannot_write(*args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(sr_swap, "_write_journal", cannot_write)
    result = _apply(data)
    assert result.status == "rolled_back"
    assert (data / "borg.db").read_bytes() == b"OLD-DB"
    assert not sr.pending_dir(data).exists()


def _sqlite_instance(root: Path, paused: list):
    import sqlite3

    data = _instance(root)
    (data / "borg.db").unlink()
    (data / "borg.db-wal").unlink()
    db = sqlite3.connect(data / "borg.db")
    db.execute(
        "create table system_settings (id integer primary key, paused_stages json)"
    )
    db.execute(
        "insert into system_settings (paused_stages) values (?)", [json.dumps(paused)]
    )
    db.commit()
    db.close()
    return data


def _paused(data: Path):
    import sqlite3

    row = (
        sqlite3.connect(data / "borg.db")
        .execute("select paused_stages from system_settings")
        .fetchone()
    )
    return json.loads(row[0])


def test_a_rolled_back_restore_unpauses_background_work(tmp_path):
    """The restore paused everything before staging; the old database comes
    back with that pause, so the swap puts the user's own setting back."""
    data = _sqlite_instance(tmp_path, ["backup", "prune", "check"])
    _stage(data)
    ready = sr.pending_dir(data) / "READY"
    ready.write_text(json.dumps({"archive": "a", "paused_before": ["prune"]}))
    result = _apply(data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert result.status == "rolled_back"
    assert _paused(data) == ["prune"]


def test_an_undo_that_raises_keeps_the_original_error(tmp_path, monkeypatch):
    data = _instance(tmp_path)
    _stage(data)

    def undo_breaks(rollback, server_database=None):
        raise OSError("journal unwritable")

    monkeypatch.setattr(sr_swap, "_undo", undo_breaks)
    result = _apply(
        data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("migration"))
    )
    # Not everything went back: start-up must stop.
    assert result.status == "incomplete"
    report = json.loads((data / "restore-failed.json").read_text())
    assert "migration" in report["error"]
    assert "journal unwritable" in report["recovery_error"]
    assert Path(report["rollback_dir"]).is_dir()


def test_a_kept_rollback_survives_the_next_restore(tmp_path, monkeypatch):
    """Originals a failed put-back left behind are never pruned away."""
    data = _instance(tmp_path)
    _stage(data)
    real_move = sr_swap._move

    def broken_put_back(src, dest):
        if "restore-rollback" in str(src) and Path(dest).name == ".secret_key":
            raise OSError("disk full")
        real_move(src, dest)

    monkeypatch.setattr(sr_swap, "_move", broken_put_back)
    _apply(data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("migration")))
    kept = Path(json.loads((data / "restore-failed.json").read_text())["rollback_dir"])
    monkeypatch.undo()
    # Next start retries the put-back, which now works.
    _stage(data)
    _apply(data)
    assert (data / ".secret_key").exists()
    # Whatever happened, the old key was not thrown away unrestored.
    assert (data / ".secret_key").read_text() in ("OLD-SECRET", "NEW-SECRET")
    if (data / ".secret_key").read_text() == "NEW-SECRET":
        assert any(
            (d / ".secret_key").exists() for d in (data / "restore-rollback").iterdir()
        )
    assert kept.exists() or (data / ".secret_key").read_text() == "OLD-SECRET"


def test_every_unfinished_swap_is_recovered(tmp_path, monkeypatch):
    data = _instance(tmp_path)
    root = data / "restore-rollback"
    for name in ("20261201T000000000000Z", "20261202T000000000000Z"):
        (root / name).mkdir(parents=True)
        (root / name / "JOURNAL.json").write_text(
            json.dumps({"archive": name, "entries": []})
        )
    _apply(data)
    assert not any((d / "JOURNAL.json").exists() for d in root.iterdir() if d.is_dir())


# --- PR #1630 review ---


def test_a_database_named_like_the_journal_is_kept_apart(tmp_path):
    data = tmp_path / "data"
    (data / "ssh_keys").mkdir(parents=True)
    db = data / "JOURNAL.json"
    db.write_bytes(b"OLD-DB")
    (data / ".secret_key").write_text("OLD-SECRET")
    _stage(data)
    result = sr.apply_pending_restore(
        data,
        db_path=db,
        secret_key_file=data / ".secret_key",
        ssh_keys_dir=data / "ssh_keys",
        upgrade=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert result.status == "rolled_back"
    assert db.read_bytes() == b"OLD-DB"


def test_an_incomplete_put_back_is_its_own_outcome(tmp_path, monkeypatch):
    data = _instance(tmp_path)
    _stage(data)
    real_move = sr_swap._move

    def broken(src, dest):
        if "restore-rollback" in str(src) and Path(dest).name == ".secret_key":
            raise OSError("disk full")
        real_move(src, dest)

    monkeypatch.setattr(sr_swap, "_move", broken)
    result = _apply(data, upgrade=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert result.status == "incomplete"
    assert result.rollback_dir and "disk full" in result.recovery_error


def test_db_upgrade_stops_on_an_incomplete_put_back(tmp_path, monkeypatch):
    from app.database import db_upgrade

    monkeypatch.setattr(
        db_upgrade,
        "apply_pending_restore_from_settings",
        lambda: sr_swap.SwapResult(
            "incomplete", "boom", "disk full", "/data/restore-rollback/x"
        ),
    )
    called = []
    monkeypatch.setattr(db_upgrade, "upgrade_from_settings", lambda: called.append(1))
    with pytest.raises(SystemExit) as stop:
        db_upgrade.run_startup_upgrade()
    assert stop.value.code != 0
    assert called == []


def test_a_failing_directory_sync_is_not_ignored(tmp_path, monkeypatch):
    import errno as errno_module

    def broken(fd):
        raise OSError(errno_module.EIO, "I/O error")

    monkeypatch.setattr(sr_swap.os, "fsync", broken)
    with pytest.raises(OSError):
        sr_swap._fsync_dir(tmp_path)

    def unsupported(fd):
        raise OSError(errno_module.EINVAL, "not for directories")

    monkeypatch.setattr(sr_swap.os, "fsync", unsupported)
    sr_swap._fsync_dir(tmp_path)  # best effort where directories can't sync


def test_a_pause_left_by_a_staging_crash_is_undone_at_start(tmp_path):
    data = _sqlite_instance(tmp_path, ["archives", "retention", "history", "stats"])
    sr_swap.record_pause(data, ["retention"])
    result = sr.apply_pending_restore(
        data,
        db_path=data / "borg.db",
        secret_key_file=data / ".secret_key",
        ssh_keys_dir=data / "ssh_keys",
        upgrade=lambda: None,
    )
    assert result.status == "none"
    assert _paused(data) == ["retention"]
    assert not (data / sr_swap.PAUSE_RECORD).exists()


def test_a_cross_filesystem_put_back_cut_off_keeps_a_complete_copy(
    tmp_path, monkeypatch
):
    """The put-back copies into place before the rollback copy goes."""
    import errno as errno_module
    import os

    data = _instance(tmp_path)
    _stage(data)
    monkeypatch.setattr(sr_swap, "_undo", lambda rollback: None)
    with pytest.raises(SystemExit):
        _apply(data, upgrade=lambda: (_ for _ in ()).throw(SystemExit("crash")))
    monkeypatch.undo()
    rollback = next((data / "restore-rollback").iterdir())
    real_rename = os.rename
    real_rmtree = sr_swap.shutil.rmtree

    def no_cross_device(src, dest):
        if "restore-rollback" in str(src) and str(dest) == str(data / "ssh_keys"):
            raise OSError(errno_module.EXDEV, "cross-device")
        real_rename(src, dest)

    def dies_removing_the_copy(path, *a, **k):
        if "restore-rollback" in str(path) and str(path).endswith("ssh_keys"):
            raise SystemExit("crash while removing the copy")
        real_rmtree(path, *a, **k)

    monkeypatch.setattr(sr_swap.os, "rename", no_cross_device)
    monkeypatch.setattr(sr_swap.shutil, "rmtree", dies_removing_the_copy)
    with pytest.raises(SystemExit):
        sr_swap._undo(rollback)
    monkeypatch.undo()
    assert sr_swap._undo(rollback) is None
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"


def test_the_applied_report_says_where_the_archive_came_from(tmp_path):
    data = _instance(tmp_path)
    _stage(data)
    ready = sr.pending_dir(data) / "READY"
    ready.write_text(
        json.dumps(
            {
                "archive": "a",
                "repository_path": "/local/var/backups/borg-ui",
                "archive_created_at": "2026-12-02T06:37:36",
            }
        )
    )
    assert _apply(data).status == "applied"
    report = json.loads((data / "restore-applied.json").read_text())
    assert report["repository_path"] == "/local/var/backups/borg-ui"
    assert report["archive_created_at"] == "2026-12-02T06:37:36"


# --- a database on a server (PostgreSQL): saved to a folder, not moved ---


class FakeServer:
    """A database whose whole content is one value."""

    def __init__(self, content="OLD-ROWS", fail_restore=None, fail_dump=None):
        self.content = content
        self.fail_restore = fail_restore
        self.fail_dump = fail_dump
        self.restores = []
        self.paused = None

    def dump(self, dest):
        if self.fail_dump:
            raise self.fail_dump
        dest.mkdir()
        (dest / "rows").write_text(self.content)

    def restore(self, src):
        self.restores.append(src.name)
        if self.fail_restore:
            raise self.fail_restore
        self.content = (src / "rows").read_text()

    def swap(self):
        return sr_swap.ServerDatabase(
            dump=self.dump,
            restore=self.restore,
            set_paused=lambda stages: setattr(self, "paused", stages),
        )


def _server_instance(root: Path):
    data = _instance(root)
    # A PostgreSQL install can still hold the SQLite file it moved from.
    (data / "borg.db").write_bytes(b"KEPT-SQLITE")
    return data


def _stage_server(data: Path, ready=None):
    _stage(data)
    pending = sr.pending_dir(data)
    (pending / "borg.db").unlink()
    (pending / "db.pg").mkdir()
    (pending / "db.pg/rows").write_text("NEW-ROWS")
    (pending / "READY").write_text(json.dumps({"archive": "a", **(ready or {})}))


def _apply_server(data: Path, server: FakeServer):
    def no_upgrade():
        raise AssertionError("the server restore upgrades by itself")

    return sr.apply_pending_restore(
        data,
        db_path=None,
        secret_key_file=data / ".secret_key",
        ssh_keys_dir=data / "ssh_keys",
        upgrade=no_upgrade,
        server_database=server.swap(),
    )


def test_server_database_applied(tmp_path):
    data = _server_instance(tmp_path)
    _stage_server(data)
    server = FakeServer()
    assert _apply_server(data, server).status == "applied"
    assert server.content == "NEW-ROWS"
    assert (data / ".secret_key").read_text() == "NEW-SECRET"
    assert (data / "ssh_keys/id").read_text() == "NEW-KEY"
    # Not this install's database: left alone.
    assert (data / "borg.db").read_bytes() == b"KEPT-SQLITE"
    assert (data / "borg.db-wal").read_bytes() == b"OLD-WAL"
    assert not sr.pending_dir(data).exists()
    (rollback,) = (data / "restore-rollback").iterdir()
    # What was there before is kept, like the files.
    assert (rollback / "payload/db.pg/rows").read_text() == "OLD-ROWS"
    assert (rollback / "payload/secret_key").read_text() == "OLD-SECRET"
    assert json.loads((data / "restore-applied.json").read_text())["archive"] == "a"


def test_server_restore_that_fails_changes_nothing(tmp_path):
    data = _server_instance(tmp_path)
    _stage_server(data, {"paused_before": ["backup"]})
    server = FakeServer(fail_restore=RuntimeError("lock timeout"))
    result = _apply_server(data, server)
    assert result.status == "rolled_back"
    assert "lock timeout" in result.error
    assert server.content == "OLD-ROWS"
    # The failed restore changed nothing, so the saved copy is not loaded.
    assert server.restores == ["db.pg"]
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"
    assert not (data / "borg_keys").exists()
    assert not (data / "restore-rollback").exists() or not any(
        (data / "restore-rollback").iterdir()
    )
    # The pause the restore had set goes back to the user's own.
    assert server.paused == ["backup"]


def test_a_pause_the_server_cannot_take_back_is_given_back_at_the_next_start(
    tmp_path,
):
    data = _server_instance(tmp_path)
    _stage_server(data, {"paused_before": ["backup"]})
    server = FakeServer(fail_restore=RuntimeError("lock timeout"))
    swap = server.swap()
    busy = dataclasses.replace(swap, set_paused=Mock(side_effect=RuntimeError("busy")))

    def apply(server_database):
        return sr.apply_pending_restore(
            data,
            db_path=None,
            secret_key_file=data / ".secret_key",
            ssh_keys_dir=data / "ssh_keys",
            upgrade=lambda: None,
            server_database=server_database,
        )

    assert apply(busy).status == "rolled_back"
    assert server.paused is None

    assert apply(swap).status == "none"
    assert server.paused == ["backup"]
    assert apply(swap).status == "none"
    assert not (data / sr_swap.PAUSE_RECORD).exists()


def test_server_restore_with_an_unknown_outcome_loads_the_saved_copy_back(tmp_path):
    """The commit failed on the way: the server may have applied it."""
    data = _server_instance(tmp_path)
    _stage_server(data)
    server = FakeServer()
    real_restore = server.restore

    class Unknown(RuntimeError):
        outcome_unknown = True

    def restore(src):
        real_restore(src)
        if src.parent.name == "restore-pending":
            raise Unknown("connection lost during commit")

    server.restore = restore
    result = _apply_server(data, server)
    assert result.status == "rolled_back"
    assert server.restores == ["db.pg", "db.pg"]
    assert server.content == "OLD-ROWS"
    assert (data / ".secret_key").read_text() == "OLD-SECRET"


def test_server_dump_that_fails_moves_nothing(tmp_path):
    data = _server_instance(tmp_path)
    _stage_server(data)
    server = FakeServer(fail_dump=OSError("disk full"))
    result = _apply_server(data, server)
    assert result.status == "rolled_back"
    assert "disk full" in result.error
    assert server.restores == []
    assert (data / ".secret_key").read_text() == "OLD-SECRET"


def test_crash_after_the_server_restore_loads_the_saved_copy_back(
    tmp_path, monkeypatch
):
    """The process dies after the database took the restored rows and before
    the swap was recorded as finished. The next start puts the files back, so
    the database must go back too: restored rows cannot be read with the old
    key."""
    data = _server_instance(tmp_path)
    _stage_server(data)
    server = FakeServer()

    class Died(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Died()

    with monkeypatch.context() as crash:
        crash.setattr(sr_swap, "_undo", die)
        real_restore = server.restore

        def restore(src):
            real_restore(src)
            # The first step after the restore: syncing what was placed.
            crash.setattr(sr_swap, "_fsync_tree", die)

        server.restore = restore
        with pytest.raises(Died):
            _apply_server(data, server)
        server.restore = real_restore
    assert server.content == "NEW-ROWS"
    assert (data / ".secret_key").read_text() == "NEW-SECRET"

    result = _apply_server(data, server)
    assert result.status == "rolled_back"
    assert server.content == "OLD-ROWS"
    assert (data / ".secret_key").read_text() == "OLD-SECRET"
    assert (data / "ssh_keys/id").read_text() == "OLD-KEY"
    assert (
        "interrupted" in json.loads((data / "restore-failed.json").read_text())["error"]
    )


def test_saved_copy_that_will_not_load_back_stops_the_start(tmp_path, monkeypatch):
    data = _server_instance(tmp_path)
    _stage_server(data)
    server = FakeServer()

    class Died(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Died()

    with monkeypatch.context() as crash:
        crash.setattr(sr_swap, "_undo", die)
        real_restore = server.restore

        def restore(src):
            real_restore(src)
            raise Died()

        server.restore = restore
        with pytest.raises(Died):
            _apply_server(data, server)
        server.restore = real_restore
    server.fail_restore = RuntimeError("server gone")

    result = _apply_server(data, server)
    assert result.status == "incomplete"
    assert "server gone" in result.recovery_error
    assert sr.unfinished_rollback(data)
    # The next start, with the server back, finishes the undo.
    server.fail_restore = None
    assert _apply_server(data, server).status == "rolled_back"
    assert server.content == "OLD-ROWS"
    assert not sr.unfinished_rollback(data)


def test_a_staged_file_database_is_not_for_a_server(tmp_path):
    data = _server_instance(tmp_path)
    _stage(data)  # holds borg.db, no db.pg
    server = FakeServer()
    result = _apply_server(data, server)
    assert result.status == "rolled_back"
    assert "incomplete" in result.error
    assert server.content == "OLD-ROWS" and server.restores == []
