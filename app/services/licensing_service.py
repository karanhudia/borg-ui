from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import structlog
from cryptography.hazmat.primitives.serialization import load_der_public_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import LicensingState
from app.utils.datetime_utils import serialize_datetime

logger = structlog.get_logger()
PLAN_RANK = {"community": 0, "pro": 1, "enterprise": 2}
# PostgreSQL advisory lock for the licensing row's creation; the job
# admission locks use 276116 and 276117
LICENSING_LOCK_ID = 276118


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return _to_utc(value)
    if not isinstance(value, str):
        return None
    normalized = value.replace("Z", "+00:00")
    return _to_utc(datetime.fromisoformat(normalized))


def _canonical_payload(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _get_public_key() -> str | None:
    return settings.activation_public_key


def _get_auth_headers() -> dict[str, str]:
    return {}


def _validate_signature(payload: dict[str, Any], signature: str) -> bool:
    public_key_value = _get_public_key()
    if not public_key_value:
        logger.info(
            "Skipping entitlement signature validation; no activation public key configured"
        )
        return True

    try:
        public_key_raw = base64.b64decode(public_key_value)
        signature_raw = base64.b64decode(signature)
        public_key = _load_public_key(public_key_raw)
        public_key.verify(signature_raw, _canonical_payload(payload))
        return True
    except Exception as exc:
        logger.warning("Failed entitlement signature validation", error=str(exc))
        return False


def _load_public_key(public_key_raw: bytes) -> Ed25519PublicKey:
    try:
        return Ed25519PublicKey.from_public_bytes(public_key_raw)
    except ValueError:
        public_key = load_der_public_key(public_key_raw)
        if not isinstance(public_key, Ed25519PublicKey):
            raise ValueError("Activation public key is not an Ed25519 public key")
        return public_key


def _lock_licensing_scope(db: Session) -> None:
    """One caller at a time creates or completes the licensing row, from here
    to the end of its transaction. Not held on the row: before the first
    lookup there is none."""
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "sqlite":
        # The database's one write lock, whether or not a row matches.
        db.execute(text("UPDATE licensing_state SET id = id"))
    elif dialect_name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": LICENSING_LOCK_ID},
        )


def _licensing_row(db: Session) -> LicensingState | None:
    return db.query(LicensingState).first()


def get_or_create_licensing_state(
    db: Session, *, commit: bool = True
) -> LicensingState:
    """The install's licensing row, created by the first lookup. With
    `commit=False` a row created or completed here is only flushed, and the
    caller's transaction, with any lock it holds, stays open.

    BORG_UI_INSTANCE_ID, when set, wins over the stored id: the row is created
    with it or rebound to it (spec 2026-12-15-stable-instance-id-offline-
    activation)."""
    pinned = settings.borg_ui_instance_id
    state = _licensing_row(db)
    if state is not None and state.instance_id and pinned in (None, state.instance_id):
        return state

    # Two first lookups at once would each insert a row: the second one
    # waits here, then finds the first one's.
    _lock_licensing_scope(db)
    state = _licensing_row(db)
    if state is None:
        state = LicensingState(instance_id=pinned or str(uuid.uuid4()))
        db.add(state)
    else:
        db.refresh(state)
        if pinned and state.instance_id != pinned:
            _rebind_instance_id(state, pinned)
        elif not state.instance_id:
            state.instance_id = str(uuid.uuid4())
    # a lookup that found the row under the lock ends its transaction too:
    # the lock is held until then
    if not commit:
        db.flush()
        return state
    db.commit()
    db.refresh(state)
    return state


def _rebind_instance_id(state: LicensingState, instance_id: str) -> None:
    """Move the row to a pinned id. An entitlement is signed for one id, so
    one held for the old id is dropped rather than carried over; spent trials
    stay spent."""
    old_id = state.instance_id
    state.instance_id = instance_id
    if state.payload_json is None and state.status == "none":
        return
    error = (
        f"Instance id changed from {old_id} to {instance_id} (BORG_UI_INSTANCE_ID); "
        "the entitlement issued for the old id was removed. Activate or import "
        "one for this id."
    )
    _reset_entitlement(state, status="none", refresh_error=error)
    logger.warning(
        "Licensing instance id rebound; entitlement for the old id removed",
        old_instance_id=old_id,
        instance_id=instance_id,
    )


def get_effective_plan_value(db: Session, *, commit: bool = True) -> str:
    state = get_or_create_licensing_state(db, commit=commit)
    refresh_status_if_expired(state)
    if commit:
        db.commit()
    return state.plan if state.status == "active" else "community"


