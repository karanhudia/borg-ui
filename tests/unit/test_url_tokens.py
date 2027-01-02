"""URL tokens: what the browser puts into a URL instead of the access token."""

from datetime import datetime, timedelta

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.security import (
    URL_TOKEN_EXPIRE_SECONDS,
    create_access_token,
    create_url_token,
    decode_url_token,
    url_token_remote_authorization,
)
from app.utils.redaction import redact_secrets
from tests.utils.operations import seed_job_operation


def _issue(test_client: TestClient, headers: dict, **kwargs) -> str:
    response = test_client.post("/api/auth/url-token", headers=headers, **kwargs)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["expires_in"] == URL_TOKEN_EXPIRE_SECONDS
    return body["token"]


def _expired_url_token(username: str) -> str:
    return jwt.encode(
        {
            "sub": username,
            "purpose": "url",
            "exp": datetime.utcnow() - timedelta(seconds=5),
        },
        settings.secret_key,
        algorithm=settings.algorithm,
    )


def _failed_job(test_db):
    job = seed_job_operation(
        test_db,
        "backup",
        repository="/test/repo",
        status="failed",
        started_at=datetime.now(),
        completed_at=datetime.now(),
        logs="line 1\nline 2",
    )
    test_db.commit()
    test_db.refresh(job)
    return job


def _stub_event_generator(monkeypatch):
    async def fake_event_generator(user_id: str):
        yield 'data: {"type": "hello"}\n\n'

    monkeypatch.setattr("app.api.events.event_generator", fake_event_generator)


@pytest.mark.unit
def test_the_endpoint_issues_a_short_lived_token_for_the_caller(
    test_client: TestClient, admin_headers, admin_user
):
    token = _issue(test_client, admin_headers)

    payload = decode_url_token(token)
    assert payload["sub"] == admin_user.username
    assert payload["purpose"] == "url"
    assert "remote_auth" not in payload
    # PyJWT checks `exp` against the real clock: valid now, not after its
    # lifetime (the leeway moves "now" back by more than that).
    with pytest.raises(jwt.ExpiredSignatureError):
        jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.algorithm],
            leeway=-(URL_TOKEN_EXPIRE_SECONDS + 5),
        )


@pytest.mark.unit
def test_the_endpoint_needs_a_header_login(test_client: TestClient, admin_token):
    assert test_client.post("/api/auth/url-token").status_code == 401
    # Neither an access token nor a URL token in the query mints one.
    assert (
        test_client.post(f"/api/auth/url-token?token={admin_token}").status_code == 401
    )
    url_token = create_url_token("admin")
    assert test_client.post(f"/api/auth/url-token?token={url_token}").status_code == 401


@pytest.mark.unit
def test_a_url_token_is_no_login_for_other_routes(
    test_client: TestClient, admin_headers
):
    token = _issue(test_client, admin_headers)
    as_header = {"X-Borg-Authorization": f"Bearer {token}"}

    assert test_client.get("/api/auth/me", headers=as_header).status_code == 401
    assert test_client.get(f"/api/auth/me?token={token}").status_code == 401
    assert test_client.post("/api/auth/url-token", headers=as_header).status_code == 401
    assert test_client.post("/api/auth/refresh", headers=as_header).status_code == 401


@pytest.mark.unit
def test_a_download_accepts_a_url_token_in_the_query(
    test_client: TestClient, admin_headers, test_db
):
    job = _failed_job(test_db)
    token = _issue(test_client, admin_headers)

    response = test_client.get(
        f"/api/activity/backup/{job.id}/logs/download?token={token}"
    )

    assert response.status_code == 200
    assert "line 1" in response.text


@pytest.mark.unit
def test_a_download_refuses_an_expired_url_token(
    test_client: TestClient, admin_user, test_db
):
    job = _failed_job(test_db)

    response = test_client.get(
        f"/api/activity/backup/{job.id}/logs/download"
        f"?token={_expired_url_token(admin_user.username)}"
    )

    assert response.status_code == 401


