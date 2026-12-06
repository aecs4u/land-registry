"""
Parcel-enrichment endpoints backed by the ``aecs4u-stats`` package (ISTAT
municipalities/population, OSM POIs, OMI real-estate quotes, MEF/IRPEF income,
seismic/flood/landslide hazards, active fires, criticality bulletin).

Mounted under ``/api/v1/enrichment``. Every endpoint degrades gracefully when
the aecs4u-stats data stores are absent — check ``GET /enrichment/status``.
"""

import asyncio
import io
import json
import logging
import time
import uuid
from typing import Annotated, Dict, List, Literal, Optional

from aecs4u_stats.osm.config import POI_CATEGORIES
from aecs4u_stats.web import enrichment as _aecs4u_stats_enrichment
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

from land_registry import stats_service
from land_registry.routers.auth import get_current_user
from land_registry.map_layers import get_map_layer_source, get_map_search_source
from land_registry.models import EnrichmentDatasetStatus, SolarEconomicsRequest
from land_registry.solar_economics import (
    PVGIS_SOURCE_URL,
    SolarSourceUnavailable,
    assumptions_from_request,
    annual_yield_from_municipal_potential,
    calculate_economics,
)

enrichment_router = APIRouter()
logger = logging.getLogger(__name__)
_MUNICIPALITY_CACHE_TTL = 15 * 60
_MUNICIPALITY_LOOKUP_TIMEOUT_SECONDS = 8
_municipality_cache: dict[str, tuple[float, dict]] = {}


class ParcelReportSection(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=120)
    state: Literal["ready", "empty", "error", "idle", "loading"]
    body: str = Field("", max_length=18_000)
    metadata: dict[str, str] = Field(default_factory=dict, max_length=16)


class ParcelReportSnapshot(BaseModel):
    sections: list[ParcelReportSection] = Field(..., min_length=1, max_length=32)


_REPORT_SECTION_IDS = {
    "identity", "omi", "pvp", "address", "buildings", "opendata", "risks", "parcel-hazards", "coastal_erosion",
    "agenziademanio", "solar", "subsidence", "bulletin", "fires", "municipality", "income",
    "census", "safety", "demographics", "quality", "pois", "nightlights", "land-cover", "terrain", "coverage",
    "protection-constraints",
}
_MAX_REPORT_SNAPSHOT_BYTES = 240_000


async def _parse_parcel_report_snapshot(request: Request) -> ParcelReportSnapshot:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_REPORT_SNAPSHOT_BYTES:
                raise HTTPException(status_code=413, detail="Parcel report snapshot is too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from None
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_REPORT_SNAPSHOT_BYTES:
            raise HTTPException(status_code=413, detail="Parcel report snapshot is too large")
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks))
        snapshot = ParcelReportSnapshot.model_validate(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Invalid parcel report snapshot") from exc

    ids = [section.id for section in snapshot.sections]
    if len(ids) != len(set(ids)) or any(section_id not in _REPORT_SECTION_IDS for section_id in ids):
        raise HTTPException(status_code=422, detail="Unknown or duplicate parcel report section")
    total = sum(len(section.body) for section in snapshot.sections)
    for section in snapshot.sections:
        if any(len(key) > 64 or len(value) > 500 for key, value in section.metadata.items()):
            raise HTTPException(status_code=422, detail="Parcel report metadata is too long")
    if total > 200_000:
        raise HTTPException(status_code=413, detail="Parcel report section text is too large")
    return snapshot


@enrichment_router.get("/bulletin")
async def get_bulletin() -> dict:
    result = await asyncio.to_thread(stats_service.get_criticality_bulletin)
    if result is None:
        raise HTTPException(status_code=503, detail="No stored Civil Protection bulletin available")
    return result


# Reuse upstream handlers for endpoints with identical behavior. Fires use a
# local adapter to select the NOAA-21 FIRMS feed; the bulletin uses its local
# adapter because its source is hazards PostgreSQL.


async def _get_fires(
    lat: Optional[float] = Query(default=None, ge=-90, le=90),
    lng: Optional[float] = Query(default=None, ge=-180, le=180),
    radius_km: float = Query(50.0, gt=0, le=500),
):
    return await asyncio.to_thread(stats_service.get_active_fires, radius_km, lat, lng)


enrichment_router.add_api_route("/fires", _get_fires, methods=["GET"])


async def _get_risks_with_postgres_fallback(istat_code: str):
    """Keep upstream hydrogeological data and fill seismic from PostgreSQL."""
    try:
        result = await _aecs4u_stats_enrichment.get_risks(istat_code)
    except Exception:
        result = None
    if not isinstance(result, dict):
        result = {"istat_code": str(istat_code), "seismic": None, "hydrogeological": None}
    if not result.get("seismic"):
        result["seismic"] = await stats_service.aget_seismic_by_istat_code(istat_code)
    result.update(stats_service._composite_risk_fields(
        result.get("seismic"), result.get("hydrogeological")
    ))
    return result


async def _get_quality_of_life(cadastral_code: str):
    result = await stats_service.aget_quality_of_life_indicators(cadastral_code)
    if result is not None:
        return result
    # The relocation views are national in scope. The service labels their
    # scope explicitly so the parcel panel cannot imply provincial coverage.
    country_result = await stats_service.aget_country_quality_of_life_indicators()
    if country_result is not None:
        return country_result
    if not await stats_service.aquality_of_life_db_available():
        raise HTTPException(status_code=503, detail="ISTAT BES and country quality-of-life stores unavailable")
    raise HTTPException(status_code=404, detail="No quality-of-life data found")


async def _get_province_quality_of_life_by_istat_code(istat_code: str):
    try:
        code = int(istat_code)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="ISTAT province code must be numeric") from None
    if code <= 0 or code > 999999:
        raise HTTPException(status_code=422, detail="Invalid ISTAT province code")
    result = await stats_service.aget_province_quality_of_life_indicators_by_istat_code(code)
    if result is not None:
        return result
    if not await stats_service.aquality_of_life_db_available():
        raise HTTPException(status_code=503, detail="ISTAT BES quality-of-life store unavailable")
    raise HTTPException(status_code=404, detail="No province-level quality-of-life data found")


