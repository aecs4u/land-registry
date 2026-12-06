"""Compatibility exports for the shared land-registry API schemas.

The SQLModel schema definitions are owned by ``aecs4u-domain``. This module
keeps the historical ``land_registry.models`` import path available to the
application and its consumers.
"""

from typing import Any, Literal

from aecs4u_domain.real_estate.land_registry_schemas import (
    CacheMetadataBase,
    CadastralCacheInfoResponseBase,
    CadastralLookupItemBase,
    CadastralLookupResponseBase,
    CadastralStatisticsBase,
    ComuniSearchResponseBase,
    DataBlockBase,
    EnrichmentDatasetStatusBase,
    ErrorResponseBase,
    FileAvailabilityStatsBase,
    FreshnessMetadataBase,
    GeoJSONFeatureBase,
    GeoJSONFeatureCollectionBase,
    HealthResponseBase,
    IngestionManifestBase,
    LineageMetadataBase,
    MicrozoneBulkVisibilityRequestBase,
    MicrozoneCreateRequestBase,
    MicrozoneDetailResponseBase,
    MicrozoneListResponseBase,
    MicrozoneResponseBase,
    MicrozoneUpdateRequestBase,
    SavedParcelCollectionResponseBase,
    SavedParcelCreateRequestBase,
    SavedParcelResponseBase,
    SavedParcelUpdateRequestBase,
    ServiceUnavailableResponseBase,
    TableDataResponseBase,
    ZoneBulkVisibilityRequestBase,
    ZoneCreateRequestBase,
    ZoneDetailResponseBase,
    ZoneListResponseBase,
    ZoneResponseBase,
    ZoneUpdateRequestBase,
)
from pydantic import BaseModel, ConfigDict, Field as PydanticField, field_validator, model_validator
from sqlmodel import Field


