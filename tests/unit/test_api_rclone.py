from pathlib import Path
import json
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.security import decrypt_secret, encrypt_secret, get_password_hash
from app.database.models import (
    AgentMachine,
    LicensingState,
    Repository,
    RepositoryStorage,
    RcloneOAuthProviderCredential,
    RcloneRemote,
    SSHConnection,
    SSHKey,
    SystemSettings,
)
from app.services.rclone_service import RcloneCommandResult
from app.services.rclone_service import RcloneUnavailable
from tests.unit.helpers import assert_auth_required
from tests.utils.operations import seed_job_operation


def _enable_borg_v2(test_db):
    settings_row = test_db.query(SystemSettings).first()
    if settings_row is None:
        settings_row = SystemSettings()
        test_db.add(settings_row)

    _set_plan(test_db, "pro")


def _set_plan(test_db, plan: str) -> None:
    state = test_db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="test-rclone-direct-borg2")
        test_db.add(state)

    state.plan = plan
    state.status = "active"
    state.is_trial = False
    test_db.commit()


def _store_oauth_credentials(
    test_db, provider: str, client_id: str, client_secret: str
) -> None:
    settings_row = test_db.query(SystemSettings).first()
    if settings_row is None:
        settings_row = SystemSettings(id=1)
        test_db.add(settings_row)

    if provider == "drive":
        settings_row.google_drive_oauth_client_id = client_id
        settings_row.google_drive_oauth_client_secret_encrypted = encrypt_secret(
            client_secret
        )
    elif provider == "onedrive":
        settings_row.onedrive_oauth_client_id = client_id
        settings_row.onedrive_oauth_client_secret_encrypted = encrypt_secret(
            client_secret
        )
    else:
        raise AssertionError(f"Unsupported OAuth provider in test: {provider}")
    test_db.commit()


def _store_generic_oauth_credentials(
    test_db, provider: str, client_id: str, client_secret: str
) -> None:
    test_db.add(
        RcloneOAuthProviderCredential(
            provider=provider,
            client_id=client_id,
            client_secret_encrypted=encrypt_secret(client_secret),
        )
    )
    test_db.commit()


@pytest.fixture(autouse=True)
def _enable_paid_rclone_features(test_db):
    _set_plan(test_db, "pro")


class FakeRcloneStdout:
    def __init__(self, lines: list[bytes]):
        self._lines = deque(lines)

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.popleft()
        return b""


class FakeRcloneOAuthProcess:
    def __init__(self, lines: list[bytes], return_code: int = 0):
        self.stdout = FakeRcloneStdout(lines)
        self.returncode = return_code
        self.killed = False

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


async def _init_repository(path, *_args, **_kwargs):
    """Leaves a repository behind like borg init: a mirror is not synced from
    a folder without one."""
    Path(path).mkdir(parents=True, exist_ok=True)
    (Path(path) / "config").write_text("[repository]")
    return {"success": True, "already_existed": False}


@pytest.mark.unit
def test_rclone_status_requires_authentication(test_client: TestClient):
    response = test_client.get("/api/rclone/status")

    assert_auth_required(response)


@pytest.mark.unit
def test_rclone_status_reports_unavailable_binary(
    test_client: TestClient, admin_headers, monkeypatch
):
    async def fake_status():
        raise RcloneUnavailable("rclone binary not found")

    monkeypatch.setattr("app.api.rclone.rclone_service.status", fake_status)

    response = test_client.get("/api/rclone/status", headers=admin_headers)

    assert response.status_code == 200
    assert response.json() == {
        "available": False,
        "version": None,
        "error": "rclone binary not found",
    }


@pytest.mark.unit
def test_rclone_preview_reads_remain_available_without_pro_plan(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    async def fake_status():
        return {"available": True, "version": "rclone v1.66.0"}

    monkeypatch.setattr("app.api.rclone.rclone_service.status", fake_status)
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    _set_plan(test_db, "community")

    status_response = test_client.get("/api/rclone/status", headers=admin_headers)
    providers_response = test_client.get("/api/rclone/providers", headers=admin_headers)
    remotes_response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    assert status_response.status_code == 200
    assert status_response.json()["version"] == "rclone v1.66.0"
    assert providers_response.status_code == 200
    assert providers_response.json()["providers"]
    assert remotes_response.status_code == 200
    assert remotes_response.json()["remotes"][0]["name"] == "prod-s3"


@pytest.mark.unit
def test_list_rclone_providers_includes_popular_guided_sources(
    test_client: TestClient, admin_headers
):
    response = test_client.get("/api/rclone/providers", headers=admin_headers)

    assert response.status_code == 200
    providers = {
        provider["type"]: provider for provider in response.json()["providers"]
    }
    for provider_type in {
        "drive",
        "onedrive",
        "dropbox",
        "box",
        "s3",
        "b2",
        "azureblob",
        "webdav",
        "sftp",
        "local",
        "custom",
    }:
        assert provider_type in providers
    assert providers["drive"]["auth_type"] == "oauth_token"
    assert providers["onedrive"]["auth_type"] == "oauth_token"
    assert providers["custom"]["type_editable"] is True
    assert any(field["name"] == "token" for field in providers["drive"]["fields"])


@pytest.mark.unit
def test_list_rclone_providers_merges_generated_rclone_backends(
    test_client: TestClient, admin_headers, monkeypatch
):
    async def fake_execute(command, *, timeout):
        assert command == ["rclone", "config", "providers"]
        return RcloneCommandResult(
            success=True,
            return_code=0,
            stdout=json.dumps(
                [
                    {
                        "Name": "pcloud",
                        "Prefix": "pcloud",
                        "Description": "Pcloud",
                        "Options": [
                            {
                                "Name": "client_id",
                                "Help": "OAuth Client Id.",
                                "Required": False,
                                "Advanced": False,
                                "Sensitive": True,
                                "Type": "string",
                            },
                            {
                                "Name": "client_secret",
                                "Help": "OAuth Client Secret.",
                                "Required": False,
                                "Advanced": False,
                                "Sensitive": True,
                                "Type": "string",
                            },
                            {
                                "Name": "token",
                                "Help": "OAuth Access Token as a JSON blob.",
                                "Required": False,
                                "Advanced": True,
                                "Sensitive": True,
                                "Type": "string",
                            },
                        ],
                    },
                    {
                        "Name": "fichier",
                        "Prefix": "fichier",
                        "Description": "1Fichier",
                        "Options": [
                            {
                                "Name": "api_key",
                                "Help": "Your API key.",
                                "Required": True,
                                "Advanced": False,
                                "Sensitive": True,
                                "Type": "string",
                            }
                        ],
                    },
                ]
            ),
            stderr="",
            command=command,
            redacted_command="rclone config providers",
        )

    monkeypatch.setattr("app.api.rclone.rclone_service.execute", fake_execute)

    response = test_client.get("/api/rclone/providers", headers=admin_headers)

    assert response.status_code == 200
    providers = {
        provider["type"]: provider for provider in response.json()["providers"]
    }
    assert providers["pcloud"]["label"] == "Pcloud"
    assert providers["pcloud"]["auth_type"] == "oauth_token"
    assert providers["pcloud"]["config_template"] == {
        "type": "pcloud",
        "token": "",
    }
    assert providers["pcloud"]["oauth_mode"] == "borg_ui"
    assert any(field["name"] == "token" for field in providers["pcloud"]["fields"])
    assert providers["fichier"]["auth_type"] == "access_key"
    assert providers["fichier"]["config_template"] == {
        "type": "fichier",
        "api_key": "",
    }


@pytest.mark.unit
def test_rclone_provider_metadata_reports_borg_ui_oauth_callbacks_without_secrets(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com/borg-ui",
    )
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )
    _store_oauth_credentials(
        test_db, "onedrive", "onedrive-client-id", "onedrive-client-secret"
    )

    response = test_client.get("/api/rclone/providers", headers=admin_headers)

    assert response.status_code == 200
    providers = {
        provider["type"]: provider for provider in response.json()["providers"]
    }
    assert providers["drive"]["oauth_mode"] == "borg_ui"
    assert providers["drive"]["oauth_configured"] is True
    assert (
        providers["drive"]["oauth_callback_url"]
        == "https://backups.example.com/borg-ui/api/rclone/oauth/callback/drive"
    )
    assert providers["onedrive"]["oauth_mode"] == "borg_ui"
    assert providers["onedrive"]["oauth_configured"] is True
    assert (
        providers["onedrive"]["oauth_callback_url"]
        == "https://backups.example.com/borg-ui/api/rclone/oauth/callback/onedrive"
    )
    assert providers["dropbox"]["oauth_mode"] == "borg_ui"
    assert providers["dropbox"]["oauth_configured"] is False
    assert (
        providers["dropbox"]["oauth_setup_key"]
        == "backend.errors.rclone.oauthProviderCredentialsRequired"
    )
    serialized = json.dumps(response.json())
    assert "google-client-id" not in serialized
    assert "google-client-secret" not in serialized
    assert "onedrive-client-id" not in serialized
    assert "onedrive-client-secret" not in serialized


@pytest.mark.unit
def test_rclone_provider_metadata_reports_generic_oauth_callbacks_without_secrets(
    test_client: TestClient, admin_headers, monkeypatch
):
    async def fake_execute(command, *, timeout):
        assert command == ["rclone", "config", "providers"]
        return RcloneCommandResult(
            success=True,
            return_code=0,
            stdout=json.dumps(
                [
                    {
                        "Name": "pcloud",
                        "Prefix": "pcloud",
                        "Description": "Pcloud",
                        "Options": [
                            {
                                "Name": "token",
                                "Help": "OAuth Access Token as a JSON blob.",
                                "Required": False,
                                "Advanced": True,
                                "Sensitive": True,
                                "Type": "string",
                            },
                        ],
                    },
                ]
            ),
            stderr="",
            command=command,
            redacted_command="rclone config providers",
        )

    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    monkeypatch.setattr("app.api.rclone.rclone_service.execute", fake_execute)

    update_response = test_client.put(
        "/api/rclone/oauth/credentials/pcloud",
        headers=admin_headers,
        json={"client_id": "pcloud-client-id", "client_secret": "pcloud-secret"},
    )
    assert update_response.status_code == 200

    response = test_client.get("/api/rclone/providers", headers=admin_headers)

    assert response.status_code == 200
    providers = {
        provider["type"]: provider for provider in response.json()["providers"]
    }
    assert providers["pcloud"]["oauth_mode"] == "borg_ui"
    assert providers["pcloud"]["oauth_configured"] is True
    assert (
        providers["pcloud"]["oauth_callback_url"]
        == "https://backups.example.com/api/rclone/oauth/callback/pcloud"
    )
    serialized = json.dumps(response.json())
    assert "pcloud-client-id" not in serialized
    assert "pcloud-secret" not in serialized


@pytest.mark.unit
def test_non_browser_oauth_providers_are_not_advertised_as_browser_oauth(
    test_client: TestClient, admin_headers, monkeypatch
):
    async def fake_execute(command, *, timeout):
        assert command == ["rclone", "config", "providers"]
        return RcloneCommandResult(
            success=True,
            return_code=0,
            stdout=json.dumps(
                [
                    {
                        "Name": "jottacloud",
                        "Prefix": "jottacloud",
                        "Description": "Jottacloud",
                        "Options": [
                            {"Name": "client_id", "Sensitive": True, "Type": "string"},
                            {
                                "Name": "client_secret",
                                "Sensitive": True,
                                "Type": "string",
                            },
                            {"Name": "token", "Sensitive": True, "Type": "string"},
                        ],
                    },
                    {
                        "Name": "mailru",
                        "Prefix": "mailru",
                        "Description": "Mail.ru Cloud",
                        "Options": [
                            {
                                "Name": "user",
                                "Required": True,
                                "Sensitive": True,
                                "Type": "string",
                            },
                            {
                                "Name": "pass",
                                "Required": True,
                                "IsPassword": True,
                                "Type": "string",
                            },
                            {"Name": "token", "Sensitive": True, "Type": "string"},
                        ],
                    },
                ]
            ),
            stderr="",
            command=command,
            redacted_command="rclone config providers",
        )

    monkeypatch.setattr("app.api.rclone.rclone_service.execute", fake_execute)

    response = test_client.get("/api/rclone/providers", headers=admin_headers)

    assert response.status_code == 200
    providers = {
        provider["type"]: provider for provider in response.json()["providers"]
    }
    assert providers["jottacloud"]["auth_type"] == "manual"
    assert providers["jottacloud"]["oauth_mode"] == "manual"
    assert providers["mailru"]["auth_type"] == "basic"
    assert providers["mailru"]["oauth_mode"] == "manual"


@pytest.mark.unit
def test_borg_ui_oauth_adapter_registry_covers_standard_callback_providers():
    from app.api import rclone as rclone_api

    standard_callback_providers = {
        "box",
        "drive",
        "dropbox",
        "gcs",
        "gphotos",
        "hidrive",
        "huaweidrive",
        "onedrive",
        "pcloud",
        "premiumizeme",
        "putio",
        "sharefile",
        "yandex",
        "zoho",
    }

    assert standard_callback_providers <= set(rclone_api.BORG_UI_OAUTH_ADAPTERS)
    assert rclone_api.RCLONE_OAUTH_PROVIDER_TYPES - set(
        rclone_api.BORG_UI_OAUTH_ADAPTERS
    ) == {"jottacloud", "mailru"}


@pytest.mark.unit
def test_rclone_oauth_credentials_are_admin_only(test_client: TestClient, auth_headers):
    get_response = test_client.get(
        "/api/rclone/oauth/credentials", headers=auth_headers
    )
    update_response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=auth_headers,
        json={"client_id": "drive-client-id", "client_secret": "drive-secret"},
    )

    assert get_response.status_code == 403
    assert update_response.status_code == 403


@pytest.mark.unit
def test_update_rclone_oauth_credentials_persists_secret_encrypted_and_redacts(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )

    response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=admin_headers,
        json={"client_id": "drive-client-id", "client_secret": "drive-secret"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "drive"
    assert body["configured"] is True
    assert body["credential_source"] == "database"
    assert body["client_id"] == "drive-client-id"
    assert body["client_secret_set"] is True
    assert (
        body["callback_url"]
        == "https://backups.example.com/api/rclone/oauth/callback/drive"
    )
    assert "drive-secret" not in json.dumps(body)

    settings_row = test_db.query(SystemSettings).first()
    assert settings_row.google_drive_oauth_client_id == "drive-client-id"
    assert settings_row.google_drive_oauth_client_secret_encrypted
    assert settings_row.google_drive_oauth_client_secret_encrypted != "drive-secret"
    assert (
        decrypt_secret(settings_row.google_drive_oauth_client_secret_encrypted)
        == "drive-secret"
    )

    list_response = test_client.get(
        "/api/rclone/oauth/credentials", headers=admin_headers
    )
    listed = {
        provider["provider"]: provider for provider in list_response.json()["providers"]
    }
    assert listed["drive"]["configured"] is True
    assert listed["drive"]["credential_source"] == "database"
    assert "drive-secret" not in json.dumps(list_response.json())

    providers_response = test_client.get("/api/rclone/providers", headers=admin_headers)
    providers = {
        provider["type"]: provider
        for provider in providers_response.json()["providers"]
    }
    assert providers["drive"]["oauth_configured"] is True
    assert providers["drive"]["oauth_credentials_source"] == "database"
    assert providers["drive"]["oauth_client_secret_set"] is True
    assert "drive-secret" not in json.dumps(providers_response.json())


@pytest.mark.unit
def test_update_rclone_oauth_credentials_persists_generic_provider_secret(
    test_client: TestClient, admin_headers, monkeypatch
):
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )

    response = test_client.put(
        "/api/rclone/oauth/credentials/dropbox",
        headers=admin_headers,
        json={"client_id": "dropbox-client-id", "client_secret": "dropbox-secret"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "dropbox"
    assert body["configured"] is True
    assert body["credential_source"] == "database"
    assert body["client_id"] == "dropbox-client-id"
    assert body["client_secret_set"] is True
    assert (
        body["callback_url"]
        == "https://backups.example.com/api/rclone/oauth/callback/dropbox"
    )
    assert "dropbox-secret" not in json.dumps(body)

    list_response = test_client.get(
        "/api/rclone/oauth/credentials", headers=admin_headers
    )
    listed = {
        provider["provider"]: provider for provider in list_response.json()["providers"]
    }
    assert listed["dropbox"]["configured"] is True
    assert listed["dropbox"]["credential_source"] == "database"
    assert "dropbox-secret" not in json.dumps(list_response.json())


@pytest.mark.unit
def test_update_rclone_oauth_credentials_clears_explicit_null_values(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )

    create_response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=admin_headers,
        json={"client_id": "drive-client-id", "client_secret": "drive-secret"},
    )
    assert create_response.status_code == 200

    response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=admin_headers,
        json={"client_id": None, "client_secret": None},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is False
    assert body["credential_source"] == "unset"
    assert body["client_id"] is None
    assert body["client_id_set"] is False
    assert body["client_secret_set"] is False

    settings_row = test_db.query(SystemSettings).first()
    assert settings_row.google_drive_oauth_client_id is None
    assert settings_row.google_drive_oauth_client_secret_encrypted is None


@pytest.mark.unit
def test_update_rclone_oauth_credentials_rejects_partial_input(
    test_client: TestClient, admin_headers
):
    response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=admin_headers,
        json={"client_id": "drive-client-id"},
    )
    assert response.status_code == 422

    response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=admin_headers,
        json={"client_secret": "drive-secret"},
    )
    assert response.status_code == 422

    response = test_client.put(
        "/api/rclone/oauth/credentials/drive",
        headers=admin_headers,
        json={"client_id": "drive-client-id", "client_secret": ""},
    )
    assert response.status_code == 422


