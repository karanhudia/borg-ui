import asyncio
import base64
import functools
from datetime import timedelta, datetime, timezone
import hashlib
import hmac
import secrets
import httpx
import json
from typing import Any, Optional
from urllib.parse import urlparse
import weakref
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel
import structlog

from app.database.database import ends_read_on_return, get_db, run_off_loop
from app.database.models import (
    AuthEvent,
    OidcExchangeGrant,
    OidcLoginState,
    PasskeyCredential,
    SystemSettings,
    User,
    UserRepositoryPermission,
)
from app.core.auth_rate_limits import (
    clear_auth_rate_limit,
    enforce_auth_rate_limit,
    get_passkey_login_policy,
    get_password_login_policy,
    get_request_client_ip,
    get_totp_login_policy,
    record_auth_failure,
)
from app.core.oidc import (
    append_redirect_params,
    build_authorization_url,
    build_end_session_url,
    build_external_base_url,
    create_oidc_state_token,
    discover_oidc_configuration,
    encode_oidc_complete_redirect,
    encode_oidc_error_redirect,
    exchange_code_for_tokens,
    fetch_userinfo,
    generate_oidc_nonce,
    generate_oidc_state_id,
    generate_pkce_code_challenge,
    generate_pkce_code_verifier,
    get_system_oidc_settings,
    merge_claim_sets,
    normalize_oidc_identity,
    resolve_post_login_url,
    verify_id_token,
    verify_oidc_state_token,
)
from app.api.remote_clients import REMOTE_TARGET_AUTH_HEADER
from app.core.security import (
    authenticate_user,
    BcryptPassword,
    create_url_token,
    URL_TOKEN_EXPIRE_SECONDS,
    create_login_challenge_token,
    create_totp_setup_token,
    get_current_user,
    get_current_admin_user,
    create_user,
    decrypt_secret,
    encrypt_secret,
    get_password_hash,
    DEFAULT_ADMIN_PASSWORD,
    must_replace_default_password,
    require_browser_session,
    update_user_password,
    taken_user_key,
    user_creation_turn,
    verify_login_challenge_token,
    verify_password,
    verify_totp_setup_token,
)
from app.core.login_sessions import (
    current_session_id,
    end_login_session,
    end_user_sessions,
    refresh_login_session,
    start_login_session,
)
from app.core.user_deletion import detach_user_delete_references
from app.core.passkeys import (
    create_passkey_ceremony_token,
    parse_options_json,
    require_webauthn,
    resolve_origin_and_rp_id,
    verify_passkey_ceremony_token,
)
from app.core.permissions import (
    get_global_permissions_for_role,
    serialize_authorization_model,
    default_repository_role_for_global_role,
    normalize_repository_role_for_global_role,
)
from app.core.totp import (
    build_totp_uri,
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    verify_totp_code,
)
from app.config import settings
from app.utils.datetime_utils import serialize_datetime

logger = structlog.get_logger()
router = APIRouter()
OIDC_EXCHANGE_COOKIE_NAME = "oidc_exchange_grant"
OIDC_EXCHANGE_GRANT_EXPIRE_MINUTES = 5
OIDC_LINK_COOKIE_NAME = "oidc_link_grant"
# One cookie per started flow, so flows in several tabs do not replace each
# other's binding.
OIDC_BINDING_COOKIE_PREFIX = "oidc_tx_"
# Under https the cookies carry this prefix: the browser then takes them only
# from this host, not from a sibling subdomain.
OIDC_HOST_COOKIE_PREFIX = "__Host-"
OIDC_LOGIN_STATE_EXPIRE_MINUTES = 10
OIDC_GRANT_PURPOSE_LOGIN = "login"
OIDC_GRANT_PURPOSE_LINK = "link"
OIDC_BROWSER_MISMATCH = "backend.errors.auth.oidcBrowserMismatch"


# Pydantic models for request/response
class Token(BaseModel):
    access_token: Optional[str] = None
    token_type: Optional[str] = None
    expires_in: Optional[int] = None
    must_change_password: bool = False
    totp_required: bool = False
    login_challenge_token: Optional[str] = None


class UrlTokenRequest(BaseModel):
    remote_client_id: Optional[str] = None


class UrlTokenResponse(BaseModel):
    token: str
    expires_in: int


class AuthConfig(BaseModel):
    proxy_auth_enabled: bool
    insecure_no_auth_enabled: bool
    authentication_required: bool
    oidc_enabled: bool = False
    oidc_provider_name: Optional[str] = None
    oidc_disable_local_auth: bool = False
    oidc_link_supported: bool = False
    oidc_unlink_supported: bool = False
    oidc_account_linking_supported: bool = False
    proxy_auth_header: Optional[str] = None
    proxy_auth_role_header: Optional[str] = None
    proxy_auth_all_repositories_role_header: Optional[str] = None
    proxy_auth_email_header: Optional[str] = None
    proxy_auth_full_name_header: Optional[str] = None
    proxy_auth_health: dict


class LogoutResponse(BaseModel):
    message: str
    logout_url: Optional[str] = None


class AuthEventResponse(BaseModel):
    id: int
    event_type: str
    auth_source: str
    username: Optional[str] = None
    email: Optional[str] = None
    success: bool
    detail: Optional[str] = None
    actor_user_id: Optional[int] = None
    created_at: datetime


class OidcLinkStartRequest(BaseModel):
    return_to: Optional[str] = None


class OidcLinkStartResponse(BaseModel):
    authorization_url: str


class OidcLinkCompleteRequest(BaseModel):
    link_id: str


class OidcPendingLinkResponse(BaseModel):
    link_id: str
    username: str
    email: Optional[str] = None
    full_name: Optional[str] = None
    expires_at: datetime


class UserCreate(BaseModel):
    username: str
    password: BcryptPassword
    email: Optional[str] = None
    is_admin: bool = False
    role: Optional[str] = None


class UserUpdate(BaseModel):
    email: Optional[str] = None
    is_active: Optional[bool] = None
    is_admin: Optional[bool] = None
    role: Optional[str] = None


class PasswordChange(BaseModel):
    current_password: str
    new_password: BcryptPassword


class PasswordSetupCompleteResponse(BaseModel):
    must_change_password: bool = False


class TotpLoginVerification(BaseModel):
    login_challenge_token: str
    code: str


class TotpSetupRequest(BaseModel):
    current_password: str


class TotpEnableRequest(BaseModel):
    setup_token: str
    code: str


class TotpDisableRequest(BaseModel):
    current_password: str
    code: str


class TotpStatusResponse(BaseModel):
    enabled: bool
    recovery_codes_remaining: int = 0


class TotpSetupResponse(BaseModel):
    setup_token: str
    secret: str
    otpauth_uri: str
    recovery_codes: list[str]


class TotpEnableResponse(BaseModel):
    enabled: bool
    recovery_codes: list[str]


class PasskeyCredentialResponse(BaseModel):
    id: int
    name: str
    created_at: datetime
    last_used_at: Optional[datetime] = None

    class Config:
        from_attributes = True
        json_encoders = {datetime: lambda v: serialize_datetime(v)}


class PasskeyBeginRegistrationRequest(BaseModel):
    current_password: str


class PasskeyFinishRegistrationRequest(BaseModel):
    ceremony_token: str
    credential: dict
    name: Optional[str] = None


class PasskeyBeginRegistrationResponse(BaseModel):
    ceremony_token: str
    options: dict


class PasskeyBeginAuthenticationResponse(BaseModel):
    ceremony_token: str
    options: dict


class PasskeyFinishAuthenticationRequest(BaseModel):
    ceremony_token: str
    credential: dict


class UserResponse(BaseModel):
    id: int
    username: str
    full_name: Optional[str] = None
    deployment_type: Optional[str] = None
    enterprise_name: Optional[str] = None
    email: Optional[str] = None
    is_active: bool
    auth_source: str = "local"
    oidc_subject: Optional[str] = None
    role: str
    all_repositories_role: Optional[str] = None
    must_change_password: bool = False
    totp_enabled: bool = False
    passkey_count: int = 0
    last_login: Optional[datetime] = None
    created_at: datetime
    global_permissions: list[str] = []

    class Config:
        from_attributes = True
        json_encoders = {datetime: lambda v: serialize_datetime(v)}


class AuthorizationModelResponse(BaseModel):
    global_roles: list[dict]
    repository_roles: list[dict]
    global_permission_rules: dict[str, str]
    repository_action_rules: dict[str, str]
    assignable_repository_roles_by_global_role: dict[str, list[str]]


def _build_user_response(
    user: User,
    deployment_type: Optional[str] = None,
    enterprise_name: Optional[str] = None,
) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "full_name": getattr(user, "full_name", None),
        "deployment_type": deployment_type,
        "enterprise_name": enterprise_name,
        "email": getattr(user, "email", None),
        "is_active": user.is_active,
        "auth_source": getattr(user, "auth_source", "local"),
        "oidc_subject": getattr(user, "oidc_subject", None),
        "role": user.role,
        "all_repositories_role": getattr(user, "all_repositories_role", None),
        "must_change_password": getattr(user, "must_change_password", False),
        "totp_enabled": getattr(user, "totp_enabled", False),
        "passkey_count": len(getattr(user, "passkeys", []) or []),
        "last_login": getattr(user, "last_login", None),
        "created_at": user.created_at,
        "global_permissions": get_global_permissions_for_role(user.role),
    }


def _resolve_legacy_role(
    role: Optional[str],
    is_admin: Optional[bool],
) -> str:
    if role:
        return role
    if is_admin is not None:
        return "admin" if is_admin else "viewer"
    return "viewer"


def _get_totp_secret(user: User) -> Optional[str]:
    if not user.totp_enabled or not user.totp_secret_encrypted:
        return None
    return decrypt_secret(user.totp_secret_encrypted)


def _get_recovery_code_hashes(user: User) -> list[str]:
    if not user.totp_recovery_codes_hashes:
        return []
    try:
        data = json.loads(user.totp_recovery_codes_hashes)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, str)]