async def _get_quality_of_life_series(
    cadastral_code: str, data_type: str, year: Optional[int] = None
):
    result = await stats_service.aget_quality_of_life_indicator(
        cadastral_code, data_type, year=year
    )
    if result is not None:
        return result
    country_result = await stats_service.aget_country_quality_of_life_indicator(data_type, year=year)
    if country_result is not None:
        return country_result
    if not await stats_service.aquality_of_life_db_available():
        raise HTTPException(status_code=503, detail="ISTAT BES and country quality-of-life stores unavailable")
    raise HTTPException(status_code=404, detail="No quality-of-life data found")


async def _get_crime(cadastral_code: str):
    """Prefer the province crime series; fall back to a clearly scoped national index."""
    result = None
    try:
        result = await _aecs4u_stats_enrichment.get_crime(cadastral_code)
    except HTTPException as exc:
        if exc.status_code not in {404, 503}:
            raise
    if isinstance(result, dict) and any(
        result.get(key) is not None for key in ("total_crimes", "crime_types", "year")
    ):
        return result
    country_result = await stats_service.aget_country_safety_profile()
    if country_result is not None:
        return country_result
    if isinstance(result, dict) and result:
        return result
    raise HTTPException(status_code=503, detail="Crime and national safety data unavailable")


async def _get_demographics(cadastral_code: str):
    result = await stats_service.aget_demographic_indicators(cadastral_code)
    if result is not None:
        return result
    return await _aecs4u_stats_enrichment.get_demographics(cadastral_code)


async def _get_demographics_series(cadastral_code: str, data_type: str):
    result = await stats_service.aget_demographic_indicator(cadastral_code, data_type)
    if result is not None:
        return result
    return await _aecs4u_stats_enrichment.get_demographics_series(cadastral_code, data_type)


enrichment_router.add_api_route(
    "/risks/{istat_code}", _get_risks_with_postgres_fallback, methods=["GET"]
)
enrichment_router.add_api_route(
    "/parcels/in-bbox/", _aecs4u_stats_enrichment.get_parcels_in_bbox, methods=["GET"]
)
enrichment_router.add_api_route(
    "/parcels/{comune_code}", _aecs4u_stats_enrichment.get_parcels, methods=["GET"]
)
enrichment_router.add_api_route(
    "/fogli/{comune_code}", _aecs4u_stats_enrichment.get_fogli, methods=["GET"]
)
enrichment_router.add_api_route(
    "/crime/{cadastral_code}", _get_crime, methods=["GET"]
)
enrichment_router.add_api_route(
    "/quality-of-life/province/istat/{istat_code}",
    _get_province_quality_of_life_by_istat_code,
    methods=["GET"],
)
enrichment_router.add_api_route(
    "/quality-of-life/{cadastral_code}",
    _get_quality_of_life,
    methods=["GET"],
)
enrichment_router.add_api_route(
    "/quality-of-life/{cadastral_code}/{data_type}",
    _get_quality_of_life_series,
    methods=["GET"],
)
enrichment_router.add_api_route(
    "/demographics/{cadastral_code}", _get_demographics, methods=["GET"]
)
enrichment_router.add_api_route(
    "/demographics/{cadastral_code}/{data_type}",
    _get_demographics_series,
    methods=["GET"],
)


class OmiEstimateRequest(BaseModel):
    """Inputs that identify one published quote and the area to value."""

    comune: str = Field(..., min_length=1, max_length=16)
    zona: str = Field(..., min_length=1, max_length=16)
    cod_tipologia: str = Field(..., min_length=1, max_length=32)
    stato_conservazione: Optional[str] = Field(None, max_length=64)
    area_sqm: float = Field(..., gt=0, le=10_000_000, allow_inf_nan=False)


# ``enrichment_status`` probes every store (file and database checks that can
# take many seconds on a host with missing stores). Run it off the event loop
# and reuse the answer briefly so concurrent callers do not repeat the probes.
_STATUS_CACHE_SECONDS = 60.0
_status_cache: Optional[tuple] = None  # (producer, monotonic time, payload)
_status_lock = asyncio.Lock()


@enrichment_router.get("/status", response_model=Dict[str, EnrichmentDatasetStatus])
async def get_enrichment_status():
    """Report which aecs4u-stats datasets are available on this host.

    Store probes run in a worker thread, while parcel-cache readiness uses the
    same asyncpg path as parcel requests. The report is cached for
    ``_STATUS_CACHE_SECONDS`` so slow probes do not block other requests.
    """
    global _status_cache
    producer = stats_service.aenrichment_status
    cached = _status_cache
    now = time.monotonic()
    if cached and cached[0] is producer and now - cached[1] < _STATUS_CACHE_SECONDS:
        return cached[2]
    async with _status_lock:
        cached = _status_cache
        now = time.monotonic()
        if cached and cached[0] is producer and now - cached[1] < _STATUS_CACHE_SECONDS:
            return cached[2]
        payload = await producer()
        _status_cache = (producer, time.monotonic(), payload)
        return payload