def refresh_status_if_expired(state: LicensingState) -> None:
    now = utc_now()
    starts_at = _to_utc(state.starts_at)
    expires_at = _to_utc(state.expires_at)

    if state.status != "active":
        return

    if starts_at and now < starts_at:
        state.status = "none"
        state.plan = "community"
        return

    if expires_at and now >= expires_at:
        state.status = "expired"
        state.plan = "community"


def _granted_overrides(payload: dict[str, Any]) -> list[str]:
    """The features an entitlement document grants on top of its plan."""
    return [
        o.get("feature")
        for o in (payload or {}).get("feature_overrides", []) or []
        if o.get("enabled") is True and o.get("feature")
    ]


def get_entitlement_summary(db: Session) -> dict[str, Any]:
    state = get_or_create_licensing_state(db)
    refresh_status_if_expired(state)
    db.commit()

    payload = state.payload_json or {}
    refresh_after = _parse_dt(payload.get("refresh_after"))
    is_full_access = bool(state.is_trial and state.status == "active")
    granted = _granted_overrides(payload)
    expires_at = serialize_datetime(state.expires_at)

    return {
        "status": state.status,
        "access_level": _access_level(state),
        "is_full_access": is_full_access,
        "full_access_consumed": state.trial_consumed,
        "expires_at": serialize_datetime(state.expires_at),
        "starts_at": serialize_datetime(state.starts_at),
        "refresh_after": serialize_datetime(refresh_after),
        "instance_id": state.instance_id,
        "entitlement_id": state.entitlement_id,
        "key_id": state.key_id,
        "license_id": state.license_id,
        "customer_id": state.customer_id,
        # The tier as sold. Lite is gated as Pro, so access_level says "pro";
        # this is the name the reader paid for and expects to see.
        "license_plan": payload.get("license_plan")
        if state.status == "active"
        else None,
        "ui_state": _ui_state(state),
        # The features a per-feature trial is currently granting, and the
        # ones whose trial has run out, so the UI can count down and then
        # say the trial ended instead of offering it again (spec
        # 2026-09-21-community-teasers-and-feature-trials, section 3).
        "trial_features": [
            {"feature": f, "expires_at": expires_at}
            for f in (granted if state.status == "active" else [])
        ],
        # Everything this install has spent that it is not being granted
        # right now, whether the entitlement that granted it is expired or
        # already cleared.
        "expired_trial_features": sorted(
            set(state.trial_features_used or [])
            - set(granted if state.status == "active" else [])
        ),
        "last_refresh_at": serialize_datetime(state.last_refresh_at),
        "last_refresh_error": state.last_refresh_error,
    }


def get_feature_access(db: Session, *, commit: bool = True) -> dict[str, bool]:
    from app.core.features import FEATURES

    state = get_or_create_licensing_state(db, commit=commit)
    refresh_status_if_expired(state)
    current_plan = state.plan if state.status == "active" else "community"
    effective = {
        feature: PLAN_RANK[current_plan] >= PLAN_RANK[required.value]
        for feature, required in FEATURES.items()
    }

    # Overrides ride on the entitlement document, so they end when it does.
    # refresh_status_if_expired only flips status and plan; payload_json stays
    # until the next _clear_entitlement, and an expired feature trial that
    # kept granting its feature would never end.
    payload = state.payload_json if state.status == "active" else {}
    for override in (payload or {}).get("feature_overrides", []) or []:
        feature = override.get("feature")
        enabled = override.get("enabled")
        if feature in effective and isinstance(enabled, bool):
            effective[feature] = enabled

    return effective


def _clear_entitlement(
    db: Session,
    state: LicensingState,
    *,
    status: str,
    refresh_error: str | None = None,
) -> None:
    _reset_entitlement(state, status=status, refresh_error=refresh_error)
    db.commit()


def _reset_entitlement(
    state: LicensingState, *, status: str, refresh_error: str | None
) -> None:
    state.plan = "community"
    state.status = status
    state.is_trial = False
    state.license_key = None
    state.entitlement_id = None
    state.key_id = None
    state.customer_id = None
    state.license_id = None
    state.max_users = None
    state.issued_at = None
    state.starts_at = None
    state.expires_at = None
    state.payload_json = None
    state.signature = None
    state.last_refresh_at = utc_now()
    state.last_refresh_error = refresh_error


def _normalize_service_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        return response.text or f"HTTP {response.status_code}"

    error = payload.get("error")
    if isinstance(error, dict):
        return (
            error.get("message") or error.get("code") or f"HTTP {response.status_code}"
        )
    return response.text or f"HTTP {response.status_code}"


