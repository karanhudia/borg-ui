"""Prompts (spec 5.10, phase 6 Task 4)."""

import re

import pytest

from app.mcp.levels import Level


@pytest.fixture
def connect(mcp, create_connection, admin_headers):
    def make(level):
        _, token = create_connection(admin_headers, name=f"{level} laptop", level=level)
        return mcp(token)

    return make


def _names(prompts):
    return sorted(p["name"] for p in prompts)


@pytest.mark.unit
def test_read_lists_only_read_prompts(connect):
    assert _names(connect("read").list_prompts()) == [
        "health-check",
        "weekly-report",
        "why-did-it-fail",
    ]


@pytest.mark.unit
def test_full_lists_all_six(connect):
    prompts = connect("full").list_prompts()
    assert _names(prompts) == sorted(
        [
            "health-check",
            "set-up-backup",
            "restore-a-file",
            "free-up-space",
            "why-did-it-fail",
            "weekly-report",
        ]
    )
    assert all(p["title"] and p["description"] for p in prompts)


@pytest.mark.unit
def test_every_prompt_names_only_registered_tools():
    import app.mcp.tools  # noqa: F401
    from app.mcp.prompts import PROMPTS
    from app.mcp.registry import REGISTRY

    conditional = {
        ("free-up-space", "prune_repository"),
        ("free-up-space", "compact_repository"),
    }
    for prompt in PROMPTS.values():
        text = prompt.render({})
        named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text))
        assert named, prompt.name
        for tool in named:
            assert tool in REGISTRY, (prompt.name, tool)
            if (prompt.name, tool) not in conditional:
                assert REGISTRY[tool].level <= prompt.level, (prompt.name, tool)


@pytest.mark.unit
def test_get_prompt_quotes_the_argument(connect):
    session = connect("operate")
    text = session.get_prompt("restore-a-file", file="notes.md")["text"]
    assert 'The user said: "notes.md"' in text
    long = session.get_prompt("restore-a-file", file="x" * 5000)["text"]
    assert '"' + "x" * 200 + '"' in long
    assert "x" * 201 not in long


@pytest.mark.unit
def test_prompt_without_arguments_still_renders(connect):
    text = connect("operate").get_prompt("restore-a-file")["text"]
    assert "search_files" in text and "The user said" not in text


@pytest.mark.unit
def test_prompt_above_level_is_refused(connect):
    result = connect("read").get_prompt("set-up-backup")
    assert "needs manage" in result["error"]


@pytest.mark.unit
def test_gated_install_refuses_prompts(connect, test_db):
    from app.database.models import LicensingState

    session = connect("read")
    test_db.query(LicensingState).update({"plan": "community"})
    test_db.commit()
    assert "Borg UI Pro" in session.get_prompt("health-check")["error"]


@pytest.mark.unit
def test_prompt_used_event(connect, events):
    connect("read").get_prompt("health-check")
    assert ("MCP - PromptUsed", {"prompt": "health-check"}) in events


@pytest.mark.unit
def test_unknown_prompt_sends_nothing(connect, events):
    session = connect("read")
    events.clear()
    result = session.get_prompt("photos at /home/alice")
    assert "no Borg UI prompt" in result["error"]
    assert events == []


@pytest.mark.unit
def test_prompts_for_filters_by_level():
    from app.mcp.prompts import prompts_for

    assert len(prompts_for(Level.READ)) == 3
    assert len(prompts_for(Level.FULL)) == 6
