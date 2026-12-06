"""Tests for the PydanticAI adapter wiring owned by aecs4u-assistant-tools."""

from unittest.mock import Mock

import pytest

from land_registry.assistant import agent as assistant_agent
from land_registry.assistant.tools import (
    create_land_registry_tool_context,
    tool_approval_fingerprint,
)


def test_agent_factory_passes_the_shared_toolset_and_host_selected_model(monkeypatch):
    context = create_land_registry_tool_context("clerk-user-23")
    model = object()
    service = object()
    toolset = object()
    create_toolset = Mock(return_value=toolset)
    create_agent = Mock(return_value="agent")
    monkeypatch.setattr(assistant_agent, "create_service_toolset", create_toolset)
    monkeypatch.setattr(assistant_agent, "create_agent", create_agent)

    result = assistant_agent.build_land_registry_agent(
        model=model,
        context=context,
        service=service,
        agent_options={"retries": 1},
    )

    assert result == "agent"
    create_toolset.assert_called_once()
    assert create_toolset.call_args.args[0] is service
    scoped_context = create_toolset.call_args.args[1]
    assert scoped_context.principal_id == "clerk-user-23"
    create_agent.assert_called_once_with(
        model,
        toolset,
        instructions=assistant_agent.LAND_REGISTRY_ASSISTANT_INSTRUCTIONS,
        name="land-registry-assistant",
        retries=1,
    )


def test_agent_context_contains_only_explicit_exact_call_approvals(monkeypatch):
    context = create_land_registry_tool_context("clerk-user-23")
    approved_arguments = {"saved_parcel_id": 8}
    create_toolset = Mock(return_value=object())
    monkeypatch.setattr(assistant_agent, "create_service_toolset", create_toolset)
    monkeypatch.setattr(assistant_agent, "create_agent", Mock(return_value="agent"))

    assistant_agent.build_land_registry_agent(
        model="provider:model",
        context=context,
        service=object(),
        approved_tool_calls=[("delete_saved_parcel", approved_arguments)],
    )

    scoped_context = create_toolset.call_args.args[1]
    fingerprint = tool_approval_fingerprint("delete_saved_parcel", approved_arguments)
    assert any(
        token.startswith(f"{fingerprint}:")
        for token in scoped_context.attributes["approved_tool_calls"]
    )
    assert context.attributes.get("approved_tool_calls") is None


def test_agent_requires_authenticated_context():
    from aecs4u_assistant_tools import ToolContext

    with pytest.raises(ValueError, match="authenticated"):
        assistant_agent.build_land_registry_agent(model="provider:model", context=ToolContext(None))


@pytest.mark.asyncio
async def test_agent_turn_uses_bounded_shared_usage_limits(monkeypatch):
    limits = object()
    build_limits = Mock(return_value=limits)
    run = Mock()

    class Agent:
        async def run(self, prompt, **kwargs):
            run(prompt, **kwargs)
            return "reply"

    monkeypatch.setattr(assistant_agent, "land_registry_usage_limits", build_limits)
    result = await assistant_agent.run_land_registry_agent(
        Agent(),
        "Review this parcel",
        request_limit=5,
        tool_calls_limit=4,
        message_history=["prior turn"],
    )

    assert result == "reply"
    build_limits.assert_called_once_with(request_limit=5, tool_calls_limit=4)
    run.assert_called_once_with(
        "Review this parcel",
        usage_limits=limits,
        message_history=["prior turn"],
    )
