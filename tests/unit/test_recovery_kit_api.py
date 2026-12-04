"""Recovery kit download, staleness and the guided-change guard (phase 3)."""

import base64
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.core.security import encrypt_secret
from app.database.models import (
    BackupPlanRepository,
    RcloneRemote,
    Repository,
    RepositoryStorage,
    SSHConnection,
    SSHKey,
)
from app.services import recovery_kit as rk
from app.services import this_machine_status as tms

from tests.unit.test_this_machine_status import NOW, _system

# The This machine host fixture, shared with the status tests.
pytest_plugins = ["tests.unit.test_this_machine_status"]

URL = "/api/this-machine/recovery-kit"


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch):
    monkeypatch.setattr(rk, "SCRYPT_N", 2**10)


def _offsite(test_db, plan) -> Repository:
    key = SSHKey(
        name="offsite-key",
        public_key="ssh-ed25519 AAAA",
        private_key=encrypt_secret("PRIVATE"),
    )
    test_db.add(key)
    test_db.commit()
    conn = SSHConnection(host="nas", username="borg", port=2222, ssh_key_id=key.id)
    test_db.add(conn)
    test_db.commit()
    repo = Repository(
        name="Offsite",
        path="ssh://borg@nas:2222/backups/box",
        repository_type="ssh",
        connection_id=conn.id,
        encryption="repokey-blake2",
        passphrase="offsite-pass",
    )
    test_db.add(repo)
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=repo.id, execution_order=2
        )
    )
    test_db.commit()
    return repo


