"""Land Registry registrations backed by the shared AECS4U ToolService."""

from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from aecs4u_assistant_tools import ToolErrorCode, ToolServiceError

from land_registry.assistant.tools import (
    PARCEL_READ_SCOPE,
    build_land_registry_tool_service,
    create_land_registry_tool_context,
    tool_approval_fingerprint,
    with_approved_tool_calls,
)


@pytest.fixture
def service():
    return build_land_registry_tool_service()


@pytest.fixture
def context():
    return create_land_registry_tool_context("clerk-user-23", request_id="request-test")


def test_registry_exposes_land_registry_tasks(service):
    assert {item.name for item in service.registry.definitions()} == {
        "search_parcels",
        "get_parcel_profile",
        "explain_parcel_data",
        "compare_parcels",
        "calculate_solar_scenario",
        "generate_parcel_dossier",
        "list_saved_parcels",
        "save_parcel",
        "update_saved_parcel",
        "delete_saved_parcel",
    }
    for definition in service.registry.definitions():
        assert definition.description.strip()
        assert definition.input_schema["type"] == "object"
        assert definition.output_schema["type"] == "object"
        assert "principal_id" not in definition.input_schema["properties"]


@pytest.mark.asyncio
async def test_profile_preserves_partial_and_unavailable_section_states(monkeypatch, service, context):
    profile = {
        "fid": 42,
        "reference": "H501A048600.E",
        "sections": {
            "basic": {
                "available": True,
                "source": "Agenzia delle Entrate INSPIRE cadastral extract",
                "data": {"reference": "H501A048600.E"},
            },
            "terrain": {
                "available": False,
                "data": None,
                "coverage_status": "unavailable",
                "reason": "regional_store_not_provisioned",
            },
        },
    }
    from land_registry.routers import api_v2

    get_parcel = AsyncMock(return_value=profile)
    monkeypatch.setattr(api_v2, "get_parcel_v2", get_parcel)

    result = await service.invoke(
        "get_parcel_profile",
        {"fid": 42, "sections": ["basic", "terrain"]},
        context,
    )

    assert result.root["sections"]["terrain"]["data"] is None
    assert result.root["sections"]["terrain"]["reason"] == "regional_store_not_provisioned"
    get_parcel.assert_awaited_once_with(api_key=None, fid=42, include="basic,terrain")


@pytest.mark.asyncio
async def test_search_returns_canonical_candidates(monkeypatch, service, context):
    from land_registry.routers import api

    candidates = {
        "query": "H501A048600",
        "source": "Source-owned canonical map databases",
        "results": [
            {"kind": "parcel", "id": 15, "reference": "H501A048600.E"},
            {"kind": "parcel", "id": 19, "reference": "H501A048601.E"},
        ],
    }
    search = AsyncMock(return_value=candidates)
    monkeypatch.setattr(api, "search_map", search)

    result = await service.invoke("search_parcels", {"query": "H501A048600"}, context)

    assert result.root == candidates
    search.assert_awaited_once()
    assert search.await_args.kwargs["query"] == "H501A048600"
    assert search.await_args.kwargs["limit"] == 10


@pytest.mark.asyncio
async def test_explanation_uses_the_live_field_and_source_catalog(service, context):
    result = await service.invoke(
        "explain_parcel_data",
        {"section": "geometry", "field_name": "coordinates"},
        context,
    )

    assert result.root["api_version"] == "2"
    assert result.root["sections"][0]["section"] == "geometry"
    assert "EPSG:4326" in result.root["sections"][0]["stable_field_descriptions"]["coordinates"]
    assert result.root["sections"][0]["sources"]


@pytest.mark.asyncio
async def test_compare_keeps_per_parcel_provenance_and_does_not_claim_comparability(
    monkeypatch, service, context
):
    from land_registry.routers import api_v2

    profiles = {
        10: {
            "fid": 10,
            "reference": "H501A048600.E",
            "sections": {"valuation": {"available": True, "source": "OMI", "data_vintage": "2024"}},
        },
        11: {
            "fid": 11,
            "reference": "H501A048601.E",
            "sections": {"valuation": {"available": True, "source": "OMI", "data_vintage": "2025"}},
        },
    }

    async def get_parcel(*, api_key, fid, include):
        return profiles[fid]

    monkeypatch.setattr(api_v2, "get_parcel_v2", get_parcel)
    result = await service.invoke(
        "compare_parcels", {"fids": [10, 11], "sections": ["valuation"]}, context
    )

    assert result.root["comparability"] == "not_assessed"
    assert [row["sections"]["valuation"]["data_vintage"] for row in result.root["items"]] == [
        "2024",
        "2025",
    ]
    assert all(row["sections"]["valuation"]["source"] == "OMI" for row in result.root["items"])


@pytest.mark.asyncio
async def test_compare_marks_failed_parcel_unavailable_without_fabricating_values(
    monkeypatch, service, context
):
    from land_registry.routers import api_v2

    async def get_parcel(*, api_key, fid, include):
        if fid == 11:
            raise HTTPException(status_code=503, detail="Canonical source unavailable")
        return {"fid": fid, "reference": None, "sections": {"basic": {"available": True, "data": {}}}}

    monkeypatch.setattr(api_v2, "get_parcel_v2", get_parcel)
    result = await service.invoke("compare_parcels", {"fids": [10, 11]}, context)

    assert result.root["items"][1]["status"] == "unavailable"
    assert "sections" not in result.root["items"][1]
    assert "value" not in result.root["items"][1]