def _store_recovery_code_hashes(user: User, hashes: list[str]) -> None:
    user.totp_recovery_codes_hashes = json.dumps(hashes)


def _consume_recovery_code(user: User, code: str) -> bool:
    normalized_hash = hash_recovery_code(code)
    existing_hashes = _get_recovery_code_hashes(user)
    if normalized_hash not in existing_hashes:
        return False
    remaining = [item for item in existing_hashes if item != normalized_hash]
    _store_recovery_code_hashes(user, remaining)
    return True


def _use_up_recovery_code(db: Session, user: User, checked_hashes: str) -> bool:
    """Store what `_consume_recovery_code` left on `user`, only while the
    factor is enabled and its recovery codes are the ones it checked: a
    disable or another login may have committed meanwhile."""
    remaining = user.totp_recovery_codes_hashes
    db.expire(user, ["totp_recovery_codes_hashes"])
    stored = (
        db.query(User)
        .filter(
            User.id == user.id,
            User.totp_enabled.is_(True),
            User.totp_recovery_codes_hashes == checked_hashes,
        )
        .update({"totp_recovery_codes_hashes": remaining}, synchronize_session=False)
    )
    return stored == 1


def _matches_totp_or_recovery_code(user: User, code: str) -> bool:
    """`_verify_totp_or_recovery_code` without using the recovery code up."""
    totp_secret = _get_totp_secret(user)
    if totp_secret and verify_totp_code(totp_secret, code):
        return True
    return hash_recovery_code(code) in _get_recovery_code_hashes(user)


def _verify_totp_or_recovery_code(user: User, code: str) -> bool:
    totp_secret = _get_totp_secret(user)
    if totp_secret and verify_totp_code(totp_secret, code):
        return True
    return _consume_recovery_code(user, code)


def _ensure_local_password_user(user: User) -> None:
    if (
        settings.disable_authentication
        or settings.allow_insecure_no_auth
        or not user.password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.localPasswordRequired"},
        )


def _get_auth_settings_row(db: Session) -> Optional[SystemSettings]:
    return db.query(SystemSettings).first()


def _local_auth_disabled_for_oidc(settings_row: Optional[SystemSettings]) -> bool:
    return bool(
        settings_row
        and settings_row.oidc_enabled
        and settings_row.oidc_disable_local_auth
    )


def _ensure_local_login_allowed(settings_row: Optional[SystemSettings]) -> None:
    if _local_auth_disabled_for_oidc(settings_row):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.localLoginDisabled"},
        )


def _serialize_passkey_credential(credential: PasskeyCredential) -> dict:
    return {
        "id": credential.id,
        "name": credential.name,
        "created_at": credential.created_at,
        "last_used_at": credential.last_used_at,
    }


def _raise_passkey_verification_error(exc: Exception) -> None:
    message = str(exc).lower()
    detail_key = "backend.errors.auth.invalidPasskey"

    if "user verification is required" in message and "was not verified" in message:
        detail_key = "backend.errors.auth.passkeyUserVerificationRequired"

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"key": detail_key},
    ) from exc


def _record_auth_event(
    db: Session,
    *,
    event_type: str,
    auth_source: str,
    success: bool,
    username: Optional[str] = None,
    email: Optional[str] = None,
    detail: Optional[str] = None,
    actor_user_id: Optional[int] = None,
) -> None:
    db.add(
        AuthEvent(
            event_type=event_type,
            auth_source=auth_source,
            username=username,
            email=email,
            success=success,
            detail=detail,
            actor_user_id=actor_user_id,
        )
    )
    db.commit()


def _record_rate_limit_failure(
    db: Session,
    *,
    scope: str,
    subject: str,
    client_ip: str,
    policy,
    event_type: str,
    auth_source: str,
    username: Optional[str] = None,
    email: Optional[str] = None,
    detail: str,
) -> None:
    rate_limit_exception = record_auth_failure(
        db,
        scope=scope,
        subject=subject,
        client_ip=client_ip,
        policy=policy,
    )
    if rate_limit_exception is None:
        return

    _record_auth_event(
        db,
        event_type=event_type,
        auth_source=auth_source,
        success=False,
        username=username,
        email=email,
        detail=detail,
    )
    raise rate_limit_exception


def _clear_local_session_artifacts(user: User) -> None:
    user.auth_source = "local"
    user.oidc_last_id_token_encrypted = None


def _normalize_oidc_groups(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        group.strip().lower()
        for group in value
        if isinstance(group, str) and group.strip()
    ]


def _coerce_utc_datetime(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _prune_expired_oidc_artifacts(db: Session) -> None:
    now = datetime.now(timezone.utc)
    deleted_login_states = (
        db.query(OidcLoginState).filter(OidcLoginState.expires_at <= now).delete()
    )
    deleted_exchange_grants = (
        db.query(OidcExchangeGrant).filter(OidcExchangeGrant.expires_at <= now).delete()
    )
    if deleted_login_states or deleted_exchange_grants:
        db.commit()


def _create_oidc_login_state(
    db: Session,
    *,
    state_id: str,
    nonce: str,
    code_verifier: str,
    return_to: str,
    flow: str = "login",
    user_id: Optional[int] = None,
    browser_binding_hash: Optional[str] = None,
) -> OidcLoginState:
    state = OidcLoginState(
        state_id=state_id,
        nonce=nonce,
        code_verifier=code_verifier,
        return_to=return_to,
        flow=flow,
        user_id=user_id,
        browser_binding_hash=browser_binding_hash,
        expires_at=datetime.now(timezone.utc)
        + timedelta(minutes=OIDC_LOGIN_STATE_EXPIRE_MINUTES),
    )
    db.add(state)
    db.commit()
    db.refresh(state)
    return state


def _create_oidc_exchange_grant(
    db: Session,
    *,
    identity: dict[str, Any],
    id_token_hint: Optional[str],
    purpose: str = OIDC_GRANT_PURPOSE_LOGIN,
    user_id: Optional[int] = None,
) -> OidcExchangeGrant:
    grant = OidcExchangeGrant(
        grant_id=generate_oidc_state_id(),
        purpose=purpose,
        user_id=user_id,
        username=identity["username"],
        oidc_subject=identity.get("subject"),
        email=identity.get("email"),
        full_name=identity.get("full_name"),
        groups_json=json.dumps(_normalize_oidc_groups(identity.get("groups"))),
        role=identity.get("role"),
        all_repositories_role=identity.get("all_repositories_role"),
        id_token_hint_encrypted=(
            encrypt_secret(id_token_hint) if id_token_hint else None
        ),
        expires_at=datetime.now(timezone.utc)
        + timedelta(minutes=OIDC_EXCHANGE_GRANT_EXPIRE_MINUTES),
    )
    db.add(grant)
    db.commit()
    db.refresh(grant)
    return grant


def _find_oidc_exchange_grant(
    db: Session, *, grant_id: str, purpose: str
) -> Optional[OidcExchangeGrant]:
    """The unused, unexpired grant of this purpose, without claiming it."""
    grant = (
        db.query(OidcExchangeGrant)
        .filter(
            OidcExchangeGrant.grant_id == grant_id,
            OidcExchangeGrant.purpose == purpose,
        )
        .first()
    )
    if grant is None or grant.used_at is not None:
        return None
    expires_at = _coerce_utc_datetime(grant.expires_at)
    if expires_at is None or expires_at <= datetime.now(timezone.utc):
        return None
    return grant


def _claim_oidc_exchange_grant(
    db: Session, *, grant_id: str, purpose: str, commit: bool = True
) -> Optional[OidcExchangeGrant]:
    """Mark the grant used, once: of two requests holding the same grant only
    one gets it. With commit=False the claim is part of the caller's
    transaction and is undone by its rollback."""
    now = datetime.now(timezone.utc)
    claimed = (
        db.query(OidcExchangeGrant)
        .filter(
            OidcExchangeGrant.grant_id == grant_id,
            OidcExchangeGrant.purpose == purpose,
            OidcExchangeGrant.used_at.is_(None),
            OidcExchangeGrant.expires_at > now,
        )
        .update({OidcExchangeGrant.used_at: now}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        return None
    if commit:
        db.commit()
    else:
        db.flush()
    grant = (
        db.query(OidcExchangeGrant)
        .filter(OidcExchangeGrant.grant_id == grant_id)
        .populate_existing()
        .first()
    )
    return grant


def _build_oidc_exchange_identity(grant: OidcExchangeGrant) -> dict[str, Any]:
    identity: dict[str, Any] = {
        "username": grant.username,
        "subject": grant.oidc_subject,
        "email": grant.email,
        "full_name": grant.full_name,
        "groups": json.loads(grant.groups_json) if grant.groups_json else [],
        "role": grant.role,
        "all_repositories_role": grant.all_repositories_role,
    }
    if grant.id_token_hint_encrypted:
        identity["id_token_hint"] = decrypt_secret(grant.id_token_hint_encrypted)
    return identity


def _require_oidc_subject(identity: dict[str, Any]) -> str:
    subject = identity.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.oidcSubjectClaimMissing"},
        )
    return subject.strip()


def _find_user_by_oidc_subject(db: Session, subject: str) -> Optional[User]:
    return db.query(User).filter(User.oidc_subject == subject).first()


def _check_oidc_link_conflicts(
    db: Session, *, user: User, identity: dict[str, Any]
) -> str:
    """Refuse an identity or email that belongs to another account; returns
    the subject."""
    subject = _require_oidc_subject(identity)
    subject_user = _find_user_by_oidc_subject(db, subject)
    if subject_user is not None and subject_user.id != user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.auth.oidcIdentityConflict"},
        )

    incoming_email = identity.get("email")
    if incoming_email and user.email != incoming_email:
        existing_email_user = (
            db.query(User)
            .filter(User.email == incoming_email, User.id != user.id)
            .first()
        )
        if existing_email_user is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.auth.oidcEmailAlreadyInUse"},
            )
    return subject


