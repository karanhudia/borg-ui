"""A provider callback belongs to the setup session whose `state` it carries.

No state, an empty or a wrong one: refused, and no pending session changes,
on success and on error callbacks alike (pCloud included)."""

import asyncio

import pytest
from starlette.requests import Request

from app.api import rclone as rclone_api


def _session(provider: str, state: str) -> dict:
    now = rclone_api._utc_now()
    return {
        "provider": provider,
        "flow": "borg_ui",
        "status": "awaiting_callback",
        "authorization_url": "/x",
        "local_authorization_url": None,
        "provider_authorization_url": "https://provider.example.com/auth",
        "redirect_uri": f"https://backups.example.com/api/rclone/oauth/callback/{provider}",
        "state": state,
        "base_config": {},
        "config": None,
        "error": None,
        "error_detail": None,
        "output": [],
        "created_at": now,
        "updated_at": now,
        "ready_event": None,
        "process": None,
        "task": None,
    }


@pytest.fixture
def pcloud(monkeypatch):
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()
    monkeypatch.setattr(
        "app.api.rclone.settings.public_base_url", "https://backups.example.com"
    )
    exchanged: list[str] = []

    async def fake_exchange(provider, code, redirect_uri, db=None, **_kwargs):
        exchanged.append(code)
        await asyncio.sleep(0.05)
        return {
            "access_token": f"access-for-{code}",
            "refresh_token": "refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    monkeypatch.setattr(rclone_api, "_exchange_borg_ui_oauth_code", fake_exchange)
    rclone_api._store_oauth_session("first", _session("pcloud", "first-state"))
    rclone_api._store_oauth_session("second", _session("pcloud", "second-state"))
    yield exchanged
    rclone_api.RCLONE_OAUTH_SESSIONS.clear()


def _unchanged(session_id: str) -> None:
    session = rclone_api.RCLONE_OAUTH_SESSIONS[session_id]
    assert session["status"] == "awaiting_callback"
    assert session["config"] is None
    assert session["error"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "params",
    [
        {"code": "attacker-code"},
        {"code": "attacker-code", "state": ""},
        {"code": "attacker-code", "state": "guess"},
        {"error": "access_denied"},
        {"error": "access_denied", "state": ""},
        {"error": "access_denied", "state": "guess"},
        {},
        {"state": ""},
    ],
    ids=[
        "code-no-state",
        "code-empty-state",
        "code-wrong-state",
        "error-no-state",
        "error-empty-state",
        "error-wrong-state",
        "nothing",
        "empty-state-no-code",
    ],
)
def test_pcloud_callback_without_its_state_changes_no_session(
    test_client, pcloud, params
):
    response = test_client.get("/api/rclone/oauth/callback/pcloud", params=params)

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.rclone.oauthStateInvalid"
    _unchanged("first")
    _unchanged("second")
    assert pcloud == []


@pytest.mark.unit
def test_pcloud_callback_with_its_state_completes_only_its_session(test_client, pcloud):
    response = test_client.get(
        "/api/rclone/oauth/callback/pcloud",
        params={"code": "good-code", "state": "second-state"},
    )

    assert response.status_code == 200
    assert rclone_api.RCLONE_OAUTH_SESSIONS["second"]["status"] == "authorized"
    _unchanged("first")
    assert pcloud == ["good-code"]


@pytest.mark.unit
def test_provider_error_with_its_state_fails_only_its_session(test_client, pcloud):
    response = test_client.get(
        "/api/rclone/oauth/callback/pcloud",
        params={"error": "access_denied", "state": "first-state"},
    )

    assert response.status_code == 400
    assert rclone_api.RCLONE_OAUTH_SESSIONS["first"]["status"] == "failed"
    _unchanged("second")


@pytest.mark.unit
def test_a_completed_session_does_not_take_a_second_callback(test_client, pcloud):
    first = test_client.get(
        "/api/rclone/oauth/callback/pcloud",
        params={"code": "good-code", "state": "first-state"},
    )
    assert first.status_code == 200
    config = dict(rclone_api.RCLONE_OAUTH_SESSIONS["first"]["config"])

    for params in (
        {"code": "replacement-code", "state": "first-state"},
        {"error": "access_denied", "state": "first-state"},
    ):
        again = test_client.get("/api/rclone/oauth/callback/pcloud", params=params)
        assert again.status_code == 400

    session = rclone_api.RCLONE_OAUTH_SESSIONS["first"]
    assert session["status"] == "authorized"
    assert session["config"] == config
    assert pcloud == ["good-code"]


@pytest.mark.unit
def test_racing_callbacks_exchange_one_code(test_db, pcloud):
    def request(code: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/rclone/oauth/callback/pcloud",
                "query_string": f"code={code}&state=first-state".encode(),
                "headers": [],
            }
        )

    async def both():
        return await asyncio.gather(
            *(
                rclone_api.complete_borg_ui_oauth_callback(
                    request(code),
                    "pcloud",
                    state="first-state",
                    code=code,
                    error=None,
                    error_description=None,
                    db=test_db,
                )
                for code in ("code-a", "code-b")
            ),
            return_exceptions=True,
        )

    results = asyncio.run(both())

    assert len(pcloud) == 1
    refused = [r for r in results if isinstance(r, Exception)]
    assert len(refused) == 1
    assert refused[0].detail["key"] == "backend.errors.rclone.oauthStateInvalid"
    session = rclone_api.RCLONE_OAUTH_SESSIONS["first"]
    assert session["status"] == "authorized"
    _unchanged("second")