def _validate_entitlement_document(
    state: LicensingState, payload: Any, signature: Any
) -> str | None:
    if not isinstance(payload, dict) or not isinstance(signature, str):
        return "Activation service returned malformed entitlement"

    if payload.get("instance_id") != state.instance_id:
        return "Entitlement instance_id does not match this Borg UI instance."

    if not _validate_signature(payload, signature):
        return "Entitlement signature validation failed"

    return None


def _apply_entitlement(
    db: Session,
    state: LicensingState,
    payload: dict[str, Any],
    signature: str,
    key_id: str | None = None,
    refresh_error: str | None = None,
    license_key: str | None = None,
) -> None:
    state.entitlement_id = payload.get("entitlement_id")
    state.key_id = key_id
    if license_key is not None:
        state.license_key = license_key
    state.customer_id = payload.get("customer_id")
    state.license_id = payload.get("license_id")
    state.plan = payload.get("plan") or "community"
    state.status = payload.get("status") or "active"
    state.is_trial = bool(payload.get("is_trial"))
    state.trial_consumed = bool(state.trial_consumed or payload.get("is_trial"))
    state.max_users = payload.get("max_users")
    state.issued_at = _parse_dt(payload.get("issued_at"))
    state.starts_at = _parse_dt(payload.get("starts_at"))
    state.expires_at = _parse_dt(payload.get("expires_at"))
    state.last_refresh_at = utc_now()
    state.last_refresh_error = refresh_error
    state.payload_json = payload
    state.signature = signature
    # A trial is spent the moment it is granted, not when it lapses: by then
    # this document is gone. Recorded by feature, so a later release's own
    # features are still on offer.
    granted = _granted_overrides(payload)
    if granted:
        state.trial_features_used = sorted(
            set(state.trial_features_used or []) | set(granted)
        )
    refresh_status_if_expired(state)
    db.commit()


async def _post_activation(
    endpoint_path: str, request_payload: dict[str, Any]
) -> dict[str, Any]:
    if not settings.activation_service_url:
        raise RuntimeError("Activation service URL is not configured.")

    endpoint = settings.activation_service_url.rstrip("/") + endpoint_path
    async with httpx.AsyncClient(timeout=settings.activation_timeout_seconds) as client:
        response = await client.post(
            endpoint, json=request_payload, headers=_get_auth_headers()
        )
        if response.status_code >= 400:
            raise RuntimeError(_normalize_service_error(response))
        return response.json()


def _should_refresh(state: LicensingState) -> bool:
    if not settings.activation_service_url:
        return False

    payload = state.payload_json or {}
    refresh_after = _parse_dt(payload.get("refresh_after"))
    now = utc_now()

    if refresh_after and now >= refresh_after:
        return True

    if state.last_refresh_at is None:
        return state.status == "active"

    return (now - _to_utc(state.last_refresh_at)).total_seconds() >= (
        settings.activation_refresh_interval_hours * 60 * 60
    )


def _access_level(state: LicensingState) -> str:
    if state.status == "active" and state.is_trial:
        return "full_access"
    if state.status == "active":
        return state.plan or "community"
    return "community"


def _ui_state(state: LicensingState) -> str:
    if state.status == "active" and state.is_trial:
        return "full_access_active"
    # A feature trial is an active entitlement on the community plan: it grants
    # its features and nothing else, so the licensing screen must keep offering
    # the key field and the buy link rather than reading it as a paid license.
    if state.status == "active" and (state.plan or "community") != "community":
        return "paid_active"
    # ...and while it runs, this install is not an install whose access has
    # lapsed: saying "full access has ended, you are on Community now" over a
    # running trial contradicts the countdown beside it.
    if state.status == "active" and _granted_overrides(state.payload_json or {}):
        return "community"
    if state.trial_consumed:
        return "full_access_expired"
    return "community"


async def sync_licensing_state(db: Session, *, app_version: str) -> None:
    state = get_or_create_licensing_state(db)
    refresh_status_if_expired(state)

    if state.status == "active":
        if _should_refresh(state):
            await refresh_entitlement(db, app_version=app_version)
        else:
            db.commit()
        return

    await attempt_auto_full_access_activation(db, app_version)