def _link_oidc_identity_to_user(
    db: Session, *, user: User, identity: dict[str, Any], id_token_hint: Optional[str]
) -> User:
    subject = _check_oidc_link_conflicts(db, user=user, identity=identity)

    incoming_email = identity.get("email")
    if incoming_email and user.email != incoming_email:
        user.email = incoming_email

    incoming_full_name = identity.get("full_name")
    if incoming_full_name:
        user.full_name = incoming_full_name

    user.auth_source = "oidc"
    user.oidc_subject = subject
    if id_token_hint:
        user.oidc_last_id_token_encrypted = encrypt_secret(id_token_hint)
    user.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(user)
    return user


def _oidc_cookie_is_secure(request: Request) -> bool:
    return build_external_base_url(request).startswith("https://")


def _hash_oidc_browser_binding(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _oidc_host_cookie_name(request: Request, name: str) -> str:
    if _oidc_cookie_is_secure(request):
        return f"{OIDC_HOST_COOKIE_PREFIX}{name}"
    return name


def _oidc_binding_cookie_name(request: Request, state_id: str) -> str:
    return _oidc_host_cookie_name(request, f"{OIDC_BINDING_COOKIE_PREFIX}{state_id}")


def _oidc_link_cookie_name(request: Request) -> str:
    return _oidc_host_cookie_name(request, OIDC_LINK_COOKIE_NAME)


def _delete_oidc_cookie(request: Request, response: Response, name: str) -> None:
    # A __Host- cookie is only replaced by one that is Secure as well.
    response.delete_cookie(
        name, path="/", secure=_oidc_cookie_is_secure(request), httponly=True
    )


def _oidc_link_fingerprint(grant: OidcExchangeGrant) -> str:
    """Names a pending link without being its grant id: what the account saw
    is what it confirms."""
    return hashlib.sha256(f"link:{grant.grant_id}".encode("utf-8")).hexdigest()


def _set_oidc_binding_cookie(
    request: Request, response: Response, *, state_id: str, secret: str
) -> None:
    response.set_cookie(
        key=_oidc_binding_cookie_name(request, state_id),
        value=secret,
        httponly=True,
        samesite="lax",
        secure=_oidc_cookie_is_secure(request),
        max_age=OIDC_LOGIN_STATE_EXPIRE_MINUTES * 60,
        path="/",
    )


def _oidc_callback_is_from_starting_browser(
    request: Request, login_state: OidcLoginState
) -> bool:
    """A flow stored without a binding (started before this check existed)
    is refused: start it again."""
    expected = login_state.browser_binding_hash
    presented = request.cookies.get(
        _oidc_binding_cookie_name(request, login_state.state_id)
    )
    if not expected or not presented:
        return False
    return hmac.compare_digest(
        _hash_oidc_browser_binding(presented).encode("ascii"),
        expected.encode("ascii"),
    )


def _origin_from_url(value: str) -> Optional[str]:
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def _same_origin_candidates(request: Request) -> set[str]:
    expected_origin = build_external_base_url(request).rstrip("/")
    candidates = {expected_origin}
    parsed_expected = urlparse(expected_origin)
    if parsed_expected.scheme == "http" and parsed_expected.netloc:
        candidates.add(f"https://{parsed_expected.netloc}".rstrip("/"))
    return candidates


def _is_same_origin_request(request: Request) -> bool:
    header_value = request.headers.get("origin") or request.headers.get("referer")
    if not header_value:
        return False

    received_origin = _origin_from_url(header_value)
    if received_origin is None:
        return False

    received_origin_bytes = received_origin.encode("utf-8")
    return any(
        hmac.compare_digest(received_origin_bytes, expected_origin.encode("utf-8"))
        for expected_origin in _same_origin_candidates(request)
    )


def _find_oidc_login_state(
    db: Session, *, state_id: str, nonce: str
) -> Optional[OidcLoginState]:
    """The unused, unexpired login state, without consuming it."""
    state = db.query(OidcLoginState).filter(OidcLoginState.state_id == state_id).first()
    if state is None:
        return None
    if not hmac.compare_digest(state.nonce, nonce) or state.used_at is not None:
        return None
    expires_at = _coerce_utc_datetime(state.expires_at)
    if expires_at is None or expires_at <= datetime.now(timezone.utc):
        return None
    return state


def _consume_oidc_login_state(db: Session, login_state: OidcLoginState) -> bool:
    """Mark the state used, once: of two callbacks with the same state only
    one goes on."""
    now = datetime.now(timezone.utc)
    consumed = (
        db.query(OidcLoginState)
        .filter(
            OidcLoginState.id == login_state.id,
            OidcLoginState.used_at.is_(None),
        )
        .update({OidcLoginState.used_at: now}, synchronize_session=False)
    )
    db.commit()
    db.refresh(login_state)
    return consumed == 1


@router.get("/config", response_model=AuthConfig)
def get_auth_config():
    """Get authentication configuration for frontend"""
    from app.core.proxy_auth import inspect_proxy_auth_config

    proxy_auth_enabled = (
        settings.disable_authentication and not settings.allow_insecure_no_auth
    )
    oidc_settings = None
    proxy_auth_health = {"enabled": False, "warnings": []}

    db = next(get_db())
    try:
        oidc_settings = get_system_oidc_settings(db)
    finally:
        db.close()

    if proxy_auth_enabled:
        proxy_auth_health = inspect_proxy_auth_config()

    return {
        "proxy_auth_enabled": proxy_auth_enabled,
        "insecure_no_auth_enabled": settings.allow_insecure_no_auth,
        "authentication_required": not (
            settings.disable_authentication or settings.allow_insecure_no_auth
        ),
        "oidc_enabled": bool(oidc_settings),
        "oidc_provider_name": (
            (oidc_settings.oidc_provider_name or "Single sign-on")
            if oidc_settings
            else None
        ),
        "oidc_disable_local_auth": bool(
            oidc_settings and oidc_settings.oidc_disable_local_auth
        ),
        "oidc_link_supported": bool(oidc_settings),
        "oidc_unlink_supported": bool(oidc_settings),
        "oidc_account_linking_supported": bool(oidc_settings),
        "proxy_auth_header": (
            settings.proxy_auth_header if proxy_auth_enabled else None
        ),
        "proxy_auth_role_header": (
            settings.proxy_auth_role_header if proxy_auth_enabled else None
        ),
        "proxy_auth_all_repositories_role_header": (
            settings.proxy_auth_all_repositories_role_header
            if proxy_auth_enabled
            else None
        ),
        "proxy_auth_email_header": (
            settings.proxy_auth_email_header if proxy_auth_enabled else None
        ),
        "proxy_auth_full_name_header": (
            settings.proxy_auth_full_name_header if proxy_auth_enabled else None
        ),
        "proxy_auth_health": proxy_auth_health,
    }


@router.get("/authorization-model", response_model=AuthorizationModelResponse)
def get_authorization_model():
    """Expose the backend authorization model as the source of truth for the frontend."""
    return serialize_authorization_model()


# A password login ran on the event loop from its rate-limit check to the record
# of its outcome with nothing in between. In a worker thread, logins would
# overlap there: a burst of guesses could all pass the check before the first
# failure is recorded. They take turns instead, in the order they arrive, as
# they did on the loop; the loop stays free meanwhile. One lock, for the
# running loop; a new loop (a restart in the same process) gets a new one.
_password_login_turn_of_loop: tuple = (lambda: None, None)


def _password_login_turn() -> asyncio.Lock:
    global _password_login_turn_of_loop
    loop = asyncio.get_running_loop()
    loop_of_turn, turn = _password_login_turn_of_loop
    if loop_of_turn() is not loop:
        turn = asyncio.Lock()
        _password_login_turn_of_loop = (weakref.ref(loop), turn)
    return turn


@router.post("/login", response_model=Token)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """Authenticate user and return access token"""
    # In a thread: the bcrypt comparison, and the queries, which would
    # otherwise wait for a connection on the loop. A login that is cancelled
    # keeps its turn until the thread is done with it.
    async with _password_login_turn():
        return await run_off_loop(
            functools.partial(
                ends_read_on_return(_password_login),
                request=request,
                form_data=form_data,
                db=db,
            )
        )


def _password_login(
    request: Request, form_data: OAuth2PasswordRequestForm, db: Session
):
    _ensure_local_login_allowed(_get_auth_settings_row(db))
    client_ip = get_request_client_ip(request)
    password_subject = form_data.username.strip().lower() or "unknown"
    enforce_auth_rate_limit(
        db,
        scope="password_login",
        subject=password_subject,
        client_ip=client_ip,
        policy=get_password_login_policy(),
    )
    user = authenticate_user(db, form_data.username, form_data.password)
    if not user:
        logger.warning("Failed login attempt", username=form_data.username)
        _record_rate_limit_failure(
            db,
            scope="password_login",
            subject=password_subject,
            client_ip=client_ip,
            policy=get_password_login_policy(),
            event_type="local_login_rate_limited",
            auth_source="local",
            username=form_data.username,
            detail="backend.errors.auth.incorrectCredentials",
        )
        _record_auth_event(
            db,
            event_type="local_login_failed",
            auth_source="local",
            success=False,
            username=form_data.username,
            detail="backend.errors.auth.incorrectCredentials",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.incorrectCredentials"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.inactiveUser"},
        )

    # As read with the checked password: the cleanup may commit, and the user
    # would be read again after it.
    totp_enabled = user.totp_enabled
    clear_auth_rate_limit(
        db,
        scope="password_login",
        subject=password_subject,
        client_ip=client_ip,
    )

    if totp_enabled:
        challenge_token = create_login_challenge_token(user.username)
        logger.info("Password verified, awaiting TOTP", username=user.username)
        return {
            "totp_required": True,
            "login_challenge_token": challenge_token,
            "must_change_password": user.must_change_password,
        }

    _clear_local_session_artifacts(user)
    user.last_login = datetime.now(timezone.utc)
    db.commit()

    access_token, expires_in = start_login_session(db, user)

    logger.info("User logged in successfully", username=user.username)
    _record_auth_event(
        db,
        event_type="local_login_succeeded",
        auth_source="local",
        success=True,
        username=user.username,
        email=user.email,
        actor_user_id=user.id,
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "must_change_password": user.must_change_password,
    }


