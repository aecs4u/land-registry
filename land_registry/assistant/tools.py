"""Land Registry domain tools registered with ``aecs4u-assistant-tools``.

All invocation, schema validation, scope checks, and redacted audit events go
through the shared ``ToolService``. Handlers call existing Land Registry
services and route functions; user identity is injected through ``ToolContext``
and never appears in model-visible arguments.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from fastapi import HTTPException, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator, model_validator

from aecs4u_assistant_tools import (
    AuditSink,
    ToolAuditEvent,
    ToolContext,
    ToolDefinition,
    ToolPolicy,
    ToolRegistry,
    ToolService,
    ToolServiceError,
    ToolErrorCode,
    ToolEffect,
)


PARCEL_READ_SCOPE = "parcels:read"
SAVED_PARCELS_READ_SCOPE = "saved-parcels:read"
SAVED_PARCELS_WRITE_SCOPE = "saved-parcels:write"
logger = logging.getLogger(__name__)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SearchParcelsInput(_Input):
    query: str = Field(min_length=2, max_length=120)
    limit: int = Field(default=10, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("Search query must contain at least two characters")
        return value


class ParcelProfileInput(_Input):
    fid: int = Field(ge=1)
    sections: list[str] = Field(default_factory=lambda: ["basic", "geometry"])

    @model_validator(mode="after")
    def validate_sections(self) -> ParcelProfileInput:
        from land_registry.routers.api_v2 import _PARCEL_SECTIONS

        self.sections = [section.strip().lower() for section in self.sections]
        if not self.sections:
            raise ValueError("At least one parcel section is required")
        unknown = set(self.sections) - _PARCEL_SECTIONS
        if unknown:
            raise ValueError(f"Unknown parcel sections: {', '.join(sorted(unknown))}")
        self.sections = list(dict.fromkeys(section.lower() for section in self.sections))
        return self


class ExplainParcelDataInput(_Input):
    section: str | None = None
    field_name: str | None = None

    @model_validator(mode="after")
    def normalize_target(self) -> ExplainParcelDataInput:
        self.section = self.section.strip().lower() if self.section else None
        self.field_name = self.field_name.strip() if self.field_name else None
        return self

    @model_validator(mode="after")
    def require_target(self) -> ExplainParcelDataInput:
        if not self.section and not self.field_name:
            raise ValueError("Provide a section or field_name to explain")
        return self


class CompareParcelsInput(_Input):
    fids: list[int] = Field(min_length=2, max_length=5)
    sections: list[str] = Field(default_factory=lambda: ["basic", "cadastral", "valuation"])

    @model_validator(mode="after")
    def validate_compare_request(self) -> CompareParcelsInput:
        from land_registry.routers.api_v2 import _PARCEL_SECTIONS

        self.sections = [section.strip().lower() for section in self.sections]
        if any(fid < 1 for fid in self.fids):
            raise ValueError("Feature IDs must be positive")
        if len(set(self.fids)) != len(self.fids):
            raise ValueError("Feature IDs must be unique")
        if not self.sections:
            raise ValueError("At least one parcel section is required")
        unknown = set(self.sections) - _PARCEL_SECTIONS
        if unknown:
            raise ValueError(f"Unknown parcel sections: {', '.join(sorted(unknown))}")
        self.sections = list(dict.fromkeys(section.lower() for section in self.sections))
        return self


class SolarScenarioInput(_Input):
    """Explicit assumptions: the tool does not silently infer roof area or costs."""

    system_kwp: float = Field(gt=0, le=1000)
    installation_cost_eur_per_kwp: float = Field(gt=0, le=10000)
    electricity_price_eur_per_kwh: float = Field(ge=0, le=10)
    export_price_eur_per_kwh: float = Field(ge=0, le=10)
    self_consumption_pct: float = Field(ge=0, le=100)
    annual_maintenance_cost_eur_per_kwp: float = Field(ge=0, le=1000)
    annual_degradation_pct: float = Field(ge=0, lt=10)
    discount_rate_pct: float = Field(ge=0, le=50)
    lifetime_years: int = Field(ge=1, le=50)


class SolarScenarioToolInput(_Input):
    reference: str = Field(min_length=1, max_length=512)
    fid: int | None = Field(default=None, ge=1)
    scenario: SolarScenarioInput

    @field_validator("reference")
    @classmethod
    def normalize_reference(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A parcel reference is required")
        return value


class ParcelDossierInput(_Input):
    reference: str = Field(min_length=1, max_length=512)
    fid: int | None = Field(default=None, ge=1)

    @field_validator("reference")
    @classmethod
    def normalize_reference(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A parcel reference is required")
        return value


class ListSavedParcelsInput(_Input):
    active_hazard: bool = False


class SaveParcelInput(_Input):
    reference: str = Field(min_length=1, max_length=512)
    label: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=5000)

    @field_validator("reference")
    @classmethod
    def normalize_reference(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A parcel reference is required")
        return value


class UpdateSavedParcelInput(_Input):
    saved_parcel_id: int = Field(ge=1)
    label: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=5000)
    status: str | None = Field(default=None, min_length=1, max_length=64)
    priority: int | None = Field(default=None, ge=0, le=5)
    tags: list[str] | None = None
    is_favorite: bool | None = None

    @model_validator(mode="after")
    def require_update_fields(self) -> UpdateSavedParcelInput:
        update_fields = {
            "label", "notes", "status", "priority", "tags", "is_favorite",
        }
        if not self.model_fields_set.intersection(update_fields):
            raise ValueError("At least one saved-parcel field is required")
        return self


class DeleteSavedParcelInput(_Input):
    saved_parcel_id: int = Field(ge=1)


class JsonToolResult(RootModel[dict[str, Any]]):
    """JSON object result retained as an object for MCP structured content."""


class LandRegistryApprovalPolicy:
    """Require a host-confirmed fingerprint for every registered write tool."""

    def __init__(self) -> None:
        self._consumed: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._lock = threading.Lock()

    def authorize(
        self,
        context: ToolContext,
        tool: ToolDefinition,
        arguments: BaseModel,
    ) -> None:
        if tool.effect is not ToolEffect.WRITE and not tool.requires_approval:
            return
        approvals = context.attributes.get("approved_tool_calls", ())
        fingerprint = tool_approval_fingerprint(tool.name, arguments)
        now = time.time()
        with self._lock:
            expired = [key for key, expires_at in self._consumed.items() if expires_at <= now]
            for key in expired:
                self._consumed.pop(key, None)
            approval_token = next(
                (
                    token
                    for token in approvals
                    if token.startswith(f"{fingerprint}:")
                    and _approval_token_is_valid(token, now=now)
                ),
                None,
            )
            consumption_key = (str(context.principal_id), str(approval_token))
            if approval_token is None or consumption_key in self._consumed:
                raise ToolServiceError(
                    ToolErrorCode.APPROVAL_REQUIRED,
                    "Confirm this exact saved-parcel change before the assistant can apply it.",
                )
            if len(self._consumed) >= 8192:
                raise ToolServiceError(
                    ToolErrorCode.RATE_LIMITED,
                    "The approval service is busy. Please retry after a short delay.",
                )
            expires_at = _approval_token_expiry(approval_token)
            self._consumed[consumption_key] = expires_at


class LoggingToolAuditSink:
    """Log only the shared service's redacted call metadata, never tool payloads."""

    def emit(self, event: ToolAuditEvent) -> None:
        logger.info(
            "land_registry_assistant_tool_call",
            extra={
                "tool_name": event.tool_name,
                "principal_id": event.principal_id,
                "request_id": event.request_id,
                "effect": event.effect.value,
                "outcome": event.outcome,
                "error_code": event.error_code.value if event.error_code else None,
                "duration_ms": event.duration_ms,
                "occurred_at": event.occurred_at.isoformat(),
            },
        )


