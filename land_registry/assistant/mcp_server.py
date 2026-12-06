"""Authenticated Streamable HTTP MCP host for Land Registry tools."""

from __future__ import annotations

import os
from urllib.parse import urlsplit
from uuid import uuid4
from typing import Any

from fastapi import HTTPException, Request

from aecs4u_assistant_tools import ToolContext, ToolErrorCode, ToolServiceError
from aecs4u_assistant_tools.mcp_server import create_mcp_server, create_streamable_http_app

from land_registry.config import app_settings
from land_registry.routers.auth import get_current_user

from .tools import (
    PARCEL_READ_SCOPE,
    SAVED_PARCELS_READ_SCOPE,
    SAVED_PARCELS_WRITE_SCOPE,
    build_land_registry_tool_service,
)


def _csv_setting(name: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


def _transport_security() -> Any:
    """Use explicit host/origin allowlists; production never trusts Host implicitly."""
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = _csv_setting("LAND_REGISTRY_MCP_ALLOWED_HOSTS")
    origins = _csv_setting("LAND_REGISTRY_MCP_ALLOWED_ORIGINS")
    public_url = (app_settings.public_base_url or "").strip()
    if public_url:
        parsed = urlsplit(public_url)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            host = parsed.netloc
            hosts.extend((host, f"{parsed.hostname}:*"))
            origins.append(f"{parsed.scheme}://{parsed.netloc}")
    if app_settings.debug:
        hosts.extend(("localhost:*", "127.0.0.1:*", "[::1]:*"))
        origins.extend(("http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"))
    if not hosts:
        raise RuntimeError(
            "Set LAND_REGISTRY_MCP_ALLOWED_HOSTS or LAND_REGISTRY_PUBLIC_BASE_URL to expose MCP"
        )
    return TransportSecuritySettings(
        allowed_hosts=list(dict.fromkeys(hosts)),
        allowed_origins=list(dict.fromkeys(origins)),
    )


async def authenticated_tool_context(request_context: Any) -> ToolContext:
    """Resolve identity only from the authenticated ASGI request, never MCP args."""
    request = getattr(request_context, "request", None)
    if not isinstance(request, Request):
        raise ToolServiceError(
            ToolErrorCode.UNAUTHENTICATED,
            "An authenticated HTTP app session is required for Land Registry tools.",
        )
    try:
        user = await get_current_user(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            code, message = ToolErrorCode.UNAUTHENTICATED, "Sign in to use Land Registry assistant tools."
        elif exc.status_code == 403:
            code, message = ToolErrorCode.FORBIDDEN, "This account is not permitted to use Land Registry tools."
        else:
            code, message = ToolErrorCode.INTERNAL_ERROR, "Land Registry authentication is temporarily unavailable."
        raise ToolServiceError(code, message) from exc
    principal_id = str(getattr(user, "id", "") or "").strip()
    if not principal_id:
        raise ToolServiceError(
            ToolErrorCode.UNAUTHENTICATED,
            "The authenticated account has no usable identity.",
        )
    request_state = getattr(request, "state", None)
    approved_calls = getattr(request_state, "land_registry_approved_tool_calls", ())
    return ToolContext(
        principal_id=principal_id,
        scopes=frozenset({PARCEL_READ_SCOPE, SAVED_PARCELS_READ_SCOPE, SAVED_PARCELS_WRITE_SCOPE}),
        request_id=str(uuid4()),
        attributes={"approved_tool_calls": frozenset(approved_calls)},
    )


def create_land_registry_mcp_server(*, policy: Any = None, audit_sink: Any = None) -> Any:
    """Build the shared MCP adapter with authenticated, user-scoped context."""
    service = build_land_registry_tool_service(policy=policy, audit_sink=audit_sink)
    return create_mcp_server(
        service,
        authenticated_tool_context,
        name="AECS4U Land Registry",
        version="0.1.0",
        instructions=(
            "Land Registry parcel and saved-parcel tools. Authentication comes from the signed-in app session. "
            "Results retain source, availability, period, and spatial-scope metadata."
        ),
    )


def create_land_registry_mcp_app(*, policy: Any = None, audit_sink: Any = None) -> tuple[Any, Any]:
    """Return the MCP server and its Streamable HTTP ASGI app for the host to mount."""
    server = create_land_registry_mcp_server(policy=policy, audit_sink=audit_sink)
    asgi_app = create_streamable_http_app(
        server,
        path="/",
        transport_security=_transport_security(),
    )
    return server, asgi_app