async def attempt_auto_full_access_activation(db: Session, app_version: str) -> None:
    state = get_or_create_licensing_state(db)
    refresh_status_if_expired(state)

    if state.trial_consumed:
        if _should_refresh(state):
            await refresh_entitlement(db, app_version=app_version)
        else:
            db.commit()
        return

    if not settings.activation_service_url:
        logger.debug("Activation service URL not configured; staying on community plan")
        db.commit()
        return

    request_payload = {
        "instance_id": state.instance_id,
        "app": "borg-ui",
        "app_version": app_version,
        "hostname": os.getenv("HOSTNAME"),
        "fingerprint": None,
        "requested_plan": "enterprise",
    }

    try:
        data = await _post_activation("/v1/trials/activate", request_payload)
    except Exception as exc:
        state.last_refresh_at = utc_now()
        state.last_refresh_error = str(exc)
        db.commit()
        logger.warning("Automatic full access activation failed", error=str(exc))
        return

    result = data.get("result")
    if result == "denied":
        state.trial_consumed = data.get("reason") == "trial_already_used"
        state.last_refresh_at = utc_now()
        state.last_refresh_error = None
        db.commit()
        return

    entitlement = data.get("entitlement") or {}
    payload = entitlement.get("payload")
    signature = entitlement.get("signature")
    key_id = entitlement.get("key_id")
    error = _validate_entitlement_document(state, payload, signature)
    if error:
        state.last_refresh_at = utc_now()
        state.last_refresh_error = error
        db.commit()
        logger.warning(
            "Automatic full access activation returned invalid entitlement", error=error
        )
        return

    _apply_entitlement(db, state, payload, signature, key_id=key_id)


async def refresh_entitlement(db: Session, *, app_version: str) -> dict[str, Any]:
    state = get_or_create_licensing_state(db)
    refresh_status_if_expired(state)

    try:
        data = await _post_activation(
            "/v1/entitlements/refresh",
            {
                "instance_id": state.instance_id,
                "current_entitlement_id": state.entitlement_id,
                "app_version": app_version,
            },
        )
    except Exception as exc:
        state.last_refresh_at = utc_now()
        state.last_refresh_error = str(exc)
        db.commit()
        raise

    result = data.get("result")
    if result == "unchanged":
        state.last_refresh_at = utc_now()
        state.last_refresh_error = None
        db.commit()
        return {"result": "unchanged", "entitlement": get_entitlement_summary(db)}

    if result == "downgraded":
        _clear_entitlement(db, state, status="expired")
        return {"result": "downgraded", "entitlement": get_entitlement_summary(db)}

    entitlement = data.get("entitlement") or {}
    payload = entitlement.get("payload")
    signature = entitlement.get("signature")
    key_id = entitlement.get("key_id")
    error = _validate_entitlement_document(state, payload, signature)
    if error:
        state.last_refresh_at = utc_now()
        state.last_refresh_error = error
        db.commit()
        raise RuntimeError(error)

    _apply_entitlement(db, state, payload, signature, key_id=key_id)
    return {"result": result or "updated", "entitlement": get_entitlement_summary(db)}


async def activate_paid_license(
    db: Session, *, license_key: str, app_version: str
) -> dict[str, Any]:
    state = get_or_create_licensing_state(db)
    data = await _post_activation(
        "/v1/licenses/activate",
        {
            "instance_id": state.instance_id,
            "license_key": license_key,
            "app_version": app_version,
        },
    )

    entitlement = data.get("entitlement") or {}
    payload = entitlement.get("payload")
    signature = entitlement.get("signature")
    key_id = entitlement.get("key_id")
    error = _validate_entitlement_document(state, payload, signature)
    if error:
        state.last_refresh_at = utc_now()
        state.last_refresh_error = error
        db.commit()
        raise RuntimeError(error)

    # The key rides along with the entitlement so one commit persists both:
    # a key stored separately can end up paired with the wrong licence.
    _apply_entitlement(
        db, state, payload, signature, key_id=key_id, license_key=license_key
    )
    return {
        "result": data.get("result") or "activated",
        "entitlement": get_entitlement_summary(db),
    }