def _resolve_oidc_role(identity: dict[str, Any], settings_row: SystemSettings) -> str:
    admin_groups = {
        group.strip().lower()
        for group in (settings_row.oidc_admin_groups or "").split(",")
        if group.strip()
    }
    identity_groups = set(_normalize_oidc_groups(identity.get("groups")))
    in_admin_group = bool(admin_groups) and not identity_groups.isdisjoint(admin_groups)

    candidate = identity.get("role")
    if candidate in {"viewer", "operator", "admin"}:
        if candidate == "admin" and not in_admin_group:
            logger.warning(
                "Ignoring OIDC admin role claim without matching admin group allow-list",
                username=identity.get("username"),
                subject=identity.get("subject"),
                configured_groups=sorted(admin_groups),
                identity_groups=sorted(identity_groups),
            )
            # fall through to group-based / default resolution below
        else:
            return candidate

    # Membership in an allow-listed admin group grants admin even without a role
    # claim (the common "admin via group" pattern — e.g. IdP-managed groups).
    if in_admin_group:
        return "admin"
    return (settings_row.oidc_default_role or "viewer").strip() or "viewer"


def _resolve_oidc_all_repositories_role(
    identity: dict[str, Any], global_role: str, settings_row: SystemSettings
) -> str:
    candidate = identity.get("all_repositories_role")
    if candidate:
        return normalize_repository_role_for_global_role(global_role, candidate)
    configured_default = (
        settings_row.oidc_default_all_repositories_role
        or default_repository_role_for_global_role(global_role)
    )
    return normalize_repository_role_for_global_role(global_role, configured_default)


def _find_user_for_oidc_identity(
    db: Session, *, username: str, subject: Optional[str]
) -> Optional[User]:
    if subject:
        subject_user = db.query(User).filter(User.oidc_subject == subject).first()
        if subject_user is not None:
            return subject_user
    return db.query(User).filter(User.username == username).first()


def _clone_template_permissions(
    db: Session, *, source_user: User, target_user: User
) -> None:
    template_permissions = (
        db.query(UserRepositoryPermission)
        .filter(UserRepositoryPermission.user_id == source_user.id)
        .all()
    )
    for permission in template_permissions:
        db.add(
            UserRepositoryPermission(
                user_id=target_user.id,
                repository_id=permission.repository_id,
                role=permission.role,
            )
        )


def _provision_oidc_user(
    db: Session, settings_row: SystemSettings, identity: dict[str, Any]
) -> User:
    username = identity.get("username")
    if not username:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.oidcUsernameClaimMissing"},
        )

    subject = _require_oidc_subject(identity)
    user = _find_user_for_oidc_identity(db, username=username, subject=subject)
    if user is not None and not user.oidc_subject and user.auth_source != "oidc":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.auth.oidcAccountLinkRequired"},
        )
    if (
        user is not None
        and subject
        and user.oidc_subject
        and not hmac.compare_digest(user.oidc_subject, subject)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.auth.oidcIdentityConflict"},
        )
    if user is None:
        new_user_mode = (
            settings_row.oidc_new_user_mode or "viewer"
        ).strip() or "viewer"
        if new_user_mode == "deny":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"key": "backend.errors.auth.oidcUserAccessDenied"},
            )

        template_user = None
        if new_user_mode == "template":
            template_username = settings_row.oidc_new_user_template_username
            template_user = (
                db.query(User).filter(User.username == template_username).first()
                if template_username
                else None
            )
            if template_user is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"key": "backend.errors.auth.oidcTemplateUserNotFound"},
                )

        role = _resolve_oidc_role(identity, settings_row)
        all_repositories_role = _resolve_oidc_all_repositories_role(
            identity, role, settings_row
        )
        requested_email = identity.get("email")
        existing_email_user = (
            db.query(User).filter(User.email == requested_email).first()
            if requested_email
            else None
        )
        if existing_email_user is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.auth.oidcEmailAlreadyInUse"},
            )
        user = User(
            username=username,
            password_hash="",
            email=requested_email,
            full_name=identity.get("full_name"),
            auth_source="oidc",
            oidc_subject=subject,
            role=role,
            all_repositories_role=all_repositories_role,
            is_active=new_user_mode != "pending",
            must_change_password=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        if new_user_mode == "template":
            user.role = template_user.role
            user.all_repositories_role = normalize_repository_role_for_global_role(
                template_user.role,
                template_user.all_repositories_role
                or default_repository_role_for_global_role(template_user.role),
            )
            _clone_template_permissions(db, source_user=template_user, target_user=user)
            db.commit()
            db.refresh(user)

        if new_user_mode == "pending":
            _record_auth_event(
                db,
                event_type="oidc_user_pending",
                auth_source="oidc",
                success=False,
                username=username,
                email=identity.get("email"),
                detail="backend.errors.auth.oidcPendingApproval",
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"key": "backend.errors.auth.oidcPendingApproval"},
            )
        _record_auth_event(
            db,
            event_type="oidc_user_provisioned",
            auth_source="oidc",
            success=True,
            username=username,
            email=identity.get("email"),
            detail=f"mode:{new_user_mode}",
        )

    if not user.is_active:
        _record_auth_event(
            db,
            event_type="oidc_user_denied",
            auth_source="oidc",
            success=False,
            username=username,
            email=identity.get("email"),
            detail="backend.errors.auth.inactiveUser",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.inactiveUser"},
        )

    # Re-resolve the role from the IdP on each login when it carries role info —
    # a role claim OR groups. Group membership is now a role source (admin via
    # group), so an existing user's role must sync from groups too, not only from
    # a role claim; otherwise a pre-existing user never gains/loses admin.
    if identity.get("role") or identity.get("groups"):
        role = _resolve_oidc_role(identity, settings_row)
        # Never demote the last active admin — that would leave the instance with
        # no administrator and lock everyone out.
        if user.role == "admin" and role != "admin":
            other_admins = (
                db.query(User)
                .filter(
                    User.role == "admin",
                    User.is_active.is_(True),
                    User.id != user.id,
                )
                .count()
            )
            if other_admins == 0:
                logger.warning(
                    "Refusing to demote the last active admin via OIDC role sync",
                    username=user.username,
                )
                role = "admin"
        user.role = role
    else:
        role = user.role

    if identity.get("all_repositories_role"):
        user.all_repositories_role = _resolve_oidc_all_repositories_role(
            identity, role, settings_row
        )
    else:
        user.all_repositories_role = normalize_repository_role_for_global_role(
            role,
            user.all_repositories_role or default_repository_role_for_global_role(role),
        )

    incoming_email = identity.get("email")
    if incoming_email and user.email != incoming_email:
        existing_email_user = (
            db.query(User).filter(User.email == incoming_email).first()
        )
        if existing_email_user is not None and existing_email_user.id != user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.auth.oidcEmailAlreadyInUse"},
            )
        user.email = incoming_email

    incoming_full_name = identity.get("full_name")
    if incoming_full_name:
        user.full_name = incoming_full_name

    user.auth_source = "oidc"
    if subject:
        user.oidc_subject = subject
    if identity.get("id_token_hint"):
        user.oidc_last_id_token_encrypted = encrypt_secret(identity["id_token_hint"])

    user.last_login = datetime.now(timezone.utc)
    db.commit()
    db.refresh(user)
    return user


OIDC_PROVIDER_UNAVAILABLE = "backend.errors.auth.oidcProviderUnavailable"


async def _create_oidc_authorization_url(
    request: Request,
    db: Session,
    *,
    return_to: Optional[str],
    flow: str,
    user_id: Optional[int] = None,
) -> tuple[str, str, str]:
    """Returns the provider URL, the state id and the secret that binds the
    flow to this browser; the caller sets it as a cookie on its response."""
    settings_row = get_system_oidc_settings(db)
    if settings_row is None or not settings_row.oidc_client_secret_encrypted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.auth.oidcNotConfigured"},
        )

    _prune_expired_oidc_artifacts(db)
    try:
        provider = await discover_oidc_configuration(
            request,
            settings_row,
            decrypt_secret(settings_row.oidc_client_secret_encrypted),
        )
    except httpx.HTTPError as exc:
        # The identity provider did not answer or refused discovery: its
        # address or availability, not a Borg UI fault (dashboard d4bc7dbf7cd21568).
        logger.warning("OIDC discovery failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"key": OIDC_PROVIDER_UNAVAILABLE},
        ) from exc
    nonce = generate_oidc_nonce()
    state_id = generate_oidc_state_id()
    code_verifier = generate_pkce_code_verifier()
    binding_secret = secrets.token_urlsafe(32)
    _create_oidc_login_state(
        db,
        state_id=state_id,
        nonce=nonce,
        code_verifier=code_verifier,
        return_to=resolve_post_login_url(request, return_to),
        flow=flow,
        user_id=user_id,
        browser_binding_hash=_hash_oidc_browser_binding(binding_secret),
    )
    state = create_oidc_state_token(state_id=state_id, nonce=nonce)
    authorization_url = build_authorization_url(
        provider,
        state=state,
        nonce=nonce,
        code_challenge=generate_pkce_code_challenge(code_verifier),
    )
    return authorization_url, state_id, binding_secret