@enrichment_router.get("/municipality/{cadastral_code}")
async def get_municipality(cadastral_code: str, response: Response):
    """
    Municipality profile by catasto comune code (e.g. ``C773`` → Civitavecchia):
    ISTAT hierarchy (province, region, NUTS), coordinates, postal code and
    resident-population history.
    """
    cache_key = cadastral_code.upper()
    cached = _municipality_cache.get(cache_key)

    def stale_cached_profile() -> dict | None:
        if cached and time.monotonic() - cached[0] <= _MUNICIPALITY_CACHE_TTL:
            response.headers["X-Data-Stale"] = "true"
            response.headers["Warning"] = '110 - "Response is stale during a reference-store outage"'
            return cached[1]
        return None

    try:
        store_available = stats_service.istat_db_available() or stats_service.postgres_stats_available()
    except Exception as exc:
        logger.warning("Municipality store availability check failed for %s: %s", cache_key, exc)
        stale = stale_cached_profile()
        if stale is not None:
            return stale
        raise HTTPException(
            status_code=503,
            detail="Municipality reference store temporarily unavailable",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        ) from exc

    if not store_available:
        stale = stale_cached_profile()
        if stale is not None:
            return stale
        raise HTTPException(
            status_code=503,
            detail="ISTAT reference store not built. Run the aecs4u-stats import pipeline.",
        )
    try:
        result = await asyncio.wait_for(
            stats_service.aget_municipality_by_cadastral_code(cadastral_code),
            timeout=_MUNICIPALITY_LOOKUP_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("Municipality lookup failed for %s: %s", cache_key, exc)
        stale = stale_cached_profile()
        if stale is not None:
            return stale
        raise HTTPException(
            status_code=503,
            detail="Municipality reference store temporarily unavailable",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        ) from exc
    if result is None:
        # A PostgreSQL failure puts the source in a short backoff and the local
        # fallback may not exist; that is "unavailable", not "no such municipality".
        retry_after = await stats_service.apostgres_retry_after()
        if retry_after:
            stale = stale_cached_profile()
            if stale is not None:
                return stale
            raise HTTPException(
                status_code=503,
                detail="Municipality reference store temporarily unavailable",
                headers={"Retry-After": str(retry_after)},
            )
        raise HTTPException(
            status_code=404,
            detail=f"No municipality found for cadastral code '{cadastral_code}'",
        )
    _municipality_cache[cache_key] = (time.monotonic(), result)
    if len(_municipality_cache) > 1024:
        oldest = min(_municipality_cache, key=lambda key: _municipality_cache[key][0])
        _municipality_cache.pop(oldest, None)
    return result


@enrichment_router.get("/municipality/istat/{istat_code}")
async def get_municipality_details_by_istat_code(istat_code: str):
    """Return the complete ISTAT municipality record selected on the map."""
    try:
        code = int(istat_code)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="ISTAT administrative area code must be numeric") from None
    if code <= 0 or code > 999999:
        raise HTTPException(status_code=422, detail="Invalid ISTAT municipality code")

    source = get_map_search_source()
    if source.connection_source is None:
        raise HTTPException(
            status_code=503,
            detail="ISTAT municipality reference store unavailable",
        )
    try:
        result = await asyncio.wait_for(source.read_istat_municipality_details(code), timeout=6)
    except Exception as exc:
        logger.warning("Source-owned ISTAT municipality lookup failed for %s: %s", code, exc)
        raise HTTPException(
            status_code=503,
            detail="ISTAT municipality reference store unavailable",
        ) from None
    if result is not None:
        return result

    raise HTTPException(status_code=404, detail=f"No ISTAT municipality found for code '{code}'")


async def _get_administrative_area_eurostat_details(unit_type: str, istat_code: str):
    try:
        code = int(istat_code)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="ISTAT administrative area code must be numeric") from None
    if code <= 0 or code > 999999:
        raise HTTPException(status_code=422, detail="Invalid ISTAT municipality code")
    if unit_type not in {"municipality", "province", "region", "geographic_area"}:
        raise HTTPException(status_code=422, detail="Unsupported ISTAT administrative area type")
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(stats_service.get_administrative_area_eurostat_details, unit_type, code),
            timeout=20,
        )
    except asyncio.TimeoutError:
        logger.warning("Eurostat %s lookup timed out for ISTAT code %s", unit_type, code)
        return {"available": False, "areas": [], "source": "Eurostat via aecs4u-stats"}
    return result or {"available": False, "areas": [], "source": "Eurostat via aecs4u-stats"}


@enrichment_router.get("/administrative-area/{unit_type}/{istat_code}/eurostat")
async def get_administrative_area_eurostat_details(unit_type: str, istat_code: str):
    """Return Eurostat series applicable to a selected ISTAT boundary."""
    return await _get_administrative_area_eurostat_details(unit_type, istat_code)


@enrichment_router.get("/municipality/istat/{istat_code}/eurostat")
async def get_municipality_eurostat_details_by_istat_code(istat_code: str):
    """Backward-compatible endpoint for a municipality's NUTS 1/2/3 series."""
    return await _get_administrative_area_eurostat_details("municipality", istat_code)


@enrichment_router.get("/land-cover/{national_reference}")
async def get_parcel_land_cover(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical map feature id of the selected parcel")] = None,
):
    """Return CORINE 2018 majority land-cover class for one parcel."""
    try:
        result = await stats_service.aget_parcel_land_cover(national_reference, feature_id=id)
    except stats_service.CanonicalParcelLookupError as exc:
        raise HTTPException(
            status_code=503,
            detail="Canonical map source unavailable for feature-specific land-cover lookup",
        ) from exc
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No cadastral parcel found for '{national_reference}'",
        )
    return result


@enrichment_router.get("/terrain/{national_reference}")
async def get_parcel_terrain(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical map feature id of the selected parcel")] = None,
):
    """Return TINITALY 1.1 terrain statistics for one parcel."""
    try:
        result = await stats_service.aget_parcel_terrain(national_reference, feature_id=id)
    except stats_service.CanonicalParcelLookupError as exc:
        raise HTTPException(
            status_code=503,
            detail="Canonical map source unavailable for feature-specific terrain lookup",
        ) from exc
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No cadastral parcel found for '{national_reference}'",
        )
    return result


@enrichment_router.get("/building-footprints/{national_reference}")
async def get_parcel_building_footprints(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical map feature id of the selected parcel")] = None,
):
    """Return mapped OpenStreetMap building footprints intersecting one parcel."""
    try:
        result = await stats_service.aget_parcel_building_footprints(
            national_reference, feature_id=id
        )
    except stats_service.CanonicalParcelLookupError as exc:
        raise HTTPException(
            status_code=503,
            detail="Canonical map source unavailable for feature-specific building lookup",
        ) from exc
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No cadastral parcel found for '{national_reference}'",
        )
    return result


@enrichment_router.get("/population/{national_reference}")
async def get_parcel_modelled_population(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical map feature id of the selected parcel")] = None,
):
    """Return a WorldPop modelled population aggregate for the parcel polygon."""
    parcel = await get_parcel_by_reference(national_reference, id=id)
    from land_registry.worldpop_population import estimate_parcel_population

    geometry = parcel.get("geometry") if isinstance(parcel, dict) else None
    return await estimate_parcel_population(geometry)