@pytest.mark.unit
def test_borg_ui_oauth_session_requires_ui_saved_provider_credentials(
    test_client: TestClient, admin_headers, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )

    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "onedrive", "mode": "borg_ui"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "key": "backend.errors.rclone.oauthProviderCredentialsRequired"
    }
    assert not rclone_api.RCLONE_OAUTH_SESSIONS
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_start_borg_ui_oauth_session_requires_valid_public_base_url(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    monkeypatch.setattr("app.api.rclone.settings.public_base_url", None)
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive", "mode": "borg_ui"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "key": "backend.errors.rclone.oauthPublicBaseUrlRequired"
    }


@pytest.mark.unit
def test_start_borg_ui_oauth_session_returns_backend_authorize_url_not_loopback(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={
            "provider": "drive",
            "mode": "borg_ui",
            "config": {"type": "drive", "scope": "drive.readonly"},
        },
    )

    assert response.status_code == 201
    started = response.json()
    assert started["provider"] == "drive"
    assert started["status"] == "awaiting_callback"
    assert (
        started["authorization_url"]
        == f"/rclone/oauth/sessions/{started['session_id']}/authorize"
    )
    assert started["local_authorization_url"] is None
    assert started["config"] is None
    assert "google-client-id" not in json.dumps(started)
    session = rclone_api.RCLONE_OAUTH_SESSIONS[started["session_id"]]
    assert session["flow"] == "borg_ui"
    assert session["state"]
    assert (
        "accounts.google.com/o/oauth2/v2/auth" in session["provider_authorization_url"]
    )
    assert "127.0.0.1:53682" not in session["provider_authorization_url"]
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_start_standard_borg_ui_oauth_session_uses_provider_adapter_url(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_generic_oauth_credentials(
        test_db, "yandex", "yandex-client-id", "yandex-client-secret"
    )

    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "yandex", "mode": "borg_ui"},
    )

    assert response.status_code == 201
    session = rclone_api.RCLONE_OAUTH_SESSIONS[response.json()["session_id"]]
    provider_url = session["provider_authorization_url"]
    assert provider_url.startswith("https://oauth.yandex.com/authorize?")
    assert "client_id=yandex-client-id" in provider_url
    assert (
        "redirect_uri=https%3A%2F%2Fbackups.example.com%2Fapi%2Frclone%2Foauth%2Fcallback%2Fyandex"
        in provider_url
    )
    assert "127.0.0.1:53682" not in provider_url
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_borg_ui_oauth_callback_validates_state_and_exchanges_code(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    async def fake_exchange(
        provider: str, code: str, redirect_uri: str, db=None, **_kwargs
    ):
        assert provider == "drive"
        assert code == "provider-code"
        assert (
            redirect_uri
            == "https://backups.example.com/api/rclone/oauth/callback/drive"
        )
        return {
            "access_token": "real-access",
            "refresh_token": "real-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    monkeypatch.setattr(
        rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange, raising=False
    )

    start_response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive", "mode": "borg_ui"},
    )
    session_id = start_response.json()["session_id"]
    state = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["state"]

    bad_state_response = test_client.get(
        "/api/rclone/oauth/callback/drive",
        params={"state": "wrong", "code": "provider-code"},
    )

    assert bad_state_response.status_code == 400
    assert rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["status"] == "awaiting_callback"

    rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["error_detail"] = {
        "key": "backend.errors.rclone.oauthCodeExchangeFailed"
    }
    callback_response = test_client.get(
        "/api/rclone/oauth/callback/drive",
        params={"state": state, "code": "provider-code"},
    )

    assert callback_response.status_code == 200
    assert rclone_api._oauth_session_response(session_id).get("error_detail") is None
    assert "Authorization complete" in callback_response.text
    poll_response = test_client.get(
        f"/api/rclone/oauth/sessions/{session_id}",
        headers=admin_headers,
    )
    assert poll_response.status_code == 200
    polled = poll_response.json()
    assert polled["status"] == "authorized"
    assert polled["config"] == {
        "type": "drive",
        "_borg_ui_oauth_provider": "drive",
        "_borg_ui_oauth_session_id": session_id,
    }
    assert polled["token_status"]["refresh_available"] is True
    serialized = json.dumps(polled)
    assert "real-access" not in serialized
    assert "real-refresh" not in serialized
    assert "google-client-secret" not in serialized
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_sharefile_oauth_callback_stores_discovered_endpoint(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_generic_oauth_credentials(
        test_db, "sharefile", "sharefile-client-id", "sharefile-client-secret"
    )

    async def fake_exchange(
        provider: str,
        code: str,
        redirect_uri: str,
        db=None,
        *,
        callback_params=None,
    ):
        assert provider == "sharefile"
        assert code == "provider-code"
        assert (
            redirect_uri
            == "https://backups.example.com/api/rclone/oauth/callback/sharefile"
        )
        assert callback_params["subdomain"] == "acme"
        assert callback_params["apicp"] == "sharefile.com"
        return {
            "access_token": "sharefile-access",
            "refresh_token": "sharefile-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    monkeypatch.setattr(
        rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange, raising=False
    )

    start_response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "sharefile", "mode": "borg_ui"},
    )
    session_id = start_response.json()["session_id"]
    state = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["state"]

    callback_response = test_client.get(
        "/api/rclone/oauth/callback/sharefile",
        params={
            "state": state,
            "code": "provider-code",
            "subdomain": "acme",
            "apicp": "sharefile.com",
        },
    )

    assert callback_response.status_code == 200
    poll_response = test_client.get(
        f"/api/rclone/oauth/sessions/{session_id}",
        headers=admin_headers,
    )
    polled = poll_response.json()
    assert polled["status"] == "authorized"
    assert polled["config"]["endpoint"] == "https://acme.sharefile.com"
    assert polled["config"]["_borg_ui_oauth_provider"] == "sharefile"
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_zoho_oauth_callback_preserves_region_and_rclone_token_type(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_generic_oauth_credentials(
        test_db, "zoho", "zoho-client-id", "zoho-client-secret"
    )

    async def fake_exchange(
        provider: str, code: str, redirect_uri: str, db=None, **_kwargs
    ):
        assert provider == "zoho"
        assert code == "provider-code"
        return {
            "access_token": "zoho-access",
            "refresh_token": "zoho-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    monkeypatch.setattr(
        rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange, raising=False
    )

    start_response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "zoho", "mode": "borg_ui", "config": {"region": "eu"}},
    )
    session_id = start_response.json()["session_id"]
    session = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]
    assert session["provider_authorization_url"].startswith(
        "https://accounts.zoho.eu/oauth/v2/auth?"
    )
    state = session["state"]

    callback_response = test_client.get(
        "/api/rclone/oauth/callback/zoho",
        params={"state": state, "code": "provider-code"},
    )

    assert callback_response.status_code == 200
    stored_config = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["config"]
    token = json.loads(stored_config["token"])
    assert stored_config["region"] == "eu"
    assert token["token_type"] == "Zoho-oauthtoken"
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_borg_ui_oauth_callback_polling_returns_session_marker_without_tokens(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    now = datetime(2026, 5, 30, 0, 0, tzinfo=timezone.utc)
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(rclone_api, "_utc_now", lambda: now)
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    async def fake_exchange(provider: str, code: str, redirect_uri: str, db=None):
        return {
            "access_token": "real-access",
            "refresh_token": "real-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    monkeypatch.setattr(
        rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange, raising=False
    )

    start_response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive", "mode": "borg_ui"},
    )
    session_id = start_response.json()["session_id"]
    state = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["state"]

    callback_response = test_client.get(
        "/api/rclone/oauth/callback/drive",
        params={"state": state, "code": "provider-code"},
    )
    assert callback_response.status_code == 200
    assert "Return to Borg UI" in callback_response.text

    poll_response = test_client.get(
        f"/api/rclone/oauth/sessions/{session_id}",
        headers=admin_headers,
    )

    assert poll_response.status_code == 200
    polled = poll_response.json()
    serialized = json.dumps(polled)
    assert polled["status"] == "authorized"
    assert polled["config"] == {
        "type": "drive",
        "_borg_ui_oauth_provider": "drive",
        "_borg_ui_oauth_session_id": session_id,
    }
    assert polled["token_status"] == {
        "status": "valid",
        "expires_at": "2026-05-30T01:00:00Z",
        "refresh_available": True,
    }
    assert "real-access" not in serialized
    assert "real-refresh" not in serialized
    assert "google-client-secret" not in serialized
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_create_borg_ui_oauth_remote_resolves_server_side_session_marker(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    from app.api import rclone as rclone_api

    config_root = tmp_path / "rclone"
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    async def fake_exchange(provider: str, code: str, redirect_uri: str, db=None):
        return {
            "access_token": "real-access",
            "refresh_token": "real-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    monkeypatch.setattr(
        rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange, raising=False
    )

    start_response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive", "mode": "borg_ui", "config": {"scope": "drive"}},
    )
    session_id = start_response.json()["session_id"]
    state = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["state"]
    callback_response = test_client.get(
        "/api/rclone/oauth/callback/drive",
        params={"state": state, "code": "provider-code"},
    )
    assert callback_response.status_code == 200

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "gdrive-prod",
            "provider": "drive",
            "config_source": "managed",
            "redacted_config": {
                "type": "drive",
                "scope": "drive",
                "_borg_ui_oauth_provider": "drive",
                "_borg_ui_oauth_session_id": session_id,
            },
        },
    )

    assert response.status_code == 201
    created = response.json()
    serialized = json.dumps(created)
    assert created["redacted_config"]["token"] == "***"
    assert created["oauth_token"]["status"] == "valid"
    assert created["oauth_token"]["refresh_available"] is True
    assert "_borg_ui_oauth_session_id" not in serialized
    assert "real-access" not in serialized
    assert "real-refresh" not in serialized
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert (
        'token = {"access_token":"real-access","token_type":"Bearer","refresh_token":"real-refresh"'
        in config_body
    )
    assert "client_id = google-client-id" in config_body
    assert "client_secret = google-client-secret" in config_body
    assert "_borg_ui_oauth_session_id" not in config_body
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_onedrive_oauth_callback_discovers_default_drive_for_rclone_config(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url",
        "https://backups.example.com",
    )
    _store_oauth_credentials(
        test_db, "onedrive", "onedrive-client-id", "onedrive-client-secret"
    )

    async def fake_exchange(provider: str, code: str, redirect_uri: str, db=None):
        assert provider == "onedrive"
        assert code == "provider-code"
        assert (
            redirect_uri
            == "https://backups.example.com/api/rclone/oauth/callback/onedrive"
        )
        return {
            "access_token": "onedrive-access",
            "refresh_token": "onedrive-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    async def fake_default_drive(access_token: str):
        assert access_token == "onedrive-access"
        return {"id": "default-drive-id", "driveType": "business"}

    monkeypatch.setattr(
        rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange, raising=False
    )
    monkeypatch.setattr(
        rclone_api, "_fetch_onedrive_default_drive", fake_default_drive, raising=False
    )

    start_response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "onedrive", "mode": "borg_ui"},
    )
    session_id = start_response.json()["session_id"]
    state = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]["state"]

    callback_response = test_client.get(
        "/api/rclone/oauth/callback/onedrive",
        params={"state": state, "code": "provider-code"},
    )

    assert callback_response.status_code == 200
    poll_response = test_client.get(
        f"/api/rclone/oauth/sessions/{session_id}",
        headers=admin_headers,
    )
    polled = poll_response.json()
    assert polled["status"] == "authorized"
    assert polled["config"]["type"] == "onedrive"
    assert polled["config"]["drive_id"] == "default-drive-id"
    assert polled["config"]["drive_type"] == "business"
    assert polled["config"]["_borg_ui_oauth_provider"] == "onedrive"
    assert polled["config"]["_borg_ui_oauth_session_id"] == session_id
    assert polled["token_status"]["refresh_available"] is True
    serialized = json.dumps(polled)
    assert "onedrive-access" not in serialized
    assert "onedrive-refresh" not in serialized
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_create_borg_ui_oauth_remote_injects_provider_credentials_and_redacts_response(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))
    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "gdrive-prod",
            "provider": "drive",
            "config_source": "managed",
            "redacted_config": {
                "type": "drive",
                "scope": "drive",
                "token": '{"access_token":"real-access","refresh_token":"real-refresh"}',
                "_borg_ui_oauth_provider": "drive",
            },
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["redacted_config"]["token"] == "***"
    serialized = json.dumps(created)
    assert "google-client-id" not in serialized
    assert "google-client-secret" not in serialized
    assert "real-access" not in serialized
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert (
        'token = {"access_token":"real-access","refresh_token":"real-refresh"}'
        in config_body
    )
    assert "client_id = google-client-id" in config_body
    assert "client_secret = google-client-secret" in config_body
    assert "_borg_ui_oauth_provider" not in config_body