async def _begin_oidc_flow(
    request: Request,
    db: Session,
    *,
    return_to: Optional[str],
    flow: str,
    user_id: Optional[int] = None,
) -> RedirectResponse:
    try:
        (
            authorization_url,
            state_id,
            binding_secret,
        ) = await _create_oidc_authorization_url(
            request,
            db,
            return_to=return_to,
            flow=flow,
            user_id=user_id,
        )
    except HTTPException as exc:
        # A browser navigation: send it back to the page with the reason.
        if exc.detail != {"key": OIDC_PROVIDER_UNAVAILABLE}:
            raise
        return RedirectResponse(
            encode_oidc_error_redirect(
                resolve_post_login_url(request, return_to),
                error_key=OIDC_PROVIDER_UNAVAILABLE,
            ),
            status_code=status.HTTP_302_FOUND,
        )
    redirect_response = RedirectResponse(
        authorization_url,
        status_code=status.HTTP_302_FOUND,
    )
    _set_oidc_binding_cookie(
        request, redirect_response, state_id=state_id, secret=binding_secret
    )
    return redirect_response


@router.get("/oidc/login")
async def begin_oidc_login(
    request: Request,
    return_to: Optional[str] = None,
    db: Session = Depends(get_db),
):
    return await _begin_oidc_flow(
        request,
        db,
        return_to=return_to,
        flow="login",
    )


@router.get("/oidc/link")
async def begin_oidc_account_link(
    request: Request,
    return_to: Optional[str] = None,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    if current_user.oidc_subject:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.oidcAlreadyLinked"},
        )
    return await _begin_oidc_flow(
        request,
        db,
        return_to=return_to,
        flow="link",
        user_id=current_user.id,
    )


@router.post("/oidc/link", response_model=OidcLinkStartResponse)
async def begin_oidc_account_link_api(
    payload: OidcLinkStartRequest,
    request: Request,
    response: Response,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    if current_user.oidc_subject:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.oidcAlreadyLinked"},
        )
    authorization_url, state_id, binding_secret = await _create_oidc_authorization_url(
        request,
        db,
        return_to=payload.return_to,
        flow="link",
        user_id=current_user.id,
    )
    _set_oidc_binding_cookie(
        request, response, state_id=state_id, secret=binding_secret
    )
    return {"authorization_url": authorization_url}


@router.get("/oidc/callback")
async def complete_oidc_login(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
):
    settings_row = get_system_oidc_settings(db)
    default_return_to = resolve_post_login_url(request, None)
    if settings_row is None or not settings_row.oidc_client_secret_encrypted:
        return RedirectResponse(
            encode_oidc_error_redirect(
                default_return_to,
                error_key="backend.errors.auth.oidcNotConfigured",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    verified_state = verify_oidc_state_token(state or "")
    login_state = (
        _find_oidc_login_state(
            db,
            state_id=verified_state["state_id"],
            nonce=verified_state["nonce"],
        )
        if verified_state is not None
        else None
    )
    # Only the browser that started the flow may end it, with a code or with
    # the provider's refusal. Anyone else leaves the flow as it is.
    from_starting_browser = (
        login_state is not None
        and _oidc_callback_is_from_starting_browser(request, login_state)
    )

    if error:
        cancelled_response = RedirectResponse(
            encode_oidc_error_redirect(
                resolve_post_login_url(request, login_state.return_to)
                if from_starting_browser
                else default_return_to,
                error_key="backend.errors.auth.oidcAuthenticationCancelled",
            ),
            status_code=status.HTTP_302_FOUND,
        )
        if from_starting_browser:
            _consume_oidc_login_state(db, login_state)
            _delete_oidc_cookie(
                request,
                cancelled_response,
                _oidc_binding_cookie_name(request, login_state.state_id),
            )
        return cancelled_response

    if login_state is None or not code:
        return RedirectResponse(
            encode_oidc_error_redirect(
                default_return_to,
                error_key="backend.errors.auth.invalidOrExpiredToken",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if not from_starting_browser:
        # Logged, not stored: this answer needs no sign-in and no cookie.
        logger.warning("OIDC callback refused: not the browser that started it")
        return RedirectResponse(
            encode_oidc_error_redirect(
                default_return_to, error_key=OIDC_BROWSER_MISMATCH
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if not _consume_oidc_login_state(db, login_state):
        return RedirectResponse(
            encode_oidc_error_redirect(
                default_return_to,
                error_key="backend.errors.auth.invalidOrExpiredToken",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    return_to = resolve_post_login_url(request, login_state.return_to)
    binding_cookie_name = _oidc_binding_cookie_name(request, login_state.state_id)

    def redirect(url: str) -> RedirectResponse:
        # The flow is spent: its binding cookie goes with every answer.
        response = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
        _delete_oidc_cookie(request, response, binding_cookie_name)
        return response

    try:
        provider = await discover_oidc_configuration(
            request,
            settings_row,
            decrypt_secret(settings_row.oidc_client_secret_encrypted),
        )
        token_response = await exchange_code_for_tokens(
            provider, code=code, code_verifier=login_state.code_verifier
        )
        id_token = token_response.get("id_token")
        if not isinstance(id_token, str):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"key": "backend.errors.auth.oidcIdTokenInvalid"},
            )
        id_claims = await verify_id_token(
            provider,
            id_token,
            nonce=verified_state["nonce"],
        )
        userinfo_claims = {}
        access_token = token_response.get("access_token")
        if isinstance(access_token, str) and provider.userinfo_endpoint:
            userinfo_claims = await fetch_userinfo(provider, access_token)
        identity = normalize_oidc_identity(
            merge_claim_sets(id_claims, userinfo_claims),
            provider,
        )
        identity["subject"] = id_claims["sub"]
        if not identity.get("username"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"key": "backend.errors.auth.oidcUsernameClaimMissing"},
            )
        if login_state.flow == "link":
            if login_state.user_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
                )
            link_user = db.query(User).filter(User.id == login_state.user_id).first()
            if link_user is None or not link_user.is_active:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"key": "backend.errors.auth.inactiveUser"},
                )
            if link_user.oidc_subject:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"key": "backend.errors.auth.oidcAlreadyLinked"},
                )
            # Nothing is linked here: this request carries no proof of who is
            # at the browser. The account's own session confirms the link in
            # POST /oidc/link/complete; the conflict check is repeated there.
            _check_oidc_link_conflicts(db, user=link_user, identity=identity)
            link_grant = _create_oidc_exchange_grant(
                db,
                identity=identity,
                id_token_hint=id_token,
                purpose=OIDC_GRANT_PURPOSE_LINK,
                user_id=link_user.id,
            )
            _record_auth_event(
                db,
                event_type="oidc_account_link_pending",
                auth_source="oidc",
                success=True,
                username=link_user.username,
                email=identity.get("email"),
                actor_user_id=link_user.id,
            )
            pending_response = redirect(
                append_redirect_params(return_to, {"oidc_link": "pending"})
            )
            pending_response.set_cookie(
                key=_oidc_link_cookie_name(request),
                value=link_grant.grant_id,
                httponly=True,
                samesite="lax",
                secure=_oidc_cookie_is_secure(request),
                max_age=OIDC_EXCHANGE_GRANT_EXPIRE_MINUTES * 60,
                path="/",
            )
            return pending_response
        _record_auth_event(
            db,
            event_type="oidc_callback_success",
            auth_source="oidc",
            success=True,
            username=identity.get("username"),
            email=identity.get("email"),
        )
        exchange_grant = _create_oidc_exchange_grant(
            db,
            identity=identity,
            id_token_hint=id_token,
        )
        redirect_response = redirect(encode_oidc_complete_redirect(return_to))
        redirect_response.set_cookie(
            key=_oidc_host_cookie_name(request, OIDC_EXCHANGE_COOKIE_NAME),
            value=exchange_grant.grant_id,
            httponly=True,
            samesite="lax",
            secure=_oidc_cookie_is_secure(request),
            max_age=OIDC_EXCHANGE_GRANT_EXPIRE_MINUTES * 60,
            path="/",
        )
        return redirect_response
    except HTTPException as exc:
        _record_auth_event(
            db,
            event_type="oidc_callback_failed",
            auth_source="oidc",
            success=False,
            detail=(
                exc.detail.get("key")
                if isinstance(exc.detail, dict)
                else str(exc.detail)
            ),
        )
        error_key = (
            exc.detail.get("key")
            if isinstance(exc.detail, dict)
            else "backend.errors.auth.oidcAuthenticationFailed"
        )
        return redirect(encode_oidc_error_redirect(return_to, error_key=error_key))
    except Exception:
        # Without this the only trace of an unexpected failure is the generic
        # error key in the redirect, which makes the callback undebuggable.
        logger.exception("OIDC callback failed", flow=login_state.flow)
        _record_auth_event(
            db,
            event_type="oidc_callback_failed",
            auth_source="oidc",
            success=False,
            detail="backend.errors.auth.oidcAuthenticationFailed",
        )
        return redirect(
            encode_oidc_error_redirect(
                return_to,
                error_key="backend.errors.auth.oidcAuthenticationFailed",
            )
        )


@router.post("/oidc/exchange", response_model=Token)
async def exchange_oidc_login(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    settings_row = get_system_oidc_settings(db)
    if settings_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.auth.oidcNotConfigured"},
        )

    if not _is_same_origin_request(request):
        _record_auth_event(
            db,
            event_type="oidc_exchange_failed",
            auth_source="oidc",
            success=False,
            detail="backend.errors.auth.invalidAuthentication",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.invalidAuthentication"},
        )

    grant_id = request.cookies.get(
        _oidc_host_cookie_name(request, OIDC_EXCHANGE_COOKIE_NAME)
    )
    if not grant_id:
        _record_auth_event(
            db,
            event_type="oidc_exchange_failed",
            auth_source="oidc",
            success=False,
            detail="backend.errors.auth.invalidOrExpiredToken",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )

    _prune_expired_oidc_artifacts(db)
    exchange_grant = _claim_oidc_exchange_grant(
        db, grant_id=grant_id, purpose=OIDC_GRANT_PURPOSE_LOGIN
    )
    if exchange_grant is None:
        _record_auth_event(
            db,
            event_type="oidc_exchange_failed",
            auth_source="oidc",
            success=False,
            detail="backend.errors.auth.invalidOrExpiredToken",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )

    identity = _build_oidc_exchange_identity(exchange_grant)

    user = _provision_oidc_user(db, settings_row, identity)
    _delete_oidc_cookie(
        request, response, _oidc_host_cookie_name(request, OIDC_EXCHANGE_COOKIE_NAME)
    )
    access_token, expires_in = start_login_session(db, user)
    _record_auth_event(
        db,
        event_type="oidc_login_succeeded",
        auth_source="oidc",
        success=True,
        username=user.username,
        email=user.email,
        actor_user_id=user.id,
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "must_change_password": user.must_change_password,
    }