@pytest.mark.unit
@pytest.mark.parametrize("provider", sorted(rclone_api.BORG_UI_OAUTH_ADAPTERS))
def test_no_provider_takes_a_callback_without_state(test_client, pcloud, provider):
    rclone_api._store_oauth_session("own", _session(provider, "own-state"))

    for params in ({"code": "attacker-code"}, {"error": "access_denied"}):
        response = test_client.get(
            f"/api/rclone/oauth/callback/{provider}", params=params
        )
        assert response.status_code == 400

    _unchanged("own")
    assert pcloud == []


@pytest.mark.unit
def test_a_state_opens_only_its_own_provider(test_client, pcloud):
    rclone_api._store_oauth_session("drive", _session("drive", "drive-state"))

    response = test_client.get(
        "/api/rclone/oauth/callback/pcloud",
        params={"code": "attacker-code", "state": "drive-state"},
    )

    assert response.status_code == 400
    _unchanged("drive")
    _unchanged("first")
    assert pcloud == []


@pytest.mark.unit
def test_a_spent_session_no_longer_leads_to_the_provider(
    test_client, admin_headers, pcloud, test_db
):
    from app.database.models import LicensingState

    state = test_db.query(LicensingState).first() or LicensingState(
        instance_id="binding-test"
    )
    state.plan = "pro"
    state.status = "active"
    test_db.add(state)
    test_db.commit()
    before = test_client.get(
        "/api/rclone/oauth/sessions/first/authorize",
        headers=admin_headers,
        follow_redirects=False,
    )
    assert before.status_code in (302, 307)

    test_client.get(
        "/api/rclone/oauth/callback/pcloud",
        params={"error": "access_denied", "state": "first-state"},
    )
    after = test_client.get(
        "/api/rclone/oauth/sessions/first/authorize",
        headers=admin_headers,
        follow_redirects=False,
    )

    assert after.status_code == 409


@pytest.mark.unit
def test_a_callback_that_breaks_midway_fails_its_session(
    test_client, pcloud, monkeypatch
):
    async def broken_exchange(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(rclone_api, "_exchange_borg_ui_oauth_code", broken_exchange)

    with pytest.raises(RuntimeError):
        test_client.get(
            "/api/rclone/oauth/callback/pcloud",
            params={"code": "good-code", "state": "first-state"},
        )

    session = rclone_api.RCLONE_OAUTH_SESSIONS["first"]
    assert session["status"] == "failed"
    assert session["config"] is None
    _unchanged("second")