@pytest.mark.unit
def test_list_rclone_remotes_includes_oauth_token_status_without_token_json(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    from app.api import rclone as rclone_api

    config_root = tmp_path / "rclone"
    now = datetime(2026, 5, 30, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(rclone_api, "_utc_now", lambda: now)
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "gdrive-prod",
            "provider": "drive",
            "config_source": "managed",
            "redacted_config": {
                "type": "drive",
                "token": '{"access_token":"real-access","refresh_token":"real-refresh","expiry":"2026-05-30T01:00:00Z"}',
                "scope": "drive",
            },
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["oauth_token"] == {
        "status": "valid",
        "expires_at": "2026-05-30T01:00:00Z",
        "refresh_available": True,
    }

    list_response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    assert list_response.status_code == 200
    remote = list_response.json()["remotes"][0]
    assert remote["oauth_token"] == {
        "status": "valid",
        "expires_at": "2026-05-30T01:00:00Z",
        "refresh_available": True,
    }
    serialized = json.dumps(remote)
    assert "real-access" not in serialized
    assert "real-refresh" not in serialized


@pytest.mark.unit
def test_list_rclone_remotes_reports_redacted_oauth_token_status_as_unknown(
    test_client: TestClient, admin_headers, test_db, tmp_path
):
    missing_config = tmp_path / "missing-rclone.conf"
    remote = RcloneRemote(
        name="gdrive-prod",
        provider="drive",
        config_source="managed",
        config_path=str(missing_config),
        redacted_config={"type": "drive", "token": "***", "scope": "drive"},
    )
    test_db.add(remote)
    test_db.commit()

    response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    assert response.status_code == 200
    listed = response.json()["remotes"][0]
    assert listed["oauth_token"] == {
        "status": "unknown",
        "expires_at": None,
        "refresh_available": False,
    }


@pytest.mark.unit
def test_start_rclone_oauth_session_returns_authorization_url_and_token_config(
    test_client: TestClient, admin_headers, monkeypatch
):
    fake_process = FakeRcloneOAuthProcess(
        [
            b"NOTICE: If your browser doesn't open go to http://127.0.0.1:53682/auth?state=abc\n",
            b"Paste the following into your remote machine --->\n",
            b'{"access_token":"real-access","refresh_token":"real-refresh"}\n',
            b"<---End paste\n",
        ]
    )

    async def fake_start_oauth_process(provider, *, client_id=None, client_secret=None):
        assert provider == "drive"
        assert client_id is None
        assert client_secret is None
        return fake_process

    monkeypatch.setattr("app.api.rclone._start_oauth_process", fake_start_oauth_process)

    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive"},
    )

    assert response.status_code == 201
    started = response.json()
    assert started["provider"] == "drive"
    assert (
        started["authorization_url"]
        == f"/rclone/oauth/sessions/{started['session_id']}/authorize"
    )
    assert started["local_authorization_url"] == "http://127.0.0.1:53682/auth?state=abc"
    assert started["status"] in {"awaiting_callback", "authorized"}

    poll_response = test_client.get(
        f"/api/rclone/oauth/sessions/{started['session_id']}",
        headers=admin_headers,
    )

    assert poll_response.status_code == 200
    polled = poll_response.json()
    assert polled["status"] == "authorized"
    assert polled["config"] == {
        "type": "drive",
        "token": '{"access_token":"real-access","refresh_token":"real-refresh"}',
    }
    cleanup_response = test_client.delete(
        f"/api/rclone/oauth/sessions/{started['session_id']}",
        headers=admin_headers,
    )
    assert cleanup_response.status_code == 204


@pytest.mark.unit
def test_rclone_oauth_authorization_url_redirects_through_backend(
    test_client: TestClient, admin_token, monkeypatch
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    rclone_api.RCLONE_OAUTH_SESSIONS["oauth-proxy"] = {
        "provider": "drive",
        "status": "awaiting_callback",
        "authorization_url": "/rclone/oauth/sessions/oauth-proxy/authorize",
        "local_authorization_url": "http://127.0.0.1:53682/auth?state=abc",
        "config": None,
        "error": None,
        "output": [],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "ready_event": None,
        "process": None,
        "task": None,
    }

    async def fake_fetch_redirect(url: str) -> str:
        assert url == "http://127.0.0.1:53682/auth?state=abc"
        return "https://accounts.google.com/o/oauth2/v2/auth?state=abc"

    monkeypatch.setattr(
        rclone_api, "_fetch_oauth_authorization_redirect", fake_fetch_redirect
    )

    response = test_client.get(
        f"/api/rclone/oauth/sessions/oauth-proxy/authorize?token={admin_token}",
        follow_redirects=False,
    )

    assert response.status_code == 307
    assert (
        response.headers["location"]
        == "https://accounts.google.com/o/oauth2/v2/auth?state=abc"
    )
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
@pytest.mark.parametrize("session_status", ["awaiting_callback", "failed"])
def test_stale_rclone_oauth_link_is_409_not_502(
    test_client: TestClient, admin_token, monkeypatch, session_status
):
    # rclone's loopback server is gone once its authorize run ends or is
    # replaced; opening the old link again is a stale link, not a server
    # fault (dashboard 96a5391934080763, 060a753dfc7c2fbc, 8fb72b05d9fdc172).
    import httpx

    from app.api import rclone as rclone_api

    # A fresh table, restored by monkeypatch even when an assertion fails.
    monkeypatch.setattr(rclone_api, "RCLONE_OAUTH_SESSIONS", OrderedDict())
    rclone_api.RCLONE_OAUTH_SESSIONS["oauth-stale"] = {
        "provider": "onedrive",
        "status": session_status,
        "authorization_url": "/rclone/oauth/sessions/oauth-stale/authorize",
        "local_authorization_url": "http://127.0.0.1:53682/auth?state=abc",
        "config": None,
        "error": None,
        "output": [],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "ready_event": None,
        "process": None,
        "task": None,
    }

    requests = []

    class RefusingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            requests.append(url)
            raise httpx.ConnectError("All connection attempts failed")

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", RefusingClient)

    response = test_client.get(
        f"/api/rclone/oauth/sessions/oauth-stale/authorize?token={admin_token}",
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert (
        response.json()["detail"]["key"] == "backend.errors.rclone.oauthLinkUnavailable"
    )
    # An ended run is refused before any request to its loopback server.
    assert len(requests) == (1 if session_status == "awaiting_callback" else 0)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_exchange_borg_ui_oauth_code_maps_malformed_json_to_exchange_error(
    test_db,
    monkeypatch,
):
    from app.api import rclone as rclone_api

    _store_oauth_credentials(
        test_db, "drive", "google-client-id", "google-client-secret"
    )

    class MalformedJsonResponse:
        status_code = 200

        def json(self):
            raise ValueError("malformed provider response")

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, *_args, **_kwargs):
            return MalformedJsonResponse()

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", FakeAsyncClient)

    with pytest.raises(HTTPException) as exc_info:
        await rclone_api._exchange_borg_ui_oauth_code(
            "drive",
            "provider-code",
            "https://backups.example.com/api/rclone/oauth/callback/drive",
            db=test_db,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == {
        "key": "backend.errors.rclone.oauthCodeExchangeFailed"
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_exchange_borg_ui_oauth_code_uses_standard_adapter_token_url(
    test_db,
    monkeypatch,
):
    from app.api import rclone as rclone_api

    _store_generic_oauth_credentials(
        test_db, "putio", "putio-client-id", "putio-client-secret"
    )
    captured = {}

    class TokenResponse:
        status_code = 200

        def json(self):
            return {
                "access_token": "putio-access",
                "refresh_token": "putio-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
            }

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, url, *, data):
            captured["url"] = url
            captured["data"] = data
            return TokenResponse()

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", FakeAsyncClient)

    response = await rclone_api._exchange_borg_ui_oauth_code(
        "putio",
        "provider-code",
        "https://backups.example.com/api/rclone/oauth/callback/putio",
        db=test_db,
    )

    assert response["access_token"] == "putio-access"
    assert captured["url"] == "https://api.put.io/v2/oauth2/access_token"
    assert captured["data"]["client_id"] == "putio-client-id"
    assert captured["data"]["client_secret"] == "putio-client-secret"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sharefile_oauth_exchange_uses_callback_token_host(
    test_db,
    monkeypatch,
):
    from app.api import rclone as rclone_api

    _store_generic_oauth_credentials(
        test_db, "sharefile", "sharefile-client-id", "sharefile-client-secret"
    )
    captured = {}

    class TokenResponse:
        status_code = 200

        def json(self):
            return {
                "access_token": "sharefile-access",
                "refresh_token": "sharefile-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
            }

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, url, *, data):
            captured["url"] = url
            captured["data"] = data
            return TokenResponse()

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", FakeAsyncClient)

    response = await rclone_api._exchange_borg_ui_oauth_code(
        "sharefile",
        "provider-code",
        "https://backups.example.com/api/rclone/oauth/callback/sharefile",
        db=test_db,
        callback_params={"subdomain": "acme", "apicp": "sharefile.com"},
    )

    assert response["access_token"] == "sharefile-access"
    assert captured["url"] == "https://acme.sharefile.com/oauth/token"
    assert captured["data"]["redirect_uri"].endswith("/callback/sharefile")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fetch_onedrive_default_drive_maps_malformed_json_to_exchange_error(
    monkeypatch,
):
    from app.api import rclone as rclone_api

    class MalformedJsonResponse:
        status_code = 200

        def json(self):
            raise ValueError("malformed graph response")

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, *_args, **_kwargs):
            return MalformedJsonResponse()

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", FakeAsyncClient)

    with pytest.raises(HTTPException) as exc_info:
        await rclone_api._fetch_onedrive_default_drive("access-token")

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == {
        "key": "backend.errors.rclone.oauthCodeExchangeFailed"
    }


@pytest.mark.unit
def test_start_rclone_oauth_session_retires_previous_active_session(
    test_client: TestClient, admin_headers, monkeypatch
):
    from app.api import rclone as rclone_api

    old_process = FakeRcloneOAuthProcess([])
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    rclone_api.RCLONE_OAUTH_SESSIONS["old-oauth"] = {
        "provider": "drive",
        "status": "awaiting_callback",
        "authorization_url": "/rclone/oauth/sessions/old-oauth/authorize",
        "local_authorization_url": "http://127.0.0.1:53682/auth?state=old",
        "config": None,
        "error": None,
        "output": [],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "ready_event": None,
        "process": old_process,
        "task": None,
    }
    new_process = FakeRcloneOAuthProcess(
        [
            b"NOTICE: If your browser doesn't open go to http://127.0.0.1:53682/auth?state=new\n"
        ]
    )

    async def fake_start_oauth_process(provider, *, client_id=None, client_secret=None):
        return new_process

    monkeypatch.setattr("app.api.rclone._start_oauth_process", fake_start_oauth_process)

    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive"},
    )

    assert response.status_code == 201
    assert old_process.killed is True
    assert "old-oauth" not in rclone_api.RCLONE_OAUTH_SESSIONS
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_rclone_oauth_session_cleanup_prunes_expired_and_excess(monkeypatch):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    monkeypatch.setattr(rclone_api, "RCLONE_OAUTH_SESSION_TTL_SECONDS", 30)
    monkeypatch.setattr(rclone_api, "RCLONE_OAUTH_MAX_SESSIONS", 1)
    rclone_api.RCLONE_OAUTH_SESSIONS["expired"] = {
        "updated_at": now - timedelta(seconds=31),
        "task": None,
        "process": None,
    }
    rclone_api.RCLONE_OAUTH_SESSIONS["older"] = {
        "updated_at": now,
        "task": None,
        "process": None,
    }
    rclone_api.RCLONE_OAUTH_SESSIONS["newer"] = {
        "updated_at": now,
        "task": None,
        "process": None,
    }

    rclone_api._cleanup_rclone_oauth_sessions(now)

    assert list(rclone_api.RCLONE_OAUTH_SESSIONS) == ["newer"]
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
def test_rclone_oauth_output_is_capped(monkeypatch):
    from app.api import rclone as rclone_api

    monkeypatch.setattr(rclone_api, "RCLONE_OAUTH_OUTPUT_LIMIT_CHARS", 10)
    session = {"output": []}

    rclone_api._append_oauth_output(session, "first-line")
    rclone_api._append_oauth_output(session, "0123456789abcdef")

    assert "".join(session["output"]) == "6789abcdef"
    assert len("".join(session["output"])) <= 10


@pytest.mark.unit
def test_start_rclone_oauth_session_rejects_non_oauth_provider(
    test_client: TestClient, admin_headers
):
    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "s3"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "key": "backend.errors.rclone.oauthUnsupported"
    }


@pytest.mark.unit
def test_start_rclone_oauth_session_rejects_non_browser_oauth_provider(
    test_client: TestClient, admin_headers
):
    response = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "jottacloud"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "key": "backend.errors.rclone.oauthUnsupported"
    }


@pytest.mark.unit
def test_create_and_list_rclone_remote(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "app.api.rclone.settings.rclone_config_root", str(tmp_path / "rclone")
    )

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["name"] == "prod-s3"
    assert created["provider"] == "s3"
    assert created["config_path"].endswith("/rclone.conf")
    config_file = tmp_path / "rclone" / "rclone.conf"
    config_body = config_file.read_text(encoding="utf-8")
    assert "[prod-s3]" in config_body
    assert "type = s3" in config_body
    assert "provider = AWS" in config_body

    response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    assert response.status_code == 200
    assert response.json()["remotes"][0]["name"] == "prod-s3"

    duplicate = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": " prod-s3 ",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )

    assert duplicate.status_code == 409
    response = test_client.get("/api/rclone/remotes", headers=admin_headers)
    assert response.status_code == 200
    assert [remote["name"] for remote in response.json()["remotes"]] == ["prod-s3"]

    traversal = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "../../escape",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )

    assert traversal.status_code == 400
    assert (
        traversal.json()["detail"]["key"] == "backend.errors.rclone.invalidRemoteName"
    )


@pytest.mark.unit
def test_create_rclone_remote_requires_pro_plan(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    _set_plan(test_db, "community")
    monkeypatch.setattr(
        "app.api.rclone.settings.rclone_config_root", str(tmp_path / "rclone")
    )

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"]["feature"] == "rclone"


@pytest.mark.unit
def test_list_rclone_remotes_includes_repository_usage_count(
    test_client: TestClient, admin_headers, test_db
):
    used_remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    unused_remote = RcloneRemote(
        name="archive-b2", provider="b2", config_source="managed"
    )
    repositories = [
        Repository(name="Photos", path="/cache/repositories/1", encryption="none"),
        Repository(name="Documents", path="/cache/repositories/2", encryption="none"),
    ]
    test_db.add_all([used_remote, unused_remote, *repositories])
    test_db.commit()
    test_db.refresh(used_remote)
    test_db.refresh(unused_remote)
    for repository in repositories:
        test_db.refresh(repository)

    test_db.add_all(
        [
            RepositoryStorage(
                repository_id=repositories[0].id,
                backend="rclone",
                rclone_remote_id=used_remote.id,
                rclone_remote_path="borg-ui/repositories/photos",
                cache_path="/cache/repositories/1",
                sync_policy="after_success",
                sync_status="current",
            ),
            RepositoryStorage(
                repository_id=repositories[1].id,
                backend="rclone",
                rclone_remote_id=used_remote.id,
                rclone_remote_path="borg-ui/repositories/documents",
                cache_path="/cache/repositories/2",
                sync_policy="after_success",
                sync_status="pending",
            ),
        ]
    )
    test_db.commit()

    response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    assert response.status_code == 200
    remotes = {remote["name"]: remote for remote in response.json()["remotes"]}
    assert remotes["prod-s3"]["usage_count"] == 2
    assert remotes["archive-b2"]["usage_count"] == 0


@pytest.mark.unit
def test_list_rclone_remotes_includes_storage_snapshot(
    test_client: TestClient, admin_headers, test_db
):
    checked_at = datetime(2026, 6, 6, 12, 30, tzinfo=timezone.utc)
    remote = RcloneRemote(
        name="prod-s3",
        provider="s3",
        config_source="managed",
        storage_total=10 * 1024**3,
        storage_used=4 * 1024**3,
        storage_available=6 * 1024**3,
        storage_percent_used=40.0,
        last_storage_check=checked_at,
    )
    test_db.add(remote)
    test_db.commit()

    response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    assert response.status_code == 200
    listed = response.json()["remotes"][0]
    assert listed["storage"] == {
        "total": 10 * 1024**3,
        "total_formatted": "10.00 GB",
        "used": 4 * 1024**3,
        "used_formatted": "4.00 GB",
        "available": 6 * 1024**3,
        "available_formatted": "6.00 GB",
        "percent_used": 40.0,
        "last_check": "2026-06-06T12:30:00+00:00",
    }


@pytest.mark.unit
def test_create_rclone_remote_rejects_blank_provider(
    test_client: TestClient, admin_headers
):
    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "   ",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {"key": "backend.errors.rclone.invalidProvider"}


@pytest.mark.unit
def test_create_managed_rclone_remote_redacts_sensitive_config_values(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "gdrive-prod",
            "provider": "drive",
            "config_source": "managed",
            "redacted_config": {
                "type": "drive",
                "token": '{"access_token":"real-access","refresh_token":"real-refresh"}',
                "client_secret": "real-client-secret",
                "scope": "drive",
            },
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["redacted_config"]["token"] == "***"
    assert created["redacted_config"]["client_secret"] == "***"
    assert created["redacted_config"]["scope"] == "drive"
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert "real-access" in config_body
    assert "real-refresh" in config_body
    assert "real-client-secret" in config_body

    response = test_client.get("/api/rclone/remotes", headers=admin_headers)

    listed = response.json()["remotes"][0]
    assert listed["redacted_config"]["token"] == "***"
    assert listed["redacted_config"]["client_secret"] == "***"


@pytest.mark.unit
def test_update_managed_rclone_remote_preserves_redacted_existing_secrets(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))

    create_response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "gdrive-prod",
            "provider": "drive",
            "config_source": "managed",
            "redacted_config": {
                "type": "drive",
                "token": '{"access_token":"real-access","refresh_token":"real-refresh"}',
                "scope": "drive",
            },
        },
    )
    remote_id = create_response.json()["id"]

    response = test_client.put(
        f"/api/rclone/remotes/{remote_id}",
        headers=admin_headers,
        json={
            "name": "gdrive-archive",
            "provider": "drive",
            "redacted_config": {
                "type": "drive",
                "token": "***",
                "scope": "drive.readonly",
            },
        },
    )

    assert response.status_code == 200
    updated = response.json()
    assert updated["name"] == "gdrive-archive"
    assert updated["redacted_config"]["token"] == "***"
    assert updated["redacted_config"]["scope"] == "drive.readonly"
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert "[gdrive-prod]" not in config_body
    assert "[gdrive-archive]" in config_body
    assert "real-access" in config_body
    assert "real-refresh" in config_body
    assert "scope = drive.readonly" in config_body


