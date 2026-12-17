"""GHSA-2mcq I1 + I3: the security settings take effect from the
environment, one trust boundary for forwarded headers, and proxy-header
authentication that checks its peer and refuses conflicting headers."""

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import config
from app.config import Settings
from app.core.auth_rate_limits import get_request_client_ip
from app.core.forwarded import (
    TrustedProxyHeadersMiddleware,
    forwarded_client,
    is_trusted_proxy,
    transport_peer,
)
from app.core.proxy_auth import inspect_proxy_auth_config
from app.gunicorn_worker import BorgUIWorker


# --- settings from the environment (I1) -------------------------------------


@pytest.mark.unit
def test_the_three_settings_are_read_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRUSTED_PROXIES", " 10.0.0.0/8 , 192.0.2.7 ,")
    monkeypatch.setenv("CORS_ORIGINS", "https://ui.example.com")
    monkeypatch.setenv("OIDC_ALLOWED_RETURN_ORIGINS", "https://app.example.com/")

    fresh = Settings(_env_file=None)

    assert fresh.trusted_proxies == ["10.0.0.0/8", "192.0.2.7"]
    assert fresh.trusted_proxies_configured is True
    assert fresh.cors_origins == ["https://ui.example.com"]
    assert fresh.oidc_allowed_return_origins == ["https://app.example.com"]


@pytest.mark.unit
def test_the_defaults_stay_when_nothing_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for name in ("TRUSTED_PROXIES", "CORS_ORIGINS", "OIDC_ALLOWED_RETURN_ORIGINS"):
        monkeypatch.delenv(name, raising=False)

    fresh = Settings(_env_file=None)

    assert fresh.trusted_proxies == ["127.0.0.1", "::1"]
    assert fresh.trusted_proxies_configured is False
    assert fresh.cors_origins == ["http://localhost:7879", "http://localhost:8000"]
    assert fresh.oidc_allowed_return_origins == []


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", "   "])
def test_a_blank_trusted_proxies_counts_as_not_set(monkeypatch, tmp_path, value):
    # What `TRUSTED_PROXIES=${TRUSTED_PROXIES}` in a compose file gives.
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRUSTED_PROXIES", value)

    fresh = Settings(_env_file=None)

    assert fresh.trusted_proxies == ["127.0.0.1", "::1"]
    assert fresh.trusted_proxies_configured is False


@pytest.mark.unit
@pytest.mark.parametrize("value", ["not-an-address", ","])
def test_a_wrong_trusted_proxies_still_counts_as_set(monkeypatch, tmp_path, value):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRUSTED_PROXIES", value)

    fresh = Settings(_env_file=None)

    assert fresh.trusted_proxies_configured is True
    assert "127.0.0.1" not in fresh.trusted_proxies


# --- the forwarded-for rule (I1) --------------------------------------------

TRUSTED = ["127.0.0.1", "10.0.0.0/8", "2001:db8::/32"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "peer, header, client",
    [
        # an untrusted peer's header is ignored
        ("198.51.100.9", ["203.0.113.1"], "198.51.100.9"),
        # one trusted proxy: the hop it appended
        ("127.0.0.1", ["203.0.113.1"], "203.0.113.1"),
        # a client-supplied prefix cannot choose the address
        ("127.0.0.1", ["6.6.6.6, 203.0.113.1"], "203.0.113.1"),
        ("127.0.0.1", ["6.6.6.6", "203.0.113.1"], "203.0.113.1"),
        # two trusted proxies: skipped from the right
        ("127.0.0.1", ["6.6.6.6, 203.0.113.1, 10.1.2.3"], "203.0.113.1"),
        # IPv6, bracketed with a port, IPv4 with a port
        ("127.0.0.1", ["2001:db9::5"], "2001:db9::5"),
        ("127.0.0.1", ["[2001:db9::5]:443"], "2001:db9::5"),
        ("127.0.0.1", ["203.0.113.1:5000"], "203.0.113.1"),
        ("2001:db8::1", ["203.0.113.1"], "203.0.113.1"),
        # malformed: the walk stops at the last trusted address
        ("127.0.0.1", ["203.0.113.1, not-an-ip"], "127.0.0.1"),
        ("127.0.0.1", ["not-an-ip, 10.1.2.3"], "10.1.2.3"),
        ("127.0.0.1", [""], "127.0.0.1"),
        # only trusted hops: the leftmost of them
        ("127.0.0.1", ["10.9.9.9, 10.1.2.3"], "10.9.9.9"),
    ],
)
def test_forwarded_client(peer, header, client):
    assert forwarded_client(peer, header, TRUSTED) == client


@pytest.mark.unit
def test_trusted_proxy_entries():
    assert is_trusted_proxy("10.200.0.1", TRUSTED)
    assert is_trusted_proxy("2001:db8:ffff::1", TRUSTED)
    assert not is_trusted_proxy("11.0.0.1", TRUSTED)
    assert not is_trusted_proxy("", TRUSTED)
    assert is_trusted_proxy("testclient", ["testclient"])


def _scope(peer, headers):
    return {
        "type": "http",
        "scheme": "http",
        "client": (peer, 1234),
        "headers": [(k.encode(), v.encode()) for k, v in headers],
        "state": {},
    }


async def _run_middleware(scope):
    seen = {}

    async def app(inner_scope, receive, send):
        seen.update(inner_scope)

    await TrustedProxyHeadersMiddleware(app)(scope, None, None)
    return seen


