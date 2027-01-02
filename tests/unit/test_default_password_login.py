"""GHSA-rmg8: a login with the documented default password may only replace it."""

import pytest

from app.core.security import get_password_hash


@pytest.fixture
def first_login(test_client, admin_user, test_db):
    """Headers of a sign-in on a fresh install without INITIAL_ADMIN_PASSWORD."""
    admin_user.must_change_password = True
    test_db.commit()
    body = test_client.post(
        "/api/auth/login", data={"username": "admin", "password": "admin123"}
    ).json()
    assert body["must_change_password"] is True
    return {"X-Borg-Authorization": f"Bearer {body['access_token']}"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/repositories/"),
        ("get", "/api/auth/users"),
        ("get", "/api/settings/system"),
        ("post", "/api/scripts"),
        ("post", "/api/auth/url-token"),
        ("post", "/api/auth/password-setup/skip"),
        ("get", "/api/archives/download"),
    ],
)
def test_it_reaches_nothing_else(test_client, first_login, method, path):
    response = getattr(test_client, method)(path, headers=first_login)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["key"].endswith("defaultPasswordMustChange")


@pytest.mark.unit
def test_it_does_not_open_the_event_stream(
    test_client, first_login, test_db, monkeypatch
):
    """The stream checks its login itself."""
    monkeypatch.setattr("app.database.database.SessionLocal", lambda: test_db)
    response = test_client.get("/api/events/stream", headers=first_login)
    assert response.status_code == 403, response.text


@pytest.mark.unit
@pytest.mark.parametrize("prefix", ["/api/auth", "/api/settings"])
def test_replacing_it_opens_the_api(test_client, first_login, prefix):
    assert test_client.get("/api/auth/me", headers=first_login).status_code == 200

    def change(new):
        return test_client.post(
            f"{prefix}/change-password",
            json={"current_password": "admin123", "new_password": new},
            headers=first_login,
        ).status_code

    assert change("admin123") == 400
    assert change("a-password-of-my-own") == 200
    assert test_client.get("/api/repositories/", headers=first_login).status_code == 200


@pytest.mark.unit
def test_a_password_the_operator_chose_is_not_held_back(
    test_client, first_login, admin_user, test_db
):
    admin_user.password_hash = get_password_hash("from-the-environment")
    test_db.commit()
    assert test_client.get("/api/repositories/", headers=first_login).status_code == 200