@pytest.mark.unit
def test_update_managed_rclone_remote_does_not_write_redaction_marker_without_existing_config(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))

    create_response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "gdrive-prod",
            "provider": "drive",
            "config_source": "managed",
            "redacted_config": {
                "type": "drive",
                "token": '{"access_token":"real-access","refresh_token":"real-refresh"}',
                "scope": "drive",
            },
        },
    )
    remote_id = create_response.json()["id"]
    (config_root / "rclone.conf").unlink()

    response = test_client.put(
        f"/api/rclone/remotes/{remote_id}",
        headers=admin_headers,
        json={"name": "gdrive-archive"},
    )

    assert response.status_code == 200
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert "[gdrive-archive]" in config_body
    assert "type = drive" in config_body
    assert "scope = drive" in config_body
    assert "***" not in config_body
    assert "token =" not in config_body


@pytest.mark.unit
def test_create_managed_rclone_remote_removes_config_file_on_commit_failure(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))
    monkeypatch.setattr(
        "app.core.features.get_effective_plan_value", lambda _db, **_kwargs: "pro"
    )
    original_commit = test_db.commit
    state = {"failed": False}

    def fail_once():
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("database unavailable")
        return original_commit()

    monkeypatch.setattr(test_db, "commit", fail_once)

    response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )

    assert response.status_code == 500
    assert response.json()["detail"] == {
        "key": "backend.errors.rclone.failedToCreateRemote"
    }
    assert not (config_root / "rclone.conf").exists()


@pytest.mark.unit
def test_update_rclone_remote_renames_managed_config_section(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))

    create_response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )
    remote_id = create_response.json()["id"]

    response = test_client.put(
        f"/api/rclone/remotes/{remote_id}",
        headers=admin_headers,
        json={
            "name": "archive-b2",
            "provider": "b2",
            "redacted_config": {"type": "b2", "account": "redacted"},
        },
    )

    assert response.status_code == 200
    updated = response.json()
    assert updated["name"] == "archive-b2"
    assert updated["provider"] == "b2"
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert "[prod-s3]" not in config_body
    assert "[archive-b2]" in config_body
    assert "type = b2" in config_body
    assert "account = redacted" in config_body


