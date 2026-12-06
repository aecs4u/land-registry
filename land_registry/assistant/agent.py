"""PydanticAI agent factory backed by the shared AECS4U tool service."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel

from aecs4u_assistant_tools import ToolContext, ToolService
from aecs4u_assistant_tools.agent import create_agent, create_service_toolset, usage_limits

from .tools import (
    build_land_registry_tool_service,
    with_approved_tool_calls,
)


LAND_REGISTRY_ASSISTANT_INSTRUCTIONS = """You are the Land Registry assistant for the authenticated app user.

Use the registered Land Registry tools for parcel facts. Treat unavailable data as unavailable, never as zero or
as evidence that a condition is absent. Preserve the source, reference period, match method, and spatial scope
when summarizing a result. Parcel comparisons are not comparable unless those properties match. Do not infer
building floor area, roof area, valuation, or financial assumptions from parcel geometry. Ask the user to select
among ambiguous search results. Explain that municipal solar yield is a screening scenario, not a parcel or roof
estimate. For saved-parcel writes, wait for the host application to confirm the exact requested change; never
claim a write succeeded unless its tool result confirms it. Do not expose internal IDs unless needed to disambiguate
the user's selected parcel."""


def build_land_registry_agent(
    *,
    model: Any,
    context: ToolContext,
    service: ToolService | None = None,
    approved_tool_calls: Iterable[tuple[str, Mapping[str, Any] | BaseModel]] = (),
    instructions: str = LAND_REGISTRY_ASSISTANT_INSTRUCTIONS,
    name: str = "land-registry-assistant",
    agent_options: Mapping[str, Any] | None = None,
) -> Any:
    """Create a per-user PydanticAI agent using only registered Land Registry tools.

    The caller chooses and configures ``model`` and supplies a trusted
    ``ToolContext`` derived from the app's authenticated user. Confirmed writes
    are bound to their exact validated arguments, not just to a tool name.
    Conversation history remains owned by the caller.
    """
    if not context.principal_id:
        raise ValueError("An authenticated ToolContext is required")
    scoped_context = with_approved_tool_calls(context, approved_tool_calls)
    tool_service = service or build_land_registry_tool_service()
    toolset = create_service_toolset(tool_service, scoped_context)
    return create_agent(
        model,
        toolset,
        instructions=instructions,
        name=name,
        **dict(agent_options or {}),
    )


def land_registry_usage_limits(*, request_limit: int = 8, tool_calls_limit: int = 8) -> Any:
    """Construct bounded PydanticAI request/tool-call limits for one user turn."""
    return usage_limits(request_limit=request_limit, tool_calls_limit=tool_calls_limit)


async def run_land_registry_agent(
    agent: Any,
    prompt: str,
    *,
    request_limit: int = 8,
    tool_calls_limit: int = 8,
    **run_options: Any,
) -> Any:
    """Run one assistant turn with bounded model requests and tool calls.

    Conversation history and any provider-specific run options remain with the
    caller. A caller may provide its own ``usage_limits`` explicitly.
    """
    limits = run_options.pop("usage_limits", None)
    if limits is None:
        limits = land_registry_usage_limits(
            request_limit=request_limit,
            tool_calls_limit=tool_calls_limit,
        )
    return await agent.run(prompt, usage_limits=limits, **run_options)