async def request_feature_trial(
    db: Session, *, feature: str, app_version: str
) -> dict[str, Any]:
    """Ask the activation service for a time limited trial of one feature.

    The same `/v1/trials/activate` endpoint as the one time full access
    trial, with `requested_feature` added: the answer is the same `denied`
    or `entitlement` document, so nothing new is parsed here. A service
    that does not know the field answers `denied`, which the UI reports as
    "not available" (spec
    2026-09-21-community-teasers-and-feature-trials, section 3).

    How long the trial runs, and whether one is granted at all, is the
    service's call. This install only records what it is handed.
    """
    from app.core.features import FEATURES

    if feature not in FEATURES:
        raise RuntimeError(f"Unknown feature: {feature!r}")

    state = get_or_create_licensing_state(db)
    data = await _post_activation(
        "/v1/trials/activate",
        {
            "instance_id": state.instance_id,
            "app": "borg-ui",
            "app_version": app_version,
            "hostname": os.getenv("HOSTNAME"),
            "fingerprint": None,
            "requested_feature": feature,
        },
    )

    if data.get("result") == "denied":
        state.last_refresh_at = utc_now()
        db.commit()
        return {
            "result": "denied",
            "reason": data.get("reason"),
            "entitlement": get_entitlement_summary(db),
        }

    entitlement = data.get("entitlement") or {}
    payload = entitlement.get("payload")
    signature = entitlement.get("signature")
    error = _validate_entitlement_document(state, payload, signature)
    if error:
        state.last_refresh_at = utc_now()
        state.last_refresh_error = error
        db.commit()
        raise RuntimeError(error)

    _apply_entitlement(db, state, payload, signature, key_id=entitlement.get("key_id"))
    return {
        "result": data.get("result") or "activated",
        "entitlement": get_entitlement_summary(db),
    }


async def request_paywall_offer(
    db: Session, *, trigger: str, intent_days: int
) -> dict[str, Any]:
    """Ask the activation service for this install's one-time offer.

    Sent only when the user clicks "claim" in an upgrade card. The service
    decides whether to issue it (once per instance, ever) and answers either
    `issued` with an offer id for the buy link, or `denied` with a reason.
    Nothing is stored here: the entitlement does not change.
    """
    if trigger not in ("expired", "repeat"):
        raise RuntimeError(f"Unknown offer trigger: {trigger!r}")
    state = get_or_create_licensing_state(db)
    data = await _post_activation(
        "/v1/offers/claim",
        {
            "instance_id": state.instance_id,
            "trigger": trigger,
            "intent_days": max(0, int(intent_days)),
        },
    )
    if data.get("result") == "issued":
        # Without an id or an end date it cannot go on a buy link. An error,
        # not a refusal: the app remembers refusals, and this one may pass.
        if not data.get("offer_id") or not data.get("expires_at"):
            raise RuntimeError("Offer service answered without an offer id or end date")
        return {
            "result": "issued",
            "offer_id": data.get("offer_id"),
            "percent": data.get("percent"),
            "expires_at": data.get("expires_at"),
        }
    return {"result": "denied", "reason": data.get("reason") or "denied"}


async def deactivate_paid_license(db: Session) -> dict[str, Any]:
    state = get_or_create_licensing_state(db)
    if not state.license_id:
        raise RuntimeError("No active paid license is stored for this instance")

    data = await _post_activation(
        "/v1/licenses/deactivate",
        {
            "instance_id": state.instance_id,
            "license_id": state.license_id,
        },
    )
    _clear_entitlement(db, state, status="none")
    return {
        "result": data.get("result") or "deactivated",
        "entitlement": get_entitlement_summary(db),
    }


def _require_license_key(db: Session) -> tuple[LicensingState, str]:
    state = get_or_create_licensing_state(db)
    if not state.license_key:
        raise RuntimeError(
            "No license key is stored on this instance. Activate again with your "
            "license key to manage seats."
        )
    return state, state.license_key


async def list_license_seats(db: Session) -> dict[str, Any]:
    """Every installation currently holding a seat on this license.

    The license key is the credential; the seat list belongs to the license,
    not to this instance, so it is always fetched live.
    """
    state, license_key = _require_license_key(db)
    data = await _post_activation("/v1/licenses/seats", {"license_key": license_key})
    # Ours last: the service must not be able to relabel which seat is this one.
    return {**data, "instance_id": state.instance_id}


async def release_license_seat(db: Session, *, instance_id: str) -> dict[str, Any]:
    state, license_key = _require_license_key(db)
    if instance_id == state.instance_id:
        raise RuntimeError("Use deactivate to release the seat held by this instance.")
    data = await _post_activation(
        "/v1/licenses/seats/release",
        {"license_key": license_key, "instance_id": instance_id},
    )
    return {"result": data.get("result") or "released"}


def import_offline_entitlement(db: Session, document: dict[str, Any]) -> dict[str, Any]:
    state = get_or_create_licensing_state(db)
    payload = document.get("payload")
    signature = document.get("signature")
    key_id = document.get("key_id")
    error = _validate_entitlement_document(state, payload, signature)
    if error:
        raise RuntimeError(error)

    _apply_entitlement(db, state, payload, signature, key_id=key_id)
    return {"result": "imported", "entitlement": get_entitlement_summary(db)}
