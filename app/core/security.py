import threading
from functools import lru_cache
from datetime import datetime, timedelta
from typing import Annotated, Optional
import jwt
from jwt.exceptions import PyJWTError as JWTError
import bcrypt
from pydantic import AfterValidator
import hashlib
from anyio import CapacityLimiter, to_thread
from fastapi import HTTPException, status, Depends, Request
from fastapi.security import HTTPBearer
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import structlog
from cryptography.fernet import Fernet
from cryptography.fernet import InvalidToken
import base64

from app.config import settings
from app.core.forwarded import request_from_trusted_proxy, transport_peer
from app.core.login_sessions import (
    SESSION_CLAIM,
    SESSION_STATE_KEY,
    end_user_sessions,
    token_session_is_valid,
)
from app.core.permissions import (
    GLOBAL_ROLE_RANK,
    REPOSITORY_ROLE_RANK,
    default_repository_role_for_global_role,
    normalize_repository_role_for_global_role,
)
from app.database.database import (
    end_read_keeping_loaded,
    get_db,
    handler_runs_in_worker,
)
from app.database.models import (
    ApiToken,
    Repository,
    User,
    UserRepositoryPermission,
    utc_now,
)

logger = structlog.get_logger()

ROLE_RANK = GLOBAL_ROLE_RANK
REPO_ROLE_RANK = REPOSITORY_ROLE_RANK
DEFAULT_PROXY_AUTH_HEADER = "X-Forwarded-User"
FALLBACK_PROXY_AUTH_HEADERS = (
    "X-Remote-User",
    "Remote-User",
    "X-authentik-username",
    DEFAULT_PROXY_AUTH_HEADER,
)

# JWT token security
security = HTTPBearer()

# Personal access tokens are minted as "borgui_<random>" (see app/api/tokens.py)
# and stored by their 12-char prefix + bcrypt hash. A JWT never starts with this
# prefix, so it cleanly disambiguates a PAT from a JWT on the same Bearer header.
API_TOKEN_PREFIX = "borgui_"
API_TOKEN_PREFIX_LENGTH = 12

LOGIN_CHALLENGE_TOKEN_TYPE = "login_challenge"
TOTP_SETUP_TOKEN_TYPE = "totp_setup"
LOGIN_CHALLENGE_EXPIRE_MINUTES = 10
TOTP_SETUP_EXPIRE_MINUTES = 15


def verify_password(plain_password: str, hashed_password: Optional[str]) -> bool:
    """Verify a password against its bcrypt hash.

    Returns False (instead of raising) when the stored hash is missing or not a
    valid bcrypt hash — e.g. OIDC-only users have no local password. bcrypt would
    otherwise raise ``ValueError: Invalid salt``, which surfaced as a 500 on a
    password login attempt; a clean False lets it fail with the normal 401.
    """
    if not hashed_password:
        return False
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"), hashed_password.encode("utf-8")
        )
    except ValueError:
        return False


def get_password_hash(password: str) -> str:
    """Hash a password"""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


# bcrypt hashes at most 72 bytes of input; bcrypt 5 raises ValueError on longer
# input rather than truncating it. Left unchecked that surfaces as a 500 when a
# user sets a long (or multibyte) password. Validating at the request boundary
# turns it into a clean 422 on registration, password change, and reset.
BCRYPT_MAX_PASSWORD_BYTES = 72


def enforce_bcrypt_password_length(password: str) -> str:
    if len(password.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(
            f"Password must not exceed {BCRYPT_MAX_PASSWORD_BYTES} bytes when "
            "UTF-8 encoded"
        )
    return password


# Use on request-model password fields that are hashed with get_password_hash.
BcryptPassword = Annotated[str, AfterValidator(enforce_bcrypt_password_length)]


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    """Create a JWT access token"""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(
            minutes=settings.access_token_expire_minutes
        )

    to_encode.update({"exp": expire, "purpose": "access"})
    encoded_jwt = jwt.encode(
        to_encode, settings.secret_key, algorithm=settings.algorithm
    )
    return encoded_jwt


# MCP tools call the app's own routes in-process as the connection's user
# (spec 2026-11-14-mcp-server, 5.4). The credential rides on its own header,
# is checked before every other auth mode, and is never a Bearer token.
MCP_INTERNAL_HEADER = "X-Borg-MCP-Internal"
MCP_INTERNAL_PURPOSE = "mcp_internal"
MCP_INTERNAL_LIFETIME = timedelta(seconds=60)


def create_mcp_internal_token(user_id: int, connection_id: int) -> str:
    claims = {
        "sub": str(user_id),
        "conn": connection_id,
        "purpose": MCP_INTERNAL_PURPOSE,
        "exp": datetime.utcnow() + MCP_INTERNAL_LIFETIME,
    }
    return jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)