def _download(test_client, headers) -> rk.KitPayload:
    response = test_client.post(URL, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filename"].startswith("borg-ui-recovery-kit-")
    assert body["filename"].endswith(".borgkit")
    saved = test_client.post(
        f"{URL}/saved", json={"fingerprint": body["fingerprint"]}, headers=headers
    )
    assert saved.status_code == 200, saved.text
    return rk.open_kit(base64.b64decode(body["kit_b64"]), body["code"])


@pytest.mark.unit
def test_kit_opens_with_its_code_and_lists_off_machine_first(
    test_client, admin_headers, test_db, host
):
    plan, local = _system(test_db, host)
    local.passphrase = "local-pass"
    test_db.commit()
    _offsite(test_db, plan)

    payload = _download(test_client, admin_headers)

    assert [r.name for r in payload.repositories] == ["Offsite", local.name]
    offsite = payload.repositories[0]
    assert offsite.passphrase == "offsite-pass"
    assert (offsite.ssh.host, offsite.ssh.port, offsite.ssh.username) == (
        "nas",
        2222,
        "borg",
    )
    assert base64.b64decode(offsite.ssh.private_key_b64) == b"PRIVATE"
    assert payload.repositories[1].passphrase == "local-pass"
    assert base64.b64decode(payload.secret_key_b64).decode() == settings.secret_key


@pytest.mark.unit
def test_every_download_gets_a_new_code(test_client, admin_headers, test_db, host):
    _system(test_db, host)
    first = test_client.post(URL, headers=admin_headers).json()["code"]
    second = test_client.post(URL, headers=admin_headers).json()["code"]
    assert first != second


@pytest.mark.unit
def test_kit_needs_the_plan_and_an_admin(
    test_client, admin_headers, auth_headers, test_db, host
):
    assert test_client.post(URL, headers=admin_headers).status_code == 404
    _system(test_db, host)
    assert test_client.post(URL, headers=auth_headers).status_code == 403
    saved = test_client.post(
        f"{URL}/saved", json={"fingerprint": "a" * 64}, headers=auth_headers
    )
    assert saved.status_code == 403
    bad = test_client.post(
        f"{URL}/saved", json={"fingerprint": "nope"}, headers=admin_headers
    )
    assert bad.status_code == 422


@pytest.fixture
def borg_accepts_passphrases():
    """Passphrase changes are checked against the repository with Borg."""
    with patch("app.api.repositories._verify_updated_passphrase", new=AsyncMock()):
        yield


@pytest.mark.unit
@pytest.mark.usefixtures("borg_accepts_passphrases")
def test_prompt_and_staleness(test_client, admin_headers, test_db, host, tmp_path):
    plan, local = _system(test_db, host)
    status = tms.build_status(test_db, now=NOW)
    assert status["kit_current"] is False and status["kit_prompt"] is False

    _offsite(test_db, plan)
    test_db.expire_all()
    status = tms.build_status(test_db, now=NOW)
    assert status["kit_prompt"] is True

    # Making a kit is not saving it: closing the dialog keeps the prompt.
    assert test_client.post(URL, headers=admin_headers).status_code == 200
    test_db.expire_all()
    assert tms.build_status(test_db, now=NOW)["kit_prompt"] is True

    _download(test_client, admin_headers)
    test_db.expire_all()
    status = tms.build_status(test_db, now=NOW)
    assert status["kit_current"] is True and status["kit_prompt"] is False
    assert status["kit_downloaded_at"] is not None

    # An ordinary repository changing does not touch the kit.
    other = Repository(name="Photos", path=str(tmp_path / "p"), passphrase="a")
    test_db.add(other)
    test_db.commit()
    response = test_client.put(
        f"/api/repositories/{other.id}",
        json={"passphrase": "b"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    test_db.expire_all()
    assert tms.build_status(test_db, now=NOW)["kit_current"] is True

    # A guided passphrase change on the system repository makes it stale.
    response = test_client.put(
        f"/api/repositories/{local.id}?guided=true",
        json={"passphrase": "new-local-pass"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    test_db.expire_all()
    status = tms.build_status(test_db, now=NOW)
    assert status["kit_current"] is False and status["kit_prompt"] is True


@pytest.mark.unit
@pytest.mark.usefixtures("borg_accepts_passphrases")
@pytest.mark.parametrize(
    "change",
    [{"passphrase": "new"}, {"path": "/elsewhere/repo"}, {"connection_id": "nas"}],
)
def test_system_repository_location_and_secrets_need_the_guided_flow(
    test_client, admin_headers, test_db, host, change
):
    _, local = _system(test_db, host)
    if change.get("connection_id") == "nas":
        conn = SSHConnection(host="nas", username="borg", port=22)
        test_db.add(conn)
        test_db.commit()
        change = {"connection_id": conn.id}
    local.passphrase = "old"
    test_db.commit()
    old_path = local.path
    response = test_client.put(
        f"/api/repositories/{local.id}", json=change, headers=admin_headers
    )
    assert response.status_code == 409
    assert response.json()["detail"]["key"] == (
        "backend.errors.thisMachine.useGuidedChange"
    )
    test_db.expire_all()
    assert (local.path, local.passphrase, local.connection_id) == (
        old_path,
        "old",
        None,
    )


@pytest.mark.unit
def test_other_system_repository_edits_stay_ordinary(
    test_client, admin_headers, test_db, host
):
    _, local = _system(test_db, host)
    local.passphrase = "old"
    test_db.commit()
    response = test_client.put(
        f"/api/repositories/{local.id}",
        # The edit form resends the unchanged path and a blank passphrase.
        json={"compression": "zstd,3", "path": local.path, "passphrase": ""},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text


@pytest.mark.unit
def test_ssh_system_repository_resending_its_path_is_not_a_move(
    test_client, admin_headers, test_db, host
):
    """The edit form sends an SSH repository's path without the ssh:// part."""
    _, local = _system(test_db, host)
    conn = SSHConnection(host="nas", username="borg", port=22)
    test_db.add(conn)
    test_db.commit()
    local.repository_type = "ssh"
    local.connection_id = conn.id
    local.path = "ssh://borg@nas:22/backups/box"
    test_db.commit()
    response = test_client.put(
        f"/api/repositories/{local.id}",
        json={
            "compression": "zstd,3",
            "path": "/backups/box",
            "connection_id": conn.id,
        },
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    moved = test_client.put(
        f"/api/repositories/{local.id}",
        json={"path": "/backups/other", "connection_id": conn.id},
        headers=admin_headers,
    )
    assert moved.status_code == 409


@pytest.mark.unit
def test_direct_rclone_repository_carries_its_remote(test_db, host, monkeypatch):
    plan, _ = _system(test_db, host)
    remote = RcloneRemote(name="b2", provider="b2")
    test_db.add(remote)
    repo = Repository(
        name="Cloud",
        path="rclone:b2:bucket/box",
        repository_type="rclone",
        borg_version=2,
        passphrase="p",
    )
    test_db.add(repo)
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=repo.id, execution_order=2
        )
    )
    test_db.commit()
    monkeypatch.setattr(
        rk.rclone_repository_service,
        "_rclone_config_section",
        lambda remote: {"type": "b2", "account": "id", "key": "secret"},
    )
    payload = rk.build_kit_payload(test_db)
    cloud = payload.repositories[0]
    assert cloud.name == "Cloud"
    assert cloud.rclone.remote_name == "b2"
    assert cloud.rclone.remote_path == "bucket/box"
    assert cloud.rclone.config_section["key"] == "secret"


@pytest.mark.unit
def test_keyfile_found_by_repository_id(test_db, host, tmp_path, monkeypatch):
    _, local = _system(test_db, host)
    (Path(local.path) / "config").write_text("[repository]\nid = abc123\n")
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "some_name_borg_chose").write_text("BORG_KEY abc123\nDATA\n")
    monkeypatch.setattr(rk, "KEYS_DIR", keys)
    local.has_keyfile = True
    local.encryption = "keyfile-blake2"
    test_db.commit()
    payload = rk.build_kit_payload(test_db)
    assert base64.b64decode(payload.repositories[0].keyfile_b64).startswith(
        b"BORG_KEY abc123"
    )


@pytest.mark.unit
def test_kit_refused_when_a_keyfile_is_missing(
    test_client, admin_headers, test_db, host, tmp_path, monkeypatch
):
    _, local = _system(test_db, host)
    monkeypatch.setattr(rk, "KEYS_DIR", tmp_path / "none")
    local.has_keyfile = True
    local.encryption = "keyfile-blake2"
    test_db.commit()
    response = test_client.post(URL, headers=admin_headers)
    assert response.status_code == 409
    assert response.json()["detail"]["key"] == (
        "backend.errors.thisMachine.kitKeyfileMissing"
    )
    assert response.json()["detail"]["params"]["name"] == local.name


@pytest.mark.unit
def test_wrapped_rclone_remote_brings_the_remote_it_wraps(test_db, host, tmp_path):
    """A crypt or alias remote is useless on a fresh install without the
    remote it points at."""
    plan, local = _system(test_db, host)
    conf = tmp_path / "rclone.conf"
    conf.write_text(
        "[secret]\ntype = crypt\nremote = b2:bucket/enc\npassword = x\n\n"
        "[b2]\ntype = b2\naccount = id\nkey = k\n"
    )
    remote = RcloneRemote(name="secret", provider="crypt", config_path=str(conf))
    test_db.add(remote)
    test_db.commit()
    test_db.add(
        RepositoryStorage(
            repository_id=local.id,
            backend="rclone",
            rclone_remote_id=remote.id,
            rclone_remote_path="box",
        )
    )
    test_db.commit()
    test_db.expire_all()
    kit_rclone = rk.build_kit_payload(test_db).repositories[0].rclone
    assert kit_rclone.config_section["type"] == "crypt"
    assert kit_rclone.wrapped_sections == {
        "b2": {"type": "b2", "account": "id", "key": "k"}
    }


@pytest.mark.unit
def test_union_remote_brings_every_upstream(test_db, host, tmp_path):
    _, local = _system(test_db, host)
    conf = tmp_path / "rclone.conf"
    conf.write_text(
        "[both]\ntype = union\nupstreams = a:x b:y:ro\n\n"
        "[a]\ntype = local\n\n[b]\ntype = crypt\nremote = c:z\n\n[c]\ntype = s3\n"
    )
    remote = RcloneRemote(name="both", provider="union", config_path=str(conf))
    test_db.add(remote)
    test_db.commit()
    test_db.add(
        RepositoryStorage(
            repository_id=local.id, backend="rclone", rclone_remote_id=remote.id
        )
    )
    test_db.commit()
    test_db.expire_all()
    kit_rclone = rk.build_kit_payload(test_db).repositories[0].rclone
    assert sorted(kit_rclone.wrapped_sections) == ["a", "b", "c"]


def _rclone_system(test_db, host, conf_text, tmp_path, name="secret"):
    _, local = _system(test_db, host)
    conf = tmp_path / "rclone.conf"
    if conf_text is not None:
        conf.write_text(conf_text)
    remote = RcloneRemote(
        name=name,
        provider="crypt",
        config_path=str(conf),
        redacted_config={"type": "crypt", "password": "***"},
    )
    test_db.add(remote)
    test_db.commit()
    test_db.add(
        RepositoryStorage(
            repository_id=local.id, backend="rclone", rclone_remote_id=remote.id
        )
    )
    test_db.commit()
    test_db.expire_all()


@pytest.mark.unit
@pytest.mark.parametrize(
    "conf_text",
    [
        None,  # rclone.conf unreadable: only redacted values would be left
        "[other]\ntype = s3\n",  # the remote's own section is gone
        "[secret]\ntype = crypt\nremote = b2:bucket\n",  # wraps a missing remote
    ],
)
def test_kit_refused_when_a_remote_cannot_be_rebuilt(
    test_client, admin_headers, test_db, host, tmp_path, conf_text
):
    _rclone_system(test_db, host, conf_text, tmp_path)
    response = test_client.post(URL, headers=admin_headers)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["key"] == (
        "backend.errors.thisMachine.kitRemoteMissing"
    )
    # The dashboard status still works.
    assert (
        test_client.get("/api/this-machine", headers=admin_headers).status_code == 200
    )


@pytest.mark.unit
def test_file_backed_rclone_credentials_are_inlined(test_db, host, tmp_path):
    pem = tmp_path / "sftp.pem"
    pem.write_text("-----BEGIN KEY-----\nAAA\n-----END KEY-----\n")
    sa = tmp_path / "sa.json"
    sa.write_text('{\n  "type": "service_account"\n}\n')
    _rclone_system(
        test_db,
        host,
        f"[secret]\ntype = crypt\nremote = nas:enc\n\n"
        f"[nas]\ntype = sftp\nhost = nas\nkey_file = {pem}\n\n",
        tmp_path,
    )
    kit_rclone = rk.build_kit_payload(test_db, strict=True).repositories[0].rclone
    nas = kit_rclone.wrapped_sections["nas"]
    assert "key_file" not in nas
    assert nas["key_pem"] == "-----BEGIN KEY-----\\nAAA\\n-----END KEY-----"

    section = rk._inline_credential_files(
        {"type": "drive", "service_account_file": str(sa)}
    )
    assert section == {
        "type": "drive",
        "service_account_credentials": '{"type": "service_account"}',
    }
    with pytest.raises(rk.KitRemoteMissing):
        rk._inline_credential_files(
            {"key_file": str(tmp_path / "gone.pem")}, name="nas"
        )


@pytest.mark.unit
def test_strict_kit_uses_the_section_it_checked(
    test_client, admin_headers, test_db, host, tmp_path, monkeypatch
):
    """rclone.conf vanishing between reads must not let the redacted copy in."""
    _rclone_system(test_db, host, "[secret]\ntype = crypt\npassword = real\n", tmp_path)
    service = rk.rclone_repository_service
    real_read = service._rclone_config_section
    reads = []

    def flaky(remote):
        reads.append(remote.name)
        return real_read(remote) if len(reads) == 1 else {}

    monkeypatch.setattr(service, "_rclone_config_section", flaky)
    response = test_client.post(URL, headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    payload = rk.open_kit(base64.b64decode(body["kit_b64"]), body["code"])
    assert payload.repositories[0].rclone.config_section["password"] == "real"


@pytest.mark.unit
def test_ssh_repository_without_its_own_key_gets_the_system_key(test_db, host):
    plan, _ = _system(test_db, host)
    test_db.add(
        SSHKey(
            name="system",
            public_key="ssh-ed25519 AAAA",
            private_key=encrypt_secret("SYSTEM"),
            is_system_key=True,
        )
    )
    conn = SSHConnection(host="nas", username="borg", port=22)
    test_db.add(conn)
    test_db.commit()
    repo = Repository(
        name="NAS",
        path="ssh://borg@nas:22/b",
        repository_type="ssh",
        connection_id=conn.id,
    )
    test_db.add(repo)
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=repo.id, execution_order=2
        )
    )
    test_db.commit()
    nas = rk.build_kit_payload(test_db).repositories[0]
    assert base64.b64decode(nas.ssh.private_key_b64) == b"SYSTEM"


@pytest.mark.unit
def test_url_only_ssh_repository_uses_its_matching_connection_key(test_db, host):
    """Same key Borg uses (resolve_repo_ssh_key_file), before the system key."""
    plan, _ = _system(test_db, host)
    for name, secret, system in (("system", "SYSTEM", True), ("nas-key", "NAS", False)):
        test_db.add(
            SSHKey(
                name=name,
                public_key="ssh-ed25519 AAAA",
                private_key=encrypt_secret(secret),
                is_system_key=system,
            )
        )
    test_db.commit()
    nas_key = test_db.query(SSHKey).filter_by(name="nas-key").one()
    test_db.add(
        SSHConnection(host="nas", username="borg", port=2222, ssh_key_id=nas_key.id)
    )
    repo = Repository(
        name="Old NAS", path="ssh://borg@nas:2222/b", repository_type="ssh"
    )
    test_db.add(repo)
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=repo.id, execution_order=2
        )
    )
    test_db.commit()
    old = rk.build_kit_payload(test_db).repositories[0]
    assert base64.b64decode(old.ssh.private_key_b64) == b"NAS"
    assert (old.ssh.host, old.ssh.port, old.ssh.username) == ("nas", 2222, "borg")


@pytest.mark.unit
def test_url_only_ssh_repository_without_a_connection_keeps_its_url_port(test_db, host):
    """Repository.port defaults to 22, so the URL's port has to win here."""
    plan, _ = _system(test_db, host)
    repo = Repository(
        name="Old NAS", path="ssh://borg@nas:2222/b", repository_type="ssh"
    )
    test_db.add(repo)
    test_db.commit()
    test_db.add(
        BackupPlanRepository(
            backup_plan_id=plan.id, repository_id=repo.id, execution_order=2
        )
    )
    test_db.commit()
    old = rk.build_kit_payload(test_db).repositories[0]
    assert (old.ssh.host, old.ssh.port, old.ssh.username) == ("nas", 2222, "borg")


@pytest.mark.unit
def test_a_wrong_passphrase_is_refused_before_the_guided_confirmation(
    test_client, admin_headers, test_db, host
):
    """The field sets the passphrase Borg UI uses; one the repository does
    not open with fails right away, not after the kit warning."""
    from fastapi import HTTPException

    _, local = _system(test_db, host)
    local.passphrase = "old"
    test_db.commit()
    wrong = AsyncMock(
        side_effect=HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.encryptedPassphraseIncorrect"},
        )
    )
    with patch("app.api.repositories._verify_updated_passphrase", new=wrong):
        response = test_client.put(
            f"/api/repositories/{local.id}",
            json={"passphrase": "not-the-one"},
            headers=admin_headers,
        )
    assert response.status_code == 400
    assert response.json()["detail"]["key"] == (
        "backend.errors.repo.encryptedPassphraseIncorrect"
    )
    wrong.assert_awaited_once()