@enrichment_router.get("/anncsu-addresses/{national_reference}")
async def get_parcel_anncsu_addresses(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical map feature id of the selected parcel")] = None,
):
    """Return geocoded ANNCSU civic-address points inside one parcel."""
    try:
        result = await stats_service.aget_parcel_anncsu_addresses(
            national_reference, feature_id=id
        )
    except stats_service.CanonicalParcelLookupError as exc:
        raise HTTPException(
            status_code=503,
            detail="Canonical map source unavailable for feature-specific address lookup",
        ) from exc
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No cadastral parcel found for '{national_reference}'",
        )
    return result


@enrichment_router.post("/solar-economics/{national_reference}")
async def post_parcel_solar_economics(
    national_reference: str,
    scenario: SolarEconomicsRequest,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature ID of the selected parcel")] = None,
):
    """Calculate editable economics from the aecs4u-stats municipal solar view.

    The source is a municipal PVGIS-derived aggregate exposed in
    ``aecs4u-stats.solar.solar_potential_comuni``. Parcel area is never treated
    as roof area or used to infer an installable system size.
    """
    parcel = await get_parcel_by_reference(national_reference, id=id)
    properties = parcel.get("properties") if isinstance(parcel, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    cadastral_code = str(
        properties.get("comune_code")
        or properties.get("cadastral_code")
        or national_reference.split("_", 1)[0]
    ).strip()
    municipality = await stats_service.aget_municipality_by_cadastral_code(cadastral_code)
    istat_code = (municipality or {}).get("istat_code")
    if not istat_code:
        raise HTTPException(status_code=503, detail="Municipality metadata is unavailable for this parcel")
    solar_profile = await stats_service.aget_municipality_solar_potential(str(istat_code))
    try:
        production = annual_yield_from_municipal_potential(solar_profile)
    except SolarSourceUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Municipal solar potential is unavailable for this municipality.",
        ) from exc

    economics, calculation_method = calculate_economics(
        production["annual_yield_kwh_per_kwp"],
        scenario.system_kwp,
        assumptions_from_request(scenario),
    )
    return {
        "national_reference": national_reference,
        "location": {
            "cadastral_code": cadastral_code,
            "istat_code": str(istat_code),
            "municipality": (municipality or {}).get("official_name") or (municipality or {}).get("name"),
            "match_method": "cadastral municipality code",
            "spatial_resolution": "municipality",
            "spatial_scope": "municipal aggregate; not an estimate for this parcel, building, or roof",
        },
        "production": production,
        "scenario": scenario.model_dump(),
        "economics": economics,
        "calculation_method": calculation_method,
        "provenance": {
            "source_key": "pvgis",
            "source": production.get("source") or "aecs4u-stats solar.solar_potential_comuni",
            "dataset_version": production.get("dataset_version"),
            "updated_at": production.get("updated_at"),
            "source_url": PVGIS_SOURCE_URL,
            "yield_method": production["yield_method"],
            "spatial_resolution": "municipality",
            "financial_inputs": "user supplied; defaults are illustrative only",
        },
    }


@enrichment_router.get("/pois/")
async def get_pois(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(1.0, gt=0, le=25),
    categories: Optional[List[str]] = Query(None, description="POI categories (default: all); see /enrichment/status"),
):
    """OSM points of interest around a point, grouped by category, nearest-first.

    Accepts both repeated ``categories`` params and the comma-separated form
    the map and POI explorer send; a single ``"a,b"`` value would otherwise be
    matched as one unknown category code and return nothing.
    """
    if categories:
        categories = [item.strip() for value in categories for item in value.split(",") if item.strip()]
    return await stats_service.aget_pois_near(
        lat, lng, radius_km=radius_km, categories=categories or None
    )


@enrichment_router.get("/poi-categories")
async def get_poi_categories():
    """Return the category catalogue used by the POI layer and explorer."""
    return [
        {"key": key, "label": key.replace("_", " ").title(), "query": query}
        for key, query in POI_CATEGORIES.items()
    ]


def _poi_category_query(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    values = [item.strip() for item in value.split(",") if item.strip()]
    if values == ["__none__"]:
        return []
    return [item for item in values if item in POI_CATEGORIES]


@enrichment_router.get("/poi-report")
async def get_poi_report(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(2.0, gt=0, le=25),
    categories: Optional[str] = Query(None),
    format: str = Query("json", pattern="^(json|pdf)$"),
):
    """Export the current POI Explorer result as JSON or a compact PDF."""
    data = await stats_service.aget_pois_near(
        lat, lng, radius_km=radius_km, categories=_poi_category_query(categories)
    )
    if format == "json":
        return JSONResponse(data, headers={"Content-Disposition": "attachment; filename=poi-explorer.json"})
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        output = io.BytesIO()
        pdf = canvas.Canvas(output, pagesize=A4)
        _, height = A4
        pdf.setTitle("POI Explorer")
        pdf.drawString(42, height - 48, f"POI Explorer — {lat:.5f}, {lng:.5f} — radius {radius_km:g} km")
        y = height - 76
        for category, items in (data.get("categories") or {}).items():
            for item in items:
                if y < 48:
                    pdf.showPage()
                    y = height - 48
                name = str(item.get("name") or category)[:100]
                distance = item.get("distance_km")
                suffix = f" ({distance:g} km)" if isinstance(distance, (int, float)) else ""
                pdf.drawString(48, y, f"{category}: {name}{suffix}")
                y -= 14
        pdf.save()
        return Response(output.getvalue(), media_type="application/pdf", headers={"Content-Disposition": "attachment; filename=poi-explorer.pdf"})
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"PDF export unavailable: {exc}") from exc


@enrichment_router.get("/poi-map", response_class=HTMLResponse)
async def get_poi_map(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(2.0, gt=0, le=25),
    categories: Optional[str] = Query(None),
    _user=Depends(get_current_user),
):
    """Small embeddable Leaflet POI map used by the direct-map explorer."""
    data = await stats_service.aget_pois_near(
        lat, lng, radius_km=radius_km, categories=_poi_category_query(categories)
    )
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(f"""<!doctype html><html><head><meta charset='utf-8'><title>POI Explorer</title>
<link rel='stylesheet' href='https://unpkg.com/leaflet@1.9.4/dist/leaflet.css'></head>
<body style='margin:0'><div id='map' style='height:100vh'></div>
<script src='https://unpkg.com/leaflet@1.9.4/dist/leaflet.js'></script><script>
const data={payload}; const map=L.map('map').setView([{lat},{lng}], 13);
L.tileLayer('https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',{{attribution:'© OpenStreetMap contributors'}}).addTo(map);
L.circle([{lat},{lng}],{{radius:{radius_km}*1000,color:'#2563eb',fillOpacity:.06}}).addTo(map);
Object.entries(data.categories||{{}}).forEach(([category,items])=>items.forEach(item=>{{if(item.lat==null||item.lng==null)return;L.marker([item.lat,item.lng]).addTo(map).bindPopup('<b>'+String(item.name||category).replace(/[<>&]/g,'')+'</b><br>'+category);}}));
</script></body></html>""")


