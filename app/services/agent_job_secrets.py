"""Secrets inside agent job payloads.

A job payload carries the secrets its agent needs (the repository passphrase)
under ``secrets``: ``{"BORG_PASSPHRASE": {"value": "..."}}``. The stored row
holds each value encrypted (``{"encrypted": "..."}``, the same Fernet cipher
as ``Repository.passphrase``), the agent is sent the plain value when the job
leaves for it, and API responses show only which secrets a job has.
"""

from __future__ import annotations

from typing import Any

SECRETS_KEY = "secrets"
_PLAIN = "value"
_SEALED = "encrypted"
REDACTED_SECRET = {"redacted": True}


def _secrets_of(payload: Any) -> dict | None:
    if not isinstance(payload, dict):
        return None
    secrets = payload.get(SECRETS_KEY)
    return secrets if isinstance(secrets, dict) else None


def seal_job_payload(payload: Any) -> Any:
    """The payload with every plain secret value encrypted. Idempotent."""
    secrets = _secrets_of(payload)
    if not secrets:
        return payload
    from app.core.security import encrypt_secret

    sealed = {}
    for name, entry in secrets.items():
        if isinstance(entry, dict) and _PLAIN in entry:
            value = entry[_PLAIN]
            rest = {k: v for k, v in entry.items() if k != _PLAIN}
            if value is None:
                sealed[name] = {**rest, _PLAIN: None}
            else:
                sealed[name] = {**rest, _SEALED: encrypt_secret(str(value))}
        else:
            sealed[name] = entry
    return {**payload, SECRETS_KEY: sealed}


def unseal_job_payload(payload: Any) -> Any:
    """The payload as the agent expects it: every secret as a plain value."""
    secrets = _secrets_of(payload)
    if not secrets:
        return payload
    from app.core.security import decrypt_secret

    unsealed = {}
    for name, entry in secrets.items():
        if isinstance(entry, dict) and _SEALED in entry:
            rest = {k: v for k, v in entry.items() if k != _SEALED}
            unsealed[name] = {**rest, _PLAIN: decrypt_secret(entry[_SEALED])}
        else:
            unsealed[name] = entry
    return {**payload, SECRETS_KEY: unsealed}


def redact_job_payload(payload: Any) -> Any:
    """The payload for an API response: secret names only, never a value."""
    secrets = _secrets_of(payload)
    if secrets is None:
        return payload
    return {**payload, SECRETS_KEY: {name: dict(REDACTED_SECRET) for name in secrets}}


def strip_job_secrets(payload: Any) -> Any:
    """The payload without its secrets, for a job that will not run again."""
    if not isinstance(payload, dict) or SECRETS_KEY not in payload:
        return payload
    return {k: v for k, v in payload.items() if k != SECRETS_KEY}
