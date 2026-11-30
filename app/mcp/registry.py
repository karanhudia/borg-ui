"""Tool registry: every MCP tool declares its level and the routes it calls."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal, Optional, get_type_hints

from pydantic import BaseModel

from app.mcp.levels import Level


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    level: Level
    routes: tuple[str, ...]  # "GET /api/dashboard/overview"
    input_model: type[BaseModel]
    handler: Callable[[Any, BaseModel], Awaitable[Any]]
    read_only: bool = True
    destructive: bool = False
    idempotent: bool = True
    # Full tools only: "always" confirms every time, "routine" may be skipped
    # by the connection's setting (spec 5.5 codes C and c, 5.6).
    confirm: Optional[Literal["always", "routine"]] = None


REGISTRY: dict[str, ToolSpec] = {}


def tool(
    *,
    name: str,
    title: str,
    description: str,
    level: Level,
    routes: tuple[str, ...] | list[str],
    read_only: bool = True,
    destructive: bool = False,
    idempotent: bool = True,
    confirm: Optional[Literal["always", "routine"]] = None,
):
    """Register an async handler `(ctx, args) -> ToolResult`.

    The input model is the annotation of the handler's second parameter.
    """

    def register(handler):
        text = description
        if confirm == "routine":
            text += (
                " If the user turned on skip routine confirmations for this "
                "connection, it runs on the first call with no preview."
            )
        if name in REGISTRY:
            raise ValueError(f"MCP tool registered twice: {name}")
        params = list(inspect.signature(handler).parameters)
        input_model = get_type_hints(handler)[params[1]]
        REGISTRY[name] = ToolSpec(
            name=name,
            title=title,
            description=text,
            level=level,
            routes=tuple(routes),
            input_model=input_model,
            handler=handler,
            read_only=read_only,
            destructive=destructive,
            idempotent=idempotent,
            confirm=confirm,
        )
        return handler

    return register


def tools_for(level: Level) -> list[ToolSpec]:
    return sorted(
        (spec for spec in REGISTRY.values() if spec.level <= level),
        key=lambda spec: spec.name,
    )


def top_level() -> Level:
    """The highest level any registered tool needs. Connections may not be
    set above it, so a level never gains tools silently when a release adds
    them."""
    return max((spec.level for spec in REGISTRY.values()), default=Level.READ)