@enrichment_router.get("/omi/quotes")
async def get_omi_quotes(
    comune: str = Query(..., description="Catasto code (e.g. C773) or ISTAT code"),
    zona: Optional[str] = Query(None, description="OMI zone (e.g. B1); default: all zones"),
):
    """OMI sale/rent €/m² quotes for a comune's latest semester, by zone and typology."""
    if not stats_service.omi_db_available_public():
        raise HTTPException(
            status_code=503,
            detail="OMI store not built. Run: python -m aecs4u_stats.omi.scripts.import_omi",
        )
    return await stats_service.aget_omi_quotes(comune, zona=zona)


### None of /omi/history, /omi/at-point, /omi/estimate delegate, despite
### looking like pure duplicates of aecs4u_stats.web.enrichment's versions:
###
### - get_omi_history resolves the comune to an exact, pre-computed
###   region-prefixed cod_comune_istat integer via _omi_istat_keys() and
###   filters on that (falling back to aecs4u_stats.omi.queries.quote_history
###   only when the key can't be resolved) — a deliberate optimization
###   (see _fast_omi_quotes's docstring) to hit a covering index on the
###   multi-gigabyte quotazioni_valori table; upstream's quote_history()
###   applies UPPER()/CAST() to the filter columns, which prevents that same
###   index from being used. Delegating would trade a real perf
###   characteristic for no behavioral gain.
### - get_omi_zone_at_point and estimate_omi_value: aecs4u_stats's zone-code
###   robustness and estimate's disclaimer field were both ported upstream
###   (see docs/AECS4U_STATS_CONSOLIDATION_PLAN.md), but
###   tests/test_omi_spatial_join_contract.py and
###   tests/test_omi_server_estimate_contract.py directly monkeypatch
###   `enrichment_module.stats_service.get_omi_zone_at_point` /
###   `.estimate_omi_value` (this module's own land_registry.stats_service
###   reference) and construct `enrichment_module.OmiEstimateRequest`
###   directly — pinned contracts a router-level swap would silently break
###   without a coordinated test rewrite, out of scope for this pass.


@enrichment_router.get("/omi/history")
async def get_omi_history(
    comune: str = Query(..., description="Catasto code (e.g. C773) or ISTAT code"),
    zona: str = Query(..., description="OMI zone (e.g. B1)"),
    cod_tipologia: Optional[str] = Query(None, description="Typology code filter"),
    stato_conservazione: Optional[str] = Query(None, description="Conservation state filter"),
):
    """Full semester history of OMI quotes for one comune/zone (oldest-first)."""
    if not stats_service.omi_db_available_public():
        raise HTTPException(
            status_code=503,
            detail="OMI store not built. Run: python -m aecs4u_stats.omi.scripts.import_omi",
        )
    payload = await stats_service.aget_omi_zone_quote_history(comune, zona)
    history = [
        quote for quote in payload.get("quotes", [])
        if quote.get("anno") is not None and quote.get("semestre") is not None
    ]
    if cod_tipologia is not None:
        requested_type = cod_tipologia.strip().casefold()
        history = [
            quote for quote in history
            if str(quote.get("cod_tipologia") or "").strip().casefold() == requested_type
        ]
    if stato_conservazione is not None:
        requested_state = stato_conservazione.strip().casefold()
        history = [
            quote for quote in history
            if str(quote.get("stato_conservazione") or "").strip().casefold() == requested_state
        ]
    history.sort(key=lambda quote: (quote["anno"], quote["semestre"], str(quote.get("cod_tipologia") or "")))
    return {
        "comune": payload.get("comune") or comune,
        "zona": payload.get("zona") or zona,
        "history": history,
        "trend_deltas": stats_service._omi_history_trend_deltas(history),
        "trend_model_version": "omi-semester-trend-v1",
        "dataset_version": payload.get("dataset_version"),
        "source": payload.get("source"),
    }


@enrichment_router.get("/omi/at-point")
async def get_omi_zone_at_point(
    province: str = Query(..., min_length=2, description="Province name used by the OMI boundary store"),
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    comune: Optional[str] = Query(None, description="Cadastral municipality code when known"),
):
    """OMI zone containing a point; unmatched/missing boundaries degrade gracefully."""
    result = await stats_service.aget_omi_zone_at_point(
        province, lat, lng, cadastral_code=comune
    )
    if result is not None:
        return result
    return await asyncio.to_thread(stats_service.get_omi_zone_at_point, province, lat, lng)


@enrichment_router.post("/omi/estimate")
async def estimate_omi_value(request: OmiEstimateRequest):
    """Compute an auditable indicative range from one exact OMI quote row."""
    if not stats_service.omi_db_available_public():
        raise HTTPException(
            status_code=503,
            detail="OMI store not built. Run: python -m aecs4u_stats.omi.scripts.import_omi",
        )
    result = stats_service.estimate_omi_value(
        comune=request.comune,
        zona=request.zona,
        cod_tipologia=request.cod_tipologia,
        stato_conservazione=request.stato_conservazione,
        area_sqm=request.area_sqm,
    )
    if result is None:
        result = await stats_service.aestimate_omi_value(
            comune=request.comune,
            zona=request.zona,
            cod_tipologia=request.cod_tipologia,
            stato_conservazione=request.stato_conservazione,
            area_sqm=request.area_sqm,
        )
    if result is None:
        raise HTTPException(
            status_code=404,
            detail="No unique OMI quote matches the requested zone, typology and conservation state",
        )
    try:
        income = await stats_service.aget_income_profile(request.comune)
    except Exception:
        income = None
    try:
        mean_income = float((income or {}).get("mean_taxable_income_eur"))
        quote = result.get("quote") or {}
        price_midpoint = (
            float(quote.get("prezzo_min_eur_sqm")) + float(quote.get("prezzo_max_eur_sqm"))
        ) / 2
        price_to_income = (
            request.area_sqm * price_midpoint / mean_income
            if mean_income > 0 and price_midpoint >= 0
            else None
        )
    except (TypeError, ValueError):
        price_to_income = None
    result["derived_metrics"] = {
        "price_to_mean_taxable_income_years": round(price_to_income, 1) if price_to_income is not None else None,
        "price_to_income_model_version": "omi-mef-price-income-v1",
        "income_year": (income or {}).get("year"),
        "income_dataset_version": (income or {}).get("dataset_version"),
        "interpretation": "indicative property-value / one mean municipal taxpayer's annual taxable income; not household affordability",
    }
    return result


