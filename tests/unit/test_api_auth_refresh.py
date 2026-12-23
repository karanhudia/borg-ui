"""Only a login session may renew itself through /api/auth/refresh."""

import pytest
from fastapi.testclient import TestClient

from app.database.models import Repository, User

PASSPHRASE = "generated-example-passphrase-0123456789"


def _make_pat(test_client: TestClient, headers, name="refresh-test") -> str:
    response = test_client.post(
        "/api/settings/tokens", json={"name": name}, headers=headers
    )
    assert response.status_code == 201
    return response.json()["token"]


@pytest.mark.unit
def test_login_session_refreshes_and_the_new_token_works(
    test_client: TestClient, admin_headers
):
    response = test_client.post("/api/auth/refresh", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] > 0
    me = test_client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {body['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["username"] == "admin"


@pytest.mark.unit
@pytest.mark.parametrize("header", ["Authorization", "X-Borg-Authorization"])
def test_personal_token_cannot_be_traded_for_a_session_token(
    test_client: TestClient, admin_headers, header
):
    pat = _make_pat(test_client, admin_headers)
    response = test_client.post("/api/auth/refresh", headers={header: f"Bearer {pat}"})
    assert response.status_code == 403
    assert (
        response.json()["detail"]["key"] == "backend.errors.auth.browserSessionRequired"
    )
    assert "access_token" not in response.text


@pytest.mark.unit
def test_personal_token_of_a_passwordless_account_cannot_reach_a_reveal(
    test_client: TestClient, test_db
):
    """The browser-only reveal must not open to a personal token through
    /refresh; an account without a local password re-authenticates with the
    repository's name only."""
    from app.core.security import create_access_token

    user = User(username="sso-admin", role="admin", is_active=True, auth_source="oidc")
    repo = Repository(
        name="Photos",
        path="/data/example/photos",
        encryption="repokey",
        passphrase=PASSPHRASE,
        passphrase_unsaved=True,
    )
    test_db.add_all([user, repo])
    test_db.commit()
    session = {
        "Authorization": f"Bearer {create_access_token(data={'sub': user.username})}"
    }
    pat = _make_pat(test_client, session, name="leaked")

    refreshed = test_client.post(
        "/api/auth/refresh", headers={"Authorization": f"Bearer {pat}"}
    )
    laundered = (
        refreshed.json().get("access_token") if refreshed.status_code == 200 else pat
    )
    reveal = test_client.post(
        f"/api/repositories/{repo.id}/passphrase/reveal",
        json={"repository_name": "Photos"},
        headers={"Authorization": f"Bearer {laundered}"},
    )

    assert refreshed.status_code == 403
    assert "access_token" not in refreshed.text
    assert reveal.status_code == 403
    assert PASSPHRASE not in reveal.text


@pytest.mark.unit
def test_refresh_needs_a_credential(test_client: TestClient):
    assert test_client.post("/api/auth/refresh").status_code == 401