class _LandRegistryPolicyChain:
    """Keep exact-call confirmation mandatory while allowing extra host policy."""

    def __init__(self, application_policy: ToolPolicy) -> None:
        self._approval_policy = LandRegistryApprovalPolicy()
        self._application_policy = application_policy

    async def authorize(
        self,
        context: ToolContext,
        tool: ToolDefinition,
        arguments: BaseModel,
    ) -> None:
        self._approval_policy.authorize(context, tool, arguments)
        result = self._application_policy.authorize(context, tool, arguments)
        if inspect.isawaitable(result):
            await result


def tool_approval_fingerprint(name: str, arguments: Mapping[str, Any] | BaseModel) -> str:
    """Return the stable key a trusted host records after the user confirms a call."""
    if isinstance(arguments, BaseModel):
        payload = arguments.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
    else:
        payload = {key: value for key, value in arguments.items() if value is not None}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(f"{name}\n{canonical}".encode("utf-8")).hexdigest()
    return f"{name}:{digest}"


def tool_approval_token(
    name: str,
    arguments: Mapping[str, Any] | BaseModel,
    *,
    ttl_seconds: int = 300,
) -> str:
    """Create a short-lived, one-use host approval for exact tool arguments."""
    if not 1 <= ttl_seconds <= 900:
        raise ValueError("approval token lifetime must be between 1 and 900 seconds")
    expires_at = int(time.time()) + ttl_seconds
    return f"{tool_approval_fingerprint(name, arguments)}:{expires_at}:{uuid4().hex}"


