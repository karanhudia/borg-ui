"""Restore round trip against a real Borg 1: the command lines the unit tests
fake (`list --json --format {comment}`, extract paths) have to hold for real."""

import os
import shutil
import sqlite3
import subprocess

import pytest

from app.services import self_backup as sb
from app.services import self_restore as sr
from app.services.recovery_kit import KitRepository


def _borg1() -> bool:
    if shutil.which("borg") is None:
        return False
    version = subprocess.run(["borg", "--version"], capture_output=True, text=True)
    return version.stdout.startswith("borg 1.")


pytestmark = [
    pytest.mark.requires_borg,
    pytest.mark.skipif(not _borg1(), reason="needs Borg 1 on PATH"),
]

PASSPHRASE = "round-trip"


def _borg(*args, cwd=None):
    env = {
        **os.environ,
        "BORG_PASSPHRASE": PASSPHRASE,
        "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK": "yes",
        "BORG_RELOCATED_REPO_ACCESS_IS_OK": "yes",
    }
    subprocess.run(["borg", *args], check=True, env=env, cwd=cwd, capture_output=True)


@pytest.fixture
def old_instance(tmp_path, test_db, monkeypatch):
    """What a This machine run puts in its archive."""
    data = tmp_path / "old-data"
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setattr(sb.settings, "data_dir", str(data))
    monkeypatch.setattr(sb.settings, "ssh_keys_dir", str(data / "ssh_keys"))
    staging = sb.staging_dir(data)
    staging.mkdir(parents=True)
    db = sqlite3.connect(staging / sb.SNAPSHOT_NAME)
    db.execute("create table users (name text)")
    db.execute("insert into users values ('restored-admin')")
    db.commit()
    db.close()
    (staging / sb.SECRET_KEY_NAME).write_text("OLD-SECRET")
    (data / "ssh_keys").mkdir()
    (data / "ssh_keys/id_ed25519").write_text("OLD-SSH-KEY")
    # Lives elsewhere on the host; never extracted.
    (tmp_path / "home").mkdir()
    (tmp_path / "home/notes.txt").write_text("user file")

    repo = tmp_path / "repo"
    _borg("init", "--encryption=repokey-blake2", str(repo))
    # The flags the backup service adds for the system plan.
    comment_flags = sb.with_self_backup_comment([], test_db)
    _borg(
        "create",
        "--comment",
        "not a self-backup",
        f"{repo}::plain",
        str(tmp_path / "home"),
    )
    _borg(
        "create",
        *comment_flags,
        f"{repo}::this-machine-1",
        str(staging),
        str(data / "ssh_keys"),
        str(tmp_path / "home"),
    )
    return repo


@pytest.mark.asyncio
async def test_round_trip(old_instance, tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "known_revision", lambda rev: True)
    kit = [KitRepository(name="local", path=str(old_instance), passphrase=PASSPHRASE)]

    found = await sr.list_restorable(kit)
    assert [a.archive for a in found] == ["this-machine-1"]
    assert found[0].compatible and found[0].created_at

    new_data = tmp_path / "new-data"
    new_data.mkdir()
    await sr.stage_restore(kit, 0, "this-machine-1", data_dir=new_data)
    pending = sr.pending_dir(new_data)
    assert sorted(p.name for p in pending.iterdir()) == [
        ".secret_key",
        "READY",
        "borg.db",
        "ssh_keys",
    ]

    result = sr.apply_pending_restore(
        new_data,
        db_path=new_data / "borg.db",
        secret_key_file=new_data / ".secret_key",
        ssh_keys_dir=new_data / "ssh_keys",
        upgrade=lambda: None,
    )
    assert result.status == "applied"
    rows = (
        sqlite3.connect(new_data / "borg.db")
        .execute("select name from users")
        .fetchall()
    )
    assert rows == [("restored-admin",)]
    assert (new_data / ".secret_key").read_text() == "OLD-SECRET"
    assert (new_data / "ssh_keys/id_ed25519").read_text() == "OLD-SSH-KEY"


@pytest.mark.asyncio
async def test_wrong_passphrase_is_unreachable(old_instance, monkeypatch):
    monkeypatch.setattr(sr, "known_revision", lambda rev: True)
    kit = [KitRepository(name="local", path=str(old_instance), passphrase="nope")]
    with pytest.raises(sr.RestoreUnreachable):
        await sr.list_restorable(kit)