def _get_mcp_internal_user(credential: str, request: Request, db: Session) -> User:
    refused = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"key": "backend.errors.auth.invalidToken"},
    )
    payload = decode_token(credential)
    if not payload or payload.get("purpose") != MCP_INTERNAL_PURPOSE:
        raise refused
    try:
        user_id, connection_id = int(payload["sub"]), int(payload["conn"])
    except (KeyError, TypeError, ValueError):
        raise refused from None
    connection = (
        db.query(ApiToken.id)
        .filter(
            ApiToken.id == connection_id,
            ApiToken.kind == "mcp",
            ApiToken.user_id == user_id,
        )
        .first()
    )
    user = db.query(User).filter(User.id == user_id).first()
    if connection is None or user is None or not user.is_active:
        raise refused
    request.state.mcp_connection_id = connection_id
    return user


def decode_token(token: str) -> Optional[dict]:
    """Decode a JWT token and return its payload."""
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except JWTError:
        return None


def verify_access_token(token: str) -> Optional[dict]:
    """The claims of a valid JWT access token, or None. Whether its login
    session still allows it is `token_session_is_valid`."""
    payload = decode_token(token)
    if payload is None:
        return None
    purpose = payload.get("purpose")
    if purpose not in (None, "access"):
        return None
    if not isinstance(payload.get("sub"), str):
        return None
    return payload


def verify_token(token: str) -> Optional[str]:
    """Verify and decode a JWT access token."""
    payload = verify_access_token(token)
    return payload["sub"] if payload else None


# A URL token stands in for the access token where a browser cannot send a
# header (EventSource, downloads). URLs end up in proxy logs and the browser
# history, so it is short-lived and only the event stream and the download
# routes accept it, on GET. Like an access token it counts only while its login
# session does (`token_session_is_valid`).
URL_TOKEN_PURPOSE = "url"
URL_TOKEN_EXPIRE_SECONDS = 60


def create_url_token(
    username: str,
    session_id: Optional[str] = None,
    remote_client_id: Optional[str] = None,
    remote_authorization: Optional[str] = None,
) -> str:
    """A URL token for `username`, bound to the login session it was asked for
    with. With a remote client it also carries that client's authorization,
    encrypted, for the remote-client proxy."""
    payload = {
        "sub": username,
        "purpose": URL_TOKEN_PURPOSE,
        "exp": datetime.utcnow() + timedelta(seconds=URL_TOKEN_EXPIRE_SECONDS),
    }
    if session_id:
        payload[SESSION_CLAIM] = session_id
    if remote_client_id and remote_authorization:
        payload["remote_client"] = remote_client_id
        payload["remote_auth"] = encrypt_secret(remote_authorization)
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def decode_url_token(token: Optional[str]) -> Optional[dict]:
    """The payload of a valid URL token, else None."""
    if not token:
        return None
    payload = decode_token(token)
    if payload is None or payload.get("purpose") != URL_TOKEN_PURPOSE:
        return None
    if not isinstance(payload.get("sub"), str):
        return None
    return payload


def url_token_remote_authorization(
    token: Optional[str], remote_client_id: str
) -> Optional[str]:
    """The remote client's authorization a URL token carries for that client."""
    payload = decode_url_token(token)
    if payload is None or payload.get("remote_client") != remote_client_id:
        return None
    encrypted = payload.get("remote_auth")
    if not encrypted:
        return None
    try:
        return decrypt_secret(encrypted)
    except Exception:
        return None


def warn_access_token_in_url(request: Request) -> None:
    logger.warning(
        "An access token was sent in the URL query string; this is deprecated. "
        "Send it in the X-Borg-Authorization header, or use a URL token from "
        "POST /api/auth/url-token",
        path=request.url.path,
    )