def _pending_oidc_link_grant(
    request: Request, db: Session, current_user: User
) -> OidcExchangeGrant:
    """The link grant this browser holds, if it is this account's.

    A missing or expired grant is a 410, not a 401: the login session is
    fine, and the frontend ends it on a 401."""
    grant_id = request.cookies.get(_oidc_link_cookie_name(request))
    grant = (
        _find_oidc_exchange_grant(
            db, grant_id=grant_id, purpose=OIDC_GRANT_PURPOSE_LINK
        )
        if grant_id
        else None
    )
    if grant is None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )
    if grant.user_id is None or grant.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.oidcLinkOtherAccount"},
        )
    return grant


@router.get("/oidc/link/pending", response_model=OidcPendingLinkResponse)
def get_pending_oidc_account_link(
    request: Request,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    """The identity waiting to be linked, for the account to confirm."""
    grant = _pending_oidc_link_grant(request, db, current_user)
    return {
        "link_id": _oidc_link_fingerprint(grant),
        "username": grant.username,
        "email": grant.email,
        "full_name": grant.full_name,
        "expires_at": _coerce_utc_datetime(grant.expires_at),
    }


@router.post("/oidc/link/complete")
def complete_oidc_account_link(
    payload: OidcLinkCompleteRequest,
    request: Request,
    response: Response,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    """Link the identity the provider returned to this browser. Asked for by
    the signed-in account that started the link, from this origin."""

    def refuse(status_code: int, key: str) -> HTTPException:
        db.rollback()
        _record_auth_event(
            db,
            event_type="oidc_account_link_failed",
            auth_source="oidc",
            success=False,
            username=current_user.username,
            detail=key,
            actor_user_id=current_user.id,
        )
        return HTTPException(status_code=status_code, detail={"key": key})

    if get_system_oidc_settings(db) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.auth.oidcNotConfigured"},
        )
    if not _is_same_origin_request(request):
        raise refuse(
            status.HTTP_403_FORBIDDEN, "backend.errors.auth.invalidAuthentication"
        )
    _prune_expired_oidc_artifacts(db)
    try:
        grant = _pending_oidc_link_grant(request, db, current_user)
    except HTTPException as exc:
        raise refuse(exc.status_code, exc.detail["key"]) from exc
    # The pending link the account was shown, not one that took its place
    # in the cookie since (a second flow in another tab).
    if not hmac.compare_digest(
        _oidc_link_fingerprint(grant).encode("ascii"),
        payload.link_id.encode("utf-8"),
    ):
        raise refuse(
            status.HTTP_409_CONFLICT, "backend.errors.auth.invalidOrExpiredToken"
        )
    if current_user.oidc_subject:
        raise refuse(
            status.HTTP_400_BAD_REQUEST, "backend.errors.auth.oidcAlreadyLinked"
        )

    # The claim and the link are one transaction: a refused link leaves the
    # grant unused, and a grant is never spent without its link.
    claimed = _claim_oidc_exchange_grant(
        db, grant_id=grant.grant_id, purpose=OIDC_GRANT_PURPOSE_LINK, commit=False
    )
    if claimed is None:
        raise refuse(status.HTTP_410_GONE, "backend.errors.auth.invalidOrExpiredToken")
    identity = _build_oidc_exchange_identity(claimed)
    try:
        linked_user = _link_oidc_identity_to_user(
            db,
            user=current_user,
            identity=identity,
            id_token_hint=identity.get("id_token_hint"),
        )
    except HTTPException as exc:
        key = exc.detail["key"] if isinstance(exc.detail, dict) else str(exc.detail)
        raise refuse(exc.status_code, key) from exc

    _delete_oidc_cookie(request, response, _oidc_link_cookie_name(request))
    _record_auth_event(
        db,
        event_type="oidc_account_linked",
        auth_source="oidc",
        success=True,
        username=linked_user.username,
        email=linked_user.email,
        actor_user_id=linked_user.id,
    )
    return {"message": "backend.success.auth.oidcLinked"}


@router.delete("/oidc/link/pending")
def cancel_pending_oidc_account_link(
    request: Request,
    response: Response,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    """Drop the pending link of this browser and account, if there is one."""
    try:
        grant = _pending_oidc_link_grant(request, db, current_user)
    except HTTPException:
        grant = None
    if grant is not None:
        _claim_oidc_exchange_grant(
            db, grant_id=grant.grant_id, purpose=OIDC_GRANT_PURPOSE_LINK
        )
    _delete_oidc_cookie(request, response, _oidc_link_cookie_name(request))
    return {"message": "backend.success.auth.oidcLinkCancelled"}


@router.post("/oidc/unlink")
@router.delete("/oidc/link")
async def unlink_oidc_account(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    settings_row = get_system_oidc_settings(db)
    if settings_row and settings_row.oidc_disable_local_auth:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.oidcCannotUnlinkWhenLocalAuthDisabled"},
        )
    if not current_user.oidc_subject:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.oidcNotLinked"},
        )
    if not current_user.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.localPasswordRequired"},
        )

    current_user.auth_source = "local"
    current_user.oidc_subject = None
    current_user.oidc_last_id_token_encrypted = None
    current_user.updated_at = datetime.now(timezone.utc)
    # A sign-in method removed: sessions it may have started end with it.
    end_user_sessions(db, current_user.id, current_session_id(request))
    db.commit()
    _record_auth_event(
        db,
        event_type="oidc_account_unlinked",
        auth_source="local",
        success=True,
        username=current_user.username,
        email=current_user.email,
        actor_user_id=current_user.id,
    )
    return {"message": "backend.success.auth.oidcUnlinked"}


@router.post("/login/totp", response_model=Token)
async def complete_login_with_totp(
    request: Request,
    payload: TotpLoginVerification,
    db: Session = Depends(get_db),
):
    _ensure_local_login_allowed(_get_auth_settings_row(db))
    client_ip = get_request_client_ip(request)
    username = verify_login_challenge_token(payload.login_challenge_token)
    totp_subject = (username or "unknown").strip().lower() or "unknown"
    enforce_auth_rate_limit(
        db,
        scope="totp_login",
        subject=totp_subject,
        client_ip=client_ip,
        policy=get_totp_login_policy(),
    )
    if not username:
        _record_rate_limit_failure(
            db,
            scope="totp_login",
            subject=totp_subject,
            client_ip=client_ip,
            policy=get_totp_login_policy(),
            event_type="totp_login_rate_limited",
            auth_source="local",
            detail="backend.errors.auth.invalidOrExpiredToken",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )

    user = db.query(User).filter(User.username == username).first()
    if not user or not user.is_active or not user.totp_enabled:
        _record_rate_limit_failure(
            db,
            scope="totp_login",
            subject=totp_subject,
            client_ip=client_ip,
            policy=get_totp_login_policy(),
            event_type="totp_login_rate_limited",
            auth_source="local",
            username=username,
            detail="backend.errors.auth.invalidTotpCode",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidTotpCode"},
        )

    checked_recovery_hashes = user.totp_recovery_codes_hashes
    verified = _verify_totp_or_recovery_code(user, payload.code)
    if verified and user.totp_recovery_codes_hashes != checked_recovery_hashes:
        verified = _use_up_recovery_code(db, user, checked_recovery_hashes)
    if not verified:
        db.commit()
        _record_rate_limit_failure(
            db,
            scope="totp_login",
            subject=totp_subject,
            client_ip=client_ip,
            policy=get_totp_login_policy(),
            event_type="totp_login_rate_limited",
            auth_source="local",
            username=username,
            email=user.email,
            detail="backend.errors.auth.invalidTotpCode",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidTotpCode"},
        )

    clear_auth_rate_limit(
        db,
        scope="totp_login",
        subject=totp_subject,
        client_ip=client_ip,
    )
    _clear_local_session_artifacts(user)
    user.last_login = datetime.now(timezone.utc)
    db.commit()

    access_token, expires_in = start_login_session(db, user)

    logger.info("User completed TOTP login successfully", username=user.username)
    _record_auth_event(
        db,
        event_type="totp_login_succeeded",
        auth_source="local",
        success=True,
        username=user.username,
        email=user.email,
        actor_user_id=user.id,
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "must_change_password": user.must_change_password,
    }


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Logout user (client should discard token)"""
    logger.info("User logged out", username=current_user.username)
    settings_row = get_system_oidc_settings(db)
    logout_url: Optional[str] = None
    id_token_hint: Optional[str] = None

    if current_user.auth_source == "oidc" and current_user.oidc_last_id_token_encrypted:
        try:
            id_token_hint = decrypt_secret(current_user.oidc_last_id_token_encrypted)
        except Exception:
            logger.warning(
                "Failed to decrypt stored OIDC id_token for logout hint",
                username=current_user.username,
            )

    if (
        current_user.auth_source == "oidc"
        and id_token_hint
        and settings_row
        and settings_row.oidc_client_secret_encrypted
    ):
        try:
            provider = await discover_oidc_configuration(
                request,
                settings_row,
                decrypt_secret(settings_row.oidc_client_secret_encrypted),
            )
            logout_url = build_end_session_url(
                provider, request, id_token_hint=id_token_hint
            )
        except Exception:
            logger.warning(
                "Failed to build OIDC end-session URL",
                username=current_user.username,
            )

    if current_user.oidc_last_id_token_encrypted is not None:
        current_user.oidc_last_id_token_encrypted = None
    end_login_session(db, current_user, current_session_id(request))
    db.commit()

    _record_auth_event(
        db,
        event_type="logout",
        auth_source=current_user.auth_source or "local",
        success=True,
        username=current_user.username,
        email=current_user.email,
        actor_user_id=current_user.id,
    )

    return {
        "message": "backend.success.auth.loggedOut",
        "logout_url": logout_url,
    }


@router.get("/events", response_model=list[AuthEventResponse])
def list_auth_events(
    limit: int = 50,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    safe_limit = max(1, min(limit, 200))
    events = (
        db.query(AuthEvent)
        .order_by(AuthEvent.created_at.desc(), AuthEvent.id.desc())
        .limit(safe_limit)
        .all()
    )
    logger.info("Auth events viewed", username=current_user.username, limit=safe_limit)
    return [
        {
            "id": event.id,
            "event_type": event.event_type,
            "auth_source": event.auth_source,
            "username": event.username,
            "email": event.email,
            "success": event.success,
            "detail": event.detail,
            "actor_user_id": event.actor_user_id,
            "created_at": event.created_at,
        }
        for event in events
    ]


@router.get("/me", response_model=UserResponse)
def get_current_user_info(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get current user information"""
    settings_row = db.query(SystemSettings).first()
    deployment_type = settings_row.deployment_type if settings_row else "individual"
    enterprise_name = settings_row.enterprise_name if settings_row else None
    return _build_user_response(current_user, deployment_type, enterprise_name)