@pytest.mark.unit
def test_update_rclone_remote_rejects_provider_change_without_replacement_config(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))

    create_response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )
    remote_id = create_response.json()["id"]

    response = test_client.put(
        f"/api/rclone/remotes/{remote_id}",
        headers=admin_headers,
        json={"provider": "b2"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "key": "backend.errors.rclone.updateUnsupported"
    }
    config_body = (config_root / "rclone.conf").read_text(encoding="utf-8")
    assert "[prod-s3]" in config_body
    assert "type = s3" in config_body


@pytest.mark.unit
def test_update_rclone_remote_rejects_duplicate_name(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    other = RcloneRemote(name="archive-b2", provider="b2", config_source="managed")
    test_db.add_all([remote, other])
    test_db.commit()
    test_db.refresh(remote)

    response = test_client.put(
        f"/api/rclone/remotes/{remote.id}",
        headers=admin_headers,
        json={"name": " archive-b2 "},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {"key": "backend.errors.rclone.remoteExists"}


@pytest.mark.unit
def test_delete_rclone_remote_removes_managed_config_section(
    test_client: TestClient, admin_headers, tmp_path, monkeypatch
):
    config_root = tmp_path / "rclone"
    monkeypatch.setattr("app.api.rclone.settings.rclone_config_root", str(config_root))
    create_response = test_client.post(
        "/api/rclone/remotes",
        headers=admin_headers,
        json={
            "name": "prod-s3",
            "provider": "s3",
            "config_source": "managed",
            "redacted_config": {"type": "s3", "provider": "AWS"},
        },
    )
    remote_id = create_response.json()["id"]

    response = test_client.delete(
        f"/api/rclone/remotes/{remote_id}", headers=admin_headers
    )

    assert response.status_code == 204
    response = test_client.get("/api/rclone/remotes", headers=admin_headers)
    assert response.json()["remotes"] == []
    assert not (config_root / "rclone.conf").exists()


@pytest.mark.unit
def test_delete_rclone_remote_rejects_used_remote(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="Photos", path="/cache/repositories/1", encryption="none"
    )
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    test_db.add(
        RepositoryStorage(
            repository_id=repository.id,
            backend="rclone",
            rclone_remote_id=remote.id,
            rclone_remote_path="borg-ui/photos",
            cache_path="/cache/repositories/1",
            sync_policy="after_success",
            sync_status="current",
        )
    )
    test_db.commit()

    response = test_client.delete(
        f"/api/rclone/remotes/{remote.id}", headers=admin_headers
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {"key": "backend.errors.rclone.remoteInUse"}
    assert test_db.query(RcloneRemote).filter(RcloneRemote.id == remote.id).one()


@pytest.mark.unit
def test_test_remote_updates_status(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    monkeypatch.setattr(
        "app.api.rclone.rclone_service.about",
        AsyncMock(return_value={"success": True, "stdout": "ok", "stderr": ""}),
    )

    response = test_client.post(
        f"/api/rclone/remotes/{remote.id}/test", headers=admin_headers
    )

    assert response.status_code == 200
    assert response.json()["status"] == "connected"
    test_db.refresh(remote)
    assert remote.last_test_status == "connected"


@pytest.mark.unit
def test_test_remote_updates_storage_snapshot_from_about_output(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    monkeypatch.setattr(
        "app.api.rclone.rclone_service.about",
        AsyncMock(
            return_value={
                "success": True,
                "stdout": "Total: 10 GiB\nUsed: 4 GiB\nFree: 6 GiB\n",
                "stderr": "",
            }
        ),
    )

    response = test_client.post(
        f"/api/rclone/remotes/{remote.id}/test", headers=admin_headers
    )

    assert response.status_code == 200
    storage = response.json()["remote"]["storage"]
    assert storage["total"] == 10 * 1024**3
    assert storage["used"] == 4 * 1024**3
    assert storage["available"] == 6 * 1024**3
    assert storage["total_formatted"] == "10.00 GB"
    assert storage["used_formatted"] == "4.00 GB"
    assert storage["available_formatted"] == "6.00 GB"
    assert storage["percent_used"] == 40.0
    assert storage["last_check"] is not None
    test_db.refresh(remote)
    assert remote.storage_total == 10 * 1024**3
    assert remote.storage_used == 4 * 1024**3
    assert remote.storage_available == 6 * 1024**3
    assert remote.storage_percent_used == 40.0
    assert remote.last_storage_check is not None


@pytest.mark.unit
def test_test_remote_clears_storage_snapshot_when_about_has_no_size(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(
        name="prod-s3",
        provider="s3",
        config_source="managed",
        storage_total=10 * 1024**3,
        storage_used=4 * 1024**3,
        storage_available=6 * 1024**3,
        storage_percent_used=40.0,
        last_storage_check=datetime(2026, 6, 6, 12, 30, tzinfo=timezone.utc),
    )
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    monkeypatch.setattr(
        "app.api.rclone.rclone_service.about",
        AsyncMock(
            return_value={
                "success": True,
                "stdout": "Remote does not report quota information\n",
                "stderr": "",
            }
        ),
    )

    response = test_client.post(
        f"/api/rclone/remotes/{remote.id}/test", headers=admin_headers
    )

    assert response.status_code == 200
    assert response.json()["remote"]["storage"] is None
    test_db.refresh(remote)
    assert remote.storage_total is None
    assert remote.storage_used is None
    assert remote.storage_available is None
    assert remote.storage_percent_used is None
    assert remote.last_storage_check is None


@pytest.mark.unit
def test_browse_remote_with_a_broken_remote_config_is_a_refusal(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    # rclone refused the remote's own settings (dashboard 694dc85c47e17eb9).
    remote = RcloneRemote(name="nas-smb", provider="smb", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.rclone.rclone_service.lsjson",
        AsyncMock(
            side_effect=RuntimeError(
                "CRITICAL: couldn't connect SMB: input too short when revealing "
                "password - is it obscured?"
            )
        ),
    )

    response = test_client.get(
        f"/api/rclone/remotes/{remote.id}/browse", headers=admin_headers
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["key"] == "backend.errors.rclone.browseFailed"
    assert "is it obscured" in detail["params"]["error"]


@pytest.mark.unit
def test_browse_remote_returns_redacted_entries(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    monkeypatch.setattr(
        "app.api.rclone.rclone_service.lsjson",
        AsyncMock(
            return_value=[
                {
                    "Name": "config",
                    "Path": "borg-ui/repositories/app/config",
                    "IsDir": False,
                }
            ]
        ),
    )

    response = test_client.get(
        f"/api/rclone/remotes/{remote.id}/browse",
        headers=admin_headers,
        params={"path": "borg-ui/repositories/app"},
    )

    assert response.status_code == 200
    assert response.json()["entries"][0]["name"] == "config"


@pytest.mark.unit
def test_browse_remote_returns_paths_relative_to_remote_root(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    monkeypatch.setattr(
        "app.api.rclone.rclone_service.lsjson",
        AsyncMock(
            return_value=[
                {"Name": "snapshots", "Path": "snapshots", "IsDir": True, "Size": -1},
                {"Name": "manifest.json", "Path": "manifest.json", "IsDir": False},
            ]
        ),
    )

    response = test_client.get(
        f"/api/rclone/remotes/{remote.id}/browse",
        headers=admin_headers,
        params={"path": "borg-ui"},
    )

    assert response.status_code == 200
    assert response.json()["path"] == "borg-ui"
    assert response.json()["entries"] == [
        {
            "name": "snapshots",
            "path": "borg-ui/snapshots",
            "is_dir": True,
            "size": None,
            "modified": None,
        },
        {
            "name": "manifest.json",
            "path": "borg-ui/manifest.json",
            "is_dir": False,
            "size": None,
            "modified": None,
        },
    ]


@pytest.mark.unit
def test_repository_rclone_status_endpoint(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="App",
        path="/cache/repositories/1",
        encryption="none",
        repository_type="rclone",
    )
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/cache/repositories/1",
        sync_policy="after_success",
        sync_status="pending",
    )
    test_db.add(storage)
    test_db.commit()

    response = test_client.get(
        f"/api/repositories/{repository.id}/rclone/status", headers=admin_headers
    )

    assert response.status_code == 200
    assert response.json()["rclone_target"] == "prod-s3:borg-ui/repositories/app"
    assert response.json()["sync_status"] == "pending"


@pytest.mark.unit
def test_repository_rclone_status_applies_log_save_policy_to_latest_sync_job(
    test_client: TestClient, admin_headers, test_db
):
    settings = test_db.query(SystemSettings).first()
    if settings is None:
        settings = SystemSettings()
        test_db.add(settings)
    settings.log_save_policy = "failed_only"
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="App",
        path="/cache/repositories/1",
        encryption="none",
        repository_type="rclone",
    )
    test_db.add_all([remote, repository])
    test_db.flush()
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/cache/repositories/1",
        sync_policy="after_success",
        sync_status="synced",
    )
    sync_job = seed_job_operation(
        test_db,
        "rclone_sync",
        repository_id=repository.id,
        direction="primary_to_remote",
        operation="sync",
        status="completed",
        triggered_by="manual",
        log_text="successful sync output",
    )
    test_db.add_all([storage, sync_job])
    test_db.commit()

    response = test_client.get(
        f"/api/repositories/{repository.id}/rclone/status", headers=admin_headers
    )

    assert response.status_code == 200
    assert response.json()["latest_sync_job"]["has_log"] is False


@pytest.mark.unit
def test_create_rclone_repository_rejects_client_cache_path(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "App",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_cache_path": "/tmp/client-owned-cache",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"] == "backend.errors.rclone.cachePathServerOwned"
    )


@pytest.mark.unit
def test_create_local_repository_with_cloud_mirror_preserves_primary_path_and_syncs(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    repo_path = tmp_path / "repositories" / "app"
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(side_effect=_init_repository),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    sync = AsyncMock(
        return_value=RcloneCommandResult(
            success=True,
            return_code=0,
            stdout="",
            stderr="",
            command=["rclone", "sync"],
            redacted_command="rclone sync <path> <path>",
        )
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync", sync
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Local App",
            "path": str(repo_path),
            "encryption": "none",
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert response.status_code == 200
    repository = test_db.query(Repository).filter(Repository.name == "Local App").one()
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == str(repo_path)
    assert repository.repository_type == "local"
    assert storage.cache_path == str(repo_path)
    assert storage.sync_direction == "primary_to_remote"
    assert storage.sync_status == "current"
    assert response.json()["repository"]["storage_backend"] == "local"
    assert response.json()["repository"]["rclone_storage"]["rclone_target"] == (
        "prod-s3:borg-ui/repositories/app"
    )
    assert "rclone_cache_path" not in response.json()["repository"]


@pytest.mark.unit
def test_create_local_repository_cloud_mirror_rejects_client_cache_path(
    test_client: TestClient, admin_headers, test_db, tmp_path
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Local App",
            "path": str(tmp_path / "repositories" / "app"),
            "encryption": "none",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_cache_path": "/tmp/client-owned-cache",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"] == "backend.errors.rclone.cachePathServerOwned"
    )


@pytest.mark.unit
def test_create_ssh_repository_with_cloud_mirror_uses_server_owned_mount_strategy(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    connection = SSHConnection(host="storage.example", username="borg", port=22)
    sftp_key = SSHKey(
        name="borgbase-sftp", public_key="ssh-ed25519 AAAA", private_key="x"
    )
    test_db.add_all([remote, connection, sftp_key])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(connection)
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(return_value={"success": True, "already_existed": False}),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=True,
                return_code=0,
                stdout="",
                stderr="",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )
    mount_service = AsyncMock()
    mount_service.active_mounts = {
        "mount-ssh-repo": type(
            "MountInfo", (), {"mount_point": "/tmp/sshfs_mount_9/backups/app"}
        )()
    }
    mount_service.mount_ssh_directory.return_value = (
        "/tmp/sshfs_mount_9",
        "mount-ssh-repo",
    )
    mount_service.unmount.return_value = True
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_repository_service.ssh_mount_service",
        mount_service,
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "SSH App",
            "path": "/backups/app",
            "encryption": "none",
            "storage_backend": "ssh",
            "repository_type": "ssh",
            "connection_id": connection.id,
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
            "rclone_sftp_ssh_key_id": sftp_key.id,
        },
    )

    assert response.status_code == 200
    repository = test_db.query(Repository).filter(Repository.name == "SSH App").one()
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == "ssh://borg@storage.example:22/backups/app"
    assert repository.connection_id == connection.id
    assert storage.cache_path is None
    assert storage.sync_direction == "sshfs_mount_to_remote"
    assert storage.sync_status == "current"
    assert storage.sftp_ssh_key_id == sftp_key.id
    mount_kwargs = mount_service.mount_ssh_directory.await_args.kwargs
    assert mount_kwargs["read_only"] is True
    assert mount_kwargs["ssh_key_id"] == sftp_key.id
    assert response.json()["repository"]["rclone_storage"]["sync_direction"] == (
        "sshfs_mount_to_remote"
    )
    assert "rclone_cache_path" not in response.json()["repository"]


@pytest.mark.unit
def test_create_ssh_repository_cloud_mirror_rejects_client_cache_path(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    connection = SSHConnection(host="storage.example", username="borg", port=22)
    test_db.add_all([remote, connection])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(connection)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "SSH App",
            "path": "/backups/app",
            "encryption": "none",
            "storage_backend": "ssh",
            "repository_type": "ssh",
            "connection_id": connection.id,
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_cache_path": "/tmp/client-owned-stage",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"] == "backend.errors.rclone.cachePathServerOwned"
    )


@pytest.mark.unit
def test_create_ssh_repository_cloud_mirror_requires_stored_connection(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "SSH App",
            "path": "/backups/app",
            "encryption": "none",
            "storage_backend": "ssh",
            "repository_type": "ssh",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.mirrorUnsupportedPrimary"
    )


@pytest.mark.unit
def test_create_ssh_repository_cloud_mirror_first_sync_failure_preserves_repository(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    connection = SSHConnection(host="storage.example", username="borg", port=22)
    test_db.add_all([remote, connection])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(connection)
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(return_value={"success": True, "already_existed": False}),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    mount_service = AsyncMock()
    mount_service.active_mounts = {
        "mount-ssh-repo": type(
            "MountInfo", (), {"mount_point": "/tmp/sshfs_mount_9/backups/app"}
        )()
    }
    mount_service.mount_ssh_directory.return_value = (
        "/tmp/sshfs_mount_9",
        "mount-ssh-repo",
    )
    mount_service.unmount.return_value = True
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_repository_service.ssh_mount_service",
        mount_service,
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=False,
                return_code=1,
                stdout="",
                stderr="remote unavailable",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "SSH App",
            "path": "/backups/app",
            "encryption": "none",
            "storage_backend": "ssh",
            "repository_type": "ssh",
            "connection_id": connection.id,
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
        },
    )

    assert response.status_code == 200
    repository = test_db.query(Repository).filter(Repository.name == "SSH App").one()
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == "ssh://borg@storage.example:22/backups/app"
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "remote unavailable"
    assert response.json()["repository"]["rclone_storage"]["sync_status"] == "failed"


@pytest.mark.unit
def test_create_agent_repository_with_cloud_mirror_records_agent_owned_strategy(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    agent = AgentMachine(
        name="Laptop",
        agent_id="agt_laptop_mirror",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init", "repository.rclone_sync"],
    )
    test_db.add_all([remote, agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(agent)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.api.repositories.wait_for_agent_repository_operation_job",
        AsyncMock(return_value={"status": "completed"}),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Agent Mirror App",
            "path": "/agent/repositories/app",
            "encryption": "none",
            "execution_target": "agent",
            "executor_type": "agent",
            "agent_machine_id": agent.id,
            "storage_backend": "agent_local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "manual",
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository).filter(Repository.name == "Agent Mirror App").one()
    )
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.executor_type == "agent"
    assert repository.agent_machine_id == agent.id
    assert repository.path == "/agent/repositories/app"
    assert storage.cache_path is None
    assert storage.sync_direction == "agent_to_remote"
    assert response.json()["repository"]["rclone_storage"]["sync_direction"] == (
        "agent_to_remote"
    )
    assert response.json()["repository"]["rclone_storage"]["cache_path"] is None
    assert response.json()["repository"]["agent_machine_name"] == "Laptop"
    assert response.json()["repository"]["agent_machine_status"] == "online"
    assert (
        response.json()["repository"]["rclone_storage"]["agent_machine_name"]
        == "Laptop"
    )
    assert (
        response.json()["repository"]["rclone_storage"]["agent_machine_status"]
        == "online"
    )
    assert "rclone_cache_path" not in response.json()["repository"]


@pytest.mark.unit
def test_create_agent_repository_cloud_mirror_rejects_client_cache_path(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    agent = AgentMachine(
        name="Laptop",
        agent_id="agt_laptop_cache_reject",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init", "repository.rclone_sync"],
    )
    test_db.add_all([remote, agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(agent)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Agent Mirror App",
            "path": "/agent/repositories/app",
            "encryption": "none",
            "execution_target": "agent",
            "executor_type": "agent",
            "agent_machine_id": agent.id,
            "storage_backend": "agent_local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_cache_path": "/tmp/client-owned-agent-stage",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"] == "backend.errors.rclone.cachePathServerOwned"
    )
    assert test_db.query(RepositoryStorage).count() == 0


@pytest.mark.unit
def test_create_agent_repository_cloud_mirror_requires_agent_sync_capability(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    agent = AgentMachine(
        name="Laptop",
        agent_id="agt_laptop_missing_capability",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init"],
    )
    test_db.add_all([remote, agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(agent)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Agent Mirror App",
            "path": "/agent/repositories/app",
            "encryption": "none",
            "execution_target": "agent",
            "executor_type": "agent",
            "agent_machine_id": agent.id,
            "storage_backend": "agent_local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"]["key"] == "backend.errors.agents.capabilityMissing"
    assert (
        test_db.query(Repository).filter(Repository.name == "Agent Mirror App").first()
        is None
    )
    assert test_db.query(RepositoryStorage).count() == 0


@pytest.mark.unit
def test_create_agent_repository_cloud_mirror_rejects_soft_deleted_agent(test_db):
    from app.api.repositories import _require_agent_rclone_sync_capability

    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    agent = AgentMachine(
        name="Deleted Laptop",
        agent_id="agt_deleted_laptop_mirror",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        deleted_at=datetime.utcnow(),
        capabilities=["repository.rclone_sync"],
    )
    test_db.add_all([remote, agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(agent)

    with pytest.raises(HTTPException) as exc_info:
        _require_agent_rclone_sync_capability(agent.id, test_db)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["key"] == "backend.errors.agents.agentNotQueueable"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_update_mirrored_agent_repository_requires_new_agent_sync_capability(
    admin_user, test_db, monkeypatch
):
    from app.api.repositories import RepositoryUpdate, update_repository

    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    original_agent = AgentMachine(
        name="Mirror Agent",
        agent_id="agt_mirror_capable",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init", "repository.rclone_sync"],
    )
    replacement_agent = AgentMachine(
        name="Info Agent",
        agent_id="agt_info_only",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init"],
    )
    test_db.add_all([remote, original_agent, replacement_agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(original_agent)
    test_db.refresh(replacement_agent)
    repository = Repository(
        name="Agent Mirror App",
        path="/agent/repositories/app",
        encryption="none",
        compression="lz4",
        execution_target="agent",
        executor_type="agent",
        agent_machine_id=original_agent.id,
    )
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=None,
        sync_policy="manual",
        sync_status="current",
        sync_direction="agent_to_remote",
    )
    test_db.add(storage)
    test_db.commit()
    monkeypatch.setattr(
        "app.api.repositories.mqtt_service.sync_state_with_db",
        lambda *args, **kwargs: None,
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_repository(
            repository.id,
            RepositoryUpdate(agent_machine_id=replacement_agent.id),
            admin_user,
            test_db,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["key"] == "backend.errors.agents.capabilityMissing"
    test_db.refresh(repository)
    assert repository.agent_machine_id == original_agent.id


@pytest.mark.unit
def test_create_agent_repository_cloud_mirror_first_sync_failure_preserves_repository(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(
        name="prod-s3",
        provider="s3",
        config_source="managed",
        redacted_config={"type": "s3", "provider": "AWS"},
    )
    agent = AgentMachine(
        name="Laptop",
        agent_id="agt_laptop_sync_failure",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init", "repository.rclone_sync"],
    )
    test_db.add_all([remote, agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(agent)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.api.repositories.wait_for_agent_repository_operation_job",
        AsyncMock(return_value={"status": "completed"}),
    )

    def fake_queue(db, repository, *, job_kind, operation=None, **_kwargs):
        return SimpleNamespace(id=77)

    async def fake_wait(db, agent_job_id, **_kwargs):
        raise HTTPException(
            status_code=502,
            detail={
                "key": "backend.errors.agents.repositoryOperationFailed",
                "message": "agent rclone failed",
            },
        )

    monkeypatch.setattr(
        "app.services.rclone_repository_service.queue_agent_repository_operation_job",
        fake_queue,
        raising=False,
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.wait_for_agent_repository_operation_job",
        fake_wait,
        raising=False,
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Agent Mirror App",
            "path": "/agent/repositories/app",
            "encryption": "none",
            "execution_target": "agent",
            "executor_type": "agent",
            "agent_machine_id": agent.id,
            "storage_backend": "agent_local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository).filter(Repository.name == "Agent Mirror App").one()
    )
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == "/agent/repositories/app"
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "agent rclone failed"
    assert response.json()["repository"]["rclone_storage"]["sync_status"] == "failed"


@pytest.mark.unit
def test_update_agent_repository_cloud_mirror_preflight_failure_rolls_back_storage(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    agent = AgentMachine(
        name="Laptop",
        agent_id="agt_laptop_update_rollback",
        token_hash=get_password_hash("borgui_agent_secret"),
        token_prefix="borgui_agent_secret"[:20],
        status="online",
        capabilities=["repository.init", "repository.rclone_sync"],
    )
    test_db.add_all([remote, agent])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(agent)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.api.repositories.wait_for_agent_repository_operation_job",
        AsyncMock(return_value={"status": "completed"}),
    )

    create_response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Agent Mirror App",
            "path": "/agent/repositories/app",
            "encryption": "none",
            "execution_target": "agent",
            "executor_type": "agent",
            "agent_machine_id": agent.id,
            "storage_backend": "agent_local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/old",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "manual",
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert create_response.status_code == 200
    repository = (
        test_db.query(Repository).filter(Repository.name == "Agent Mirror App").one()
    )
    test_db.refresh(repository)
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    storage.sync_status = "current"
    test_db.commit()
    test_db.refresh(storage)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(side_effect=TimeoutError("remote timed out")),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "name": "Agent Mirror App",
            "path": "/agent/repositories/app",
            "compression": "lz4",
            "execution_target": "agent",
            "executor_type": "agent",
            "agent_machine_id": agent.id,
            "storage_backend": "agent_local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/new",
            "rclone_remote_path_verified": False,
            "rclone_sync_policy": "after_success",
            "rclone_extra_flags": [],
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.remotePathPreflightFailed"
    )
    test_db.refresh(repository)
    test_db.refresh(storage)
    assert repository.path == "/agent/repositories/app"
    assert repository.agent_machine_id == agent.id
    assert storage.rclone_remote_path == "borg-ui/repositories/old"
    assert storage.cache_path is None
    assert storage.sync_direction == "agent_to_remote"
    assert storage.sync_policy == "manual"
    assert storage.sync_status == "current"
    assert storage.extra_flags == ["--fast-list"]


@pytest.mark.unit
def test_create_local_repository_cloud_mirror_blocks_unverified_non_empty_target(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[{"Name": "existing", "IsDir": True}]),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Local App",
            "path": str(tmp_path / "repositories" / "app"),
            "encryption": "none",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "manual",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.remotePathNotVerified"
    )
    assert (
        test_db.query(Repository).filter(Repository.name == "Local App").first() is None
    )


@pytest.mark.unit
def test_create_local_repository_cloud_mirror_first_sync_failure_preserves_repository(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    repo_path = tmp_path / "repositories" / "app"
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(side_effect=_init_repository),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=False,
                return_code=1,
                stdout="",
                stderr="remote unavailable",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Local App",
            "path": str(repo_path),
            "encryption": "none",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
        },
    )

    assert response.status_code == 200
    repository = test_db.query(Repository).filter(Repository.name == "Local App").one()
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == str(repo_path)
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "remote unavailable"
    assert response.json()["repository"]["rclone_storage"]["sync_status"] == "failed"


@pytest.mark.unit
def test_create_local_repository_cloud_mirror_scheduled_policy_returns_next_run(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    repo_path = tmp_path / "repositories" / "scheduled-app"
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(return_value={"success": True, "already_existed": False}),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Scheduled Mirror App",
            "path": str(repo_path),
            "encryption": "none",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/scheduled-app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "scheduled",
            "rclone_sync_cron_expression": "0 */6 * * *",
            "rclone_sync_timezone": "UTC",
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository)
        .filter(Repository.name == "Scheduled Mirror App")
        .one()
    )
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    payload = response.json()["repository"]["rclone_storage"]
    assert storage.sync_policy == "scheduled"
    assert storage.sync_cron_expression == "0 */6 * * *"
    assert storage.sync_timezone == "UTC"
    assert storage.next_scheduled_sync_at is not None
    assert payload["sync_cron_expression"] == "0 */6 * * *"
    assert payload["sync_timezone"] == "UTC"
    assert payload["next_scheduled_sync_at"] is not None


@pytest.mark.unit
def test_create_scheduled_cloud_mirror_requires_cron_expression(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(return_value={"success": True, "already_existed": False}),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Missing Cron Mirror",
            "path": str(tmp_path / "repositories" / "missing-cron"),
            "encryption": "none",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/missing-cron",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "scheduled",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"] == "backend.errors.rclone.scheduleCronRequired"
    )
    assert (
        test_db.query(Repository)
        .filter(Repository.name == "Missing Cron Mirror")
        .first()
        is None
    )


@pytest.mark.unit
def test_import_local_repository_with_cloud_mirror_preserves_primary_path_and_syncs(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    repo_path = tmp_path / "repositories" / "imported"
    repo_path.mkdir(parents=True)
    (repo_path / "config").write_text("[repository]\nversion = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        "app.api.repositories.verify_existing_repository",
        AsyncMock(
            return_value={
                "success": True,
                "info": {"encryption": {"mode": "none"}},
            }
        ),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=True,
                return_code=0,
                stdout="",
                stderr="",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )

    response = test_client.post(
        "/api/repositories/import",
        headers=admin_headers,
        json={
            "name": "Imported Local App",
            "path": str(repo_path),
            "encryption": "none",
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/imported",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository).filter(Repository.name == "Imported Local App").one()
    )
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == str(repo_path)
    assert repository.repository_type == "local"
    assert storage.cache_path == str(repo_path)
    assert storage.sync_direction == "primary_to_remote"
    assert storage.sync_status == "current"
    assert response.json()["repository"]["storage_backend"] == "local"
    assert response.json()["repository"]["rclone_storage"]["rclone_target"] == (
        "prod-s3:borg-ui/repositories/imported"
    )


@pytest.mark.unit
def test_create_rclone_repository_derives_cache_path_and_syncs(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    cache_root = tmp_path / "cache"
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root", str(cache_root)
    )
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(side_effect=_init_repository),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=True,
                return_code=0,
                stdout="",
                stderr="",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "App",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "after_success",
            "upload_ratelimit_kib": 3072,
        },
    )

    assert response.status_code == 200
    repository = test_db.query(Repository).filter(Repository.name == "App").one()
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == str(cache_root / "repositories" / str(repository.id))
    assert storage.cache_path == repository.path
    assert storage.rclone_remote_path == "borg-ui/repositories/app"
    assert storage.sync_status == "current"
    assert response.json()["repository"]["rclone_storage"]["rclone_target"] == (
        "prod-s3:borg-ui/repositories/app"
    )
    assert response.json()["repository"]["upload_ratelimit_kib"] == 3072


@pytest.mark.unit
def test_create_direct_borg2_rclone_repository_uses_url_without_storage_row(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    _enable_borg_v2(test_db)
    init_mock = AsyncMock(return_value={"success": True, "already_existed": False})
    sync_mock = AsyncMock()
    v2_create_mock = AsyncMock(
        return_value={"success": True, "stdout": "", "stderr": ""}
    )
    monkeypatch.setattr("app.api.repositories.initialize_borg_repository", init_mock)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.sync_repository", sync_mock
    )
    monkeypatch.setattr("app.api.v2.repositories._rcreate", v2_create_mock)
    mqtt_reasons = []
    monkeypatch.setattr(
        "app.api.repositories.mqtt_service.sync_state_with_db",
        lambda _db, *, reason: mqtt_reasons.append(reason),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Direct Borg2 Cloud Repo",
            "path": "rclone:prod-s3:borg-ui/direct",
            "borg_version": 2,
            "encryption": "authenticated",
            "passphrase": "secret",
            "storage_backend": "rclone_direct",
            "upload_ratelimit_kib": 4096,
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository)
        .filter(Repository.name == "Direct Borg2 Cloud Repo")
        .one()
    )
    assert repository.path == "rclone:prod-s3:borg-ui/direct"
    assert repository.repository_type == "rclone"
    assert repository.borg_version == 2
    assert (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .first()
        is None
    )
    assert response.json()["repository"]["storage_backend"] == "rclone_direct"
    assert response.json()["repository"]["upload_ratelimit_kib"] == 4096
    init_mock.assert_awaited_once()
    assert init_mock.await_args.kwargs["borg_version"] == 2
    sync_mock.assert_not_awaited()
    v2_create_mock.assert_not_awaited()
    assert mqtt_reasons == ["repository creation"]


@pytest.mark.unit
def test_create_direct_rclone_repository_rejects_legacy_slash_url(
    test_client: TestClient, admin_headers, test_db
):
    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Invalid Direct Borg2 Cloud Repo",
            "path": "rclone://prod-s3/borg-ui/direct",
            "borg_version": 2,
            "encryption": "none",
            "storage_backend": "rclone_direct",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.rclone.directInvalidUrl"


@pytest.mark.unit
def test_create_direct_rclone_repository_rejects_empty_remote_path(
    test_client: TestClient, admin_headers, test_db
):
    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "Invalid Direct Borg2 Cloud Repo",
            "path": "rclone:prod-s3:",
            "borg_version": 2,
            "encryption": "none",
            "storage_backend": "rclone_direct",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.rclone.directInvalidUrl"


@pytest.mark.unit
def test_import_direct_borg2_rclone_repository_verifies_url_without_hydrate(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    _enable_borg_v2(test_db)
    verify_mock = AsyncMock(
        return_value={"success": True, "info": {"encryption": {"mode": "none"}}}
    )
    hydrate_mock = AsyncMock(return_value={"sync_status": "current"})
    v2_info_mock = AsyncMock(
        return_value={"success": True, "stdout": '{"repository": {"id": "abc"}}'}
    )
    monkeypatch.setattr("app.api.repositories.verify_existing_repository", verify_mock)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.hydrate_repository",
        hydrate_mock,
    )
    monkeypatch.setattr("app.api.v2.repositories._rinfo", v2_info_mock)
    mqtt_reasons = []
    monkeypatch.setattr(
        "app.api.repositories.mqtt_service.sync_state_with_db",
        lambda _db, *, reason: mqtt_reasons.append(reason),
    )

    response = test_client.post(
        "/api/repositories/import",
        headers=admin_headers,
        json={
            "name": "Imported Direct Borg2 Cloud Repo",
            "path": "rclone:prod-s3:borg-ui/imported",
            "borg_version": 2,
            "encryption": "none",
            "storage_backend": "rclone_direct",
            "upload_ratelimit_kib": 5120,
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository)
        .filter(Repository.name == "Imported Direct Borg2 Cloud Repo")
        .one()
    )
    assert repository.path == "rclone:prod-s3:borg-ui/imported"
    assert repository.repository_type == "rclone"
    assert repository.borg_version == 2
    assert (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .first()
        is None
    )
    assert response.json()["repository"]["storage_backend"] == "rclone_direct"
    assert response.json()["repository"]["upload_ratelimit_kib"] == 5120
    verify_mock.assert_awaited_once()
    assert verify_mock.await_args.kwargs["borg_version"] == 2
    hydrate_mock.assert_not_awaited()
    v2_info_mock.assert_not_awaited()
    assert mqtt_reasons == ["repository import"]


@pytest.mark.unit
def test_import_direct_borg2_rclone_repository_persists_keyfile_before_verify(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    _enable_borg_v2(test_db)
    repo_path = "rclone:prod-s3:borg-ui/keyfile-import"
    keyfile_content = "BORG_KEY test-keyfile"
    monkeypatch.setenv("HOME", str(tmp_path))

    async def verify_repository(**kwargs):
        from app.api.repositories import _borg_keyfile_name

        keyfile_path = (
            tmp_path / ".config" / "borg" / "keys" / _borg_keyfile_name(repo_path)
        )
        assert kwargs["path"] == repo_path
        assert keyfile_path.read_text() == keyfile_content
        assert keyfile_path.stat().st_mode & 0o777 == 0o600
        return {
            "success": True,
            "info": {"encryption": {"mode": "keyfile-aes-ocb"}},
        }

    monkeypatch.setattr(
        "app.api.repositories.verify_existing_repository", verify_repository
    )
    monkeypatch.setattr(
        "app.api.repositories.mqtt_service.sync_state_with_db",
        lambda *args, **kwargs: None,
    )

    response = test_client.post(
        "/api/repositories/import",
        headers=admin_headers,
        json={
            "name": "Imported Direct Keyfile Repo",
            "path": repo_path,
            "borg_version": 2,
            "encryption": "keyfile-aes-ocb",
            "passphrase": "secret",
            "keyfile_content": keyfile_content,
            "storage_backend": "rclone_direct",
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository)
        .filter(Repository.name == "Imported Direct Keyfile Repo")
        .one()
    )
    assert repository.has_keyfile is True
    assert response.json()["repository"]["storage_backend"] == "rclone_direct"


@pytest.mark.unit
def test_get_direct_borg2_rclone_repository_reports_direct_storage_backend(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    repository = Repository(
        name="Direct Repo Detail",
        path="rclone:prod-s3:borg-ui/direct-detail",
        encryption="none",
        compression="lz4",
        repository_type="rclone",
        execution_target="local",
        executor_type="server",
        borg_version=2,
    )
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.api.repositories.get_repository_stats",
        AsyncMock(return_value={"total_size": 0, "archive_count": 0}),
    )

    response = test_client.get(
        f"/api/repositories/{repository.id}", headers=admin_headers
    )

    assert response.status_code == 200
    payload = response.json()["repository"]
    assert payload["repository_type"] == "rclone"
    assert payload["storage_backend"] == "rclone_direct"
    assert "rclone_storage" not in payload


@pytest.mark.unit
@pytest.mark.parametrize(
    ("payload_overrides", "expected_key"),
    [
        (
            {"borg_version": 1},
            "backend.errors.rclone.directBorg2Required",
        ),
        (
            {"path": "/tmp/not-a-rclone-url"},
            "backend.errors.rclone.directInvalidUrl",
        ),
        (
            {
                "cloud_mirror_enabled": True,
                "rclone_remote_id": 1,
                "rclone_remote_path": "borg-ui/mirror",
            },
            "backend.errors.rclone.directIncompatiblePayload",
        ),
        (
            {"rclone_sync_policy": "manual"},
            "backend.errors.rclone.directIncompatiblePayload",
        ),
        (
            {"connection_id": 1},
            "backend.errors.rclone.directIncompatiblePayload",
        ),
        (
            {
                "executor_type": "agent",
                "execution_target": "agent",
                "agent_machine_id": 1,
            },
            "backend.errors.rclone.directIncompatiblePayload",
        ),
    ],
)
def test_direct_borg2_rclone_repository_validates_incompatible_create_payloads(
    test_client: TestClient,
    admin_headers,
    test_db,
    payload_overrides,
    expected_key,
):
    _enable_borg_v2(test_db)
    if payload_overrides.get("rclone_remote_id"):
        test_db.add(RcloneRemote(id=1, name="prod-s3", provider="s3"))
    if payload_overrides.get("connection_id"):
        test_db.add(SSHKey(id=1, name="direct-rclone-key"))
        test_db.add(
            SSHConnection(
                id=1,
                host="server.example.com",
                username="borg",
                port=22,
                ssh_key_id=1,
            )
        )
    test_db.commit()

    payload = {
        "name": "Invalid Direct Borg2 Cloud Repo",
        "path": "rclone:prod-s3:borg-ui/direct",
        "borg_version": 2,
        "encryption": "none",
        "storage_backend": "rclone_direct",
    }
    payload.update(payload_overrides)

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json=payload,
    )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == expected_key


@pytest.mark.unit
def test_update_normal_repository_rejects_switching_to_direct_rclone_mode(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    repository = Repository(
        name="Normal Repo",
        path="/backups/normal",
        encryption="none",
        compression="lz4",
        repository_type="local",
        borg_version=2,
    )
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.api.repositories.BorgRouter.verify_repository",
        AsyncMock(return_value={"success": True}),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "path": "rclone:prod-s3:borg-ui/direct",
            "storage_backend": "rclone_direct",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.rclone.updateUnsupported"


@pytest.mark.unit
def test_update_direct_borg2_rclone_repository_accepts_noop_form_fields(
    test_client: TestClient, admin_headers, test_db
):
    repository = Repository(
        name="Direct Repo",
        path="rclone:prod-s3:borg-ui/direct",
        encryption="none",
        compression="lz4",
        repository_type="rclone",
        execution_target="local",
        executor_type="server",
        borg_version=2,
    )
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "name": "Direct Repo Renamed",
            "path": "rclone:prod-s3:borg-ui/direct",
            "storage_backend": "rclone_direct",
            "execution_target": "local",
            "executor_type": "server",
            "agent_machine_id": None,
            "connection_id": None,
            "cloud_mirror_enabled": False,
            "rclone_remote_id": None,
            "rclone_remote_path": None,
            "rclone_remote_path_verified": False,
            "rclone_sync_policy": "after_success",
            "rclone_extra_flags": [],
            "rclone_cache_path": None,
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    assert repository.name == "Direct Repo Renamed"
    assert repository.path == "rclone:prod-s3:borg-ui/direct"
    assert repository.repository_type == "rclone"
    assert repository.connection_id is None
    assert repository.agent_machine_id is None
    assert (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .first()
        is None
    )


@pytest.mark.unit
def test_update_direct_borg2_rclone_repository_rejects_mirror_fields(
    test_client: TestClient, admin_headers, test_db
):
    repository = Repository(
        name="Direct Repo",
        path="rclone:prod-s3:borg-ui/direct",
        encryption="none",
        compression="lz4",
        repository_type="rclone",
        execution_target="local",
        executor_type="server",
        borg_version=2,
    )
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "storage_backend": "rclone_direct",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": 1,
            "rclone_remote_path": "borg-ui/mirror",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.directIncompatiblePayload"
    )


@pytest.mark.unit
def test_create_rclone_repository_requires_pro_plan(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    _set_plan(test_db, "community")
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root",
        str(tmp_path / "cache"),
    )
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(return_value={"success": True, "already_existed": False}),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "App",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "manual",
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"]["feature"] == "rclone"
    assert test_db.query(Repository).filter(Repository.name == "App").first() is None


@pytest.mark.unit
def test_create_rclone_repository_persists_sync_failure_state(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root",
        str(tmp_path / "cache"),
    )
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(side_effect=_init_repository),
    )
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=False,
                return_code=1,
                stdout="",
                stderr="remote unavailable",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "App",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "after_success",
        },
    )

    assert response.status_code == 200
    repository = test_db.query(Repository).filter(Repository.name == "App").one()
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert storage.sync_status == "failed"
    assert storage.last_sync_error == "remote unavailable"


@pytest.mark.unit
def test_create_rclone_repository_unexpected_init_failure_does_not_persist_record(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root",
        str(tmp_path / "cache"),
    )
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(side_effect=RuntimeError("borg init crashed")),
    )

    response = test_client.post(
        "/api/repositories/",
        headers=admin_headers,
        json={
            "name": "App",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "manual",
        },
    )

    assert response.status_code == 500
    assert test_db.query(Repository).filter(Repository.name == "App").first() is None


@pytest.mark.unit
@pytest.mark.parametrize("endpoint", ["/api/repositories/", "/api/repositories/import"])
def test_rclone_repository_rejects_borg2_payload(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch, endpoint
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root",
        str(tmp_path / "cache"),
    )
    monkeypatch.setattr(
        "app.api.repositories.initialize_borg_repository",
        AsyncMock(return_value={"success": True, "already_existed": False}),
    )
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.hydrate_repository",
        AsyncMock(return_value={"sync_status": "current"}),
    )
    monkeypatch.setattr(
        "app.api.repositories.verify_existing_repository",
        AsyncMock(
            return_value={
                "success": True,
                "info": {"encryption": {"mode": "none"}},
            }
        ),
    )

    response = test_client.post(
        endpoint,
        headers=admin_headers,
        json={
            "name": "Borg2 Cloud Repo",
            "path": "/client/ignored",
            "borg_version": 2,
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "manual",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.rclone.borgV2Unsupported"


@pytest.mark.unit
@pytest.mark.parametrize(
    "reason,status",
    [
        ("unexpected Borg verification failure", 500),
        ("Permission denied", 422),
        ("There is already something at /cache/repo.", 409),
        ("passphrase supplied in BORG_PASSPHRASE is incorrect.", 400),
        ("not a valid repository", 400),
    ],
)
def test_import_rclone_repository_verify_failure_removes_repository_record(
    test_client: TestClient,
    admin_headers,
    test_db,
    tmp_path,
    monkeypatch,
    reason,
    status,
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root",
        str(tmp_path / "cache"),
    )
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.hydrate_repository",
        AsyncMock(return_value={"sync_status": "current"}),
    )
    monkeypatch.setattr(
        "app.api.repositories.verify_existing_repository",
        AsyncMock(return_value={"success": False, "error": reason}),
    )

    response = test_client.post(
        "/api/repositories/import",
        headers=admin_headers,
        json={
            "name": "Imported Cloud Repo",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/imported",
            "rclone_sync_policy": "manual",
            "upload_ratelimit_kib": 6144,
        },
    )

    assert response.status_code == status
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.repo.failedToVerifyRepository"
    )
    assert response.json()["detail"]["params"]["error"] == reason
    assert (
        test_db.query(Repository)
        .filter(Repository.name == "Imported Cloud Repo")
        .first()
        is None
    )
    assert test_db.query(RepositoryStorage).count() == 0


@pytest.mark.unit
def test_import_rclone_repository_flushes_storage_before_hydrate(
    test_client: TestClient, admin_headers, test_db, tmp_path, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    test_db.add(remote)
    test_db.commit()
    test_db.refresh(remote)
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.cache_root",
        str(tmp_path / "cache"),
    )

    async def hydrate_with_storage_lookup(db, repository):
        storage = (
            db.query(RepositoryStorage)
            .filter(RepositoryStorage.repository_id == repository.id)
            .first()
        )
        assert storage is not None
        return {"sync_status": "current"}

    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.hydrate_repository",
        hydrate_with_storage_lookup,
    )
    monkeypatch.setattr(
        "app.api.repositories.verify_existing_repository",
        AsyncMock(
            return_value={
                "success": True,
                "info": {"encryption": {"mode": "none"}},
            }
        ),
    )

    response = test_client.post(
        "/api/repositories/import",
        headers=admin_headers,
        json={
            "name": "Imported Cloud Repo",
            "path": "/client/ignored",
            "encryption": "none",
            "storage_backend": "rclone",
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/imported",
            "rclone_sync_policy": "manual",
            "upload_ratelimit_kib": 6144,
        },
    )

    assert response.status_code == 200
    repository = (
        test_db.query(Repository).filter(Repository.name == "Imported Cloud Repo").one()
    )
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert storage.cache_path == str(
        tmp_path / "cache" / "repositories" / str(repository.id)
    )
    assert response.json()["repository"]["upload_ratelimit_kib"] == 6144


@pytest.mark.unit
def test_update_rclone_repository_storage_fields(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    old_remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    new_remote = RcloneRemote(name="archive-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/cache/repositories/1", encryption="none")
    test_db.add_all([old_remote, new_remote, repository])
    test_db.commit()
    test_db.refresh(old_remote)
    test_db.refresh(new_remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=old_remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/cache/repositories/1",
        sync_policy="after_success",
        sync_status="current",
        extra_flags=[],
    )
    test_db.add(storage)
    test_db.commit()
    lsjson = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson", lsjson
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "rclone_remote_id": new_remote.id,
            "rclone_remote_path": "borg-ui/repositories/archive",
            "rclone_sync_policy": "manual",
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert response.status_code == 200
    lsjson.assert_awaited_once_with(
        "archive-s3:borg-ui/repositories/archive", timeout=60
    )
    test_db.refresh(storage)
    assert storage.rclone_remote_id == new_remote.id
    assert storage.rclone_remote_path == "borg-ui/repositories/archive"
    assert storage.sync_policy == "manual"
    assert storage.extra_flags == ["--fast-list"]


@pytest.mark.unit
def test_update_cached_rclone_repository_rolls_back_unsupported_storage_conversion(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="Cached Rclone Repo",
        path="/cache/repositories/1",
        encryption="none",
        compression="lz4",
        repository_type="rclone",
        borg_version=1,
    )
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/cache/repositories/1",
        sync_policy="manual",
        sync_status="current",
        extra_flags=["--fast-list"],
    )
    test_db.add(storage)
    test_db.commit()

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "name": "Should Roll Back",
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app-renamed",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.rclone.updateUnsupported"
    test_db.refresh(repository)
    test_db.refresh(storage)
    assert repository.name == "Cached Rclone Repo"
    assert repository.repository_type == "rclone"
    assert storage.rclone_remote_id == remote.id
    assert storage.rclone_remote_path == "borg-ui/repositories/app"
    assert storage.sync_policy == "manual"
    assert storage.extra_flags == ["--fast-list"]


@pytest.mark.unit
def test_update_cached_rclone_repository_preserves_primary_mode_with_edit_payload(
    test_client: TestClient, admin_headers, test_db
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="Cached Rclone Repo",
        path="/cache/repositories/1",
        encryption="none",
        compression="lz4",
        repository_type="rclone",
        borg_version=1,
        executor_type="server",
        execution_target="local",
    )
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/cache/repositories/1",
        sync_policy="after_success",
        sync_status="current",
        extra_flags=[],
    )
    test_db.add(storage)
    test_db.commit()

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "name": "Cached Rclone Repo Updated",
            "path": "/cache/repositories/1",
            "storage_backend": "rclone",
            "cloud_mirror_enabled": True,
            "connection_id": None,
            "executor_type": "server",
            "execution_target": "local",
            "agent_machine_id": None,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/archive",
            "rclone_remote_path_verified": False,
            "rclone_sync_policy": "manual",
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    test_db.refresh(storage)
    assert repository.name == "Cached Rclone Repo Updated"
    assert repository.repository_type == "rclone"
    assert repository.path == "/cache/repositories/1"
    assert repository.connection_id is None
    assert repository.executor_type == "server"
    assert repository.execution_target == "local"
    assert repository.agent_machine_id is None
    assert storage.rclone_remote_id == remote.id
    assert storage.rclone_remote_path == "borg-ui/repositories/archive"
    assert storage.sync_policy == "manual"
    assert storage.extra_flags == ["--fast-list"]
    assert storage.cache_path == "/cache/repositories/1"
    assert storage.sync_direction != "primary_to_remote"


@pytest.mark.unit
def test_update_local_repository_ignores_disabled_rclone_defaults_from_edit_payload(
    test_client: TestClient, admin_headers, test_db
):
    repository = Repository(
        name="Local Repo",
        path="/repositories/local",
        encryption="none",
        compression="lz4",
        repository_type="local",
        borg_version=1,
        executor_type="server",
        execution_target="local",
    )
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "name": "Local Repo Updated",
            "path": "/repositories/local",
            "storage_backend": "local",
            "cloud_mirror_enabled": False,
            "rclone_remote_id": None,
            "rclone_remote_path": None,
            "rclone_remote_path_verified": False,
            "rclone_sync_policy": "after_success",
            "rclone_sync_cron_expression": None,
            "rclone_sync_timezone": None,
            "rclone_extra_flags": [],
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .first()
    )
    assert repository.name == "Local Repo Updated"
    assert repository.repository_type == "local"
    assert storage is None


@pytest.mark.unit
def test_community_can_disable_cloud_mirror_with_default_edit_payload(
    test_client: TestClient, admin_headers, test_db
):
    _set_plan(test_db, "community")
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="Local Repo",
        path="/repositories/local",
        encryption="none",
        compression="lz4",
        repository_type="local",
        borg_version=1,
        executor_type="server",
        execution_target="local",
    )
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/local",
        cache_path="/repositories/local",
        sync_policy="after_success",
        sync_status="current",
        extra_flags=[],
    )
    test_db.add(storage)
    test_db.commit()

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "name": "Local Repo Updated",
            "path": "/repositories/local",
            "storage_backend": "local",
            "cloud_mirror_enabled": False,
            "rclone_remote_id": None,
            "rclone_remote_path": None,
            "rclone_remote_path_verified": False,
            "rclone_sync_policy": "after_success",
            "rclone_sync_cron_expression": None,
            "rclone_sync_timezone": None,
            "rclone_extra_flags": [],
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .first()
    )
    assert repository.name == "Local Repo Updated"
    assert storage is None