@enrichment_router.get("/income/{cadastral_code}")
async def get_income(cadastral_code: str, year: Optional[int] = Query(None)):
    """MEF/IRPEF income profile: taxpayer count, mean taxable income, income-bracket distribution."""
    if not stats_service.mef_db_available_public():
        raise HTTPException(
            status_code=503,
            detail="MEF/IRPEF store not built. Run: python -m aecs4u_stats.mef.scripts.import_irpef --year <YYYY>",
        )
    result = await stats_service.aget_income_profile(cadastral_code, year=year)
    if result is None:
        raise HTTPException(status_code=404, detail=f"No IRPEF data found for '{cadastral_code}'")
    return result


@enrichment_router.get("/egms/subsidence")
async def get_egms_subsidence(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
):
    """EGMS vertical-motion summary for the 100 m cell covering a point."""
    return await asyncio.to_thread(stats_service.get_subsidence_at_point, lat, lng)


@enrichment_router.get("/mps04/pga")
async def get_mps04_pga(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
):
    """INGV MPS04 PGA at the nearest native grid point to a parcel centroid."""
    return await stats_service.aget_mps04_pga_at_point(lat, lng)


_CADASTRAL_BUILD_HINT = (
    "Cadastral parcel store not built. Run: "
    "python -m aecs4u_stats.cadastral.scripts.import_cadastral --regione <REGIONE>"
)


@enrichment_router.get("/parcel/by-reference/{national_reference}")
async def get_parcel_by_reference(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature id hint from the clicked vector tile")] = None,
):
    """One parcel Feature by exact NATIONALCADASTRALREFERENCE (e.g. H233_000100.1).

    Map clicks pass the vector-tile feature ``id`` so the canonical source can
    resolve the parcel by primary key instead of scanning the unindexed
    reference columns.
    """
    local_available = stats_service.cadastral_store_available()
    source = get_map_layer_source()
    result = None
    if id is not None:
        if source.available:
            try:
                result = await source.read_feature_by_reference(
                    "cadastral-parcels", national_reference, feature_id=id
                )
            except Exception as exc:
                raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable") from exc
    elif source.available:
        try:
            matches = await source.search_parcels_by_reference(national_reference, limit=2)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable") from exc
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail="This reference has multiple parcel polygons. Choose a specific map feature.")
        if matches:
            result = await source.read_feature_by_reference(
                "cadastral-parcels", national_reference, feature_id=int(matches[0]["id"])
            )
    if result is None and id is None and local_available:
        result = stats_service.get_parcel_by_reference(national_reference)
    if result is None and (id is not None or not local_available) and not source.available:
        raise HTTPException(status_code=503, detail=_CADASTRAL_BUILD_HINT)
    if result is None:
        raise HTTPException(status_code=404, detail=f"No parcel with reference '{national_reference}'")
    return result


@enrichment_router.get("/parcel/hazards/{national_reference}")
async def get_parcel_hazards(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature id hint from the selected parcel")] = None,
):
    """Intersect a canonical parcel polygon with the installed ISPRA mosaics."""
    source = get_map_layer_source()
    parcel = await get_parcel_by_reference(national_reference, id=id if source.available else None)
    geometry = parcel.get("geometry") if isinstance(parcel, dict) else None
    if not geometry:
        raise HTTPException(status_code=404, detail="Parcel geometry is not available")
    return await stats_service.aget_parcel_hazard_intersections(geometry)


@enrichment_router.get("/parcel/constraints/{national_reference}")
async def get_parcel_protection_constraints(
    national_reference: str,
    id: Annotated[int, Query(ge=1, description="Required canonical feature ID because parcel references can repeat")],
):
    """Return intersecting landscape and cultural-heritage source records."""
    source = get_map_layer_source()
    parcel = await get_parcel_by_reference(national_reference, id=id)
    geometry = parcel.get("geometry") if isinstance(parcel, dict) else None
    if not geometry:
        raise HTTPException(status_code=404, detail="Parcel geometry is not available")
    try:
        result = await source.read_protection_constraints(geometry)
    except Exception as exc:
        logger.warning("Protection constraint lookup failed for parcel %s", id, exc_info=True)
        raise HTTPException(status_code=503, detail="Protection constraints query failed") from exc
    result["parcel_id"] = id
    return result


@enrichment_router.get("/parcel/coastal-erosion/{national_reference}")
async def get_parcel_coastal_erosion(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature ID hint from the selected parcel")] = None,
):
    """Query the local ISPRA 2006–2020 shoreline-change snapshot."""
    source = get_map_layer_source()
    parcel = await get_parcel_by_reference(national_reference, id=id if source.available else None)
    geometry = parcel.get("geometry") if isinstance(parcel, dict) else None
    if not geometry:
        raise HTTPException(status_code=404, detail="Parcel geometry is not available")
    return await stats_service.aget_parcel_coastal_erosion(geometry)


@enrichment_router.get("/parcel/subsidence/{national_reference}")
async def get_parcel_subsidence(
    national_reference: str,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature id hint from the selected parcel")] = None,
):
    """Summarize EGMS grid cells intersecting the canonical parcel polygon."""
    source = get_map_layer_source()
    parcel = await get_parcel_by_reference(national_reference, id=id if source.available else None)
    geometry = parcel.get("geometry") if isinstance(parcel, dict) else None
    if not geometry:
        raise HTTPException(status_code=404, detail="Parcel geometry is not available")
    return await stats_service.aget_parcel_subsidence_intersections(geometry)