def create_login_challenge_token(username: str) -> str:
    """Create a short-lived token for completing TOTP login."""
    expire = datetime.utcnow() + timedelta(minutes=LOGIN_CHALLENGE_EXPIRE_MINUTES)
    payload = {
        "sub": username,
        "purpose": "totp_login",
        "exp": expire,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def verify_login_challenge_token(token: str) -> Optional[str]:
    payload = decode_token(token)
    if payload is None or payload.get("purpose") != "totp_login":
        return None
    username = payload.get("sub")
    return username if isinstance(username, str) else None


def create_totp_setup_token(
    username: str, secret: str, recovery_codes: list[str]
) -> str:
    expire = datetime.utcnow() + timedelta(minutes=TOTP_SETUP_EXPIRE_MINUTES)
    payload = {
        "sub": username,
        "purpose": "totp_setup",
        "secret": secret,
        "recovery_codes": recovery_codes,
        "exp": expire,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def verify_totp_setup_token(token: str) -> Optional[dict]:
    payload = decode_token(token)
    if payload is None or payload.get("purpose") != "totp_setup":
        return None
    secret = payload.get("secret")
    recovery_codes = payload.get("recovery_codes")
    username = payload.get("sub")
    if (
        not isinstance(username, str)
        or not isinstance(secret, str)
        or not isinstance(recovery_codes, list)
        or not all(isinstance(code, str) for code in recovery_codes)
    ):
        return None
    return {
        "username": username,
        "secret": secret,
        "recovery_codes": recovery_codes,
    }


async def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Get the current authenticated user (supports both JWT and proxy auth)"""
    cached_user = getattr(request.state, "current_user", None)
    if cached_user is not None:
        return cached_user

    user = await _look_up_off_loop(_load_current_user, request, db)
    request.state.current_user = user
    return user


async def refuse_mcp_internal(
    request: Request, _user: User = Depends(get_current_user)
) -> None:
    """Refuse a route to tools calling in-process for an MCP connection.

    Token management, MCP settings and secret reveals stay out of an AI's
    reach whatever its level (spec 2026-11-14-mcp-server, 5.2 rule 5).
    """
    if getattr(request.state, "mcp_connection_id", None) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.notAvailableOverMcp"},
        )


async def require_browser_session(
    request: Request, user: User = Depends(get_current_user)
) -> User:
    """Refuse personal tokens and MCP calls: revealing a secret or renewing a
    login session is something a person does in the web UI (spec
    2026-11-14-mcp-server, 5.9)."""
    if getattr(request.state, "mcp_connection_id", None) is not None or getattr(
        request.state, "api_token_auth", False
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.browserSessionRequired"},
        )
    return user


async def _look_up_off_loop(load, request: Request, db: Session) -> User:
    """Run the user lookup in a worker thread.

    The dependencies stay coroutines: a route has several of them, and as
    plain functions each would take a worker thread of its own. A request
    whose session already holds a connection (an earlier dependency has
    queried, such as a feature check) must not wait for a shared worker
    thread: the threads may be waiting for that connection. It takes a
    thread of its own instead, so there are at most as many of those as
    connections.

    Only a lookup that began the session's transaction may end it: what an
    earlier dependency wrote and flushed would be rolled back with it.
    """
    holds_connection = db is not None and db.in_transaction()
    limiter = CapacityLimiter(1) if holds_connection else None
    return await to_thread.run_sync(
        load, request, db, not holds_connection, limiter=limiter
    )


def _load_current_user(request: Request, db: Session, may_release: bool) -> User:
    return _authenticate_and_end(_authenticate_user, request, db, may_release)


def _authenticate_user(request: Request, db: Session) -> User:
    mcp_credential = request.headers.get(MCP_INTERNAL_HEADER)
    if mcp_credential:
        return _get_mcp_internal_user(mcp_credential, request, db)

    if settings.allow_insecure_no_auth:
        return _get_current_user_insecure_no_auth(db)

    if settings.disable_authentication:
        return get_current_user_proxy(request, db)

    # Use JWT authentication
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # Prefer X-Borg-Authorization so reverse proxies can still use Authorization.
    auth_header = request.headers.get("X-Borg-Authorization") or request.headers.get(
        "Authorization"
    )
    if not auth_header or not auth_header.startswith("Bearer "):
        raise credentials_exception

    token = auth_header.split(" ")[1]
    # Marks token callers so secret reveals can insist on a browser session.
    request.state.api_token_auth = token.startswith(API_TOKEN_PREFIX)
    return _get_active_user_from_token(token, db, credentials_exception, request)


def _authenticate_and_end(
    authenticate, request: Request, db: Session, may_release: bool
) -> User:
    """Authenticate, then end the authentication as `_end_authentication`
    says. A proxy login or a personal token stamp commits, and a failed
    stamp rolls back: either ends a transaction an earlier dependency began,
    so nothing of it is left to keep and the connection may go back."""
    earlier = db.get_transaction()
    user = authenticate(request, db)
    ended = earlier is not None and db.get_transaction() is not earlier
    return _end_authentication(request, db, user, may_release or ended)


def _end_authentication(
    request: Request, db: Session, user: User, may_release: bool
) -> User:
    """Hand the authenticated user to the handler, loaded.

    A commit during authentication (proxy login, personal token stamp)
    expires the user and gives the connection back. Loaded here, in the
    lookup's worker thread, a coroutine handler reads the user without a
    query on the event loop and keeps the connection for its own queries, as
    with every other login.

    A plain `def` handler runs in a worker thread, so its session can give
    the connection back now, as the agent authentication does: the request
    may wait for a worker thread next, and must not hold a connection while
    it waits. Nothing is given back while the session has unsaved changes,
    or while a transaction that began before the lookup is still open
    (`may_release`).
    """
    if sa_inspect(user).expired:
        db.refresh(user)
    if (
        may_release
        and handler_runs_in_worker(request)
        and not (db.new or db.dirty or db.deleted)
    ):
        end_read_keeping_loaded(db, user)
    return user


def get_current_user_proxy(request: Request, db: Session) -> User:
    """
    Get the current authenticated user from reverse proxy headers.
    Used when DISABLE_AUTHENTICATION is enabled.

    With TRUSTED_PROXIES set, the headers count only on a connection from one
    of those proxies. Without it, Borg UI must still be reachable only through
    the proxy (bind address, firewall); startup warns about that.
    """

    if settings.trusted_proxies_configured and not request_from_trusted_proxy(request):
        logger.warning(
            "Proxy identity headers refused from an untrusted peer",
            peer=transport_peer(request),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.proxyPeerNotTrusted"},
        )

    username = _resolve_proxy_username(request)

    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "key": "backend.errors.auth.proxyHeaderRequired",
                "params": {"header": settings.proxy_auth_header},
            },
        )

    # Normalize username
    username = username.strip().lower()

    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty username in proxy header",
        )

    user = _resolve_proxy_user(request, db, username)
    while True:
        identity = (user.id, user.email)
        db.add(user)
        try:
            db.commit()
            return user
        except IntegrityError:
            # A concurrent login can claim the username or the requested email.
            # Retry only if re-reading changes the account or the email to save.
            db.rollback()
            user = _resolve_proxy_user(request, db, username)
            if (user.id, user.email) == identity:
                raise


def _resolve_proxy_user(request: Request, db: Session, username: str) -> User:
    proxy_role = _resolve_proxy_global_role(request)
    proxy_all_repositories_role = _resolve_proxy_all_repositories_role(
        request, proxy_role
    )
    proxy_email = _resolve_proxy_email(request)
    proxy_full_name = _resolve_proxy_full_name(request)

    # Check if user exists
    user = db.query(User).filter(User.username == username).first()

    # Auto-create user if they don't exist
    if not user:
        logger.info("Auto-creating user from proxy authentication", username=username)

        user = User(
            username=username,
            password_hash="",  # No password for proxy auth users
            email=f"{username}@proxy.local",
            full_name=proxy_full_name,
            role=proxy_role or "viewer",
            all_repositories_role=proxy_all_repositories_role
            or default_repository_role_for_global_role(proxy_role or "viewer"),
            is_active=True,
            must_change_password=False,
        )

    # Check if user is active
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="User account is disabled"
        )

    if proxy_role and user.role != proxy_role:
        user.role = proxy_role
        user.all_repositories_role = normalize_repository_role_for_global_role(
            proxy_role,
            proxy_all_repositories_role
            or default_repository_role_for_global_role(proxy_role),
        )
    elif (
        proxy_all_repositories_role is not None
        and user.role in ROLE_RANK
        and user.all_repositories_role != proxy_all_repositories_role
    ):
        user.all_repositories_role = normalize_repository_role_for_global_role(
            user.role, proxy_all_repositories_role
        )

    if proxy_email and user.email != proxy_email:
        if _proxy_email_is_available(db, proxy_email, current_user_id=user.id):
            user.email = proxy_email
        else:
            logger.warning(
                "Ignoring proxy email header because the value is already in use",
                username=username,
                email=proxy_email,
            )

    if proxy_full_name and user.full_name != proxy_full_name:
        user.full_name = proxy_full_name

    # Update last login timestamp
    from datetime import timezone

    user.last_login = datetime.now(timezone.utc)
    return user


def _proxy_header_conflict(header: str) -> HTTPException:
    logger.warning("Conflicting proxy identity headers refused", header=header)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "key": "backend.errors.auth.proxyHeaderConflict",
            "params": {"header": header},
        },
    )


def _single_proxy_header_value(request: Request, header_name: str) -> Optional[str]:
    """The header's value; a header sent more than once with different values
    is refused (a proxy that appends rather than replaces would otherwise let
    the client's copy win)."""
    values = [v.strip() for v in request.headers.getlist(header_name) if v.strip()]
    if len({value.lower() for value in values}) > 1:
        raise _proxy_header_conflict(header_name)
    return values[0] if values else None


def _resolve_proxy_username(request: Request) -> Optional[str]:
    configured_header = settings.proxy_auth_header.strip()
    # If a custom identity header is configured, trust only that header.
    if configured_header.lower() != DEFAULT_PROXY_AUTH_HEADER.lower():
        return _single_proxy_header_value(request, configured_header)

    # The default header also accepts the usual names other proxies use. Each
    # proxy sets one of them, so a request naming two different users carries
    # one the proxy did not set, and is refused rather than resolved by order.
    found: dict[str, tuple[str, str]] = {}
    for header in (configured_header,) + tuple(
        h for h in FALLBACK_PROXY_AUTH_HEADERS if h.lower() != configured_header.lower()
    ):
        value = _single_proxy_header_value(request, header)
        if value:
            found.setdefault(value.lower(), (header, value))
    if len(found) > 1:
        raise _proxy_header_conflict(
            ", ".join(header for header, _value in found.values())
        )
    if not found:
        return None
    header, username = next(iter(found.values()))
    if header.lower() != configured_header.lower():
        logger.debug("Found username in fallback proxy header", header=header)
    return username


def _get_optional_proxy_header(
    request: Request, header_name: Optional[str]
) -> Optional[str]:
    if not header_name:
        return None
    value = _single_proxy_header_value(request, header_name)
    return value.lower() if value else None


def _get_optional_proxy_text_header(
    request: Request, header_name: Optional[str]
) -> Optional[str]:
    if not header_name:
        return None
    return _single_proxy_header_value(request, header_name)


def _resolve_proxy_global_role(request: Request) -> Optional[str]:
    raw_role = _get_optional_proxy_header(request, settings.proxy_auth_role_header)
    if not raw_role:
        return None
    if raw_role not in ROLE_RANK:
        logger.warning(
            "Ignoring invalid proxy role header value",
            header=settings.proxy_auth_role_header,
            value=raw_role,
        )
        return None
    return raw_role


def _resolve_proxy_all_repositories_role(
    request: Request, proxy_role: Optional[str]
) -> Optional[str]:
    raw_role = _get_optional_proxy_header(
        request, settings.proxy_auth_all_repositories_role_header
    )
    if not raw_role:
        return (
            default_repository_role_for_global_role(proxy_role)
            if proxy_role is not None
            else None
        )

    target_global_role = proxy_role or "viewer"
    normalized_role = normalize_repository_role_for_global_role(
        target_global_role, raw_role
    )
    if normalized_role != raw_role:
        logger.warning(
            "Ignoring invalid proxy all-repositories role header value",
            header=settings.proxy_auth_all_repositories_role_header,
            value=raw_role,
            normalized=normalized_role,
        )
    return normalized_role


def _resolve_proxy_email(request: Request) -> Optional[str]:
    return _get_optional_proxy_header(request, settings.proxy_auth_email_header)


def _resolve_proxy_full_name(request: Request) -> Optional[str]:
    return _get_optional_proxy_text_header(
        request, settings.proxy_auth_full_name_header
    )


def _proxy_email_is_available(
    db: Session, email: Optional[str], current_user_id: Optional[int] = None
) -> bool:
    if not email:
        return True
    query = db.query(User).filter(User.email == email)
    if current_user_id is not None:
        query = query.filter(User.id != current_user_id)
    return query.first() is None


def _resolve_api_token_user(token: str, db: Session) -> Optional[User]:
    """Resolve the user behind a personal access token ("borgui_…").

    Mirrors the agent-token scheme (see app/core/agent_auth.py): narrow by the
    stored prefix, then bcrypt-verify the full value. Stamps last_used_at on a
    match. Returns None when no active token matches.
    """
    prefix = token[:API_TOKEN_PREFIX_LENGTH]
    candidates = db.query(ApiToken).filter(ApiToken.prefix == prefix).all()
    for api_token in candidates:
        if verify_password(token, api_token.token_hash):
            if api_token.kind == "mcp":
                # An MCP connection is limited to its access level, which only
                # the MCP endpoint enforces; on REST it would have full power.
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={"key": "backend.errors.auth.mcpTokenNotForApi"},
                )
            user = db.query(User).filter(User.id == api_token.user_id).first()
            if user is None:
                return None
            api_token.last_used_at = utc_now()
            try:
                db.commit()
            except Exception:
                db.rollback()
                logger.warning("Failed to update API token last_used_at", exc_info=True)
            return user
    return None


# The documented password of the first admin when INITIAL_ADMIN_PASSWORD is unset.
DEFAULT_ADMIN_PASSWORD = "admin123"

# What a login that still has to replace the default password may call.
_PASSWORD_SETUP_PATHS = frozenset(
    {
        "/api/auth/me",
        "/api/auth/logout",
        "/api/auth/refresh",
        "/api/auth/change-password",
        "/api/auth/password-setup/skip",
        "/api/settings/change-password",
    }
)


@lru_cache(maxsize=16)
def _is_default_password_hash(password_hash: str) -> bool:
    return verify_password(DEFAULT_ADMIN_PASSWORD, password_hash)


def must_replace_default_password(user: User) -> bool:
    """True while the first-login password step is open and the password is the
    documented default. bcrypt is slow: the answer is kept per hash, and only
    accounts with the step open are checked at all."""
    return bool(user.must_change_password and user.password_hash) and (
        _is_default_password_hash(user.password_hash)
    )


def _require_default_password_replaced(user: User, request: Optional[Request]) -> None:
    """The default password is public, so a login with it may only replace it.
    The web UI asked for that; the API has to insist on it as well."""
    if not must_replace_default_password(user):
        return
    if request is not None:
        # Under BASE_PATH the path carries the prefix.
        root_path = request.scope.get("root_path", "")
        if request.scope["path"].removeprefix(root_path) in _PASSWORD_SETUP_PATHS:
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"key": "backend.errors.auth.defaultPasswordMustChange"},
    )