@pytest.mark.unit
def test_update_local_repository_enables_cloud_mirror_with_default_policy(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert repository.path == "/repositories/app"
    assert repository.repository_type == "local"
    assert storage.cache_path == "/repositories/app"
    assert storage.sync_direction == "primary_to_remote"
    assert storage.rclone_remote_id == remote.id
    assert storage.rclone_remote_path == "borg-ui/repositories/app"
    assert storage.sync_policy == "after_success"
    assert storage.extra_flags == ["--fast-list"]


@pytest.mark.unit
def test_update_local_repository_cloud_mirror_default_policy_queues_initial_sync_job_without_awaiting_sync(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    sync_repository = AsyncMock(
        side_effect=AssertionError("repository save must not await rclone sync")
    )
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.sync_repository",
        sync_repository,
    )
    scheduled_tasks = []

    def fake_create_task(coro):
        scheduled_tasks.append(coro)
        if hasattr(coro, "close"):
            coro.close()
        return SimpleNamespace(add_done_callback=lambda callback: None)

    monkeypatch.setattr("app.api.repositories.asyncio.create_task", fake_create_task)

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
            "rclone_extra_flags": ["--fast-list"],
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    from app.database.models import Operation, OperationRcloneDetails

    operation = (
        test_db.query(Operation)
        .filter(
            Operation.kind == "rclone_sync",
            Operation.repository_id == repository.id,
        )
        .one()
    )
    details = test_db.get(OperationRcloneDetails, operation.id)
    assert repository.path == "/repositories/app"
    assert storage.sync_policy == "after_success"
    assert storage.sync_status == "pending"
    # Created queued; the app fixture runs a live OperationRunner, so it may
    # already have been dispatched by the time this assertion runs.
    assert operation.status in ("queued", "running")
    assert operation.trigger == "import"
    assert details.operation == "sync"
    assert details.direction == storage.sync_direction
    # Phase 6: the route only enqueues, which `sync_repository` never being
    # awaited proves. `scheduled_tasks` is no longer a signal: patching
    # asyncio.create_task catches the live runner's own dispatch too.
    sync_repository.assert_not_awaited()


@pytest.mark.unit
def test_update_local_repository_cloud_mirror_queue_failure_still_returns_saved_config(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )

    def raise_queue_error(db, repository):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(
        "app.api.repositories._queue_initial_cloud_mirror_sync",
        raise_queue_error,
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "after_success",
        },
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert storage.sync_policy == "after_success"
    assert storage.rclone_remote_id == remote.id


@pytest.mark.unit
@pytest.mark.parametrize("sync_policy", ["manual", "scheduled"])
def test_update_local_repository_cloud_mirror_manual_or_scheduled_policy_does_not_queue_initial_sync(
    test_client: TestClient, admin_headers, test_db, monkeypatch, sync_policy
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )
    sync_repository = AsyncMock(
        side_effect=AssertionError("manual and scheduled saves must not sync")
    )
    monkeypatch.setattr(
        "app.api.repositories.rclone_repository_service.sync_repository",
        sync_repository,
    )
    scheduled_tasks = []

    def fake_create_task(coro):
        scheduled_tasks.append(coro)
        if hasattr(coro, "close"):
            coro.close()
        return SimpleNamespace(add_done_callback=lambda callback: None)

    monkeypatch.setattr("app.api.repositories.asyncio.create_task", fake_create_task)
    payload = {
        "storage_backend": "local",
        "cloud_mirror_enabled": True,
        "rclone_remote_id": remote.id,
        "rclone_remote_path": "borg-ui/repositories/app",
        "rclone_remote_path_verified": True,
        "rclone_sync_policy": sync_policy,
    }
    if sync_policy == "scheduled":
        payload.update(
            {
                "rclone_sync_cron_expression": "0 */6 * * *",
                "rclone_sync_timezone": "UTC",
            }
        )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json=payload,
    )

    assert response.status_code == 200
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert storage.sync_policy == sync_policy
    assert scheduled_tasks == []
    sync_repository.assert_not_awaited()