class SolarEconomicsRequest(BaseModel):
    """User-supplied inputs for a municipal solar-economics scenario."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    system_kwp: float = PydanticField(3.0, gt=0, le=1000)
    installation_cost_eur_per_kwp: float = PydanticField(1200.0, gt=0, le=10000)
    electricity_price_eur_per_kwh: float = PydanticField(0.30, ge=0, le=10)
    export_price_eur_per_kwh: float = PydanticField(0.08, ge=0, le=10)
    self_consumption_pct: float = PydanticField(40.0, ge=0, le=100)
    annual_maintenance_cost_eur_per_kwp: float = PydanticField(15.0, ge=0, le=1000)
    annual_degradation_pct: float = PydanticField(0.5, ge=0, lt=10)
    discount_rate_pct: float = PydanticField(4.0, ge=0, le=50)
    lifetime_years: int = PydanticField(25, ge=1, le=50)


def _compat_schema(name: str, base: type, **namespace: object) -> type:
    """Expose the pre-0.14 schema name while using the domain model as base."""

    namespace.setdefault("__module__", __name__)
    return type(name, (base,), namespace)


# aecs4u-domain 0.14 renamed transport schemas with a ``Base`` suffix so
# applications can extend them. Keep the historical local names and OpenAPI
# component names while inheriting the latest shared definitions.
CacheMetadata = _compat_schema("CacheMetadata", CacheMetadataBase)
CadastralCacheInfoResponse = _compat_schema(
    "CadastralCacheInfoResponse", CadastralCacheInfoResponseBase
)
CadastralLookupItem = _compat_schema("CadastralLookupItem", CadastralLookupItemBase)
CadastralLookupResponse = _compat_schema("CadastralLookupResponse", CadastralLookupResponseBase)
CadastralStatistics = _compat_schema("CadastralStatistics", CadastralStatisticsBase)
ComuniSearchResponse = _compat_schema("ComuniSearchResponse", ComuniSearchResponseBase)
DataBlock = _compat_schema("DataBlock", DataBlockBase)
EnrichmentDatasetStatus = _compat_schema(
    "EnrichmentDatasetStatus",
    EnrichmentDatasetStatusBase,
    __annotations__={"reason": str | None},
    reason=None,
)
ErrorResponse = _compat_schema("ErrorResponse", ErrorResponseBase)
FileAvailabilityStats = _compat_schema("FileAvailabilityStats", FileAvailabilityStatsBase)
FreshnessMetadata = _compat_schema("FreshnessMetadata", FreshnessMetadataBase)
GeoJSONFeature = _compat_schema("GeoJSONFeature", GeoJSONFeatureBase)
GeoJSONFeatureCollection = _compat_schema(
    "GeoJSONFeatureCollection",
    GeoJSONFeatureCollectionBase,
    metadata=property(lambda self: self.metadata_),
)
HealthResponse = _compat_schema("HealthResponse", HealthResponseBase)
IngestionManifest = _compat_schema("IngestionManifest", IngestionManifestBase)
LineageMetadata = _compat_schema("LineageMetadata", LineageMetadataBase)
MicrozoneBulkVisibilityRequest = _compat_schema(
    "MicrozoneBulkVisibilityRequest", MicrozoneBulkVisibilityRequestBase
)
MicrozoneCreateRequest = _compat_schema("MicrozoneCreateRequest", MicrozoneCreateRequestBase)
MicrozoneDetailResponse = _compat_schema("MicrozoneDetailResponse", MicrozoneDetailResponseBase)
MicrozoneListResponse = _compat_schema("MicrozoneListResponse", MicrozoneListResponseBase)
MicrozoneResponse = _compat_schema("MicrozoneResponse", MicrozoneResponseBase)
MicrozoneUpdateRequest = _compat_schema("MicrozoneUpdateRequest", MicrozoneUpdateRequestBase)
def _normalize_saved_parcel_tags(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        raw_tags = value.split(",")
    else:
        raw_tags = list(value)
    tags: list[str] = []
    for tag in raw_tags:
        cleaned = str(tag).strip()[:50]
        if cleaned and cleaned not in tags:
            tags.append(cleaned)
    if len(tags) > 20:
        raise ValueError("Maximum 20 tags allowed")
    return tags


class SavedParcelCreateRequest(SavedParcelCreateRequestBase, table=False):
    """Create request extended from flat favourites to shortlist metadata."""

    status: str | None = Field(default=None, min_length=1, max_length=64)
    priority: int | None = Field(default=None, ge=0, le=5)
    tags: list[str] | None = None
    is_favorite: bool | None = None
    hazard_alerts_opt_in: bool = False

    @field_validator("tags", mode="before")
    @classmethod
    def validate_tags(cls, value):
        return _normalize_saved_parcel_tags(value)


class SavedParcelResponse(SavedParcelResponseBase, table=False):
    """Saved parcel plus shortlist workflow metadata."""

    status: str = "new"
    priority: int | None = None
    tags: list[str] = Field(default_factory=list)
    is_favorite: bool = False
    hazard_alerts_opt_in: bool = False
    hazard_alert_status: dict[str, Any] = Field(
        default_factory=dict,
        description="Latest alert-feed evaluation; unknown status is not a finding of no hazard.",
    )
    active_hazard: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Current DPC bulletin intersection or nearest FIRMS fire detection within 25 km of the parcel geometry; "
            "includes source timing and match distance when available."
        ),
    )
    last_hazard_alert: dict[str, Any] | None = Field(
        default=None,
        description="Most recent persisted opt-in hazard alert for this saved parcel, if any.",
    )


class SavedParcelUpdateRequest(SavedParcelUpdateRequestBase, table=False):
    """Mutable shortlist metadata and observed-version fields."""

    status: str | None = Field(default=None, min_length=1, max_length=64)
    priority: int | None = Field(default=None, ge=0, le=5)
    tags: list[str] | None = None
    is_favorite: bool | None = None
    hazard_alerts_opt_in: bool | None = None

    @field_validator("tags", mode="before")
    @classmethod
    def validate_tags(cls, value):
        return _normalize_saved_parcel_tags(value)

    @model_validator(mode="after")
    def require_update_field(self):
        update_fields = {
            "parcel_version_id", "dataset_version", "label", "notes", "status",
            "priority", "tags", "is_favorite", "hazard_alerts_opt_in",
        }
        if not self.model_fields_set.intersection(update_fields):
            raise ValueError("at least one saved-parcel field is required")
        return self


class SavedParcelCollectionResponse(SavedParcelCollectionResponseBase, table=False):
    """Collection response with shortlist configuration and summaries."""

    items: list[SavedParcelResponse]
    status_vocabulary: list[dict[str, Any]] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)


class UserPreferences(BaseModel):
    """Per-user interface and map defaults persisted in ``user_preferences``."""

    # Stored documents may carry keys owned by other features.
    model_config = ConfigDict(extra="ignore")

    language: Literal["it", "en"] | None = None
    default_basemap: Literal["osm", "light", "dark", "satellite"] = "osm"
    start_view: Literal["italy", "last", "geolocate"] = "italy"
    default_layers: list[str] = PydanticField(default_factory=lambda: ["cadastral-parcels"])
    parcel_labels: bool = True

    @field_validator("default_layers")
    @classmethod
    def normalize_default_layers(cls, value: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(item.strip() for item in value if item and item.strip()))
        if len(cleaned) > 20:
            raise ValueError("at most 20 default layers are allowed")
        return cleaned


ServiceUnavailableResponse = _compat_schema("ServiceUnavailableResponse", ServiceUnavailableResponseBase)
TableDataResponse = _compat_schema("TableDataResponse", TableDataResponseBase)
ZoneBulkVisibilityRequest = _compat_schema("ZoneBulkVisibilityRequest", ZoneBulkVisibilityRequestBase)
ZoneCreateRequest = _compat_schema("ZoneCreateRequest", ZoneCreateRequestBase)
ZoneDetailResponse = _compat_schema("ZoneDetailResponse", ZoneDetailResponseBase)
ZoneListResponse = _compat_schema("ZoneListResponse", ZoneListResponseBase)
ZoneResponse = _compat_schema("ZoneResponse", ZoneResponseBase)
ZoneUpdateRequest = _compat_schema("ZoneUpdateRequest", ZoneUpdateRequestBase)

_LAZY_MODEL_EXPORTS = frozenset({"ParcelIdentity", "ParcelVersion"})


def __getattr__(name: str):
    """Load legacy domain model exports only when a consumer requests them."""
    if name not in _LAZY_MODEL_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    from aecs4u_domain.real_estate import models as domain_models

    value = getattr(domain_models, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | _LAZY_MODEL_EXPORTS)

__all__ = [
    "CacheMetadata",
    "CadastralCacheInfoResponse",
    "CadastralLookupItem",
    "CadastralLookupResponse",
    "CadastralStatistics",
    "ComuniSearchResponse",
    "DataBlock",
    "EnrichmentDatasetStatus",
    "ErrorResponse",
    "FileAvailabilityStats",
    "FreshnessMetadata",
    "GeoJSONFeature",
    "GeoJSONFeatureCollection",
    "HealthResponse",
    "IngestionManifest",
    "LineageMetadata",
    "MicrozoneBulkVisibilityRequest",
    "MicrozoneCreateRequest",
    "MicrozoneDetailResponse",
    "MicrozoneListResponse",
    "MicrozoneResponse",
    "MicrozoneUpdateRequest",
    "ParcelIdentity",
    "ParcelVersion",
    "SavedParcelCollectionResponse",
    "SavedParcelCreateRequest",
    "SavedParcelResponse",
    "SavedParcelUpdateRequest",
    "ServiceUnavailableResponse",
    "TableDataResponse",
    "ZoneBulkVisibilityRequest",
    "ZoneCreateRequest",
    "ZoneDetailResponse",
    "ZoneListResponse",
    "ZoneResponse",
    "ZoneUpdateRequest",
]