def _get_active_user_from_token(
    token: Optional[str],
    db: Session,
    invalid_exception: HTTPException,
    request: Optional[Request] = None,
    allow_url_token: bool = False,
) -> User:
    """Resolve an active user from a JWT access token or a personal access
    token; with `allow_url_token` also from a URL token.

    A JWT is accepted only while its login session allows it; the session id
    is kept on `request.state` for logout, refresh and session revocation."""
    if not token:
        raise invalid_exception

    # Personal access token ("borgui_…") — a JWT never carries this prefix, so we
    # can route on it without ambiguity. Anything else is treated as a JWT.
    if token.startswith(API_TOKEN_PREFIX):
        user = _resolve_api_token_user(token, db)
    else:
        payload = verify_access_token(token)
        if payload is None and allow_url_token:
            payload = decode_url_token(token)
        if payload is None:
            raise invalid_exception
        user = db.query(User).filter(User.username == payload["sub"]).first()
        if user is not None and not token_session_is_valid(db, payload, user):
            raise invalid_exception
        if request is not None:
            # "" marks a token from before login sessions.
            setattr(request.state, SESSION_STATE_KEY, payload.get("sid") or "")

    if user is None:
        raise invalid_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"key": "backend.errors.auth.inactiveUser"},
        )

    # A personal token was made by someone who was already past this step.
    if not token.startswith(API_TOKEN_PREFIX):
        _require_default_password_replaced(user, request)

    return user