@pytest.mark.unit
def test_resume_pending_initial_cloud_mirror_sync_operations_requeues_stale_runs(
    test_db, monkeypatch
):
    """Phase 6: an interrupted initial sync is requeued, not failed. Spec 7.6
    would fail it, which is right for a Borg command holding a lock and wrong
    for a mirror sync, which is itself a reconciliation."""
    from app.api import repositories as repositories_api
    from app.database.models import Operation
    from app.services.operations.details import rclone_details

    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        sync_policy="after_success",
        sync_status="syncing",
    )
    operation = Operation(
        repository_id=repository.id,
        kind="rclone_sync",
        category="mirror",
        status="running",
        trigger="import",
        priority=0,
        run_id="run-initial",
        started_at=datetime.now(timezone.utc),
    )
    test_db.add_all([storage, operation])
    test_db.commit()
    details = rclone_details(test_db, operation)
    details.operation = "sync"
    details.direction = "primary_to_remote"
    details.error_text = "previous process exited"
    test_db.commit()

    resumed = repositories_api.resume_pending_initial_cloud_mirror_sync_operations()

    test_db.expire_all()
    assert resumed == 1
    assert operation.status == "queued"
    assert operation.started_at is None
    assert operation.completed_at is None
    assert details.error_text is None
    assert storage.sync_status == "pending"


@pytest.mark.unit
def test_resume_leaves_a_manual_mirror_sync_alone(test_db):
    """Only the initial sync (trigger `import`) is resumed; a manual or
    scheduled run that was interrupted is the runner's business."""
    from app.api import repositories as repositories_api
    from app.database.models import Operation

    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add(repository)
    test_db.commit()
    test_db.refresh(repository)
    operation = Operation(
        repository_id=repository.id,
        kind="rclone_sync",
        category="mirror",
        status="running",
        trigger="manual",
        priority=0,
        run_id="run-manual",
    )
    test_db.add(operation)
    test_db.commit()

    assert repositories_api.resume_pending_initial_cloud_mirror_sync_operations() == 0
    test_db.expire_all()
    assert operation.status == "running"


@pytest.mark.unit
def test_update_local_repository_cloud_mirror_adds_scheduled_policy(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "scheduled",
            "rclone_sync_cron_expression": "*/30 * * * *",
            "rclone_sync_timezone": "UTC",
        },
    )

    assert response.status_code == 200
    storage = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert storage.sync_policy == "scheduled"
    assert storage.sync_cron_expression == "*/30 * * * *"
    assert storage.sync_timezone == "UTC"
    assert storage.next_scheduled_sync_at is not None


@pytest.mark.unit
def test_manual_rclone_sync_records_job_without_clearing_schedule(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    next_run = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=2)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/repositories/app",
        sync_policy="scheduled",
        sync_status="pending",
        sync_direction="primary_to_remote",
        sync_cron_expression="0 */6 * * *",
        sync_timezone="UTC",
        next_scheduled_sync_at=next_run,
    )
    test_db.add(storage)
    test_db.commit()
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.sync",
        AsyncMock(
            return_value=RcloneCommandResult(
                success=True,
                return_code=0,
                stdout="manual sync completed",
                stderr="",
                command=["rclone", "sync"],
                redacted_command="rclone sync <path> <path>",
            )
        ),
    )

    response = test_client.post(
        f"/api/repositories/{repository.id}/rclone/sync",
        headers=admin_headers,
    )

    assert response.status_code == 200
    test_db.refresh(storage)
    from app.database.models import Operation
    from app.services.operations.rclone_facade import RcloneSyncFacade

    sync_job = RcloneSyncFacade(
        test_db,
        test_db.query(Operation)
        .filter(
            Operation.kind == "rclone_sync",
            Operation.repository_id == repository.id,
            Operation.trigger == "manual",
        )
        .one(),
    )
    assert response.json()["sync_status"] == "current"
    assert storage.next_scheduled_sync_at == next_run
    assert sync_job.triggered_by == "manual"
    assert sync_job.status == "completed"
    assert sync_job.log_text == "manual sync completed"


@pytest.mark.unit
def test_update_local_repository_cloud_mirror_preflight_failure_uses_error_key(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(name="App", path="/repositories/app", encryption="none")
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(side_effect=TimeoutError("rclone timed out")),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "storage_backend": "local",
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote.id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_remote_path_verified": True,
            "rclone_sync_policy": "manual",
        },
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.remotePathPreflightFailed"
    )
    assert test_db.query(RepositoryStorage).count() == 0


@pytest.mark.unit
def test_update_mirrored_local_repository_path_updates_cloud_mirror_source(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="App",
        path="/repositories/app",
        encryption="none",
        repository_type="local",
    )
    test_db.add_all([remote, repository])
    test_db.commit()
    test_db.refresh(remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/repositories/app",
        sync_policy="manual",
        sync_status="current",
        sync_direction="primary_to_remote",
    )
    test_db.add(storage)
    test_db.commit()
    monkeypatch.setattr(
        "app.api.repositories.BorgRouter.verify_repository",
        AsyncMock(return_value={"success": True}),
    )
    monkeypatch.setattr(
        "app.api.repositories.mqtt_service.sync_state_with_db",
        lambda *args, **kwargs: None,
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={"path": "/repositories/app-new"},
    )

    assert response.status_code == 200
    test_db.refresh(repository)
    test_db.refresh(storage)
    assert repository.path == "/repositories/app-new"
    assert storage.cache_path == "/repositories/app-new"


@pytest.mark.unit
def test_update_cloud_mirror_remote_change_blocks_unverified_non_empty_target(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    old_remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    new_remote = RcloneRemote(name="archive-s3", provider="s3", config_source="managed")
    repository = Repository(
        name="App",
        path="/repositories/app",
        encryption="none",
        repository_type="local",
    )
    test_db.add_all([old_remote, new_remote, repository])
    test_db.commit()
    test_db.refresh(old_remote)
    test_db.refresh(new_remote)
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=old_remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path="/repositories/app",
        sync_policy="manual",
        sync_status="current",
        sync_direction="primary_to_remote",
    )
    test_db.add(storage)
    test_db.commit()
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[{"Name": "existing", "IsDir": True}]),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={"rclone_remote_id": new_remote.id},
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.remotePathNotVerified"
    )
    test_db.refresh(storage)
    assert storage.rclone_remote_id == old_remote.id


def _ssh_repository_with_mirror(test_db):
    remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    connection = SSHConnection(host="storage.example", username="borg", port=22)
    sftp_key = SSHKey(
        name="borgbase-sftp", public_key="ssh-ed25519 AAAA", private_key="x"
    )
    test_db.add_all([remote, connection, sftp_key])
    test_db.commit()
    repository = Repository(
        name="SSH App",
        path="ssh://borg@storage.example:22/backups/app",
        encryption="none",
        repository_type="ssh",
        connection_id=connection.id,
        execution_target="ssh",
        executor_type="server",
    )
    test_db.add(repository)
    test_db.commit()
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=None,
        sync_policy="manual",
        sync_status="current",
        sync_direction="sshfs_mount_to_remote",
    )
    test_db.add(storage)
    test_db.commit()
    return repository, storage, sftp_key