@pytest.mark.unit
def test_a_download_refuses_a_url_token_in_the_header(
    test_client: TestClient, admin_headers, test_db
):
    job = _failed_job(test_db)
    token = _issue(test_client, admin_headers)

    response = test_client.get(
        f"/api/activity/backup/{job.id}/logs/download",
        headers={"X-Borg-Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401


def _login(test_client: TestClient) -> dict:
    response = test_client.post(
        "/api/auth/login",
        data={"username": "admin", "password": "admin123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200, response.text
    return {"X-Borg-Authorization": f"Bearer {response.json()['access_token']}"}


def _statuses(test_client: TestClient, job, url_token: str) -> tuple[int, int]:
    """What the download and the event stream answer to a URL token."""
    return (
        test_client.get(
            f"/api/activity/backup/{job.id}/logs/download?token={url_token}"
        ).status_code,
        test_client.get(f"/api/events/stream?token={url_token}").status_code,
    )


@pytest.mark.unit
def test_a_url_token_ends_with_its_login_session(
    test_client: TestClient, admin_user, test_db, monkeypatch
):
    _stub_event_generator(monkeypatch)
    job = _failed_job(test_db)
    first, second = _login(test_client), _login(test_client)
    first_url, second_url = _issue(test_client, first), _issue(test_client, second)
    assert _statuses(test_client, job, first_url) == (200, 200)

    assert test_client.post("/api/auth/logout", headers=first).status_code == 200

    assert _statuses(test_client, job, first_url) == (401, 401)
    assert _statuses(test_client, job, second_url) == (200, 200)


@pytest.mark.unit
def test_a_password_change_ends_the_url_tokens_of_the_other_sessions(
    test_client: TestClient, admin_user, test_db, monkeypatch
):
    _stub_event_generator(monkeypatch)
    job = _failed_job(test_db)
    mine, other = _login(test_client), _login(test_client)
    my_url, other_url = _issue(test_client, mine), _issue(test_client, other)
    # From an access token without a session, as issued before login sessions.
    legacy = create_access_token(data={"sub": admin_user.username})
    legacy_url = _issue(test_client, {"X-Borg-Authorization": f"Bearer {legacy}"})
    assert _statuses(test_client, job, legacy_url) == (200, 200)

    response = test_client.post(
        "/api/auth/change-password",
        headers=mine,
        json={"current_password": "admin123", "new_password": "admin1234567"},
    )
    assert response.status_code == 200

    assert _statuses(test_client, job, my_url) == (200, 200)
    assert _statuses(test_client, job, other_url) == (401, 401)
    assert _statuses(test_client, job, legacy_url) == (401, 401)


@pytest.mark.unit
def test_a_personal_token_cannot_mint_a_url_token(
    test_client: TestClient, admin_headers
):
    created = test_client.post(
        "/api/settings/tokens", json={"name": "url-test"}, headers=admin_headers
    )
    assert created.status_code == 201

    response = test_client.post(
        "/api/auth/url-token",
        headers={"X-Borg-Authorization": f"Bearer {created.json()['token']}"},
    )

    assert response.status_code == 403


@pytest.mark.unit
def test_an_access_token_in_the_query_still_works_and_is_reported(
    test_client: TestClient, admin_token, test_db, monkeypatch
):
    job = _failed_job(test_db)
    warned = []
    monkeypatch.setattr(
        "app.core.security.warn_access_token_in_url",
        lambda request: warned.append(request.url.path),
    )

    response = test_client.get(
        f"/api/activity/backup/{job.id}/logs/download?token={admin_token}"
    )

    assert response.status_code == 200
    assert warned == [f"/api/activity/backup/{job.id}/logs/download"]


@pytest.mark.unit
def test_a_url_token_or_a_header_login_is_not_reported(
    test_client: TestClient, admin_headers, test_db, monkeypatch
):
    job = _failed_job(test_db)
    warned = []
    monkeypatch.setattr(
        "app.core.security.warn_access_token_in_url",
        lambda request: warned.append(request.url.path),
    )
    token = _issue(test_client, admin_headers)
    path = f"/api/activity/backup/{job.id}/logs/download"

    assert test_client.get(f"{path}?token={token}").status_code == 200
    assert test_client.get(path, headers=admin_headers).status_code == 200
    assert warned == []


@pytest.mark.unit
def test_the_event_stream_accepts_a_url_token(
    test_client: TestClient, admin_headers, monkeypatch
):
    _stub_event_generator(monkeypatch)
    token = _issue(test_client, admin_headers)

    response = test_client.get(f"/api/events/stream?token={token}")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")


@pytest.mark.unit
def test_the_event_stream_refuses_an_expired_url_token(
    test_client: TestClient, admin_user, monkeypatch
):
    _stub_event_generator(monkeypatch)

    response = test_client.get(
        f"/api/events/stream?token={_expired_url_token(admin_user.username)}"
    )

    assert response.status_code == 401


@pytest.mark.unit
def test_the_event_stream_reports_an_access_token_in_the_query(
    test_client: TestClient, admin_token, admin_headers, monkeypatch
):
    _stub_event_generator(monkeypatch)
    warned = []
    monkeypatch.setattr(
        "app.core.security.warn_access_token_in_url",
        lambda request: warned.append(request.url.path),
    )

    assert test_client.get(f"/api/events/stream?token={admin_token}").status_code == 200
    assert warned == ["/api/events/stream"]

    assert (
        test_client.get("/api/events/stream", headers=admin_headers).status_code == 200
    )
    assert warned == ["/api/events/stream"]


class _RecordingAsyncClient:
    calls: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def request(self, method, url, params=None, content=None, headers=None):
        type(self).calls.append(
            {
                "method": method,
                "url": str(url),
                "params": list(params or []),
                "headers": dict(headers or {}),
            }
        )
        return httpx.Response(
            200, json={"ok": True}, headers={"Content-Type": "application/json"}
        )


@pytest.fixture
def remote_client(test_client: TestClient, admin_headers, monkeypatch):
    response = test_client.post(
        "/api/remote-clients",
        json={
            "id": "studio-nas",
            "name": "Studio NAS",
            "backend_url": "nas.local:9000",
        },
        headers=admin_headers,
    )
    assert response.status_code == 201
    _RecordingAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", _RecordingAsyncClient)
    return "studio-nas"


@pytest.mark.unit
def test_a_url_token_carries_the_remote_authorization_to_the_proxy(
    test_client: TestClient, admin_headers, remote_client
):
    token = _issue(
        test_client,
        {**admin_headers, "X-Borg-Remote-Authorization": "Bearer remote-token"},
        json={"remote_client_id": remote_client},
    )
    # The remote token is not readable in the URL token.
    assert "remote-token" not in token
    assert decode_url_token(token)["remote_auth"] != "Bearer remote-token"

    response = test_client.get(
        f"/api/remote-clients/{remote_client}/proxy/api/backup/logs/7/download"
        f"?token={token}&limit=5"
    )

    assert response.status_code == 200
    assert _RecordingAsyncClient.calls == [
        {
            "method": "GET",
            "url": "http://nas.local:9000/api/backup/logs/7/download",
            # Neither token is forwarded in the query.
            "params": [("limit", "5")],
            "headers": {
                "accept": "*/*",
                "X-Borg-Authorization": "Bearer remote-token",
            },
        }
    ]


@pytest.mark.unit
def test_the_carried_authorization_is_for_its_remote_client_only(
    test_client: TestClient, admin_headers, remote_client
):
    token = _issue(
        test_client,
        {**admin_headers, "X-Borg-Remote-Authorization": "Bearer remote-token"},
        json={"remote_client_id": "another-client"},
    )
    assert url_token_remote_authorization(token, "another-client") == (
        "Bearer remote-token"
    )
    assert url_token_remote_authorization(token, remote_client) is None

    response = test_client.get(
        f"/api/remote-clients/{remote_client}/proxy/api/system/info?token={token}"
    )

    assert response.status_code == 200
    assert "X-Borg-Authorization" not in _RecordingAsyncClient.calls[0]["headers"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "signed_in_by_header", "carried"),
    [
        ("api/events/stream", False, True),
        ("api/activity/backup/7/logs/download", False, True),
        ("api/archives/download", False, True),
        ("api/rclone/oauth/sessions/abc/authorize", False, True),
        ("api/auth/users", False, False),
        ("api/archives/download", True, False),
    ],
)
def test_the_carried_authorization_is_for_what_url_tokens_are_issued_for(
    test_client: TestClient,
    admin_headers,
    remote_client,
    path,
    signed_in_by_header,
    carried,
):
    token = _issue(
        test_client,
        {**admin_headers, "X-Borg-Remote-Authorization": "Bearer remote-token"},
        json={"remote_client_id": remote_client},
    )

    response = test_client.get(
        f"/api/remote-clients/{remote_client}/proxy/{path}?token={token}",
        headers=admin_headers if signed_in_by_header else {},
    )

    assert response.status_code == 200
    sent = _RecordingAsyncClient.calls[0]["headers"]
    assert ("X-Borg-Authorization" in sent) is carried


@pytest.mark.unit
@pytest.mark.parametrize(("issued_to", "carried"), [("admin", True), ("other", False)])
def test_behind_a_login_proxy_the_carried_authorization_is_its_users_only(
    test_client: TestClient, admin_user, remote_client, monkeypatch, issued_to, carried
):
    monkeypatch.setattr(settings, "disable_authentication", True)
    token = create_url_token(
        issued_to,
        remote_client_id=remote_client,
        remote_authorization="Bearer remote-token",
    )

    response = test_client.get(
        f"/api/remote-clients/{remote_client}/proxy/api/archives/download"
        f"?token={token}",
        headers={
            settings.proxy_auth_header: "admin",
            "Authorization": "Bearer from-the-login-proxy",
        },
    )

    assert response.status_code == 200, response.text
    sent = _RecordingAsyncClient.calls[0]["headers"]
    assert ("X-Borg-Authorization" in sent) is carried


@pytest.mark.unit
def test_a_url_token_does_not_write_through_the_proxy(
    test_client: TestClient, admin_headers, remote_client
):
    token = _issue(
        test_client,
        {**admin_headers, "X-Borg-Remote-Authorization": "Bearer remote-token"},
        json={"remote_client_id": remote_client},
    )

    response = test_client.post(
        f"/api/remote-clients/{remote_client}/proxy/api/backup/start?token={token}"
    )

    assert response.status_code == 401
    assert _RecordingAsyncClient.calls == []


@pytest.mark.unit
def test_no_remote_authorization_is_carried_without_a_remote_client(
    test_client: TestClient, admin_headers
):
    token = _issue(
        test_client,
        {**admin_headers, "X-Borg-Remote-Authorization": "Bearer remote-token"},
    )

    assert "remote_auth" not in decode_url_token(token)


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, expected",
    [
        # A query value is masked up to the next `&`, `#` or line end.
        (
            "GET /api/events/stream?token=eyJhbGciOi.abc.def HTTP/1.1",
            "GET /api/events/stream?token=***",
        ),
        (
            "/api/remote-clients/nas/proxy/api/x?token=aaa.bbb&target_token=ccc.ddd&limit=5",
            "/api/remote-clients/nas/proxy/api/x?token=***&target_token=***&limit=5",
        ),
        ("/x?TOKEN=abc&page=2", "/x?TOKEN=***&page=2"),
        # Only the whole name: other parameters keep their values.
        ("/x?tokens=3&token_count=4", "/x?tokens=3&token_count=4"),
    ],
)
def test_query_tokens_are_masked_in_logs(text, expected):
    assert redact_secrets(text) == expected
