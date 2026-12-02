"""MCP usage events (spec 5.13): closed props, never names or arguments."""

import httpx
import pytest

from app.mcp import usage
from app.mcp.activity import OUTCOMES
from app.mcp.client import ApiError
from app.mcp.errors import error_class
from app.mcp.levels import LEVEL_NAMES, Level
from app.mcp.registry import REGISTRY
from app.mcp.render import BadCursor
from app.mcp.resolve import Ambiguous, NotFound


@pytest.mark.unit
@pytest.mark.parametrize(
    "ms,bucket",
    [
        (0, "lt_1s"),
        (999, "lt_1s"),
        (1000, "1_5s"),
        (5000, "5_30s"),
        (30_000, "30_120s"),
        (120_000, "gt_120s"),
    ],
)
def test_duration_buckets(ms, bucket):
    assert usage.duration_bucket(ms) == bucket


@pytest.mark.unit
def test_unknown_tool_name_is_not_sent(events):
    usage.tool_call(
        tool="photos at /home/alice",
        level=Level.READ,
        outcome="denied_level",
        error_class="permission",
        duration_ms=0,
    )
    assert events == [
        (
            "MCP - ToolCall",
            {
                "tool": "unknown",
                "level": "read",
                "outcome": "denied_level",
                "error_class": "permission",
                "duration_bucket": "lt_1s",
            },
        )
    ]


@pytest.mark.unit
def test_props_are_closed(events):
    import app.mcp.tools  # noqa: F401

    tool = next(iter(REGISTRY))
    usage.tool_call(
        tool=tool, level=Level.FULL, outcome="ok", error_class=None, duration_ms=12
    )
    usage.confirmation(tool=tool, step="previewed")
    usage.client_connected(connection_id=1, client_name="claude-code", level=Level.READ)
    usage.prompt_used(prompt="health-check")
    usage.connection_event(
        "LevelChanged", level="manage", skip_routine_confirmations=False
    )
    usage.feature_blocked()

    closed = {
        "tool": set(REGISTRY) | {"unknown"},
        "level": set(LEVEL_NAMES),
        "outcome": set(OUTCOMES),
        "error_class": set(usage.ERROR_CLASSES),
        "duration_bucket": set(usage.DURATION_BUCKETS),
        "step": set(usage.CONFIRMATION_STEPS),
        "client": set(usage.CLIENTS),
        "prompt": set(usage.PROMPT_NAMES),
        "feature": {"mcp"},
        "surface": {"mcp"},
    }
    expected_keys = {
        "MCP - ToolCall": {
            "tool",
            "level",
            "outcome",
            "error_class",
            "duration_bucket",
        },
        "MCP - Confirmation": {"tool", "step"},
        "MCP - ClientConnected": {"client", "level"},
        "MCP - PromptUsed": {"prompt"},
        "MCP - LevelChanged": {"level", "skip_routine_confirmations"},
        "Plan - FeatureBlocked": {"feature", "surface"},
    }
    assert [name for name, _ in events] == list(expected_keys)
    for name, props in events:
        assert set(props) == expected_keys[name]
        for key, value in props.items():
            if isinstance(value, bool) or value is None:
                continue
            assert value in closed[key], (name, key, value)


@pytest.mark.unit
@pytest.mark.parametrize(
    "exc,expected",
    [
        (None, None),
        (httpx.ReadTimeout("slow"), "timeout"),
        (ApiError(400), "validation"),
        (ApiError(422), "validation"),
        (ApiError(401), "auth"),
        (ApiError(403), "permission"),
        (ApiError(404), "not_found"),
        (ApiError(409), "conflict"),
        (ApiError(429), "rate_limited"),
        (ApiError(500), "server"),
        (ApiError(503), "server"),
        (ApiError(418), "client"),
        (NotFound("x"), "not_found"),
        (Ambiguous("x"), "validation"),
        (BadCursor(), "validation"),
        (RuntimeError("boom"), "unknown"),
    ],
)
def test_error_class_maps_statuses(exc, expected):
    assert error_class(exc) == expected


@pytest.mark.unit
def test_builders_never_raise(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("queue gone")

    monkeypatch.setattr("app.services.analytics_sender.send", boom)
    usage.tool_call(
        tool="x", level=Level.READ, outcome="ok", error_class=None, duration_ms=1
    )
    usage.feature_blocked()


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,client",
    [
        ("claude-code", "claude-code"),
        ("claude-ai", "claude-desktop"),
        ("Cursor", "cursor"),
        ("cursor-vscode", "cursor"),
        ("Visual Studio Code", "vscode"),
        ("windsurf-client", "windsurf"),
        ("/home/alice/bin/thing", "other"),
        ("", "other"),
    ],
)
def test_client_name_is_normalized(name, client):
    assert usage.normalize_client(name) == client


@pytest.mark.unit
def test_prompt_names_match_the_prompts():
    from app.mcp.prompts import PROMPTS

    assert set(PROMPTS) == set(usage.PROMPT_NAMES)