def _get_current_user_insecure_no_auth(db: Session) -> User:
    """Resolve a deterministic local user for intentionally insecure anonymous mode."""
    user = (
        db.query(User)
        .filter(User.username == "admin", User.is_active.is_(True))
        .first()
    )
    if user is None:
        user = (
            db.query(User)
            .filter(User.role == "admin", User.is_active.is_(True))
            .order_by(User.id.asc())
            .first()
        )
    if user is None:
        user = (
            db.query(User)
            .filter(User.is_active.is_(True))
            .order_by(User.id.asc())
            .first()
        )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Insecure no-auth mode is enabled but no active local user exists",
        )
    return user


async def get_current_download_user(
    request: Request, db: Session = Depends(get_db)
) -> User:
    """Authenticate download endpoints for both JWT and proxy-auth modes."""
    return await _look_up_off_loop(_load_download_user, request, db)


def _load_download_user(request: Request, db: Session, may_release: bool) -> User:
    return _authenticate_and_end(_authenticate_download_user, request, db, may_release)


def _authenticate_download_user(request: Request, db: Session) -> User:
    if settings.allow_insecure_no_auth:
        return _get_current_user_insecure_no_auth(db)

    if settings.disable_authentication:
        return get_current_user_proxy(request, db)

    auth_header = request.headers.get("X-Borg-Authorization") or request.headers.get(
        "Authorization"
    )
    token: Optional[str] = None
    from_query = False

    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ")[1]
    else:
        token = request.query_params.get("token")
        from_query = bool(token)

    invalid_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"key": "backend.errors.auth.invalidOrExpiredToken"},
    )
    user = _get_active_user_from_token(
        token,
        db,
        invalid_exception,
        request,
        allow_url_token=from_query and request.method == "GET",
    )
    if from_query and decode_url_token(token) is None:
        warn_access_token_in_url(request)
    return user