@pytest.mark.unit
@pytest.mark.asyncio
async def test_middleware_rewrites_for_a_trusted_peer_and_keeps_the_peer():
    seen = await _run_middleware(
        _scope(
            "127.0.0.1",
            [
                ("x-forwarded-for", "6.6.6.6, 203.0.113.1"),
                ("x-forwarded-proto", "https"),
            ],
        )
    )

    assert seen["client"][0] == "203.0.113.1"
    assert seen["scheme"] == "https"
    request = Request(seen)
    assert transport_peer(request) == "127.0.0.1"
    assert get_request_client_ip(request) == "203.0.113.1"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_middleware_ignores_an_untrusted_peers_headers():
    seen = await _run_middleware(
        _scope(
            "198.51.100.9",
            [("x-forwarded-for", "203.0.113.1"), ("x-forwarded-proto", "https")],
        )
    )

    assert seen["client"][0] == "198.51.100.9"
    assert seen["scheme"] == "http"
    assert transport_peer(Request(seen)) == "198.51.100.9"


@pytest.mark.unit
def test_client_ip_without_the_middleware_uses_the_same_rule():
    scope = _scope("127.0.0.1", [("x-forwarded-for", "6.6.6.6, 203.0.113.1")])
    del scope["state"]

    assert get_request_client_ip(Request(scope)) == "203.0.113.1"


@pytest.mark.unit
def test_the_server_leaves_forwarded_headers_to_the_app():
    assert BorgUIWorker.CONFIG_KWARGS["proxy_headers"] is False


# --- proxy-header authentication (I3) ---------------------------------------


@pytest.fixture
def proxy_auth():
    """Turns proxy auth on and returns a setter for settings; afterwards the
    values and the record of which settings were set are restored (an
    assignment marks a setting as set, which `trusted_proxies_configured`
    reads)."""
    settings = config.settings
    fields_set = set(settings.model_fields_set)
    saved = {}

    def set_setting(name, value):
        saved.setdefault(name, getattr(settings, name))
        setattr(settings, name, value)

    set_setting("disable_authentication", True)
    yield set_setting
    for name, value in saved.items():
        setattr(settings, name, value)
    settings.__pydantic_fields_set__.clear()
    settings.__pydantic_fields_set__.update(fields_set)


@pytest.mark.unit
@pytest.mark.parametrize("value", ["192.0.2.10", "not-an-address", ","])
def test_with_trusted_proxies_set_an_untrusted_peer_is_refused(
    test_client: TestClient, test_db, proxy_auth, value
):
    # TestClient connects as "testclient", which is not in this list.
    proxy_auth("trusted_proxies_csv", value)

    response = test_client.get("/api/auth/me", headers={"X-Forwarded-User": "admin"})

    assert response.status_code == 401
    assert response.json()["detail"]["key"] == "backend.errors.auth.proxyPeerNotTrusted"


@pytest.mark.unit
def test_with_trusted_proxies_set_the_trusted_peer_is_accepted(
    test_client: TestClient, test_db, proxy_auth
):
    proxy_auth("trusted_proxies_csv", "testclient")

    response = test_client.get("/api/auth/me", headers={"X-Forwarded-User": "alice"})

    assert response.status_code == 200
    assert response.json()["username"] == "alice"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", "   "])
def test_with_a_blank_trusted_proxies_any_peer_is_accepted_with_a_warning(
    test_client: TestClient, test_db, proxy_auth, value
):
    proxy_auth("trusted_proxies_csv", value)

    response = test_client.get("/api/auth/me", headers={"X-Forwarded-User": "alice"})

    assert response.status_code == 200
    assert response.json()["username"] == "alice"
    codes = {w["code"] for w in inspect_proxy_auth_config()["warnings"]}
    assert "trusted_proxies_unset" in codes


@pytest.mark.unit
@pytest.mark.parametrize(
    "headers",
    [
        # the proxy set X-authentik-username; the client added another name
        [("X-authentik-username", "alice"), ("X-Remote-User", "admin")],
        [("X-authentik-username", "alice"), ("X-Forwarded-User", "admin")],
        # a proxy that appends to the client's copy
        [("X-Forwarded-User", "admin"), ("X-Forwarded-User", "alice")],
    ],
)
def test_conflicting_identity_headers_are_refused(
    test_client: TestClient, test_db, proxy_auth, headers
):
    response = test_client.get("/api/auth/me", headers=headers)

    assert response.status_code == 401
    assert response.json()["detail"]["key"] == "backend.errors.auth.proxyHeaderConflict"


@pytest.mark.unit
def test_the_same_name_in_two_identity_headers_is_accepted(
    test_client: TestClient, test_db, proxy_auth
):
    response = test_client.get(
        "/api/auth/me",
        headers=[("X-Forwarded-User", "alice"), ("Remote-User", "Alice")],
    )

    assert response.status_code == 200
    assert response.json()["username"] == "alice"


@pytest.mark.unit
def test_a_role_header_sent_twice_with_different_values_is_refused(
    test_client: TestClient, test_db, proxy_auth
):
    proxy_auth("proxy_auth_role_header", "X-Borg-Role")

    response = test_client.get(
        "/api/auth/me",
        headers=[
            ("X-Forwarded-User", "alice"),
            ("X-Borg-Role", "admin"),
            ("X-Borg-Role", "viewer"),
        ],
    )

    assert response.status_code == 401
    assert response.json()["detail"]["key"] == "backend.errors.auth.proxyHeaderConflict"