@enrichment_router.get("/parcel/report/{national_reference}")
async def get_parcel_report(
    national_reference: str,
    request: Request,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature id from the selected parcel")] = None,
):
    """Download a server-rendered parcel dossier with a stable report ID."""
    return await _build_parcel_report(national_reference, request, id=id)


@enrichment_router.post("/parcel/report/{national_reference}")
async def post_parcel_report(
    national_reference: str,
    request: Request,
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature id from the selected parcel")] = None,
):
    """Download a parcel dossier including the independently loaded browser sections."""
    snapshot = await _parse_parcel_report_snapshot(request)
    return await _build_parcel_report(national_reference, request, id=id, sections=[
        section.model_dump() for section in snapshot.sections
    ])


_REPORT_NEIGHBOUR_LIMIT = 30
_REPORT_NEIGHBOUR_TIMEOUT_SECONDS = 4.0


async def _report_neighbour_geometries(national_reference: str, feature_id: Optional[int]) -> list[dict]:
    """Outlines of the adjacent parcels for the report's locator map.

    Best effort: the report is still produced, without the surrounding parcels, when the canonical map source is
    unavailable or slow.
    """
    try:
        source = get_map_layer_source()
        if not source.available:
            return []
        features = await asyncio.wait_for(
            source.read_adjacent_features(
                "cadastral-parcels",
                national_reference,
                limit=_REPORT_NEIGHBOUR_LIMIT,
                feature_id=feature_id,
                method="intersects",
            ),
            timeout=_REPORT_NEIGHBOUR_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - decorative context must never fail the report
        return []
    return [
        feature["geometry"]
        for feature in features or []
        if isinstance(feature, dict) and isinstance(feature.get("geometry"), dict)
    ]


async def _build_parcel_report(
    national_reference: str,
    request: Request,
    *,
    id: Optional[int] = None,
    sections: list[dict] | None = None,
):
    """Render a report using server identity/read-model data and optional panel text."""
    from land_registry.i18n import detect_locale, make_gettext
    from land_registry.parcel_report import profile_matches_parcel, render_parcel_report_pdf

    parcel = await get_parcel_by_reference(national_reference, id=id)
    locale = detect_locale(request)
    neighbours = await _report_neighbour_geometries(national_reference, id)
    try:
        profile = await stats_service.aget_parcel_enrichment(national_reference)
    except Exception:
        profile = None
    if not profile_matches_parcel(parcel, profile):
        profile = None

    report_id = f"PR-{uuid.uuid4().hex[:12].upper()}"
    pdf_bytes = await asyncio.to_thread(
        render_parcel_report_pdf,
        national_reference,
        parcel,
        profile,
        report_id,
        make_gettext(locale),
        sections,
        neighbours=neighbours,
        locale=locale,
    )
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="parcel-report.pdf"',
            "X-Report-ID": report_id,
            # The ReportLab dossier is deprecated; the Typst dossier is its successor.
            "Deprecation": "true",
            "Link": f'</api/v1/enrichment/parcel/dossier/{national_reference}>; rel="successor-version"',
        },
    )


@enrichment_router.get("/parcel/adjacent/{national_reference}")
async def get_adjacent_parcels(
    national_reference: str,
    limit: int = Query(25, ge=1, le=50),
    method: Literal["touches", "intersects", "overlaps"] = Query("intersects"),
    id: Annotated[Optional[int], Query(ge=1, description="Canonical feature id of the target parcel")] = None,
):
    """Parcels that touch or overlap the parcel identified by its national reference.

    Canonical-source equivalent of the legacy "Find Adjacent" spatial analysis
    (folium-interface.js), scoped to one parcel instead of a multi-select.
    """
    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail=_CADASTRAL_BUILD_HINT)
    try:
        features = await source.read_adjacent_features(
            "cadastral-parcels", national_reference, limit=limit, feature_id=id, method=method
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable") from exc
    return {"type": "FeatureCollection", "features": features}


@enrichment_router.get("/parcel/details/{national_reference}")
async def get_parcel_details(
    national_reference: str,
    refresh: bool = Query(False, description="Rebuild the parcel read-model row from source stores"),
    view: Literal["full", "panel"] = Query("full", description="Return the complete legacy payload or the compact primary-map panel model"),
    id: Annotated[Optional[int], Query(ge=1, description="Canonical map feature id from the selected parcel")] = None,
):
    """Read the parcel enrichment profile in full or compact panel form.

    The optional feature ID identifies the selected canonical polygon when a
    cadastral reference is shared by multiple map features.

    Unless refreshing, both views try the PostgreSQL read model first. On a
    miss, the profile is rebuilt from source stores and written back when
    PostgreSQL persistence succeeds. The compact panel view also checks the
    bounded SQLite cache after a PostgreSQL miss and writes there if PostgreSQL
    persistence fails; the full view has no SQLite cache fallback.
    """
    try:
        result = await stats_service.aget_parcel_enrichment(
            national_reference, refresh, view=view, feature_id=id
        )
    except stats_service.CanonicalParcelLookupError as exc:
        raise HTTPException(
            status_code=503, detail="Canonical PostGIS map source unavailable"
        ) from exc
    if result is None:
        raise HTTPException(status_code=404, detail=f"No enrichment data found for '{national_reference}'")
    if view == "panel":
        # Rooftop PV is a separate, bounded source path. A PVGIS or building
        # source outage must not turn a successful parcel profile into a 5xx.
        try:
            from land_registry.rooftop_pv import aget_rooftop_solar

            rooftop = await aget_rooftop_solar(national_reference, feature_id=id)
        except Exception as exc:  # noqa: BLE001 - optional enrichment
            logger.info("Rooftop PV screening unavailable for %s (%s)", national_reference, type(exc).__name__)
            rooftop = {"available": False, "reason": "rooftop_lookup_failed"}
        result = dict(result)
        result.setdefault("blocks", {})["rooftop_solar"] = rooftop
    return result


@enrichment_router.get("/parcel/buildings/{national_reference}")
async def get_parcel_buildings(national_reference: str):
    """Return parcel-linked SISTER building, land, and address records."""
    cadastral_code, sheets, parcels = stats_service._parcel_reference_parts(national_reference)
    if not cadastral_code or not sheets or not parcels:
        raise HTTPException(status_code=422, detail="Invalid cadastral parcel reference")
    municipality = await stats_service.aget_municipality_by_cadastral_code(cadastral_code)
    return await stats_service.aget_buildings_for_parcel(
        national_reference,
        cadastral_code=cadastral_code,
        municipality=municipality,
    )


@enrichment_router.get("/parcel/agenziademanio/{parcel_id}")
async def get_parcel_agenziademanio_concessions(
    parcel_id: Annotated[int, Path(ge=1, description="Canonical map ID of the selected parcel")],
):
    """Return Agenzia Demanio concessions spatially matched to this parcel."""
    return await stats_service.aget_agenziademanio_concessions_for_parcel(parcel_id)


def _parcel_reference_from_query(municipality: str, sheet: str, parcel: str) -> str:
    """Build the canonical parcel key from explicit cadastral components."""
    return f"{municipality.strip().upper()}_{sheet.strip()}.{parcel.strip()}"


async def _get_parcel_external(
    lookup,
    source: str,
    municipality: str,
    sheet: str,
    parcel: str,
    *,
    lookup_context: Optional[Dict[str, str]] = None,
):
    """Run one external parcel lookup with a bounded response time."""
    national_reference = _parcel_reference_from_query(municipality, sheet, parcel)
    # The municipality is part of the explicit API identity. Forward it to
    # the source adapter instead of making the adapter infer it from the local
    # cache; otherwise a missing cache could weaken the source-side filter to
    # sheet+parcel alone.
    lookup_municipality = lookup_context or {"cadastral_code": municipality.strip().upper()}
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(lookup, national_reference, lookup_municipality),
            timeout=10,
        )
    except asyncio.TimeoutError:
        return {"records": [], "count": 0, "available": False, "source": source, "error": "lookup_timeout"}
    except Exception:
        return {"records": [], "count": 0, "available": False, "source": source, "error": "lookup_failed"}


