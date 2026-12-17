"""GHSA-2mcq I2: access tokens belong to a login session on the server.

Logout ends the session, refreshing cannot extend it past its absolute end,
and a password, sign-in factor or account change ends the user's other
sessions. Tokens from before login sessions are accepted until they expire,
cannot be refreshed, and end with the user's next session revocation."""

import os
import time
from datetime import timedelta

import jwt
import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import settings
from app.core.login_sessions import SESSION_CLAIM, start_login_session
from app.core.security import create_access_token
from app.core.totp import _hotp
from app.database.db_upgrade import _alembic_config, _engine
from app.database.models import LoginSession, PasskeyCredential, User
from app.scripts.reset_password import reset_password
from app.utils.datetime_utils import utc_now


def _headers(token):
    return {"X-Borg-Authorization": f"Bearer {token}"}


def _me(test_client, token):
    return test_client.get("/api/auth/me", headers=_headers(token)).status_code


def _login(test_client, username="admin", password="admin123"):
    response = test_client.post(
        "/api/auth/login",
        data={"username": username, "password": password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _claims(token):
    return jwt.decode(token, options={"verify_signature": False})


def _make_user(test_db, username, role="viewer"):
    user = User(
        username=username,
        email=f"{username}@example.com",
        password_hash="unused",
        is_active=True,
        role=role,
    )
    test_db.add(user)
    test_db.commit()
    test_db.refresh(user)
    return user


# --- sign-in, refresh, logout ------------------------------------------------


@pytest.mark.unit
def test_a_sign_in_starts_a_session_and_its_token_carries_it(
    test_client: TestClient, admin_user, test_db
):
    body = _login(test_client)

    session_id = _claims(body["access_token"])[SESSION_CLAIM]
    session = test_db.get(LoginSession, session_id)
    assert session is not None and session.user_id == admin_user.id
    assert 0 < body["expires_in"] <= settings.access_token_expire_minutes * 60
    assert _me(test_client, body["access_token"]) == 200


@pytest.mark.unit
def test_logout_ends_only_the_callers_session(
    test_client: TestClient, admin_user, test_db
):
    first = _login(test_client)["access_token"]
    second = _login(test_client)["access_token"]

    response = test_client.post("/api/auth/logout", headers=_headers(first))

    assert response.status_code == 200
    assert _me(test_client, first) == 401
    assert _me(test_client, second) == 200


@pytest.mark.unit
def test_refresh_keeps_the_session_and_cannot_pass_its_end(
    test_client: TestClient, admin_user, test_db
):
    token = _login(test_client)["access_token"]
    session_id = _claims(token)[SESSION_CLAIM]
    session = test_db.get(LoginSession, session_id)
    session.expires_at = utc_now() + timedelta(minutes=10)
    test_db.commit()

    response = test_client.post("/api/auth/refresh", headers=_headers(token))

    assert response.status_code == 200
    body = response.json()
    assert _claims(body["access_token"])[SESSION_CLAIM] == session_id
    assert body["expires_in"] <= 600
    assert _claims(body["access_token"])["exp"] <= time.time() + 601
    test_db.refresh(session)
    assert session.refreshed_at is not None


@pytest.mark.unit
def test_a_session_past_its_absolute_end_is_refused(
    test_client: TestClient, admin_user, test_db
):
    token = _login(test_client)["access_token"]
    session = test_db.get(LoginSession, _claims(token)[SESSION_CLAIM])
    session.expires_at = utc_now() - timedelta(seconds=1)
    test_db.commit()

    assert _me(test_client, token) == 401
    assert (
        test_client.post("/api/auth/refresh", headers=_headers(token)).status_code
        == 401
    )


@pytest.mark.unit
def test_a_session_of_another_user_is_refused(
    test_client: TestClient, admin_user, test_db
):
    other = _make_user(test_db, "other")
    other_token = start_login_session(test_db, other)[0]
    forged = create_access_token(
        data={"sub": "admin", SESSION_CLAIM: _claims(other_token)[SESSION_CLAIM]}
    )

    assert _me(test_client, forged) == 401


@pytest.mark.unit
def test_an_unknown_session_is_refused(test_client: TestClient, admin_user):
    token = create_access_token(data={"sub": "admin", SESSION_CLAIM: "gone"})

    assert _me(test_client, token) == 401


# --- tokens from before login sessions ---------------------------------------


@pytest.mark.unit
def test_a_token_without_a_session_works_until_a_revocation_but_never_refreshes(
    test_client: TestClient, admin_user, test_db
):
    legacy = create_access_token(data={"sub": "admin"})
    assert _me(test_client, legacy) == 200

    refreshed = test_client.post("/api/auth/refresh", headers=_headers(legacy))
    assert refreshed.status_code == 401

    session_token = _login(test_client)["access_token"]
    change = test_client.post(
        "/api/auth/change-password",
        headers=_headers(session_token),
        json={"current_password": "admin123", "new_password": "admin1234567"},
    )
    assert change.status_code == 200
    assert _me(test_client, legacy) == 401
    assert _me(test_client, session_token) == 200


@pytest.mark.unit
def test_logout_with_a_token_without_a_session_ends_such_tokens(
    test_client: TestClient, admin_user, test_db
):
    legacy = create_access_token(data={"sub": "admin"})
    other_legacy = create_access_token(
        data={"sub": "admin"}, expires_delta=timedelta(minutes=5)
    )
    session_token = _login(test_client)["access_token"]

    assert (
        test_client.post("/api/auth/logout", headers=_headers(legacy)).status_code
        == 200
    )

    assert _me(test_client, legacy) == 401
    assert _me(test_client, other_legacy) == 401
    assert _me(test_client, session_token) == 200


# --- revocation on credential and account changes ----------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "route", ["/api/auth/change-password", "/api/settings/change-password"]
)
def test_a_password_change_ends_the_other_sessions(
    test_client: TestClient, admin_user, route
):
    current = _login(test_client)["access_token"]
    other = _login(test_client)["access_token"]

    response = test_client.post(
        route,
        headers=_headers(current),
        json={"current_password": "admin123", "new_password": "admin1234567"},
    )

    assert response.status_code == 200
    assert _me(test_client, current) == 200
    assert _me(test_client, other) == 401


@pytest.mark.unit
def test_an_administrators_password_reset_ends_all_the_users_sessions(
    test_client: TestClient, admin_headers, test_db
):
    target = _make_user(test_db, "target")
    token = start_login_session(test_db, target)[0]
    assert _me(test_client, token) == 200

    response = test_client.post(
        f"/api/settings/users/{target.id}/reset-password",
        headers=admin_headers,
        json={"new_password": "reset-password-123"},
    )

    assert response.status_code == 200
    assert _me(test_client, token) == 401


@pytest.mark.unit
@pytest.mark.parametrize("route", ["/api/auth/users/{id}", "/api/settings/users/{id}"])
def test_disabling_a_user_ends_their_sessions_for_good(
    test_client: TestClient, admin_headers, test_db, route
):
    target = _make_user(test_db, "target")
    token = start_login_session(test_db, target)[0]
    url = route.format(id=target.id)

    assert (
        test_client.put(url, headers=admin_headers, json={"is_active": False})
    ).status_code == 200
    assert (
        test_client.put(url, headers=admin_headers, json={"is_active": True})
    ).status_code == 200

    # Enabled again, the user signs in again: the old session stays ended.
    assert _me(test_client, token) == 401
    assert test_db.query(LoginSession).filter_by(user_id=target.id).count() == 0


@pytest.mark.unit
@pytest.mark.parametrize("route", ["/api/auth/users/{id}", "/api/settings/users/{id}"])
def test_deleting_a_user_removes_their_sessions(
    test_client: TestClient, admin_headers, test_db, route
):
    target = _make_user(test_db, "target")
    token = start_login_session(test_db, target)[0]
    target_id = target.id

    response = test_client.delete(route.format(id=target_id), headers=admin_headers)

    assert response.status_code == 200
    assert test_db.query(LoginSession).filter_by(user_id=target_id).count() == 0
    # A new account with the same name does not inherit the old token.
    _make_user(test_db, "target")
    assert _me(test_client, token) == 401


@pytest.mark.unit
def test_removing_a_passkey_ends_the_other_sessions(
    test_client: TestClient, admin_user, test_db
):
    current = _login(test_client)["access_token"]
    other = _login(test_client)["access_token"]
    passkey = PasskeyCredential(
        user_id=admin_user.id,
        name="key",
        credential_id="credential-1",
        public_key="unused",
    )
    test_db.add(passkey)
    test_db.commit()

    response = test_client.delete(
        f"/api/auth/passkeys/{passkey.id}", headers=_headers(current)
    )

    assert response.status_code == 200
    assert _me(test_client, current) == 200
    assert _me(test_client, other) == 401


@pytest.mark.unit
def test_enabling_and_disabling_totp_end_the_other_sessions(
    test_client: TestClient, admin_user
):
    current = _login(test_client)["access_token"]
    before_enable = _login(test_client)["access_token"]

    setup = test_client.post(
        "/api/auth/totp/setup",
        headers=_headers(current),
        json={"current_password": "admin123"},
    ).json()
    enable = test_client.post(
        "/api/auth/totp/enable",
        headers=_headers(current),
        json={
            "setup_token": setup["setup_token"],
            "code": _hotp(setup["secret"], int(time.time()) // 30),
        },
    )
    assert enable.status_code == 200
    assert _me(test_client, current) == 200
    assert _me(test_client, before_enable) == 401

    # A second session, signed in with the factor, ends when it is removed.
    challenge = _login(test_client)["login_challenge_token"]
    second = test_client.post(
        "/api/auth/login/totp",
        json={
            "login_challenge_token": challenge,
            "code": enable.json()["recovery_codes"][0],
        },
    )
    assert second.status_code == 200, second.text
    second_token = second.json()["access_token"]
    assert _me(test_client, second_token) == 200

    disable = test_client.post(
        "/api/auth/totp/disable",
        headers=_headers(current),
        json={
            "current_password": "admin123",
            "code": enable.json()["recovery_codes"][1],
        },
    )
    assert disable.status_code == 200, disable.text
    assert _me(test_client, current) == 200
    assert _me(test_client, second_token) == 401


@pytest.mark.unit
def test_the_event_stream_refuses_an_ended_session(test_client: TestClient, admin_user):
    token = _login(test_client)["access_token"]
    test_client.post("/api/auth/logout", headers=_headers(token))

    response = test_client.get(f"/api/events/stream?token={token}")

    assert response.status_code == 401


@pytest.mark.unit
def test_the_reset_script_ends_the_users_sessions(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from app.database.models import Base

    url = f"sqlite:///{tmp_path / 'reset.db'}"
    engine = sa.create_engine(url)
    Base.metadata.create_all(engine, tables=[User.__table__, LoginSession.__table__])
    with sessionmaker(bind=engine)() as db:
        user = User(username="admin", password_hash="old")
        db.add(user)
        db.commit()
        start_login_session(db, user)

    reset_password("admin", "newpassword123", url)

    with engine.connect() as connection:
        assert (
            connection.execute(text("SELECT count(*) FROM login_sessions")).scalar()
            == 0
        )
        assert (
            connection.execute(text("SELECT sessions_revoked_at FROM users")).scalar()
            is not None
        )
    engine.dispose()


# --- migration ----------------------------------------------------------------

POSTGRES_URL = os.getenv("BORG_TEST_POSTGRES_URL")
REVISION = "a7c9e1f3b5d2"
PREVIOUS = "f2d4b6a8c0e1"


def _migrate(url, target, *, down=False):
    engine = _engine(url)
    config = _alembic_config(url)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, target)
        connection.commit()
    engine.dispose()


def _exercise_migration(url):
    _migrate(url, PREVIOUS)
    _migrate(url, REVISION)
    engine = _engine(url)
    inspector = sa.inspect(engine)
    assert inspector.has_table("login_sessions")
    assert "sessions_revoked_at" in {c["name"] for c in inspector.get_columns("users")}
    engine.dispose()

    # Re-runnable, and reversible.
    _migrate(url, REVISION)
    _migrate(url, PREVIOUS, down=True)
    engine = _engine(url)
    inspector = sa.inspect(engine)
    assert not inspector.has_table("login_sessions")
    assert "sessions_revoked_at" not in {
        c["name"] for c in inspector.get_columns("users")
    }
    engine.dispose()


@pytest.mark.unit
def test_migration_adds_and_removes_login_sessions(tmp_path):
    _exercise_migration(f"sqlite:///{tmp_path / 'borg.db'}")


@pytest.mark.unit
@pytest.mark.skipif(not POSTGRES_URL, reason="BORG_TEST_POSTGRES_URL is not set")
def test_migration_on_postgresql():
    engine = _engine(POSTGRES_URL)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    _exercise_migration(POSTGRES_URL)


@pytest.mark.unit
def test_logout_with_a_personal_token_ends_no_session(
    test_client: TestClient, admin_user
):
    session_token = _login(test_client)["access_token"]
    legacy = create_access_token(data={"sub": "admin"})
    pat = test_client.post(
        "/api/settings/tokens",
        json={"name": "logout-test"},
        headers=_headers(session_token),
    ).json()["token"]

    assert (
        test_client.post("/api/auth/logout", headers=_headers(pat)).status_code == 200
    )

    assert _me(test_client, session_token) == 200
    assert _me(test_client, legacy) == 200