async def get_current_active_user(
    request: Request, db: Session = Depends(get_db)
) -> User:
    """Get the current active user"""
    current_user = await get_current_user(request, db)
    if not current_user.is_active:
        raise HTTPException(
            status_code=400, detail={"key": "backend.errors.auth.inactiveUser"}
        )
    return current_user


async def get_current_admin_user(
    request: Request, db: Session = Depends(get_db)
) -> User:
    """Get the current admin user"""
    current_user = await get_current_user(request, db)
    require_any_role(current_user, "admin")
    return current_user


async def get_current_download_admin_user(
    request: Request, db: Session = Depends(get_db)
) -> User:
    """Authenticate an administrator while preserving download query tokens."""
    current_user = await get_current_download_user(request, db)
    require_any_role(current_user, "admin")
    return current_user


def require_any_role(
    user: User,
    *allowed_roles: str,
    detail_key: str = "backend.errors.auth.notEnoughPermissions",
) -> User:
    """Raise HTTP 403 unless the user has one of the allowed roles."""
    if user.role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail={"key": detail_key}
        )
    return user


def require_role_dependency(
    *allowed_roles: str,
    detail_key: str = "backend.errors.auth.notEnoughPermissions",
    allow_download_token: bool = False,
):
    """Resolve a user and enforce roles, optionally accepting download query tokens."""

    async def dependency(request: Request, db: Session = Depends(get_db)) -> User:
        authenticate = (
            get_current_download_user if allow_download_token else get_current_user
        )
        current_user = await authenticate(request, db)
        return require_any_role(current_user, *allowed_roles, detail_key=detail_key)

    return dependency


def check_repo_access(db: Session, user: User, repo, required_role: str) -> None:
    """Raise HTTP 403 if user lacks required_role on the given repository.

    Admin users always pass. For operator/viewer, checks UserRepositoryPermission.
    required_role is 'viewer' or 'operator'.
    """
    if not has_repo_access(db, user, repo, required_role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.auth.notEnoughPermissions"},
        )


def has_repo_access(db: Session, user: User, repo, required_role: str) -> bool:
    """`check_repo_access` as a yes or no, for callers with no request."""
    if user.role == "admin":
        return True
    perm = (
        db.query(UserRepositoryPermission)
        .filter_by(user_id=user.id, repository_id=repo.id)
        .first()
    )
    return repository_role_allows(user, perm.role if perm else None, required_role)


def repository_holds_app_state(db: Session, repo) -> bool:
    """True when the repository's archives carry Borg UI's own database and
    secret key: a system repository, one the system plan is linked to, or one
    a run of it has started on, whatever became of the plan since."""
    from app.database.models import BackupPlan, BackupPlanRepository

    if getattr(repo, "system_role", None) is not None or getattr(
        repo, "holds_app_state", False
    ):
        return True
    linked = (
        db.query(BackupPlanRepository.id)
        .join(BackupPlan, BackupPlan.id == BackupPlanRepository.backup_plan_id)
        .filter(
            BackupPlanRepository.repository_id == repo.id,
            BackupPlan.system_role.isnot(None),
        )
        .first()
    )
    return linked is not None