@enrichment_router.get("/parcel/opendata")
async def get_parcel_opendata(
    municipality_code: str = Query(..., min_length=1, max_length=16),
    sheet: str = Query(..., min_length=1, max_length=32),
    parcel: str = Query(..., min_length=1, max_length=32),
):
    """Return OpenData records for a cadastral municipality_code, sheet, and parcel."""
    return await _get_parcel_external(
        stats_service.get_opendata_for_parcel,
        "OpenData PostgreSQL",
        municipality_code,
        sheet,
        parcel,
    )


@enrichment_router.get("/parcel/pvp")
async def get_parcel_pvp(
    municipality_code: str = Query(..., min_length=1, max_length=16),
    sheet: str = Query(..., min_length=1, max_length=32),
    parcel: str = Query(..., min_length=1, max_length=32),
):
    """Return PVP records for a PVP municipality_code, sheet, and parcel."""
    return await _get_parcel_external(
        stats_service.get_pvp_for_parcel,
        "PVP modelview PostgreSQL",
        municipality_code,
        sheet,
        parcel,
        lookup_context={
            "pvp_municipality_code": municipality_code.strip(),
        },
    )


@enrichment_router.get("/parcel/at-point")
async def get_parcel_at_point(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
):
    """The cadastral parcel containing a WGS84 point (click → parcel lookup)."""
    local_available = stats_service.cadastral_store_available()
    source = get_map_layer_source()
    result = None
    canonical_error = None
    if source.available:
        try:
            # Prefer the same canonical row used by vector tiles and detail
            # lookups so the returned feature ID can scope duplicate-reference
            # enrichment-cache entries.
            result = await source.read_feature_at_point("cadastral-parcels", lat, lng)
        except Exception as exc:
            canonical_error = exc
            if local_available:
                logger.warning("Canonical parcel point lookup failed; trying the local cadastral store: %s", exc)
    if result is None and local_available:
        result = await asyncio.to_thread(stats_service.get_parcel_at_point, lat, lng)
    if result is None:
        if canonical_error is not None:
            raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable") from canonical_error
    if result is None and not local_available and not source.available:
        raise HTTPException(status_code=503, detail=_CADASTRAL_BUILD_HINT)
    if result is None:
        raise HTTPException(status_code=404, detail="No parcel at this point (region store missing or open water)")
    return result


_CENSUS_BUILD_HINT = (
    "Census-sections store not built. Run: python -m aecs4u_stats.census.scripts.import_census_sections --all"
)


@enrichment_router.get("/census/at-point")
async def get_census_section_at_point(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    comune: Optional[str] = Query(None, description="Cadastral municipality code when known"),
):
    """The 2021 census section containing a WGS84 point.

    Keep this static route above ``/census/{cadastral_code}`` so Starlette
    does not interpret ``at-point`` as a cadastral code.
    """
    if not await stats_service.acensus_db_available():
        raise HTTPException(status_code=503, detail=_CENSUS_BUILD_HINT)
    result = await stats_service.aget_census_section_at_point(lat, lng, cadastral_code=comune)
    if result is None:
        raise HTTPException(status_code=404, detail="No census section at this point")
    return result


@enrichment_router.get("/census/{cadastral_code}")
async def get_census_sections(cadastral_code: str, limit: int = Query(5000, gt=0, le=20000)):
    """2021 ISTAT census sections covering a comune, as a GeoJSON
    FeatureCollection — population by age/sex, education, employment,
    foreign-resident, household-size and dwelling-occupancy indicators,
    plus derived rates, per section."""
    if not await stats_service.acensus_db_available():
        raise HTTPException(status_code=503, detail=_CENSUS_BUILD_HINT)
    result = await stats_service.aget_census_sections(cadastral_code, limit=limit)
    if result is None:
        raise HTTPException(status_code=404, detail=f"No municipality found for cadastral code '{cadastral_code}'")
    return result


### Crime, BES quality-of-life, and municipality demographic routes prefer
### the populated PostgreSQL views and retain the package handlers as their
### compatibility path. Country relocation views are only used when the
### local province-level source has no matching records.
