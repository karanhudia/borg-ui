"""Preview then confirm for destructive tools (spec 2026-11-14-mcp-server, 5.6).

A Full tool computes its preview on every call and hands it to `gate`.
Without a valid code, `gate` stores a hashed single-use code and answers
with the preview. With one, it lets the call run. The code is bound to the
connection, the tool, the arguments and what the preview found (the
binding), so a confirm after the target changed shows a fresh preview
instead of acting on a stale one.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from datetime import datetime, timedelta
from typing import Optional

from anyio import to_thread
from pydantic import BaseModel, ConfigDict, Field

from app.database.models import McpConfirmation
from app.mcp import usage
from app.mcp.context import ToolContext
from app.mcp.db import session_scope
from app.mcp.render import RESULT_CAP, SHORTENED, ToolResult
from app.utils.redaction import redact_secrets

CODE_TTL = timedelta(minutes=5)
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 4
PRUNE_EVERY_S = 3600.0
PRUNE_AFTER = timedelta(days=1)
_last_prune: Optional[float] = None  # monotonic counts from boot, not 0

SKIPPED = (
    "Done without asking first: this connection skips confirmations for "
    "routine deletes."
)
MISMATCH = (
    "That confirmation was for something else, or what it would change has "
    "changed since. Nothing was changed. Here is the preview again."
)
EXPIRED = "That confirmation expired. Nothing was changed. Here is the preview again."
USED = "That confirmation was already used. Nothing was changed. Here is the preview again."


class Confirmable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_code: Optional[str] = Field(
        None,
        description=(
            "The code from the preview, after the user agreed. Leave it out to "
            "see the preview."
        ),
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def args_hash(args: Confirmable, binding: dict) -> str:
    values = args.model_dump(exclude={"confirmation_code"}, mode="json")
    return _sha(
        json.dumps(values, sort_keys=True)
        + "\n"
        + json.dumps(binding, sort_keys=True, default=str)
    )


def _new_code() -> str:
    return "confirm-" + "".join(
        secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH)
    )


def _prune(db, now: datetime) -> None:
    global _last_prune
    if _last_prune is not None and time.monotonic() - _last_prune < PRUNE_EVERY_S:
        return
    _last_prune = time.monotonic()
    db.query(McpConfirmation).filter(
        McpConfirmation.expires_at < now - PRUNE_AFTER
    ).delete(synchronize_session=False)


def _store(app, connection_id: int, tool: str, digest: str, summary: str) -> str:
    code = _new_code()
    now = datetime.utcnow()
    with session_scope(app) as db:
        _prune(db, now)
        db.add(
            McpConfirmation(
                code_hash=_sha(code),
                connection_id=connection_id,
                tool=tool,
                args_hash=digest,
                summary=redact_secrets(summary) or "",
                expires_at=now + CODE_TTL,
                created_at=now,
            )
        )
    return code


def _claim(app, connection_id: int, tool: str, code: str, digest: str) -> Optional[str]:
    """None when the code confirms this call (and is now used), else why not."""
    with session_scope(app) as db:
        row = (
            db.query(McpConfirmation)
            .filter(
                McpConfirmation.code_hash == _sha(code.strip()),
                McpConfirmation.connection_id == connection_id,
                McpConfirmation.tool == tool,
                McpConfirmation.args_hash == digest,
            )
            .order_by(McpConfirmation.id.desc())
            .first()
        )
        if row is None:
            return MISMATCH
        now = datetime.utcnow()
        if row.used_at is not None:
            return USED
        if row.expires_at <= now:
            return EXPIRED
        if _take(db, row.id, now):
            return None
        db.refresh(row)
        return USED if row.used_at else EXPIRED


def _take(db, row_id: int, now: datetime) -> bool:
    """Mark the code used. One winner when two confirms race: only an unused,
    unexpired row is claimed."""
    claimed = (
        db.query(McpConfirmation)
        .filter(
            McpConfirmation.id == row_id,
            McpConfirmation.used_at.is_(None),
            McpConfirmation.expires_at > now,
        )
        .update({"used_at": now}, synchronize_session=False)
    )
    return claimed == 1


def _fit(text: str, budget: int) -> str:
    """Shorten text until its JSON form fits budget (escapes count)."""
    while len(json.dumps(text)) > budget:
        text = text[: len(text) * budget // len(json.dumps(text)) - 1]
    return text


def _preview(tool: str, summary: str, code: str, lead: Optional[str]) -> ToolResult:
    minutes = int(CODE_TTL.total_seconds() // 60)
    body = "\n\n".join([lead, summary]) if lead else summary
    ask = (
        "Nothing was changed yet. Show this to the user and ask before going on. "
        f"To go ahead, call {tool} again with the same arguments and "
        f'confirmation_code "{code}" (valid {minutes} minutes).'
    )
    text = f"{body}\n\n{ask}"
    # Some clients show only structured_content when both are set, so the
    # preview has to be there too or the user sees a bare code. A string is
    # not trimmed by the data cap, so keep it under the cap here.
    # Redact before cutting: a cut can split a secret past recognition, and
    # redaction can grow the text past the budget.
    body = redact_secrets(body) or ""
    budget = RESULT_CAP - len(json.dumps(ask)) - 1000
    short = _fit(body, budget)
    if short != body:
        short = f"{short}\n\n{SHORTENED}"
    preview = f"{short}\n\n{ask}"
    return ToolResult(
        text,
        {"needs_confirmation": True, "confirmation_code": code, "preview": preview},
        outcome="needs_confirmation",
    )


def done(result: ToolResult, ctx: ToolContext) -> ToolResult:
    """The answer of a call that ran: says how it was allowed to run."""
    if ctx.confirm_note:
        result.text = f"{result.text}\n\n{ctx.confirm_note}"
    elif not result.is_error:
        result.outcome = "confirmed"
    return result


async def gate(
    ctx: ToolContext,
    *,
    tool: str,
    args: Confirmable,
    binding: dict,
    summary: str,
    routine: bool,
) -> Optional[ToolResult]:
    """None when the call may run (ctx.confirm_note says how), else the
    preview to answer with."""
    app, connection_id = ctx.api.app, ctx.conn.connection_id
    if routine and ctx.conn.skip_routine:
        ctx.confirm_note = SKIPPED
        usage.confirmation(tool=tool, step="skipped_by_setting")
        return None
    digest = args_hash(args, binding)
    lead = None
    if args.confirmation_code:
        lead = await to_thread.run_sync(
            _claim, app, connection_id, tool, args.confirmation_code, digest
        )
        if lead is None:
            ctx.confirm_note = ""
            usage.confirmation(tool=tool, step="confirmed")
            return None
        usage.confirmation(
            tool=tool, step="expired" if lead == EXPIRED else "mismatched"
        )
    code = await to_thread.run_sync(_store, app, connection_id, tool, digest, summary)
    usage.confirmation(tool=tool, step="previewed")
    return _preview(tool, summary, code, lead)