def app_state_repository_ids(db: Session) -> set[int]:
    """The ids of every repository `repository_holds_app_state` is true for."""
    from app.database.models import BackupPlan, BackupPlanRepository, Repository

    own = db.query(Repository.id).filter(
        Repository.system_role.isnot(None) | Repository.holds_app_state.is_(True)
    )
    linked = (
        db.query(BackupPlanRepository.repository_id)
        .join(BackupPlan, BackupPlan.id == BackupPlanRepository.backup_plan_id)
        .filter(BackupPlan.system_role.isnot(None))
    )
    return {row[0] for row in own} | {row[0] for row in linked}


def require_archive_contents_access(db: Session, user: User, repo) -> None:
    """Raise HTTP 403 when a non-admin asks for the contents of archives that
    carry Borg UI's own state. The secret key in them signs sign-in tokens, so
    reading it is as good as being an admin. Call it after the role check."""
    if user.role == "admin":
        return
    if repository_holds_app_state(db, repo):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.thisMachine.archivesAdminOnly"},
        )


def repository_role_allows(
    user: User, permission_role: Optional[str], required_role: str
) -> bool:
    """`check_repo_access`'s rule on a permission row already read: the
    user's role on all repositories, raised by a grant on this one that
    outranks it, must reach `required_role`. Admin is decided before this."""
    effective_role = getattr(user, "all_repositories_role", None)
    if permission_role and (
        effective_role is None
        or REPO_ROLE_RANK.get(permission_role, 0)
        > REPO_ROLE_RANK.get(effective_role, 0)
    ):
        effective_role = permission_role
    return effective_role is not None and REPO_ROLE_RANK.get(
        effective_role, 0
    ) >= REPO_ROLE_RANK.get(required_role, 0)


def get_repository_by_path_or_404(
    db: Session,
    repository_path: Optional[str],
    *,
    detail_key: str = "backend.errors.restore.repositoryNotFound",
) -> Repository:
    """Resolve a repository by ID or path or raise a standardized 404."""
    repo = None
    if repository_path:
        try:
            repo_id = int(repository_path)
        except (TypeError, ValueError):
            repo_id = None

        if repo_id is not None:
            repo = db.query(Repository).filter(Repository.id == repo_id).first()

        if repo is None:
            repo = (
                db.query(Repository).filter(Repository.path == repository_path).first()
            )
    if repo is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": detail_key},
        )
    return repo


def require_repository_access_by_path(
    db: Session,
    user: User,
    repository_path: Optional[str],
    required_role: str,
    *,
    detail_key: str = "backend.errors.restore.repositoryNotFound",
) -> Repository:
    """Resolve a repository by path and enforce repo-scoped access."""
    repo = get_repository_by_path_or_404(db, repository_path, detail_key=detail_key)
    check_repo_access(db, user, repo, required_role)
    return repo


def authenticate_user(db: Session, username: str, password: str) -> Optional[User]:
    """Authenticate a user with username and password. Blocking: the bcrypt
    comparison takes about 175 ms. The user is read again after it, so that
    the caller sees what was committed meanwhile (an enabled second factor);
    a password changed meanwhile fails the login."""
    user = db.query(User).filter(User.username == username).first()
    if not user:
        return None
    checked_hash = user.password_hash
    if not verify_password(password, checked_hash):
        return None
    user = db.query(User).filter(User.id == user.id).populate_existing().one_or_none()
    if user is None or user.password_hash != checked_hash:
        return None
    return user


async def create_first_user():
    """Create the first admin user if no users exist"""
    db = next(get_db())
    try:
        # Check if admin user already exists
        admin_user = db.query(User).filter(User.username == "admin").first()
        if admin_user:
            logger.info("Admin user already exists", username="admin")
            return

        # Check if any users exist
        user_count = db.query(User).count()
        if user_count == 0:
            # Create default admin user
            # Use environment variable if set, otherwise use default. A
            # template with a blank password field (the Unraid template, a
            # Compose file with `${INITIAL_ADMIN_PASSWORD:-}`) sets the
            # variable to an empty string; that must not create an admin with
            # an empty password, so empty or whitespace-only reads as unset.
            # Surrounding whitespace is dropped from a real value too (an env
            # file's trailing space would otherwise lock the operator out of
            # an admin nobody can reset without a user), and said so.
            import os

            configured = os.getenv("INITIAL_ADMIN_PASSWORD", "")
            default_password = configured.strip() or DEFAULT_ADMIN_PASSWORD
            if configured.strip() and configured != configured.strip():
                logger.warning(
                    "Surrounding whitespace dropped from INITIAL_ADMIN_PASSWORD",
                    username="admin",
                )
            hashed_password = get_password_hash(default_password)

            admin_user = User(
                username="admin",
                password_hash=hashed_password,
                email="admin@borg.local",
                is_active=True,
                role="admin",
                must_change_password=True,  # Force password change on first login
            )

            db.add(admin_user)
            db.commit()

            logger.info("Created default admin user", username="admin")
            if default_password == DEFAULT_ADMIN_PASSWORD:
                logger.warning(
                    "⚠️  SECURITY: Using default admin password 'admin123'. "
                    "CHANGE IT IMMEDIATELY or set INITIAL_ADMIN_PASSWORD env var!",
                    username="admin",
                )
            else:
                logger.info(
                    "Using custom initial admin password from INITIAL_ADMIN_PASSWORD env var",
                    username="admin",
                )
    except Exception as e:
        # Check if it's a duplicate key error
        if "UNIQUE constraint failed" in str(e) or "duplicate key" in str(e).lower():
            logger.info(
                "Admin user already exists (caught constraint error)", username="admin"
            )
        else:
            logger.error("Failed to create first user", error=str(e))
        db.rollback()
    finally:
        db.close()