@pytest.mark.unit
def test_an_ssh_system_repository_checks_the_passphrase_first_too(
    test_client, admin_headers, test_db, host
):
    from fastapi import HTTPException

    _, local = _system(test_db, host)
    conn = SSHConnection(host="nas", username="borg", port=22)
    test_db.add(conn)
    test_db.commit()
    local.repository_type = "ssh"
    local.connection_id = conn.id
    local.path = "ssh://borg@nas:22/backups/box"
    local.passphrase = "old"
    test_db.commit()
    wrong = AsyncMock(
        side_effect=HTTPException(
            status_code=400,
            detail={"key": "backend.errors.repo.encryptedPassphraseIncorrect"},
        )
    )
    with patch("app.api.repositories._verify_updated_passphrase", new=wrong):
        response = test_client.put(
            f"/api/repositories/{local.id}",
            json={
                "passphrase": "nope",
                "path": "/backups/box",
                "connection_id": conn.id,
            },
            headers=admin_headers,
        )
    assert response.status_code == 400
    wrong.assert_awaited_once()


@pytest.mark.unit
def test_a_tail_of_the_ssh_path_is_another_repository(
    test_client, admin_headers, test_db, host
):
    """/box on the same connection is ssh://borg@nas:22/box, not this one."""
    _, local = _system(test_db, host)
    conn = SSHConnection(host="nas", username="borg", port=22)
    test_db.add(conn)
    test_db.commit()
    local.repository_type = "ssh"
    local.connection_id = conn.id
    local.path = "ssh://borg@nas:22/backups/box"
    test_db.commit()
    verify = AsyncMock()
    with patch("app.api.repositories._verify_updated_passphrase", new=verify):
        response = test_client.put(
            f"/api/repositories/{local.id}",
            json={"passphrase": "new", "path": "/box", "connection_id": conn.id},
            headers=admin_headers,
        )
    assert response.status_code == 409
    verify.assert_not_awaited()