@router.post("/refresh", response_model=Token)
async def refresh_token(
    request: Request,
    current_user: User = Depends(require_browser_session),
    db: Session = Depends(get_db),
):
    """Refresh a login session's access token.

    A personal access token or an MCP call cannot trade itself for a session
    token: the new token would outlive the token's revocation and pass the
    browser-session checks the token itself is refused by.

    The new token belongs to the same session and ends with it at the latest;
    a token from before login sessions cannot be refreshed.
    """
    refreshed = refresh_login_session(db, current_user, current_session_id(request))
    if refreshed is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )
    access_token, expires_in = refreshed

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_in,
    }


@router.post("/url-token", response_model=UrlTokenResponse)
def issue_url_token(
    request: Request,
    payload: Optional[UrlTokenRequest] = None,
    current_user: User = Depends(require_browser_session),
):
    """A short-lived token for URLs the browser opens without headers: the
    event stream and downloads. It belongs to the caller's login session and
    ends with it. For a remote client it carries the client's authorization
    from this request's header, so that never enters a URL."""
    remote_client_id = payload.remote_client_id if payload else None
    remote_authorization = (
        request.headers.get(REMOTE_TARGET_AUTH_HEADER) if remote_client_id else None
    )
    return {
        "token": create_url_token(
            current_user.username,
            session_id=current_session_id(request),
            remote_client_id=remote_client_id,
            remote_authorization=remote_authorization,
        ),
        "expires_in": URL_TOKEN_EXPIRE_SECONDS,
    }


@router.get("/totp", response_model=TotpStatusResponse)
def get_totp_status(current_user: User = Depends(get_current_user)):
    return {
        "enabled": bool(current_user.totp_enabled),
        "recovery_codes_remaining": len(_get_recovery_code_hashes(current_user)),
    }


@router.post("/totp/setup", response_model=TotpSetupResponse)
def begin_totp_setup(
    payload: TotpSetupRequest,
    current_user: User = Depends(get_current_user),
):
    _ensure_local_password_user(current_user)

    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
        )

    secret = generate_totp_secret()
    recovery_codes = generate_recovery_codes()
    return {
        "setup_token": create_totp_setup_token(
            current_user.username, secret, recovery_codes
        ),
        "secret": secret,
        "otpauth_uri": build_totp_uri(secret, current_user.username),
        "recovery_codes": recovery_codes,
    }


@router.post("/totp/enable", response_model=TotpEnableResponse)
async def enable_totp(
    request: Request,
    payload: TotpEnableRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_local_password_user(current_user)
    setup_data = verify_totp_setup_token(payload.setup_token)
    if not setup_data or setup_data["username"] != current_user.username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )

    if not verify_totp_code(setup_data["secret"], payload.code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.invalidTotpCode"},
        )

    current_user.totp_secret_encrypted = encrypt_secret(setup_data["secret"])
    current_user.totp_enabled = True
    current_user.totp_enabled_at = datetime.now(timezone.utc)
    _store_recovery_code_hashes(
        current_user,
        [hash_recovery_code(code) for code in setup_data["recovery_codes"]],
    )
    # Sessions signed in without the new factor end; this one stays.
    end_user_sessions(db, current_user.id, current_session_id(request))
    db.commit()

    logger.info("TOTP enabled", username=current_user.username)
    return {"enabled": True, "recovery_codes": setup_data["recovery_codes"]}


@router.post("/totp/disable")
@ends_read_on_return
def disable_totp(
    request: Request,
    payload: TotpDisableRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_local_password_user(current_user)

    if not current_user.totp_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.totpNotEnabled"},
        )

    checked = {
        "password_hash": current_user.password_hash,
        "totp_secret_encrypted": current_user.totp_secret_encrypted,
        "totp_recovery_codes_hashes": current_user.totp_recovery_codes_hashes,
    }
    if not verify_password(payload.current_password, checked["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
        )

    # The recovery codes go with the factor: a matching one is not used up
    # first.
    if not _matches_totp_or_recovery_code(current_user, payload.code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.invalidTotpCode"},
        )

    # Only while the password, the factor and its recovery codes are still
    # the ones checked: a factor set up or a code used up meanwhile stays.
    cleared = (
        db.query(User)
        .filter(
            User.id == current_user.id,
            *(getattr(User, column) == value for column, value in checked.items()),
        )
        .update(
            {
                "totp_secret_encrypted": None,
                "totp_enabled": False,
                "totp_enabled_at": None,
                "totp_recovery_codes_hashes": None,
            },
            synchronize_session=False,
        )
    )
    if not cleared:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.invalidTotpCode"},
        )
    end_user_sessions(db, current_user.id, current_session_id(request))
    db.commit()

    logger.info("TOTP disabled", username=current_user.username)
    return {"message": "backend.success.auth.totpDisabled"}


@router.get("/passkeys", response_model=list[PasskeyCredentialResponse])
def list_passkeys(current_user: User = Depends(get_current_user)):
    return [
        _serialize_passkey_credential(credential)
        for credential in current_user.passkeys
    ]


@router.post(
    "/passkeys/register/options", response_model=PasskeyBeginRegistrationResponse
)
@ends_read_on_return
def begin_passkey_registration(
    payload: PasskeyBeginRegistrationRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    # The session that loads the user's passkeys, ended on return.
    db: Session = Depends(get_db),
):
    _ensure_local_password_user(current_user)
    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
        )

    webauthn = require_webauthn()
    origin, rp_id = resolve_origin_and_rp_id(request)
    existing_credentials = [
        webauthn["PublicKeyCredentialDescriptor"](
            id=webauthn["base64url_to_bytes"](credential.credential_id)
        )
        for credential in current_user.passkeys
    ]
    options = webauthn["generate_registration_options"](
        rp_id=rp_id,
        rp_name="Borg UI",
        user_id=str(current_user.id).encode("utf-8"),
        user_name=current_user.username,
        user_display_name=current_user.full_name or current_user.username,
        exclude_credentials=existing_credentials,
        authenticator_selection=webauthn["AuthenticatorSelectionCriteria"](
            resident_key=webauthn["ResidentKeyRequirement"].REQUIRED,
            user_verification=webauthn["UserVerificationRequirement"].REQUIRED,
        ),
    )
    options_json = webauthn["options_to_json"](options)
    options_dict = parse_options_json(options_json)
    ceremony_token = create_passkey_ceremony_token(
        username=current_user.username,
        challenge=options_dict["challenge"],
        purpose="passkey_register",
    )
    logger.info(
        "Passkey registration started", username=current_user.username, origin=origin
    )
    return {"ceremony_token": ceremony_token, "options": options_dict}


@router.post("/passkeys/register/verify", response_model=PasskeyCredentialResponse)
async def finish_passkey_registration(
    payload: PasskeyFinishRegistrationRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_local_password_user(current_user)
    ceremony = verify_passkey_ceremony_token(payload.ceremony_token, "passkey_register")
    if not ceremony or ceremony["username"] != current_user.username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )

    webauthn = require_webauthn()
    origin, rp_id = resolve_origin_and_rp_id(request)
    try:
        verification = webauthn["verify_registration_response"](
            credential=webauthn["parse_registration_credential_json"](
                json.dumps(payload.credential)
            ),
            expected_challenge=webauthn["base64url_to_bytes"](ceremony["challenge"]),
            expected_origin=origin,
            expected_rp_id=rp_id,
            require_user_verification=True,
        )
    except webauthn["InvalidRegistrationResponse"] as exc:
        _raise_passkey_verification_error(exc)

    credential_id = payload.credential.get("id")
    if not isinstance(credential_id, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.invalidPasskey"},
        )

    existing = (
        db.query(PasskeyCredential)
        .filter(PasskeyCredential.credential_id == credential_id)
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.passkeyAlreadyRegistered"},
        )

    transports = None
    if isinstance(payload.credential.get("response"), dict):
        transports_value = payload.credential["response"].get("transports")
        if isinstance(transports_value, list):
            transports = json.dumps(transports_value)

    new_passkey = PasskeyCredential(
        user_id=current_user.id,
        name=(payload.name or "Passkey").strip() or "Passkey",
        credential_id=credential_id,
        public_key=base64.urlsafe_b64encode(verification.credential_public_key).decode(
            "ascii"
        ),
        sign_count=verification.sign_count,
        transports=transports,
        device_type=getattr(verification, "credential_device_type", None),
        backed_up=bool(getattr(verification, "credential_backed_up", False)),
    )
    db.add(new_passkey)
    db.commit()
    db.refresh(new_passkey)

    logger.info(
        "Passkey registered", username=current_user.username, passkey_id=new_passkey.id
    )
    return _serialize_passkey_credential(new_passkey)


