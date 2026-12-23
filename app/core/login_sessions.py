"""Login sessions: what a sign-in's access tokens belong to on the server.

Every sign-in (password, TOTP, passkey, OIDC) starts a session and its access
tokens carry the session id as `sid`. A token is accepted only while its
session exists, belongs to the token's user and has not reached its absolute
end (`SESSION_MAX_LIFETIME_MINUTES` after the sign-in); refreshing renews the
token, never the session. Ending a session deletes its row: logout ends the
caller's session, and a password, sign-in factor or account change ends the
user's other sessions.

Tokens issued before login sessions existed have no `sid`. They are accepted
until they expire, only while none of the user's sessions has been ended
since (`users.sessions_revoked_at`), and cannot be refreshed.
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import LoginSession, User
from app.utils.datetime_utils import utc_now

SESSION_CLAIM = "sid"
SESSION_STATE_KEY = "login_session_id"


def _token_lifetime() -> timedelta:
    return timedelta(minutes=settings.access_token_expire_minutes)


def _session_lifetime() -> timedelta:
    return timedelta(minutes=max(1, settings.session_max_lifetime_minutes))


def _issue(username: str, session_id: str, session_end) -> tuple[str, int]:
    # Imported here: app.core.security imports this module.
    from app.core.security import create_access_token

    lifetime = min(_token_lifetime(), session_end - utc_now())
    token = create_access_token(
        data={"sub": username, SESSION_CLAIM: session_id}, expires_delta=lifetime
    )
    return token, max(0, int(lifetime.total_seconds()))


def start_login_session(db: Session, user: User) -> tuple[str, int]:
    """Start a session for a completed sign-in. Returns its first access token
    and the token's lifetime in seconds."""
    user_id, username = user.id, user.username
    now = utc_now()
    db.query(LoginSession).filter(
        LoginSession.user_id == user_id, LoginSession.expires_at <= now
    ).delete(synchronize_session=False)
    session = LoginSession(
        id=secrets.token_urlsafe(32),
        user_id=user_id,
        created_at=now,
        expires_at=now + _session_lifetime(),
    )
    db.add(session)
    db.commit()
    return _issue(username, session.id, session.expires_at)


def refresh_login_session(
    db: Session, user: User, session_id: Optional[str]
) -> Optional[tuple[str, int]]:
    """A new access token for the caller's session, or None when the caller
    has no session (a token from before login sessions) or it has ended."""
    if not session_id:
        return None
    now = utc_now()
    session = (
        db.query(LoginSession)
        .filter(LoginSession.id == session_id, LoginSession.user_id == user.id)
        .first()
    )
    if session is None or session.expires_at <= now:
        return None
    session.refreshed_at = now
    username, session_end = user.username, session.expires_at
    db.commit()
    return _issue(username, session_id, session_end)


def token_session_is_valid(db: Session, payload: dict, user: User) -> bool:
    """Whether an access token's session still allows it (see module doc)."""
    session_id = payload.get(SESSION_CLAIM)
    if session_id is None:
        return user.sessions_revoked_at is None
    if not isinstance(session_id, str):
        return False
    session = (
        db.query(LoginSession.user_id, LoginSession.expires_at)
        .filter(LoginSession.id == session_id)
        .first()
    )
    return (
        session is not None
        and session.user_id == user.id
        and session.expires_at > utc_now()
    )


def current_session_id(request) -> Optional[str]:
    """The session of the access token this request was authenticated with:
    "" for a token from before login sessions, None when the request was not
    authenticated with an access token (personal token, MCP, trusted-header
    or no-auth mode)."""
    return getattr(request.state, SESSION_STATE_KEY, None)


def end_login_session(db: Session, user: User, session_id: Optional[str]) -> None:
    """End the caller's session (logout). A token from before login sessions
    has none, so all such tokens of the user end instead. Nothing to end
    without an access token. The caller commits."""
    if session_id:
        db.query(LoginSession).filter(
            LoginSession.id == session_id, LoginSession.user_id == user.id
        ).delete(synchronize_session=False)
    elif session_id == "":
        db.query(User).filter(User.id == user.id).update(
            {"sessions_revoked_at": utc_now()}, synchronize_session=False
        )


def end_user_sessions(
    db: Session, user_id: int, keep_session_id: Optional[str] = None
) -> None:
    """End every session of a user, except `keep_session_id` (the caller's
    own, when the user changed their own password or sign-in factors). The
    caller commits."""
    query = db.query(LoginSession).filter(LoginSession.user_id == user_id)
    if keep_session_id:
        query = query.filter(LoginSession.id != keep_session_id)
    query.delete(synchronize_session=False)
    db.query(User).filter(User.id == user_id).update(
        {"sessions_revoked_at": utc_now()}, synchronize_session=False
    )