# User creations take turns from their checks (plan limit, duplicate username
# or email) to their insert, so two of them cannot both pass a check only one
# may pass. Taken after the password is hashed, before the first query.
user_creation_turn = threading.Lock()


def taken_user_key(db: Session, username: str, email: Optional[str]) -> Optional[str]:
    """After a user insert failed on a unique key: "username" or "email",
    whichever another writer, such as an account update, has taken meanwhile.
    None when neither is taken."""
    if db.query(User.id).filter(User.username == username).first() is not None:
        return "username"
    # NULL emails never collide; an empty string does.
    if (
        email is not None
        and db.query(User.id).filter(User.email == email).first() is not None
    ):
        return "email"
    return None


def create_user(
    db: Session,
    username: str,
    password_hash: str,
    email: str = None,
    role: str = "viewer",
    all_repositories_role: Optional[str] = None,
) -> User:
    """Create a new user with a password hashed by the caller, in one commit"""
    user = User(
        username=username,
        password_hash=password_hash,
        email=email,
        role=role,
        all_repositories_role=all_repositories_role,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def update_user_password(
    db: Session,
    user_id: int,
    checked_password_hash: str,
    new_password_hash: str,
    *,
    keep_session_id: Optional[str] = None,
    **columns,
) -> bool:
    """Replace a user's password hash, made by the caller, and set `columns`
    in the same write, but only while the stored hash is still
    `checked_password_hash`, the one the caller checked the current password
    against. A password set meanwhile, such as an administrator's reset, is
    not overwritten. False when nothing was replaced.

    A replaced password ends the user's login sessions, except
    `keep_session_id` (the caller's own)."""
    replaced = (
        db.query(User)
        .filter(User.id == user_id, User.password_hash == checked_password_hash)
        .update(
            {"password_hash": new_password_hash, **columns},
            synchronize_session=False,
        )
    )
    if replaced == 1:
        end_user_sessions(db, user_id, keep_session_id=keep_session_id)
    db.commit()
    return replaced == 1


# Secret encryption/decryption utilities
# Uses Fernet symmetric encryption (same mechanism as SSH keys)


def _build_fernet_from_secret(secret: str) -> Fernet:
    """Build a stable Fernet instance from any SECRET_KEY length."""
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _build_legacy_fernet_from_secret(secret: str) -> Optional[Fernet]:
    """Backward-compatible Fernet derivation used by older releases."""
    encryption_key = secret.encode("utf-8")[:32]
    if len(encryption_key) != 32:
        return None
    return Fernet(base64.urlsafe_b64encode(encryption_key))


def get_secret_fernet() -> Fernet:
    """Return the current Fernet cipher for app secret encryption."""
    return _build_fernet_from_secret(settings.secret_key)


def encrypt_secret(value: str) -> str:
    """
    Encrypt a secret value (e.g., password, token, API key).

    Args:
        value: Plain text secret to encrypt

    Returns:
        Base64-encoded encrypted string

    Raises:
        ValueError: If value is empty or None
    """
    if not value:
        raise ValueError("Cannot encrypt empty or None value")

    cipher = get_secret_fernet()
    encrypted_value = cipher.encrypt(value.encode()).decode()
    return encrypted_value


def decrypt_secret(encrypted_value: str) -> str:
    """
    Decrypt a secret value that was encrypted with encrypt_secret().

    Args:
        encrypted_value: Base64-encoded encrypted string

    Returns:
        Decrypted plain text string

    Raises:
        ValueError: If encrypted_value is empty or None
        cryptography.fernet.InvalidToken: If decryption fails (wrong key or corrupted data)
    """
    if not encrypted_value:
        raise ValueError("Cannot decrypt empty or None value")

    cipher = get_secret_fernet()
    try:
        decrypted_value = cipher.decrypt(encrypted_value.encode()).decode()
        return decrypted_value
    except InvalidToken:
        legacy_cipher = _build_legacy_fernet_from_secret(settings.secret_key)
        if legacy_cipher is None:
            raise
        decrypted_value = legacy_cipher.decrypt(encrypted_value.encode()).decode()
        return decrypted_value
