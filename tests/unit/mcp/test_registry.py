"""Tool registry (plan Task 4)."""

import pytest
from pydantic import BaseModel, Field

from app.mcp.levels import Level
from app.mcp.registry import top_level, tool, tools_for
from app.mcp.render import ToolResult


class EchoArgs(BaseModel):
    word: str = Field(description="What to echo", examples=["hello"])


def register_pair():
    @tool(
        name="zz_read_echo",
        title="Echo",
        description="Echo a word back. " * 3,
        level=Level.READ,
        routes=(),
    )
    async def read_echo(ctx, args: EchoArgs) -> ToolResult:
        return ToolResult(f"✓ {args.word}", {"word": args.word})

    @tool(
        name="zz_full_echo",
        title="Echo loudly",
        description="Echo a word back loudly. " * 3,
        level=Level.FULL,
        routes=(),
        read_only=False,
        destructive=True,
    )
    async def full_echo(ctx, args: EchoArgs) -> ToolResult:
        return ToolResult(args.word.upper())


@pytest.mark.unit
def test_tools_for_filters_by_level(scratch_tools):
    register_pair()
    read_names = {spec.name for spec in tools_for(Level.READ)}
    full_names = {spec.name for spec in tools_for(Level.FULL)}
    assert "zz_read_echo" in read_names and "zz_full_echo" not in read_names
    assert {"zz_read_echo", "zz_full_echo"} <= full_names


@pytest.mark.unit
def test_duplicate_name_raises(scratch_tools):
    register_pair()
    with pytest.raises(ValueError):

        @tool(
            name="zz_read_echo", title="x", description="x", level=Level.READ, routes=()
        )
        async def again(ctx, args: EchoArgs) -> ToolResult: ...


@pytest.mark.unit
def test_input_schema_is_the_model_schema(scratch_tools):
    register_pair()
    assert (
        scratch_tools["zz_read_echo"].input_model.model_json_schema()
        == EchoArgs.model_json_schema()
    )


@pytest.mark.unit
def test_top_level_follows_the_registered_tools(scratch_tools):
    from app.mcp import tools  # noqa: F401  (the real catalog)

    assert top_level() == Level.FULL  # phase 5 ships full tools
    register_pair()
    assert top_level() == Level.FULL


# Spec 5.5 Full table: C is "always", c is "routine" (5.6).
SPEC_CONFIRM = {
    "prune_repository": "routine",
    "delete_archives": "routine",
    "delete_backup_plan": "routine",
    "delete_schedule": "routine",
    "delete_script": "routine",
    "delete_notification_channel": "routine",
    "delete_ssh_connection": "routine",
    "delete_ssh_key": "routine",
    "forget_host_key": "routine",
    "remove_agent": "routine",
    "clean_up_logs": "routine",
    "restore_files_overwrite": "always",
    "break_repository_lock": "always",
    "remove_repository": "always",
    "delete_repository_permanently": "always",
    "wipe_repository": "always",
    "delete_user": "always",
}


@pytest.mark.unit
def test_full_tools_declare_confirm_as_the_spec_says():
    from app.mcp import tools  # noqa: F401  (the real catalog)
    from app.mcp.confirm import Confirmable
    from app.mcp.registry import REGISTRY

    for spec in REGISTRY.values():
        if spec.level == Level.FULL:
            assert SPEC_CONFIRM.get(spec.name) == spec.confirm, spec.name
            assert issubclass(spec.input_model, Confirmable), spec.name
            assert spec.destructive and not spec.read_only, spec.name
            assert not spec.idempotent, spec.name
        else:
            assert spec.confirm is None, spec.name


@pytest.mark.unit
def test_routine_tools_say_skip_runs_on_the_first_call():
    from app.mcp import tools  # noqa: F401
    from app.mcp.registry import REGISTRY

    for spec in REGISTRY.values():
        if spec.confirm == "routine":
            assert "skip routine confirmations" in spec.description, spec.name
