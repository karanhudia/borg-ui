"""An OIDC flow belongs to the browser that started it, and linking an
identity to an account is completed by that account, not by the callback."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.core.security import create_access_token, encrypt_secret
from app.database.models import OidcExchangeGrant, OidcLoginState, SystemSettings, User

ORIGIN = {"Origin": "http://testserver"}
RETURN_TO = "http://testserver/settings/account"


def _provider():
    from app.core.oidc import OidcProviderConfiguration

    return OidcProviderConfiguration(
        provider_name="Test OIDC",
        discovery_url="https://id.example.com/.well-known/openid-configuration",
        client_id="borg-ui",
        client_secret="secret-value",
        token_auth_method="client_secret_post",
        authorization_endpoint="https://id.example.com/auth",
        token_endpoint="https://id.example.com/token",
        userinfo_endpoint="https://id.example.com/userinfo",
        jwks_uri="https://id.example.com/jwks",
        issuer="https://id.example.com",
        scopes="openid profile email",
        redirect_uri="http://testserver/api/auth/oidc/callback",
        end_session_endpoint="https://id.example.com/logout",
        username_claim="preferred_username",
        email_claim="email",
        full_name_claim="name",
        group_claim="groups",
        role_claim=None,
        admin_groups=["admins"],
        all_repositories_role_claim=None,
        new_user_mode="viewer",
        new_user_template_username=None,
        default_role="viewer",
        default_all_repositories_role="viewer",
    )


@pytest.fixture
def oidc(test_db, monkeypatch):
    """OIDC configured; the provider answers with `claims` (mutable)."""
    test_db.add(
        SystemSettings(
            oidc_enabled=True,
            oidc_discovery_url="https://id.example.com/.well-known/openid-configuration",
            oidc_client_id="borg-ui",
            oidc_client_secret_encrypted=encrypt_secret("secret-value"),
            oidc_admin_groups="admins",
        )
    )
    test_db.commit()
    claims = {
        "sub": "victim-subject",
        "preferred_username": "victim",
        "email": "victim@example.com",
        "name": "Victim",
        "groups": ["admins"],
    }

    async def fake_discover(*args, **kwargs):
        return _provider()

    async def fake_exchange(*args, **kwargs):
        return {"id_token": "id-token-value", "access_token": "access-token"}

    async def fake_verify(*args, **kwargs):
        return dict(claims)

    async def fake_userinfo(*args, **kwargs):
        return {}

    monkeypatch.setattr("app.api.auth.discover_oidc_configuration", fake_discover)
    monkeypatch.setattr("app.api.auth.exchange_code_for_tokens", fake_exchange)
    monkeypatch.setattr("app.api.auth.verify_id_token", fake_verify)
    monkeypatch.setattr("app.api.auth.fetch_userinfo", fake_userinfo)
    return claims


@pytest.fixture
def other_browser(test_client):
    """A second browser: same app, its own cookie jar."""
    from app.main import app

    return TestClient(app)


def _headers(user: User) -> dict[str, str]:
    token = create_access_token(data={"sub": user.username})
    return {"X-Borg-Authorization": f"Bearer {token}", **ORIGIN}


def _start_link(client: TestClient, user: User) -> str:
    response = client.post(
        "/api/auth/oidc/link", headers=_headers(user), json={"return_to": RETURN_TO}
    )
    assert response.status_code == 200, response.text
    return response.json()["authorization_url"]


def _state_of(authorization_url: str) -> str:
    return parse_qs(urlparse(authorization_url).query)["state"][0]


def _callback(client: TestClient, state: str, code: str = "code-123"):
    return client.get(
        "/api/auth/oidc/callback",
        params={"code": code, "state": state},
        follow_redirects=False,
    )


def _location_params(response) -> dict[str, list[str]]:
    return parse_qs(urlparse(response.headers["location"]).query)


def _complete(client: TestClient, headers: dict[str, str], link_id: str | None = None):
    """Confirm the pending link this browser was shown."""
    if link_id is None:
        pending = client.get("/api/auth/oidc/link/pending", headers=headers)
        link_id = pending.json().get("link_id", "none") if pending.content else "none"
    return client.post(
        "/api/auth/oidc/link/complete", headers=headers, json={"link_id": link_id}
    )


def _link_grants(db):
    return db.query(OidcExchangeGrant).filter(OidcExchangeGrant.purpose == "link")


@pytest.mark.unit
class TestOidcLinkNeedsTheInitiatingBrowserAndUser:
    def test_callback_in_another_browser_links_nothing(
        self, test_client, other_browser, test_db, test_user, oidc
    ):
        # The viewer starts a link and hands the provider URL to someone else,
        # who signs in at the provider: their browser lands on the callback.
        state = _state_of(_start_link(test_client, test_user))

        response = _callback(other_browser, state)

        assert response.status_code == 302
        assert _location_params(response)["oidc_error"] == [
            "backend.errors.auth.oidcBrowserMismatch"
        ]
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None
        assert test_user.role == "viewer"
        assert _link_grants(test_db).count() == 0
        # The transaction is not spent by the stranger's attempt.
        assert test_db.query(OidcLoginState).one().used_at is None

    def test_callback_alone_does_not_link(self, test_client, test_db, test_user, oidc):
        state = _state_of(_start_link(test_client, test_user))

        response = _callback(test_client, state)

        assert response.status_code == 302
        assert _location_params(response)["oidc_link"] == ["pending"]
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None
        assert test_user.auth_source != "oidc"
        grant = _link_grants(test_db).one()
        assert grant.user_id == test_user.id
        assert grant.used_at is None

    def test_initiating_user_completes_the_link(
        self, test_client, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)

        pending = test_client.get(
            "/api/auth/oidc/link/pending", headers=_headers(test_user)
        )
        assert pending.status_code == 200
        assert pending.json()["username"] == "victim"
        assert pending.json()["email"] == "victim@example.com"

        response = _complete(test_client, _headers(test_user))

        assert response.status_code == 200, response.text
        test_db.refresh(test_user)
        assert test_user.oidc_subject == "victim-subject"
        assert test_user.auth_source == "oidc"
        # Linking never changes the role: role sync belongs to a later login.
        assert test_user.role == "viewer"
        assert _link_grants(test_db).one().used_at is not None
        assert "oidc_link_grant" not in test_client.cookies

    def test_another_local_user_cannot_complete_the_link(
        self, test_client, test_db, test_user, admin_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)

        response = _complete(test_client, _headers(admin_user))

        assert response.status_code == 403
        test_db.refresh(admin_user)
        test_db.refresh(test_user)
        assert admin_user.oidc_subject is None
        assert test_user.oidc_subject is None
        assert _link_grants(test_db).one().used_at is None

    def test_completion_in_another_browser_is_refused(
        self, test_client, other_browser, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)

        response = _complete(other_browser, _headers(test_user), link_id="x")

        assert response.status_code == 410
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_completion_must_be_same_origin(
        self, test_client, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        headers = _headers(test_user)
        headers["Origin"] = "https://evil.example.com"

        response = _complete(test_client, headers)

        assert response.status_code == 403
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_completion_needs_a_login_session(
        self, test_client, test_db, test_user, oidc
    ):
        # A personal access token is not the person at the browser.
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        created = test_client.post(
            "/api/settings/tokens", json={"name": "link"}, headers=_headers(test_user)
        )
        assert created.status_code == 201
        token = created.json()["token"]

        response = _complete(
            test_client, {"X-Borg-Authorization": f"Bearer {token}", **ORIGIN}
        )

        assert response.status_code == 403
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.auth.browserSessionRequired"
        )
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_completion_is_single_use(self, test_client, test_db, test_user, oidc):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        grant_id = test_client.cookies.get("oidc_link_grant")
        assert grant_id

        first = _complete(test_client, _headers(test_user))
        assert first.status_code == 200
        # Unlink, then replay the same grant.
        test_db.refresh(test_user)
        test_user.oidc_subject = None
        test_user.auth_source = "local"
        test_db.commit()
        test_client.cookies.set("oidc_link_grant", grant_id)

        second = _complete(test_client, _headers(test_user))

        assert second.status_code == 410
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_a_link_completed_elsewhere_meanwhile_is_gone(
        self, test_client, test_db, test_user, oidc, monkeypatch
    ):
        _callback(test_client, _state_of(_start_link(test_client, test_user)))
        # Another request claims the grant between the lookup and the claim.
        monkeypatch.setattr(
            "app.api.auth._claim_oidc_exchange_grant", lambda *args, **kwargs: None
        )

        response = _complete(test_client, _headers(test_user))

        assert response.status_code == 410
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_callback_replay_is_refused(self, test_client, test_db, test_user, oidc):
        state = _state_of(_start_link(test_client, test_user))
        first = _callback(test_client, state)
        assert _location_params(first)["oidc_link"] == ["pending"]

        second = _callback(test_client, state)

        assert _location_params(second)["oidc_error"] == [
            "backend.errors.auth.invalidOrExpiredToken"
        ]
        assert _link_grants(test_db).count() == 1

    def test_expired_link_grant_is_refused(self, test_client, test_db, test_user, oidc):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        grant = _link_grants(test_db).one()
        grant.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        test_db.commit()

        headers = _headers(test_user)
        # 401 would tell the browser that its login is gone.
        pending = test_client.get("/api/auth/oidc/link/pending", headers=headers)
        assert pending.status_code == 410
        response = _complete(test_client, headers, link_id="x")

        assert response.status_code == 410
        assert test_client.get("/api/auth/me", headers=headers).status_code == 200
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_an_ended_login_session_is_still_answered_401(
        self, test_client, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        headers = _headers(test_user)
        logout = test_client.post("/api/auth/logout", headers=headers)
        assert logout.status_code == 200

        pending = test_client.get("/api/auth/oidc/link/pending", headers=headers)
        response = _complete(test_client, headers, link_id="x")

        assert pending.status_code == 401
        assert response.status_code == 401
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_cancelled_link_cannot_be_completed(
        self, test_client, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        grant_id = test_client.cookies.get("oidc_link_grant")

        cancel = test_client.delete(
            "/api/auth/oidc/link/pending", headers=_headers(test_user)
        )
        assert cancel.status_code == 200
        test_client.cookies.set("oidc_link_grant", grant_id)

        response = _complete(test_client, _headers(test_user))

        assert response.status_code == 410
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_provider_cancel_leaves_no_grant(
        self, test_client, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))

        response = test_client.get(
            "/api/auth/oidc/callback",
            params={"error": "access_denied", "state": state},
            follow_redirects=False,
        )

        assert _location_params(response)["oidc_error"] == [
            "backend.errors.auth.oidcAuthenticationCancelled"
        ]
        assert _link_grants(test_db).count() == 0
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_link_grant_cannot_log_in(self, test_client, test_db, test_user, oidc):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        grant_id = test_client.cookies.get("oidc_link_grant")
        test_client.cookies.set("oidc_exchange_grant", grant_id)

        response = test_client.post("/api/auth/oidc/exchange", headers=ORIGIN)

        assert response.status_code == 401
        assert test_db.query(User).filter(User.username == "victim").first() is None
        assert _link_grants(test_db).one().used_at is None

    def test_link_cannot_be_started_with_a_personal_token(
        self, test_client, test_db, test_user, oidc
    ):
        created = test_client.post(
            "/api/settings/tokens", json={"name": "link"}, headers=_headers(test_user)
        )
        token_headers = {
            "X-Borg-Authorization": f"Bearer {created.json()['token']}",
            **ORIGIN,
        }

        by_post = test_client.post(
            "/api/auth/oidc/link", headers=token_headers, json={"return_to": RETURN_TO}
        )
        by_get = test_client.get(
            "/api/auth/oidc/link", headers=token_headers, follow_redirects=False
        )

        assert by_post.status_code == 403
        assert by_get.status_code == 403
        assert test_db.query(OidcLoginState).count() == 0

    def test_the_confirmed_link_is_the_one_that_was_shown(
        self, test_client, test_db, test_user, oidc
    ):
        # Two link flows in two tabs: the second replaces the grant cookie
        # after the first was shown for confirmation.
        _callback(test_client, _state_of(_start_link(test_client, test_user)))
        shown = test_client.get(
            "/api/auth/oidc/link/pending", headers=_headers(test_user)
        ).json()
        assert shown["username"] == "victim"
        oidc.update(sub="other-subject", preferred_username="other", email=None)
        _callback(test_client, _state_of(_start_link(test_client, test_user)))

        response = _complete(test_client, _headers(test_user), link_id=shown["link_id"])

        assert response.status_code == 409
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None
        assert all(grant.used_at is None for grant in _link_grants(test_db))
        # The grant id itself is never handed to the page.
        assert shown["link_id"] not in {g.grant_id for g in _link_grants(test_db)}

    def test_login_grant_cannot_link(self, test_client, test_db, test_user, oidc):
        test_db.add(
            OidcExchangeGrant(
                grant_id="login-grant",
                username="victim",
                oidc_subject="victim-subject",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
        )
        test_db.commit()
        test_client.cookies.set("oidc_link_grant", "login-grant")

        pending = test_client.get(
            "/api/auth/oidc/link/pending", headers=_headers(test_user)
        )
        response = _complete(test_client, _headers(test_user), link_id="x")

        assert pending.status_code == 410
        assert response.status_code == 410
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None

    def test_another_account_can_neither_see_nor_cancel_the_pending_link(
        self, test_client, test_db, test_user, admin_user, oidc
    ):
        _callback(test_client, _state_of(_start_link(test_client, test_user)))

        seen = test_client.get(
            "/api/auth/oidc/link/pending", headers=_headers(admin_user)
        )
        cancelled = test_client.delete(
            "/api/auth/oidc/link/pending", headers=_headers(admin_user)
        )

        assert seen.status_code == 403
        assert "victim" not in seen.text
        assert cancelled.status_code == 200
        assert _link_grants(test_db).one().used_at is None

    def test_provider_error_from_another_browser_leaves_the_flow(
        self, test_client, other_browser, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))

        other_browser.get(
            "/api/auth/oidc/callback",
            params={"error": "access_denied", "state": state},
            follow_redirects=False,
        )

        assert test_db.query(OidcLoginState).one().used_at is None
        assert _location_params(_callback(test_client, state))["oidc_link"] == [
            "pending"
        ]

    def test_conflicts_are_checked_again_at_completion(
        self, test_client, test_db, test_user, admin_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        _callback(test_client, state)
        # The identity got linked to another account in the meantime.
        admin_user.oidc_subject = "victim-subject"
        test_db.commit()

        response = _complete(test_client, _headers(test_user))

        assert response.status_code == 409
        assert (
            response.json()["detail"]["key"]
            == "backend.errors.auth.oidcIdentityConflict"
        )
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None
        # One transaction: the refused link did not spend the grant.
        assert _link_grants(test_db).one().used_at is None

    def test_concurrent_link_flows_keep_their_own_binding(
        self, test_client, other_browser, test_db, test_user, oidc
    ):
        first_state = _state_of(_start_link(test_client, test_user))
        second_state = _state_of(_start_link(test_client, test_user))
        # A third flow in another browser: its cookie must not open ours.
        third_state = _state_of(_start_link(other_browser, test_user))

        assert _location_params(_callback(test_client, third_state))["oidc_error"] == [
            "backend.errors.auth.oidcBrowserMismatch"
        ]
        assert _location_params(_callback(test_client, second_state))["oidc_link"] == [
            "pending"
        ]
        assert _location_params(_callback(test_client, first_state))["oidc_link"] == [
            "pending"
        ]

    def test_wrong_binding_value_is_refused(
        self, test_client, test_db, test_user, oidc
    ):
        state = _state_of(_start_link(test_client, test_user))
        names = [name for name in test_client.cookies if name.startswith("oidc_tx_")]
        assert len(names) == 1
        test_client.cookies.delete(names[0])
        test_client.cookies.set(names[0], "not-the-secret")

        response = _callback(test_client, state)

        assert _location_params(response)["oidc_error"] == [
            "backend.errors.auth.oidcBrowserMismatch"
        ]
        assert _link_grants(test_db).count() == 0

    def test_flow_started_before_the_upgrade_is_refused(
        self, test_client, test_db, test_user, oidc
    ):
        # A login state stored without a browser binding (pending at upgrade).
        from app.core.oidc import create_oidc_state_token

        test_db.add(
            OidcLoginState(
                state_id="legacy-state",
                nonce="legacy-nonce",
                code_verifier="verifier",
                return_to=RETURN_TO,
                flow="link",
                user_id=test_user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
        )
        test_db.commit()

        response = _callback(
            test_client,
            create_oidc_state_token(state_id="legacy-state", nonce="legacy-nonce"),
        )

        assert _location_params(response)["oidc_error"] == [
            "backend.errors.auth.oidcBrowserMismatch"
        ]
        test_db.refresh(test_user)
        assert test_user.oidc_subject is None


@pytest.mark.unit
class TestOidcLoginNeedsTheInitiatingBrowser:
    def _start_login(self, client: TestClient) -> str:
        response = client.get(
            "/api/auth/oidc/login",
            params={"return_to": "http://testserver/login"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        return _state_of(response.headers["location"])

    def test_login_completes_in_the_same_browser(self, test_client, test_db, oidc):
        state = self._start_login(test_client)

        callback = _callback(test_client, state)
        assert _location_params(callback)["oidc"] == ["complete"]
        exchange = test_client.post("/api/auth/oidc/exchange", headers=ORIGIN)

        assert exchange.status_code == 200
        assert exchange.json()["access_token"]
        user = test_db.query(User).filter(User.username == "victim").one()
        # Provider role sync still applies on login.
        assert user.role == "admin"

    def test_login_callback_in_another_browser_is_refused(
        self, test_client, other_browser, test_db, oidc
    ):
        # Login CSRF: someone else's provider session must not log this
        # browser in, and the start browser's cookie is not portable.
        state = self._start_login(test_client)

        callback = _callback(other_browser, state)

        assert _location_params(callback)["oidc_error"] == [
            "backend.errors.auth.oidcBrowserMismatch"
        ]
        assert "oidc_exchange_grant" not in other_browser.cookies
        assert (
            test_db.query(OidcExchangeGrant)
            .filter(OidcExchangeGrant.purpose == "login")
            .count()
            == 0
        )


@pytest.mark.unit
class TestBindingCookie:
    def _binding_cookie(self, response) -> str:
        cookies = [
            value
            for name, value in response.headers.multi_items()
            if name == "set-cookie" and value.startswith("oidc_tx_")
        ]
        assert len(cookies) == 1
        return cookies[0].lower()

    def test_both_link_starts_and_login_set_an_http_only_cookie(
        self, test_client, test_db, test_user, oidc
    ):
        responses = [
            test_client.post(
                "/api/auth/oidc/link",
                headers=_headers(test_user),
                json={"return_to": RETURN_TO},
            ),
            test_client.get(
                "/api/auth/oidc/link",
                headers=_headers(test_user),
                follow_redirects=False,
            ),
            test_client.get("/api/auth/oidc/login", follow_redirects=False),
        ]

        for response in responses:
            cookie = self._binding_cookie(response)
            assert "httponly" in cookie
            assert "samesite=lax" in cookie
            assert "path=/" in cookie
            assert "max-age=600" in cookie
            assert "secure" not in cookie  # plain http in this test
        # Only the hash is stored.
        for state in test_db.query(OidcLoginState).all():
            assert len(state.browser_binding_hash) == 64
            assert state.browser_binding_hash not in " ".join(
                r.headers.get("set-cookie", "") for r in responses
            )

    def test_cookie_is_secure_under_https(
        self, test_client, test_user, oidc, monkeypatch
    ):
        monkeypatch.setattr(
            "app.core.oidc.app_settings.public_base_url", "https://borg.example.com"
        )

        response = test_client.get("/api/auth/oidc/login", follow_redirects=False)

        cookies = [
            value
            for name, value in response.headers.multi_items()
            if name == "set-cookie"
        ]
        # __Host-: the browser takes it from this host only.
        assert len(cookies) == 1
        assert cookies[0].startswith("__Host-oidc_tx_")
        assert "secure" in cookies[0].lower()
        assert "path=/" in cookies[0].lower()
        assert "domain=" not in cookies[0].lower()

    def test_link_flow_works_under_https_with_host_only_cookies(
        self, test_client, test_db, test_user, oidc, monkeypatch
    ):
        from app.main import app

        monkeypatch.setattr(
            "app.core.oidc.app_settings.public_base_url", "https://borg.example.com"
        )
        browser = TestClient(app, base_url="https://borg.example.com")
        headers = {**_headers(test_user), "Origin": "https://borg.example.com"}
        start = browser.post(
            "/api/auth/oidc/link",
            headers=headers,
            json={"return_to": "https://borg.example.com/settings/account"},
        )
        assert start.status_code == 200, start.text

        callback = _callback(browser, _state_of(start.json()["authorization_url"]))
        assert _location_params(callback)["oidc_link"] == ["pending"]
        assert "__Host-oidc_link_grant" in browser.cookies
        assert not [name for name in browser.cookies if "oidc_tx_" in name]
        response = _complete(browser, headers)

        assert response.status_code == 200, response.text
        test_db.refresh(test_user)
        assert test_user.oidc_subject == "victim-subject"
        assert "__Host-oidc_link_grant" not in browser.cookies

    def test_callback_removes_the_binding_cookie(self, test_client, test_user, oidc):
        state = _state_of(_start_link(test_client, test_user))

        response = _callback(test_client, state)

        cleared = [
            value
            for name, value in response.headers.multi_items()
            if name == "set-cookie" and value.startswith("oidc_tx_")
        ]
        assert len(cleared) == 1
        assert "max-age=0" in cleared[0].lower()


@pytest.mark.unit
def test_a_grant_is_claimed_once_across_sessions(test_db):
    """Two requests that loaded the same grant: only one may claim it."""
    from sqlalchemy.orm import sessionmaker

    from app.api.auth import _claim_oidc_exchange_grant

    test_db.add(
        OidcExchangeGrant(
            grant_id="race-grant",
            username="someone",
            purpose="link",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
    )
    test_db.commit()
    other = sessionmaker(bind=test_db.get_bind())()
    try:
        first = _claim_oidc_exchange_grant(
            test_db, grant_id="race-grant", purpose="link"
        )
        second = _claim_oidc_exchange_grant(
            other, grant_id="race-grant", purpose="link"
        )
    finally:
        other.close()

    assert first is not None
    assert second is None


@pytest.mark.unit
def test_https_login_exchange_refuses_a_domain_injectable_cookie(
    test_client, test_db, oidc, monkeypatch
):
    """A sibling subdomain can plant an unprefixed cookie containing its
    own valid grant. A same-origin exchange must not log the victim in as it."""
    from app.main import app

    monkeypatch.setattr(
        "app.core.oidc.app_settings.public_base_url", "https://borg.example.com"
    )
    test_db.add(
        OidcExchangeGrant(
            grant_id="attacker-login-grant",
            purpose="login",
            username="attacker",
            oidc_subject="attacker-subject",
            email="attacker@example.com",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
    )
    test_db.commit()
    browser = TestClient(app, base_url="https://borg.example.com")
    browser.cookies.set(
        "oidc_exchange_grant", "attacker-login-grant", domain=".example.com", path="/"
    )
    response = browser.post(
        "/api/auth/oidc/exchange", headers={"Origin": "https://borg.example.com"}
    )
    assert response.status_code == 401, response.text


@pytest.mark.unit
def test_https_login_round_trip_uses_host_protected_exchange_cookie(
    test_client, oidc, monkeypatch
):
    from app.main import app

    monkeypatch.setattr(
        "app.core.oidc.app_settings.public_base_url", "https://borg.example.com"
    )
    browser = TestClient(app, base_url="https://borg.example.com")
    start = browser.get("/api/auth/oidc/login", follow_redirects=False)
    callback = _callback(browser, _state_of(start.headers["location"]))
    assert callback.status_code == 302
    assert "__Host-oidc_exchange_grant" in browser.cookies
    response = browser.post(
        "/api/auth/oidc/exchange", headers={"Origin": "https://borg.example.com"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["access_token"]
    assert "__Host-oidc_exchange_grant" not in browser.cookies