@router.delete("/passkeys/{passkey_id}")
async def delete_passkey(
    request: Request,
    passkey_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    passkey = (
        db.query(PasskeyCredential)
        .filter(
            PasskeyCredential.id == passkey_id,
            PasskeyCredential.user_id == current_user.id,
        )
        .first()
    )
    if not passkey:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.auth.passkeyNotFound"},
        )

    db.delete(passkey)
    # A session signed in with the removed passkey ends with it.
    end_user_sessions(db, current_user.id, current_session_id(request))
    db.commit()
    logger.info(
        "Passkey deleted", username=current_user.username, passkey_id=passkey_id
    )
    return {"message": "backend.success.auth.passkeyDeleted"}


@router.post(
    "/passkeys/authenticate/options", response_model=PasskeyBeginAuthenticationResponse
)
async def begin_passkey_authentication(request: Request, db: Session = Depends(get_db)):
    _ensure_local_login_allowed(_get_auth_settings_row(db))
    webauthn = require_webauthn()
    origin, rp_id = resolve_origin_and_rp_id(request)
    options = webauthn["generate_authentication_options"](
        rp_id=rp_id,
        user_verification=webauthn["UserVerificationRequirement"].REQUIRED,
    )
    options_json = webauthn["options_to_json"](options)
    options_dict = parse_options_json(options_json)
    ceremony_token = create_passkey_ceremony_token(
        username="passkey-user",
        challenge=options_dict["challenge"],
        purpose="passkey_authenticate",
        expires_minutes=5,
    )
    logger.info("Passkey authentication started", origin=origin)
    return {"ceremony_token": ceremony_token, "options": options_dict}


@router.post("/passkeys/authenticate/verify", response_model=Token)
async def finish_passkey_authentication(
    payload: PasskeyFinishAuthenticationRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    _ensure_local_login_allowed(_get_auth_settings_row(db))
    client_ip = get_request_client_ip(request)
    raw_id = payload.credential.get("id")
    passkey_subject = raw_id.strip().lower() if isinstance(raw_id, str) else "unknown"
    enforce_auth_rate_limit(
        db,
        scope="passkey_login",
        subject=passkey_subject,
        client_ip=client_ip,
        policy=get_passkey_login_policy(),
    )
    ceremony = verify_passkey_ceremony_token(
        payload.ceremony_token, "passkey_authenticate"
    )
    if not ceremony:
        _record_rate_limit_failure(
            db,
            scope="passkey_login",
            subject=passkey_subject,
            client_ip=client_ip,
            policy=get_passkey_login_policy(),
            event_type="passkey_login_rate_limited",
            auth_source="local",
            detail="backend.errors.auth.invalidOrExpiredToken",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
        )

    webauthn = require_webauthn()
    origin, rp_id = resolve_origin_and_rp_id(request)
    passkey = (
        db.query(PasskeyCredential)
        .filter(PasskeyCredential.credential_id == raw_id)
        .first()
    )
    if not passkey or not passkey.user or not passkey.user.is_active:
        _record_rate_limit_failure(
            db,
            scope="passkey_login",
            subject=passkey_subject,
            client_ip=client_ip,
            policy=get_passkey_login_policy(),
            event_type="passkey_login_rate_limited",
            auth_source="local",
            detail="backend.errors.auth.invalidPasskey",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.invalidPasskey"},
        )

    try:
        verification = webauthn["verify_authentication_response"](
            credential=webauthn["parse_authentication_credential_json"](
                json.dumps(payload.credential)
            ),
            expected_challenge=webauthn["base64url_to_bytes"](ceremony["challenge"]),
            expected_origin=origin,
            expected_rp_id=rp_id,
            credential_public_key=base64.urlsafe_b64decode(
                passkey.public_key.encode("ascii")
            ),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
    except webauthn["InvalidAuthenticationResponse"] as exc:
        _record_rate_limit_failure(
            db,
            scope="passkey_login",
            subject=passkey_subject,
            client_ip=client_ip,
            policy=get_passkey_login_policy(),
            event_type="passkey_login_rate_limited",
            auth_source="local",
            username=passkey.user.username,
            email=passkey.user.email,
            detail="backend.errors.auth.invalidPasskey",
        )
        _raise_passkey_verification_error(exc)

    clear_auth_rate_limit(
        db,
        scope="passkey_login",
        subject=passkey_subject,
        client_ip=client_ip,
    )
    _clear_local_session_artifacts(passkey.user)
    passkey.sign_count = verification.new_sign_count
    passkey.last_used_at = datetime.now(timezone.utc)
    passkey.user.last_login = datetime.now(timezone.utc)
    db.commit()

    access_token, expires_in = start_login_session(db, passkey.user)
    logger.info("User logged in with passkey", username=passkey.user.username)
    _record_auth_event(
        db,
        event_type="passkey_login_succeeded",
        auth_source="local",
        success=True,
        username=passkey.user.username,
        email=passkey.user.email,
        actor_user_id=passkey.user.id,
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "must_change_password": passkey.user.must_change_password,
    }


@router.get("/users", response_model=list[UserResponse])
def get_users(
    current_user: User = Depends(get_current_admin_user), db: Session = Depends(get_db)
):
    """Get all users (admin only)"""
    users = db.query(User).all()
    return users


@router.post("/users", response_model=UserResponse)
@ends_read_on_return
def create_new_user(
    user_data: UserCreate,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    """Create a new user (admin only)"""
    created_by = current_user.username
    password_hash = get_password_hash(user_data.password)

    with user_creation_turn:
        # Check if username already exists
        existing_user = (
            db.query(User).filter(User.username == user_data.username).first()
        )
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"key": "backend.errors.auth.usernameAlreadyRegistered"},
            )

        # Check if email already exists (if provided; an empty one counts)
        if user_data.email is not None:
            existing_email = (
                db.query(User).filter(User.email == user_data.email).first()
            )
            if existing_email:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"key": "backend.errors.auth.emailAlreadyRegistered"},
                )

        resolved_role = _resolve_legacy_role(user_data.role, user_data.is_admin)

        try:
            user = create_user(
                db=db,
                username=user_data.username,
                password_hash=password_hash,
                email=user_data.email,
                role=resolved_role,
                # In the insert: a role change committed after it stays.
                all_repositories_role=default_repository_role_for_global_role(
                    resolved_role
                ),
            )
        except IntegrityError:
            # An account update can take the username or email after the
            # checks; the turn above is only taken by creations.
            db.rollback()
            taken = taken_user_key(db, user_data.username, user_data.email)
            if taken is None:
                raise
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "key": "backend.errors.auth.usernameAlreadyRegistered"
                    if taken == "username"
                    else "backend.errors.auth.emailAlreadyRegistered"
                },
            )
    db.refresh(user)
    created = UserResponse.model_validate(user)

    logger.info("User created", username=created.username, created_by=created_by)
    return created


@router.put("/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    user_data: UserUpdate,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    """Update user information (admin only)"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.auth.userNotFound"},
        )

    # Update fields if provided
    if user_data.email is not None:
        # Check if email is already taken by another user
        if user_data.email != user.email:
            existing_email = (
                db.query(User)
                .filter(User.email == user_data.email, User.id != user_id)
                .first()
            )
            if existing_email:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"key": "backend.errors.auth.emailAlreadyRegistered"},
                )
        user.email = user_data.email

    if user_data.is_active is not None:
        user.is_active = user_data.is_active
        if not user_data.is_active:
            end_user_sessions(db, user.id)

    next_role = _resolve_legacy_role(user_data.role, user_data.is_admin)
    if user_data.role is not None or user_data.is_admin is not None:
        user.role = next_role
        user.all_repositories_role = normalize_repository_role_for_global_role(
            user.role,
            user.all_repositories_role,
        )

    db.commit()
    db.refresh(user)

    logger.info("User updated", user_id=user_id, updated_by=current_user.username)
    return user


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    """Delete a user (admin only)"""
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.cannotDeleteSelf"},
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.auth.userNotFound"},
        )

    detach_user_delete_references(db, user.id)
    db.delete(user)
    db.commit()

    logger.info("User deleted", user_id=user_id, deleted_by=current_user.username)
    return {"message": "backend.success.auth.userDeleted"}


@router.post("/change-password")
@ends_read_on_return
def change_password(
    request: Request,
    password_data: PasswordChange,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change user password; the user's other login sessions end."""
    # Verify current password
    checked_hash = current_user.password_hash
    if not verify_password(password_data.current_password, checked_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
        )

    if password_data.new_password == DEFAULT_ADMIN_PASSWORD:
        raise HTTPException(
            status_code=400,
            detail={"key": "backend.errors.auth.defaultPasswordMustChange"},
        )

    # Update password, unless it was changed since the check, and clear the
    # must_change_password flag with it
    if not update_user_password(
        db,
        current_user.id,
        checked_hash,
        get_password_hash(password_data.new_password),
        keep_session_id=current_session_id(request),
        must_change_password=False,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.auth.currentPasswordIncorrect"},
        )

    logger.info("Password changed", username=current_user.username)
    return {"message": "backend.success.auth.passwordChanged"}


@router.post("/password-setup/skip", response_model=PasswordSetupCompleteResponse)
def skip_password_setup(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mark the first-login password setup step as completed without changing the password.
    Not with the documented default password, which anyone can look up."""
    if must_replace_default_password(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.defaultPasswordMustChange"},
        )
    current_user.must_change_password = False
    db.commit()

    logger.info("Password setup skipped", username=current_user.username)
    return {"must_change_password": False}
