"""Copy rules from app/mcp/STYLE.md (spec 5.7), checked over every tool,
prompt and string the MCP package writes."""

import ast
import re
from pathlib import Path

import pytest

import app.mcp.tools  # noqa: F401
from app.mcp.prompts import PROMPTS
from app.mcp.registry import REGISTRY

MCP_DIR = Path("app/mcp")
SPEC = Path("docs/engineering/specs/2026-11-14-mcp-server.md")
BANNED = re.compile(r"—|\bsuccessfully\b|\bplease note\b", re.IGNORECASE)

# Titles that differ from the 5.5 table on purpose.
RENAMED = {
    # "(admins)" lives in the description; a title reads like a button.
    "list_users": "List users",
    "delete_user": "Delete a user",
}


def _specs():
    return [*REGISTRY.values(), *PROMPTS.values()]


@pytest.mark.unit
def test_titles_and_descriptions_follow_style():
    for spec in _specs():
        for text in (spec.title, spec.description):
            assert not BANNED.search(text), (spec.name, text)
            assert "!" not in text, (spec.name, text)
        assert len(spec.title) < 40 and not spec.title.endswith("."), spec.name
        assert "(" not in spec.title or spec.name == "restore_files", spec.name
        assert spec.description.endswith("."), spec.name
        assert len(spec.description) < 400, spec.name


def _string_literals(path: Path):
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        )
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            yield node.lineno, node.value


@pytest.mark.unit
def test_source_strings_follow_style():
    found = [
        f"{path}:{line}: {text[:60]!r}"
        for path in sorted(MCP_DIR.rglob("*.py"))
        for line, text in _string_literals(path)
        if BANNED.search(text)
    ]
    assert found == []


def _spec_titles() -> dict[str, str]:
    """Single-tool rows of the 5.5 tables (rows with a slash are shorthand)."""
    titles = {}
    for line in SPEC.read_text().splitlines():
        match = re.match(r"\| `([a-z_]+)` \| ([^|/]+) \| [ROMF] \|", line)
        if match:
            titles[match.group(1)] = match.group(2).strip()
    return titles


@pytest.mark.unit
def test_titles_match_the_spec_or_the_ledger():
    titles = _spec_titles()
    assert len(titles) > 60
    for name, title in titles.items():
        assert REGISTRY[name].title == RENAMED.get(name, title), name