@pytest.mark.unit
def test_update_ssh_cloud_mirror_sets_and_clears_sftp_key(
    test_client: TestClient, admin_headers, test_db
):
    repository, storage, sftp_key = _ssh_repository_with_mirror(test_db)

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={"rclone_sftp_ssh_key_id": sftp_key.id},
    )

    assert response.status_code == 200, response.json()
    test_db.refresh(storage)
    assert storage.sftp_ssh_key_id == sftp_key.id

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={"rclone_sftp_ssh_key_id": None},
    )

    assert response.status_code == 200, response.json()
    test_db.refresh(storage)
    assert storage.sftp_ssh_key_id is None


@pytest.mark.unit
def test_update_switching_mirror_source_to_ssh_keeps_sftp_key(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    monkeypatch.setattr(
        "app.api.repositories.BorgRouter.verify_repository",
        AsyncMock(return_value={"success": True}),
    )
    repository, storage, sftp_key = _ssh_repository_with_mirror(test_db)
    connection_id = repository.connection_id
    repository.connection_id = None
    repository.path = "/backups/app"
    repository.repository_type = "local"
    repository.execution_target = "local"
    storage.cache_path = "/backups/app"
    storage.sync_direction = "primary_to_remote"
    test_db.commit()

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "connection_id": connection_id,
            "rclone_sftp_ssh_key_id": sftp_key.id,
        },
    )

    assert response.status_code == 200, response.json()
    test_db.refresh(storage)
    assert storage.sync_direction == "sshfs_mount_to_remote"
    assert storage.sftp_ssh_key_id == sftp_key.id


@pytest.mark.unit
def test_update_ssh_cloud_mirror_rejects_unknown_sftp_key(
    test_client: TestClient, admin_headers, test_db
):
    repository, storage, _sftp_key = _ssh_repository_with_mirror(test_db)

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={"rclone_sftp_ssh_key_id": 9999},
    )

    assert response.status_code == 404
    test_db.refresh(storage)
    assert storage.sftp_ssh_key_id is None


@pytest.mark.unit
def test_update_enabling_ssh_cloud_mirror_stores_sftp_key(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    repository, storage, sftp_key = _ssh_repository_with_mirror(test_db)
    remote_id = storage.rclone_remote_id
    test_db.delete(storage)
    test_db.commit()
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[]),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={
            "cloud_mirror_enabled": True,
            "rclone_remote_id": remote_id,
            "rclone_remote_path": "borg-ui/repositories/app",
            "rclone_sync_policy": "manual",
            "rclone_sftp_ssh_key_id": sftp_key.id,
        },
    )

    assert response.status_code == 200, response.json()
    created = (
        test_db.query(RepositoryStorage)
        .filter(RepositoryStorage.repository_id == repository.id)
        .one()
    )
    assert created.sync_direction == "sshfs_mount_to_remote"
    assert created.sftp_ssh_key_id == sftp_key.id


@pytest.mark.unit
def test_sftp_key_is_shared_by_repositories_and_deleting_it_clears_all(
    test_client: TestClient, admin_headers, test_db
):
    repository, storage, sftp_key = _ssh_repository_with_mirror(test_db)
    second = Repository(
        name="SSH App 2",
        path="ssh://borg@storage.example:22/backups/app2",
        encryption="none",
        repository_type="ssh",
        connection_id=repository.connection_id,
        execution_target="ssh",
        executor_type="server",
    )
    test_db.add(second)
    test_db.commit()
    second_storage = RepositoryStorage(
        repository_id=second.id,
        backend="rclone",
        rclone_remote_id=storage.rclone_remote_id,
        rclone_remote_path="borg-ui/repositories/app2",
        sync_policy="manual",
        sync_status="current",
        sync_direction="sshfs_mount_to_remote",
    )
    test_db.add(second_storage)
    test_db.commit()

    for repo in (repository, second):
        response = test_client.put(
            f"/api/repositories/{repo.id}",
            headers=admin_headers,
            json={"rclone_sftp_ssh_key_id": sftp_key.id},
        )
        assert response.status_code == 200, response.json()

    keys = test_client.get("/api/ssh-keys", headers=admin_headers).json()["ssh_keys"]
    assert {k["id"]: k["sftp_repository_count"] for k in keys}[sftp_key.id] == 2

    response = test_client.delete(f"/api/ssh-keys/{sftp_key.id}", headers=admin_headers)

    assert response.status_code == 200, response.json()
    test_db.refresh(storage)
    test_db.refresh(second_storage)
    assert storage.sftp_ssh_key_id is None
    assert second_storage.sftp_ssh_key_id is None


@pytest.mark.unit
def test_delete_ssh_key_clears_cloud_mirror_sftp_key(
    test_client: TestClient, admin_headers, test_db
):
    _repository, storage, sftp_key = _ssh_repository_with_mirror(test_db)
    storage.sftp_ssh_key_id = sftp_key.id
    test_db.commit()

    response = test_client.delete(f"/api/ssh-keys/{sftp_key.id}", headers=admin_headers)

    assert response.status_code == 200, response.json()
    test_db.refresh(storage)
    assert storage.sftp_ssh_key_id is None


@pytest.mark.unit
def test_update_ssh_cloud_mirror_remote_change_rolls_back_on_preflight_failure(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    old_remote = RcloneRemote(name="prod-s3", provider="s3", config_source="managed")
    new_remote = RcloneRemote(name="archive-s3", provider="s3", config_source="managed")
    connection = SSHConnection(host="storage.example", username="borg", port=22)
    repository = Repository(
        name="SSH App",
        path="ssh://borg@storage.example:22/backups/app",
        encryption="none",
        repository_type="ssh",
        connection_id=1,
        execution_target="ssh",
        executor_type="server",
    )
    test_db.add_all([old_remote, new_remote, connection, repository])
    test_db.commit()
    test_db.refresh(old_remote)
    test_db.refresh(new_remote)
    test_db.refresh(connection)
    repository.connection_id = connection.id
    test_db.commit()
    test_db.refresh(repository)
    storage = RepositoryStorage(
        repository_id=repository.id,
        backend="rclone",
        rclone_remote_id=old_remote.id,
        rclone_remote_path="borg-ui/repositories/app",
        cache_path=None,
        sync_policy="manual",
        sync_status="current",
        sync_direction="sshfs_mount_to_remote",
    )
    test_db.add(storage)
    test_db.commit()
    monkeypatch.setattr(
        "app.services.rclone_repository_service.rclone_service.lsjson",
        AsyncMock(return_value=[{"Name": "existing", "IsDir": True}]),
    )

    response = test_client.put(
        f"/api/repositories/{repository.id}",
        headers=admin_headers,
        json={"rclone_remote_id": new_remote.id},
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.rclone.remotePathNotVerified"
    )
    test_db.refresh(storage)
    assert storage.rclone_remote_id == old_remote.id
    assert storage.rclone_remote_path == "borg-ui/repositories/app"
    assert storage.cache_path is None
    assert storage.sync_direction == "sshfs_mount_to_remote"


@pytest.mark.unit
@pytest.mark.parametrize(
    "stderr,expired",
    [
        ('oauth2: "invalid_grant" "Token has been expired or revoked."', True),
        ("couldn't fetch token: invalid_grant: maybe token expired?", True),
        ('provider response: {"error": "invalid_grant"}', True),
        ("directory /invalid_grant: directory not found", False),
        ("permission denied opening /invalid_grant/file.txt", False),
        ("provider description mentions invalid_grant but error is unknown", False),
        ("invalid_grantish provider failure", False),
        ("network timeout", False),
        ("permission denied", False),
    ],
)
def test_browse_remote_authorization_recovery_from_command_result(
    test_client, admin_headers, test_db, monkeypatch, tmp_path, stderr, expired
):
    from app.api import rclone as rclone_api

    config_file = tmp_path / "rclone.conf"
    saved_config = '[cloud]\ntype = drive\ntoken = {"refresh_token":"saved-refresh"}\n'
    config_file.write_text(saved_config)
    remote = RcloneRemote(
        name="cloud",
        provider="drive",
        config_source="managed",
        config_path=str(config_file),
    )
    test_db.add(remote)
    test_db.commit()
    original_config = remote.config_source
    monkeypatch.setattr(
        rclone_api.rclone_service,
        "execute",
        AsyncMock(
            return_value=RcloneCommandResult(
                False, 1, "", stderr, ["rclone", "lsjson"], "rclone lsjson"
            )
        ),
    )
    if expired:
        response = test_client.get(
            f"/api/rclone/remotes/{remote.id}/browse", headers=admin_headers
        )
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "key": "backend.errors.rclone.authorizationRequired"
        }
    else:
        # Any other refusal is rclone's reason, for the user, not a 500.
        response = test_client.get(
            f"/api/rclone/remotes/{remote.id}/browse", headers=admin_headers
        )
        assert response.status_code == 422
        assert response.json()["detail"]["key"] == "backend.errors.rclone.browseFailed"
        assert stderr in response.json()["detail"]["params"]["error"]
    test_db.refresh(remote)
    assert remote.config_source == original_config
    assert config_file.read_text() == saved_config


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,expected",
    [
        (
            {
                "error": "invalid_grant",
                "error_description": "secret-code",
                "access_token": "secret-token",
                "client_secret": "secret-client",
            },
            "invalid_grant",
        ),
        ({"error": "invalid_client"}, "invalid_client"),
        ({"error": "secret-unknown", "error_description": "invalid_grant"}, None),
        ({"error": ["invalid_grant"]}, None),
        (["invalid_grant"], None),
        (None, None),
    ],
)
async def test_oauth_exchange_error_exposes_only_safe_diagnostics(
    test_db, monkeypatch, body, expected
):
    from app.api import rclone as rclone_api

    _store_oauth_credentials(test_db, "drive", "client-id", "secret-client")

    class Response:
        status_code = 400
        headers = {"Authorization": "secret-header"}

        def json(self):
            if body is None:
                raise ValueError("secret-malformed")
            return body

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", Client)
    with pytest.raises(HTTPException) as error:
        await rclone_api._exchange_borg_ui_oauth_code(
            "drive", "secret-code", "https://example.com/callback", test_db
        )
    params = {"http_status": 400}
    if expected:
        params["provider_error"] = expected
    assert error.value.status_code == 502
    key = (
        "oauthCodeExchangeRejected" if expected else "oauthCodeExchangeRejectedUnknown"
    )
    assert error.value.detail == {
        "key": f"backend.errors.rclone.{key}",
        "params": params,
    }
    assert "secret" not in str(error.value.detail)


@pytest.mark.unit
@pytest.mark.parametrize(
    "diagnostics,session_message",
    [
        (
            {"http_status": 400, "provider_error": "invalid_grant"},
            "HTTP 400: invalid_grant",
        ),
        (
            {"http_status": 401, "provider_error": "invalid_client"},
            "HTTP 401: invalid_client",
        ),
        (
            {"http_status": "secret-code", "provider_error": "secret-token"},
            "Authorization failed.",
        ),
    ],
)
def test_oauth_callback_exchange_failure_is_safe_and_retryable(
    test_client,
    admin_headers,
    test_db,
    monkeypatch,
    tmp_path,
    diagnostics,
    session_message,
):
    from app.api import rclone as rclone_api

    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        rclone_api.settings, "public_base_url", "https://backups.example.com"
    )
    _store_oauth_credentials(test_db, "drive", "client-id", "secret-client")
    config_file = tmp_path / "rclone.conf"
    saved_config = (
        '[existing-cloud]\ntype = drive\ntoken = {"refresh_token":"saved-refresh"}\n'
    )
    config_file.write_text(saved_config)
    remote = RcloneRemote(
        name="existing-cloud",
        provider="drive",
        config_source="managed",
        config_path=str(config_file),
    )
    test_db.add(remote)
    test_db.commit()

    async def failed_exchange(*args, **kwargs):
        raise HTTPException(
            status_code=502,
            detail={
                "key": "backend.errors.rclone.oauthCodeExchangeRejected",
                "params": diagnostics,
            },
        )

    monkeypatch.setattr(rclone_api, "_exchange_borg_ui_oauth_code", failed_exchange)
    started = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive", "mode": "borg_ui"},
    ).json()
    session = rclone_api.RCLONE_OAUTH_SESSIONS[started["session_id"]]
    response = test_client.get(
        "/api/rclone/oauth/callback/drive",
        params={"state": session["state"], "code": "secret-code"},
    )
    assert response.status_code == 502
    polled = test_client.get(
        f"/api/rclone/oauth/sessions/{started['session_id']}", headers=admin_headers
    ).json()
    assert polled["status"] == "failed"
    assert "again" in polled["error"]
    assert session_message in polled["error"]
    if type(diagnostics.get("http_status")) is int:
        assert polled["error_detail"] == {
            "key": "backend.errors.rclone.oauthCodeExchangeRejected",
            "params": diagnostics,
        }
    else:
        assert polled["error_detail"] == {
            "key": "backend.errors.rclone.oauthCodeExchangeFailed"
        }

    assert "secret" not in str(polled)
    assert polled["config"] is None
    test_db.refresh(remote)
    assert remote.config_source == "managed"
    assert config_file.read_text() == saved_config
    assert (
        decrypt_secret(
            test_db.query(SystemSettings)
            .first()
            .google_drive_oauth_client_secret_encrypted
        )
        == "secret-client"
    )
    retried = test_client.post(
        "/api/rclone/oauth/sessions",
        headers=admin_headers,
        json={"provider": "drive", "mode": "borg_ui"},
    )
    assert retried.status_code == 201
    assert retried.json()["status"] == "awaiting_callback"
    assert retried.json().get("error_detail") is None
    assert retried.json()["session_id"] != started["session_id"]
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", ["connect", "timeout"])
async def test_oauth_exchange_transport_error_has_no_trusted_provider_diagnostics(
    test_db, monkeypatch, failure_type
):
    from app.api import rclone as rclone_api

    _store_oauth_credentials(test_db, "drive", "client-id", "secret-client")

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            failure = (
                rclone_api.httpx.ConnectError
                if failure_type == "connect"
                else rclone_api.httpx.ReadTimeout
            )
            raise failure("invalid_grant secret-client secret-code secret-token")

    monkeypatch.setattr(rclone_api.httpx, "AsyncClient", Client)
    with pytest.raises(HTTPException) as error:
        await rclone_api._exchange_borg_ui_oauth_code(
            "drive", "secret-code", "https://example.com/callback", test_db
        )
    assert error.value.status_code == 502
    assert error.value.detail == {
        "key": "backend.errors.rclone.oauthCodeExchangeFailed"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "detail,expected",
    [
        (
            {"key": ["secret-key"], "params": {}},
            {"key": "backend.errors.rclone.oauthCodeExchangeFailed"},
        ),
        (
            {"key": {"secret-key": "secret"}, "params": {}},
            {"key": "backend.errors.rclone.oauthCodeExchangeFailed"},
        ),
        (
            {
                "key": "backend.errors.rclone.oauthCodeExchangeRejected",
                "params": {
                    "http_status": 400,
                    "provider_error": "invalid_grant",
                    "error_description": "secret-description",
                    "access_token": "secret-token",
                },
            },
            {
                "key": "backend.errors.rclone.oauthCodeExchangeRejected",
                "params": {"http_status": 400, "provider_error": "invalid_grant"},
            },
        ),
        (
            {
                "key": "backend.errors.rclone.oauthCodeExchangeRejected",
                "params": {"http_status": 400, "provider_error": "secret-reason"},
            },
            {
                "key": "backend.errors.rclone.oauthCodeExchangeRejectedUnknown",
                "params": {"http_status": 400},
            },
        ),
        (
            {
                "key": "secret-key",
                "params": {"http_status": "secret-status", "body": "secret-body"},
            },
            {"key": "backend.errors.rclone.oauthCodeExchangeFailed"},
        ),
    ],
)
def test_oauth_session_error_detail_serialization_is_allowlisted(detail, expected):
    from app.api import rclone as rclone_api

    session_id = "safe-detail-test"
    rclone_api.RCLONE_OAUTH_SESSIONS[session_id] = {
        "provider": "drive",
        "status": "failed",
        "flow": "rclone_loopback",
        "error": "Safe legacy fallback",
        "error_detail": detail,
        "config": None,
    }
    try:
        response = rclone_api._oauth_session_response(session_id)
        assert response["error_detail"] == expected
        assert "secret" not in str(response)
    finally:
        rclone_api.RCLONE_OAUTH_SESSIONS.pop(session_id, None)
