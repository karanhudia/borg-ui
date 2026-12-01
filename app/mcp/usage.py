"""MCP usage events (spec 2026-11-14-mcp-server, 5.13).

Every prop is a registry tool name, a prompt name, a level label, a bool or
a value from a closed list below: never arguments, names, paths or client
text. Sending goes through `analytics_sender`, which applies the opt-out and
the on/off switch. None of these raise.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from app.mcp.levels import Level
from app.services import analytics_sender

CLIENTS = ("claude-code", "claude-desktop", "cursor", "vscode", "windsurf", "other")
DURATION_BUCKETS = ("lt_1s", "1_5s", "5_30s", "30_120s", "gt_120s")
CONFIRMATION_STEPS = (
    "previewed",
    "confirmed",
    "expired",
    "mismatched",
    "skipped_by_setting",
)
ERROR_CLASSES = (
    "network",
    "timeout",
    "validation",
    "auth",
    "permission",
    "not_found",
    "conflict",
    "rate_limited",
    "server",
    "client",
    "unknown",
)
PROMPT_NAMES = (
    "health-check",
    "set-up-backup",
    "restore-a-file",
    "free-up-space",
    "why-did-it-fail",
    "weekly-report",
)
TOOL_CALL_HOURLY_CAP = 120
HOURLY_CAP = 30

# (connection id, client, UTC date) already reported.
# ponytail: per process, fine while gunicorn runs one worker (entrypoint.sh);
# a restart can send a second event that day.
_clients_seen: set[tuple[int, str, str]] = set()


def _send(name: str, props: dict, cap: int) -> None:
    try:
        analytics_sender.send(name, props, hourly_cap=cap)
    except Exception:
        pass


def duration_bucket(ms: int) -> str:
    seconds = ms / 1000
    if seconds < 1:
        return "lt_1s"
    if seconds < 5:
        return "1_5s"
    if seconds < 30:
        return "5_30s"
    if seconds < 120:
        return "30_120s"
    return "gt_120s"


def tool_call(
    *,
    tool: str,
    level: Level,
    outcome: str,
    error_class: Optional[str],
    duration_ms: int,
) -> None:
    from app.mcp.registry import REGISTRY

    _send(
        "MCP - ToolCall",
        {
            "tool": tool if tool in REGISTRY else "unknown",
            "level": level.label,
            "outcome": outcome,
            "error_class": error_class if error_class in ERROR_CLASSES else None,
            "duration_bucket": duration_bucket(duration_ms),
        },
        TOOL_CALL_HOURLY_CAP,
    )


def confirmation(*, tool: str, step: str) -> None:
    _send("MCP - Confirmation", {"tool": tool, "step": step}, HOURLY_CAP)


def normalize_client(name: str) -> str:
    name = (name or "").lower()
    if "claude-code" in name:
        return "claude-code"
    if "claude-ai" in name or "claude desktop" in name:
        return "claude-desktop"
    if "cursor" in name:
        return "cursor"
    if "visual studio code" in name or "vscode" in name:
        return "vscode"
    if "windsurf" in name:
        return "windsurf"
    return "other"


def client_connected(*, connection_id: int, client_name: str, level: Level) -> None:
    client = normalize_client(client_name)
    key = (connection_id, client, datetime.now(timezone.utc).date().isoformat())
    if key in _clients_seen:
        return
    _clients_seen.add(key)
    _send("MCP - ClientConnected", {"client": client, "level": level.label}, HOURLY_CAP)


def prompt_used(*, prompt: str) -> None:
    if prompt in PROMPT_NAMES:
        _send("MCP - PromptUsed", {"prompt": prompt}, HOURLY_CAP)


def connection_event(
    action: Literal["ConnectionCreated", "ConnectionRevoked", "LevelChanged"],
    *,
    level: str,
    skip_routine_confirmations: bool,
) -> None:
    _send(
        f"MCP - {action}",
        {
            "level": level,
            "skip_routine_confirmations": bool(skip_routine_confirmations),
        },
        HOURLY_CAP,
    )


def feature_blocked() -> None:
    _send("Plan - FeatureBlocked", {"feature": "mcp", "surface": "mcp"}, HOURLY_CAP)