@pytest.mark.asyncio
async def test_solar_tool_requires_explicit_scenario_assumptions(service, context):
    with pytest.raises(ToolServiceError) as error:
        await service.invoke(
            "calculate_solar_scenario",
            {"reference": "H501A048600.E", "scenario": {"system_kwp": 5}},
            context,
        )

    assert error.value.code is ToolErrorCode.INVALID_ARGUMENTS


@pytest.mark.asyncio
async def test_saved_parcel_reads_are_scoped_to_the_authenticated_principal(
    monkeypatch, service, context
):
    from land_registry.routers import api

    response = {"success": True, "total": 1, "items": [{"id": 8, "national_reference": "H501A048600.E"}]}
    list_saved = AsyncMock(return_value=response)
    monkeypatch.setattr(api, "list_saved_parcels", list_saved)

    result = await service.invoke("list_saved_parcels", {}, context)

    assert result.root == response
    list_saved.assert_awaited_once()
    assert list_saved.await_args.kwargs["user"].id == "clerk-user-23"


@pytest.mark.asyncio
async def test_saved_parcel_write_needs_confirmation_for_exact_arguments(
    monkeypatch, service, context
):
    from land_registry.routers import api

    create_saved = AsyncMock(return_value={"id": 8, "national_reference": "H501A048600.E"})
    monkeypatch.setattr(api, "create_saved_parcel", create_saved)
    arguments = {"reference": "H501A048600.E", "label": "Review"}

    with pytest.raises(ToolServiceError) as denied:
        await service.invoke("save_parcel", arguments, context)
    assert denied.value.code is ToolErrorCode.APPROVAL_REQUIRED
    create_saved.assert_not_awaited()

    approved = with_approved_tool_calls(context, [("save_parcel", arguments)])
    result = await service.invoke("save_parcel", arguments, approved)

    assert result.root["id"] == 8
    assert create_saved.await_args.kwargs["request"].national_reference == "H501A048600.E"
    assert create_saved.await_args.kwargs["user"].id == context.principal_id
    assert tool_approval_fingerprint("save_parcel", arguments).startswith("save_parcel:")


@pytest.mark.asyncio
async def test_write_approval_does_not_authorize_changed_arguments(monkeypatch, service, context):
    from land_registry.routers import api

    delete_saved = AsyncMock(return_value={"success": True, "id": 8})
    monkeypatch.setattr(api, "delete_saved_parcel", delete_saved)
    approved = with_approved_tool_calls(context, [("delete_saved_parcel", {"saved_parcel_id": 8})])

    with pytest.raises(ToolServiceError) as denied:
        await service.invoke("delete_saved_parcel", {"saved_parcel_id": 9}, approved)

    assert denied.value.code is ToolErrorCode.APPROVAL_REQUIRED
    delete_saved.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_approval_is_single_use(monkeypatch, service, context):
    from land_registry.routers import api

    delete_saved = AsyncMock(return_value={"success": True, "id": 8})
    monkeypatch.setattr(api, "delete_saved_parcel", delete_saved)
    arguments = {"saved_parcel_id": 8}
    approved = with_approved_tool_calls(context, [("delete_saved_parcel", arguments)])

    await service.invoke("delete_saved_parcel", arguments, approved)
    with pytest.raises(ToolServiceError) as replay:
        await service.invoke("delete_saved_parcel", arguments, approved)

    assert replay.value.code is ToolErrorCode.APPROVAL_REQUIRED
    assert delete_saved.await_count == 1


@pytest.mark.asyncio
async def test_tool_service_rejects_missing_identity_and_missing_scope(service):
    from aecs4u_assistant_tools import ToolContext

    with pytest.raises(ToolServiceError) as unauthenticated:
        await service.invoke("search_parcels", {"query": "Roma"}, ToolContext(principal_id=None))
    assert unauthenticated.value.code is ToolErrorCode.UNAUTHENTICATED

    no_scope = ToolContext(principal_id="user-1", scopes=frozenset())
    with pytest.raises(ToolServiceError) as forbidden:
        await service.invoke("search_parcels", {"query": "Roma"}, no_scope)
    assert forbidden.value.code is ToolErrorCode.FORBIDDEN


def test_context_factory_does_not_accept_empty_identity():
    with pytest.raises(ValueError, match="principal_id"):
        create_land_registry_tool_context(" ")


@pytest.mark.asyncio
async def test_mcp_context_resolves_identity_from_authenticated_http_request(monkeypatch):
    from starlette.requests import Request

    from land_registry.assistant import mcp_server

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/mcp/",
            "raw_path": b"/mcp/",
            "query_string": b"",
            "root_path": "/mcp",
            "headers": [(b"x-request-id", b"request-header")],
            "server": ("registry.example.test", 443),
            "client": ("127.0.0.1", 1234),
        },
        receive=receive,
    )
    authenticate = AsyncMock(return_value=SimpleNamespace(id="clerk-user-23"))
    monkeypatch.setattr(mcp_server, "get_current_user", authenticate)

    context = await mcp_server.authenticated_tool_context(
        SimpleNamespace(request=request, request_id="mcp-request-7")
    )

    authenticate.assert_awaited_once_with(request)
    assert context.principal_id == "clerk-user-23"
    assert context.request_id
    assert context.request_id != "mcp-request-7"
    assert PARCEL_READ_SCOPE in context.scopes
    assert "approved_tool_calls" in context.attributes


@pytest.mark.asyncio
async def test_mcp_context_fails_closed_without_an_http_request():
    from land_registry.assistant.mcp_server import authenticated_tool_context

    with pytest.raises(ToolServiceError) as error:
        await authenticated_tool_context(SimpleNamespace(request=None, request_id=None))

    assert error.value.code is ToolErrorCode.UNAUTHENTICATED