def _approval_token_expiry(token: str) -> float:
    try:
        _fingerprint, expiry, _nonce = token.rsplit(":", maxsplit=2)
        return float(int(expiry))
    except (TypeError, ValueError):
        return 0


def _approval_token_is_valid(token: str, *, now: float) -> bool:
    expiry = _approval_token_expiry(token)
    return expiry > now


def with_approved_tool_calls(
    context: ToolContext,
    calls: Iterable[tuple[str, Mapping[str, Any] | BaseModel]],
) -> ToolContext:
    """Copy trusted context with approvals for exact calls confirmed by the host UI."""
    attributes = dict(context.attributes)
    existing = set(attributes.get("approved_tool_calls", ()))
    existing.update(tool_approval_token(name, arguments) for name, arguments in calls)
    attributes["approved_tool_calls"] = frozenset(existing)
    return ToolContext(
        principal_id=context.principal_id,
        tenant_id=context.tenant_id,
        scopes=context.scopes,
        request_id=context.request_id,
        attributes=attributes,
    )


def create_land_registry_tool_context(
    principal_id: str,
    *,
    request_id: str | None = None,
    scopes: Iterable[str] | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> ToolContext:
    """Build trusted context after authenticating the app user.

    The application may narrow scopes, but user IDs and scopes must come from
    its authentication/session layer, never from LLM arguments.
    """
    normalized_id = str(principal_id or "").strip()
    if not normalized_id:
        raise ValueError("An authenticated principal_id is required")
    return ToolContext(
        principal_id=normalized_id,
        scopes=frozenset(
            {
                PARCEL_READ_SCOPE,
                SAVED_PARCELS_READ_SCOPE,
                SAVED_PARCELS_WRITE_SCOPE,
            }
            if scopes is None
            else scopes
        ),
        request_id=request_id or str(uuid4()),
        attributes=attributes or {},
    )


def _saved_user(context: ToolContext) -> Any:
    if not context.principal_id:
        raise ToolServiceError(ToolErrorCode.UNAUTHENTICATED, "Authentication is required.")
    # Existing route functions use only ``user.id`` for these owner-scoped
    # calls. Do not retain or expose the original session/JWT object.
    from types import SimpleNamespace

    return SimpleNamespace(id=context.principal_id)


async def _get_parcel_profile(fid: int, sections: list[str]) -> dict[str, Any]:
    from land_registry.routers.api_v2 import get_parcel_v2

    result = await get_parcel_v2(api_key=None, fid=fid, include=",".join(sections))
    return jsonable_encoder(result)


def build_land_registry_tool_service(
    *,
    policy: ToolPolicy | None = None,
    audit_sink: AuditSink | None = None,
) -> ToolService:
    """Register the Land Registry tools with the shared typed service."""
    from land_registry.models import SavedParcelCreateRequest, SavedParcelUpdateRequest, SolarEconomicsRequest
    from land_registry.routers import api as api_router
    from land_registry.routers import enrichment
    from land_registry.routers.api_v2 import get_parcel_api_catalog

    registry = ToolRegistry()

    @registry.tool(
        name="search_parcels",
        description=(
            "Search canonical parcel references, addresses, and municipalities. Return all matches; "
            "do not choose among ambiguous candidates without user selection."
        ),
        input_model=SearchParcelsInput,
        output_model=JsonToolResult,
        required_scopes={PARCEL_READ_SCOPE},
    )
    async def search_parcels(_context: ToolContext, arguments: SearchParcelsInput) -> JsonToolResult:
        response = Response()
        result = jsonable_encoder(await api_router.search_map(
            response=response, query=arguments.query, q=None, limit=arguments.limit
        ))
        if response.headers.get("X-Data-Stale") == "true":
            result["freshness"] = {
                "status": "stale",
                "warning": response.headers.get("Warning"),
            }
        return JsonToolResult.model_validate(result)

    @registry.tool(
        name="get_parcel_profile",
        description=(
            "Read selected cadastral parcel sections by stable feature ID. Preserve per-section availability, "
            "source, period, match method, and spatial scope in the returned data."
        ),
        input_model=ParcelProfileInput,
        output_model=JsonToolResult,
        required_scopes={PARCEL_READ_SCOPE},
    )
    async def get_parcel_profile(_context: ToolContext, arguments: ParcelProfileInput) -> JsonToolResult:
        try:
            result = await _get_parcel_profile(arguments.fid, arguments.sections)
        except HTTPException as exc:
            result = {
                "fid": arguments.fid,
                "status": "not_found" if exc.status_code == 404 else "unavailable",
                "http_status": exc.status_code,
                "reason": exc.detail if isinstance(exc.detail, str) else "Parcel data unavailable",
            }
        return JsonToolResult.model_validate(result)

    @registry.tool(
        name="explain_parcel_data",
        description=(
            "Explain a supported parcel section or field using the maintained API catalog, including source, "
            "matching method, freshness notes, spatial scope, and reuse metadata."
        ),
        input_model=ExplainParcelDataInput,
        output_model=JsonToolResult,
        required_scopes={PARCEL_READ_SCOPE},
    )
    async def explain_parcel_data(
        _context: ToolContext, arguments: ExplainParcelDataInput
    ) -> JsonToolResult:
        catalog = await get_parcel_api_catalog()
        sections = catalog["sections"]
        if arguments.section:
            sections = [item for item in sections if item["section"] == arguments.section]
            if not sections:
                raise HTTPException(status_code=422, detail="Unknown parcel section")
        if arguments.field_name:
            sections = [
                item
                for item in sections
                if arguments.field_name in item.get("stable_data_fields", [])
                or arguments.field_name in dict(item.get("stable_field_descriptions", []))
            ]
            if not sections:
                raise HTTPException(status_code=404, detail="The requested field is not in the parcel catalog")
        result = {
            "field_name": arguments.field_name,
            "sections": sections,
            "catalog_endpoint": catalog["endpoint"],
            "api_version": catalog["api_version"],
        }
        return JsonToolResult.model_validate(jsonable_encoder(result))

    @registry.tool(
        name="compare_parcels",
        description=(
            "Fetch the same requested sections for two to five parcels. Values remain grouped by parcel with "
            "their original provenance; this tool does not normalize or assert comparability."
        ),
        input_model=CompareParcelsInput,
        output_model=JsonToolResult,
        required_scopes={PARCEL_READ_SCOPE},
    )
    async def compare_parcels(_context: ToolContext, arguments: CompareParcelsInput) -> JsonToolResult:
        import asyncio

        async def read_one(fid: int) -> dict[str, Any]:
            try:
                return {"fid": fid, "status": "available", **await _get_parcel_profile(fid, arguments.sections)}
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, str) else "Parcel data unavailable"
                return {"fid": fid, "status": "unavailable", "http_status": exc.status_code, "reason": detail}

        rows = await asyncio.gather(*(read_one(fid) for fid in arguments.fids))
        return JsonToolResult.model_validate({
            "items": rows,
            "comparability": "not_assessed",
            "note": "Compare only fields with matching source, reference period, method, and spatial scope.",
        })

    @registry.tool(
        name="calculate_solar_scenario",
        description=(
            "Calculate municipal PV economics for a parcel using the caller's explicit system and financial "
            "assumptions. The municipal yield is not a roof or parcel estimate."
        ),
        input_model=SolarScenarioToolInput,
        output_model=JsonToolResult,
        required_scopes={PARCEL_READ_SCOPE},
    )
    async def calculate_solar_scenario(
        _context: ToolContext, arguments: SolarScenarioToolInput
    ) -> JsonToolResult:
        scenario = SolarEconomicsRequest.model_validate(arguments.scenario.model_dump())
        result = await enrichment.post_parcel_solar_economics(
            national_reference=arguments.reference,
            scenario=scenario,
            id=arguments.fid,
        )
        return JsonToolResult.model_validate(jsonable_encoder(result))

    @registry.tool(
        name="generate_parcel_dossier",
        description=(
            "Return the app's parcel dossier download URL. Opening it generates the PDF from current sources; "
            "the link is not a persisted archive and can reflect newer data when opened."
        ),
        input_model=ParcelDossierInput,
        output_model=JsonToolResult,
        required_scopes={PARCEL_READ_SCOPE},
    )
    async def generate_parcel_dossier(
        _context: ToolContext, arguments: ParcelDossierInput
    ) -> JsonToolResult:
        from land_registry.config import app_settings

        escaped_reference = quote(arguments.reference, safe="")
        suffix = f"?id={arguments.fid}" if arguments.fid is not None else ""
        path = f"/api/v1/enrichment/parcel/dossier/{escaped_reference}{suffix}"
        download_url = f"{app_settings.public_base_url.rstrip('/')}{path}" if app_settings.public_base_url else path
        return JsonToolResult.model_validate({
            "reference": arguments.reference,
            "fid": arguments.fid,
            "content_type": "application/pdf",
            "download_url": download_url,
            "status": "ready_to_generate",
        })

    @registry.tool(
        name="list_saved_parcels",
        description="List only the authenticated user's saved parcels, optionally filtered to active hazards.",
        input_model=ListSavedParcelsInput,
        output_model=JsonToolResult,
        required_scopes={SAVED_PARCELS_READ_SCOPE},
    )
    async def list_saved_parcels(context: ToolContext, arguments: ListSavedParcelsInput) -> JsonToolResult:
        result = await api_router.list_saved_parcels(active_hazard=arguments.active_hazard, user=_saved_user(context))
        return JsonToolResult.model_validate(jsonable_encoder(result))

    @registry.tool(
        name="save_parcel",
        description="Save a parcel reference to the authenticated user's list after exact-call confirmation.",
        input_model=SaveParcelInput,
        output_model=JsonToolResult,
        effect=ToolEffect.WRITE,
        required_scopes={SAVED_PARCELS_WRITE_SCOPE},
        requires_approval=True,
    )
    async def save_parcel(context: ToolContext, arguments: SaveParcelInput) -> JsonToolResult:
        request = SavedParcelCreateRequest(
            source="cadastral",
            national_reference=arguments.reference,
            label=arguments.label,
            notes=arguments.notes,
        )
        result = await api_router.create_saved_parcel(request=request, user=_saved_user(context))
        return JsonToolResult.model_validate(jsonable_encoder(result))

    @registry.tool(
        name="update_saved_parcel",
        description="Update metadata on one of the authenticated user's saved parcels after exact-call confirmation.",
        input_model=UpdateSavedParcelInput,
        output_model=JsonToolResult,
        effect=ToolEffect.WRITE,
        required_scopes={SAVED_PARCELS_WRITE_SCOPE},
        requires_approval=True,
    )
    async def update_saved_parcel(
        context: ToolContext, arguments: UpdateSavedParcelInput
    ) -> JsonToolResult:
        request_values = arguments.model_dump(exclude={"saved_parcel_id"}, exclude_unset=True)
        request = SavedParcelUpdateRequest(**request_values)
        result = await api_router.update_saved_parcel(
            saved_parcel_id=arguments.saved_parcel_id,
            request=request,
            user=_saved_user(context),
        )
        return JsonToolResult.model_validate(jsonable_encoder(result))

    @registry.tool(
        name="delete_saved_parcel",
        description="Delete one of the authenticated user's saved parcels after exact-call confirmation.",
        input_model=DeleteSavedParcelInput,
        output_model=JsonToolResult,
        effect=ToolEffect.WRITE,
        required_scopes={SAVED_PARCELS_WRITE_SCOPE},
        requires_approval=True,
    )
    async def delete_saved_parcel(
        context: ToolContext, arguments: DeleteSavedParcelInput
    ) -> JsonToolResult:
        result = await api_router.delete_saved_parcel(
            saved_parcel_id=arguments.saved_parcel_id,
            user=_saved_user(context),
        )
        return JsonToolResult.model_validate(jsonable_encoder(result))

    if policy is None:
        effective_policy: ToolPolicy = LandRegistryApprovalPolicy()
    elif isinstance(policy, LandRegistryApprovalPolicy):
        effective_policy = policy
    else:
        effective_policy = _LandRegistryPolicyChain(policy)
    return ToolService(
        registry,
        policy=effective_policy,
        audit_sink=audit_sink if audit_sink is not None else LoggingToolAuditSink(),
        require_identity=True,
    )
